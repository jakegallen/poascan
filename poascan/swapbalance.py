"""WS35 Addendum 1 B (POASCAN_R15_MM_AND_INDEXING, flag off: byte-identical to 87447980): swap-aware address-balance
staleness and a bounded, off-request-thread refresh, so a maker's or taker's balance reflects a fill, cancel or refund
within 90 s, or is marked balance_stale until it does. Read only on the request path: the caller passes the address's
newest stored swap change (the swap store's addr_change_ts helper keeps that table read inside the swap host boundary),
and this module decides staleness and bounds the refresh. No upstream read and no DB write here.

This is a top-level module and it does NOT read the swap tables directly or reach into the swap host boundary; it
carries no key and opens no connection to any third party."""
import threading
import time

SWAP_ACTIVE_WINDOW_S = 1800   # 30 min: an address is swap-active when its newest stored swap change is this recent
REFRESH_MIN_S = 60            # at most one background address read per address per 60 s (the lowered ADDR_MIN_S floor for this case)
REFRESH_GLOBAL_PER_MIN = 10   # at most this many background reads per minute across all addresses, so minepoa load stays light

_lock = threading.Lock()
_last_refresh = {}            # addr -> unix seconds of the last claimed background refresh
_recent = []                  # unix seconds of the claimed refreshes in the last minute (global cap)


def _r15_on():
    try:
        from . import swapv2 as _V2
        return _V2.r15_mm_on()
    except Exception:
        return False


def _r16_on():
    try:
        from . import swapv2 as _V2
        return _V2.r16_fixes_on()
    except Exception:
        return False


def _r17_on():
    try:
        from . import swapv2 as _V2
        return _V2.r17_fixes_on()
    except Exception:
        return False


def _acc_effective_ts(acc_doc, acc_at):
    """WS37: the account document's own freshness time: the tail_ts it is as-of when present, else the read time. A
    'live' document carries no tail_ts, so the read time stands in. None when nothing is known. Pure."""
    if not isinstance(acc_doc, dict):
        return int(acc_at) if acc_at else None
    t = acc_doc.get("as_of_ts")
    if isinstance(t, int) and not isinstance(t, bool):
        return t
    return int(acc_at) if acc_at else None


def apply_r17_account(out, addr, acc_doc, acc_at, newest_change, now=None, nested=True, timed_out=False):
    """WS37 item 1 (P1, flag off: no-op, never called): fold the live account document's next_nonce, spendable and
    locked into the balance dict `out` and, crucially, never let a value behind a known fill read as fresh. `newest_change`
    is the address's newest stored swap change (store.addr_change_ts, now covering swap_node_fills and swap_events too).
    The account document's own freshness time is compared with that change, NOT the time POAScan re-read an old explorer
    copy, so a stale-but-recently-read copy is correctly marked. When the served value cannot be proven to reflect the
    fill (no account, the account is behind the change, the account itself is stale, or a bounded read timed out) set
    balance_stale True, hint balance_refresh 'pending', and demote any nested account from source 'live' to stale. Never
    invents a higher nonce (it only copies the account's own) and never double-counts (it marks stale rather than folding
    a fill amount). Returns True when it marked the value stale-for-fill. Never raises, never writes the database."""
    if not _r17_on() or not isinstance(out, dict):
        return False
    now = time.time() if now is None else now
    chg = int(newest_change or 0)
    valid = isinstance(acc_doc, dict) and not acc_doc.get("warming") and acc_doc.get("addr") in (None, addr) and acc_doc.get("balance") is not None
    if valid:
        for k in ("next_nonce", "spendable", "locked"):
            v = acc_doc.get(k)
            if v is not None:
                out[k] = v   # copy the account's own value; never invent a higher nonce
    acc_eff = _acc_effective_ts(acc_doc, acc_at) if valid else None
    behind = bool(timed_out)
    if chg > 0 and (acc_eff is None or acc_eff < chg):
        behind = True
    if valid and acc_doc.get("stale"):
        behind = True
    if behind:
        out["balance_stale"] = True
        out.setdefault("balance_refresh", "pending")
        acc = out.get("account")
        if nested and isinstance(acc, dict):
            acc = dict(acc)
            acc["stale"] = True
            if acc.get("source") == "live":
                acc["source"] = "account"   # a value behind a known fill is never nested source 'live'
            out["account"] = acc
    return behind


def refresh_if_stale(out, addr, now=None, refresh=None):
    """WS36 item 4 (flag off: no-op): schedule ONE bounded background balance read when the served balance is stale or
    missing, EVEN for an address outside the 30 min swap-active window (apply_swap_aware only refreshes swap-active
    addresses). Same bounded single-flight gate as the swap-aware refresh (at most one per address per 60 s and
    REFRESH_GLOBAL_PER_MIN across all addresses), off the request thread, through the existing on-demand budgets. Does
    not change the response body; it only marks balance_refresh 'pending' when it claims a refresh. Never raises, never
    writes the database. Returns True when it claimed a refresh."""
    if not _r16_on() or not isinstance(out, dict):
        return False
    stale_or_missing = out.get("balance") is None or bool(out.get("balance_stale"))
    if not stale_or_missing:
        return False
    now = time.time() if now is None else now
    if callable(refresh) and _claim_refresh(addr, now):
        out.setdefault("balance_refresh", "pending")
        try:
            threading.Thread(target=lambda: refresh(addr), name="r16-addr-refresh", daemon=True).start()
        except Exception:
            pass
        return True
    return False


def swap_active(addr, newest_change, now=None):
    """True when the address's newest stored swap change (newest_change, unix seconds, from swap.store.addr_change_ts) is
    inside the last 30 min. The address API uses this (under the flag) to send no-store and skip the micro cache, so a
    30 s edge or micro copy never adds lag to a balance about to move. Flag off: always False (byte-identical)."""
    if not _r15_on():
        return False
    now = time.time() if now is None else now
    chg = int(newest_change or 0)
    return chg > 0 and (now - chg) <= SWAP_ACTIVE_WINDOW_S


def _claim_refresh(addr, now):
    """Bounded single-flight gate for the background refresh: True (and records the claim) only when this address has not
    been refreshed in REFRESH_MIN_S and fewer than REFRESH_GLOBAL_PER_MIN claims were made in the last minute. Pure
    bookkeeping; the caller does the actual read off the request thread."""
    with _lock:
        last = _last_refresh.get(addr, 0)
        if now - last < REFRESH_MIN_S:
            return False
        while _recent and now - _recent[0] > 60:
            _recent.pop(0)
        if len(_recent) >= REFRESH_GLOBAL_PER_MIN:
            return False
        _last_refresh[addr] = now
        _recent.append(now)
        return True


def apply_swap_aware(out, addr, bb, newest_change, now=None, refresh=None):
    """Mark the balance dict `out` (same fields as /api/v1/address/<addr>'s balance) swap-aware. Flag off: no change. When
    the address is swap-active (newest_change recent) and its balance (out['balance_as_of'] / bb['as_of']) predates that
    change, set balance_stale True and balance_refresh 'pending', and start at most one bounded background refresh per
    address per 60 s (the caller supplies `refresh`, a callable taking the address, that runs OFF the request thread and
    through the existing on-demand budgets). Returns True when it marked the balance stale-for-swap. Never raises, never
    writes the database."""
    if not _r15_on() or not isinstance(out, dict):
        return False
    now = time.time() if now is None else now
    chg = int(newest_change or 0)
    if not (chg > 0 and (now - chg) <= SWAP_ACTIVE_WINDOW_S):
        return False
    as_of = out.get("balance_as_of")
    if as_of is None:
        as_of = (bb or {}).get("as_of") if isinstance(bb, dict) else None
    predates = (as_of is None) or (isinstance(as_of, (int, float)) and as_of < chg)
    if not predates:
        return False
    out["balance_stale"] = True
    out["balance_refresh"] = "pending"
    if callable(refresh) and _claim_refresh(addr, now):
        try:
            th = threading.Thread(target=lambda: refresh(addr), name="r15-addr-refresh", daemon=True)
            th.start()
        except Exception:
            pass
    return True
