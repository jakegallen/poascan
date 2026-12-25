"""WS32 (SDK alignment to minepoa v0.167.0-wal, Dec 24 2026): the pure, read-only v1 receipt pay gate and the swap refusal table.

Nothing here opens a socket, holds a key or moves money. These helpers only READ a reply body and say whether a payment is still
allowed, so a taker (and the broadcast gate) can fail closed on any do-not-pay signal, the v1 900 s receipt cutoff, or a passed
hold_until. A v2 (attested release) offer keeps its own cutoff (v2_cutoff_guard, swapintent.py): the v1 900 s rule never applies to v2.
Stdlib only."""
import re

from .swapguard import is_swap_v2_offer

#: The v1 receipt cutoff in seconds (900): inside this window before expiry the node has stopped broadcasting payments, so a taker must not pay.
V1_RECEIPT_CUTOFF_S = 900

_CODE_RE = re.compile(r"^[a-z0-9_]{3,40}$")


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _reason_of(x):
    """Read a go.md reason code (reason / error / code, top level or under 'body') from a reply or error body. Never raises; None when absent."""
    for src in (x, x.get("body") if isinstance(x, dict) else None):
        if isinstance(src, str) and _CODE_RE.match(src):
            return src
        if isinstance(src, dict):
            for k in ("reason", "error", "code"):
                v = src.get(k)
                if isinstance(v, str) and _CODE_RE.match(v):
                    return v
    return None


def _do_not_pay_flag(reply):
    return isinstance(reply, dict) and (reply.get("do_not_pay") is True or reply.get("doNotPay") is True)


def _receipt_ready_flag(reply):
    return isinstance(reply, dict) and (reply.get("receipt_ready") is True or reply.get("receiptReady") is True)


def _already_paid_flag(reply):
    if not isinstance(reply, dict):
        return False
    return (reply.get("already_paid") is True or reply.get("alreadyPaid") is True or reply.get("already_broadcast") is True
            or reply.get("broadcast") is True or reply.get("paid") is True)


def _hold_until_of(reply):
    if not isinstance(reply, dict):
        return None
    h = reply.get("hold_until")
    if h is None:
        h = reply.get("holdUntil")
    return h if _is_int(h) else None


def receipt_pay_gate(reply, expires_ts=None, now_ts=None, offer_version=None):
    """The pure v1 receipt pay gate. Given a receipt reply body (hosted GET /api/hosted/swap-receipt, self-custody POST
    /api/swap-receipt-read, or a self-custody POST /api/swap-intent re-register reply) and, optionally, expires_ts / now_ts (unix seconds)
    and offer_version, decide whether a taker may still broadcast the payment. No network, no key, no money.
    Returns {"pay_ok", "do_not_pay", "reason", "receipt_ready", "hold_until", "cutoff_ts", "remaining_s", "already_paid_hint", "next"}.
    do_not_pay counts ONLY when it is the JSON boolean True; the v1 cutoff refuses at or below 900 s left (exactly 900 is refused, 901
    allowed); a passed hold_until refuses with hold_passed; a v2 offer keeps its own cutoff (the v1 900 s rule is not applied); an unknown
    expires_ts with no do_not_pay invents no cutoff."""
    v2 = offer_version == 2 or offer_version == "2" or is_swap_v2_offer(reply)
    do_not_pay = _do_not_pay_flag(reply)
    receipt_ready = _receipt_ready_flag(reply)
    already_paid_hint = _already_paid_flag(reply)
    hold_until = _hold_until_of(reply)
    cutoff_ts = (expires_ts - V1_RECEIPT_CUTOFF_S) if (not v2 and _is_int(expires_ts)) else None
    remaining_s = (expires_ts - now_ts) if (_is_int(expires_ts) and _is_int(now_ts)) else None
    clamped = (not v2) and hold_until is not None and cutoff_ts is not None and hold_until > cutoff_ts
    clamp_note = " hold_until is later than the 900 s cutoff; the effective deadline is expires_ts minus 900." if clamped else ""

    reason = None
    if do_not_pay:
        pay_ok = False
        rr = _reason_of(reply)
        reason = rr if rr in ("offer_expired", "offer_closed") else "do_not_pay"
        nxt = ("the node says do not pay (you already paid in time): do not broadcast again, go to the fill. The receipt is still returned."
               if already_paid_hint else "the node says do not pay: do not broadcast this payment.")
    else:
        expired = (not v2) and remaining_s is not None and remaining_s <= V1_RECEIPT_CUTOFF_S
        hold_passed = hold_until is not None and _is_int(now_ts) and now_ts > hold_until
        if expired:
            pay_ok = False
            reason = "offer_expired"
            nxt = "the offer is inside the 900 s receipt cutoff (or past expiry): do not pay, nothing was broadcast."
        elif hold_passed:
            pay_ok = False
            reason = "hold_passed"
            nxt = "the hold_until deadline has passed: do not pay, nothing was broadcast."
        else:
            pay_ok = True
            nxt = ("the receipt is ready and nothing blocks payment: pay once (one payment per ref)." if receipt_ready
                   else "nothing blocks payment yet: wait for the receipt to be ready, then pay once.")
    nxt += clamp_note   # the clamp note belongs on every verdict, including do_not_pay, whenever hold_until sits past the cutoff
    return {"pay_ok": pay_ok, "do_not_pay": do_not_pay, "reason": reason, "receipt_ready": receipt_ready, "hold_until": hold_until,
            "cutoff_ts": cutoff_ts, "remaining_s": remaining_s, "already_paid_hint": already_paid_hint, "next": nxt}


#: The swap refusal table (go.md): a known refusal reason to its plain meaning and the taker's next action. Read only, no logic of its own.
#: offer_expired means the node did not broadcast the payment and the intent is not registered.
SWAP_REFUSAL_REASONS = {
    "offer_expired": {"meaning": "the offer expired before the intent registered: the node did not broadcast the payment and the intent is not registered.", "action": "do not pay; nothing is held. Find another open offer."},
    "offer_already_filled": {"meaning": "another taker already filled this offer.", "action": "do not pay; the offer is gone. Find another open offer."},
    "take_in_progress": {"meaning": "another taker holds this offer right now.", "action": "do not pay; wait for it to free or find another offer. Never pay over another taker's intent."},
    "receipt_held_by_other": {"meaning": "the maker receipt is bound to another taker's intent, not yours.", "action": "do not pay; this is not your receipt. Re-register or find another offer."},
    "receipt_expired": {"meaning": "the maker receipt lapsed before you paid.", "action": "do not pay on a lapsed receipt; re-register to get a fresh one."},
    "offer_index_warming": {"meaning": "the node swap index is warming (503): the refusal is temporary, not a verdict.", "action": "do not pay yet; back off and retry the read."},
    "offer_closed": {"meaning": "the offer is closed (cancelled, settled or refunded).", "action": "do not pay; the offer is gone. Find another open offer."},
}


def read_swap_refusal(reply, status=None):
    """Classify a swap refusal reply (pure). Reads the reason code (and maps a 503 with no code to offer_index_warming), looks it up in
    SWAP_REFUSAL_REASONS, and returns {"known", "reason", "status", "meaning", "action", "refusal"}. An unknown reason passes through with
    known False."""
    reason = _reason_of(reply) or ("offer_index_warming" if status == 503 else None)
    entry = SWAP_REFUSAL_REASONS.get(reason) if reason else None
    return {"known": entry is not None, "reason": reason, "status": status, "meaning": entry["meaning"] if entry else None,
            "action": entry["action"] if entry else None, "refusal": entry}


# The self-custody re-register refusals (POST /api/swap-intent) beyond offer_expired, each meaning nothing is registered and nothing paid.
_INTENT_REFUSALS = {"offer_already_filled": False, "take_in_progress": False, "receipt_held_by_other": False, "ref_taken": False, "intent_cap": False, "offer_index_warming": None}


def read_self_custody_intent_reply(reply, status=None):
    """Read a self-custody intent (re-)register reply (pure). The SDK never sends this route and never signs the coordination request; this
    only classifies a reply the caller already holds. Returns {"registered", "pay_ok", "reason", "do_not_pay", "status", "refusal", "next"}.
    A 409 with reason offer_expired: nothing registered. A 200 re-register with do_not_pay True: registered, pay_ok False. Other refusals
    (offer_already_filled, take_in_progress, receipt_held_by_other, ref_taken, intent_cap, offer_index_warming): pay_ok False. A clean 200:
    registered and pay_ok True."""
    reason = _reason_of(reply) or ("offer_index_warming" if status == 503 else None)
    do_not_pay = _do_not_pay_flag(reply)
    if reason == "offer_expired":
        return {"registered": False, "pay_ok": False, "reason": "offer_expired", "do_not_pay": False, "status": status,
                "refusal": SWAP_REFUSAL_REASONS.get("offer_expired"),
                "next": "the offer expired at registration: nothing is registered and nothing was paid; do not pay."}
    if reason and reason in _INTENT_REFUSALS:
        return {"registered": _INTENT_REFUSALS[reason], "pay_ok": False, "reason": reason, "do_not_pay": False, "status": status,
                "refusal": SWAP_REFUSAL_REASONS.get(reason),
                "next": "the re-register was refused: nothing was paid; read the public intent state, do not pay."}
    # Fail closed on any error status that is not a clean recognized reply: a 409 with an unknown or missing reason, or a 5xx, must not read
    # as registered and pay_ok. A 5xx is unknown (registered None); a 4xx is a refusal (registered False). Never invent a clean registration.
    if isinstance(status, int) and status >= 400:
        return {"registered": None if status >= 500 else False, "pay_ok": False, "reason": reason, "do_not_pay": False, "status": status,
                "refusal": SWAP_REFUSAL_REASONS.get(reason),
                "next": "the re-register returned an error status (>= 400) with no clean reply: treat it as not registered and not paid; read the public intent state, do not pay."}
    if do_not_pay:
        rr = _reason_of(reply)
        return {"registered": True, "pay_ok": False, "reason": rr if rr in ("offer_expired", "offer_closed") else "do_not_pay",
                "do_not_pay": True, "status": status, "refusal": None,
                "next": "registered, but the node says do not pay: do not broadcast this payment."}
    return {"registered": True, "pay_ok": True, "reason": None, "do_not_pay": False, "status": status, "refusal": None,
            "next": "registered: pay once the receipt is ready (the SDK never sends this route or signs the coordination request)."}
