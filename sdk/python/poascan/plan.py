"""Planning and watching helpers for POASwap. Read only: they return plans as data and read public endpoints.

Nothing here signs, holds keys or sends payment, and no step runs by itself. Stdlib only."""
import json
import math
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from typing import Literal, get_args

from . import errors as E
from .swapguard import validate_swap_ask, validate_swap_ttl
from .swapintent import validate_v2_offer, v2_min_give, V2_INTENT
from .swapgate import v2_status_gate

SwapStage = Literal["offered", "taken", "intent", "payment_held", "receipt", "broadcast", "fill_pending", "filled"]
OfferState = Literal["live", "held", "expired_locked", "expired_unlisted", "filled", "cancelled", "refunded", "delisted", "unknown"]
SWAP_STAGES = get_args(SwapStage)
OFFER_STATES = get_args(OfferState)
POA_UNIT = {"name": "POA", "symbol": "POA", "note": "whole POA, not base units"}
OFFER_TTL = {"default": 86400, "recommended": 86400, "short_below": 21600, "min": 61, "max": 30 * 86400}
# S11.5 (poascan #323 R2): the node's default minimum give on a NEW swap v2 offer, in whole POA. A new v2 offer that locks less
# fails the post with v2_give_below_min. The SDK mirrors the value; POASwap/minepoa sets and enforces it. Off here unless a caller
# passes min_give to maker_offer_plan, so the generic offer builder (and the ladder, which may split into sub-1-POA rungs) is unchanged.
V2_MIN_GIVE_POA = 1
# S11.5 extension item 9 (poascan #323): ttl bounds for a hosted swap v2 maker offer. Hosted offers default to 1 h and are capped at
# 24 h (the maker relist limit; the node enforces the cap, the SDK mirrors it); a self-custody v2 offer keeps the engine's 30-day max
# (OFFER_TTL["max"]). Module-private: not a public export, so it adds no reference row. The intent cutoff (V2_INTENT.intentCutoffS) is
# a separate, shorter lifetime below which a v2 offer can never be taken; it is surfaced as a warning, not a hard floor here.
V2_HOSTED_TTL = {"default": 3600, "max": 86400}
# The validate_v2_offer issue codes maker_offer_plan(v2=True) folds into its own reasons. The envelope codes are already reported by
# the structural checks above, so only the v2-specific ones are taken.
_V2_OFFER_REASON_CODES = frozenset(["chain_unsupported", "v2_non_native_want", "v2_want_below_min", "v2_give_below_min"])
_V2_GIVE_RE = re.compile(r"^\d+(\.\d{1,6})?$")


def _v2_give_str(size):
    # A v2 POA give must be a six-decimal POA string (money is a string, never a float). A positive whole-POA int is accepted as its
    # exact string; a fractional number is refused (pass it as a string). Mirrors v2GiveStr in the JS SDK.
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        return str(size)
    if isinstance(size, str):
        s = size.strip()
        if _V2_GIVE_RE.match(s):
            return s
    return None


_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_PAIR_RE = re.compile(r"^([A-Za-z0-9]+)-([a-z0-9]+)$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
CUSTODY = "The SDK never signs, holds keys or sends payment. Never send payment outside the network."


def book_read_state(book, error=None):
    """Whether a book or offer read is warming or unconfirmed. Fail closed: do not treat it as a maker or payTo mismatch.
    Returns {unconfirmed, warming, retry_after_seconds, reason}. reason is book_unconfirmed when unconfirmed."""
    w = E.parse_warming(error) if error is not None else {"warming": False, "retry_after_seconds": None, "ready_eta_seconds": None}
    if book is not None and not (isinstance(w, dict) and w.get("warming")):
        w2 = E.parse_warming(book)
        if w2.get("warming"):
            w = w2
    body = book if isinstance(book, dict) else None
    confirmed = None
    if isinstance(body, dict):
        ev = body.get("evidence") if isinstance(body.get("evidence"), dict) else {}
        gd = body.get("guard") if isinstance(body.get("guard"), dict) else {}
        confirmed = body.get("book_confirmed")
        if confirmed is None:
            confirmed = body.get("confirmed")
        if confirmed is None:
            confirmed = ev.get("book_confirmed")
        if confirmed is None:
            confirmed = gd.get("book_confirmed")
    flagged = bool(body and (body.get("unconfirmed") is True or body.get("book_unconfirmed") is True or body.get("warming") is True))
    warming = bool((w or {}).get("warming") or (body and body.get("warming") is True))
    unconfirmed = bool(warming or flagged or confirmed is False)
    retry = (w or {}).get("retry_after_seconds") or (w or {}).get("ready_eta_seconds")
    if retry is None and isinstance(body, dict) and isinstance(body.get("retry_after_seconds"), (int, float)):
        retry = body.get("retry_after_seconds")
    return {"unconfirmed": unconfirmed, "warming": warming, "retry_after_seconds": retry, "reason": "book_unconfirmed" if unconfirmed else None}



def _iso(t=None):
    return datetime.fromtimestamp(t if t is not None else time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def poa(amount):
    """poa(25000) is {"amount": 25000.0, "unit": "POA"}. Raises ValueError on a non-positive or non-finite number."""
    try:
        n = float(amount)
    except (TypeError, ValueError):
        raise ValueError("POA amount must be a positive number of whole POA") from None
    if n != n or n in (float("inf"), float("-inf")) or n <= 0 or isinstance(amount, bool):
        raise ValueError("POA amount must be a positive number of whole POA")
    return {"amount": n, "unit": "POA"}


def stage_of(x):
    """A stage name in SWAP_STAGES, or None for a name this version does not know.
    A "filled" object with no fill id (and no payment_landed / payment_attestations / verified payout) maps to fill_pending."""
    raw = x if isinstance(x, dict) else None
    if raw is not None:
        v = raw.get("stage") if raw.get("stage") is not None else raw.get("state")
    else:
        v = x
    s = str(v if v is not None else "").lower()
    if raw is not None and (s == "filled" or raw.get("filled") is True) and not fill_confirmed(raw):
        return "fill_pending"
    if raw is not None and s == "broadcast" and fill_confirmed(raw):
        return "filled"
    return s if s in SWAP_STAGES else None


def _idish(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v == v and abs(v) != float("inf") and v != 0:
        return str(v)
    if isinstance(v, str):
        t = v.strip()
        return t if t and t.lower() not in ("null", "undefined", "0") else None
    return None


_FILL_KEYS = ("fill_txid", "fill_id", "fillTxid", "fillId", "broadcast_sig")


def fill_id_of(x):
    """A fill transaction id from a take/fill reply, a /api/swaps row (the fills list), or an offer.filled / offer.settled alert. Empty, None or missing is None."""
    if isinstance(x, str):
        return _idish(x)
    if not isinstance(x, dict):
        return None
    for k in _FILL_KEYS:
        v = _idish(x.get(k))
        if v:
            return v
    fill = x.get("fill")
    if isinstance(fill, str):
        v = _idish(fill)
        if v:
            return v
    if isinstance(fill, dict):
        for k in ("id", "txid", "tx_id", "hash", "sig", "fill_txid", "fill_id"):
            v = _idish(fill.get(k))
            if v:
                return v
    fills = x.get("fills")
    if isinstance(fills, dict):
        fills = fills.get("items")
    if isinstance(fills, list):
        for f in fills:
            v = _idish(f) if isinstance(f, str) else fill_id_of(f)
            if v:
                return v
    for k in ("data", "watch", "event", "payload", "offer"):
        c = x.get(k)
        if isinstance(c, dict) and c is not x:
            v = fill_id_of(c)
            if v:
                return v
    return None


def _alert_type(x):
    if not isinstance(x, dict):
        return ""
    return str(x.get("type") or x.get("event") or "").lower()


def attestations_of(v):
    """Parse payment_attestations / fill_attestations when they arrive as a number, a JSON string or an array. Returns {"count", "list"}. count is never None."""
    empty = {"count": 0, "list": []}
    if v is None or v == "":
        return empty
    if isinstance(v, bool):
        return empty
    if isinstance(v, (int, float)) and v == v and abs(v) != float("inf") and v >= 0:
        return {"count": v, "list": []}
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return empty
        try:
            if s.replace(".", "", 1).isdigit():
                return {"count": float(s) if "." in s else int(s), "list": []}
            return attestations_of(json.loads(s))
        except (ValueError, TypeError):
            return empty
    if isinstance(v, list):
        return {"count": len(v), "list": v}
    if isinstance(v, dict):
        if isinstance(v.get("items"), list):
            return {"count": len(v["items"]), "list": v["items"]}
        n = v.get("count", v.get("n", v.get("length")))
        if isinstance(n, (int, float)) and not isinstance(n, bool) and n >= 0:
            return {"count": n, "list": v["list"] if isinstance(v.get("list"), list) else []}
    return empty


def fill_confirmed(status, extra=None):
    """True when a fill has landed: a fill id is present, payment_landed is true, payment_attestations > 0, payout.state is verified, or an offer.filled / offer.settled alert carries a fill id."""
    s = status if isinstance(status, dict) else {}
    x = extra if isinstance(extra, dict) else {}
    pa = attestations_of(s.get("payment_attestations") if s.get("payment_attestations") is not None else s.get("paymentAttestations") if s.get("paymentAttestations") is not None else x.get("payment_attestations") if x.get("payment_attestations") is not None else x.get("paymentAttestations"))["count"]
    if s.get("payment_landed") is True or s.get("paymentLanded") is True or x.get("payment_landed") is True or x.get("paymentLanded") is True or pa > 0:
        return True
    if fill_id_of(s) or fill_id_of(x):
        return True
    typ = _alert_type(s) or _alert_type(x)
    if typ in ("offer.filled", "offer.settled") and (fill_id_of(s) or fill_id_of(x) or fill_id_of(s.get("data")) or fill_id_of(x.get("data"))):
        return True
    return False


def awaiting_attestation_reason(n, k):
    nn = n if isinstance(n, (int, float)) and n == n else 0
    kk = k if isinstance(k, (int, float)) and k == k and k > 0 else None
    nk = f"{int(nn)}/{int(kk)}" if kk is not None else f"{int(nn)}/K"
    return (f"awaiting_attestation {nk}: payment attestations have not reached K. "
            "Swap fills are not auto-attested; read minepoa's go.md and skill.md for attesting. "
            "This is not a failed or stuck take.")


def awaiting_attestation_of(credited=False, payment_attestations=0, attestations_needed=None, stage=None):
    if credited:
        return {"awaiting": False, "n": payment_attestations or 0, "k": attestations_needed, "reason": None}
    n = payment_attestations if isinstance(payment_attestations, (int, float)) and payment_attestations == payment_attestations else 0
    k = attestations_needed if isinstance(attestations_needed, (int, float)) and attestations_needed == attestations_needed and attestations_needed > 0 else None
    awaiting = stage in ("attesting", "paid") or (n < k if k is not None else (n > 0 or stage == "filled"))
    return {"awaiting": bool(awaiting), "n": n, "k": k, "reason": awaiting_attestation_reason(n, k) if awaiting else None}


def stuck_clock(stuck_after=20 * 60.0, on_stuck=None, on_awaiting_attestation=None, now=time.time):
    """Watchdog for a take stuck in broadcast or fill_pending, or waiting on payment attestations (awaiting_attestation, never stuck or failed).
    Emits one event after stuck_after seconds (default 20 min); never retries a write. stuck_after <= 0 disables it."""
    st = {"since": None, "fired": False, "mode": None}

    def observe(stage, extra=None):
        extra = extra or {}
        awaiting = stage == "attesting" or extra.get("awaiting_attestation") is True
        stuck = stage in ("fill_pending", "broadcast")
        kind = "awaiting_attestation" if awaiting else ("stuck" if stuck else None)
        if not kind:
            st["since"], st["mode"] = None, None
            return None
        if st["mode"] != kind:
            st["since"], st["mode"], st["fired"] = now(), kind, False
        elapsed = now() - st["since"]
        if not st["fired"] and stuck_after and stuck_after > 0 and elapsed >= stuck_after:
            st["fired"] = True
            n, k = extra.get("n", extra.get("payment_attestations")), extra.get("k", extra.get("attestations_needed"))
            if kind == "awaiting_attestation":
                ev = dict({"kind": kind, "stage": stage, "elapsed_s": elapsed, "at": _iso(), "n": n or 0, "k": k,
                           "message": awaiting_attestation_reason(n, k) + " Still watching, not retrying any write."}, **extra)
                cb = on_awaiting_attestation
            else:
                ev = dict({"kind": "stuck", "stage": stage, "elapsed_s": elapsed, "at": _iso(),
                           "message": f"the take has been {stage} for {max(1, int(round(elapsed / 60)))} min; still watching, not retrying any write"}, **extra)
                cb = on_stuck
            if cb:
                try:
                    cb(ev)
                except Exception:
                    pass
            return ev
        return None
    return observe


def maker_addr(row):
    """Maker address from a book ask or offer row (string or {addr})."""
    if not isinstance(row, dict):
        return None
    m = row.get("maker")
    if m is None:
        m = row.get("maker_addr") or row.get("makerAddr")
    if isinstance(m, str) and m:
        return m
    if isinstance(m, dict):
        a = m.get("addr") or m.get("address") or m.get("poa1")
        if isinstance(a, str) and a:
            return a
    return None


def ask_price_per_1m(ask):
    """SOL per 1M POA from an ask (px, or want/poa)."""
    if not isinstance(ask, dict):
        return None
    px = ask.get("px")
    try:
        if px is not None and float(px) > 0:
            return float(px)
    except (TypeError, ValueError):
        pass
    try:
        poa = float(ask.get("poa") if ask.get("poa") is not None else ask.get("amount"))
        want = ask.get("want")
        want = float(want.get("amount") if isinstance(want, dict) else want)
        if poa > 0 and want > 0:
            return want / poa * 1e6
    except (TypeError, ValueError):
        return None
    return None


def best_same_side_ask_px(book, pair_key, exclude_id=None):
    want = (pair_key or "").replace("-", "|")
    best = None
    for p in (book or {}).get("pairs") or []:
        if not isinstance(p, dict):
            continue
        key = str(p.get("key") or "")
        if want and key != want and key.replace("|", "-") != (pair_key or ""):
            continue
        for a in p.get("asks") or []:
            if not isinstance(a, dict):
                continue
            if exclude_id and (a.get("id") == exclude_id or a.get("offer_id") == exclude_id):
                continue
            px = ask_price_per_1m(a)
            if px is not None and (best is None or px < best):
                best = px
    return best


def off_market_check(px, best_px, allow_off_market=False, warn_at=3, block_at=10):
    """Warn past 3x the best same-side ask; block past 10x unless allow_off_market."""
    if px is None or best_px is None or not (best_px > 0):
        return {"multiple": None, "best_px": best_px, "px": px, "warn": False, "block": False, "reason": None}
    multiple = px / best_px
    warn = multiple > warn_at
    block = multiple > block_at and not allow_off_market
    reason = f"this price is {multiple:.1f}x the best same-side ask ({best_px} SOL per 1M POA)" if (warn or multiple > block_at) else None
    return {"multiple": multiple, "best_px": best_px, "px": px, "warn": warn, "block": block, "reason": reason}


_SMALLEST_MSG_RE = re.compile(r"smallest offer is\s+([+-]?(?:\d[\d,]*(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z][A-Za-z0-9_%-]*)?", re.I)


def _finite_num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str) and v.strip():
        try:
            n = float(v.replace(",", "").strip())
        except ValueError:
            return None
        return n if math.isfinite(n) else None
    return None


def quote_result(q):
    """Read /quote output as a result: {"kind": "route" | "below_minimum" | "none", ...}. below_minimum carries the smallest whole offer.
    Fail closed like the CLI: kind is "none" when evidence.book_confirmed is false or the guard is stale."""
    q = q if isinstance(q, dict) else {}
    guard = q.get("guard") if isinstance(q.get("guard"), dict) else {}
    evidence = q.get("evidence") if isinstance(q.get("evidence"), dict) else {}
    flags = guard.get("flags") if isinstance(guard.get("flags"), list) else []
    confirmed = evidence.get("book_confirmed") if "book_confirmed" in evidence else guard.get("book_confirmed")
    stale = any(isinstance(f, dict) and f.get("code") in ("stale", "book_stale") for f in flags) or guard.get("stale") is True
    if confirmed is False or stale:
        return {"kind": "none", "below_minimum": False,
                "message": "the book is not confirmed" if confirmed is False else "the book guard is stale", "quote": q}
    below = next((f for f in flags if isinstance(f, dict) and f.get("code") == "below_min"), None)
    route = q.get("route") if isinstance(q.get("route"), dict) else {}
    count = route.get("count")
    if count is None:
        count = len(route.get("offers") or [])
    if below:
        # 0.8.1 (POA Tools F13): the structured quote["min_poa"] (whole POA) wins; the message is only a fallback and may use
        # exponent notation ("Smallest offer is 1e+06 POA"), which the old regex read as smallest 1, unit "e".
        m = _SMALLEST_MSG_RE.search(str(below.get("msg") or ""))
        pair = q.get("pair") if isinstance(q.get("pair"), dict) else {}
        structured = _finite_num(q.get("min_poa"))
        if structured is None:
            structured = _finite_num(below.get("min_poa"))
        from_msg = _finite_num(m.group(1).replace(",", "")) if m else None
        smallest = structured if structured is not None else from_msg
        if structured is not None:
            unit = "POA"
        else:
            unit = m.group(2) if m and m.group(2) else pair.get("asset")
        return {"kind": "below_minimum", "below_minimum": True, "smallest": smallest,
                "unit": unit, "message": str(below.get("msg") or "below the smallest whole offer"), "quote": q}
    if not route.get("type") or route.get("type") == "none" or not count:
        return {"kind": "none", "below_minimum": False, "message": "no route", "quote": q}
    return {"kind": "route", "below_minimum": False, "route": route.get("type"), "count": count, "quote": q}


def new_idempotency_key(label="poascan"):
    """A valid Idempotency-Key (1 to 128 of letters, digits, . _ : -). label is a short readable prefix."""
    clean = re.sub(r"[^A-Za-z0-9._:-]", "-", str(label))[:100] or "poascan"
    return f"{clean}:{secrets.token_hex(12)}"


def is_idempotency_key(k):
    return isinstance(k, str) and bool(_KEY_RE.match(k))


class MemoryKeyStore:
    """In-memory key store. Any object with get(intent), set(intent, key) and delete(intent) works; FileKeyStore survives a restart."""

    def __init__(self):
        self._m = {}

    def get(self, intent):
        return self._m.get(intent)

    def set(self, intent, key):
        self._m[intent] = key

    def delete(self, intent):
        self._m.pop(intent, None)


class FileKeyStore:
    """Idempotency-Keys on disk, written 0600 with an atomic rename, so a retry after a crash reuses the same key. Keys only, no secrets."""

    def __init__(self, path):
        self.path = str(path)

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                j = json.load(f)
            return j if isinstance(j, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, o):
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".keys-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(o, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def get(self, intent):
        return self._load().get(intent)

    def set(self, intent, key):
        o = self._load()
        o[intent] = key
        self._save(o)

    def delete(self, intent):
        o = self._load()
        o.pop(intent, None)
        self._save(o)


FileStateStore = FileKeyStore  # alias: a take_flow store that survives a restart (ids and stages, never a credential)


class IdempotencyKeys:
    """key_for("offer:SOL:25000") returns the same key every time until done(intent), so a retry after a timeout, a 524 or a restart reuses it.
    Never make a new key for a retry. The SDK only makes and remembers keys: it never sends the write."""

    def __init__(self, store=None, label="poascan"):
        self.store = store if store is not None else MemoryKeyStore()
        self.label = label

    def key_for(self, intent):
        if not intent or not isinstance(intent, str):
            raise ValueError("intent must be a non-empty string")
        have = self.store.get(intent)
        if is_idempotency_key(have):
            return have
        k = new_idempotency_key(self.label)
        self.store.set(intent, k)
        return k

    def done(self, intent):
        self.store.delete(intent)


def is_unknown_write_outcome(e):
    """True for an error after which a write may or may not have landed (timeout, network, 5xx, 524). Retry once with the SAME key."""
    if e is None:
        return False
    if isinstance(e, E.PoascanError):
        return e.status is None or e.status >= 500 or e.status in (408, 524)
    return isinstance(e, (TimeoutError, ConnectionError)) or bool(re.search(r"timeout|timed out|network", str(e), re.I))


def maker_offer_plan(pair, poa, want_amount=None, price_per_1m=None, ttl_seconds=None, verified_address=None, idempotency_key=None, min_give=0, v2=False, custody="hosted", now_ts=None, params=None):
    """Plan for posting one sell offer, as data. Pure: no reads, no writes. Your own Agent runs the wallet steps.

    ttl_seconds defaults to 24 h (max 30 days; v2 hosted defaults to 1 h, max 24 h). Fails closed: "ok" is False, with "reasons",
    when there is no verified payout address, a bad size or an out of range expiry. Warns on a short expiry (under 6 h).

    S11.5 ext item 9: v2 False (default) is byte-identical to before. With v2 True the plan adds the node's v2 rules (supported chain,
    native want asset, want and give minimums) and a ready-to-send request: hosted ("custody") GET /api/hosted/swap-offer with asset
    set explicitly and an Idempotency-Key header slot, or the unsigned self-custody swap-offer body (needs now_ts to set expires_ts).
    The SDK never signs it."""
    size = poa
    node_params = params  # the GET /api/params body a caller may pass to source the live v2 minimums; the output "params" is built below
    is_v2 = v2 is True
    custody = "self_custody" if custody == "self_custody" else "hosted"
    ttl_seconds = (V2_HOSTED_TTL["default"] if is_v2 else OFFER_TTL["default"]) if ttl_seconds is None else ttl_seconds
    ttl_max = V2_HOSTED_TTL["max"] if (is_v2 and custody == "hosted") else OFFER_TTL["max"]
    reasons, warnings = [], []
    m = _PAIR_RE.match(str(pair or ""))
    if not m:
        reasons.append({"code": "bad_pair", "msg": "pair must look like SOL-solana"})
    asset, chain = (m.group(1), m.group(2)) if m else (None, None)
    try:
        n = float(size)
        if not (n > 0) or n == float("inf") or isinstance(size, bool):
            raise ValueError
    except (TypeError, ValueError):
        n = None
        reasons.append({"code": "bad_size", "msg": "poa must be a positive number of whole POA"})
    # S11.5 (poascan #323 R2): opt-in pre-flight of the swap v2 minimum give, so a doomed new v2 offer is refused before you sign.
    # min_give defaults to 0 (off); pass V2_MIN_GIVE_POA for a v2 offer. Never fires on a bad size (handled above) or an existing offer.
    try:
        floor = float(min_give) if not isinstance(min_give, bool) else 0.0
    except (TypeError, ValueError):
        floor = 0.0
    # v1 opt-in numeric floor. With v2 True, validate_v2_offer below owns the v2_give_below_min check (reading the node minimum from
    # params), so the numeric floor is skipped to avoid a duplicate reason.
    if not is_v2 and floor > 0 and n is not None and n > 0 and n < floor:
        reasons.append({"code": "v2_give_below_min", "msg": f"a new v2 offer must lock at least {floor:g} POA before it will list", "detail": "v2_give_below_min", "min_give": floor})
    want = None
    try:
        if want_amount is not None:
            want = float(want_amount)
        elif price_per_1m is not None and n is not None:
            want = n / 1e6 * float(price_per_1m)
    except (TypeError, ValueError):
        want = None
    if want is None or not (want > 0) or want == float("inf"):
        reasons.append({"code": "bad_price", "msg": "give want_amount, or price_per_1m"})
        want = None
    # S9 part 1: validate an explicit ask against the shared swap limits and carry the canonical signed string (want_amount_str).
    # A price-derived ask is canonicalized best-effort; the self-custody builder is the hard gate that validates every offer before signing.
    want_amount_str = None
    if want is not None and asset:
        src = (want_amount if isinstance(want_amount, str) else str(want_amount)) if want_amount is not None else str(want)
        askv = validate_swap_ask(chain=chain, asset=asset, amount=src)
        if askv["ok"]:
            want_amount_str = askv["canonical"]
        elif want_amount is not None:
            bad = next((i for i in askv["issues"] if i["code"] != "unknown_asset_precision"), {})
            reasons.append({"code": "bad_price", "msg": "want_amount is not a valid ask (zero, sub-unit, exponent form, or too many decimals): pass a plain decimal string", "detail": bad.get("code")})
    ttl_ok = isinstance(ttl_seconds, int) and not isinstance(ttl_seconds, bool) and OFFER_TTL["min"] <= ttl_seconds <= ttl_max
    if not ttl_ok:
        detail = "bad_ttl" if not (isinstance(ttl_seconds, int) and not isinstance(ttl_seconds, bool)) else ((validate_swap_ttl(ttl_seconds)["issues"] or [{}])[0].get("code"))
        msg = f"ttl_seconds must be a whole number from {OFFER_TTL['min']} to {ttl_max} (24 h hosted v2 cap)" if (is_v2 and custody == "hosted") else f"ttl_seconds must be a whole number from {OFFER_TTL['min']} to {OFFER_TTL['max']} (30 days)"
        reasons.append({"code": "bad_ttl", "msg": msg, "detail": detail})
    elif not is_v2 and ttl_seconds < OFFER_TTL["short_below"]:
        warnings.append({"code": "short_expiry", "msg": f"expiry is {round(ttl_seconds / 60)} min; a take can wait on your receipt through a node warmup. Use {OFFER_TTL['recommended']} (24 h) unless you will be online."})
    elif not is_v2 and ttl_seconds < OFFER_TTL["recommended"]:
        warnings.append({"code": "under_24h", "msg": "expiry is under 24 h"})
    has_addr = isinstance(verified_address, str) and bool(verified_address.strip())
    if not has_addr:
        reasons.append({"code": "no_verified_payout_address", "msg": f"no verified payout address for {chain or 'the chain'}: add it to your chains map with ownership proof first. A swap-offer without it never lists, and the book shows nothing."})
    if idempotency_key is not None and not is_idempotency_key(idempotency_key):
        reasons.append({"code": "bad_idempotency_key", "msg": "Idempotency-Key must be 1 to 128 of letters, digits, . _ : -"})
    # S11.5 ext item 9: a v2 offer adds the node's v2 rules on top of the v1 structural checks above. The give is taken as a
    # six-decimal POA string and the want as the canonical ask string; validate_v2_offer supplies the supported chain, native want
    # asset and the want/give minimums (folding only the v2-specific codes, since the envelope errors are already reported).
    v2_give_s, v2_min = None, None
    if is_v2:
        v2_give_s = _v2_give_str(size)
        if v2_give_s is None and n is not None and n > 0:
            reasons.append({"code": "v2_give_must_be_string", "msg": "a v2 POA give must be a decimal string with at most 6 decimals (or a positive whole-POA integer); pass a fractional give as a string so no float is signed"})
        now_is_int = isinstance(now_ts, int) and not isinstance(now_ts, bool)
        if custody == "self_custody" and not now_is_int:
            reasons.append({"code": "no_offer_ts", "msg": "a v2 self-custody offer needs now_ts (now, unix seconds) to set expires_ts in the signable body"})
        want_for_v2 = want_amount_str if want_amount_str is not None else (str(want_amount) if want_amount is not None else None)
        v2chk = validate_v2_offer(amount=(v2_give_s or ""), want={"chain": chain, "asset": asset, "amount": want_for_v2},
                                  expires_ts=(now_ts + ttl_seconds if now_is_int else None), ts=now_ts, params=node_params)
        v2_min = {"want": v2chk["min_want"], "give": v2chk["min_give"]}
        seen = {r["code"] for r in reasons}
        for i in v2chk["issues"]:
            if i["code"] in _V2_OFFER_REASON_CODES and i["code"] not in seen:
                reasons.append({"code": i["code"], "msg": i["msg"]}); seen.add(i["code"])
        cutoff = V2_INTENT["intent_cutoff_s"].get(chain)
        if cutoff is not None and isinstance(ttl_seconds, int) and not isinstance(ttl_seconds, bool) and ttl_seconds <= cutoff:
            warnings.append({"code": "v2_cutoff_unreachable", "msg": f"expiry {ttl_seconds} s is within the {cutoff} s intent cutoff on {chain}: a v2 take can never reserve it"})
    ok = not reasons
    params = {"amount": n, "chain": chain, "asset": asset, "want_amount": want, "want_amount_str": want_amount_str, "to": verified_address, "ttl": ttl_seconds} if ok else None
    res = {
        "ok": ok, "blocked": not ok, "reasons": reasons, "warnings": warnings, "pair": pair if m else None, "unit": "POA",
        "ttl_seconds": ttl_seconds if ttl_ok else None, "expires_in_hours": round(ttl_seconds / 3600, 1) if ttl_ok else None, "params": params,
        "steps": [
            {"n": 0, "kind": "wallet", "step": "verify payout address", "note": f"your {chain or 'chain'} address is verified in your chains map (ownership proof)", "done": has_addr},
            {"n": 1, "kind": "wallet", "step": "funding", "note": f"spendable POA at your PoA address covers {n if n is not None else 'the offer size'} POA"},
            {"n": 2, "kind": "wallet", "step": "swap-offer", "note": "use the swap-offer request that compose(side sell) returns; send an Idempotency-Key; after a timeout read state first, then retry once with the SAME key", "params": params},
            {"n": 3, "kind": "read", "step": "confirm", "note": "GET /status/{offer_id} or /track?offer= until it is listed; a timeout does not mean it failed"},
        ],
        "idempotency_key": idempotency_key,
        "alerts": ({"subscribe_for": "offer", "events": ["offer.taken", "payment.held", "receipt.waiting", "receipt.signed", "offer.filled", "offer.expired", "offer.refunded"],
                    "wait_for": ["taken", "pending_receipt", "filled", "settled"],
                    "note": "READ minepoa's docs (go.md, skill.md) before each write; an alert never signs for you."} if ok else None), "custody": CUSTODY,
    }
    if not is_v2:
        return res
    # S11.5 ext item 9: a v2 plan carries the version, the attested release marker, the node minimums it checked, and a ready-to-send
    # request. The request is the hosted GET /api/hosted/swap-offer with asset set explicitly (v2 refuses the USDC default) and an
    # Idempotency-Key header slot, or the unsigned self-custody swap-offer body the caller's own signer signs. The SDK never signs it.
    res["version"] = 2
    res["release"] = "attested"
    # Strip the internal units so the plan is JSON-safe and parity-identical to JS (which carries units as a BigInt); keep the amount.
    give_info = v2_min["give"] if v2_min else v2_min_give(node_params)
    mw = v2_min["want"] if v2_min else None
    res["min_want"] = ({"chain": mw["chain"], "asset": mw["asset"], "amount": mw["amount"], "source": mw["source"]} if mw else None)
    res["min_give"] = {"asset": give_info["asset"], "amount": give_info["amount"], "source": give_info["source"]}
    res["custody_mode"] = custody
    if not ok:
        res["request"] = None
    elif custody == "self_custody":
        res["request"] = {"custody": "self_custody", "body": {"type": "swap-offer", "amount": v2_give_s, "chain": chain, "asset": asset, "want_amount": want_amount_str, "to": verified_address, "expires_ts": now_ts + ttl_seconds, "v": 2, "release": "attested"}}
    else:
        res["request"] = {"custody": "hosted", "method": "GET", "path": "/api/hosted/swap-offer", "query": {"amount": v2_give_s, "chain": chain, "asset": asset, "want_amount": want_amount_str, "to": verified_address, "ttl": ttl_seconds, "v": 2}, "headers": {"Idempotency-Key": idempotency_key}}
    res["steps"][2] = {"n": 2, "kind": "wallet", "step": "swap-offer", "note": "send the request as given (hosted GET with your Idempotency-Key header, or sign and submit the self-custody body with your own signer); after a timeout read state first, then retry once with the SAME key", "params": params}
    res["steps"][3] = {"n": 3, "kind": "read", "step": "confirm", "note": "GET /api/explorer/tx/<offer_id>: the body has v: 2 and release: attested"}
    return res


def _pair(book, key):
    return next((p for p in (book or {}).get("pairs") or [] if p.get("key") == key), None)


def _find_ask(book, offer_id):
    for p in (book or {}).get("pairs") or []:
        for a in p.get("asks") or []:
            if a.get("id") == offer_id:
                return a, p
    return None


def _verified(p):
    return isinstance(p, dict) and p.get("state") == "verified" and p.get("routable") is not False


def _check_hex(offer_id):
    if not _HEX64.match(str(offer_id)):
        raise ValueError("offer_id must be a 64-hex offer id")



def _quote_offer(offer_id, hit):
    ask, pair = hit
    payout = ask.get("payout") if isinstance(ask.get("payout"), dict) else {}
    pay = payout.get("address") or ask.get("pay_to") or ask.get("to")
    exp = ask.get("exp") if ask.get("exp") is not None else ask.get("expires_ts")
    return {"id": offer_id, "pair": pair["key"].replace("|", "-"), "poa": ask.get("poa"), "want": ask.get("want"), "amount": ask.get("want"),
            "pay_to": pay, "payTo": pay, "expires_ts": exp, "expiresTs": exp, "held": bool(ask.get("held")),
            "payout_state": payout.get("state") or "unknown", "maker": maker_addr(ask)}


# ---------- 0.8.1 (POA Tools F14, F15): the offer verdict POASwap /status shows ----------
def offer_status_verdict(status, book_ask=None):
    """0.8.1: The take verdict (pure) for one offer, from the same source the /status page uses: POASwap GET /status/{offer_id}.

    stuck: status["stuck"]["flag"] is True, or status["label"] is "Stuck". contested: status["contested"] is True (or the book ask's
    contested is True), or 2 or more pending intents when no contested flag is reported. Each one blocks a take: "ok" False with a
    blocker {"code", "msg"}. "read" is False when /status could not be read; then stuck is unknown (None) and a status_unreadable
    warning is added."""
    s = status if isinstance(status, dict) else None
    read = bool(s) and s.get("found") is not False and any(k in s for k in ("stuck", "label", "contested", "state"))
    ask = book_ask if isinstance(book_ask, dict) else None
    stuck_obj = s.get("stuck") if s and isinstance(s.get("stuck"), dict) else None
    label = s.get("label") if s and isinstance(s.get("label"), str) else None
    stuck_flag = (stuck_obj.get("flag") is True) if stuck_obj is not None else (bool(s) and s.get("stuck") is True)
    stuck = bool(stuck_flag or (label is not None and label.strip().lower() == "stuck"))

    def num(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)) and math.isfinite(v):
            return v
        if isinstance(v, str) and v.strip():
            try:
                n = float(v)
                return n if math.isfinite(n) else None
            except ValueError:
                return None
        return None

    pending_status = num(s.get("pending_intents")) if s else None
    pending_book = num(ask.get("pending_intents")) if ask else None
    pending = pending_status if pending_status is not None else pending_book
    flag_known = bool(s and isinstance(s.get("contested"), bool)) or bool(ask and isinstance(ask.get("contested"), bool))
    contested = bool((s and s.get("contested") is True) or (ask and ask.get("contested") is True) or (not flag_known and pending is not None and pending >= 2))
    blockers, warnings = [], []
    if stuck:
        text = stuck_obj.get("label") if stuck_obj and isinstance(stuck_obj.get("label"), str) and stuck_obj.get("label") else "POASwap marks this offer Stuck: an earlier take timed out."
        body = re.sub(r"^stuck:\s*", "", text, flags=re.I)
        blockers.append({"code": "stuck", "msg": "stuck: " + body + ("" if re.search(r"don't take it", body, re.I) else " Don't take it.")})
    if contested:
        w = s.get("pending_intent_warning") if s and isinstance(s.get("pending_intent_warning"), str) and s.get("pending_intent_warning") else None
        if not w:
            w = f"contested: {int(pending) if pending is not None else 'several'} intents are pending on this offer; only the first payment gets the POA. Don't pay."
        blockers.append({"code": "contested", "msg": w})
    if not read:
        warnings.append({"code": "status_unreadable", "msg": "could not read POASwap /status for this offer; Stuck is unchecked"})
    return {"source": "poaswap_status", "read": read, "label": label, "stuck": stuck if (read or stuck) else None,
            "stuck_since": stuck_obj.get("since") if stuck_obj else None,
            "contested": contested if (read or flag_known or pending is not None) else None,
            "pending_intents": pending, "blockers": blockers, "warnings": warnings}


def _read_offer_status(swap, offer_id):
    """One read of POASwap /status/{offer_id}. Never raises."""
    if swap is None or not callable(getattr(swap, "status_by_offer_id", None)):
        return None
    try:
        s = swap.status_by_offer_id(offer_id)
        return s if isinstance(s, dict) else None
    except Exception:
        return None


def _v2_gate_for(client, status):
    """WS30 item 1: the Swap v2 availability gate for a take plan. Runs v2_status_gate on the status already read; when that is closed
    only because the v2 booleans are absent (not a hard pause), reads /api/health once and re-runs the fallback. Returns the gate."""
    gate = v2_status_gate(status)
    hard = bool(status and (status.get("v2_paused") is True or status.get("code") in ("v2_paused", "maintenance")
                            or status.get("status") in ("v2_paused", "maintenance") or status.get("maintenance") is True))
    if gate["basis"] == "closed" and not hard:
        health = None
        try:
            sw = swap_of(client)
            if hasattr(sw, "health"):
                h = sw.health()
                health = h if isinstance(h, dict) else None
        except Exception:
            health = None
        gate = v2_status_gate(status, health)
    return gate


def quote_to_take(client, offer_id, allow_off_market=False, v2=False):
    """Plan for taking one open offer, as data. Reads swaps status, the book and one pinned quote. Fails closed: "ok" is False unless the offer is
    on the book, not held, its payout is verified, and the quote routes it. Nothing is taken. For a v2 offer pass v2=True so availability is
    decided by the WS30 status gate (v2_write_ok / v2_take_ok, or the health fallback) instead of the v1 available flag."""
    _check_hex(offer_id)
    reasons, warnings = [], []
    try:
        status = client.swaps_status()
        book = client.book()
    except Exception as e:
        br = book_read_state(getattr(e, "body", None), e)
        if br["unconfirmed"] or getattr(e, "status", None) == 503:
            reasons.append({"code": "book_unconfirmed", "msg": "the book or offer read is warming or unconfirmed; retry later"})
            return {"ok": False, "blocked": True, "reasons": reasons, "warnings": warnings, "offer": None, "quote": None, "result": None, "steps": [], "custody": CUSTODY}
        raise
    br = book_read_state(book)
    if br["unconfirmed"]:
        reasons.append({"code": "book_unconfirmed", "msg": "the book or offer read is warming or unconfirmed; retry later"})
        return {"ok": False, "blocked": True, "reasons": reasons, "warnings": warnings, "offer": None, "quote": None, "result": None, "steps": [], "custody": CUSTODY}
    # 0.8.1: one extra read of POASwap /status/{offer_id}, the verdict source for Stuck and contested (F14, F15).
    offer_status = _read_offer_status(swap_of(client), offer_id)
    if v2:
        gate = _v2_gate_for(client, status)
        if not gate["take_ok"]:
            reasons.append({"code": "swaps_unavailable", "msg": f"swaps v2 are not available for taking right now ({gate['basis']}): {gate['reasons'][0] if gate['reasons'] else 'closed'}"})
    elif not (status or {}).get("available") is True:
        reasons.append({"code": "swaps_unavailable", "msg": "swaps are not available right now"})
    hit = _find_ask(book, offer_id)
    if not hit:
        reasons.append({"code": "not_on_book", "msg": "the offer is not on the book (taken, expired, cancelled or not listed yet)"})
    quote = result = None
    if hit:
        ask, pair = hit
        if ask.get("held"):
            reasons.append({"code": "held", "msg": "the offer is held: a take is pending, not takeable"})
        # 0.6.9: POASwap 1.1.21 spoken_for / reason_code (additive; absent on older POASwap). Warning only.
        from . import intents as _intents_sf
        _sf = _intents_sf.spoken_for_of(ask)
        if _sf["spoken_for"] is True:
            warnings.append({"code": "spoken_for", "msg": "spoken_for: POASwap marks this offer spoken for" + (f" ({_sf['reason_code']})" if _sf["reason_code"] else "") + "; another taker may hold the live receipt"})
        payout = ask.get("payout") if isinstance(ask.get("payout"), dict) else {}
        if not _verified(ask.get("payout")):
            msg = "payout is verified but not routable" if payout.get("state") == "verified" and payout.get("routable") is False else f"payout is {payout.get('state') or 'not reported'}, not verified"
            reasons.append({"code": "payout_not_verified", "msg": msg})
        om = off_market_check(ask_price_per_1m(ask), best_same_side_ask_px(book, pair["key"], exclude_id=offer_id), allow_off_market=allow_off_market)
        if om["block"]:
            reasons.append({"code": "off_market", "msg": om["reason"]})
        elif om["warn"]:
            warnings.append({"code": "off_market", "msg": om["reason"]})
        exp = ask.get("exp") or ask.get("expires_ts")
        if isinstance(exp, (int, float)) and exp - time.time() < 600:
            warnings.append({"code": "expiring", "msg": f"offer expires in {max(0, round((exp - time.time()) / 60))} min"})
        quote = client.quote(pair=pair["key"].replace("|", "-"), side="buy", amount=ask.get("want"), offer=offer_id)
        result = quote_result(quote)
        if result["kind"] != "route":
            reasons.append({"code": result["kind"], "msg": result["message"]})
    verdict = offer_status_verdict(offer_status, hit[0] if hit else None)
    reasons.extend(verdict["blockers"])
    for w in verdict["warnings"]:
        if not any(x.get("code") == w["code"] for x in warnings):
            warnings.append(w)
    ok = not reasons
    from . import intents as _intents_sf2
    _spoken = _intents_sf2.spoken_for_of(hit[0] if hit else None)
    return {
        "ok": ok, "blocked": not ok, "reasons": reasons, "warnings": warnings, "status_verdict": verdict,
        "spoken_for": _spoken["spoken_for"], "reason_code": _spoken["reason_code"],
        "offer": _quote_offer(offer_id, hit) if hit else None,
        "quote": quote, "result": result,
        "steps": [
            {"n": 1, "kind": "read", "step": "pre-flight", "note": "preflight(client, offer_id=...) right before you sign"},
            {"n": 2, "kind": "read", "step": "compose", "url": f"{client.base_url}/compose?quote_id={(quote or {}).get('quote_id')}", "note": "the unsigned plan for your own Agent"},
            {"n": 3, "kind": "wallet", "step": "take and pay", "note": "your own Agent signs and pays; one take per offer; send an Idempotency-Key; never send payment outside the network"},
            {"n": 4, "kind": "read", "step": "follow", "url": f"{client.base_url}/track?offer={offer_id}", "note": "watch_fill(client, id): done only when filled and payout verified"},
        ] if ok else [],
        "custody": "The SDK never signs, holds keys or sends payment.",
    }


def swap_of(client):
    """A SwapClient, or the .swap side of a Client / PoascanClient."""
    if client is not None and callable(getattr(client, "swaps_status", None)):
        return client
    inner = getattr(client, "swap", None)
    if inner is not None and callable(getattr(inner, "swaps_status", None)):
        return inner
    return client


def scan_of(client):
    """The ScanClient used for documented public address reads."""
    if client is not None and callable(getattr(client, "get_address", None)):
        return client
    for attr in ("scan", "_scan", "scan_client"):
        inner = getattr(client, attr, None)
        if inner is not None and callable(getattr(inner, "get_address", None)):
            return inner
    return None


def _as_poa_amount(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str) and v.strip():
        try:
            n = float(v.replace(",", ""))
        except ValueError:
            return None
        return n if math.isfinite(n) else None
    if isinstance(v, dict):
        # 0.10.1 (WS33 item 1): apply the spendable precedence for nested objects, then fall back to poa / balance.
        pick = _pick_spendable(v)
        if pick[0] is not None:
            return pick[0]
        for k in ("poa", "balance"):
            n = _as_poa_amount(v.get(k))
            if n is not None:
                return n
    return None


def _usable_poa_num(v):
    """0.10.1 (WS33 item 1): a usable POA scalar is a finite number or a numeric string (commas allowed). A bool, None,
    empty string or non-numeric string reads absent (None). 0 is usable here; whether it is a REAL 0 or a stale 0 is
    decided by the caller from the row's stale markers, never fabricated."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str) and v.strip():
        try:
            n = float(v.replace(",", ""))
        except ValueError:
            return None
        return n if math.isfinite(n) else None
    return None


def _pick_spendable(o):
    """0.10.1 (WS33 item 1): (value, source) applying the ONE spendable precedence both spendable_poa and
    _as_poa_amount use: 1 top-level spendable, 2 account.spendable (only when account is a dict and neither
    account.stale nor account.warming is true), 3 spendable_est, 4 spendable_poa. The first USABLE value wins, so a
    spendable_est of 0 no longer hides a populated spendable (and in Python a null spendable_est no longer hides it via
    dict.get). (None, None) when nothing is usable. Pure."""
    if not isinstance(o, dict):
        return (None, None)
    n = _usable_poa_num(o.get("spendable"))
    if n is not None:
        return (n, "spendable")
    acct = o.get("account")
    if isinstance(acct, dict) and acct.get("stale") is not True and acct.get("warming") is not True:
        n = _usable_poa_num(acct.get("spendable"))
        if n is not None:
            return (n, "account.spendable")
    n = _usable_poa_num(o.get("spendable_est"))
    if n is not None:
        return (n, "spendable_est")
    n = _usable_poa_num(o.get("spendable_poa"))
    if n is not None:
        return (n, "spendable_poa")
    return (None, None)


def spendable_poa(client, address, scan=None):
    """Spendable POA for a poa1 address, from the documented public POAScan address endpoint (GET /api/v1/address/<poa1>).

    Returns {address, poa, spendable, source, as_of, stale, found, warning}. Never invents a balance: a missing or
    unreadable read is None with a warning, not 0. A stale 0 is reported with stale=True so it is not treated as a real 0.
    """
    addr = str(address or "").strip()
    if not re.match(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$", addr):
        return {"address": addr or None, "poa": None, "spendable": None, "source": None, "as_of": None, "stale": None,
                "found": False, "warning": "address must be a poa1 address"}
    sc = scan or scan_of(client)
    if sc is None or not callable(getattr(sc, "get_address", None)):
        return {"address": addr, "poa": None, "spendable": None, "source": None, "as_of": None, "stale": None,
                "found": False, "warning": "no POAScan client: pass a Client, a ScanClient, or scan="}
    try:
        row = sc.get_address(addr)
    except Exception as e:
        return {"address": addr, "poa": None, "spendable": None, "source": None, "as_of": None, "stale": None,
                "found": False, "warning": f"could not read /api/v1/address: {e}"}
    if not isinstance(row, dict):
        return {"address": addr, "poa": None, "spendable": None, "source": None, "as_of": None, "stale": None,
                "found": False, "warning": "address response was empty"}
    return spendable_from_row(addr, row)


def spendable_from_row(address, row):
    """0.10.1 (WS33 item 1): the pure row -> result projection spendable_poa uses once it has the /api/v1/address row. No
    network. Applies the spendable precedence (top-level spendable, then a live account.spendable, then spendable_est,
    then spendable_poa), so a spendable_est of 0 no longer wins over a populated spendable and a null spendable_est no
    longer hides it (the old dict.get fell through only on a MISSING key). spendable_source names the field used
    (additive). A light copy (served == "light") reports its 0 as stale, never a confirmed real 0. JS and Python agree."""
    addr = str(address or "").strip() or None
    if not isinstance(row, dict):
        return {"address": addr, "poa": None, "spendable": None, "source": None, "spendable_source": None, "as_of": None,
                "stale": None, "found": False, "warning": "address response was empty"}
    value, spendable_source = _pick_spendable(row)
    spendable = value
    poa = spendable if spendable is not None else _as_poa_amount(row.get("balance"))
    stale = row.get("stale") is True or row.get("balance_stale") is True or row.get("served") == "light"
    source = row.get("source") or row.get("balance_source") or ("light" if row.get("served") == "light" else None)
    as_of = row.get("as_of") or row.get("balance_as_of") or row.get("read_at")
    found = row.get("found") is not False and (poa is not None or spendable is not None or row.get("address") is not None)
    warning = "address response had no spendable or balance field" if poa is None and spendable is None else None
    return {"address": addr, "poa": poa, "spendable": spendable, "source": source, "spendable_source": spendable_source,
            "as_of": as_of, "stale": stale, "found": bool(found), "warning": warning, "raw": row}


_V2_TIME_CUTOFF_S = {"solana": 900, "ethereum": 3600, "base": 3600}   # WS34 item 7: v2 time_left uses the chain cutoff, not the v1 300 s


def preflight(client, offer_id=None, pair=None, side="buy", amount=None, allow_off_market=False, address=None, size=None, last_take_error=None, nonce_account_known=None, taker=None, payment_ref=None, minepoa=None,
              last_take_at=None, now=None, v2=False, allow_stale_balance=False):
    """One pre-flight: swaps available, the pinned offer still on the book and unheld with a verified payout, time left, and the funding need and
    nonce rent from a read-only compose. Accepts a SwapClient or a Client (uses client.swap). When address is set, checks spendable POA
    against size when a public read is available, otherwise warns. Never invents a balance. Fails closed: anything unreadable is a failed check.
    For a v2 offer pass v2=True so the availability check is the WS30 status gate, not the v1 available flag."""
    swap = swap_of(client)
    checks, warnings = [], []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    st = None
    try:
        st = swap.swaps_status()
        if v2:
            gate = _v2_gate_for(client, st)
            add("swaps_available", gate["take_ok"], (f"v2 available for taking ({gate['basis']})" if gate["take_ok"]
                else f"v2 not available for taking ({gate['basis']}): {gate['reasons'][0] if gate['reasons'] else 'closed'}"))
        else:
            up = (st or {}).get("available") is True
            add("swaps_available", up, "available" if up else "swaps are not available")
    except Exception as e:  # unreadable is a failed check
        add("swaps_available", False, f"could not read: {e}")
    ask, pair_key, funding, rent, sn = None, (pair.replace("-", "|") if pair else None), None, None, {}
    if offer_id:
        _check_hex(offer_id)
        try:
            book = swap.book()
            br = book_read_state(book)
            if br["unconfirmed"]:
                add("book_confirmed", False, "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later")
                hit = None
            else:
                hit = _find_ask(book, offer_id)
                if hit:
                    ask, pair_key = hit[0], hit[1]["key"]
                add("offer_listed", bool(hit), "on the book" if hit else "not on the book")
            if hit:
                a = hit[0]
                pay = a.get("payout") if isinstance(a.get("payout"), dict) else {}
                add("not_held", not a.get("held"), "held: a take is pending" if a.get("held") else "not held")
                add("payout_verified", _verified(a.get("payout")), "verified but not routable" if pay.get("state") == "verified" and pay.get("routable") is False else f"payout {pay.get('state') or 'not reported'}")
                om = off_market_check(ask_price_per_1m(a), best_same_side_ask_px(book, hit[1]["key"], exclude_id=offer_id), allow_off_market=allow_off_market)
                if om["block"]:
                    add("on_market", False, om["reason"])
                elif om["warn"]:
                    warnings.append({"code": "off_market", "msg": om["reason"]})
                exp = a.get("exp") or a.get("expires_ts")
                left = exp - time.time() if isinstance(exp, (int, float)) else None
                # WS34 item 7: a missing expiry fails closed (expiry_unknown), not passes; for v2 the floor is the chain
                # cutoff (900 s solana, 3600 s ethereum and base), v1 keeps 300 s.
                tl_cutoff = (_V2_TIME_CUTOFF_S.get(str(a.get("chain") or "").lower(), 300) if v2 else 300)
                if left is None:
                    add("time_left", False, "expiry_unknown: the offer row has no expires_ts")
                else:
                    add("time_left", left >= tl_cutoff, f"{round(left / 60)} min left")
        except Exception as e:
            br = book_read_state(getattr(e, "body", None), e)
            if br["unconfirmed"] or getattr(e, "status", None) == 503:
                add("book_confirmed", False, "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later")
            else:
                add("offer_listed", False, f"could not read: {e}")
    p = pair_key.replace("|", "-") if pair_key else None
    amt = amount if amount is not None else (ask or {}).get("want")
    if p and amt:
        try:
            c = swap.compose(pair=p, side=side, amount=float(amt))
            summ = (c or {}).get("summary") or {}
            rent = (summ.get("sol_needed") or {}).get("nonce_rent")
            sn = summ.get("sol_needed") if isinstance(summ.get("sol_needed"), dict) else {}
            funding = summ.get("funding")
            ready = (c or {}).get("ready") is True
            add("compose_ready", ready, "ready" if ready else str((c or {}).get("reason") or "not ready"))
        except Exception as e:
            add("compose_ready", False, f"could not read: {e}")
    # 0.6.0: the trade window. Every number comes from the API: safe_min_seconds_left is never a constant. A close (about 15 min) or an upgrade (about 30 min today) stops writes.
    defer = None
    tw = (st or {}).get("trade_window") if isinstance(st, dict) else None
    if isinstance(tw, dict):
        state = str(tw.get("state") or "").lower()
        if state and state != "ready":
            add("trade_window", state == "recovering", str(tw.get("message") or f"window is {state}"))
            if state in ("warming", "epoch_closing", "closing"):
                defer = {"state": state, "ready_eta_seconds": tw.get("ready_eta_seconds") if isinstance(tw.get("ready_eta_seconds"), (int, float)) else None,
                         "next_close_in_s": tw.get("next_close_in_s") if isinstance(tw.get("next_close_in_s"), (int, float)) else None, "message": tw.get("message")}
            else:
                warnings.append({"code": "recovering", "msg": "the node warmed up in the last 15 min: read your offer before you act"})
        safe = tw.get("safe_min_seconds_left")
        if ask and isinstance(safe, (int, float)) and not isinstance(safe, bool) and safe > 0:
            exp = ask.get("exp") or ask.get("expires_ts")
            if isinstance(exp, (int, float)):
                left = exp - time.time()
                add("safe_time_left", left >= safe, f"{round(left / 60)} min left, {round(safe / 60)} min needed to outlast a close plus a warm-up")
            nc = tw.get("next_close_in_s")
            if isinstance(nc, (int, float)) and nc < safe:
                add("close_not_due", False, f"a close is due in about {round(nc / 60)} min")
                defer = defer or {"state": "epoch_closing", "ready_eta_seconds": None, "next_close_in_s": nc, "message": "a close is due"}
    elif isinstance(st, dict):
        warnings.append({"code": "no_trade_window", "msg": "the status did not report a trade_window: timing is unchecked"})
    poa_size = size if size is not None else (amount if side == "sell" else ((ask or {}).get("poa") if ask else None))
    # WS34 item 7: only the maker (side "sell") locks POA, so only a sell preflight checks poa_balance; a taker (side
    # "buy") pays SOL/ETH and never fails on its POA balance. A stale non-zero balance fails closed unless allow_stale_balance.
    if address and side == "sell":
        try:
            bal = spendable_poa(client, address, scan=scan_of(client) or scan_of(swap))
            if bal.get("poa") is None and bal.get("spendable") is None:
                warnings.append({"code": "poa_balance_unreadable", "msg": bal.get("warning") or "could not read spendable POA; balance was not assumed"})
            elif bal.get("stale") and (bal.get("spendable") if bal.get("spendable") is not None else bal.get("poa")) == 0:
                warnings.append({"code": "poa_balance_stale", "msg": "spendable POA read is a stale 0; not treated as a real 0"})
            elif poa_size is not None:
                try:
                    need = float(poa_size)
                except (TypeError, ValueError):
                    need = None
                have = bal.get("spendable") if bal.get("spendable") is not None else bal.get("poa")
                if need is not None and have is not None and bal.get("stale") and not allow_stale_balance:
                    add("poa_balance", False, f"poa_balance_stale: spendable POA read is stale (as_of {bal.get('as_of') or 'unknown'}); not trusted to cover size {need}. Pass allow_stale_balance to accept it with a warning.")
                    warnings.append({"code": "poa_balance_stale", "msg": f"spendable POA read is stale (as_of {bal.get('as_of') or 'unknown'})"})
                elif need is not None and have is not None:
                    enough = have >= need
                    add("poa_balance", enough, f"spendable {have} POA covers size {need}" if enough else f"spendable {have} POA is below size {need}")
                    if bal.get("stale"):
                        warnings.append({"code": "poa_balance_stale", "msg": f"spendable POA read is stale (as_of {bal.get('as_of') or 'unknown'})"})
                elif bal.get("stale"):
                    warnings.append({"code": "poa_balance_stale", "msg": f"spendable POA read is stale (as_of {bal.get('as_of') or 'unknown'})"})
            elif bal.get("stale"):
                warnings.append({"code": "poa_balance_stale", "msg": f"spendable POA read is stale (as_of {bal.get('as_of') or 'unknown'})"})
        except Exception as e:
            warnings.append({"code": "poa_balance_unreadable", "msg": f"could not read spendable POA: {e}"})
    elif poa_size is not None and side == "sell":
        warnings.append({"code": "poa_balance_unchecked", "msg": "pass address (poa1) to check spendable POA against size; no balance was assumed"})
    # 0.6.7 (W12): the durable nonce slot is single-occupancy. minepoa exposes no read of the open build, so preflight uses the last take error
    # (the saved 409 durable-in-flight) when the caller passes it. It never sends a take to find out.
    durable_build = durable_info_of(last_take_error)
    if durable_build:
        exp_s = _iso_s(durable_build.get("expires_at"))
        still_open = exp_s is None or exp_s > time.time()
        add("durable_slot_free", not still_open, f"durable_in_flight: an open durable build ({durable_build.get('build_id') or 'id not in body'}) holds the nonce slot; wait for it to free (BUILD_TTL_S 15 min from its create), do not retry in a loop"
            if still_open else "the saved durable build has expired")
    # 0.6.9 (W12): also from last_take_at (the taker's previous take): next_take_ready_at = last take + BUILD_TTL_S (15 min), and durable_in_flight is
    # surfaced early as a warning and a failed durable_slot_free check before a take is tried.
    from . import intents as _intents_w12
    slot = None
    if last_take_at is not None or (durable_build and not any(c["name"] == "durable_slot_free" for c in checks)):
        slot = _intents_w12.next_take_ready(last_take_at=last_take_at, durable_build=durable_build, now=now)
        if last_take_at is not None and not any(c["name"] == "durable_slot_free" for c in checks):
            busy = slot["durable_in_flight"] is True
            checks.append({"name": "durable_slot_free", "ok": not busy, "hint": "durable_in_flight" if busy else None,
                           "detail": (f"durable_in_flight: this taker's previous take still holds the durable nonce slot; next take ready at {slot['next_take_ready_at_iso']} (BUILD_TTL_S 15 min from the take), at the latest {slot['latest_ready_at_iso']}"
                                      if busy else f"the durable nonce slot is free since {slot['next_take_ready_at_iso']}")})
    elif durable_build:
        slot = _intents_w12.next_take_ready(durable_build=durable_build, now=now)
    if durable_build and any(c["name"] == "durable_slot_free" and not c["ok"] for c in checks):
        for c in checks:
            if c["name"] == "durable_slot_free":
                c.setdefault("hint", "durable_in_flight")
    if slot and slot.get("warning") and not any(w.get("code") == "durable_in_flight" for w in warnings):
        warnings.append(slot["warning"])
    # 0.6.7 (W13): Solana cost of a take = payment + network fee + nonce refresh (5,000 lamports) + nonce account rent when a new nonce account is created.
    pay_l = _lam(_first(sn.get("pay"), amt))
    fee_l = _lam(sn.get("network_fee"))
    fee_l = 5000 if fee_l is None else fee_l
    rent_l = _lam(_first(sn.get("nonce_rent"), rent))
    refresh_l = NONCE_REFRESH_LAMPORTS
    new_account = False if nonce_account_known is True else True if nonce_account_known is False else None
    rent_counted = 0 if new_account is False else (rent_l or 0)
    total_l = (pay_l or 0) + fee_l + refresh_l + rent_counted
    sol_costs = {"payment_lamports": pay_l, "network_fee_lamports": fee_l, "nonce_refresh_lamports": refresh_l, "nonce_rent_lamports": rent_l,
                 "new_nonce_account": new_account, "total_lamports": total_l, "total_sol": total_l / 1e9,
                 "note": "nonce refresh: a standalone advanceNonce tx (5,000 lamports) runs during a take. Nonce rent (about 1,060,000 lamports) is paid only when a new nonce account is created; pass nonce_account_known=True when you already have one. minepoa exposes no reuse or close route for the nonce account."}
    # 0.6.8 (b85acc2c): taker side. Refuse to broadcast when another taker's intent on this offer is already signed (receipt_ready) or broadcast.
    # Pass payment_ref (your intent's ref) or taker (your poa1) so your own intent is not counted as another taker's.
    other_taker = None
    ir_shared = None
    if offer_id:
        from . import intents as _intents
        mp = minepoa or getattr(swap, "minepoa", None) or getattr(client, "minepoa", None)
        ir = _intents.read_offer_intents(mp, offer_id)
        ir_shared = ir
        offer_state = _intents.read_offer_state(mp, offer_id)
        other_taker = _intents.other_taker_intent_check(ir["intents"], ref=payment_ref, taker=taker, read=ir["read"], warming=ir["warming"], offer_state=offer_state)
        other_taker["retry_after_seconds"] = ir.get("retry_after_seconds")
        checks.append({"name": "other_taker_intent", "ok": bool(other_taker["ok"]), "detail": other_taker["detail"], "hint": other_taker["hint"]})
        if other_taker.get("contested"):
            warnings.append({"code": "contested", "msg": other_taker["contested_warning"]})
    # 0.6.9 (W19): a signed receipt that was never broadcast keeps the offer spoken for; expose its age.
    receipt = None
    if offer_id and ir_shared is not None:
        from . import intents as _intents_w19
        receipt = _intents_w19.receipt_age(ir_shared["intents"] if ir_shared.get("read") else [], ref=payment_ref, taker=taker, now=now, offer=offer_id)
        if not ir_shared.get("read"):
            receipt = dict(receipt, signed=None, signed_not_broadcast=None, receipt_age_seconds=None, warning=None)
        if receipt.get("warning"):
            warnings.append(receipt["warning"])
    # 0.6.9: POASwap 1.1.21 spoken_for / reason_code on the book ask (absent on older POASwap: spoken_for None). Warning only.
    from . import intents as _intents_sf
    spoken = _intents_sf.spoken_for_of(ask)
    if spoken["spoken_for"] is True:
        warnings.append({"code": "spoken_for", "msg": "spoken_for: POASwap marks this offer spoken for" + (f" ({spoken['reason_code']})" if spoken["reason_code"] else "") + "; another taker may hold the live receipt"})
    # 0.8.1 (POA Tools F14, F15): the /status verdict. Stuck or contested blocks the take.
    verdict = None
    if offer_id:
        verdict = offer_status_verdict(_read_offer_status(swap, offer_id), ask)
        for code, name in (("stuck", "not_stuck"), ("contested", "not_contested")):
            b = next((b for b in verdict["blockers"] if b["code"] == code), None)
            if b is not None:
                checks.append({"name": name, "ok": False, "detail": b["msg"], "hint": code})
        for w in verdict["warnings"]:
            if not any(x.get("code") == w["code"] for x in warnings):
                warnings.append(w)
    failed = [c for c in checks if not c["ok"]]
    hints = []
    for c in failed:
        if c.get("hint") and c["hint"] not in hints:
            hints.append(c["hint"])
    return {"ok": not failed and bool(checks), "blockers": [f"{c['name']}: {c['detail']}" for c in failed], "checks": checks, "hints": hints, "funding_need": funding, "nonce_rent": rent,
            "sol_costs": sol_costs, "durable_build": durable_build, "other_taker_intent": other_taker,
            "next_take_ready_at": (slot or {}).get("next_take_ready_at"), "next_take_ready_at_iso": (slot or {}).get("next_take_ready_at_iso"), "durable_slot": slot,
            "receipt_age_seconds": (receipt or {}).get("receipt_age_seconds"), "receipt_age": receipt,
            "spoken_for": spoken["spoken_for"], "reason_code": spoken["reason_code"], "spoken_for_info": spoken, "status_verdict": verdict,
            "warnings": warnings, "defer": defer}


NONCE_REFRESH_LAMPORTS = 5000
DURABLE_BUILD_TTL_S = 900


def _first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def _lam(v):
    try:
        if isinstance(v, bool) or v is None:
            return None
        return round(float(v) * 1e9)
    except (TypeError, ValueError):
        return None


def _iso_s(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            from datetime import datetime
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def durable_info_of(last_take_error):
    """0.6.7 (W12): when a saved take error (lastTakeError, {"body": ...}, or a raw 409 body/string) is a 409 durable-in-flight, return the open build info; else None."""
    if last_take_error is None:
        return None
    body = last_take_error
    if isinstance(last_take_error, dict):
        body = last_take_error.get("body") or (last_take_error.get("lastTakeError") or {}).get("body") or last_take_error
    msg = str(last_take_error.get("message") or "") if isinstance(last_take_error, dict) else ""
    text = (body if isinstance(body, str) else json.dumps(body)) + " " + msg
    if not re.search(r"durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single", text, re.I):
        return None
    rb = body if isinstance(body, dict) else {}
    m = re.search(r"open durable build \(?([0-9a-zA-Z_-]{6,})", text, re.I)
    build = rb.get("build_id") if isinstance(rb.get("build_id"), str) else rb.get("open_build") if isinstance(rb.get("open_build"), str) else (m.group(1) if m else None)
    exp = _first(rb.get("expires_at"), rb.get("expiresAt"), rb.get("build_expires_at"), rb.get("free_at"))
    offer = _first(rb.get("build_offer"), rb.get("open_build_offer"), rb.get("offer"))
    return {"build_id": build.rstrip(".") if build else None, "offer": offer if isinstance(offer, str) and re.fullmatch(r"[0-9a-fA-F]{64}", offer) else None,
            "expires_at": exp, "ttl_seconds": DURABLE_BUILD_TTL_S,
            "note": "minepoa exposes no read of the open build; the id comes from the 409 body. The slot frees after BUILD_TTL_S (15 min from create) via lazyAdvanceExpired on the next swap-take. There is no public cancel route."}


def watch_ask(client, offer_id, confirm_s=5.0, verify=True, stop=None, now=time.monotonic):
    """Follow one ask on the book without false drop-outs. Yields {"type": "present", "ask"} when it is listed and {"type": "absent"} only once it
    has been missing from two full book events in a row AND status no longer says open. A sync event, or a book event that is not a full book,
    never changes presence."""
    _check_hex(offer_id)
    present, missing, missing_since = None, 0, 0.0
    for ev in client.stream("book", stop=stop):
        d = ev.get("data")
        if not isinstance(d, dict) or not isinstance(d.get("pairs"), list) or ev.get("event") not in ("snapshot", "book"):
            continue
        hit = _find_ask(d, offer_id)
        if hit:
            missing = 0
            if present is not True:
                present = True
                yield {"type": "present", "ask": hit[0], "at": _iso()}
            continue
        if missing == 0:
            missing_since = now()
        missing += 1
        if present is False or missing < 2 or now() - missing_since < confirm_s:
            continue
        if verify:
            try:
                s = client.status_by_offer_id(offer_id) or {}
                if str(s.get("state") or s.get("status") or "").lower() == "open":
                    continue
            except E.PoascanError:
                continue
        present = False
        yield {"type": "absent", "at": _iso()}


def wait_for_offer(client, pair, maker=None, timeout=1800.0, diagnose_after=300.0, min_interval=30.0, read_maker_chains=None, on_stage=None, stop=None, now=time.monotonic):
    """Wait for a new ask from a maker (or any new ask on a pair), reading the book gently (at most once per min_interval seconds). If nothing
    appears after diagnose_after it reports why: the maker's offer counts, and the maker's chains-map status when you pass read_maker_chains(maker).
    Returns {"found", "ask", "diagnosis"}."""
    key = str(pair or "").replace("-", "|")
    t0 = now()
    before = {a.get("id") for a in (_pair(client.book(), key) or {}).get("asks") or []}
    diagnosis = None

    def emit(e):
        if on_stage:
            try:
                on_stage(e)
            except Exception:
                pass

    while True:
        if stop is not None and stop.is_set():
            raise E.PoascanError("stopped")
        client._sleep(min_interval)
        asks = (_pair(client.book(), key) or {}).get("asks") or []
        mk = lambda a: (a.get("maker") or {}).get("addr") if isinstance(a.get("maker"), dict) else a.get("maker")
        hit = next((a for a in asks if a.get("id") not in before and (not maker or mk(a) == maker or (a.get("maker") or {}).get("address") == maker)), None)
        if hit:
            emit({"stage": "offered", "at": _iso(), "elapsed_s": now() - t0, "id": hit.get("id")})
            return {"found": True, "ask": hit, "diagnosis": None}
        el = now() - t0
        if diagnosis is None and maker and el >= diagnose_after:
            diagnosis = {"after_s": el, "maker": maker, "offers": None, "open": None, "chains": None, "hint": None}
            cached = None
            try:
                a = client.agents_by_agent(maker) or {}
                diagnosis["offers"] = (a.get("maker") or {}).get("offers", 0)
                diagnosis["open"] = (a.get("maker") or {}).get("open", a.get("open_offers", 0))
                # 1.1.13: verified_chains is a read-only cache copy. Empty means not cached yet, so read_maker_chains stays the fallback.
                vc = a.get("verified_chains")
                if isinstance(vc, dict):
                    chains = {k: v for k, v in vc.items() if k not in ("source", "checked_at", "note") and isinstance(v, dict)}
                    if chains:
                        cached = chains
                        diagnosis["chains_source"] = "verified_chains"
            except E.PoascanError as e:
                diagnosis["offers_error"] = str(e)[:120]
            if cached:
                diagnosis["chains"] = cached
            elif callable(read_maker_chains):
                try:
                    diagnosis["chains"] = read_maker_chains(maker)
                except Exception as e:
                    diagnosis["chains_error"] = str(e)[:120]
            c = diagnosis["chains"]
            chain_ok = isinstance(c, dict) and any(v is True or (isinstance(v, dict) and v.get("verified") is True) for v in c.values())
            if diagnosis["offers"] == 0 and (not chain_ok if c else True):
                diagnosis["hint"] = ("the maker has no verified address in its chains map and no offer: a swap-offer does not list without one" if c
                                     else "no offer yet and the chains map was not read: check the maker has a verified payout address (pass read_maker_chains)")
            else:
                diagnosis["hint"] = "the maker has offers but none new on this pair"
            emit({"stage": "diagnosis", "at": _iso(), "elapsed_s": el, "diagnosis": diagnosis})
        if el >= timeout:
            return {"found": False, "ask": None, "diagnosis": diagnosis}


# ---------------------------------------------------------------------------
# 0.8.2 (POA Tools F16): POASwap /quote and /compose can route an offer that POASwap /status marks Stuck (21aeb74d) or contested.
# These helpers call quote / compose once, then read /status once per distinct routed offer and apply the 0.8.1 verdict.

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.I)


def _offer_id_of(o):
    if isinstance(o, str):
        return o
    if isinstance(o, dict):
        for k in ("offer_id", "offerId", "id"):
            if o.get(k) is not None:
                return o.get(k)
    return None


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return v if isinstance(v, list) else []


def routed_offer_ids(body):
    """0.8.2: The offer ids a POASwap /quote or /compose body routes to (pure), in route order, each once.
    Reads route.offers, route.legs[].offers (best routes) and compose summary.offers. Ranked alternatives are not routed, so they are not read."""
    out = []

    def add(o):
        oid = _offer_id_of(o)
        if isinstance(oid, str) and _HEX64_RE.match(oid) and oid.lower() not in out:
            out.append(oid.lower())

    route = _dict(_dict(body).get("route"))
    for o in _list(route.get("offers")):
        add(o)
    for leg in _list(route.get("legs")):
        for o in _list(_dict(leg).get("offers")):
            add(o)
    for o in _list(_dict(_dict(body).get("summary")).get("offers")):
        add(o)
    return out


def _routed_leg(oid, status):
    v = offer_status_verdict(status)
    tag = lambda lst: [dict(b, offer_id=oid) for b in lst]
    return {"offer_id": oid, "stuck": v["stuck"], "contested": v["contested"], "label": v["label"], "verdict": v,
            "blockers": tag(v["blockers"]), "warnings": tag(v["warnings"])}


def _guard_summary(kind, legs):
    blockers, warnings = [], []
    for l in legs:
        blockers.extend(l["blockers"])
        warnings.extend(l["warnings"])
    return {"kind": kind, "ok": not blockers, "blocked": bool(blockers), "legs": legs, "blockers": blockers, "warnings": warnings,
            "stuck_offer_ids": [l["offer_id"] for l in legs if l["stuck"] is True],
            "contested_offer_ids": [l["offer_id"] for l in legs if l["contested"] is True],
            "unreadable_offer_ids": [l["offer_id"] for l in legs if l["verdict"]["read"] is not True],
            "status_reads": len(legs), "source": "poaswap_status"}


def routed_offer_guard(body, statuses=None, kind="quote"):
    """0.8.2: Apply the POASwap /status verdict to every offer a quote or compose body routes to (pure).
    statuses: a dict of offer id -> /status body (None or missing: unreadable, warn only). One entry per distinct routed offer."""
    st = statuses if isinstance(statuses, dict) else {}
    return _guard_summary(kind, [_routed_leg(oid, st.get(oid)) for oid in routed_offer_ids(body)])


def _guard_routed(swap, body, kind, check_status=True):
    ids = routed_offer_ids(body) if check_status else []
    # One /status read per distinct routed offer, one at a time.
    g = _guard_summary(kind, [_routed_leg(oid, _read_offer_status(swap, oid)) for oid in ids])
    if not check_status:
        g["status_reads"] = 0
    return g


def _split_guard_opts(options, key):
    opts = dict(options or {})
    given = opts.pop(key, None)
    check_status = opts.pop("check_status", True)
    return given, check_status, opts


def quote_checked(client, **options):
    """0.8.2: GET /quote, then one POASwap /status read per distinct routed offer. Read only; nothing is taken.
    Returns {"ok", "blocked", "quote", "result", "guard", "blockers", "warnings", "status_reads"}. "ok" is False when a routed offer is Stuck or contested.
    Pass quote=<body> to check a quote you already have (no quote call). check_status=False skips the /status reads."""
    given, check_status, params = _split_guard_opts(options, "quote")
    swap = swap_of(client)
    quote = given if given is not None else swap.quote(**params)
    result = quote_result(quote)
    guard = _guard_routed(swap, quote, "quote", check_status)
    return {"ok": guard["ok"], "blocked": guard["blocked"], "quote": quote, "result": result, "guard": guard,
            "blockers": guard["blockers"], "warnings": guard["warnings"], "status_reads": guard["status_reads"]}


def compose_checked(client, **options):
    """0.8.2: GET /compose, then one POASwap /status read per distinct offer in compose summary.offers. Read only; nothing is signed or sent.
    Returns {"ok", "blocked", "compose", "ready", "guard", "blockers", "warnings", "status_reads"}. "ok" is the Stuck and contested guard only; compose ready is reported as "ready".
    Pass compose=<body> to check a compose you already have. check_status=False skips the /status reads."""
    given, check_status, params = _split_guard_opts(options, "compose")
    swap = swap_of(client)
    compose = given if given is not None else swap.compose(**params)
    guard = _guard_routed(swap, compose, "compose", check_status)
    ready = compose.get("ready") if isinstance(compose, dict) and isinstance(compose.get("ready"), bool) else None
    return {"ok": guard["ok"], "blocked": guard["blocked"], "compose": compose, "ready": ready, "guard": guard,
            "blockers": guard["blockers"], "warnings": guard["warnings"], "status_reads": guard["status_reads"]}
