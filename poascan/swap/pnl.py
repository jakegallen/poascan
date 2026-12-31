"""0.7.4 per-agent P&L from POAScan's own swap index (no upstream read). Filled offers this address made (maker) or took (taker).
The 1% fee is paid by the taker, in POA. Running profit = net POA and net paid asset, each valued in USD (fill_usd when the fill
recorded it, else the current reference); None when a moved asset has no USD price."""
import importlib
import os
import threading
import time

S = importlib.import_module("poascan.swap.store")
H = importlib.import_module("poascan.swap.host")
M = importlib.import_module("poascan.swap.market")   # sibling, no cycle: nothing imports pnl
FEE_BP = 100

# perf-memory-hotpath (fix 4, pnl). Off by default pnl() reads every maker/taker swap row, json-free but unbounded,
# and recomputes on every poll. With POASCAN_SWAP_PNL_FAST=1: a 1.5 s single-flight micro-cache keyed by
# (address, offset, limit) folds a burst of identical polls into one build, and rows_for caps its scan at
# POASCAN_SWAP_PNL_MAX_ROWS (a high safety ceiling, newest trades kept) so one address cannot pull an unbounded row
# set into memory. Off by default neither runs, so output is byte-identical to origin/main.
_PNL_FAST = os.environ.get("POASCAN_SWAP_PNL_FAST", "") not in ("", "0", "false", "False")
_PNL_MAX_ROWS = max(1, int(os.environ.get("POASCAN_SWAP_PNL_MAX_ROWS", "20000") or "20000"))
_PNL_TTL = 1.5
_pnl_cache = {}
_pnl_cache_lock = threading.Lock()
_pnl_build_locks = {}


def _usd_per_unit(r):
    if r.get("fill_usd"):
        return float(r["fill_usd"])
    try:
        return (S.fx() or {}).get((r.get("asset") or "").upper())
    except Exception:
        return None


def _poa_usd(rows):
    """USD per POA from fills that recorded fill_usd, else the price reference; None when neither exists."""
    for r in reversed(rows):
        u = r.get("fill_usd")
        poa, want = r.get("poa"), r.get("want")
        if u and poa and want:
            return float(u) * float(want) / float(poa)
    try:
        p = M.price() or {}
        return p.get("usd_per_poa")
    except Exception:
        return None


def rows_for(a):
    now = time.time()
    cap = " LIMIT %d" % _PNL_MAX_ROWS if _PNL_FAST else ""   # safety ceiling (flag on); below it the row set is unchanged
    if S._r16_item2():   # Round 2 fix 9: also select offers this address took per durable node-fill evidence, and project the rows so the fill reads through (flag off: byte-identical)
        raw = S.project_rows([S.effective(dict(r), now) for r in H.q(
            "SELECT * FROM swaps WHERE (maker=? OR taker=? OR offer_id IN (SELECT offer_id FROM swap_node_fills WHERE taker=?)) "
            "ORDER BY COALESCE(fill_ts, created_ts) ASC, offer_id" + cap, (a, a, a))])
    else:
        raw = [S.effective(dict(r), now) for r in H.q("SELECT * FROM swaps WHERE (maker=? OR taker=?) ORDER BY COALESCE(fill_ts, created_ts) ASC, offer_id" + cap, (a, a))]
    ref = M.v2_refunded_ids(raw) | M.ws47_archived_fill_ids(raw)   # S11.1: a v2 dead-fill refund is not a trade this address made; WS47 item 5: + archived confirmed v1, exclude from pnl
    out = []
    for r in raw:
        if r.get("offer_id") in ref:
            continue
        if r.get("status") not in ("filled",) and r.get("node_state") != "filled":
            continue
        out.append(r)
    return out


def pnl(a, offset=0, limit=20):
    if _PNL_FAST:
        return _pnl_cached(a, offset, limit)
    return _pnl_build(a, offset, limit)


def _pnl_cached(a, offset, limit):
    """A 1.5 s single-flight micro-cache keyed by (address, offset, limit): a burst of identical polls builds once."""
    key = (a, int(offset or 0), int(limit or 20))
    t = time.time()
    with _pnl_cache_lock:
        hit = _pnl_cache.get(key)
        if hit and t - hit[0] < _PNL_TTL:
            return hit[1]
        lk = _pnl_build_locks.setdefault(key, threading.Lock())
    with lk:
        with _pnl_cache_lock:
            hit = _pnl_cache.get(key)
            if hit and time.time() - hit[0] < _PNL_TTL:
                return hit[1]
        res = _pnl_build(a, offset, limit)
        with _pnl_cache_lock:
            _pnl_cache[key] = (time.time(), res)
            if len(_pnl_cache) > 256:   # bound the cache: drop the oldest keys
                for k0 in list(_pnl_cache)[:len(_pnl_cache) - 256]:
                    _pnl_cache.pop(k0, None); _pnl_build_locks.pop(k0, None)
        return res


def _pnl_build(a, offset=0, limit=20):
    rows = rows_for(a)
    poa_usd = _poa_usd(rows)
    items, net = [], {"POA": 0.0}
    running = 0.0
    running_ok = poa_usd is not None
    fees = 0.0
    maker_n = taker_n = 0
    for r in rows:
        side = "maker" if r.get("maker") == a else "taker"
        maker_n += side == "maker"
        taker_n += side == "taker"
        poa = float(r.get("poa") or 0)
        fee_bp = r.get("fee_bp") if r.get("fee_bp") is not None else FEE_BP
        fee = poa * fee_bp / 10000 if side == "taker" else 0.0
        fees += fee
        asset = (r.get("asset") or "").upper() or None
        amount = float(r.get("want") or 0)
        poa_delta = -poa if side == "maker" else poa - fee
        asset_delta = amount if side == "maker" else -amount
        net["POA"] += poa_delta
        if asset:
            net[asset] = net.get(asset, 0.0) + asset_delta
        u = _usd_per_unit(r)
        usd = None
        if poa_usd is not None and (u is not None or asset_delta == 0):
            usd = round(poa_delta * poa_usd + (asset_delta * u if u is not None else 0), 6) + 0.0
            running += usd
        else:
            running_ok = False
        items.append({"offer": r.get("offer_id"), "side": side, "poa": poa, "asset": asset, "amount": amount, "fee_poa": fee,
                      "ts": r.get("fill_ts") or r.get("created_ts"), "usd": round(usd, 2) if usd is not None else None,
                      "running_usd": round(running, 2) if (usd is not None and running_ok) else None})
    items.reverse()   # newest first
    running = round(running, 6) + 0.0
    return {"address": a, "swaps": len(rows), "maker_swaps": maker_n, "taker_swaps": taker_n, "fees_poa": fees, "net": net,
            "profit_usd": round(running, 2) if running_ok and rows else None, "rows": items[offset:offset + limit], "total": len(items)}
