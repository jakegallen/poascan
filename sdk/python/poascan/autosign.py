"""0.7.2: maker auto-sign of the release receipt when exactly one intent is on the offer. On by default when a signer is supplied.

0.7.1 approval: Jake, 10:56 AM PT Dec 4 2026. Default-on: Jake, 11:48 to 11:49 AM PT Dec 4 ("Shouldn't we have it on by default";
"Nobody is using it right now besides us"). Opt out with auto_sign=False or enabled=False. An explicit dry_run=True still wins
(signs and posts nothing). The signer hook is supplied by the caller (the key behind offer.want.to); the SDK never holds keys.
It never pays, cancels or submits a tx. The only write is POST /api/swap-receipt {offer, ref, recv_sig}, at most once per ref.
Stdlib only."""
import re
import threading
import time
from datetime import datetime, timezone

from . import errors as E
from .intents import normalize_intent, order_intents, offer_state_of_row, offer_open_of, ts_seconds, scope_pending_receipts
from .selfcustody import POA_CHAIN_ID, receipt_message, verify_offer_receipt, check_signer_hook, base58_encode, base58_decode, _hook_parts
from .swapguard import is_swap_v2_offer
from .swappayv1 import read_swap_refusal as _read_swap_refusal, V1_RECEIPT_CUTOFF_S

# WS32: a receipt post rejected with one of these refusals is terminal for the offer: stop the watcher and never re-post.
_TERMINAL_POST_REFUSALS = ("offer_expired", "offer_closed", "offer_already_filled")

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_POA_ADDR = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")

#: Default poll interval while the offer is open: 5 s (aim: receipt posted within about 15 s of the intent becoming visible).
AUTO_SIGN_POLL_S = 5.0
#: Light-load cap: the poll interval never goes below 3 s.
AUTO_SIGN_MIN_POLL_S = 3.0
#: Longest wait after warming or read errors: 60 s.
AUTO_SIGN_MAX_BACKOFF_S = 60.0
#: Reads (intents, offer) use a 60 s timeout (F51: minepoa reads have taken 21 s).
AUTO_SIGN_READ_TIMEOUT_S = 60.0
#: 0.7.4 fast poll: lowest allowed fast interval 1 s; the fast window is bounded to 30 s after the first intent is seen.
AUTO_SIGN_FAST_MIN_POLL_S = 1.0
AUTO_SIGN_FAST_WINDOW_S = 30.0

AUTO_SIGN_SKIP_REASONS = ("no_intent", "multiple_intents", "terms_mismatch", "already_ready", "offer_not_open", "expired", "receipt_cutoff",
                          "warming", "intents_unreadable", "offer_unreadable", "no_taker", "duplicate_ref", "signer_mismatch", "signer_declined",
                          "bad_signature", "post_declined", "post_rejected", "post_unknown", "opt_in_required", "opted_out", "no_signer")

# Process-wide dedupe: one ref on one offer is signed and posted at most once per process, across watcher instances.
_SIGNED_REFS = {}   # (offer, ref) -> {"signed_at", "posted", "outcome", "sig"}
_SIGNED_LOCK = threading.Lock()


def reset_auto_sign_dedupe():
    """Test helper: clear the process-wide per-ref dedupe."""
    with _SIGNED_LOCK:
        _SIGNED_REFS.clear()


def _read_json(client, path):
    if client is None or not callable(getattr(client, "read", None)):
        return {"ok": False, "body": None, "warming": False, "retry_after_seconds": None, "status": None, "reason": "no client"}
    try:
        try:
            body = client.read(path, max_retries=0, failover=False, timeout=AUTO_SIGN_READ_TIMEOUT_S)
        except TypeError:
            try:
                body = client.read(path, max_retries=0, failover=False)
            except TypeError:
                body = client.read(path)
        w = E.parse_warming(body)
        warming = bool(w.get("warming") or (isinstance(body, dict) and body.get("warming") is True))
        return {"ok": not warming, "body": body, "warming": warming, "retry_after_seconds": w.get("retry_after_seconds") or w.get("ready_eta_seconds"),
                "status": 200, "reason": "warming" if warming else None}
    except Exception as e:  # never raises
        w = E.parse_warming(getattr(e, "body", None) if getattr(e, "body", None) is not None else e)
        status = getattr(e, "status", None)
        warming = bool(w.get("warming") or status == 503)
        not_found = status == 404
        return {"ok": False, "body": getattr(e, "body", None), "not_found": not_found, "warming": warming,
                "retry_after_seconds": w.get("retry_after_seconds") or w.get("ready_eta_seconds") or getattr(e, "retry_after", None),
                "status": status, "reason": "warming" if warming else "not_found" if not_found else E.clean_text(str(e), 100)}


def _list_of(b):
    if isinstance(b, list):
        return b
    if isinstance(b, dict) and isinstance(b.get("intents"), list):
        return b["intents"]
    return []


def _pick_offer(body, oid):
    if isinstance(body, list):
        return next((x for x in body if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == oid), None)
    if not isinstance(body, dict):
        return None
    for k in ("offer", "swap", "row"):
        if isinstance(body.get(k), dict):
            return {**body, **body[k]}
    for k in ("offers", "swaps"):
        if isinstance(body.get(k), list):
            return next((x for x in body[k] if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == oid), None)
    return body


def _str(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    return None


def _maker_of(o):
    m = o.get("maker")
    if isinstance(m, str):
        return m
    if isinstance(m, dict):
        return m.get("addr") or m.get("address")
    return o.get("from")


def _amount_micros(o):
    raw = o.get("amount", o.get("poa_locked", o.get("poa_amount", o.get("poa"))))
    if raw is None:
        return None
    s = str(raw).strip()
    if not re.match(r"^\d+(\.\d{1,6})?$", s):
        return None
    w, _, f = s.partition(".")
    return str(int(w) * 1000000 + int((f + "000000")[:6]))


def offer_terms_of(row, offer_id=None, chain_id=None):
    """The offer terms the receipt message binds, normalized for comparison (pure). Missing fields are None."""
    o = row if isinstance(row, dict) else {}
    if isinstance(o.get("body"), dict):
        o = o["body"]
    w = o.get("want") if isinstance(o.get("want"), dict) else {}
    exp = o.get("expires_ts", o.get("expiresTs"))
    exp_ok = isinstance(exp, int) and not isinstance(exp, bool)
    if not exp_ok and exp is not None and ts_seconds(exp) is not None and float(exp) == int(float(exp)):
        exp, exp_ok = int(float(exp)), True
    ch = _str(w.get("chain", o.get("want_chain")))
    return {
        "offer": offer_id or o.get("offer_id") or o.get("id"),
        "maker": _maker_of(o),
        "poa_micros": _amount_micros(o),
        "want_chain": ch.lower() if ch else None,
        "want_asset": _str(w.get("asset", o.get("want_asset"))),
        "want_amount": _str(w.get("amount", o.get("want_amount"))),
        "want_to": _str(w.get("to", o.get("pay_to", o.get("want_to")))),
        "expires_ts": exp if exp_ok else None,
        "chain_id": chain_id or o.get("cid") or o.get("chain_id"),
    }


_TERM_KEYS = ("offer", "maker", "poa_micros", "want_chain", "want_asset", "want_amount", "want_to", "expires_ts", "chain_id")


def _same_addr(chain, a, b):
    if re.match(r"^(ethereum|base)$", str(chain)) and a.startswith("0x") and b.startswith("0x"):
        return a.lower() == b.lower()
    return a == b


def _same_amount(a, b):
    if a == b:
        return True
    n = lambda x: re.sub(r"\.$", "", re.sub(r"(\.\d*?)0+$", r"\1", x)) if re.match(r"^\d+(\.\d+)?$", x) else x
    return n(a) == n(b)


def compare_offer_terms(live, expected):
    """Compare live offer terms with the expected terms (pure). {"match", "mismatches": [...], "missing": [...]}. Fails closed on missing fields."""
    mismatches, missing = [], []
    for k in _TERM_KEYS:
        a = (live or {}).get(k)
        b = (expected or {}).get(k)
        if a is None or b is None:
            missing.append(k)
            continue
        if k == "want_to":
            eq = _same_addr((live or {}).get("want_chain"), str(a), str(b))
        elif k == "want_amount":
            eq = _same_amount(str(a), str(b))
        else:
            eq = str(a) == str(b)
        if not eq:
            mismatches.append(k)
    return {"match": not mismatches and not missing, "mismatches": mismatches, "missing": missing}


def _reply_ready(reply, ref):
    if not isinstance(reply, dict):
        return False
    if reply.get("receipt_ready") is True or reply.get("receiptReady") is True:
        return not reply.get("ref") or reply.get("ref") == ref
    return False


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z").replace(".000Z", "Z")


class AutoSignHandle:
    """Handle returned by auto_sign_receipts: stop(), wait(timeout), status(), events, done (summary or None while running)."""

    def __init__(self):
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self.done = None
        self.events = []
        self._status = None
        self._stop_reason = None

    def stop(self, reason="stopped"):
        if self._stop_reason is None:
            self._stop_reason = reason
        self._stop.set()
        self._wake.set()
        return self

    def notify(self, event=None):
        """0.7.4 push / webhook entry point: poll now instead of waiting out the interval. A speed hint only: the next poll re-reads
        minepoa and applies every guard."""
        self._wake.set()
        return True

    def wait(self, timeout=None):
        if self._thread is not None:
            self._thread.join(timeout)
        return self.done

    def status(self):
        return dict(self._status or {})


def auto_sign_receipts(minepoa, offer=None, offer_id=None, terms=None, signer=None, enabled=None, auto_sign=None, dry_run=None, live=None, approve=None,
                       poll_s=AUTO_SIGN_POLL_S, max_backoff_s=AUTO_SIGN_MAX_BACKOFF_S, stop_when_signed=True, max_polls=None,
                       fast_poll_s=None, fast_poll_window_s=30.0,
                       on_signed=None, on_skip=None, on_dry_run=None, on_poll=None, on_stop=None, sleep=None, now=None, send=None,
                       chain_id=None, background=True, pending_receipts=None):
    """0.7.2 maker auto-sign watcher for ONE offer. On by default, live, when a signer is supplied. See JS autoSignReceipts.

    Opt out with auto_sign=False or enabled=False. An explicit dry_run=True always wins (signs and posts nothing). With no signer the
    watcher skips with no_signer. Signs only when the intents read succeeded (not warming), exactly ONE intent is on the offer, it is not
    receipt_ready, the offer is open and unexpired, and the live offer terms equal the expected terms. Runs in a background thread unless
    background=False (then it runs inline until it stops). Returns an AutoSignHandle with stop(), wait(), status() and events.
    0.7.6: pending_receipts is an unscoped hosted swap-pending-receipts reply the caller already has (or a function returning it). It is
    scoped to this offer with scope_pending_receipts, and a ref it lists as already signed is never signed. The SDK never calls the hosted signer."""
    oid = offer_id or (offer if isinstance(offer, str) else (offer.get("offer_id") or offer.get("id")) if isinstance(offer, dict) else None)
    if not _HEX64.match(str(oid or "")):
        raise ValueError("offer must be a 64-hex offer id or an offer row with offer_id")
    if signer is not None:
        check_signer_hook(signer, need_address=False)
        from .selfcustody import _SECRET_KEYS
        leak = [k for k in _SECRET_KEYS if hasattr(signer, k)]   # class attributes too, not only instance attributes
        if leak:
            raise ValueError(f"signer must not carry key material ({', '.join(leak)}); pass only {{address, sign}}")
    opted_out = auto_sign is False or enabled is False
    explicit_dry = dry_run is True or (live is False and dry_run is not False)
    posting = (not opted_out) and (not explicit_dry)
    interval = max(AUTO_SIGN_MIN_POLL_S, float(poll_s or AUTO_SIGN_POLL_S))
    backoff_cap = max(interval, float(max_backoff_s or AUTO_SIGN_MAX_BACKOFF_S))
    now = now or (lambda: time.time() * 1000)
    h = AutoSignHandle()

    def _sleep(s):
        if h._wake.is_set():
            h._wake.clear()
            return
        if sleep is not None:
            sleep(s)   # an injected sleep cannot be interrupted by notify(); the next sleep can
        else:
            h._wake.wait(s)
        h._wake.clear()

    expected = None
    if isinstance(terms, dict):
        expected = offer_terms_of(terms, terms.get("offer") or terms.get("offer_id") or oid, terms.get("chain_id") or terms.get("chainId") or chain_id or POA_CHAIN_ID)
    elif isinstance(offer, dict):
        expected = offer_terms_of(offer, oid, chain_id or offer.get("cid") or offer.get("chain_id") or POA_CHAIN_ID)

    signed = []
    st = {"polls": 0, "warm_streak": 0, "next_delay": interval, "last_skip": None, "intent_seen_at": None}
    fast = max(AUTO_SIGN_FAST_MIN_POLL_S, float(fast_poll_s)) if fast_poll_s else None

    def delay():
        if fast and st["intent_seen_at"] is not None and (now() - st["intent_seen_at"]) / 1000 <= fast_poll_window_s and st["warm_streak"] == 0:
            return fast
        return st["next_delay"]
    dry_reported = set()

    def emit(kind, ev):
        e = {"kind": kind, "at": _iso(now()), "offer": oid, "dry_run": not posting, **ev}
        h.events.append(e)
        cb = {"signed": on_signed, "skip": on_skip, "dry_run": on_dry_run, "poll": on_poll}.get(kind)
        if callable(cb):
            try:
                cb(e)
            except Exception:
                pass
        return e

    def skip(reason, detail, **extra):
        k = f"{reason}:{extra.get('ref') or ''}"
        if st["last_skip"] == k:
            return None
        st["last_skip"] = k
        return emit("skip", {"reason": reason, "detail": detail, **extra})

    last_scope = {"v": None}

    def read_pending():
        if pending_receipts is None:
            return None
        try:
            return pending_receipts(offer=oid) if callable(pending_receipts) else pending_receipts
        except Exception:
            return None

    def read_both():
        ir = _read_json(minepoa, f"/api/swap-intents/{oid}")
        orr = _read_json(minepoa, f"/api/swaps/{oid}")
        if pending_receipts is not None:
            ir = dict(ir, pending=read_pending())
        return ir, orr

    def intents_of(ir):
        return [x for x in (normalize_intent(r, i) for i, r in enumerate(_list_of(ir.get("body"))) if isinstance(r, dict)) if x["ref"]]

    def decide(ir, orr):
        nonlocal expected
        retry = max(ir.get("retry_after_seconds") or 0, orr.get("retry_after_seconds") or 0) or None
        if ir.get("warming") or orr.get("warming"):
            return {"action": "skip", "reason": "warming", "detail": "minepoa is warming (503); backing off", "retry_after_seconds": retry}
        if not ir.get("ok"):
            return {"action": "skip", "reason": "intents_unreadable", "detail": f"could not read swap-intents: {ir.get('reason') or 'unknown'}", "retry_after_seconds": retry}
        if not orr.get("ok"):
            return {"action": "skip", "reason": "offer_unreadable", "detail": f"could not read the offer: {orr.get('reason') or 'unknown'}", "retry_after_seconds": retry}
        row = _pick_offer(orr.get("body"), oid)
        row = row if isinstance(row, dict) else {}
        live_terms = offer_terms_of(row, oid, row.get("cid") or row.get("chain_id") or chain_id or POA_CHAIN_ID)
        state = offer_state_of_row(orr.get("body"), oid)
        if live_terms["expires_ts"] is not None and live_terms["expires_ts"] <= now() / 1000:
            return {"action": "skip", "reason": "expired", "detail": "the offer has expired", "state": state, "stop": True}
        # WS32: a v1 offer inside the 900 s receipt cutoff cannot have its receipt broadcast anymore; stop before signing. v2 keeps its own cutoff.
        if live_terms["expires_ts"] is not None and not is_swap_v2_offer(row) and (live_terms["expires_ts"] - now() / 1000) <= V1_RECEIPT_CUTOFF_S:
            return {"action": "skip", "reason": "receipt_cutoff", "detail": f"the offer is inside the {V1_RECEIPT_CUTOFF_S} s receipt cutoff: do not sign a release receipt", "state": state, "stop": True}
        if offer_open_of(state) is False:
            return {"action": "skip", "reason": "offer_not_open", "detail": f"offer state {state}", "state": state,
                    "stop": re.search(r"filled|settled|cancelled|canceled|refunded|closed", str(state), re.I) is not None}
        if state is None:
            return {"action": "skip", "reason": "offer_unreadable", "detail": "the offer row has no state"}
        ordered = order_intents(intents_of(ir))
        if expected is None and live_terms["maker"] and live_terms["want_to"]:
            expected = dict(live_terms)
        if len(ordered) == 0:
            return {"action": "skip", "reason": "no_intent", "detail": "no intent on the offer yet", "intent_count": 0}
        if len(ordered) > 1:
            return {"action": "skip", "reason": "multiple_intents", "detail": f"{len(ordered)} intents on the offer: auto-sign only when exactly one",
                    "intent_count": len(ordered), "refs": [x["ref"] for x in ordered]}
        only = ordered[0]
        cmp = compare_offer_terms(live_terms, expected)
        if not cmp["match"]:
            parts = cmp["mismatches"] + [m + " missing" for m in cmp["missing"]]
            return {"action": "skip", "reason": "terms_mismatch", "detail": f"offer terms differ from the expected terms ({', '.join(parts)})",
                    "mismatches": cmp["mismatches"], "missing": cmp["missing"], "ref": only["ref"]}
        if only["receipt_ready"]:
            return {"action": "skip", "reason": "already_ready", "detail": "the one intent is already receipt_ready", "ref": only["ref"], "stop": stop_when_signed}
        if ir.get("pending") is not None:
            raw = [r for r in _list_of(ir.get("body")) if isinstance(r, dict)]
            sc = scope_pending_receipts(checkin=ir["pending"], offer=oid, intents_by_offer={oid: raw})
            last_scope["v"] = {"to_sign": sc["to_sign_count"], "already_signed": sc["already_signed_count"], "other_offers": sc["other_offers_count"]}
            if any(e.get("ref") == only["ref"] for e in sc["already_signed"]):
                return {"action": "skip", "reason": "already_ready", "detail": "the scoped pending-receipts reply lists this ref as already signed", "ref": only["ref"], "stop": stop_when_signed}
        with _SIGNED_LOCK:
            prev = _SIGNED_REFS.get((oid, only["ref"]))
        if prev and (prev.get("posted") or not prev.get("sig")):
            return {"action": "skip", "reason": "duplicate_ref", "detail": "this process already posted (or attempted to post) a receipt for this ref; never signs or posts twice",
                    "ref": only["ref"], "stop": stop_when_signed}
        if not only["taker"] or not _POA_ADDR.match(only["taker"]):
            return {"action": "skip", "reason": "no_taker", "detail": "the intent has no poa1 taker address", "ref": only["ref"]}
        try:
            message = receipt_message(row, offer_id=oid, taker=only["taker"], ref=only["ref"], chain_id=live_terms["chain_id"] or POA_CHAIN_ID)
        except Exception as e:
            return {"action": "skip", "reason": "terms_mismatch", "detail": f"cannot build the receipt message: {E.clean_text(str(e), 120)}", "ref": only["ref"]}
        signer_addr = _hook_parts(signer)[0] if signer is not None else None
        if isinstance(signer_addr, str) and signer_addr and live_terms["want_to"] and not _same_addr(live_terms["want_chain"], signer_addr, live_terms["want_to"]):
            return {"action": "skip", "reason": "signer_mismatch", "detail": "signer.address is not the key behind offer.want.to; only that key signs the receipt",
                    "ref": only["ref"]}
        return {"action": "sign", "ref": only["ref"], "taker": only["taker"], "message": message, "row": row, "state": state, "intent_count": 1}

    def post_once(receipt):
        request = {"method": "POST", "path": "/api/swap-receipt", "body": {"offer": receipt["offer"], "ref": receipt["ref"], "recv_sig": receipt["recv_sig"]}}
        try:
            reply = send(request) if send else minepoa.request("POST", "/api/swap-receipt", None, request["body"], max_retries=0, timeout=AUTO_SIGN_READ_TIMEOUT_S)
            return request, reply, None
        except Exception as e:
            return request, getattr(e, "body", None), e

    def reread_ready(ref):
        r = _read_json(minepoa, f"/api/swap-intents/{oid}")
        if not r.get("ok"):
            return {"read": False, "receipt_ready": None, "warming": r.get("warming")}
        it = next((x for x in intents_of(r) if x["ref"] == ref), None)
        return {"read": True, "receipt_ready": it["receipt_ready"] if it else None, "warming": False}

    def act(d):
        base = {"ref": d["ref"], "taker": d["taker"], "message": d["message"]}
        if not posting:
            if d["ref"] not in dry_reported:
                dry_reported.add(d["ref"])
                emit("dry_run", {**base, "would_sign": True, "signed": False, "posted": False,
                                 "request": {"method": "POST", "path": "/api/swap-receipt", "body": {"offer": oid, "ref": d["ref"], "recv_sig": "<signature from your signer>"}},
                                 "detail": "dry run: would sign and post this receipt; nothing signed or posted. Omit dry_run (or pass live=True) to post."})
            return {"done": False}
        if signer is None:
            skip("signer_declined", "no signer hook supplied", **base)
            return {"done": False}
        if callable(approve):
            try:
                a = approve({"kind": "maker-auto-sign-receipt", "offer": oid, "ref": d["ref"], "taker": d["taker"], "message": d["message"]})
            except Exception:
                a = False
            if not (a is True or (isinstance(a, dict) and a.get("ok") is True)):
                skip("post_declined", "approve() did not allow this receipt", **base)
                return {"done": False}
        pre_i, pre_o = read_both()
        again = decide(pre_i, pre_o)
        if again["action"] != "sign" or again["ref"] != d["ref"]:
            if again["action"] == "skip":
                skip(again["reason"], f"changed before signing: {again['detail']}", ref=d["ref"])
            return {"done": False}
        key = (oid, d["ref"])
        with _SIGNED_LOCK:
            prior = _SIGNED_REFS.get(key)
        sig = prior.get("sig") if prior and not prior.get("posted") else None   # signed earlier but not posted: reuse, never sign twice
        if not sig:
            try:
                r = _hook_parts(signer)[1]({"kind": "swap-receipt", "offer": oid, "ref": d["ref"], "taker": d["taker"],
                                            "algorithm": _hook_parts(signer)[3] or "ed25519", "scheme": "poa-swapfill-v1", "encoding": "utf8",
                                            "message": d["message"], "bytes": d["message"].encode("utf-8")})
                if isinstance(r, str):
                    sig = r
                elif isinstance(r, (bytes, bytearray)):
                    sig = base58_encode(r)
                elif isinstance(r, dict) and isinstance(r.get("signature"), str):
                    sig = r["signature"]
                if sig:
                    base58_decode(sig)
            except Exception:
                sig = None
        if not sig:
            skip("signer_declined", "the receipt signer returned no signature", **base)
            return {"done": False}
        with _SIGNED_LOCK:
            _SIGNED_REFS[key] = {"signed_at": now(), "posted": False, "outcome": "signed", "sig": sig}
        v = verify_offer_receipt(offer=d["row"], offer_id=oid, ref=d["ref"], taker=d["taker"], recv_sig=sig, chain_id=chain_id or (expected or {}).get("chain_id") or POA_CHAIN_ID)
        if v.get("verified") is False:
            with _SIGNED_LOCK:
                _SIGNED_REFS[key] = {"signed_at": now(), "posted": True, "outcome": "bad_signature"}
            skip("bad_signature", "the signature does not verify against the want.to key for this offer, ref and terms", **base)
            return {"done": False}
        receipt = {"offer": oid, "ref": d["ref"], "recv_sig": sig}
        pre_post = _read_json(minepoa, f"/api/swap-intents/{oid}")
        pre_list = intents_of(pre_post) if pre_post.get("ok") else None
        if pre_list is None or len(pre_list) != 1 or pre_list[0]["ref"] != d["ref"] or pre_list[0]["receipt_ready"]:
            reason = ("warming" if pre_post.get("warming") else "intents_unreadable") if pre_list is None else "no_intent" if len(pre_list) == 0 \
                else "multiple_intents" if len(pre_list) > 1 else "terms_mismatch" if pre_list[0]["ref"] != d["ref"] else "already_ready"
            skip(reason, "changed before posting: the signed receipt was not posted", ref=d["ref"])
            return {"done": False}
        # WS32: re-check the v1 900 s receipt cutoff on the pre-post re-read too. A receipt signed just outside the window must not be posted
        # inside it. The offer's expires_ts is immutable, so the pinned expected terms carry it; a v2 offer keeps its own cutoff.
        pre_exp = (expected or {}).get("expires_ts")
        if pre_exp is not None and not is_swap_v2_offer(d["row"]) and (pre_exp - now() / 1000) <= V1_RECEIPT_CUTOFF_S:
            skip("receipt_cutoff", f"the offer entered the {V1_RECEIPT_CUTOFF_S} s receipt cutoff before posting: the signed receipt was not posted", ref=d["ref"])
            return {"done": True, "reason": "receipt_cutoff"}
        request, reply, error = post_once(receipt)
        with _SIGNED_LOCK:
            _SIGNED_REFS[key]["posted"] = True   # one post per ref, whatever the outcome: never re-post blind
        status = getattr(error, "status", None)
        reread = None
        if error is None and _reply_ready(reply, d["ref"]):
            outcome = "posted"
        elif error is None and isinstance(reply, dict) and reply.get("ok") is True:
            outcome = "posted"
        elif status is not None and 400 <= status < 500 and status not in (408, 429):
            outcome = "rejected"
        else:
            outcome = "unknown"
        if outcome != "posted":
            reread = reread_ready(d["ref"])
            if reread["receipt_ready"] is True:
                outcome = "posted"
        with _SIGNED_LOCK:
            _SIGNED_REFS[key]["outcome"] = outcome
        if outcome == "posted":
            signed.append(d["ref"])
            emit("signed", {**base, "receipt": receipt, "posted": True, "signed": True, "verified": v.get("verified"), "reply": reply,
                            "http_status": status, "confirmed_by": "swap-intents reread" if reread else "post reply"})
            return {"done": stop_when_signed, "reason": "signed"}
        if outcome == "rejected":
            # WS32: a 409 offer_expired (or offer_closed / offer_already_filled) is terminal: stop this watcher, never re-post.
            sr = _read_swap_refusal(reply if reply is not None else getattr(error, "body", None), status=status)
            terminal = sr["known"] and sr["reason"] in _TERMINAL_POST_REFUSALS
            detail = ("refused (" + sr["reason"] + ")") if sr["known"] else E.clean_text(str((reply.get("error") if isinstance(reply, dict) else None) or (error or "")), 120)
            skip("post_rejected", f"POST /api/swap-receipt answered HTTP {status}: {detail}", http_status=status, reread=reread, refusal=sr if sr["known"] else None, **base)
            return {"done": True, "reason": "post_rejected"} if terminal else {"done": False}
        skip("post_unknown", "the receipt post outcome is unknown; re-read swap-intents for receipt_ready; never re-post", http_status=status, reread=reread, **base)
        return {"done": False}

    def backoff(retry_after):
        st["warm_streak"] += 1
        try:
            ra = float(retry_after) * 1000 / 1000 if retry_after is not None else 0
        except (TypeError, ValueError):
            ra = 0
        expo = interval * 2 ** min(st["warm_streak"], 6)
        st["next_delay"] = min(backoff_cap, max(interval, ra, expo))

    def summary(reason):
        s = {"offer": oid, "stopped": True, "reason": reason, "polls": st["polls"], "dry_run": not posting, "signed_refs": list(signed), "events": len(h.events)}
        if callable(on_stop):
            try:
                on_stop(s)
            except Exception:
                pass
        return s

    def loop():
        reason = None
        if opted_out:
            skip("opted_out", "maker auto-sign was opted out; omit auto_sign=False (or enabled=False) to run. It is on by default when a signer is supplied.")
            h.done = summary("disabled")
            return
        if posting and signer is None:
            skip("no_signer", "no receipt signer hook supplied; auto-sign cannot post. Pass signer for the key behind offer.want.to, or auto_sign=False to opt out.")
            h.done = summary("no_signer")
            return
        while not h._stop.is_set():
            st["polls"] += 1
            t0 = now()
            ir, orr = read_both()
            if h._stop.is_set():
                break
            if st["intent_seen_at"] is None and ir.get("ok") and not ir.get("warming") and any(isinstance(x, dict) for x in _list_of(ir.get("body"))):
                st["intent_seen_at"] = now()
            d = decide(ir, orr)
            emit("poll", {"poll": st["polls"], "action": d["action"], "reason": d.get("reason"), "intent_count": d.get("intent_count"), "read_ms": now() - t0})
            if d["action"] == "skip":
                extra = {"ref": d.get("ref"), "retry_after_seconds": d.get("retry_after_seconds")}
                if "mismatches" in d:
                    extra.update(mismatches=d["mismatches"], missing=d["missing"])
                if "state" in d:
                    extra["state"] = d["state"]
                skip(d["reason"], d["detail"], **extra)
                if d["reason"] in ("warming", "intents_unreadable", "offer_unreadable"):
                    backoff(d.get("retry_after_seconds"))
                else:
                    st["warm_streak"] = 0
                    st["next_delay"] = interval
                if d.get("stop"):
                    reason = d["reason"]
                    break
            else:
                st["warm_streak"] = 0
                st["next_delay"] = interval
                st["last_skip"] = None
                r = act(d)
                if r["done"]:
                    reason = r.get("reason")
                    break
            if max_polls is not None and st["polls"] >= max_polls:
                reason = reason or "max_polls"
                break
            if h._stop.is_set():
                break
            _sleep(delay())
        h.done = summary(reason or h._stop_reason or "stopped")

    def status():
        return {"offer": oid, "running": not h._stop.is_set() and h.done is None, "polls": st["polls"], "dry_run": not posting,
                "next_delay_s": st["next_delay"], "signed_refs": list(signed), "scope": last_scope["v"]}
    h.status = status

    if background:
        t = threading.Thread(target=loop, name="poascan-auto-sign", daemon=True)
        h._thread = t
        t.start()
    else:
        loop()
    return h

AUTO_SIGN_ONE_LINER = "auto_sign_receipts(minepoa, offer=txid, terms=signed_offer, signer=receipt_signer)"


def maybe_start_auto_sign_after_offer(minepoa, signed=None, txid=None, receipt_signer=None, auto_sign=None, **watch_opts):
    """After a self-custody swap-offer is accepted, start the auto-sign watcher when a receipt signer (the key behind want.to) is supplied.
    Opt out with auto_sign=False. When no receipt signer is given, returns a one-line hint and does not start a watcher."""
    hint = AUTO_SIGN_ONE_LINER
    if not isinstance(signed, dict) or signed.get("type") != "swap-offer":
        return {"auto_sign": None, "auto_sign_hint": None, "auto_sign_started": False}
    if auto_sign is False:
        return {"auto_sign": None, "auto_sign_hint": hint, "auto_sign_started": False}
    if receipt_signer is None:
        return {"auto_sign": None, "auto_sign_hint": hint, "auto_sign_started": False}
    oid = txid or signed.get("offer_id") or signed.get("id")
    handle = auto_sign_receipts(minepoa, offer={**signed, "offer_id": oid, "id": oid}, offer_id=oid, terms=signed, signer=receipt_signer, **watch_opts)
    return {"auto_sign": handle, "auto_sign_hint": None, "auto_sign_started": True}

