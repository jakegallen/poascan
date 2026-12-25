"""Hands-off helpers for POASwap and minepoa: timing window, waits, settlement view, and the resumable take flow.

READ FIRST: minepoa's own docs (https://minepoa.com/go.md and https://minepoa.com/skill.md) are the source of truth for every write.
Reread the section for a call before each write, field by field. Do not skim. These helpers only fill gaps. Then see https://poaswap.io/docs/sdk/
(alerts.md, timing.md, recovery.md).

The SDK never signs and never holds a key. A write helper builds an unsigned request and hands it to YOUR signer callback; the callback returns the
credential headers to attach, {"headers": {...}} (or pass send= and transport it yourself). Nothing is sent without approve(). Stdlib only."""
import json
import threading
import warnings
import os
import queue
import re
import threading
import time
import urllib.parse

from . import errors as E
from . import stream as _stream
from .alerts import alert_events
from . import intents as _intents
from concurrent.futures import ThreadPoolExecutor

from .plan import new_idempotency_key, quote_to_take, preflight, fill_confirmed, fill_id_of, stuck_clock, attestations_of, is_idempotency_key, awaiting_attestation_of, ask_price_per_1m, best_same_side_ask_px, off_market_check, maker_addr, book_read_state, swap_of
from .swapguard import validate_swap_ask as _validate_swap_ask
from .swapintent import v2_min_want as _v2_min_want, v2_cancel_guard as _v2_cancel_guard
from .swappayv1 import receipt_pay_gate as _receipt_pay_gate
from .swapgate import v2_status_gate as _v2_status_gate
from .selfcustody import resolve_offer_version as _resolve_offer_version

# S11.4(b): the reason_code take_flow returns when it refuses a hosted take of a swap v2 (attested release) offer because its v1
# /api/swap-intents receipt poll does not apply to v2 (a v2 take goes through the intent path: build_v2_intent_reserve /
# build_hosted_v2_intent_reserve). Not a server flag: an SDK-only, read-only, fail-safe refusal.
HOSTED_V2_POLL_UNAVAILABLE = "hosted_v2_poll_unavailable"

# poascan #323: the reason code the SDK returns when it cannot confirm a swap v2 (attested release) offer and so fails closed.
# create_offer_safe(v2=True) returns it when the created or recovered offer does not come back v: 2 AND release: "attested", and
# take_flow returns it when the per-offer version read at /api/explorer/tx is unreadable (never a silent v1 fallback). SDK-only.
SWAP_V2_UNVERIFIED = "swap_v2_unverified"

OFFER_STAGES = ("open", "taken", "payment_held_awaiting_receipt", "payment_held", "pending_receipt", "receipt_ready", "awaiting_taker_broadcast", "fill_pending", "filled", "attesting", "settled")
END_STAGES = ("expired", "cancelled", "refunded", "delisted")
FLOW_STAGES = ("new", "preflighted", "intent", "approved", "taking", "taken", "payment_held_awaiting_receipt", "receipt_ready", "awaiting_taker_broadcast", "completing", "fill_pending", "filled", "settled", "ended")
_TAKEN = {"taken", "payment_held_awaiting_receipt", "payment_held", "pending_receipt", "receipt_ready", "fill_pending", "filled", "attesting", "settled"}
_HEX = re.compile(r"[0-9a-fA-F]{64}")


def _hex(s):
    return bool(_HEX.fullmatch(str(s)))


def _v2_attested_signal(obj):
    """poascan #323 item 1: read a v2/attested signal from a create reply or an /api/explorer/tx body. "v2_attested" only when v is 2
    AND release is "attested" (top level, or nested under .offer / .body); "not_v2" when either field is present but not that; "unknown"
    when neither field is present so a network read is still worth trying. Pure: no network, no keys, no money moved."""
    if not isinstance(obj, dict):
        return "unknown"

    def pick(k):
        for layer in (obj, obj.get("offer"), obj.get("body")):
            if isinstance(layer, dict) and layer.get(k) is not None:
                return layer.get(k)
        return None
    v = pick("v")
    release = pick("release")
    if v is None and release is None:
        return "unknown"
    if (v == 2 or v == "2") and release == "attested":
        return "v2_attested"
    return "not_v2"


def _confirm_v2_attested(reply, offer_id, minepoa):
    """poascan #323 item 1: confirm an offer create_offer_safe created or recovered is genuinely v: 2 AND release: "attested", from
    the create reply or, when the reply is silent, GET /api/explorer/tx/<offer_id>. Returns {ok, source, signal?, error?}. Never throws."""
    from_reply = _v2_attested_signal(reply)
    if from_reply == "v2_attested":
        return {"ok": True, "source": "reply"}
    if _hex(offer_id) and minepoa is not None and hasattr(minepoa, "read"):
        try:
            body = _minepoa_read(minepoa, "/api/explorer/tx/" + str(offer_id))
            sig = _v2_attested_signal(body)
            if sig == "v2_attested":
                return {"ok": True, "source": "explorer"}
            return {"ok": False, "source": "explorer", "signal": sig}
        except E.PoascanError as e:
            return {"ok": False, "source": "explorer_error", "error": E.clean_text(str(e), 80)}
    return {"ok": False, "source": "reply", "signal": from_reply}


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def _lc(v):
    return str(v if v is not None else "").lower()


def _pos(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _num(v):
    if isinstance(v, str) and v.strip() != "":
        try:
            v = float(v)
        except ValueError:
            return None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None


def _first(*v):
    for x in v:
        if x is not None:
            return x
    return None


def _idx(s):
    return OFFER_STAGES.index(s) if s in OFFER_STAGES else -1


def payment_ref_from(obj):
    """Payment / take ref from a status row, take reply, or minepoa intent."""
    if not isinstance(obj, dict):
        return None
    take = obj.get("take") if isinstance(obj.get("take"), dict) else {}
    payment = obj.get("payment") if isinstance(obj.get("payment"), dict) else {}
    for v in (obj.get("ref"), obj.get("payment_ref"), obj.get("paymentRef"), obj.get("ext_ref"),
              take.get("ref"), take.get("payment_ref"), payment.get("ref"), payment.get("payment_ref"),
              obj.get("broadcast_sig"), obj.get("txid"), obj.get("sig"), obj.get("signature")):
        if isinstance(v, str) and v:
            return v
    return None


def payment_landed_mark(raw):
    """WS30 item 4 / WS26 item 6: read a payment_landed value by the strict rule. Returns True only for a real landed signal (the
    boolean True, the number 1, the string "1", "true"/"yes"/"landed", a unix-time number, or an ISO or unix-time string); False for an
    explicit not-landed (False, 0, "0", "false", "no", "none", "null", "pending", "not_landed"); and None for anything unrecognized or
    absent. This fixes the old bug where the strings "false" and "no" (any non-empty string) read as landed. PURE."""
    if raw is True:
        return True
    if raw is False:
        return False
    if isinstance(raw, int) and not isinstance(raw, bool):
        return True if raw > 0 else False
    if isinstance(raw, float):
        return True if raw > 0 else (False if raw == 0 else None)
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s == "":
            return None
        if s in ("false", "no", "0", "none", "null", "pending", "not_landed"):
            return False
        if s in ("true", "yes", "1", "landed"):
            return True
        if s.isdigit() and len(s) >= 10:
            return True
        try:
            from datetime import datetime
            datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return True
        except (ValueError, TypeError):
            return None
    return None


def broadcast_of(intent, status=None):
    """True / False / None. Explicit minepoa `broadcast` wins; payment_seen implies on-chain."""
    status = status if isinstance(status, dict) else {}
    intent = intent if isinstance(intent, dict) else {}
    payment = status.get("payment") if isinstance(status.get("payment"), dict) else {}
    for v in (intent.get("broadcast"), intent.get("broadcasted"), status.get("broadcast"), status.get("payment_broadcast"), payment.get("broadcast")):
        if v is True or v == "true":
            return True
        if v is False or v == "false":
            return False
    if status.get("payment_seen") is True or status.get("payment_landed") is True or status.get("payment_broadcast") is True:
        return True
    return None


def receipt_signed_of(status, intent=None):
    s = status if isinstance(status, dict) else {}
    intent = intent if isinstance(intent, dict) else {}
    receipt = s.get("receipt") if isinstance(s.get("receipt"), dict) else {}
    rs = _lc(receipt.get("state") or s.get("receipt_state") or intent.get("receipt_state"))
    return s.get("receipt_ready") is True or s.get("receipt_seen") is True or intent.get("receipt_ready") is True or intent.get("receipt_seen") is True or rs in ("signed", "ready", "seen")


def fill_txid_of(*objs):
    """A fill transaction id from a minepoa swap row, intent, complete reply or status. Never treats broadcast_sig / payment refs as a fill. Prefers a 64-hex id."""
    def take(obj):
        if isinstance(obj, str):
            s = obj.strip()
            return s if _HEX.fullmatch(s) else None
        if not isinstance(obj, dict):
            return None
        for k in ("fill_txid", "fillTxid", "fill_id", "fillId"):
            v = obj.get(k)
            if isinstance(v, str) and v:
                return v
        fill = obj.get("fill")
        if isinstance(fill, str) and fill:
            return fill if _HEX.fullmatch(fill) or fill.startswith("0x") else None
        if isinstance(fill, dict):
            for k in ("fill_txid", "fillTxid", "txid", "id", "hash"):
                v = fill.get(k)
                if isinstance(v, str) and v:
                    return v
        lst = obj.get("fills")
        if isinstance(lst, dict):
            lst = lst.get("items") or []
        if isinstance(lst, list):
            for f in lst:
                v = take(f)
                if v:
                    return v
        # 0.6.7 (A): minepoa /api/swaps/<id> lists fills as fill_txids: ["<64-hex>"].
        lst2 = obj.get("fill_txids") if isinstance(obj.get("fill_txids"), list) else obj.get("fillTxids")
        if isinstance(lst2, list):
            for f in lst2:
                v = take(f)
                if v:
                    return v
        # POAScan swaps rows and POASwap /status carry per-fill fill_attestations: [{id: <fill txid>, payment_attestations}].
        fa = obj.get("fill_attestations") if obj.get("fill_attestations") is not None else obj.get("fillAttestations")
        if isinstance(fa, str) and fa.strip().startswith("["):
            try:
                fa = json.loads(fa)
            except ValueError:
                fa = None
        if isinstance(fa, list):
            for f in fa:
                if isinstance(f, dict) and isinstance(f.get("id"), str) and _HEX.fullmatch(f["id"]):
                    return f["id"]
        for e in (obj.get("events") or []) if isinstance(obj.get("events"), list) else []:
            kind = str(e.get("kind") or e.get("type") or e.get("event") or "").lower() if isinstance(e, dict) else ""
            if "fill" in kind or "swap-fill" in kind:
                v = take(e) or (e.get("txid") if isinstance(e, dict) and isinstance(e.get("txid"), str) else None)
                if v:
                    return v
        if isinstance(obj.get("offer"), dict):
            v = take(obj["offer"])
            if v:
                return v
        return None
    for o in objs:
        v = take(o)
        if v:
            return v
    return None


def take_conflict_of(body, error=None):
    """Classify a 409 take body: hint is in_flight (code duplicate_in_flight or in_flight), offer_settling, taker_has_open_intent, or unknown. Uses only what the body says. Never auto-retries."""
    raw = body
    if raw is None and error is not None:
        raw = getattr(error, "body", None)
        if raw is None and isinstance(error, dict):
            raw = error.get("body") or error.get("data")
    code = None
    if isinstance(raw, dict):
        code = raw.get("code") or raw.get("error") or raw.get("reason") or raw.get("err")
    if code is None:
        code = getattr(error, "code", None)
    msg = getattr(error, "message", None) or (str(error) if error is not None else "")
    text = f"{raw if isinstance(raw, str) else json.dumps(raw or '')} {code or ''} {msg}".lower()
    code_str = str(code or "").lower()
    hint, message = "unknown", "offer busy or taken; do not retry in a loop"
    # 0.6.7 (W12): the minepoa durable nonce slot holds one build at a time. "409-durable-in-flight: you already have an open durable build (<id>)".
    durable = bool(re.search(r"durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single", text))
    # duplicate_in_flight / in_flight: hint in_flight. Do not use \b in a regular string (that is a backspace). Unrecognized bodies stay unknown.
    if durable:
        hint, message = "durable_in_flight", "you have an open durable build on minepoa (single nonce slot); wait for it to free (BUILD_TTL_S 15 min from its create), do not retry the take in a loop"
    elif (re.search(r"duplicate[_ ]?in[_ ]?flight", code_str) or code_str == "in_flight"
            or re.search(r"(?:^|[^a-z0-9_])in[_ ]flight(?:$|[^a-z0-9_])", code_str)
            or re.search(r"duplicate[_ ]in[_ ]flight|(?:^|[^a-z0-9_])in[_ ]flight(?:$|[^a-z0-9_])", text)):
        hint, message = "in_flight", "a take is already in flight; wait, do not retry"
    elif re.search(r"open[_ ]?intent|existing intent|already.{0,40}(take|intent)|one (open )?take per|taker.{0,40}(pending|open|unsettled)|pending.{0,30}(take|intent)|unsettled (trade|intent|take)", text):
        hint, message = "taker_has_open_intent", "wait for your unsettled trade"
    elif re.search(r"settling|not (yet )?ready|not yet (available|open|listed)|try again|retry.{0,20}(in|after)|still (being )?(created|indexed|settled|ingested)|offer.{0,30}(pending|warming|settling)", text):
        hint, message = "offer_settling", "retry after about 60s, once"
    snap = take_error_of(error, {"body": raw, "http_status": 409})
    out = {"hint": hint, "code": str(code) if code is not None else None, "body": snap["body"], "status": 409, "http_status": snap["http_status"] or 409, "httpStatus": snap["http_status"] or 409, "message": message}
    if durable:
        raw_text = f"{raw if isinstance(raw, str) else json.dumps(raw or '')} {msg}"
        m = re.search(r"open durable build \(?([0-9a-zA-Z_-]{6,})", raw_text, re.I)
        rb = raw if isinstance(raw, dict) else {}
        build = rb.get("build_id") if isinstance(rb.get("build_id"), str) else rb.get("open_build") if isinstance(rb.get("open_build"), str) else (m.group(1) if m else None)
        exp = _first(rb.get("expires_at"), rb.get("expiresAt"), rb.get("build_expires_at"), rb.get("free_at"))
        offer = _first(rb.get("build_offer"), rb.get("open_build_offer"), rb.get("offer"))
        db = {"build_id": build, "offer": offer if isinstance(offer, str) and _hex(offer) else None, "expires_at": exp,
              "ttl_seconds": DURABLE_BUILD_TTL_S,
              "note": "minepoa exposes no read of the open build; the id comes from the 409 body. The slot frees after BUILD_TTL_S (15 min from create) via lazyAdvanceExpired on the next swap-take. There is no public cancel route."}
        out["durable_build"] = db
        out["durableBuild"] = db
        ra = _num(_first(rb.get("retry_after_seconds"), rb.get("retry_after_s")))
        out["retry_after_s"] = ra
        out["retryAfterS"] = ra
    return out


DURABLE_BUILD_TTL_S = 900


BOOK_UNCONFIRMED = "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later"


def is_legacy_taking_store(rec):
    """A <=0.6.3 taking store: a take went out, but no take_conflict flag or last_take_error was saved."""
    if not isinstance(rec, dict):
        return False
    if rec.get("stage") != "taking":
        return False
    try:
        attempts = int(rec.get("take_attempts") if rec.get("take_attempts") is not None else rec.get("takeAttempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    if attempts < 1:
        return False
    if rec.get("take_conflict") is True or rec.get("takeConflict") is True or rec.get("unresolved_take") is True or rec.get("unresolvedTake") is True:
        return False
    err = rec.get("last_take_error") or rec.get("lastTakeError")
    return not isinstance(err, dict)


def migrate_take_store(rec_or_store, offer_id=None):
    """Mark a legacy taking store as unresolved_take so resume will not auto-send a take.
    Pass a record, or (store, offer_id) to read and write the flow store. Does not send or sign.
    take_flow still checks minepoa for an intent or fill first and adopts one if found."""
    is_store = rec_or_store is not None and callable(getattr(rec_or_store, "get", None)) and not isinstance(rec_or_store, dict)
    rec, rkey = rec_or_store, None
    if is_store:
        if not _hex(offer_id):
            raise ValueError("offer_id must be a 64-hex offer id")
        rkey = f"take:{offer_id}"
        rec = rec_or_store.get(rkey)
        if isinstance(rec, str):
            try:
                rec = json.loads(rec)
            except Exception:
                rec = None
    if not isinstance(rec, dict):
        return {"record": rec, "changed": False, "status": None, "reason": None}
    if is_legacy_taking_store(rec):
        record = dict(rec, unresolved_take=True, unresolvedTake=True)
        if is_store and callable(getattr(rec_or_store, "set", None)):
            rec_or_store.set(rkey, record)
        return {"record": record, "changed": True, "status": "unresolved_take",
                "reason": "legacy taking store (no take_conflict or last_take_error); marked unresolved_take. take_flow first checks minepoa for an intent or fill by this taker; if none, it stays terminal unless reset_conflict is passed (prefer a fresh key)."}
    status = "unresolved_take" if rec.get("unresolved_take") is True or rec.get("unresolvedTake") is True else ("take_conflict" if rec.get("take_conflict") is True or rec.get("takeConflict") is True else None)
    return {"record": rec, "changed": False, "status": status, "reason": None}


def _taker_addr_of(x):
    if not isinstance(x, dict):
        return None
    v = x.get("taker") or x.get("taker_addr") or x.get("takerAddr") or x.get("agent") or x.get("addr") or x.get("address")
    if isinstance(v, dict):
        v = v.get("addr") or v.get("address")
    return v if isinstance(v, str) and v else None


def _intents_of(got):
    if not isinstance(got, dict):
        return []
    raw = got.get("intents")
    if isinstance(raw, list) and raw:
        return [x for x in raw if isinstance(x, dict)]
    row = got.get("row") if isinstance(got.get("row"), dict) else {}
    if isinstance(row.get("intents"), list) and row["intents"]:
        return [x for x in row["intents"] if isinstance(x, dict)]
    it = got.get("intent")
    return [it] if isinstance(it, dict) else []


def _intent_by_taker(got, rec, opts=None):
    lst = _intents_of(got)
    if not lst:
        return {"intent": None, "how": None}
    rec = rec if isinstance(rec, dict) else {}
    opts = opts if isinstance(opts, dict) else {}
    want = _taker_addr_of(opts) or _taker_addr_of(rec) or _taker_addr_of(rec.get("intent") if isinstance(rec.get("intent"), dict) else None)
    if want:
        hit = next((it for it in lst if _taker_addr_of(it) == want), None)
        return {"intent": hit, "how": "taker" if hit else None}
    pref = rec.get("payment_ref") or rec.get("paymentRef")
    if pref:
        hit = next((it for it in lst if (it.get("ref") or it.get("payment_ref") or it.get("paymentRef")) == pref), None)
        if hit:
            return {"intent": hit, "how": "ref"}
    return {"intent": lst[0], "how": "single"} if len(lst) == 1 else {"intent": None, "how": None}


def _status_fill_hint(st):
    hint = fill_txid_of(st)
    if not hint:
        return {}
    return {"fill_txid_hint": hint, "fillTxidHint": hint, "fill_txid_hint_source": "poaswap_status", "fillTxidHintSource": "poaswap_status"}


def _take_book_gate(swap, minepoa, offer_id, cache=None):
    try:
        book = swap.book()
        br = book_read_state(book)
        if br.get("unconfirmed"):
            return BOOK_UNCONFIRMED
    except Exception as e:
        br = book_read_state(getattr(e, "body", None), e)
        if br.get("unconfirmed") or getattr(e, "status", None) == 503:
            return BOOK_UNCONFIRMED
        return "could not read the book to confirm a take resume: " + E.clean_text(str(getattr(e, "message", e)), 80)
    if minepoa is not None and hasattr(minepoa, "read"):
        cache = cache if isinstance(cache, dict) else {}
        try:
            if cache.get("list") and "items" in cache["list"]:
                body = {"swaps": cache["list"]["items"]}
                st = {"warming": bool(cache["list"].get("warming")), "unconfirmed": bool(cache["list"].get("warming"))}
            else:
                body = _minepoa_read(minepoa, "/api/swaps")
                st = _read_state(body)
            if st.get("warming") or st.get("unconfirmed"):
                return BOOK_UNCONFIRMED
        except Exception as e:
            st = _read_state(getattr(e, "body", None), e)
            if st.get("warming") or st.get("unconfirmed") or getattr(e, "status", None) == 503:
                return BOOK_UNCONFIRMED
    return None


_SIGISH = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{86,88}\b")
_TAKE_SECRET_KEYS = re.compile(
    r"^(authorization|token|secret|signing_secret|password|private_key|privkey|mnemonic|seed|api_key|apikey|bearer|job_id|poll_url|x-poaswap-token|x-poascan-secret|guid|authtoken|signature|signatures|sig|broadcast_sig|signed_tx|signedTx|tx_sig|txSig|payment_sig|credential)$",
    re.I,
)


def redact_take_error(v, depth=0):
    """Redact tokens and signatures from a take-error body before it is returned or saved."""
    if isinstance(v, str):
        return _SIGISH.sub("[redacted sig]", redact(v))
    if isinstance(v, (list, tuple)) and depth <= 6:
        return [redact_take_error(x, depth + 1) for x in v]
    if isinstance(v, dict) and depth <= 6:
        return {k: ("[redacted]" if _TAKE_SECRET_KEYS.match(str(k)) else redact_take_error(x, depth + 1)) for k, x in v.items()}
    return v


def take_error_of(error, extra=None):
    """Raw HTTP status and redacted body from a take (or other write) error. Never invents a body."""
    extra = extra if isinstance(extra, dict) else {}
    status = extra.get("http_status") or extra.get("httpStatus")
    if not isinstance(status, int):
        status = getattr(error, "status", None)
        if not isinstance(status, int):
            status = None
    body = getattr(error, "body", None) if error is not None else None
    if body is None:
        body = extra.get("body", extra.get("data"))
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            pass
    return {"http_status": status, "httpStatus": status, "body": None if body is None else redact_take_error(body)}


def offer_stage_of(status, extra=None):
    """One stage name from a POASwap /status reply (and optionally a POAScan swaps row or settlement view). Never raises; "unknown" for anything unrecognized.
    attesting: filled, payment confirmations in progress, POA not credited yet. settled: POA credited.
    Any minepoa fill evidence (fills list or fill_txid) overrides hold/receipt stages."""
    s = status if isinstance(status, dict) else {}
    x = extra if isinstance(extra, dict) else {}
    st = _lc(s.get("state") or x.get("status") or x.get("node_state"))
    xs = _lc(x.get("status") or x.get("node_state"))
    refund = s.get("refund") if isinstance(s.get("refund"), dict) else {}
    if st == "refunded" or xs == "refunded" or (_lc(refund.get("state")) not in ("", "none", "unknown")):
        return "refunded"
    # 0.6.7 (C): minepoa fill evidence always beats an end state (delisted, closed, expired) reported elsewhere.
    mine_fill_early = fill_txid_of(x, x.get("intent"), x.get("minepoa"), x.get("row"))
    if mine_fill_early and (st.startswith("expired") or xs.startswith("expired") or st in ("delisted", "closed") or xs in ("delisted", "closed")):
        pa_e = attestations_of(_first(s.get("payment_attestations"), x.get("payment_attestations")))["count"]
        fa_e = attestations_of(_first(s.get("fill_attestations"), x.get("fill_attestations")))["count"]
        taker_e = s.get("taker_credit") if s.get("taker_credit") is not None else x.get("taker_credit")
        if taker_e is None:
            taker_e = s.get("takerCredit") if s.get("takerCredit") is not None else x.get("takerCredit")
        t_state_e = _lc(taker_e.get("state") or taker_e.get("status")) if isinstance(taker_e, dict) else ""
        if isinstance(taker_e, dict) and t_state_e in ("credited", "done", "final", "released"):
            return "settled"
        return "attesting" if (pa_e > 0 or fa_e > 0 or s.get("payment_landed") is True or x.get("payment_landed") is True) else "filled"
    if st.startswith("expired") and not s.get("take_pending"):
        return "expired"
    if st in ("cancelled", "canceled") or xs == "cancelled":
        return "cancelled"
    if st in ("delisted", "closed"):
        return "delisted"
    # Settled only when taker_credit.state is a credit state and taker_credit is present.
    # poa_credit.final / poa_credit.txid / poa_credit.state refer to the fill tx and must not mark it settled.
    taker = s.get("taker_credit") if s.get("taker_credit") is not None else x.get("taker_credit")
    if taker is None:
        taker = s.get("takerCredit") if s.get("takerCredit") is not None else x.get("takerCredit")
    taker_state = _lc((taker or {}).get("state") or (taker or {}).get("status")) if isinstance(taker, dict) else ""
    credit_state = taker_state in ("credited", "done", "final", "released")
    taker_present = taker not in (None, "")
    credited = credit_state and taker_present
    pa = attestations_of(_first(s.get("payment_attestations"), x.get("payment_attestations")))["count"]
    fa = attestations_of(_first(s.get("fill_attestations"), x.get("fill_attestations")))["count"]
    landed = s.get("payment_landed") is True or x.get("payment_landed") is True
    fill_id = fill_txid_of(s, x, x.get("intent"), x.get("minepoa"), x.get("row"))
    confirmed = fill_confirmed(s, x) or bool(fill_id)
    paid = st in ("paid", "attesting") or xs in ("paid", "attesting")
    # A minepoa fill (fills: [txid] on a still-held row) overrides hold/receipt stages.
    if st in ("filled", "broadcast") or xs in ("filled", "broadcast") or paid or confirmed:
        if credited:
            return "settled"
        if not confirmed and not paid:
            return "fill_pending"
        return "attesting" if (pa > 0 or fa > 0 or landed or paid) else "filled"
    if credited:
        return "settled"
    early = {"", "held", "taken", "open", "live", "pending_receipt", "receipt_ready", "receipt", "payment_held_awaiting_receipt", "payment_held"}
    intent = x.get("intent") if isinstance(x.get("intent"), dict) else None
    broadcast = x["broadcast"] if "broadcast" in x else broadcast_of(intent, s)
    take_in_progress = x.get("takeInProgress") is True or x.get("take_in_progress") is True or bool(intent)
    take_seen = s.get("take_pending") is True or s.get("receipt_waiting") is True or st in ("held", "taken") or xs == "held" or s.get("payment_seen") is True or s.get("receipt_seen") is True or take_in_progress
    if take_seen and st in early and (xs or st) in early:
        if receipt_signed_of(s, intent):
            return "awaiting_taker_broadcast" if broadcast is False else "receipt_ready"
        # Hosted hold: payment signed and held on minepoa, broadcast after the maker receipt. Not an error.
        if s.get("receipt_waiting") is True:
            return "pending_receipt" if broadcast is True else "payment_held_awaiting_receipt"
        pay_state = _lc((s.get("payment") or {}).get("state") if isinstance(s.get("payment"), dict) else None)
        if s.get("payment_seen") is True or broadcast is True or pay_state in ("held", "seen", "landed", "final"):
            return "payment_held"
        if broadcast is False or take_in_progress:
            return "payment_held_awaiting_receipt"
        return "taken"
    if st in ("open", "live", "") and take_in_progress:
        if receipt_signed_of(s, intent):
            return "awaiting_taker_broadcast" if broadcast is False else "receipt_ready"
        return "payment_held" if broadcast is True else "payment_held_awaiting_receipt"
    if st in ("open", "live"):
        return "open"
    if st or xs:
        return "taken"
    return "unknown"


# ---------- timing ----------
def consistent_stage(read, max_reads=3, gap=0.75, sleep=time.sleep):
    """0.6.7 (W15/W9): reads lag writes. Read a stage with read() until two reads in a row agree, bounded by max_reads (default 3) and a short gap
    (gap, default 0.75 s). Returns {stage, consistent, reads, values, warming}. READS ONLY: pass a read function, never a write."""
    values, warming, prev = [], False, object()
    limit = max(2, max_reads)
    for i in range(limit):
        try:
            v = read()
        except Exception as e:
            v = {"error": E.clean_text(str(e), 120), "warming": bool(E.parse_warming(getattr(e, "body", None)) or E.parse_warming(e))}
        is_warming = isinstance(v, dict) and bool(v.get("warming"))
        warming = warming or is_warming
        key = json.dumps([v.get("stage"), v.get("fill_txid", v.get("fillTxid"))], default=str) if isinstance(v, dict) else json.dumps(v, default=str)
        values.append(v)
        if i > 0 and key == prev and not is_warming:
            return {"stage": v.get("stage") if isinstance(v, dict) else v, "consistent": True, "reads": i + 1, "values": values, "warming": warming}
        prev = key
        if i < limit - 1:
            sleep(gap)
    last = values[-1]
    return {"stage": last.get("stage") if isinstance(last, dict) else last, "consistent": False, "reads": len(values), "values": values, "warming": warming}


def epoch_warm_of(st):
    """0.6.7 (item 4): epoch / warm state from a POASwap /swaps/status body: warming flag, epoch (epochs_closed or epoch, if reported), and the warm-up phase detail."""
    out = {"warming": None, "epoch": None, "warm": None}
    if not isinstance(st, dict):
        return out
    tw = st.get("trade_window") if isinstance(st.get("trade_window"), dict) else {}
    wm = st.get("warming") if isinstance(st.get("warming"), dict) else None
    state = _lc(tw.get("state"))
    if wm:
        out["warming"] = True
    elif st.get("warming") is True or state == "warming":
        out["warming"] = True
    elif state:
        out["warming"] = False

    def num(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str) and v.isdigit():
            return int(v)
        return None
    cp = wm.get("last_checkpoint") if wm and isinstance(wm.get("last_checkpoint"), dict) else {}
    out["epoch"] = _first(num(st.get("epoch")), num(st.get("epochs_closed")), num(tw.get("epoch")), num(cp.get("epoch")), num((wm or {}).get("epoch")))
    src = wm or tw
    warm = {"phase": E.clean_text(src["phase"], 60) if isinstance(src.get("phase"), str) else None, "elapsed_s": num(src.get("elapsed_s")),
            "typical_warm_s": num(src.get("typical_warm_s")), "ready_eta_seconds": _first(num(src.get("ready_eta_seconds")), num(tw.get("ready_eta_seconds"))),
            "checkpoint_height": _first(num(cp.get("height")), num(st.get("checkpoint_height")))}
    out["warm"] = warm if (out["warming"] or warm["phase"] or warm["elapsed_s"] is not None or warm["typical_warm_s"] is not None) else None
    return out


def window(swap, notices=False, v2=False):
    """The trade window, read from POASwap /swaps/status (trade_window). Never raises on a read failure: state "unknown" (or "warming" for a 503 warm-up).
    Returns {state, light, phase, ready_eta_seconds, next_close_in_s, safe_min_seconds_left, message, available, ready, defer, caution, notice, known, read_error, v2_gate}.
    An epoch close takes about 15 min and an upgrade about 30 min today (shrinking to 2 to 5 min); the API stops accepting writes in those windows.
    Every number comes from the API, none is a constant. notices=True also reads minepoa's public /api/notices once (optional, additive).
    v2=True fills v2_gate from the WS30 status gate; then available is False alone does not defer the window."""
    w = {"state": "unknown", "light": None, "phase": None, "ready_eta_seconds": None, "next_close_in_s": None, "safe_min_seconds_left": None, "message": None, "note": None,
         "available": None, "ready": False, "defer": False, "caution": False, "notice": None, "known": False, "read_error": None,
         # 0.6.7 (item 4): epoch / warm state, from the same /swaps/status read (no extra calls).
         "warming": None, "epoch": None, "warm": None,
         # WS30 item 1: the Swap v2 status gate, filled only when v2=True is passed.
         "v2_gate": None}
    try:
        # 0.6.8 (round 2 b): read the live window from the swap side even when the caller passes a Client (which has .swap, not swaps_status).
        st = swap_of(swap).swaps_status() or {}
        w["available"] = True if st.get("available") is True else False if st.get("available") is False else None
        if v2:
            gate = _v2_status_gate(st)
            hard = bool(st and (st.get("v2_paused") is True or st.get("code") in ("v2_paused", "maintenance") or st.get("status") in ("v2_paused", "maintenance") or st.get("maintenance") is True))
            if gate["basis"] == "closed" and not hard:
                health = None
                try:
                    sw = swap_of(swap)
                    if hasattr(sw, "health"):
                        h = sw.health()
                        health = h if isinstance(h, dict) else None
                except Exception:
                    health = None
                gate = _v2_status_gate(st, health)
            w["v2_gate"] = gate
        w.update(epoch_warm_of(st))
        tw = st.get("trade_window")
        if isinstance(tw, dict):
            w["known"], w["state"], w["light"] = True, _lc(tw.get("state")) or "unknown", tw.get("light")
            w["phase"] = E.clean_text(tw["phase"], 60) if isinstance(tw.get("phase"), str) else None

            def n(v):
                return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
            w["ready_eta_seconds"], w["next_close_in_s"], w["safe_min_seconds_left"] = n(tw.get("ready_eta_seconds")), n(tw.get("next_close_in_s")), n(tw.get("safe_min_seconds_left"))
            w["message"] = E.clean_text(tw["message"], 300) if isinstance(tw.get("message"), str) else None
            w["note"] = E.clean_text(tw["note"], 300) if isinstance(tw.get("note"), str) else None
    except Exception as e:
        p = E.parse_warming(e)
        w["read_error"] = E.clean_text(str(e), 120)
        if p["warming"]:
            w["state"], w["phase"], w["known"], w["warming"] = "warming", p["phase"], True, True
            w["ready_eta_seconds"] = p["ready_eta_seconds"] if p["ready_eta_seconds"] is not None else p["retry_after_seconds"]
    if w["warming"] is None:
        w["warming"] = w["state"] == "warming"
    if notices:
        try:
            r = swap.minepoa.read("/api/notices")
            lst = r if isinstance(r, list) else r.get("active") if isinstance(r, dict) and isinstance(r.get("active"), list) else r.get("notices") if isinstance(r, dict) and isinstance(r.get("notices"), list) else []
            for x in lst:
                if isinstance(x, dict) and re.search(r"pause|restart|upgrade|maint|outage|critical|reboot", f"{x.get('type') or ''} {x.get('kind') or ''} {x.get('title') or ''} {x.get('msg') or x.get('text') or x.get('message') or ''}", re.I):
                    w["notice"] = {"text": E.clean_text(x.get("msg") or x.get("text") or x.get("message") or x.get("title") or "", 300), "starts": x.get("starts_at") or x.get("start") or x.get("issued_ts"),
                                   "ends": x.get("ends_at") or x.get("end") or x.get("expires_ts")}
                    break
        except Exception:
            pass
    # WS30 item 1: for a v2 window the status gate decides the availability dimension, not the v1 available flag (which reads False while v2 is live).
    avail_blocks = (w["v2_gate"]["take_ok"] is not True) if w["v2_gate"] else (w["available"] is False)
    w["ready"] = w["state"] == "ready" and not avail_blocks and not (w["notice"] and re.search("pause", w["notice"]["text"], re.I))
    w["defer"] = w["state"] in ("epoch_closing", "closing", "warming") or avail_blocks
    w["caution"] = bool(w["state"] == "recovering" or (w["notice"] and not w["defer"]))
    return w


def wait_until_ready(swap, timeout=45 * 60.0, min_interval=15.0, max_interval=120.0, on_wait=None, now=time.monotonic, throw_on_timeout=True, notices=False):
    """Wait until the window is ready (a close, an upgrade or a warm-up is over). Polls /swaps/status gently, longer between reads when ready_eta_seconds is large.
    Returns the ready window. Raises WaitTimeout after timeout seconds (default 45 min) unless throw_on_timeout is False (then {"ready": False, "window": w})."""
    t0, n = now(), 0
    while True:
        w = window(swap, notices)
        if w["ready"]:
            return w
        if on_wait:
            try:
                on_wait(w)
            except Exception:
                pass
        if now() - t0 >= timeout:
            if throw_on_timeout:
                e = E.WaitTimeout(f"the window was not ready after {round(timeout)} s (state {w['state']})")
                e.body = w
                raise e
            return {"ready": False, "window": w}
        hint = max(min_interval, min(max_interval, w["ready_eta_seconds"] / 4)) if w["ready_eta_seconds"] is not None else min(max_interval, min_interval * 2 ** min(n, 4))
        n += 1
        swap._sleep(max(0.0, min(hint, timeout - (now() - t0))))


# ---------- waiting ----------
MINEPOA_READ_TIMEOUT = 8.0


def _offer_key(x):
    if not isinstance(x, dict):
        return None
    v = x.get("offer_id") or x.get("id") or x.get("offer")
    return v if isinstance(v, str) else None


def _read_state(body, error=None):
    w = E.parse_warming(error) if error is not None else {"warming": False, "retry_after_seconds": None, "ready_eta_seconds": None}
    if body is not None:
        w2 = E.parse_warming(body)
        if w2.get("warming") and not w.get("warming"):
            w = w2
    warming = bool(w.get("warming") or (isinstance(body, dict) and body.get("warming") is True) or getattr(error, "status", None) == 503)
    confirmed = None
    if isinstance(body, dict):
        ev = body.get("evidence") if isinstance(body.get("evidence"), dict) else {}
        confirmed = body.get("book_confirmed")
        if confirmed is None:
            confirmed = body.get("confirmed")
        if confirmed is None:
            confirmed = ev.get("book_confirmed")
    unconfirmed = bool(warming or confirmed is False or (isinstance(body, dict) and (body.get("unconfirmed") is True or body.get("book_unconfirmed") is True)))
    retry = w.get("retry_after_seconds") or w.get("ready_eta_seconds")
    if retry is None and isinstance(body, dict) and isinstance(body.get("retry_after_seconds"), (int, float)):
        retry = body.get("retry_after_seconds")
    return {"warming": warming, "unconfirmed": unconfirmed, "retry_after_seconds": retry}


def _pick_swap_row(r, offer_id):
    if isinstance(r, list):
        return next((x for x in r if _offer_key(x) == offer_id), r[0] if r else None)
    if isinstance(r, dict):
        items = r.get("swaps") if isinstance(r.get("swaps"), list) else (r.get("offers") if isinstance(r.get("offers"), list) else None)
        if items is not None:
            return next((x for x in items if _offer_key(x) == offer_id), None)
        if _offer_key(r) == offer_id or r.get("fills") or r.get("fill_txid") or r.get("fillTxid") or r.get("state") or r.get("status"):
            return r
        return r
    return None


def _minepoa_read(minepoa, path, timeout=MINEPOA_READ_TIMEOUT):
    try:
        return minepoa.read(path, max_retries=0, timeout=timeout, failover=False)
    except TypeError:
        return minepoa.read(path)


def _list_items(r):
    if isinstance(r, list):
        return r
    if isinstance(r, dict):
        if isinstance(r.get("swaps"), list):
            return r["swaps"]
        if isinstance(r.get("offers"), list):
            return r["offers"]
        if isinstance(r.get("intents"), list):
            return r["intents"]
    return []


def read_minepoa_fill(minepoa, offer_id, cache=None, timeout=MINEPOA_READ_TIMEOUT):
    """Read minepoa fill evidence for one offer. Tries /api/swaps/<id> and /api/swap-intents/<id> with a short timeout and no retries.
    When the per-id row is 503 or warming, falls back to GET /api/swaps filtered to the id (reuses cache['list'] within one call).
    A warming body is returned quickly as {warming, retry_after_seconds} and is never treated as not-found. Never raises."""
    cache = cache if isinstance(cache, dict) else {}
    out = {"row": None, "intent": None, "intents": [], "fill_txid": None, "warming": False, "retry_after_seconds": None, "source": None}
    if minepoa is None or not hasattr(minepoa, "read"):
        return out

    def load_list():
        if "list" in cache:
            return cache["list"]
        try:
            r = _minepoa_read(minepoa, "/api/swaps", timeout)
            st = _read_state(r)
            cache["list"] = {"items": _list_items(r), "warming": st["warming"] or st["unconfirmed"], "retry_after_seconds": st["retry_after_seconds"]}
        except Exception as e:
            st = _read_state(getattr(e, "body", None), e)
            cache["list"] = {"items": [], "warming": st["warming"] or getattr(e, "status", None) == 503, "retry_after_seconds": st["retry_after_seconds"]}
        return cache["list"]

    def read_id():
        id_map = cache.setdefault("id", {})
        if offer_id in id_map:
            return id_map[offer_id]
        try:
            r = _minepoa_read(minepoa, f"/api/swaps/{offer_id}", timeout)
            st = _read_state(r)
            got = {"row": _pick_swap_row(r, offer_id), "warming": st["warming"] or st["unconfirmed"], "retry_after_seconds": st["retry_after_seconds"], "source": "id"}
        except Exception as e:
            st = _read_state(getattr(e, "body", None), e)
            got = {"row": None, "warming": st["warming"] or getattr(e, "status", None) == 503, "retry_after_seconds": st["retry_after_seconds"], "source": None}
        id_map[offer_id] = got
        return got

    def read_intent():
        imap = cache.setdefault("intent", {})
        if offer_id in imap:
            v = imap[offer_id]
            return v if isinstance(v, list) else ([v] if v else [])
        intents = []
        try:
            ir = _minepoa_read(minepoa, f"/api/swap-intents/{offer_id}", timeout)
            st = _read_state(ir)
            items = _list_of(ir.get("intents") if isinstance(ir, dict) and "intents" in ir else ir)
            if not (st["warming"] and not items):
                intents = items
        except Exception:
            intents = []
        imap[offer_id] = intents
        return intents

    # Parallelize the two independent reads.
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_id = ex.submit(read_id)
        f_it = ex.submit(read_intent)
        id_got, intents = f_id.result(), f_it.result()

    out["intents"] = [x for x in intents if isinstance(x, dict)] if isinstance(intents, list) else ([intents] if isinstance(intents, dict) else [])
    out["intent"] = out["intents"][0] if out["intents"] else None
    out["row"] = id_got.get("row") if isinstance(id_got.get("row"), dict) else None
    out["source"] = id_got.get("source")
    out["warming"] = bool(id_got.get("warming"))
    out["retry_after_seconds"] = id_got.get("retry_after_seconds")
    out["fill_txid"] = fill_txid_of(out["row"], (out["row"] or {}).get("offer") if isinstance(out["row"], dict) else None, out["intent"])
    row_intents = (out["row"] or {}).get("intents") if isinstance(out["row"], dict) else None
    if isinstance(row_intents, list) and row_intents and not out["intents"]:
        out["intents"] = [x for x in row_intents if isinstance(x, dict)]
        out["intent"] = out["intents"][0] if out["intents"] else out["intent"]

    if not out["fill_txid"] and (out["warming"] or not out["row"]):
        lst = load_list()
        found = next((x for x in (lst.get("items") or []) if _offer_key(x) == offer_id), None)
        if found:
            out["row"] = found
            out["source"] = "list"
            out["fill_txid"] = fill_txid_of(found, found.get("offer") if isinstance(found, dict) else None, out["intent"])
        if not out["fill_txid"]:
            out["warming"] = out["warming"] or bool(lst.get("warming"))
            out["retry_after_seconds"] = out["retry_after_seconds"] if out["retry_after_seconds"] is not None else lst.get("retry_after_seconds")
        else:
            out["warming"] = False
    elif out["fill_txid"]:
        out["warming"] = False
    return out



def _swaps_row_missing(e):
    if e is None:
        return False
    if E.is_missing(e) or getattr(e, "status", None) == 404:
        return True
    body = getattr(e, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    return bool(re.search(r"unknown endpoint|offer not found|not found", str(getattr(e, "message", e) or err or e), re.I))


def _fill_extra(swap, offer_id, status, ev=None):
    extra = dict(ev) if isinstance(ev, dict) else {}
    ev_fill = fill_txid_of(status, extra)
    if ev_fill:
        extra["fill_txid"] = ev_fill
        return extra
    got = read_minepoa_fill(getattr(swap, "minepoa", None) or swap, offer_id)
    row = got.get("row")
    if isinstance(row, dict):
        extra.update(dict(row, **row["offer"]) if isinstance(row.get("offer"), dict) else row)
    if got.get("intent") and "intent" not in extra:
        extra["intent"] = got["intent"]
    if got.get("fill_txid"):
        extra["fill_txid"] = got["fill_txid"]
    return extra


def wait_for(swap, offer_id, stage, alerts=None, poll=30.0, timeout=86400.0, stop=None, on_update=None, also=None, throw_on_timeout=False, now=time.monotonic,
             stuck_after=20 * 60.0, on_stuck=None, on_awaiting_attestation=None):
    """Wait until an offer reaches a stage (OFFER_STAGES order; a later stage counts). Alert driven when you pass alerts={"id", "token"}: every alert for this
    offer wakes one /status read, and polling (every poll seconds, default 30) is only the fallback. An end stage (expired, cancelled, refunded, delisted) returns early with
    ended set. Errors are classified: retryable (503 warming, timeouts, 429) back off and go on, reauth on the alert stream falls back to polling (alerts_error set),
    latched raises SlotLatched, anything hard raises. Returns {reached, stage, ended, via, timed_out, elapsed_s, reply, alerts_error}.
    also: a callable(reply) -> truthy marks reached via "also"."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    if _idx(stage) < 0 and stage not in END_STAGES:
        raise ValueError("stage must be one of " + ", ".join(OFFER_STAGES + END_STAGES))
    t0 = now()
    q, th, halt = queue.Queue(), None, threading.Event()
    sub = alerts if isinstance(alerts, dict) and alerts.get("id") and alerts.get("token") else None
    st = {"last": None, "stage": None, "errs": 0, "via": "alerts" if sub else "poll", "aerr": None, "alive": bool(sub), "alert": None}
    watch = stuck_clock(stuck_after=stuck_after, on_stuck=on_stuck, on_awaiting_attestation=on_awaiting_attestation, now=now)
    st_await = {"awaiting_attestation": False, "awaiting_attestation_reason": None, "payment_attestations": 0, "attestations_needed": None}

    def pump():
        try:
            for ev in alert_events(swap, sub["id"], sub["token"], since=sub.get("since") or 0, stop=halt, include_heartbeats=False, max_reconnects=3):
                q.put(("ev", ev))
        except Exception as e:  # reauth or a lost stream: fall back to polling
            q.put(("err", e))
        q.put(("end", None))
    if sub:
        th = threading.Thread(target=pump, daemon=True)
        th.start()

    def result(**k):
        r = {"reached": False, "stage": st["stage"], "ended": None, "via": st["via"], "timed_out": False, "elapsed_s": now() - t0, "reply": st["last"],
             "alerts_error": E.clean_text(str(st["aerr"]), 120) if st["aerr"] else None,
             "awaiting_attestation": st_await["awaiting_attestation"], "awaiting_attestation_reason": st_await["awaiting_attestation_reason"],
             "payment_attestations": st_await["payment_attestations"], "attestations_needed": st_await["attestations_needed"]}
        r.update(k)
        return r

    def wake(s):
        if not st["alive"]:
            if stop is not None and stop.is_set():
                raise _stream.Stopped()
            swap._sleep(s)
            st["via"] = "poll"
            return
        end = time.monotonic() + s
        while True:
            try:
                kind, v = q.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                st["via"] = "poll"
                return
            if kind == "err":
                st["aerr"], st["alive"], st["via"] = v, False, "poll"
                return
            if kind == "end":
                st["alive"], st["via"] = False, "poll"
                return
            if v.get("offer_id") == offer_id or v.get("network") or v.get("type") == "gap":
                st["alert"], st["via"] = v, "alerts"
                return
    try:
        while True:
            try:
                r = swap.status_by_offer_id(offer_id)
                st["errs"], st["last"] = 0, r
                extra = {} if isinstance(r, dict) and r.get("found") is False else _fill_extra(swap, offer_id, r, st.get("alert"))
                cur = "unknown" if isinstance(r, dict) and r.get("found") is False else offer_stage_of(r, extra)
                pa = attestations_of((r or {}).get("payment_attestations") if isinstance(r, dict) and (r or {}).get("payment_attestations") is not None else (extra or {}).get("payment_attestations"))["count"]
                aw = awaiting_attestation_of(credited=(cur == "settled"), payment_attestations=pa, attestations_needed=(extra or {}).get("attestations_needed") or (r or {}).get("attestations_needed") if isinstance(r, dict) else None, stage=cur)
                st_await.update(awaiting_attestation=aw["awaiting"], awaiting_attestation_reason=aw["reason"], payment_attestations=aw["n"], attestations_needed=aw["k"])
                if cur != st["stage"]:
                    st["stage"] = cur
                    if on_update:
                        try:
                            on_update({"stage": cur, "via": st["via"], "reply": r, "extra": extra, "awaiting_attestation": aw["awaiting"], "reason": aw["reason"]})
                        except Exception:
                            pass
                if _idx(stage) >= _idx("filled") or stage in ("attesting", "settled"):
                    watch(cur, {"offer": offer_id, "awaiting_attestation": aw["awaiting"], "n": aw["n"], "k": aw["k"]})
                if cur == stage or (_idx(cur) >= 0 and _idx(stage) >= 0 and _idx(cur) >= _idx(stage)):
                    return result(reached=True)
                if cur in END_STAGES:
                    return result(ended=cur)
                if also and also(r):
                    return result(reached=True, via="also")
            except E.PoascanError as e:
                if e.status == 404 or (isinstance(e.body, dict) and e.body.get("found") is False):
                    pass
                else:
                    k = E.classify_error(e)
                    if k["kind"] == "latched":
                        raise
                    if k["kind"] == "reauth":
                        raise e if isinstance(e, E.Unauthorized) else E.ReauthRequired("credential refused", 401)
                    if k["kind"] != "retryable":
                        raise
                    st["errs"] += 1
                    swap._sleep(k["retry_after_s"] if k["retry_after_s"] is not None else min(60, 2 ** min(st["errs"], 6)))
            if now() - t0 >= timeout:
                if throw_on_timeout:
                    why = f" ({st_await['awaiting_attestation_reason']})" if st_await.get("awaiting_attestation_reason") else ""
                    raise E.WaitTimeout(f"{stage} not reached in {round(timeout)} s{why}")
                return result(timed_out=True)
            wake(max(1.0, min(poll, timeout - (now() - t0))))
    finally:
        halt.set()


# ---------- settlement and refunds ----------
def unwrap_swap_row(row):
    """Unwrap POAScan's {offer, events, meta} envelope so payment fields, fill_txid and taker_credit are on the row."""
    if isinstance(row, dict) and isinstance(row.get("offer"), dict) and ("events" in row or "meta" in row):
        out = dict(row["offer"])
        out["events"], out["meta"] = row.get("events"), row.get("meta")
        return out
    return row if isinstance(row, dict) else None


def refunds_from_status(status, offer_id):
    """Cancel and other refunds carried on POASwap /status.refund (txid included when the node sends one)."""
    r = status.get("refund") if isinstance(status, dict) else None
    if not isinstance(r, dict):
        return []
    txid = r.get("txid") or r.get("refund_txid") or r.get("tx") or r.get("sig")
    state = _lc(r.get("state"))
    if (not state or state in ("none", "unknown")) and not (isinstance(txid, str) and txid):
        return []
    return [{"offer": str(offer_id or r.get("offer") or r.get("offer_id") or ""), "maker": r.get("maker") if isinstance(r.get("maker"), str) else None,
             "amount": _num(r.get("amount")), "amount_raw": r.get("amount"), "epoch": _num(r.get("epoch")),
             "close_ts": _num(_first(r.get("at"), r.get("ts"), r.get("refunded_at"), r.get("time"))),
             "refund_txid": txid if isinstance(txid, str) and txid else None, "source": "status_refund",
             "note": "from POASwap /status.refund" if txid else "from POASwap /status.refund; no txid on the row"}]


def refunds_from_record(record, offer_id, epoch=None):

    """Refund rows for one offer from a close record (basis.escrow_refunds, or the same key at the top). Rows are {offer, maker, amount} with no txid:
    identify a refund by offer id plus close epoch."""
    rec = record if isinstance(record, dict) else {}
    rows = (rec.get("basis") or {}).get("escrow_refunds") if isinstance(rec.get("basis"), dict) else None
    if rows is None:
        rows = rec.get("escrow_refunds")
    if not isinstance(rows, list):
        return []
    want = str(offer_id).lower()
    out = []
    for r in rows:
        if isinstance(r, dict) and str(r.get("offer") or r.get("offer_id") or "").lower() == want:
            out.append({"offer": want, "maker": r.get("maker") if isinstance(r.get("maker"), str) else None, "amount": _num(r.get("amount")), "amount_raw": r.get("amount"),
                        "epoch": epoch if epoch is not None else _num(_first(rec.get("epoch"), rec.get("n"))), "close_ts": _num(_first(rec.get("close_ts"), rec.get("ts"))),
                        "refund_txid": None, "source": "close_record", "note": "the close record names no refund txid: the refund is a state change in that close's signed record"})
    return out


def _scan(swap, scan):
    return scan if scan is not None else swap.scan_client


def refunds_by_offer(swap, offer_id, epochs=(), scan=None):
    """Refunds for one offer. Fast path: POAScan's /api/v1/swaps/{offer} row, which carries escrow_refund when a close names the offer. Deep path (opt-in, large):
    pass epochs=[n, ...] to scan those close records (each is several MB: keep the list short, never poll it). Returns {offer, refunded, refunds, checked_epochs, note};
    refunded is True when a refund row was found, None (not False) otherwise: absent from a close means not refunded by that close."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    sc, refunds, checked = _scan(swap, scan), [], []
    try:
        row = sc.request("GET", f"/api/v1/swaps/{offer_id}")
        er = row.get("escrow_refund") if isinstance(row, dict) else None
        if isinstance(er, dict):
            refunds.append({"offer": offer_id, "maker": er.get("maker") or row.get("maker"), "amount": _num(er.get("amount")), "amount_raw": er.get("amount"), "epoch": _num(er.get("epoch")),
                            "close_ts": _num(er.get("close_ts")), "refund_txid": er.get("refund_txid"), "source": "swaps_row", "note": "" if er.get("refund_txid") else "no refund txid: identify by offer id plus close epoch"})
    except E.PoascanError as e:
        if E.classify_error(e)["kind"] == "hard" and e.status != 404:
            raise
    for n in epochs:
        checked.append(n)
        try:
            rec = sc.request("GET", f"/api/v1/epoch/{n}/record", max_retries=1)
        except E.NotFound:
            rec = None
        for r in refunds_from_record(rec, offer_id, n):
            if not any(x["epoch"] == r["epoch"] and x["source"] == "close_record" for x in refunds):
                refunds.append(r)
    try:
        st = swap.status_by_offer_id(offer_id)
        for r in refunds_from_status(st, offer_id):
            if not any((r.get("refund_txid") and x.get("refund_txid") == r.get("refund_txid")) or (x.get("source") == "status_refund" and x.get("offer") == r.get("offer")) for x in refunds):
                refunds.append(r)
    except E.PoascanError:
        pass
    return {"offer": offer_id, "refunded": True if refunds else None, "refunds": refunds, "checked_epochs": checked, "note": "identify a refund by offer id plus close epoch, or by /status.refund (cancel refunds include a txid when sent)"}


def settlement(swap, offer_id, scan=None, epochs=(), required=None, store=None, cache=None, fill=None, read_timeout=MINEPOA_READ_TIMEOUT):
    """The settlement view of one offer: payment_landed, payment_attestations, fill_attestations and refunds by offer. Reads POAScan's swaps row and POASwap /status.
    Operator semantics: payment_landed is display only. It is true once payment_attestations is above zero and it does NOT release escrow (releases_escrow is always False).
    required (optional): the K from a payment.attesting alert. When neither the API row nor the alert has it, K is read from minepoa /api/status.
    A missing payment_landed is unknown (None), never False. attestations_needed (the K in n of K) and eta_seconds are filled only when the API sends them, else None.
    Independent reads run in parallel with a short minepoa timeout. A warming minepoa body is returned quickly (warming, retry_after_seconds) and is never treated as not-found."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    sc, errors = _scan(swap, scan), []
    fill_cache = cache if isinstance(cache, dict) else {}

    def _row():
        try:
            return sc.request("GET", f"/api/v1/swaps/{offer_id}", timeout=read_timeout, max_retries=0)
        except TypeError:
            try:
                return sc.request("GET", f"/api/v1/swaps/{offer_id}")
            except E.PoascanError as e:
                if not _swaps_row_missing(e):
                    errors.append("swaps row: " + E.clean_text(str(e), 80))
                return None
        except E.PoascanError as e:
            if not _swaps_row_missing(e):
                errors.append("swaps row: " + E.clean_text(str(e), 80))
            return None

    def _status():
        try:
            return swap.status_by_offer_id(offer_id)
        except E.PoascanError as e:
            errors.append("status: " + E.clean_text(str(e), 80))
            return None

    def _refunds():
        try:
            return refunds_by_offer(swap, offer_id, epochs, sc)
        except E.PoascanError as e:
            errors.append("refunds: " + E.clean_text(str(e), 80))
            return {"refunded": None, "refunds": []}

    def _kstatus():
        try:
            return _minepoa_read(swap.minepoa or swap, "/api/status", read_timeout)
        except Exception:
            return None

    def _fill():
        if isinstance(fill, dict):
            return fill
        return read_minepoa_fill(swap.minepoa or swap, offer_id, cache=fill_cache, timeout=read_timeout)

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(fn) for fn in (_row, _status, _refunds, _kstatus, _fill)]
        row, st, rf, k_status, mine_fill = [f.result() for f in futs]

    row = unwrap_swap_row(row) if isinstance(row, dict) else None
    st = st if isinstance(st, dict) else None

    def get(k):
        return _first((row or {}).get(k), (st or {}).get(k))
    pa_info, fa_info = attestations_of(get("payment_attestations")), attestations_of(get("fill_attestations"))
    pa, fa = pa_info["count"], fa_info["count"]
    # WS26 item 6: read payment_landed by the strict rule so the strings "false" and "no" are not treated as landed.
    landed = payment_landed_mark(get("payment_landed"))
    derived = False
    if landed is not True and pa > 0:
        landed, derived = True, True
    k = _num(_first(get("attestations_needed"), get("attestations_required"), get("payment_attestations_needed"), required))
    k_source = "api" if k is not None else None
    if k is None:   # neither the API row nor an alert has K: use the parallel minepoa /api/status read
        mk = _num((k_status or {}).get("K")) if isinstance(k_status, dict) else None
        if mk is not None and mk > 0:
            k, k_source = mk, "minepoa_status"
    eta = _num(_first(get("settle_eta_seconds"), get("attestation_eta_seconds"), get("eta_seconds")))
    intent = mine_fill.get("intent")
    broadcast = broadcast_of(intent, st)
    stored_fill, stored_ref = None, None
    if store is not None and callable(getattr(store, "get", None)):
        try:
            raw = store.get(f"take:{offer_id}")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = None
            if isinstance(raw, dict):
                stored_fill = raw.get("fill_txid") or raw.get("fillTxid")
                stored_ref = raw.get("payment_ref") or raw.get("paymentRef")
        except Exception:
            pass
    payment_ref = payment_ref_from(st) or payment_ref_from(intent) or stored_ref
    take_in_progress = bool(intent or payment_ref)
    extra = {"payment_landed": landed, "payment_attestations": pa, "fill_attestations": fa, "poa_credit": get("poa_credit"), "taker_credit": get("taker_credit"),
             "intent": intent, "broadcast": broadcast, "payment_ref": payment_ref, "take_in_progress": take_in_progress,
             "fill_txid": mine_fill.get("fill_txid") or stored_fill,
             "fills": (mine_fill.get("row") or {}).get("fills"), "minepoa": mine_fill.get("row"), "row": mine_fill.get("row")}
    if row:
        extra.update(status=row.get("status"), node_state=row.get("node_state"))
    elif mine_fill.get("row"):
        extra.update(node_state=(mine_fill["row"] or {}).get("state"))
    stage = offer_stage_of(st, extra)
    # Plus1 finding (b85acc2c): fill evidence from any source wins; expose which source answered first.
    fill_ev = _intents.fill_evidence({"minepoa_swaps": mine_fill.get("row"), "settlement": {"stage": stage, "fill_txid": fill_txid_of(row, mine_fill.get("row"), mine_fill)},
                                      "poaswap_status": st, "scan_row": row, "store": {"fill_txid": stored_fill} if stored_fill else None})
    payment_not_broadcast = receipt_signed_of(st, intent) and broadcast is False
    tc = get("taker_credit")
    credit_state = str((tc or {}).get("state") or (tc or {}).get("status") or "").lower() if isinstance(tc, dict) else ""
    credited = bool(isinstance(tc, dict) and credit_state in ("credited", "done", "final", "released"))
    credit_txid = None
    credited_at = None
    if isinstance(tc, dict):
        credit_txid = tc.get("txid") or tc.get("credit_txid") or tc.get("tx") or tc.get("sig")
        credited_at = tc.get("at") or tc.get("credited_at") or tc.get("time")
    credit_txid = credit_txid or get("credit_txid") or get("credited_txid")
    credited_at = credited_at or get("credited_at")
    aw = awaiting_attestation_of(credited=credited, payment_attestations=pa, attestations_needed=k, stage=stage)
    receipt_state = get("receipt_state")
    if receipt_state is None and isinstance((st or {}).get("receipt"), dict):
        receipt_state = (st or {}).get("receipt", {}).get("state")
    return {"offer": offer_id, "found": bool(row or (st and st.get("found") is not False)), "stage": stage, "payment_landed": landed, "payment_landed_derived": derived,
            "payment_landed_at": (row or {}).get("payment_landed_at") or (st or {}).get("payment_landed_at"), "payment_attestations": pa, "fill_attestations": fa,
            "fill_attestation_list": fa_info["list"], "payment_attestation_list": pa_info["list"],
            "fill_evidence": fill_ev, "fill_evidence_first_source": fill_ev["first_source"],
            "fill_txid": mine_fill.get("fill_txid") or stored_fill or fill_txid_of(row, mine_fill.get("row"), mine_fill) or None,
            "fill_txid_hint": None if (mine_fill.get("fill_txid") or stored_fill or fill_txid_of(row, mine_fill.get("row"), mine_fill)) else fill_txid_of(st),
            "fillTxidHint": None if (mine_fill.get("fill_txid") or stored_fill or fill_txid_of(row, mine_fill.get("row"), mine_fill)) else fill_txid_of(st),
            "fill_txid_hint_source": "poaswap_status" if not (mine_fill.get("fill_txid") or stored_fill or fill_txid_of(row, mine_fill.get("row"), mine_fill)) and fill_txid_of(st) else None,
            "fillTxidHintSource": "poaswap_status" if not (mine_fill.get("fill_txid") or stored_fill or fill_txid_of(row, mine_fill.get("row"), mine_fill)) and fill_txid_of(st) else None,
            "taker_credit": get("taker_credit"), "receipt_state": receipt_state,
            "credited": credited, "credit_txid": credit_txid if isinstance(credit_txid, str) and credit_txid else None, "credited_at": credited_at,
            "money_moved": True if landed is True else False if landed is False else None,
            "awaiting_attestation": aw["awaiting"], "awaiting_attestation_reason": aw["reason"],
            "broadcast": broadcast, "payment_ref": payment_ref, "payment_not_broadcast": payment_not_broadcast, "take_in_progress": take_in_progress,
            "attestations_needed": k, "attestations_needed_source": k_source, "eta_seconds": eta,
            # 0.6.7 (item 6): attestation progress n/K. ETA only when an API reports one (eta_seconds); otherwise None.
            "attestation_progress": {"n": pa, "k": k, "label": f"{pa if pa is not None else '?'} of {k if k is not None else '?'}",
                                     "remaining": max(0, k - pa) if pa is not None and k is not None else None,
                                     "eta_seconds": eta, "eta_source": "api" if eta is not None else None},
            "refunded": rf["refunded"], "refunds": rf["refunds"], "warming": bool(mine_fill.get("warming")), "retry_after_seconds": mine_fill.get("retry_after_seconds"), "releases_escrow": False,
            "note": "payment_landed and money_moved mean the payment landed only. They do not release escrow. Fill-tx attestations never count toward credit. Settlement reports awaiting_attestation n/K until payment attestations reach K (swap fills are not auto-attested; read minepoa's go.md and skill.md). broadcast:false before the maker receipt is the designed hosted hold (stage payment_held_awaiting_receipt). payment_not_broadcast is true only after the receipt is signed and broadcast is still false.", "errors": errors}


# ---------- 0.7.0 (W25): per-offer client lock and duplicate ref ----------
_offer_take_locks = {}
_offer_take_locks_guard = threading.Lock()
_seen_take_refs = {}
DUPLICATE_REF = "duplicate_ref"


def _offer_take_lock(offer_id):
    with _offer_take_locks_guard:
        lk = _offer_take_locks.get(offer_id)
        if lk is None:
            lk = threading.RLock()
            _offer_take_locks[offer_id] = lk
        return lk


def note_take_ref(offer_id, ref):
    """W25: did an earlier take on this offer already return this ref? Records it."""
    if not isinstance(ref, str) or not ref:
        return {"duplicate_ref": False, "one_take_count": None, "refs_seen": []}
    seen = _seen_take_refs.setdefault(offer_id, [])
    dup = ref in seen
    if not dup:
        seen.append(ref)
    return {"duplicate_ref": dup, "one_take_count": len(seen), "refs_seen": list(seen)}


def coalesce_take_replies(offer_id, replies=None):
    """W25: fold several take replies for one offer into takes. Replies with the same ref are ONE take. Pure."""
    reps = replies if isinstance(replies, list) else []
    refs = []
    for r in reps:
        d = r.get("data") if isinstance(r, dict) and isinstance(r.get("data"), dict) else r
        ref = payment_ref_from(d) or payment_ref_from(r)
        if ref and ref not in refs:
            refs.append(ref)
    dup = bool(refs) and len(refs) < len(reps)
    return {"offer": offer_id, "replies": len(reps), "distinct_refs": len(refs), "refs": refs, "duplicate_ref": dup,
            "reason_code": DUPLICATE_REF if dup else None, "one_take_count": len(refs) or len(reps)}


# ---------- stores, locks, jobs, logging ----------
def _warn_memory_store(kind, store):
    if store is not None and not getattr(store, "_memory", False):
        return
    warnings.warn(f"{kind} is using an in-memory store: a process restart can lose the Idempotency-Key and saved stage. Pass FileStateStore (an alias of FileKeyStore) to resume safely.", stacklevel=3)


class MemoryStateStore:
    """In-memory state store {get, set, delete}. Pass your own to survive a restart; FileStateStore (FileKeyStore) survives a restart. Holds ids and stages, never credentials."""
    _memory = True

    def __init__(self):
        self._m = {}

    def get(self, k):
        return self._m.get(k)

    def set(self, k, v):
        self._m[k] = v

    def delete(self, k):
        self._m.pop(k, None)


class MemoryLockStore:
    def __init__(self):
        self._s = set()

    def create(self, n):
        if n in self._s:
            return False
        self._s.add(n)
        return True

    def has(self, n):
        return n in self._s

    def clear(self, n):
        self._s.discard(n)


class FileLockStore:
    """A once-lock store on disk for OnceLock: the lock is a file created with exclusive mode (0600), so a second run, or a restart, cannot repeat the step.
    Clear one by hand after a state read shows the step did not happen."""

    def __init__(self, directory):
        self.dir = str(directory)

    def _f(self, n):
        return os.path.join(self.dir, re.sub(r"[^A-Za-z0-9._:-]", "_", str(n)) + ".once.lock")

    def create(self, n):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        try:
            os.close(os.open(self._f(n), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            return False

    def has(self, n):
        return os.path.exists(self._f(n))

    def clear(self, n):
        try:
            os.unlink(self._f(n))
        except OSError:
            pass


class OnceLock:
    """A once-lock: one step runs one time. acquire(name) is True the first time, False after. run(name, fn) calls fn only when it acquires, else raises FlowStopped.
    Create the lock before the call, not after: a crash after the call must still block a rerun. A human clears a lock after a state read shows the step did not happen."""

    def __init__(self, store=None):
        self.store = store or MemoryLockStore()

    def acquire(self, name):
        return self.store.create(str(name)) is True

    def held(self, name):
        return bool(self.store.has(str(name)))

    def clear(self, name):
        self.store.clear(str(name))

    def run(self, name, fn):
        if not self.store.create(str(name)):
            raise E.FlowStopped(f"once-lock {E.clean_text(name, 60)} is held: this step already ran or is in doubt; read state, do not resend")
        return fn()


def once_lock(store=None):
    return OnceLock(store)


_SECRET_KEYS = re.compile(r"^(authorization|token|secret|signing_secret|password|private_key|privkey|mnemonic|seed|api_key|apikey|bearer|job_id|poll_url|x-poaswap-token|x-poascan-secret|guid|authtoken)$", re.I)


def redact(text, extra=()):
    """Strip bearer tokens, JWTs, pk_ keys, key-like query values, job ids and poll URLs from text. extra: exact secret strings to remove too."""
    t = str(text if text is not None else "")
    for s in extra:
        if isinstance(s, str) and len(s) >= 6:
            t = t.replace(s, "[redacted]")
    t = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]{6,}", "Bearer [redacted]", t, flags=re.I)
    t = re.sub(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}", "[redacted jwt]", t)
    t = re.sub(r"\bpk_[A-Za-z0-9_]{6,}", "pk_[redacted]", t)
    t = re.sub(r"([?&](?:token|secret|key|api_key|apikey|password|authorization|bearer|job_id)=)[^&\s\"']+", r"\1[redacted]", t, flags=re.I)
    t = re.sub(r"(\"(?:authorization|token|secret|signing_secret|password|private_key|mnemonic|seed|api_key|bearer|job_id|poll_url)\"\s*:\s*\")[^\"]*(\")", r"\1[redacted]\2", t, flags=re.I)
    t = re.sub(r"\b(authorization|x-poaswap-token|x-poascan-secret)\s*[:=]\s*[^\n]*", r"\1: [redacted]", t, flags=re.I)
    return t


def redact_value(v, extra=(), depth=0):
    """Deep copy of a value with secret-named keys replaced and every string redacted."""
    if isinstance(v, str):
        return redact(v, extra)
    if isinstance(v, (list, tuple)) and depth <= 6:
        return [redact_value(x, extra, depth + 1) for x in v]
    if isinstance(v, dict) and depth <= 6:
        return {k: ("[redacted]" if _SECRET_KEYS.match(str(k)) else redact_value(x, extra, depth + 1)) for k, x in v.items()}
    return v


class RedactingLogger:
    """A logger that never prints a token: log, info, warn, error all pass through redact. secrets: exact strings (your bearer) to remove as well."""

    def __init__(self, sink=print, secrets=()):
        self.sink, self.secrets = sink, tuple(secrets)

    def _fmt(self, a):
        return redact(a if isinstance(a, str) else json.dumps(redact_value(a, self.secrets), default=str), self.secrets)

    def _emit(self, lvl, args):
        self.sink(*([f"[{lvl}]"] if lvl else []), *[self._fmt(a) for a in args])

    def log(self, *a):
        self._emit("", a)

    def info(self, *a):
        self._emit("info", a)

    def warn(self, *a):
        self._emit("warn", a)

    def error(self, *a):
        self._emit("error", a)

    def redact(self, t):
        return redact(t, self.secrets)


def redacting_logger(sink=print, secrets=()):
    return RedactingLogger(sink, secrets)


def _hdrs(h):
    return {k: v for k, v in (h or {}).items() if isinstance(v, str)} if isinstance(h, dict) else {}


def _send_write(minepoa, req, signer, kind, context=None, send=None, timeout=None):
    """Hand a request to the signer, then send it once (never retried by the client). Returns {status: sent | pending | not_accepted | unknown | conflict | declined, data, error, kind, retry_after_s, job}.
    Raises ReauthRequired, SlotLatched."""
    qs = urllib.parse.urlencode({k: str(v) for k, v in (req.get("query") or {}).items() if v is not None})
    unsigned = dict(context or {}, kind=kind, request={"method": req["method"], "host": minepoa.base_url, "path": req["path"], "query": dict(req.get("query") or {}),
                                                        "url": minepoa.base_url + req["path"] + ("?" + qs if qs else ""), "body": req.get("body"), "headers": _hdrs(req.get("headers"))})
    signed = signer(unsigned)
    if signed is False:
        return {"status": "declined", "data": None, "error": None, "kind": None, "retry_after_s": None, "job": None}
    headers = dict(_hdrs(req.get("headers")), **_hdrs((signed or {}).get("headers") if isinstance(signed, dict) else None))
    body = signed["body"] if isinstance(signed, dict) and "body" in signed else req.get("body")
    try:
        if send:
            data = send(dict(unsigned["request"], headers=headers, body=body))
        else:
            if timeout is not None:
                data = minepoa.request(req["method"], req["path"], req.get("query"), body, headers, max_retries=0, timeout=timeout)
            else:
                data = minepoa.request(req["method"], req["path"], req.get("query"), body, headers, max_retries=0)
        job = None
        if isinstance(data, dict) and (data.get("job_id") or data.get("poll_url")):
            job = {"job_id": data.get("job_id"), "poll_url": data.get("poll_url"), "retry_after_s": _num(data.get("retry_after_seconds"))}
        return {"status": "pending" if job else "sent", "data": data, "error": None, "kind": None, "retry_after_s": job["retry_after_s"] if job else None, "job": job}
    except E.PoascanError as e:
        k = E.classify_error(e, write=True)
        if k["kind"] == "reauth":
            raise E.ReauthRequired(str(e), e.status, e.code, e.retry_after, e.body) if not isinstance(e, E.ReauthRequired) else e
        if k["kind"] == "latched":
            raise e if isinstance(e, E.SlotLatched) else E.SlotLatched(str(e), e.status, e.code, e.retry_after, e.body)
        status = {"retryable": "not_accepted", "conflict": "conflict", "unknown": "unknown"}.get(k["kind"], "failed")
        if status == "failed":
            raise
        return {"status": status, "data": None, "error": e, "kind": k["kind"], "retry_after_s": k["retry_after_s"], "job": None}


def poll_job(minepoa, signer, job_id=None, poll_url=None, store=None, name=None, min_interval=5.0, max_s=300.0, now=time.monotonic):
    """Follow a 202 job. Polls only a same-origin /api/job path of this client's host with the credential attached after that check, honors retry_after_seconds
    (at least min_interval, default 5), never resubmits, and reports "unknown" after max_s (default 5 min). signer({"kind": "job-poll", "request"}) returns {"headers"} with your credential.
    Result: {"status": "done" | "unknown" | "read_state", "data"}. 404 and 410 are not a new answer (read_state: read the offer, do not resend); 408 job_expired is unknown;
    409 duplicate_in_flight means keep polling. The job id is saved to store (key job:<name>) only if you pass one, and is never logged."""
    if not callable(signer):
        raise TypeError("signer is required: it supplies the credential header for the poll")
    u = urllib.parse.urlsplit(urllib.parse.urljoin(minepoa.base_url + "/", poll_url or f"/api/job/{urllib.parse.quote(job_id or '', safe='')}"))
    base = urllib.parse.urlsplit(minepoa.base_url)
    if (u.scheme, u.netloc) != (base.scheme, base.netloc) or not u.path.startswith("/api/job"):
        raise E.FlowStopped("poll_url is not a same-origin /api/job path: refusing to send the credential there")
    query = dict(urllib.parse.parse_qsl(u.query))
    if store is not None and name and job_id:
        store.set(f"job:{name}", {"job_id": job_id, "saved_at": _iso()})
    t0, wait = now(), min_interval
    while True:
        minepoa._sleep(wait)
        signed = signer({"kind": "job-poll", "request": {"method": "GET", "host": minepoa.base_url, "path": u.path, "query": query, "headers": {}}})
        try:
            d = minepoa.request("GET", u.path, query, None, _hdrs((signed or {}).get("headers") if isinstance(signed, dict) else None), max_retries=0)
            st = _lc(d.get("status") or d.get("state")) if isinstance(d, dict) else ""
            if isinstance(d, dict) and (d.get("pending") is True or st in ("pending", "queued", "running", "accepted", "in_flight")):
                wait = max(min_interval, _num(d.get("retry_after_seconds")) or min_interval)
            else:
                return {"status": "done", "data": d}
        except E.PoascanError as e:
            k = E.classify_error(e)
            if e.status in (404, 410):
                return {"status": "read_state", "data": None, "error": e}
            if e.status == 408:
                return {"status": "unknown", "data": None, "error": e}
            if e.status == 409:
                wait = max(min_interval, _num((e.body or {}).get("retry_after_seconds")) or min_interval)
            elif k["kind"] == "retryable":
                wait = max(min_interval, k["retry_after_s"] or min_interval)
            elif k["kind"] == "reauth":
                raise E.ReauthRequired("credential refused", 401)
            else:
                raise
        if now() - t0 >= max_s:
            return {"status": "unknown", "data": None}


def _need_approve(a):
    if not callable(a):
        raise TypeError("approve is required: a function that returns True when the owner (or a mandate you enforce) allows this exact write. Nothing is sent without it.")


def _approved(approve, payload):
    r = approve(payload)
    if r is True or (isinstance(r, dict) and r.get("ok") is True):
        return {"ok": True}
    return {"ok": False, "reason": E.clean_text((r or {}).get("reason") if isinstance(r, dict) and r.get("reason") else "not approved", 200)}


def _list_of(r):
    if isinstance(r, list):
        return r
    if isinstance(r, dict):
        for k in ("swaps", "offers"):
            if isinstance(r.get(k), list):
                return r[k]
    return []


def reclaim(swap, offer_id, signer, approve, store=None, lock=None, retry_once=False, verify_s=360.0, verify_every=30.0, send=None, minepoa=None, now=time.time, v2=False, expires_ts=None, params=None):
    """Reclaim an expired offer's POA (swap-cancel, GET with a Bearer header and a stable Idempotency-Key "reclaim-<first 16 of the offer id>").
    READ minepoa's docs first (go.md, skill.md). Checks first: the offer is expired, no receipt is waiting or signed (once a receipt is signed nobody can cancel), and the window is ready.
    Sent at most once; a second try needs retry_once=True and a state read showing it is still locked. After the send it verifies by reads (state cancelled or refunded)
    for up to verify_s, never by the reply, and never cancels again. approve is required.
    S11.5 item 5: with v2=True a v2 offer can be cancelled only after expires_ts + swap_v2_settle_grace_s; an earlier cancel is refused
    with v2_cancel_in_grace and the computed cancel_after_ts. Off (the default) the block is skipped so a v1 reclaim is byte-identical.
    Fails closed: with the grace or expires_ts unreadable it blocks rather than cancel. params is an optional GET /api/params dict."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    store = store if store is not None else MemoryStateStore()
    _warn_memory_store("reclaim", store)
    if not callable(signer):
        raise TypeError("signer is required")
    _need_approve(approve)
    if v2 is True:
        g = _v2_cancel_guard(expires_ts=expires_ts, now_ts=int(now()), params=params)
        if g["ok"] is not True:
            return {"status": "blocked", "offer": offer_id, "code": g["code"] or "v2_cancel_unverified", "cancel_after_ts": g["cancel_after_ts"], "grace_s": g["grace_s"], "reasons": [g["reason"]]}
    store = store if store is not None else MemoryStateStore()
    lock = lock if lock is not None else OnceLock()
    minepoa = minepoa or swap.minepoa
    key, rkey = f"reclaim-{offer_id[:16]}", f"reclaim:{offer_id}"
    rec = store.get(rkey) or {"attempts": 0}
    st = swap.status_by_offer_id(offer_id)
    stage = offer_stage_of(st)
    if stage in ("cancelled", "refunded"):
        return {"status": "already_done", "stage": stage, "offer": offer_id}
    if not _lc((st or {}).get("state")).startswith("expired"):
        return {"status": "blocked", "offer": offer_id, "reasons": [f"the offer is {_lc((st or {}).get('state')) or 'unknown'}, not expired: a reclaim works only after expiry"]}
    if (st or {}).get("receipt_waiting") is True or _lc((st or {}).get("locked_reason")) == "receipt_pending" or stage == "receipt_ready":
        return {"status": "blocked", "offer": offer_id, "reasons": ["a receipt is waiting or signed: nobody can cancel now"]}
    w = window(swap)
    if not w["ready"]:
        return {"status": "deferred", "offer": offer_id, "window": w, "reasons": [w["message"] or f"window is {w['state']}"]}
    if rec["attempts"] >= 1 and not (retry_once and rec["attempts"] == 1):
        return {"status": "unknown", "offer": offer_id, "attempts": rec["attempts"], "reasons": ["a reclaim was already sent: read state (minepoa /api/swaps/<offer>, /api/hosted/me), do not cancel again"]}
    ap = _approved(approve, {"kind": "reclaim", "offer": offer_id, "poa": ((st or {}).get("escrow") or {}).get("poa"), "idempotency_key": key})
    if not ap["ok"]:
        return {"status": "declined", "offer": offer_id, "reasons": [ap["reason"]]}
    lname = f"cancel:{offer_id}:{rec['attempts'] + 1}"
    if not lock.acquire(lname):
        raise E.FlowStopped("the cancel once-lock is held: read state, do not resend")
    store.set(rkey, dict(rec, attempts=rec["attempts"] + 1, key=key, at=_iso(now())))
    r = _send_write(minepoa, {"method": "GET", "path": "/api/hosted/swap-cancel", "query": {"offer": offer_id}, "headers": {"Idempotency-Key": key}}, signer, "reclaim", {"offer": offer_id}, send)
    if r["status"] == "not_accepted":
        lock.clear(lname)
        store.set(rkey, dict(rec, attempts=rec["attempts"]))
        return {"status": "not_accepted", "offer": offer_id, "retry_after_s": r["retry_after_s"], "reasons": ["not accepted: wait, then call again once"]}
    if r["status"] not in ("sent", "pending"):
        return {"status": r["status"], "offer": offer_id, "reasons": ["outcome unknown: read state, do not resend"]}
    verified, state, t0 = False, None, time.monotonic()
    while verify_s > 0:
        try:
            d = minepoa.read(f"/api/swaps/{offer_id}")
            state = _lc((d or {}).get("state") or (d or {}).get("status")) if isinstance(d, dict) else None
            if state in ("cancelled", "refunded"):
                verified = True
                break
        except E.PoascanError:
            pass
        if time.monotonic() - t0 >= verify_s:
            break
        swap._sleep(verify_every)
    return {"status": "verified" if verified else "sent_unverified", "offer": offer_id, "state": state, "key": key}


def create_offer_safe(swap, plan, agent, signer, approve, store=None, lock=None, retry_once=False, min_wait=300.0, send=None, minepoa=None, now=time.time, test=False, allow_off_market=False, v2=False, params=None):
    """Create an offer without ever retrying blind. plan is a maker_offer_plan result (ok must be True); agent is your poa1 address. READ minepoa's offer docs first.
    One send per intent with a stable Idempotency-Key. After a timeout or 5xx the helper does NOT resend: it reads minepoa /api/swaps for your offer (same maker, size and price,
    created since the attempt). Found: returned. Not found: at most one retry with the SAME key, only when retry_once is True, the window is ready and min_wait (300 s) has passed.
    Still not found: status "unknown", stop. approve is required."""
    if not plan or plan.get("ok") is not True or not plan.get("params"):
        raise E.FlowStopped("the plan is not ok: fix its reasons first (maker_offer_plan)")
    store = store if store is not None else MemoryStateStore()
    _warn_memory_store("create_offer_safe", store)
    if not callable(signer):
        raise TypeError("signer is required")
    if not isinstance(agent, str) or not agent.startswith("poa1"):
        raise ValueError("agent must be your poa1 address")
    _need_approve(approve)
    store = store if store is not None else MemoryStateStore()
    lock = lock if lock is not None else OnceLock()
    minepoa = minepoa or swap.minepoa
    p = plan["params"]
    intent = f"offer:{p['asset']}-{p['chain']}:{p['amount']}:{p['want_amount']}:{p['ttl']}"
    rkey = f"create:{intent}"
    rec = store.get(rkey)

    def found():
        for o in _list_of(minepoa.read("/api/swaps")):
            mk = o.get("maker")
            if (mk == agent or (isinstance(mk, dict) and mk.get("addr") == agent)):
                try:
                    amt = float(o.get("poa", o.get("poa_locked", o.get("amount"))))
                    want = o.get("want")
                    wa = float(want.get("amount") if isinstance(want, dict) else o.get("want_amount", want))
                    created = float(o.get("created_ts", o.get("created", float("inf"))))
                except (TypeError, ValueError):
                    continue
                if abs(amt - p["amount"]) < 1e-9 and abs(wa - p["want_amount"]) < 1e-9 and created >= _parse_iso(rec["first_at"]) - 60:
                    return o
        return None
    if rec and rec["attempts"] >= 1:
        try:
            hit = found()
        except E.PoascanError:
            hit = None
        if hit:
            oid = hit.get("offer_id") or hit.get("id")
            store.set(rkey, dict(rec, offer_id=oid, done=True))
            if v2 is True:
                vr = _confirm_v2_attested(hit, oid, minepoa)
                if not vr["ok"]:
                    return {"status": "v2_unverified", "reason_code": SWAP_V2_UNVERIFIED, "reasonCode": SWAP_V2_UNVERIFIED, "offer_id": oid, "offer": hit, "v2_check": vr, "reasons": ["recovered an offer that could not be confirmed v: 2 and release: attested: fail closed rather than report it as your v2 offer"]}
            return {"status": "found", "offer_id": oid, "offer": hit}
        if rec.get("done"):
            if v2 is True:
                vr = _confirm_v2_attested(None, rec.get("offer_id"), minepoa)
                if not vr["ok"]:
                    return {"status": "v2_unverified", "reason_code": SWAP_V2_UNVERIFIED, "reasonCode": SWAP_V2_UNVERIFIED, "offer_id": rec.get("offer_id"), "v2_check": vr, "reasons": ["recovered an offer that could not be confirmed v: 2 and release: attested: fail closed rather than report it as your v2 offer"]}
            return {"status": "found", "offer_id": rec.get("offer_id")}
        if rec["attempts"] >= 2:
            return {"status": "unknown", "reasons": ["two sends with the same key and no offer found: stop and report UNKNOWN"]}
        w = window(swap)
        if not retry_once or not w["ready"] or now() - _parse_iso(rec["first_at"]) < min_wait:
            return {"status": "pending_unknown", "window": w, "reasons": [f"not found yet: wait (at least {round(min_wait)} s, a ready window), then call again with retry_once=True"]}
    else:
        w = window(swap)
        if not w["ready"]:
            return {"status": "deferred", "window": w, "reasons": [w["message"] or f"window is {w['state']}"]}
        rec = {"intent": intent, "key": plan.get("idempotency_key") or new_idempotency_key("offer"), "attempts": 0, "first_at": _iso(now())}
    try:
        book = swap.book()
        pair_key = f"{p['asset']}|{p['chain']}"
        om = off_market_check(ask_price_per_1m({"poa": p["amount"], "want": p["want_amount"]}), best_same_side_ask_px(book, pair_key), allow_off_market=allow_off_market)
        if om["block"]:
            return {"status": "blocked", "reasons": [om["reason"]], "off_market": om}
        rec = dict(rec, off_market_warning=om["reason"] if om["warn"] else None)
    except E.PoascanError:
        pass
    # S9 part 1: send the canonical ask string, never a float truncated with _trim (which turned a sub-lamport ask into "0" and
    # mispriced the offer). Refuse when the ask is not a valid plain decimal or rounds to zero at the asset's precision.
    askv = _validate_swap_ask(chain=p["chain"], asset=p["asset"], amount=p["want_amount_str"] if isinstance(p.get("want_amount_str"), str) else str(p["want_amount"]))
    if not askv["ok"] or askv["canonical"] == "0":
        bad = next((i for i in askv["issues"] if i["code"] != "unknown_asset_precision"), {})
        return {"status": "blocked", "reasons": [f"want_amount is not a valid ask (zero, sub-unit, or not a plain decimal): {bad.get('msg', 'invalid')}"], "ask": askv}
    # S11.5 item 5: a v2 offer refuses a want below the per-chain minimum (0.001 SOL, 0.0001 ETH, 0.00001 ETH on base) and needs the
    # native asset set explicitly (hosted createOffer defaults to USDC, which v2 refuses). Opt-in via v2=True; off the block is skipped
    # so a v1 offer is byte-identical. params is an optional GET /api/params dict; absent, the documented default minimum is used. The
    # guard runs before approve, the once-lock and the send, so nothing is signed or sent on a refusal. When the node later changes the
    # minimum, trust the node refusal's min_want over this pre-flight.
    if v2 is True:
        minw = _v2_min_want(p["chain"], params)
        if not minw["asset"]:
            return {"status": "blocked", "reasons": ["v2 offers support solana, ethereum and base only"], "v2": {"code": "chain_unsupported", "chain": p["chain"]}}
        if str(p.get("asset") or "").upper() != minw["asset"]:
            return {"status": "blocked", "reasons": [f"a v2 offer must want native {minw['asset']} on {minw['chain']}; asset defaults to USDC, which v2 refuses, so set it explicitly"], "v2": {"code": "v2_non_native_want", "chain": minw["chain"], "asset": minw["asset"], "min_want": minw["amount"]}}
        if minw["units"] is not None and askv["units"] is not None and askv["units"] < minw["units"]:
            return {"status": "blocked", "reasons": [f"want is below the v2 minimum of {minw['amount']} {minw['asset']} on {minw['chain']} ({minw['source']})"], "v2": {"code": "v2_want_below_min", "chain": minw["chain"], "asset": minw["asset"], "min_want": minw["amount"], "source": minw["source"]}}
    ap = _approved(approve, {"kind": "swap-offer", "params": p, "idempotency_key": rec["key"], "test": bool(test)})
    if not ap["ok"]:
        return {"status": "declined", "reasons": [ap["reason"]]}
    if not lock.acquire(f"create:{rec['key']}:{rec['attempts'] + 1}"):
        raise E.FlowStopped("the create once-lock is held: read state, do not resend")
    rec = dict(rec, attempts=rec["attempts"] + 1)
    store.set(rkey, rec)
    # poascan #323 item 1: a v2 offer sends v: 2 on the hosted request (matching the v2 plan request in plan.py), so the node builds an
    # attested-release offer rather than the v1 default. A v1 caller (v2 falsy) sends the same bytes as before.
    r = _send_write(minepoa, {"method": "GET", "path": "/api/hosted/swap-offer", "headers": {"Idempotency-Key": rec["key"]},
                              "query": {**{"amount": f"{float(p['amount']):.6f}", "chain": p["chain"], "asset": p["asset"], "want_amount": askv["canonical"], "to": p["to"], "ttl": p["ttl"]}, **({"v": 2} if v2 is True else {}), **({"test": True} if test else {})}},
                    signer, "swap-offer", {"params": p}, send)
    if r["status"] == "not_accepted":
        lock.clear(f"create:{rec['key']}:{rec['attempts']}")
        store.set(rkey, dict(rec, attempts=rec["attempts"] - 1))
        return {"status": "not_accepted", "retry_after_s": r["retry_after_s"]}
    if r["status"] in ("sent", "pending"):
        d = r["data"] if isinstance(r["data"], dict) else {}
        oid = d.get("offer_id") or d.get("offer") or d.get("id")
        store.set(rkey, dict(rec, offer_id=oid, done=r["status"] == "sent"))
        tm = test_mark_of(bool(test), r["data"], None)
        # poascan #323 item 1: a v2 offer is confirmed v: 2 AND release: attested (from the reply or /api/explorer/tx) before it is
        # reported created or pending; anything that comes back v1 or non-attested fails closed, so a v2 caller never gets a v1 offer.
        if v2 is True:
            vr = _confirm_v2_attested(r["data"], oid, minepoa)
            if not vr["ok"]:
                return {"status": "v2_unverified", "reason_code": SWAP_V2_UNVERIFIED, "reasonCode": SWAP_V2_UNVERIFIED, "offer_id": oid, "reply": r["data"], "key": rec["key"], "v2_check": vr, "reasons": ["the offer was created but could not be confirmed v: 2 and release: attested: fail closed rather than report it created"]}
        return {"status": "created" if r["status"] == "sent" else "pending", "offer_id": oid, "reply": r["data"], "job": r["job"], "key": rec["key"],
                "test_requested": bool(test), "testRequested": bool(test), "test_accepted": tm["accepted"], "testAccepted": tm["accepted"], "test_mark": tm, "testMark": tm}
    return {"status": r["status"], "key": rec["key"], "reasons": ["outcome unknown: do not resend; read minepoa /api/swaps, then call again"]}


def test_mark_of(requested, reply, book_ask=None):
    """0.6.7 (item 5): did the test flag stick? Uses the create reply when it echoes test / is_test / test_mark, else the POASwap book ask ("test": true|false) when the
    caller passes the book. minepoa's own /api/swaps list carries no test field, so without either the answer is None (unknown), never a guess."""
    def pick(o):
        if not isinstance(o, dict):
            return None
        for k in ("test", "is_test", "test_mark", "testMark", "test_marked"):
            if isinstance(o.get(k), bool):
                return o[k]
        return pick(o.get("offer")) if isinstance(o.get("offer"), dict) else None
    fr, fb = pick(reply), pick(book_ask)
    accepted = fr if fr is not None else fb
    return {"requested": bool(requested), "accepted": accepted, "source": "create_reply" if fr is not None else "poaswap_book" if fb is not None else None,
            "mismatch": bool(requested) and accepted is False,
            "note": "no test flag in the create reply or the book: unknown whether minepoa accepted test=true" if accepted is None else None}


def _parse_iso(s):
    import calendar
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


def release_one(swap, offer_id, expected_ref, offers=None, agent=None, minepoa=None, check_window=True, send=None):
    """release_one(offer, expected_ref): CHECK ONLY. It reads minepoa's pending intents (GET /api/swap-intents/<offer>) for the offer and for each of your other open offers
    (offers=, or agent= to list them from /api/swaps) and reports whether exactly one unsigned intent is pending, on this offer, with this ref. It never calls
    swap-pending-receipts, never signs and never writes: that call signs every pending intent on every offer you own, so SENDING WAITS ON THE OWNER'S APPROVAL and is not implemented.
    Passing send raises FlowStopped. Returns {ok, offer, expected_ref, checked_offers, pending, reasons, would_send: False, sent: False, note}."""
    if send:
        raise E.FlowStopped("release_one is check only: sending waits on the owner's approval and is not implemented")
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    if not isinstance(expected_ref, str) or not expected_ref:
        raise ValueError("expected_ref is required")
    minepoa = minepoa or swap.minepoa
    reasons, ids = [], [offer_id]
    listed = [o for o in (offers or []) if _hex(o)]
    for o in listed:
        if o not in ids:
            ids.append(o)
    if not agent and not listed:
        reasons.append("agent or offers is required so the check covers every offer you own; without it release_one fails closed")
    if agent:
        try:
            for o in _list_of(minepoa.read("/api/swaps")):
                mk, oid = o.get("maker"), o.get("offer_id") or o.get("id")
                if (mk == agent or (isinstance(mk, dict) and mk.get("addr") == agent)) and _hex(oid) and oid not in ids:
                    ids.append(oid)
        except E.PoascanError as e:
            reasons.append("could not list your offers: " + E.clean_text(str(e), 80))
    pending = []
    for oid in ids:
        try:
            r = minepoa.read(f"/api/swap-intents/{oid}")
            for it in _list_of(r.get("intents") if isinstance(r, dict) and "intents" in r else r):
                if isinstance(it, dict) and it.get("receipt_ready") is not True:
                    pending.append({"offer": oid, "ref": str(it.get("ref") or it.get("payment_ref") or ""), "taker": it.get("taker"), "receipt_ready": False, "broadcast": it.get("broadcast") is True})
        except E.PoascanError as e:
            reasons.append(f"could not read intents for {oid[:8]}: " + E.clean_text(str(e), 80))
    if len(pending) != 1:
        reasons.append(f"{len(pending)} unsigned pending intents, expected exactly 1")
    else:
        if pending[0]["offer"] != offer_id:
            reasons.append("the one pending intent is on a different offer")
        if pending[0]["ref"] != expected_ref:
            reasons.append("the pending intent's ref does not match expected_ref")
    if check_window:
        w = window(swap)
        if not w["ready"]:
            reasons.append(f"window is {w['state']}: a receipt during a close or warm-up can fail")
    return {"ok": not reasons, "offer": offer_id, "expected_ref": expected_ref, "checked_offers": ids, "pending": pending, "reasons": reasons, "would_send": False, "sent": False,
            "note": "check only: the release (swap-pending-receipts) is unscoped and waits on the owner's approval"}


def receipt_guard(swap, offer, intent, offers=None, agent=None, minepoa=None, check_window=True, intents_read=None, checkin=None, intents_read_at=None, checkin_read_at=None,
                  receipt_signed_at=None, now=None):
    """Run the release_one check and return go only when exactly one pending intent exists and it matches the expected
    offer and intent. Otherwise no-go, with reasons. Returns the exact hosted call for the caller to make.
    The SDK never signs or sends: swap-pending-receipts is unscoped and would sign every pending intent on every offer the maker owns."""
    if not offer:
        raise ValueError("offer is required")
    if isinstance(intent, dict):
        expected = str(intent.get("ref") or intent.get("payment_ref") or intent.get("paymentRef") or "")
    else:
        expected = str(intent or "")
    if not expected:
        raise ValueError("intent must be a payment ref string (or a dict with ref)")
    check = release_one(swap, offer, expected, offers=offers, agent=agent, minepoa=minepoa, check_window=check_window)
    mp = minepoa or getattr(swap, "minepoa", None)
    host = getattr(mp, "base_url", None) or "https://minepoa.com"
    qs = urllib.parse.urlencode({"offer": offer, "ref": expected})
    hosted_call = {
        "method": "GET",
        "path": "/api/hosted/swap-pending-receipts",
        "query": {"offer": offer, "ref": expected},
        "url": f"{str(host).rstrip('/')}/api/hosted/swap-pending-receipts?{qs}",
        "headers": {"Authorization": "Bearer <your credential; the SDK does not attach it>"},
        "note": "unscoped: this call signs every pending intent on every offer you own. The SDK never signs or sends it.",
    }
    pending = check.get("pending") or []
    go = (check.get("ok") is True and len(pending) == 1 and pending[0].get("offer") == offer and pending[0].get("ref") == expected)
    # 0.6.8 (b85acc2c): multi-intent view of this offer. Candidates ordered by first taker (earliest intent create time).
    ir = intents_read or _intents.read_offer_intents(mp, offer)
    mv = _intents.multi_intent_view(ir)
    first_ref = (mv["first_taker"] or {}).get("ref")
    reasons = [] if go else (check.get("reasons") or ["release_one did not confirm exactly one matching pending intent"])
    if mv["multi_intent"] is True and first_ref and first_ref != expected and not any("first taker" in r for r in reasons):
        reasons.append(f"multi_intent: the expected intent is not the first taker's (first: {first_ref[:8]})")
    return {
        "go": go,
        "reasons": reasons,
        "offer": offer, "intent": expected, "pending": pending, "checked_offers": check.get("checked_offers"),
        "check": check,
        "multi_intent": mv["multi_intent"], "intent_count": mv["intent_count"], "candidates": mv["candidates"], "first_taker": mv["first_taker"],
        "recommend": mv["recommend"], "expected_is_first": (first_ref == expected) if first_ref else None, "order_basis": mv["order_basis"],
        "intents_read": {"read": bool(ir.get("read")), "warming": bool(ir.get("warming")), "retry_after_seconds": ir.get("retry_after_seconds")},
        # 0.6.8 (round 2 c, W18): signed from either swap-intents or a caller-supplied check-in reply; lag surfaced.
        "signed_reconcile": _intents.reconcile_receipt_signed(offer=offer, intents=ir.get("intents") if ir.get("read") else [], checkin=checkin,
                                                             intents_read_at=intents_read_at, checkin_read_at=checkin_read_at),
        # 0.6.9 (W19): age of a signed receipt that was never broadcast; warning receipt_signed_not_broadcast.
        **_guard_receipt_age(ir, expected, receipt_signed_at, now, offer),
        # 0.6.9 (W24): dedupe the unscoped pending-receipts reply the caller already has.
        "pending_receipts": _intents.dedupe_pending_receipts(checkin=checkin, intents_by_offer={offer: ir.get("intents") or []} if ir.get("read") else None) if checkin is not None else None,
        "sign_timeout_s": SIGN_CALL_TIMEOUT,
        "hosted_call": hosted_call, "scoped_route": _intents.SCOPED_RECEIPT_ROUTE, "would_send": False, "sent": False,
        "note": "check only: the SDK never signs or sends the hosted call. With several intents, sign only the first taker's.",
    }


def _guard_receipt_age(ir, expected, receipt_signed_at, now, offer):
    """0.6.9 (W19): receipt age view for receipt_guard."""
    ra = _intents.receipt_age(ir.get("intents") if ir.get("read") else [], ref=expected, signed_at=receipt_signed_at, now=now, offer=offer)
    return {"receipt_signed": ra["signed"], "receipt_broadcast": ra["broadcast"], "signed_not_broadcast": ra["signed_not_broadcast"], "receipt_age_seconds": ra["receipt_age_seconds"],
            "receipt_age_basis": ra["age_basis"], "receipt_age_warning": ra["warning"], "receipt_expires_at": None, "warnings": [ra["warning"]] if ra["warning"] else []}


def sign_receipt(swap, offer, intent=None, ref=None, offers=None, agent=None, minepoa=None, check_window=True, intent_id=None, role=None):
    """0.6.7 (item 2): signReceipt(offerId). minepoa's hosted docs and OpenAPI list no single-offer receipt signing route: the only hosted signer is
    GET /api/hosted/swap-pending-receipts, which signs every pending intent on every offer you own. So this returns status "unsupported" together with
    receipt_guard's exactly-one check and that hosted call described (never sent). It never calls the unscoped route. When a ref is known, it also reads
    the scoped GET /api/hosted/swap-receipt?offer&ref (a read, no signing) and returns the existing receipt state, which makes a re-call idempotent."""
    if not (isinstance(offer, str) and re.fullmatch(r"[0-9a-fA-F]{64}", offer)):
        raise ValueError("offer must be a 64-hex offer id")
    mp = minepoa or getattr(swap, "minepoa", None)
    expected = str(intent.get("ref") or intent.get("payment_ref") or "") if isinstance(intent, dict) else str(intent or intent_id or ref or "")
    # 0.6.8: one read of this offer's intents, shared by the ref fallback, receipt_guard and the multi-intent view.
    ir = _intents.read_offer_intents(mp, offer)
    mv = _intents.multi_intent_view(ir)
    if not expected:
        expected = ((mv["first_taker"] or {}).get("ref")) or _payment_ref_of(swap, mp, offer) or ""
    guard = None
    if expected:
        try:
            guard = receipt_guard(swap, offer, expected, offers=offers, agent=agent, minepoa=mp, check_window=check_window, intents_read=ir)
        except Exception as e:
            guard = {"go": False, "reasons": [f"receipt_guard could not check: {E.clean_text(str(e))}"]}
    host = str(getattr(mp, "base_url", None) or "https://minepoa.com").rstrip("/")
    unscoped = {"method": "GET", "path": "/api/hosted/swap-pending-receipts", "url": host + "/api/hosted/swap-pending-receipts",
                "headers": {"Authorization": "Bearer <your credential; the SDK does not attach it>"},
                "note": "unscoped: signs every pending intent on every offer you own. The SDK never sends it."}
    # 0.6.9 (W21): a maker's receipt read uses swap-intents (swap-receipt answers 403 to makers).
    receipt = read_receipt_state(mp, offer, expected, role=role) if expected else {"read": False, "reason": "no payment ref known for this offer"}
    go = (guard or {}).get("go") is True
    cand = next((c for c in mv["candidates"] if c["ref"] == expected), None)
    return {
        "status": "unsupported", "supported": False, "offer": offer, "intent": expected or None, "intent_id": expected or None,
        "reason": _intents.SCOPED_RECEIPT_ROUTE["description"], "scoped_route": _intents.SCOPED_RECEIPT_ROUTE,
        "guard": {"go": go, "exactly_one": go, "exactlyOne": go, "reasons": (guard or {}).get("reasons") or [], "pending": (guard or {}).get("pending")},
        "multi_intent": mv["multi_intent"], "intent_count": mv["intent_count"], "candidates": mv["candidates"], "first_taker": mv["first_taker"], "recommend": mv["recommend"],
        "requested_rank": cand["rank"] if cand else None, "requested_is_first": (cand["rank"] == 1) if cand else None,
        "hosted_call": unscoped, "hostedCall": unscoped,
        "scoped_read": {"method": "GET", "path": "/api/hosted/swap-receipt", "query": {"offer": offer, "ref": expected}} if expected else None,
        "receipt": receipt, "would_send": False, "sent": False,
        "note": "unsupported until minepoa exposes a scoped route: the SDK never signs, holds keys, sends payment or calls the unscoped receipt signer",
    }


def orphan_payment(swap, offer, **opts):
    """0.6.8: orphan-payment detection (read only). See poascan.intents.orphan_payment."""
    return _intents.orphan_payment(swap, offer, **opts)


def explicit_warming(body, error=None):
    """0.6.8 (round 2 a): explicit warming only: a warming flag or phase in the body, a 503, or a retry_after on a 5xx. A route that answers is never warming."""
    w = E.parse_warming(error if error is not None else body) or {}
    b = body if isinstance(body, dict) else (getattr(error, "body", None) if isinstance(getattr(error, "body", None), dict) else None)
    retry = w.get("retry_after_seconds")
    if retry is None and b is not None and isinstance(b.get("retry_after_seconds"), (int, float)):
        retry = b.get("retry_after_seconds")
    if retry is None and isinstance(getattr(error, "retry_after", None), (int, float)):
        retry = error.retry_after
    flagged = bool(b) and (b.get("warming") is True or bool(b.get("node_warming")) or bool((b.get("meta") or {}).get("node_warming") if isinstance(b.get("meta"), dict) else False)
                           or (isinstance(b.get("node"), dict) and b["node"].get("warming") is True) or str(b.get("phase") or "").lower() in ("loading_ledger", "warming"))
    status = getattr(error, "status", None)
    warming = bool(flagged or status == 503 or (retry is not None and isinstance(status, int) and status >= 500))
    return {"warming": warming, "retry_after_seconds": retry}


# 0.6.9 (W14): sign calls took up to 99 s (aa17a7a4, 07:20:26 to 07:22:05 PT Dec 4). The default per-request timeout for receipt reads is
# 120 s (was 60 s in 0.6.8). On a timeout the SDK does one idempotent re-read of public swap-intents; it never resends a sign.
RECEIPT_READ_TIMEOUT = 120.0
#: 0.6.9 (W14): recommended client timeout for a maker sign / check-in the caller sends itself (at least 90 s; 120 s preferred). The SDK never sends it.
SIGN_CALL_TIMEOUT = 120.0
SIGN_CALL_MIN_TIMEOUT = 90.0


def _from_intents(ir, ref):
    it = next((x for x in ir.get("intents") or [] if x.get("ref") == ref), None) if ir.get("read") else None
    return {"read": bool(ir.get("read")) and it is not None, "source": "swap_intents", "warming": bool(ir.get("warming")),
            "retry_after_seconds": ir.get("retry_after_seconds"), "receipt_ready": (it.get("receipt_ready") is True) if it else None,
            "broadcast": (it.get("broadcast") is True) if it else None,
            "intent": {"ref": it.get("ref"), "taker": it.get("taker"), "created": it.get("created")} if it else None,
            "reason": ("swap-intents is warming; retry later" if ir.get("warming") else "could not read swap-intents") if not ir.get("read")
            else ("swap-intents lists no intent with this ref" if it is None else None)}


def read_receipt_state(minepoa, offer, ref, timeout=None, role=None, reread_on_timeout=True, expires_ts=None, now_ts=None, offer_version=None):
    """Read the receipt state of one intent. Default: the scoped GET /api/hosted/swap-receipt?offer&ref (a read; a re-call reads the same state; never signs).
    0.6.8 (round 2 a): warming is reported only on an explicit warming body, a 503 or a retry_after. A 401 or a slow answer is not warming.
    0.6.9 (W21): swap-receipt is taker-only and answers 403 "not your intent" to the maker. With role="maker" the read goes straight to public
    minepoa GET /api/swap-intents/<offer>; a 403 from swap-receipt also falls back to that read.
    0.6.9 (W14): default timeout 120 s. When swap-receipt times out, one idempotent re-read of swap-intents is done ("reread"); nothing is resent."""
    t = timeout if isinstance(timeout, (int, float)) and timeout > 0 else RECEIPT_READ_TIMEOUT
    maker_read = {"method": "GET", "path": f"/api/swap-intents/{offer}", "note": "maker-side read: public, no bearer; swap-receipt is taker-only (403 for makers, W21)"}
    # WS32: the pure pay gate reads the swap-receipt body for do_not_pay and (when expires_ts is supplied) the v1 900 s cutoff. The
    # swap-intents fallback (maker role, 403 or timeout) carries no do_not_pay, so do_not_pay is None there and the gate uses the cutoff only.
    def gate_of(body):
        return _receipt_pay_gate(body if isinstance(body, dict) else {}, expires_ts=expires_ts, now_ts=now_ts, offer_version=offer_version)
    if isinstance(role, str) and role.lower() == "maker":
        ir = _intents.read_offer_intents(minepoa, offer)
        return dict(_from_intents(ir, ref), status=None, timed_out=False, role="maker", maker_read=maker_read,
                    swap_receipt="skipped: swap-receipt is taker-only (403 for makers)", do_not_pay=None, do_not_pay_reason=None, pay_gate=gate_of({}))
    try:
        try:
            r = minepoa.read("/api/hosted/swap-receipt?" + urllib.parse.urlencode({"offer": offer, "ref": ref}), max_retries=0, timeout=t, failover=False)
        except TypeError:
            r = minepoa.read("/api/hosted/swap-receipt?" + urllib.parse.urlencode({"offer": offer, "ref": ref}))
        w = explicit_warming(r)
        dnp = bool(isinstance(r, dict) and r.get("do_not_pay") is True)
        gate = gate_of(r)
        if w["warming"]:
            return {"read": False, "status": 200, "source": "swap_receipt", "warming": True, "retry_after_seconds": w["retry_after_seconds"], "receipt_ready": None, "broadcast": None,
                    "state": r if isinstance(r, dict) else None, "reason": "swap-receipt answered with a warming body; retry later",
                    "do_not_pay": dnp, "do_not_pay_reason": gate["reason"] if dnp else None, "pay_gate": gate}
        return {"read": True, "status": 200, "source": "swap_receipt", "warming": False, "retry_after_seconds": None, "receipt_ready": receipt_signed_of(r) is True, "broadcast": broadcast_of(r),
                "state": r if isinstance(r, dict) else None, "do_not_pay": dnp, "do_not_pay_reason": gate["reason"] if dnp else None, "pay_gate": gate}
    except Exception as e:
        w = explicit_warming(getattr(e, "body", None), e)
        status = getattr(e, "status", None)
        timed_out = status is None and bool(re.search(r"timeout|timed out", type(e).__name__ + " " + str(e), re.I))
        forbidden = status == 403
        reason = ("swap-receipt is warming; retry later" if w["warming"] else
                  "swap-receipt is taker-only (403, not your intent): makers read receipt state from swap-intents" if forbidden else
                  "swap-receipt needs your hosted bearer (401): the route answered, not warming" if status == 401 else
                  f"swap-receipt did not answer within {round(t)} s (client timeout, not warming)" if timed_out else E.clean_text(str(e)))
        base = {"read": False, "status": status, "source": "swap_receipt", "warming": w["warming"], "retry_after_seconds": w["retry_after_seconds"], "timed_out": timed_out,
                "receipt_ready": None, "reason": reason}
        if forbidden or (timed_out and reread_on_timeout):
            fb = _from_intents(_intents.read_offer_intents(minepoa, offer), ref)
            fb_reason = fb.pop("reason", None)
            return dict(base, **fb, status=status, swap_receipt_status=status, timed_out=timed_out,
                        reread="idempotent re-read of swap-intents after the swap-receipt timeout; nothing resent" if timed_out else None,
                        maker_read=maker_read if forbidden else None, resend=False, do_not_pay=None, do_not_pay_reason=None, pay_gate=gate_of({}),
                        reason=((reason if forbidden else f"{reason}; read from swap-intents instead") if fb["read"] else f"{reason}; swap-intents: {fb_reason}"))
        return dict(base, do_not_pay=None, do_not_pay_reason=None, pay_gate=gate_of(getattr(e, "body", None)))


# ---------- 0.6.7: taker broadcast watchdog ----------
#: Default per-request timeout for the hosted take / complete call. 0.6.9 (W14): 120 s (was 90 s): hosted sign and take calls took up to 99 s.
#: A timeout is an unknown outcome: read state, never resend.
#: 0.7.4 (W9): after a 503 / origin_timeout on take, poll swap-intents this long (seconds) before the one same-key retry.
INTENT_SETTLE = 30.0
INTENT_SETTLE_POLL = 5.0
TAKE_TIMEOUT = 180.0  # 0.7.0 (W14): takes took 87 s and 106 s; at least 180 s
TAKER_BROADCAST_TIMEOUT = 20 * 60.0


def complete_call(minepoa, offer_id, key=None):
    """The hosted complete call for a taker: POST /api/hosted/swap-take with the SAME offer and the SAME Idempotency-Key as the take.
    minepoa go.md and openapi (swapTake) describe this re-call after the maker signs as the step that broadcasts the held payment. A second take can broadcast the held payment, so the SDK sends it at most once and only with autoComplete.
    The SDK never signs: your signer returns the credential header."""
    host = str(getattr(minepoa, "base_url", None) or "https://minepoa.com").rstrip("/")
    return {"method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": offer_id}, "headers": {"Idempotency-Key": key or "<the take's Idempotency-Key>"},
            "url": host + "/api/hosted/swap-take", "note": "hosted complete: re-call of swap-take with the take's key. After the maker receipt it broadcasts the held payment and fills. The SDK never signs."}


def _load_take_record(store, offer_id):
    if store is None or not callable(getattr(store, "get", None)):
        return None
    raw = store.get(f"take:{offer_id}")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return raw if isinstance(raw, dict) else None


def broadcast_held(swap, offer_id, store=None, signer=None, approve=None, auto_complete=False, dry_run=False, timeout=TAKER_BROADCAST_TIMEOUT,
                   take_timeout=TAKE_TIMEOUT, key=None, send=None, now=time.time, lock=None, cache=None, minepoa=None, on_stuck=None, taker=None):
    """Taker broadcast watchdog (a780f044 shape: a paused 'taking' store whose minepoa intent shows receipt_ready true and broadcast false).
    Reads minepoa fill evidence and the intent (read only). Reports stage awaiting_taker_broadcast when the receipt is signed and the held
    payment is not broadcast, with waited_ms since the receipt was first seen and timed_out past timeout (default 20 min).
    The complete call (POST /api/hosted/swap-take, same key) is made ONLY when auto_complete=True (and dry_run=False), at most once per
    offer per store, and never when minepoa shows a fill or when an earlier complete is saved. By default it returns would: "complete".
    Never re-takes, never re-signs, never creates a new payment. The SDK never signs and never holds a key."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    minepoa = minepoa or getattr(swap, "minepoa", None) or swap
    rec = _load_take_record(store, offer_id)
    key = key or (rec or {}).get("key")
    got = read_minepoa_fill(minepoa, offer_id, cache=cache if isinstance(cache, dict) else {})
    try:
        st = swap.status_by_offer_id(offer_id)
    except Exception:
        st = None
    intents = got.get("intents") if isinstance(got.get("intents"), list) else []
    found = _intent_by_taker(got, rec, {"taker": taker} if taker else None)
    intent = found.get("intent") or (intents[0] if len(intents) == 1 else None)
    stored_fill = (rec or {}).get("fill_txid") or (rec or {}).get("fillTxid")
    fill = got.get("fill_txid") or stored_fill or None
    receipt = bool(receipt_signed_of(st, intent) or (isinstance(intent, dict) and intent.get("receipt_ready") is True))
    bc = broadcast_of(intent, st)
    pref = (rec or {}).get("payment_ref") or (rec or {}).get("paymentRef") or payment_ref_from(intent) or payment_ref_from(st)
    reasons = []
    base = {"offer": offer_id, "store_stage": (rec or {}).get("stage"), "fill_txid": fill, "fill_txid_source": "minepoa" if got.get("fill_txid") else ("store" if stored_fill else None),
            "payment_ref": pref, "receipt_ready": receipt, "broadcast": bc, "intents_seen": len(intents), "warming": bool(got.get("warming")),
            "retry_after_seconds": got.get("retry_after_seconds"), "complete_call": complete_call(minepoa, offer_id, key), "sent": False, "would": None, "key": key, "reasons": reasons}

    def fin(d):
        d = dict(d)
        for a, b in (("store_stage", "storeStage"), ("fill_txid", "fillTxid"), ("fill_txid_source", "fillTxidSource"), ("payment_ref", "paymentRef"),
                     ("receipt_ready", "receiptReady"), ("intents_seen", "intentsSeen"), ("retry_after_seconds", "retryAfterSeconds"), ("complete_call", "completeCall"),
                     ("waited_ms", "waitedMs"), ("timed_out", "timedOut"), ("timeout", "timeoutMs")):
            if a in d and b not in d:
                d[b] = d[a]
        return d

    # Plus1 finding (b85acc2c): the offer's fill went to another taker's broadcast intent; ours is signed and not broadcast. A late broadcast would be an orphan payment.
    other_fill = bool(fill) and _intents.fill_owner_of(intents, ref=pref, taker=taker or (rec or {}).get("taker")) == "other"
    if other_fill:
        otc = _intents.other_taker_intent_check(intents, ref=pref, taker=taker or (rec or {}).get("taker"), read=True, warming=False, offer_state="filled")
        return fin(dict(base, status="blocked", would=None, hint="other_taker_intent", other_taker_intent=otc, orphan_risk=True,
                        reasons=["the offer's fill went to another taker's intent and your payment is not broadcast: do not broadcast it (it would be an orphan payment)"]))
    if fill:
        return fin(dict(base, status="filled", stage="filled", reasons=["minepoa (or the store) has a fill: nothing to complete"]))
    # 0.6.8: never broadcast when another taker's intent on this offer is signed or broadcast.
    otc = _intents.other_taker_intent_check(intents, ref=pref, taker=taker or (rec or {}).get("taker"), read=(not got.get("warming")) or len(intents) > 0,
                                           warming=bool(got.get("warming")), offer_state=_intents.offer_state_of_row(got.get("row"), offer_id))
    if not otc["ok"] and otc["hint"] == "other_taker_intent":
        return fin(dict(base, status="blocked", would=None, hint="other_taker_intent", other_taker_intent=otc, reasons=[otc["detail"]]))
    if not intent and not receipt:
        if got.get("warming"):
            return fin(dict(base, status="waiting", stage=(rec or {}).get("stage") or "unknown", would="wait_fill_evidence", reasons=["minepoa reads are warming; retry later, do not complete"]))
        return fin(dict(base, status="no_intent", stage=(rec or {}).get("stage") or "unknown", reasons=["no minepoa intent for this offer is visible; nothing to complete"]))
    if not receipt:
        return fin(dict(base, status="waiting", stage="payment_held_awaiting_receipt", would="wait_receipt", reasons=["the maker receipt is not ready; the held payment waits for it"]))
    if bc is True:
        return fin(dict(base, status="waiting", stage="receipt_ready", would="wait_fill", reasons=["the payment is broadcast; wait for the fill, do not complete again"]))
    seen = (rec or {}).get("receipt_ready_at")
    if seen is None:
        seen = (rec or {}).get("receiptReadyAtMs")
    seen_ms = None
    if isinstance(seen, (int, float)) and not isinstance(seen, bool):
        seen_ms = seen * 1000 if seen < 1e11 else seen
    waited_ms = max(0, now() * 1000 - seen_ms) if seen_ms is not None else None
    timed_out = waited_ms is not None and waited_ms >= timeout * 1000
    prior = int((rec or {}).get("complete_attempts") or (rec or {}).get("completeAttempts") or 0) >= 1 or (rec or {}).get("stage") == "completing"
    view = dict(base, stage="awaiting_taker_broadcast", waited_ms=waited_ms, timed_out=timed_out, timeout=timeout)
    if timed_out:
        msg = "awaiting_taker_broadcast past the watchdog: the maker receipt is signed but the taker's held payment is not broadcast"
        reasons.append(msg)
        if on_stuck:
            try:
                on_stuck({"kind": "awaiting_taker_broadcast", "offer": offer_id, "waited_ms": waited_ms, "message": msg})
            except Exception:
                pass
    if prior:
        return fin(dict(view, status="unknown", reasons=reasons + ["a complete was already sent for this offer (store): read minepoa, do not send another"]))
    if dry_run or auto_complete is not True:
        return fin(dict(view, status="awaiting_taker_broadcast_timeout" if timed_out else "awaiting_taker_broadcast", would="complete",
                        reasons=reasons + ["dry_run: would complete (re-call swap-take with the same key); nothing was sent" if dry_run else
                                           "would complete (re-call swap-take with the same key); pass auto_complete=True to send it"]))
    if not callable(signer):
        raise TypeError("signer is required to complete: a function that returns {'headers': ...} with your credential")
    _need_approve(approve)
    if not key:
        return fin(dict(view, status="blocked", reasons=reasons + ["no Idempotency-Key: pass the take's key or a store that saved it; a new key is never minted for a complete"]))
    ap = _approved(approve, {"kind": "complete", "offer": offer_id, "payment_ref": pref, "idempotency_key": key})
    if not ap["ok"]:
        return fin(dict(view, status="declined", reasons=reasons + [ap["reason"]]))
    if lock is not None and not lock.acquire(f"complete:{offer_id}"):
        raise E.FlowStopped("the complete once-lock is held: read state, do not resend")

    def save_store(**patch):
        if store is not None and callable(getattr(store, "set", None)):
            cur = _load_take_record(store, offer_id) or rec or {"v": 1, "offer": offer_id, "key": key}
            store.set(f"take:{offer_id}", dict(cur, **patch, updated=_iso(now())))

    save_store(stage="completing", complete_attempts=int((rec or {}).get("complete_attempts") or 0) + 1)
    r = _send_write(minepoa, {"method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": offer_id}, "headers": {"Idempotency-Key": key}}, signer, "complete",
                    {"offer": offer_id}, send, timeout=take_timeout)
    if r["status"] not in ("sent", "pending"):
        err = r.get("error")
        snap = take_error_of(err, {"body": getattr(err, "body", None) or r.get("data"), "http_status": getattr(err, "status", None)})
        return fin(dict(view, status="not_accepted" if r["status"] == "not_accepted" else "unknown", sent=True, error=snap,
                        reasons=reasons + [f"complete outcome {r['status']}: read minepoa, do not resend"]))
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    fill_reply = fill_txid_of({"fill_txid": data.get("fill_txid"), "fillTxid": data.get("fillTxid"), "fill": data.get("fill")})
    if fill_reply:
        save_store(stage="filled", fill_txid=fill_reply)
    return fin(dict(view, status="filled" if fill_reply else "completed", stage="filled" if fill_reply else "completing", sent=True,
                    fill_txid=fill_reply or None, fill_txid_source="complete_reply" if fill_reply else None, reply=redact_take_error(data),
                    reasons=reasons + ["complete reply carried the fill" if fill_reply else "complete sent once; run again to read the fill"]))


def _receipt_ready(minepoa, offer_id):
    try:
        r = minepoa.read(f"/api/swap-intents/{offer_id}")
        lst = _list_of(r.get("intents") if isinstance(r, dict) and "intents" in r else r)
        return len(lst) == 1 and isinstance(lst[0], dict) and lst[0].get("receipt_ready") is True
    except E.PoascanError:
        return False


def _recheck_on_minepoa(minepoa, offer_id, ask, cache=None):
    book_unconfirmed = "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later"
    try:
        body = _minepoa_read(minepoa, "/api/swaps")
        st = _read_state(body)
        if st["warming"] or st["unconfirmed"]:
            return book_unconfirmed
        lst = _list_of(body)
        if isinstance(cache, dict) and "list" not in cache:
            cache["list"] = {"items": lst, "warming": False, "retry_after_seconds": st["retry_after_seconds"]}
    except E.PoascanError as e:
        st = _read_state(getattr(e, "body", None), e)
        if st["warming"] or st["unconfirmed"] or getattr(e, "status", None) == 503:
            return book_unconfirmed
        return "could not re-read minepoa /api/swaps to confirm the offer: " + E.clean_text(str(e), 80)
    o = next((x for x in lst if isinstance(x, dict) and (x.get("offer_id") or x.get("id") or x.get("offer")) == offer_id), None)
    if not o:
        return "the offer is not on minepoa /api/swaps any more"
    want = o.get("want") if isinstance(o.get("want"), dict) else {}
    wa = _num(_first(want.get("amount"), o.get("want_amount"), o.get("want")))
    want_to = want.get("to") or o.get("pay_to") or o.get("payTo")
    pin_to = ask.get("pay_to") or ask.get("payTo")
    pin_amt = ask.get("amount") if ask.get("amount") is not None else ask.get("want")
    pin_exp = ask.get("expires_ts") if ask.get("expires_ts") is not None else ask.get("expiresTs")
    if not pin_to or pin_amt is None or pin_exp is None:
        return "refuse to pay: the intent must pin pay_to, amount and expires_ts"
    if not want_to:
        return "the payout address is missing on minepoa"
    if want_to != pin_to:
        return "the payout address on minepoa differs from the pinned value"
    if wa is None:
        return "the amount is missing on minepoa"
    if abs(wa - float(pin_amt)) > 1e-12:
        return "the offer's price on minepoa differs from the pinned value"
    pa = _num(_first(o.get("poa_locked"), o.get("poa"), o.get("amount")))
    if pa is not None and ask.get("poa") is not None and abs(pa - float(ask["poa"])) > 1e-9:
        return "the POA size on minepoa differs from the pinned value"
    exp = _first(o.get("expires_ts"), o.get("exp"), o.get("expiresTs"))
    if exp is not None and pin_exp is not None and abs(float(exp) - float(pin_exp)) > 1:
        return "the expiry on minepoa differs from the pinned value"
    return None



def _payment_ref_of(swap, minepoa, offer_id):
    try:
        v = payment_ref_from(swap.status_by_offer_id(offer_id) or {})
        if v:
            return v
    except E.PoascanError:
        pass
    it = _first_take_intent(minepoa, offer_id)
    return payment_ref_from(it)


def _first_take_intent(minepoa, offer_id):
    try:
        row = minepoa.read(f"/api/swap-intents/{offer_id}")
        lst = _list_of(row.get("intents") if isinstance(row, dict) and "intents" in row else row)
        return lst[0] if lst else None
    except E.PoascanError:
        return None


def take_flow(swap, offer_id, signer, approve, store=None, minepoa=None, send=None, alerts=None, until="filled", notify=None, on_stage=None, recheck=True, wait_ready=True,
              ready_timeout=45 * 60.0, receipt_timeout=24 * 3600.0, fill_timeout=3600.0, settle_timeout=3600.0, poll=30.0, now=time.time,
              stuck_after=20 * 60.0, on_stuck=None, on_awaiting_attestation=None, key=None, dry_run=False, allow_off_market=False, reset_conflict=False, cache=None, taker=None, auto_complete=False, take_timeout=TAKE_TIMEOUT,
              custody=None, hosted_bearer=None, intent_settle=None, intent_settle_poll=None, settle_sleep=None, offer_version_cache=None):
    """The hands-off buy: window, preflight, intent (pinned and rechecked), approve, signer, take, wait for the receipt, complete, wait for the fill (and settlement when until="settled").
    READ minepoa's docs (go.md, skill.md) before relying on this. The SDK never signs and never holds a key: signer({"kind": "take" | "complete" | "job-poll", "request", "intent"}) gets
    the unsigned request and returns {"headers": ...} with your credential (or pass send= to transport it yourself). approve(intent) must return True: put your mandate checks (caps,
    pairs, price bounds, expiry) there. The Idempotency-Key and the stage are saved to store BEFORE each send, so a crash resumes with the same key and never takes twice: a take is sent at
    most twice, always with the same key, and never once the offer shows a take. Run it again with the same store to resume.
    dry_run never writes to the store. A resume re-runs the window check, preflight, the fair-price check and approve before every write, unless a take or payment already went out for that key (then follow that one, never re-send).
    Wake path: pass alerts={"id", "token"} and every wait is alert driven (take, held, receipt, filled, settled) with polling only as the fallback.
    notify({"kind": "filled" | "settled" | "exception" | "stuck", "line", "offer"}) gives two notifications per trade, one for each exception, and a stuck warning if a take stays in fill_pending (or broadcast) longer than stuck_after seconds (default 20 min). The warning never retries a write.
    After a take, payment_ref is saved from the take reply. broadcast:false before the maker receipt is the designed hosted hold: stage payment_held_awaiting_receipt, not an error.
    0.6.7: if broadcast stays false after the receipt is signed, the status is awaiting_taker_broadcast, or awaiting_taker_broadcast_timeout past the watchdog (stuck_after, default 20 min). Never re-sign or create a new payment; re-broadcast the same signed tx.
    A store whose last take ended in take_conflict is terminal: dry_run and resume do not report would: take. Pass reset_conflict to clear it and try again (prefer a fresh key).
    A <=0.6.3 store at stage taking with take_attempts >= 1 and no take_conflict or last_take_error is not auto-resumed: take_flow first checks minepoa for an intent or fill by this taker, adopts one if found, and otherwise returns terminal unresolved_take (would: null) unless reset_conflict is passed. migrate_take_store(record) or migrate_take_store(store, offer_id) marks that store. A taking resume (dry or live) applies the same book_unconfirmed gate as a fresh take. mark_filled is returned only with minepoa fill evidence; if /api/swaps/<id> and the list are both warming, would is wait_fill_evidence. A POASwap /status txid is fill_txid_hint (source poaswap_status), never fill_txid.
    Returns {status: settled | filled | declined | blocked | deferred | not_accepted | waiting | unknown | ended | dry_run | payment_not_broadcast | take_conflict | failed | unresolved_take, stage, offer, key, intent, settlement, record, reasons, payment_ref, broadcast}."""
    if not _hex(offer_id):
        raise ValueError("offer_id must be a 64-hex offer id")
    # 0.6.9 (W23): no take path for a self-custody wallet. Typed unsupported, before any read or write.
    tp = _intents.take_path(custody=custody, hosted_bearer=hosted_bearer, offer=offer_id)
    if tp["status"] == "unsupported":
        return {"status": "unsupported", "stage": "new", "offer": offer_id, "key": None, "intent": None, "settlement": None, "record": None, "reasons": [tp["reason"]],
                "payment_ref": None, "broadcast": None, "would": None, "take_path": tp, "reason_code": tp["reason_code"]}
    if not callable(signer):
        raise TypeError("signer is required: a function that returns {'headers': ...} with your credential")
    _need_approve(approve)
    store = store if store is not None else MemoryStateStore()
    _warn_memory_store("take_flow", store)
    if key is not None and not is_idempotency_key(key):
        raise ValueError("key must be a valid Idempotency-Key (1 to 128 of letters, digits, . _ : -)")
    minepoa = minepoa or swap.minepoa
    rkey = f"take:{offer_id}"
    raw = store.get(rkey)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    rec = raw if isinstance(raw, dict) and raw.get("v") == 1 else {"v": 1, "offer": offer_id, "key": key or new_idempotency_key(f"take-{offer_id[:8]}"), "stage": "new", "take_attempts": 0, "complete_attempts": 0, "history": [], "payment_ref": None}

    def save(**patch):
        nonlocal rec
        rec = dict(rec, **patch, updated=_iso(now()))
        if "stage" in patch:
            rec["history"] = (rec["history"] + [{"stage": patch["stage"], "at": rec["updated"]}])[-40:]
        if not dry_run:
            store.set(rkey, rec)
        if "stage" in patch and on_stage:
            try:
                on_stage({"stage": patch["stage"], "offer": offer_id, "at": rec["updated"]})
            except Exception:
                pass

    fill_cache = cache if isinstance(cache, dict) else {}

    def say(kind, line):
        if notify:
            try:
                notify({"kind": kind, "line": line, "offer": offer_id})
            except Exception:
                pass

    take_ref_note = {"v": None}   # W25
    def out(status, with_settlement=False, **extra):
        settle = None
        if status in ("filled", "settled") or with_settlement:
            try:
                settle = settlement(swap, offer_id, store=store, cache=fill_cache)
            except Exception:
                settle = None
        res = dict({"status": status, "stage": rec["stage"], "offer": offer_id, "key": rec["key"], "intent": rec.get("intent"), "settlement": settle, "record": rec, "reasons": [], "payment_ref": rec.get("payment_ref"), "broadcast": rec.get("broadcast")}, **extra)
        n = take_ref_note["v"]
        res["duplicate_ref"] = bool(n and n["duplicate_ref"])
        res["one_take_count"] = n["one_take_count"] if n else None
        if res["duplicate_ref"]:
            res["reason_code"] = DUPLICATE_REF
        # 0.6.7: mirror fill keys so JS-style fillTxid and snake_case fill_txid agree.
        if "fill_txid" in res and "fillTxid" not in res:
            res["fillTxid"] = res["fill_txid"]
        elif "fillTxid" in res and "fill_txid" not in res:
            res["fill_txid"] = res["fillTxid"]
        return res

    fi = FLOW_STAGES.index

    def take_sent():
        try:
            past = fi(rec["stage"]) >= fi("taking")
        except ValueError:
            past = False
        return (rec.get("take_attempts") or 0) > 0 or bool(rec.get("payment_ref")) or past

    def take_conflicted():
        if rec.get("take_conflict") is True or rec.get("takeConflict") is True:
            return True
        err = rec.get("last_take_error") or rec.get("lastTakeError") or {}
        return isinstance(err, dict) and (err.get("http_status") == 409 or err.get("httpStatus") == 409)

    # S11.4(b): the hosted take (POST /api/hosted/swap-take, then the v1 /api/swap-intents receipt poll) does not apply to a swap v2
    # (attested release) offer. take_flow does not drive a v2 hosted take (that goes through the intent path:
    # build_v2_intent_reserve / build_hosted_v2_intent_reserve), so a FRESH hosted take on a positively detected v2 offer is refused
    # here, read-only, with nothing written and nothing sent, so the SDK never runs the v1 receipt flow against a v2 offer. The
    # /api/swaps row carries no v/release, so the version is read from /api/explorer/tx (cached, one read per offer, shared with the
    # self-custody guard). poascan #323 item 2: an unreadable version now fails closed with swap_v2_unverified (matching the
    # self-custody builder) rather than proceeding as v1, so the SDK never runs the v1 receipt flow against an offer whose version it
    # could not confirm. A take that already went out is never blocked on resume.
    if not take_sent():
        ver = _resolve_offer_version(minepoa, offer_id, offer_version_cache)
        if not ver["read"]:
            return out("unsupported", would=None, reason_code=SWAP_V2_UNVERIFIED, swap_v2=None,
                       reasons=["could not read the offer version at /api/explorer/tx to confirm swap v1: refusing a hosted take that could run the v1 receipt flow against a v2 (attested release) offer. Retry when minepoa is reachable, or take it through the v2 intent path (build_hosted_v2_intent_reserve for hosted bring-your-own-bytes, or build_v2_intent_reserve around a swap-fill you signed)."])
        if ver["is_v2"]:
            return out("unsupported", would=None, reason_code=HOSTED_V2_POLL_UNAVAILABLE, swap_v2=True,
                       reasons=["hosted take of a swap v2 (attested release) offer does not run through take_flow: the SDK would poll the v1 receipt flow, which does not apply to v2. Take it through the v2 intent path (build_hosted_v2_intent_reserve for hosted bring-your-own-bytes, or build_v2_intent_reserve around a swap-fill you signed)."])
    if not (isinstance(raw, dict) and raw.get("v") == 1):
        save()
    if take_conflicted():
        if reset_conflict:
            save(take_conflict=False, takeConflict=False, conflict=None, last_take_error=None, lastTakeError=None, unresolved_take=False, unresolvedTake=False)
        else:
            return out("take_conflict", would=None, needs_reset=True, conflict=rec.get("conflict"), last_take_error=rec.get("last_take_error") or rec.get("lastTakeError"),
                       reasons=["last take ended in take_conflict; pass reset_conflict to clear and try again (prefer a fresh key)"])
    if rec["stage"] == "settled" or (rec["stage"] == "filled" and until != "settled") or rec["stage"] == "ended":
        if rec["stage"] == "ended":
            return out("ended")
        # 0.6.7 (B): a store already at filled still reports its fill: from the store, else confirmed from minepoa.
        fill = rec.get("fill_txid") or rec.get("fillTxid")
        fill_source = "store" if fill else None
        if not fill:
            got = read_minepoa_fill(minepoa, offer_id, cache=fill_cache)
            if got.get("fill_txid"):
                fill, fill_source = got["fill_txid"], "minepoa"
                if not dry_run:
                    save(fill_txid=fill)
        extra = {"fill_txid": fill, "fillTxid": fill, "fill_txid_source": fill_source, "fillTxidSource": fill_source}
        if dry_run:
            extra["would"] = None
        return out(rec["stage"], **extra)
    wopts = {"alerts": alerts, "poll": poll}

    def request():
        return {"method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": offer_id}, "headers": {"Idempotency-Key": rec["key"]}}

    # 0.7.0 (W8): HTTP 503 origin_timeout on a take is an unknown outcome. Read minepoa swap-intents: if this taker has no intent and the read
    # succeeded, retry ONCE with the SAME Idempotency-Key (never a new key). If an intent exists, adopt it (no resend).
    def is_origin_timeout(r):
        e = r.get("error") if isinstance(r, dict) else None
        st = getattr(e, "status", None)
        try:
            txt = json.dumps(getattr(e, "body", None) if getattr(e, "body", None) is not None else (r.get("data") or ""), default=str) + " " + str(e or "")
        except Exception:
            txt = str(e or "")
        return st == 503 and "origin_timeout" in txt.lower()

    def _settle_sleep(sec):
        if settle_sleep is not None:
            settle_sleep(sec)
        else:
            client = minepoa if callable(getattr(minepoa, "_sleep", None)) else swap
            client._sleep(sec)

    def _settle_intent_after_503():
        window = max(0.0, float(INTENT_SETTLE if intent_settle is None else intent_settle))
        poll_s = max(1.0, float(intent_settle_poll or INTENT_SETTLE_POLL))
        t0 = now()
        reads, good = 0, False
        max_reads = int(window // poll_s) + 2
        while reads < max_reads:
            reads += 1
            ir = _intents.read_offer_intents(minepoa, offer_id)
            if ir.get("read") and not ir.get("warming"):
                good = True
                found = _intent_by_taker({"intents": ir["intents"]}, rec, {"taker": taker})
                if found.get("intent"):
                    return {"found": found, "reads": reads, "good_read": good}
            elapsed = now() - t0
            if elapsed >= window:
                break
            _settle_sleep(min(poll_s, window - elapsed))
        return {"found": None, "reads": reads, "good_read": good}

    def send_take_with_origin_timeout_retry():
        r = send1("take", "take_attempts")
        if not is_origin_timeout(r):   # a plain 503 (loading_ledger, warming) is not accepted: no settle, no adopt
            return r
        # 0.7.4 (POASwap W9, 73b388ad): the intent can be created at the 503 time yet swap-intents reads empty for a while. Poll swap-intents
        # for intent_settle seconds (default 30, every intent_settle_poll 5 s) with the SAME Idempotency-Key before the one same-key retry.
        settle = _settle_intent_after_503()
        if settle["found"]:
            save(stage="taken", payment_ref=rec.get("payment_ref") or payment_ref_from(settle["found"]["intent"]))
            return {"status": "sent", "data": {"intent": settle["found"]["intent"]}, "error": None, "origin_timeout": True, "adopted": True,
                    "settle_reads": settle["reads"]}
        if not settle["good_read"]:
            return r
        if int(rec.get("take_attempts") or 0) >= 2:
            return r
        return send1("take", "take_attempts")

    def send1(kind, field):
        if dry_run:
            return {"status": "dry_run", "data": None, "would": kind, "error": None}
        save(stage="taking" if kind == "take" else "completing", **{field: rec[field] + 1})
        try:
            r = _send_write(minepoa, request(), signer, kind, {"offer": offer_id, "intent": rec.get("intent")}, send, timeout=take_timeout)
        except E.PoascanError as e:
            k = E.classify_error(e, write=True)
            if kind == "take" and k["kind"] not in ("reauth", "latched"):
                return {"status": "failed", "data": None, "error": e, "kind": k["kind"], "retry_after_s": k.get("retry_after_s"), "job": None}
            raise
        except Exception as e:
            if kind == "take":
                remember_take_error({"error": e, "data": None})
            raise
        if r["status"] == "pending" and r["job"]:
            save(job_id=r["job"].get("job_id"))
            j = poll_job(minepoa, signer, r["job"].get("job_id"), r["job"].get("poll_url"), store, rec["key"], now=time.monotonic)
            return dict(r, status="sent" if j["status"] == "done" else "unknown", data=j.get("data"))
        return r

    def remember_take_error(r):
        snap = take_error_of(r.get("error"), {"body": (getattr(r.get("error"), "body", None) if r.get("error") is not None else None) or r.get("data"), "http_status": getattr(r.get("error"), "status", None)})
        save(last_take_error=snap)
        return snap

    def stuck(r, kind):
        snap = remember_take_error(r) if kind == "take" else None
        err_extra = {"error": snap, "last_take_error": snap, "http_status": (snap or {}).get("http_status")} if snap else {}
        if r["status"] == "not_accepted":
            field = "take_attempts" if kind == "take" else "complete_attempts"
            save(stage="approved" if kind == "take" else "receipt_ready", **{field: rec[field] - 1})
            return out("not_accepted", retry_after_s=r["retry_after_s"], reasons=["not accepted: wait, then run again with the same store"], **err_extra)
        if r["status"] == "conflict" and kind == "take":
            info = take_conflict_of(getattr(r.get("error"), "body", None) or r.get("data") or r.get("error"), r.get("error"))
            save(stage="approved", take_attempts=max(0, rec["take_attempts"] - 1), last_take_error=snap, take_conflict=True, conflict=info)
            return out("take_conflict", conflict=info, needs_reset=True, reasons=[f"take conflict (409): {info['hint']}: {info['message']}"], payment_ref=rec.get("payment_ref"), **err_extra)
        if r["status"] == "failed" and kind == "take":
            save(stage="approved", take_attempts=max(0, rec["take_attempts"] - 1))
            return out("failed", reasons=["the take was refused; the raw status and body are saved"], **err_extra)
        say("exception", f"{kind} outcome {r['status']}: read the offer, do not resend")
        return out("unknown", reasons=[f"the {kind} outcome is {r['status']}: run again with the same store to read state and resume; the key is saved"], **err_extra)

    def taker_watch(intent, st):
        # 0.6.7: watchdog clock for awaiting_taker_broadcast. Saves receipt_ready_at the first time the signed receipt is seen.
        t0 = rec.get("receipt_ready_at")
        if t0 is None:
            t0 = now()
            if not dry_run:
                save(receipt_ready_at=t0)
        waited = max(0.0, now() - t0)
        timed_out = waited >= stuck_after
        if timed_out:
            msg = "awaiting_taker_broadcast past the watchdog: the maker receipt is signed but the taker's held payment is not broadcast"
            say("stuck", msg)
            if on_stuck:
                try:
                    on_stuck({"kind": "awaiting_taker_broadcast", "offer": offer_id, "waited_ms": waited * 1000, "message": msg})
                except Exception:
                    pass
        return {"receipt_ready": True, "broadcast": False, "waited_ms": waited * 1000, "timed_out": timed_out,
                "payment_ref": rec.get("payment_ref") or payment_ref_from(intent) or payment_ref_from(st), "complete_call": complete_call(minepoa, offer_id, rec.get("key"))}

    def already_filled():
        got = read_minepoa_fill(minepoa, offer_id, cache=fill_cache)
        pref = rec.get("payment_ref") or payment_ref_from(got.get("intent"))
        # Plus1 finding (b85acc2c): a fill that went to another taker's broadcast intent is not this taker's fill; never save it as filled.
        if got.get("fill_txid") and _intents.fill_owner_of(got.get("intents"), ref=pref, taker=taker or rec.get("taker")) == "other":
            return dict(got, fill_txid=None, other_taker_fill=got["fill_txid"])
        if got.get("fill_txid") and not dry_run:
            save(stage="filled", fill_txid=got["fill_txid"], payment_ref=pref or rec.get("payment_ref"))
        return got

    def mark_taken(r=None):
        data = (r or {}).get("data") if isinstance(r, dict) else None
        from_reply = payment_ref_from(data) or payment_ref_from((data or {}).get("take") if isinstance(data, dict) else None) or payment_ref_from(r)
        pref = rec.get("payment_ref") or from_reply or _payment_ref_of(swap, minepoa, offer_id)
        take_ref_note["v"] = note_take_ref(offer_id, from_reply)   # W25
        it = _first_take_intent(minepoa, offer_id)
        bc = broadcast_of(it, None)
        save(stage="taken", payment_ref=pref, broadcast=bc)
        # Hosted hold: payment signed and held, waiting on the maker receipt. Not an error.
        if not receipt_signed_of(None, it) and bc is not True:
            save(stage="payment_held_awaiting_receipt", payment_ref=pref, broadcast=bc)

    def check_broadcast_after_receipt():
        t0 = rec.get("receipt_ready_at")
        if t0 is None:
            t0 = now()
            save(receipt_ready_at=t0)
        it = _first_take_intent(minepoa, offer_id)
        try:
            st = swap.status_by_offer_id(offer_id)
        except E.PoascanError:
            st = None
        bc = broadcast_of(it, st)
        pref = rec.get("payment_ref") or payment_ref_from(it) or payment_ref_from(st)
        save(payment_ref=pref or rec.get("payment_ref"), broadcast=bc)
        if bc is not False:
            return None
        if now() - t0 < stuck_after:
            return out("waiting", reasons=["the maker's receipt is signed; the payment is still held on minepoa (broadcast:false). This is the designed hosted hold until it broadcasts. Run again to keep watching; payment_not_broadcast is only flagged after the watchdog."], payment_ref=rec.get("payment_ref"), broadcast=False)
        msg = "the maker's receipt is signed but the payment tx is still not broadcast, past the watchdog. Re-broadcast the same signed tx; never re-sign or create a new payment."
        say("stuck", msg)
        if on_stuck:
            try:
                on_stuck({"kind": "payment_not_broadcast", "offer": offer_id, "payment_ref": rec.get("payment_ref"), "message": msg})
            except Exception:
                pass
        return out("payment_not_broadcast", reasons=[msg], payment_ref=rec.get("payment_ref"), broadcast=False)

    def fill_txid_from_complete(data):
        if not isinstance(data, dict):
            return None
        for k in ("fill_txid", "fillTxid", "fill_id", "fillId"):
            v = data.get(k)
            if isinstance(v, str) and v:
                return v
        fill = data.get("fill")
        if isinstance(fill, dict):
            for k in ("fill_txid", "fillTxid", "txid", "id"):
                v = fill.get(k)
                if isinstance(v, str) and v:
                    return v
        return None  # never treat broadcast_sig as a fill id

    def apply_complete_reply(r):
        data = r.get("data") if isinstance(r, dict) and isinstance(r.get("data"), dict) else {}
        fill = fill_txid_from_complete(data)
        pref = rec.get("payment_ref") or payment_ref_from(data) or payment_ref_from(data.get("payment")) or payment_ref_from(data.get("take"))
        bc = broadcast_of(data, None)
        patch = {}
        if pref:
            patch["payment_ref"] = pref
        if fill:
            patch["fill_txid"] = fill
        if bc is not None:
            patch["broadcast"] = bc
        if fill:
            save(**patch, stage="filled")
            return True
        if patch:
            save(**patch)
        return False

    if not take_sent():
        w = window(swap)
        if not w["ready"]:
            if not wait_ready:
                return out("deferred", window=w, reasons=[w["message"] or f"window is {w['state']}"])
            say("exception", f"window is {w['state']}: waiting")
            try:
                wait_until_ready(swap, timeout=ready_timeout)
            except E.WaitTimeout as e:
                return out("deferred", window=e.body, reasons=["the window was not ready in time"])
        pf = preflight(swap, offer_id=offer_id, allow_off_market=allow_off_market)
        if not pf["ok"]:
            return out("blocked", reasons=pf["blockers"], preflight=pf)
        save(stage="preflighted")
        q = quote_to_take(swap, offer_id, allow_off_market=allow_off_market)
        if not q["ok"]:
            return out("blocked", reasons=[r["msg"] for r in q["reasons"]])
        a = q["offer"]
        quote = q.get("quote") or {}
        pay_to = a.get("pay_to") or a.get("payTo")
        expires_ts = a.get("expires_ts") if a.get("expires_ts") is not None else a.get("expiresTs")
        if expires_ts is None:
            expires_ts = (quote.get("summary") or {}).get("deadline_ts")
        amount = a.get("amount") if a.get("amount") is not None else a.get("want")
        if not pay_to or amount is None or expires_ts is None:
            return out("blocked", reasons=["refuse to pay: the intent must pin pay_to, amount and expires_ts (one or more is missing)"])
        off_market_warning = next((w["msg"] for w in (q.get("warnings") or []) if w.get("code") == "off_market"), None)
        intent = {"offer": offer_id, "pair": a["pair"], "poa": a["poa"], "want": a["want"], "amount": amount, "pay_to": pay_to, "payTo": pay_to,
                  "payout_state": a["payout_state"], "expires_ts": expires_ts, "expiresTs": expires_ts,
                  "quote_id": quote.get("quote_id"), "fee": E.normalize_fee(quote.get("summary") or quote), "idempotency_key": rec["key"],
                  "maker": a.get("maker") or maker_addr(a), "warnings": q.get("warnings") or [],
                  "off_market_warning": off_market_warning, "offMarketWarning": off_market_warning}
        if recheck:
            bad = _recheck_on_minepoa(minepoa, offer_id, dict(a, pay_to=pay_to, amount=amount, expires_ts=expires_ts), cache=fill_cache)
            if bad:
                return out("blocked", reasons=[bad])
        save(stage="intent", intent=intent)
        ap = _approved(approve, dict({"kind": "take"}, **intent))
        if not ap["ok"]:
            return out("declined", reasons=[ap["reason"]])
        save(stage="approved")
        if dry_run:
            return out("dry_run", would="take", reasons=["dry_run: nothing was sent"])
        with _offer_take_lock(offer_id):
            r = send_take_with_origin_timeout_retry()
        if r["status"] != "sent":
            return stuck(r, "take")
        mark_taken(r)
    if rec["stage"] == "taking":
        got = already_filled()
        try:
            s = swap.status_by_offer_id(offer_id)
        except E.PoascanError:
            s = None
        hint = _status_fill_hint(s)
        found = _intent_by_taker(got, rec, {"taker": taker})
        ours = found.get("intent")
        taken_visible = offer_stage_of(s, {"fill_txid": got.get("fill_txid"), "fills": (got.get("row") or {}).get("fills")}) in _TAKEN
        adopt = bool(ours and (found.get("how") in ("taker", "ref") or taken_visible or is_legacy_taking_store(rec) or rec.get("unresolved_take") is True or rec.get("unresolvedTake") is True))
        if got.get("fill_txid"):
            if dry_run:
                return out("dry_run", would="mark_filled", fill_txid=got["fill_txid"], reasons=["dry_run: minepoa already has a fill; would not re-take or re-complete"])
        elif adopt and (dry_run or auto_complete is not True) and receipt_signed_of(s, ours) and broadcast_of(ours, s) is False and not got.get("warming"):
            # 0.6.7 (D): paused 'taking' store, minepoa intent receipt_ready true and broadcast false (a780f044): awaiting_taker_broadcast.
            wd = taker_watch(ours, s)
            if dry_run:
                return out("dry_run", would="complete", stage="awaiting_taker_broadcast", fill_txid=None,
                           reasons=["dry_run: the take is on minepoa, the maker receipt is signed and the held payment is not broadcast; would complete (same key); nothing was sent"], **wd)
            return out("awaiting_taker_broadcast_timeout" if wd["timed_out"] else "awaiting_taker_broadcast", would="complete", stage="awaiting_taker_broadcast", fill_txid=None,
                       reasons=["the take is on minepoa, the maker receipt is signed and the held payment is not broadcast; would complete (same key). Pass auto_complete=True to send it"], **wd)
        elif adopt and auto_complete is True and receipt_signed_of(s, ours) and broadcast_of(ours, s) is False:
            save(stage="receipt_ready", payment_ref=rec.get("payment_ref") or payment_ref_from(ours), broadcast=False)
        elif adopt:
            if dry_run:
                return out("dry_run", would="mark_taken", fill_txid=None, reasons=["dry_run: a minepoa intent for this taker is already visible; would mark taken and walk receipt/complete"], **hint)
            mark_taken({"data": s})
        elif (is_legacy_taking_store(rec) or rec.get("unresolved_take") is True or rec.get("unresolvedTake") is True) and not reset_conflict:
            if got.get("warming"):
                if dry_run:
                    return out("dry_run", would="wait_fill_evidence", fill_txid=None, warming=True, retry_after_seconds=got.get("retry_after_seconds"), reasons=["dry_run: minepoa intent/fill reads are warming; would not resume a take or mark filled from POASwap /status"], **hint)
                return out("waiting", fill_txid=None, warming=True, retry_after_seconds=got.get("retry_after_seconds"), reasons=["minepoa intent/fill reads are warming; retry later, do not resend the take"], **hint)
            if not dry_run:
                save(unresolved_take=True, unresolvedTake=True)
            return out("unresolved_take", would=None, needs_reset=True, needsReset=True, fill_txid=None, reasons=["a take was sent (legacy store has no take_conflict or last_take_error) but minepoa has no intent or fill for this taker on this offer; pass reset_conflict to try again (prefer a fresh key)"], **hint)
        else:
            gated = _take_book_gate(swap, minepoa, offer_id, fill_cache)
            if gated:
                return out("blocked", would=None, reasons=[gated])
            if dry_run:
                return out("dry_run", would="take", reasons=["dry_run: would resume the take (same key); nothing was sent"])
            if rec["take_attempts"] >= 2:
                return out("unknown", reasons=["two takes were sent with the same key and no take is visible: stop and tell the human"])
            w = window(swap)
            if not w["ready"]:
                return out("deferred", window=w, reasons=["a take is in doubt and the window is not ready: wait, then run again"])
            with _offer_take_lock(offer_id):
                r = send_take_with_origin_timeout_retry()   # same key: a replay returns the original result, never a second take
            if r["status"] != "sent":
                return stuck(r, "take")
            mark_taken(r)
    if rec["stage"] in ("taken", "payment_held_awaiting_receipt"):
        if dry_run:
            got = already_filled()
            ready = bool(got.get("fill_txid")) or receipt_signed_of(None, got.get("intent")) or (got.get("intent") or {}).get("receipt_ready") is True
            if not got.get("fill_txid") and got.get("warming"):
                try:
                    s_held = swap.status_by_offer_id(offer_id)
                except E.PoascanError:
                    s_held = None
                return out("dry_run", would="wait_fill_evidence", fill_txid=None, warming=True, retry_after_seconds=got.get("retry_after_seconds"), reasons=["dry_run: minepoa fill evidence is warming; would not mark filled from POASwap /status"], **_status_fill_hint(s_held))
            would = "mark_filled" if got.get("fill_txid") else ("complete" if ready else "wait_receipt")
            reason = "dry_run: minepoa already has a fill; would not re-complete" if got.get("fill_txid") else ("dry_run: would send complete; nothing was sent" if ready else "dry_run: would wait for the maker receipt; nothing was sent")
            return out("dry_run", would=would, fill_txid=got.get("fill_txid") or None, reasons=[reason])
        early = already_filled()
        if not early.get("fill_txid"):
            w = wait_for(swap, offer_id, "receipt_ready", timeout=receipt_timeout, also=lambda _r: _receipt_ready(minepoa, offer_id), **wopts)
            if w["ended"]:
                save(stage="ended", ended_as=w["ended"])
                say("exception", f"offer ended as {w['ended']} before the receipt")
                return out("ended", with_settlement=True, reasons=[f"the offer ended as {w['ended']}"])
            if not w["reached"]:
                return out("waiting", reasons=["the maker's receipt is not ready yet: run again to keep waiting"])
            save(stage="receipt_ready")
    if rec["stage"] in ("completing", "receipt_ready", "filled"):
        got = {"fill_txid": rec.get("fill_txid")} if rec["stage"] == "filled" else already_filled()
        if got.get("fill_txid"):
            if dry_run:
                return out("dry_run", would="mark_filled", fill_txid=got["fill_txid"], reasons=["dry_run: minepoa already has a fill; would not re-complete"])
        elif rec["stage"] in ("completing", "receipt_ready"):
            try:
                s = swap.status_by_offer_id(offer_id)
            except E.PoascanError:
                s = None
            hint = _status_fill_hint(s)
            if got.get("warming") or (_idx(offer_stage_of(s, {"fill_txid": got.get("fill_txid"), "fills": (got.get("row") or {}).get("fills"), "intent": got.get("intent")})) >= _idx("filled") and not got.get("fill_txid")):
                if dry_run:
                    return out("dry_run", would="wait_fill_evidence", fill_txid=None, warming=bool(got.get("warming")), retry_after_seconds=got.get("retry_after_seconds"), reasons=["dry_run: minepoa fill evidence is warming or missing; would not mark filled from POASwap /status"], **hint)
                return out("waiting", fill_txid=None, warming=bool(got.get("warming")), retry_after_seconds=got.get("retry_after_seconds"), reasons=["minepoa fill evidence is warming or missing; retry later, do not re-complete"], **hint)
            elif dry_run:
                return out("dry_run", would="complete", reasons=["dry_run: would send complete; nothing was sent"])
            elif rec["stage"] == "completing" and rec["complete_attempts"] >= 2:
                return out("unknown", reasons=["two completes were sent with the same key and no fill is visible: stop and tell the human"])
            else:
                if rec["stage"] == "receipt_ready" and auto_complete is not True:
                    it = got.get("intent") or _first_take_intent(minepoa, offer_id)
                    if broadcast_of(it, s) is False:
                        wd = taker_watch(it, s)
                        return out("awaiting_taker_broadcast_timeout" if wd["timed_out"] else "awaiting_taker_broadcast", would="complete", stage="awaiting_taker_broadcast",
                                   reasons=["the maker receipt is signed and the held payment is not broadcast (awaiting_taker_broadcast); would complete (same key). Pass auto_complete=True to send it"], **wd)
                w = window(swap)
                if not w["ready"]:
                    if rec["stage"] == "receipt_ready":
                        try:
                            wait_until_ready(swap, timeout=ready_timeout)
                        except E.WaitTimeout as e:
                            return out("deferred", window=e.body, reasons=["the receipt is ready but the window is not: run again"])
                    else:
                        return out("deferred", window=w, reasons=["a complete is in doubt and the window is not ready: wait, then run again"])
                # 0.6.8: never complete (broadcast the held payment) when another taker's intent on this offer is signed or broadcast.
                arr = got.get("intents") if isinstance(got.get("intents"), list) else []
                ok_read, warming = len(arr) > 0, bool(got.get("warming"))
                if not ok_read:
                    ir = _intents.read_offer_intents(minepoa, offer_id)
                    arr, ok_read, warming = ir["intents"], ir["read"], ir["warming"]
                otc = _intents.other_taker_intent_check(arr, ref=rec.get("payment_ref"), taker=taker or rec.get("taker"), read=ok_read, warming=warming,
                                                        offer_state=_intents.offer_state_of_row(got.get("row"), offer_id))
                if not otc["ok"] and otc["hint"] == "other_taker_intent":
                    return out("blocked", would=None, hint="other_taker_intent", other_taker_intent=otc, reasons=[otc["detail"]])
                r = send1("complete", "complete_attempts")
                if r["status"] != "sent":
                    # 0.7.0 (W2): a fill/complete client timeout can still have applied server-side. Re-read the offer for the fill id; never resubmit.
                    if r["status"] == "unknown":
                        fill_cache.clear()
                        g2 = already_filled()
                        if g2.get("fill_txid"):
                            save(stage="filled", fill_txid=g2["fill_txid"])
                            return out("filled", fill_txid=g2["fill_txid"], reread=True,
                                       reasons=["the complete outcome was unknown, but minepoa shows the fill; not resent"])
                        return out("unknown", reread=True,
                                   reasons=["the complete outcome is unknown and no fill is visible on the offer yet: poll the offer, never resubmit blind"])
                    return stuck(r, "complete")
                apply_complete_reply(r)
    if fi(rec["stage"]) < fi("filled"):
        def warn(ev):
            kind = "awaiting_attestation" if ev.get("kind") == "awaiting_attestation" else "stuck"
            say(kind, ev.get("message"))
            cb = on_awaiting_attestation if kind == "awaiting_attestation" else on_stuck
            if cb:
                try:
                    cb(ev)
                except Exception:
                    pass

        def on_up(e):
            if e.get("stage") == "fill_pending" and rec["stage"] != "fill_pending":
                save(stage="fill_pending")
        f = wait_for(swap, offer_id, "filled", timeout=fill_timeout, stuck_after=stuck_after, on_stuck=warn, on_awaiting_attestation=warn, on_update=on_up, **wopts)
        if f["ended"]:
            save(stage="ended", ended_as=f["ended"])
            say("exception", f"offer ended as {f['ended']}")
            return out("ended", with_settlement=True)
        if not f["reached"]:
            if f.get("stage") == "fill_pending":
                save(stage="fill_pending")
            reason = "fill pending: the node said filled but no fill id has landed yet; run again with the same store to keep waiting" if f.get("stage") == "fill_pending" else "not filled yet: run again to keep waiting"
            return out("waiting", reasons=[reason])
        save(stage="filled")
        say("filled", f"Offer {offer_id[:8]} filled. POA is credited after the network confirms the payment.")
    if until == "settled":
        s = wait_for(swap, offer_id, "settled", timeout=settle_timeout, stuck_after=stuck_after, on_stuck=warn, on_awaiting_attestation=warn, **wopts)
        if not s["reached"]:
            return out("filled", reasons=['filled, not settled yet: run again with until="settled" to keep waiting'])
        save(stage="settled")
        say("settled", f"Offer {offer_id[:8]} settled: POA credited.")
        return out("settled")
    return out("filled")
