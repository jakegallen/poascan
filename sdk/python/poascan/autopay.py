"""0.7.4: taker auto-pay. Parallel to maker auto-sign (autosign.py). ON and live when a payer hook is supplied (Jake, 1:18 PM PT Dec 4 2026:
"the whole process is for efficiency"). Opt out with auto_pay=False or enabled=False. An explicit dry_run=True still wins.
Pays only when the taker's intent is receipt_ready AND the maker receipt verifies (verify_offer_receipt) AND the offer terms match the expected
terms exactly (want amount, pay-to, memo) for that ref. One payment per ref: a process-wide record plus an optional lock store and journal.
The SDK never holds keys: it only calls the caller-supplied payer hook, and refuses a payer that carries key material. Stdlib only."""
import re
import threading
import time
from datetime import datetime, timezone

from . import errors as E
from .intents import normalize_intent, offer_state_of_row, offer_open_of, other_taker_intent_check, fill_beats_book
from .selfcustody import POA_CHAIN_ID, verify_offer_receipt
from .autosign import offer_terms_of, compare_offer_terms, _read_json, _list_of, _pick_offer
from .swapguard import is_swap_v2_offer
from .swappayv1 import V1_RECEIPT_CUTOFF_S, receipt_pay_gate
from .risk import risk_limits, _num as _num_or_none

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_SECRET_KEYS = ("privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk", "keypair", "key")

AUTO_PAY_POLL_S = 5.0
AUTO_PAY_MIN_POLL_S = 3.0
AUTO_PAY_MAX_BACKOFF_S = 60.0
AUTO_PAY_READ_TIMEOUT_S = 60.0

AUTO_PAY_SKIP_REASONS = ("opted_out", "no_payer", "no_intent", "ref_not_on_offer", "not_ready", "receipt_missing",
                         "receipt_not_verified", "receipt_unreadable", "terms_mismatch", "memo_mismatch", "other_taker_intent", "already_broadcast", "offer_not_open",
                         "expired", "offer_expiring", "do_not_pay", "hold_passed", "warming", "intents_unreadable", "offer_unreadable",
                         "duplicate_ref", "risk_limit", "kill_switch", "payer_declined", "pay_unknown")

_PAID_REFS = {}   # (offer, ref) -> {"at", "state"}
_PAID_LOCK = threading.Lock()


def reset_auto_pay_dedupe():
    """Test helper: clear the process-wide per-ref payment record."""
    with _PAID_LOCK:
        _PAID_REFS.clear()


def _payer_parts(payer):
    if isinstance(payer, dict):
        return payer.get("pay"), set(payer.keys())
    keys = {k for k in _SECRET_KEYS if hasattr(payer, k)}   # class attributes too, not only instance attributes
    return getattr(payer, "pay", None), keys


def check_payer_hook(payer):
    """A payer hook is a function pay(payload) or an object/dict with pay(payload). Key material is refused."""
    if payer is None:
        raise ValueError("payer is required: a function pay(payload) or {pay(payload)} supplied by the caller; the SDK never holds keys")
    if callable(payer) and not isinstance(payer, dict) and not hasattr(payer, "pay"):
        return payer
    pay, keys = _payer_parts(payer)
    leak = [k for k in _SECRET_KEYS if k in keys]
    if leak:
        raise ValueError(f"payer must not carry key material ({', '.join(leak)}); pass only {{pay}}")
    if not callable(pay):
        raise ValueError("payer.pay(payload) is required")
    return payer


def _payer_fn(payer):
    if callable(payer) and not isinstance(payer, dict) and not hasattr(payer, "pay"):
        return payer
    return _payer_parts(payer)[0]


def _body_of(o):
    return o["body"] if isinstance(o, dict) and isinstance(o.get("body"), dict) else o


def memo_of(row):
    """The offer memo as a string ("" when the offer has none)."""
    o = _body_of(row)
    if not isinstance(o, dict):
        return ""
    m = o.get("memo", o.get("note"))
    return "" if m is None else str(m)


def _has_memo(row):
    o = _body_of(row)
    return isinstance(o, dict) and ("memo" in o or "note" in o)


_RECEIPT_KEYS = ("recv_sig", "recvSig", "receipt_sig", "receiptSig")


def _sig_in(o):
    if isinstance(o, str) and o:
        return o
    if not isinstance(o, dict):
        return None
    for k in _RECEIPT_KEYS:
        if isinstance(o.get(k), str) and o[k]:
            return o[k]
    if isinstance(o.get("receipt"), dict):
        return _sig_in(o["receipt"])
    return None


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class AutoPayHandle:
    """Handle returned by auto_pay_receipts: stop(), wait(timeout), notify(event), status(), events, done."""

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
        self._wake.set()
        return True

    def wait(self, timeout=None):
        if self._thread is not None:
            self._thread.join(timeout)
        return self.done

    def status(self):
        return dict(self._status or {})


def auto_pay_receipts(minepoa, offer=None, offer_id=None, terms=None, ref=None, taker=None, receipt=None, read_receipt=None, payer=None,
                      auto_pay=None, enabled=None, dry_run=None, live=None, risk=None, usd=None, usd_of=None, lock=None, journal=None,
                      poll_s=AUTO_PAY_POLL_S, fast_poll_s=None, fast_poll_window_s=30.0, max_backoff_s=AUTO_PAY_MAX_BACKOFF_S, max_polls=None,
                      stop_when_paid=True, on_paid=None, on_skip=None, on_dry_run=None, on_poll=None, on_stop=None, sleep=None, now=None,
                      chain_id=None, background=True, book=None):
    """0.7.4 taker auto-pay watcher for ONE offer and ONE intent (ref). See JS autoPayReceipts.
    0.7.6: book (a POASwap /book body, or a function returning one) is read only when the payer returns fill_response; fill_beats_book then
    reports the fill on the paid event and the summary ("fill"), so a 200 fill wins over a stale book. A plain payment result is never a fill."""
    oid = offer_id or (offer if isinstance(offer, str) else (offer.get("offer_id") or offer.get("id")) if isinstance(offer, dict) else None)
    if not _HEX64.match(str(oid or "")):
        raise ValueError("offer must be a 64-hex offer id or an offer row with offer_id")
    if not isinstance(ref, str) or not ref:
        raise ValueError("ref (the taker's intent payment ref) is required: auto-pay pays for exactly one intent")
    if payer is not None:
        check_payer_hook(payer)
    opted_out = auto_pay is False or enabled is False
    explicit_dry = dry_run is True or (live is False and dry_run is not False)
    paying = (not opted_out) and (not explicit_dry) and payer is not None
    gate = risk_limits() if risk is None else risk_limits(limits=False) if risk is False else risk   # risk=False drops the caps; the kill switch stays armed
    interval = max(AUTO_PAY_MIN_POLL_S, float(poll_s or AUTO_PAY_POLL_S))
    backoff_cap = max(interval, float(max_backoff_s or AUTO_PAY_MAX_BACKOFF_S))
    fast = max(1.0, float(fast_poll_s)) if fast_poll_s else None
    now = now or (lambda: time.time() * 1000)
    h = AutoPayHandle()

    def _sleep(s):
        if sleep is not None:
            sleep(s)
        else:
            h._wake.wait(s)
        h._wake.clear()

    exp = {"terms": None, "memo": None, "has_memo": False}
    src = terms if isinstance(terms, dict) else offer if isinstance(offer, dict) else None
    if src is not None:
        exp["terms"] = offer_terms_of(src, src.get("offer") or src.get("offer_id") or oid, src.get("chain_id") or src.get("chainId") or chain_id or POA_CHAIN_ID)
        exp["has_memo"] = _has_memo(src)
        exp["memo"] = memo_of(src)

    paid = []
    st = {"polls": 0, "warm_streak": 0, "next_delay": interval, "last_skip": None, "intent_seen_at": None, "pushes": 0}
    dry_reported = set()

    def emit(kind, ev):
        e = {"kind": kind, "at": _iso(now()), "offer": oid, "ref": ref, "dry_run": not paying, **ev}
        h.events.append(e)
        cb = {"paid": on_paid, "skip": on_skip, "dry_run": on_dry_run, "poll": on_poll}.get(kind)
        if callable(cb):
            try:
                cb(e)
            except Exception:
                pass
        return e

    def skip(reason, detail, **extra):
        k = f"{reason}:{ref}"
        if st["last_skip"] == k and not extra.pop("always", False):
            return None
        st["last_skip"] = k
        return emit("skip", {"reason": reason, "detail": detail, **extra})

    def jlog(entry):
        if journal is not None and callable(getattr(journal, "append", None)):
            try:
                journal.append({"at": _iso(now()), "offer": oid, "ref": ref, **entry})
            except Exception:
                pass

    def journal_has_pay():
        if journal is None or not callable(getattr(journal, "entries", None)):
            return False
        try:
            rows = journal.entries() or []
        except Exception:
            return True   # unreadable journal: fail closed
        open_ = False
        for r in rows:
            if not isinstance(r, dict) or r.get("offer") != oid or r.get("ref") != ref:
                continue
            k = str(r.get("kind"))
            if k in ("pay_attempt", "pay_done", "pay_unknown"):
                open_ = True
            elif k in ("pay_attempt_released", "pay_declined"):
                open_ = False
        return open_

    def read_both():
        return _read_json(minepoa, f"/api/swap-intents/{oid}"), _read_json(minepoa, f"/api/swaps/{oid}")

    # WS32: a node do_not_pay signal (JSON boolean True) on any source blocks the payer, and so does a passed hold_until (receipt_pay_gate).
    # Checked on the receipt option, the taker intent row, the offer row and the read_receipt result. The read_receipt result is read whenever
    # the hook is supplied (not only when no sig was found): a known receipt sig must never hide a do_not_pay or a passed hold_until from the node.
    # WS32 r2: if read_receipt is supplied and RAISES, the receipt is treated as unreadable (unreadable=True) and the payer is never called,
    # even when a sig was already found on another source: a raised read hook must fail closed, not pay blind.
    def _dnp_of(o):
        b = _body_of(o)
        return (isinstance(o, dict) and o.get("do_not_pay") is True) or (isinstance(b, dict) and b.get("do_not_pay") is True)

    # A passed hold_until on any source (gate reason hold_passed): now_ts > hold_until means the pay window closed; never pay. The 900 s cutoff
    # is handled separately above, so the gate runs with now_ts only (hold_until can pass while more than 900 s still remain before expiry).
    def _hold_passed_of(o):
        now_s = int(now() // 1000)
        for src in (o, _body_of(o)):
            if isinstance(src, dict):
                g = receipt_pay_gate(src, now_ts=now_s)
                if not g["pay_ok"] and g["reason"] == "hold_passed":
                    return g
        return None

    def receipt_info(mine, row):
        do_not_pay = bool(_dnp_of(receipt) or _dnp_of(mine.get("raw") if mine else None) or _dnp_of(row))
        hold = _hold_passed_of(receipt) or _hold_passed_of(mine.get("raw") if mine else None) or _hold_passed_of(row)
        sig = _sig_in(receipt) or _sig_in(mine.get("raw") if mine else None) or _sig_in(row)
        unreadable = False
        if callable(read_receipt):
            try:
                rr = read_receipt({"offer": oid, "ref": ref})
                if not sig:
                    sig = _sig_in(rr)
                if _dnp_of(rr):
                    do_not_pay = True
                if not hold:
                    hold = _hold_passed_of(rr)
            except Exception:
                unreadable = True   # WS32 r2: read_receipt raised -> the receipt is unreadable; fail closed and never pay, even when a sig is already known
        return {"sig": sig, "do_not_pay": do_not_pay, "hold": hold, "unreadable": unreadable}

    def decide(ir, orr, ignore_own_lock=False):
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
            return {"action": "skip", "reason": "expired", "detail": "the offer has expired", "stop": True}
        # WS32: a v1 offer inside the 900 s receipt cutoff can no longer have its payment broadcast; stop before paying. v2 keeps its own cutoff.
        if live_terms["expires_ts"] is not None and not is_swap_v2_offer(row) and (live_terms["expires_ts"] - now() / 1000) <= V1_RECEIPT_CUTOFF_S:
            return {"action": "skip", "reason": "offer_expiring", "detail": f"the offer is inside the {V1_RECEIPT_CUTOFF_S} s receipt cutoff: do not pay", "stop": True}
        if offer_open_of(state) is False:
            return {"action": "skip", "reason": "offer_not_open", "detail": f"offer state {state}", "stop": True}
        raw = [x for x in _list_of(ir.get("body")) if isinstance(x, dict)]
        intents = [dict(normalize_intent(x, i), raw=x) for i, x in enumerate(raw)]
        intents = [x for x in intents if x["ref"]]
        if not intents:
            return {"action": "skip", "reason": "no_intent", "detail": "no intent on the offer yet"}
        if st["intent_seen_at"] is None:
            st["intent_seen_at"] = now()
        mine = next((x for x in intents if x["ref"] == ref), None)
        if mine is None:
            return {"action": "skip", "reason": "ref_not_on_offer", "detail": "your ref is not an intent on this offer"}
        if exp["terms"] is None:
            exp["terms"] = dict(live_terms)
        cmp = compare_offer_terms(live_terms, exp["terms"])
        if not cmp["match"]:
            parts = cmp["mismatches"] + [m + " missing" for m in cmp["missing"]]
            return {"action": "skip", "reason": "terms_mismatch", "detail": f"offer terms differ from the expected terms ({', '.join(parts)})",
                    "mismatches": cmp["mismatches"], "missing": cmp["missing"]}
        if exp["has_memo"] and memo_of(row) != exp["memo"]:
            return {"action": "skip", "reason": "memo_mismatch", "detail": "the offer memo differs from the expected memo"}
        if mine.get("broadcast") is True:
            return {"action": "skip", "reason": "already_broadcast", "detail": "your payment is already broadcast", "stop": stop_when_paid}
        otc = other_taker_intent_check(intents, ref=ref, taker=taker or mine.get("taker"), read=True, warming=False, offer_state=state)
        if not otc.get("ok"):
            return {"action": "skip", "reason": "other_taker_intent", "detail": otc.get("detail")}
        if mine.get("receipt_ready") is not True:
            return {"action": "skip", "reason": "not_ready", "detail": "your intent is not receipt_ready yet"}
        with _PAID_LOCK:
            prev = _PAID_REFS.get((oid, ref))
        if prev:
            return {"action": "skip", "reason": "duplicate_ref", "detail": f"this process already attempted a payment for this ref ({prev['state']}); never pays twice",
                    "stop": stop_when_paid}
        if not ignore_own_lock and lock is not None and callable(getattr(lock, "has", None)) and lock.has(f"autopay:{oid}:{ref}"):
            return {"action": "skip", "reason": "duplicate_ref", "detail": "the lock store already holds a payment attempt for this ref", "stop": stop_when_paid}
        if not ignore_own_lock and journal_has_pay():
            return {"action": "skip", "reason": "duplicate_ref", "detail": "the journal already records a payment attempt for this ref", "stop": stop_when_paid}
        info = receipt_info(mine, row)
        if info["unreadable"]:
            return {"action": "skip", "reason": "receipt_unreadable", "detail": "read_receipt raised: the receipt could not be read; fail closed and do not pay (retry next cycle)"}
        if info["do_not_pay"]:
            return {"action": "skip", "reason": "do_not_pay", "detail": "the node says do not pay (do_not_pay): do not broadcast this payment", "stop": stop_when_paid}
        if info["hold"]:
            return {"action": "skip", "reason": "hold_passed", "detail": f"the hold_until deadline has passed: do not pay. {info['hold']['next']}", "stop": True}
        sig = info["sig"]
        if not sig:
            return {"action": "skip", "reason": "receipt_missing",
                    "detail": "receipt_ready is true but the taker does not hold the receipt (recv_sig): pass receipt or read_receipt; never pay without a verifying receipt"}
        tk = taker or mine.get("taker")
        v = verify_offer_receipt(offer=row, offer_id=oid, ref=ref, taker=tk, recv_sig=sig, chain_id=chain_id or (exp["terms"] or {}).get("chain_id") or POA_CHAIN_ID)
        if v.get("verified") is not True:
            return {"action": "skip", "reason": "receipt_not_verified", "detail": f"the receipt does not verify: {v.get('reason') or 'unknown'}; never pay without a verifying receipt"}
        return {"action": "pay", "row": row, "taker": tk, "sig": sig, "live_terms": live_terms, "memo": memo_of(row)}

    def payment_of(d):
        lt = d["live_terms"]
        return {"chain": lt["want_chain"], "asset": lt["want_asset"], "amount": lt["want_amount"], "pay_to": lt["want_to"], "memo": d["memo"], "ref": ref, "offer": oid}

    def usd_value(payment):
        if callable(usd_of):
            try:
                return usd_of(payment)
            except Exception:
                return None
        return usd

    def act(d):
        payment = payment_of(d)
        base = {"taker": d["taker"], "payment": payment, "receipt_verified": True, "recv_sig": d["sig"]}
        if not paying:
            if ref not in dry_reported:
                dry_reported.add(ref)
                emit("dry_run", {**base, "would_pay": True, "paid": False,
                                 "detail": "dry run: would call the payer for this payment; nothing paid. Supply a payer (or omit dry_run=True) to pay."})
            return {"done": False}
        if gate is not False:
            rc = gate.check({"kind": "payment", "usd": usd_value(payment), "asset": payment["asset"], "amount": _num_or_none(payment.get("amount"))})
            if not rc["ok"]:
                ks = any(r["code"] == "kill_switch" for r in rc["reasons"])
                skip("kill_switch" if ks else "risk_limit", "; ".join(r["msg"] for r in rc["reasons"]), reasons=rc["reasons"])
                return {"done": False}
        if lock is not None and callable(getattr(lock, "create", None)) and not lock.create(f"autopay:{oid}:{ref}"):
            skip("duplicate_ref", "another run holds the payment lock for this ref; never pays twice")
            return {"done": stop_when_paid}
        with _PAID_LOCK:
            _PAID_REFS[(oid, ref)] = {"at": now(), "state": "attempted"}
        jlog({"kind": "pay_attempt", "payment": payment})
        pre_i, pre_o = read_both()
        with _PAID_LOCK:
            held = _PAID_REFS.pop((oid, ref), None)
        again = decide(pre_i, pre_o, ignore_own_lock=True)
        with _PAID_LOCK:
            _PAID_REFS[(oid, ref)] = held or {"at": now(), "state": "attempted"}
        if again["action"] != "pay":
            with _PAID_LOCK:
                _PAID_REFS.pop((oid, ref), None)
            if lock is not None and callable(getattr(lock, "clear", None)):
                try:
                    lock.clear(f"autopay:{oid}:{ref}")
                except Exception:
                    pass
            jlog({"kind": "pay_attempt_released", "reason": again.get("reason")})
            if again["action"] == "skip":
                skip(again["reason"], f"changed before paying: {again['detail']}")
            return {"done": False}
        error, result = None, None
        try:
            result = _payer_fn(payer)({"kind": "taker-auto-pay", **payment, "taker": d["taker"], "recv_sig": d["sig"], "receipt_verified": True})
        except Exception as e:
            error = e
        declined = result is False or (isinstance(result, dict) and (result.get("ok") is False or result.get("declined") is True))
        state = "unknown" if error else "failed" if declined else "paid"
        with _PAID_LOCK:
            _PAID_REFS[(oid, ref)] = {"at": now(), "state": state}
        if state == "paid":
            paid.append(ref)
            if gate is not False:
                gate.record({"kind": "payment", "usd": usd_value(payment), "asset": payment["asset"], "amount": _num_or_none(payment.get("amount")), "offer": oid, "ref": ref})
            jlog({"kind": "pay_done", "payment": payment})
            fr = (result.get("fill_response") or result.get("fillResponse")) if isinstance(result, dict) else None
            if fr:
                try:
                    bk = book(offer=oid) if callable(book) else book
                except Exception:
                    bk = None
                st["fill"] = fill_beats_book(offer=oid, fill_response=fr, book=bk)
                if st["fill"]["filled"]:
                    jlog({"kind": "fill_hint", "source": "fill_response", "book_stale": st["fill"]["book_stale"]})
            emit("paid", {**base, "paid": True, "result": result, "fill": st.get("fill")})
            return {"done": stop_when_paid, "reason": "paid"}
        jlog({"kind": "pay_unknown" if state == "unknown" else "pay_declined"})
        if state == "unknown":
            skip("pay_unknown", f"the payer raised ({E.clean_text(str(error), 100)}): outcome unknown; never pays this ref again", always=True)
        else:
            skip("payer_declined", "the payer declined or returned ok False; this ref is not paid again automatically", always=True)
        return {"done": False}

    def backoff(retry_after_seconds):
        st["warm_streak"] += 1
        ra = float(retry_after_seconds) if retry_after_seconds is not None else 0
        st["next_delay"] = min(backoff_cap, max(interval, ra, interval * 2 ** min(st["warm_streak"], 6)))

    def delay():
        if fast and st["intent_seen_at"] is not None and (now() - st["intent_seen_at"]) / 1000 <= fast_poll_window_s and st["warm_streak"] == 0:
            return fast
        return st["next_delay"]

    def summary(reason):
        s = {"offer": oid, "ref": ref, "stopped": True, "reason": reason, "polls": st["polls"], "dry_run": not paying, "paid_refs": list(paid),
             "events": len(h.events), "pushes": st["pushes"], "fill": st.get("fill")}
        if callable(on_stop):
            try:
                on_stop(s)
            except Exception:
                pass
        return s

    def loop():
        reason = None
        if opted_out:
            skip("opted_out", "taker auto-pay was opted out (auto_pay=False)")
            h.done = summary("disabled")
            return
        if not explicit_dry and payer is None:
            skip("no_payer", "no payer hook supplied: auto-pay cannot pay. Pass payer, or auto_pay=False to opt out.")
            h.done = summary("no_payer")
            return
        while not h._stop.is_set():
            st["polls"] += 1
            t0 = now()
            ir, orr = read_both()
            if h._stop.is_set():
                break
            d = decide(ir, orr)
            emit("poll", {"poll": st["polls"], "action": d["action"], "reason": d.get("reason"), "read_ms": now() - t0})
            if d["action"] == "skip":
                skip(d["reason"], d["detail"], retry_after_seconds=d.get("retry_after_seconds"))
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
        return {"offer": oid, "ref": ref, "running": not h._stop.is_set() and h.done is None, "polls": st["polls"], "dry_run": not paying,
                "next_delay_s": delay(), "paid_refs": list(paid), "fill": st.get("fill")}
    h.status = status

    orig_notify = h.notify

    def notify(event=None):
        st["pushes"] += 1
        emit("push", {"push": {"type": (event.get("type") or event.get("kind")) if isinstance(event, dict) else None}})
        return orig_notify(event)
    h.notify = notify

    if background:
        t = threading.Thread(target=loop, name="poascan-auto-pay", daemon=True)
        h._thread = t
        t.start()
    else:
        loop()
    return h
