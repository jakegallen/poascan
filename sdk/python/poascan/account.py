"""Keyless live account view: GET /api/account/<addr> (minepoa go.md, Dec 4 2026).

Read only. Nothing here signs, holds a key or sends payment.

locked is still-vesting emission rewards, not swap escrow. F53: the locked field can
read 0 while POA is in swap escrow, so it must never be presented as escrow. Open-offer
escrow is already excluded from balance.
"""
import re

ACCOUNT_PATH = "/api/account/"
ADDR_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
LOCKED_NOTE = ("locked is still-vesting emission rewards, not swap escrow. Open-offer escrow is already excluded from balance. "
               "A locked value of 0 does not mean no escrow (F53).")


def _num(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v.strip():
        try:
            return float(v.replace(",", ""))
        except ValueError:
            return None
    return None


def _int(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_account(body, addr=None):
    """Normalize a GET /api/account/<addr> body.

    stale is True for source "edge-stale" or a stale flag; do not size a send from a stale copy,
    and next_nonce may be None. Unknown addresses return zeros and next_nonce 1.
    """
    d = body if isinstance(body, dict) else {}
    address = d["addr"] if isinstance(d.get("addr"), str) and d["addr"] else (addr or None)
    source = d["source"] if isinstance(d.get("source"), str) and d["source"] else ("live" if d.get("as_of") == "live" else None)
    stale = d.get("stale") is True or source == "edge-stale"
    warming = d.get("warming") is True
    raw_as = d.get("as_of")
    if isinstance(raw_as, dict):
        as_of = {"height": _int(raw_as.get("height")), "tail_ts": _int(raw_as.get("tail_ts", raw_as.get("tailTs"))),
                 "push_seq": _int(raw_as.get("push_seq", raw_as.get("pushSeq"))), "live": False}
    elif raw_as == "live":
        as_of = {"height": None, "tail_ts": None, "push_seq": None, "live": True}
    else:
        as_of = None
    raw_nonce = d.get("next_nonce", d.get("nextNonce"))
    next_nonce = None if stale and raw_nonce is None else _int(raw_nonce)
    return {
        "addr": address,
        "balance": _num(d.get("balance")),
        "spendable": _num(d.get("spendable")),
        "locked": _num(d.get("locked")),
        "next_nonce": next_nonce,
        "epoch": _int(d.get("epoch")),
        "as_of": as_of,
        "source": source,
        "stale": stale,
        "warming": warming,
        "locked_is_vesting": True,
        "locked_is_not_escrow": True,
        "size_send_from": (not stale) and (not warming) and next_nonce is not None,
        "note": LOCKED_NOTE,
        "raw": d,
    }


def account(minepoa, addr, **opts):
    """account(minepoa, addr): GET /api/account/<addr> (keyless) and return parse_account.

    Raises TypeError on a bad address. HTTP errors propagate. Failover follows minepoa.read.
    """
    a = str(addr or "").strip()
    if not ADDR_RE.match(a):
        raise TypeError("address must be a poa1 address")
    read = getattr(minepoa, "read", None)
    if not callable(read):
        req = getattr(minepoa, "request", None)
        if not callable(req):
            raise TypeError("minepoa client is required")
        def read(path, **kw):
            return req("GET", path, **kw)
    timeout = opts.pop("timeout", None)
    kw = dict(opts)
    if timeout is not None:
        kw["timeout"] = timeout
    body = read(ACCOUNT_PATH + a, **kw)
    return parse_account(body, addr=a)
