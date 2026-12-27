"""Light, cached address balances for MCP get_address and /api/v1/address under load (1.26.319).

MCP tools/call and the address API used to take a heavy serving slot. When the pool was full they
answered 503 "server busy, retry shortly". This module builds balance, spendable_est and locked_est
from the stored agent list and close records already on disk, with as_of, read_at and a stale flag,
and never waits for a heavy slot or a minepoa.com address read.
"""
import threading, time
from . import db, analytics as A, segments as SG

# Thread-local: the request handler could not get a heavy slot, so serve this copy instead of 503.
_flag = threading.local()

# Last good light row per address, so a cold rewards map never blocks this path.
_last = {}
_lock = threading.Lock()
LAST_MAX = 4096
STALE_AFTER_S = 20 * 60   # agent list is read every 15 min; older than 20 min is stale (same window as the address page)

def _r16_fixes_on():
    try:
        from . import swapv2 as _V2
        return _V2.r16_fixes_on()
    except Exception:
        return False

def want_light():
    return bool(getattr(_flag, "on", False))

def enter_light():
    _flag.on = True

def exit_light():
    _flag.on = False

def _iso(ts):
    if ts is None: return None
    try: t = int(ts)
    except (TypeError, ValueError): return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))

def _peek_rewards(addr):
    """addr -> rewards map from the in-memory cache, including a stale copy. None when never computed."""
    k = ("rewards_by_addr", SG.selected())
    with A._lock:
        hit = A._cache.get(k)
    if not hit: return None
    return (hit[1] or {}).get(addr, {})

def _remember(row):
    a = row.get("address")
    if not a: return
    with _lock:
        _last[a] = dict(row)
        if len(_last) > LAST_MAX:
            # drop the oldest insertion (CPython dicts keep insertion order)
            try: _last.pop(next(iter(_last)))
            except Exception: pass

def remember(row):
    """Keep a last-known light row after a full or light read (call with the light fields only)."""
    if isinstance(row, dict) and row.get("address"):
        _remember({k: row.get(k) for k in
                   ("address", "balance", "spendable_est", "locked_est", "as_of", "read_at",
                    "stale", "balance_as_of", "balance_source", "rewards_total")})

def _last_known(addr):
    with _lock:
        r = _last.get(addr)
        return dict(r) if r else None

def payload(addr, reason="cache"):
    """Light row for one poa1 address, or None when the archive has never seen it.

    reason is 'cache' (normal light compute) or 'busy' (heavy slot was not available).
    Never calls minepoa.com. Never waits for a heavy compute slot: uses a warm or stale
    rewards map, else the last-known vest, else leaves spendable_est and locked_est null.
    """
    a = (addr or "").strip()
    acc = db.q1("SELECT addr, balance, balance_s, last_seen, api_ts FROM accounts WHERE addr=?", (a,))
    rb = _peek_rewards(a)
    prior = _last_known(a)
    if acc is None and prior is None and not rb:
        return None
    now = int(time.time())
    bal = None
    as_of = None
    source = None
    if acc:
        if acc["balance_s"] is not None: bal = acc["balance_s"]
        elif acc["balance"] is not None: bal = f'{float(acc["balance"]):.6f}'
        as_of = acc["api_ts"] or acc["last_seen"]
        source = "agents"
    if bal is None and prior and prior.get("balance") is not None:
        bal = prior["balance"]
        as_of = prior.get("balance_as_of") or prior.get("as_of")
        source = "last_known"
    if _r16_fixes_on():   # WS36 item 4 (flag off: no-op): fold the cached /api/account balance here too, before spendable_est is derived from bal; no upstream read
        try:
            from . import accountlive as _ALV
            _acc, _acc_at = _ALV.cached_copy(a)
            _exp_ts = as_of if isinstance(as_of, int) else None
            _ch = _ALV.choose_balance(a, _acc, _acc_at, bal, None, _exp_ts, None, SG.CURRENT)
            if _ch["use"]:
                bal = _ch["balance"]; source = _ch["source"]; as_of = _ch["as_of"]
        except Exception:
            pass
    sp = lk = rsum = None
    vest_src = None
    if rb is not None:
        try:
            from . import correction as _CC
            sp, lk = A.vest_split(rb, A.open_gkey())
            lk = _CC.locked_after(a, lk)
            rsum = round(sum(rb.values()), 6)
            if bal is not None:   # 1.26.439: balance less locked, as /api/hosted/me; local data only
                try:
                    from . import rewardbasis as _RB
                    sp = A.spendable_of(bal, sp, lk, _RB.basis(float(bal), rsum - _CC.applied(a), as_of if isinstance(as_of, int) else None, a, rb)["behind"], acc["last_seen"] if acc and source == "agents" else None, rb)   # the agent list read time, not its ts
                except Exception: pass   # keep the held split
            sp, lk = round(sp, 6), round(lk, 6)
            vest_src = "close_records"
        except Exception:
            sp = lk = rsum = None
    if sp is None and prior:
        sp, lk, rsum = prior.get("spendable_est"), prior.get("locked_est"), prior.get("rewards_total")
        vest_src = "last_known" if sp is not None else vest_src
    try:
        as_of_i = int(as_of) if as_of is not None and not isinstance(as_of, str) else None
    except (TypeError, ValueError):
        as_of_i = None
    if as_of_i is None and isinstance(as_of, str) and as_of.isdigit():
        as_of_i = int(as_of)
    age = (now - as_of_i) if as_of_i else None
    from . import strain as _ST
    stale = bool(reason == "busy" or _ST.for_endpoint("/api/agents") or (age is not None and age > STALE_AFTER_S)
                 or vest_src == "last_known" or (sp is None and bal is not None))
    as_of_iso = _iso(as_of_i) if as_of_i else (as_of if isinstance(as_of, str) and "T" in as_of else None)
    row = dict(address=a, balance=bal, spendable_est=sp, locked_est=lk,
               source=source or "light", as_of=as_of_iso, read_at=_iso(now), stale=stale,
               balance_as_of=as_of_i, balance_source=source, rewards_total=rsum,
               served="light", served_reason=reason, vest_source=vest_src,
               note="Light copy from POAScan's stored agent list and close records. No live address read. source, as_of and stale mark freshness: a stale 0 is not a real 0.")
    _remember(row)
    return row

def account_only_payload(a, acc_doc, acc_at, reason="busy"):
    """WS37 item 1 (flag off: never called): a light row built from the live /api/account document alone, for an address
    the stored agent list and close records have never seen. Without this the light /api/address path 404s even though
    /api/account knows the address. Preserves a real zero balance. Marks the row stale (it is account-only, not the full
    page). No upstream read here (the caller already read the account); no DB write. Returns None when the account
    document is unusable."""
    a = (a or "").strip()
    if not isinstance(acc_doc, dict) or acc_doc.get("balance") is None:
        return None
    now = int(time.time())
    as_of_i = acc_doc.get("as_of_ts") if isinstance(acc_doc.get("as_of_ts"), int) else (int(acc_at) if acc_at else None)
    row = dict(address=a, balance=acc_doc.get("balance"), spendable_est=acc_doc.get("spendable"),
               locked_est=acc_doc.get("locked"), source="account", as_of=_iso(as_of_i) if as_of_i else None,
               read_at=_iso(now), stale=True, balance_as_of=as_of_i, balance_source="account", rewards_total=None,
               served="light", served_reason=reason, vest_source=None,
               note="Account-only light copy from POAScan's live /api/account view. No stored agent list row yet.")
    _remember({k: row.get(k) for k in ("address", "balance", "spendable_est", "locked_est", "as_of", "read_at",
                                       "stale", "balance_as_of", "balance_source", "rewards_total")})
    return row

def json_load(raw):
    import json
    if isinstance(raw, (bytes, bytearray)): raw = raw.decode("utf-8", "replace")
    return json.loads(raw or "null")

def is_get_address_call(raw):
    """True when this MCP body is a single tools/call of get_address."""
    try: msg = json_load(raw)
    except Exception:
        return False
    if not isinstance(msg, dict) or msg.get("method") != "tools/call": return False
    return (msg.get("params") or {}).get("name") == "get_address"
