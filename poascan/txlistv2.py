"""Tx list resilience under "origin busy" (proposal workstream 7, POASCAN_TXLIST_V2, off by default).

Pure, read-only building blocks for the Tx list feed when minepoa sheds the list reads: a single-flight gate so the
fast and slow loops never read /api/explorer/txs (or its /api/txs fallback) at the same time or storm it on recovery,
the two additive /api/health fields the spec adds to the Tx list row (behind_s and next_try_at), and the decision of
whether the fast index may fill the list (it may only while workstream 2 says the index is not frozen).

Nothing here reads the database, calls minepoa or touches the public surface: it is wired into live_list() /
_explorer_read() and the Tx list health row behind POASCAN_TXLIST_V2 in later commits on this branch. Because the module
is not yet wired, the 146 OpenAPI paths and 63 MCP tools are unchanged whether the flag is off or on.

The honest-outage rule is unchanged and lives in the health headline, not here: when minepoa's tx list is down the Tx
list feed stays core not OK and /api/health answers 503. These helpers only decide when to read and what two extra
fields to show; they never mark a stale feed OK.
"""
import os
import time


def txlist_v2_on():
    """POASCAN_TXLIST_V2 on. Off by default keeps live_list() and the Tx list health row byte-identical and adds no
    behind_s or next_try_at field.

    Spec rule 3: a flag is on only for the exact strings "1" or "true" (no strip, no case fold), so "disabled",
    "flase", "True ", "2", "on" and every other value read off."""
    return os.environ.get("POASCAN_TXLIST_V2", "0") in ("1", "true")


def _env_i(k, d, lo, hi):
    """A clamped int env value, or the default when unset or unparseable (same shape as indexer._ei)."""
    try:
        v = int(os.environ.get(k, d))
    except (TypeError, ValueError):
        v = d
    return max(lo, min(hi, v))


# Least time between two Tx list reads from the same loop, so a recovery does not storm minepoa (spec: at most one read
# per 30 s per loop). Clamped so a misconfiguration cannot drop it below 5 s or raise it past 10 minutes.
MIN_READ_GAP_S = _env_i("POASCAN_TXLIST_MIN_GAP_S", 30, 5, 600)


def _num(v):
    """A finite real number, else None (a bool is not a number; it reads as absent so a gate never treats True as 1)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and v != v:   # NaN
        return None
    return v


def may_read(loop, now, last_read, inflight, min_gap_s=None):
    """True when `loop` may send a Tx list read now, under single flight across loops plus a per-loop minimum gap.

    inflight is True while any loop holds the one in-flight read (single flight: a second loop stands down rather than
    double up on the same shed upstream). last_read is a {loop: ts} map of each loop's last send (0 or missing means
    never); this loop may read only when its own last send is at least min_gap_s ago (default MIN_READ_GAP_S), so a
    recovery after an outage reads once, not in a storm. A non-numeric now or last-read value reads as 0 (eligible on
    the gap, never blocked by garbage). Pure: the caller holds the lock and is the one that sets inflight and updates
    last_read; this only decides."""
    if inflight:
        return False
    gap = MIN_READ_GAP_S if min_gap_s is None else min_gap_s
    now = _num(now) or 0
    prev = _num((last_read or {}).get(loop)) or 0
    return (now - prev) >= gap


def behind_s(newest_tx_ts, now=None):
    """The additive Tx list field: now minus the newest stored tx ts, as a non-negative int, or None when there is no
    stored tx. Never negative: a newest tx in the future (clock skew) reads 0, so the field cannot imply the list is
    ahead of real time."""
    t = _num(newest_tx_ts)
    if t is None:
        return None
    now = _num(now)
    now = int(now) if now is not None else int(time.time())
    return max(0, now - int(t))


def next_try_at(explorer_next_at=None, txs_next_at=None, hold_until=None, now=None):
    """The additive Tx list field: the soonest a Tx list read may be sent again, as an epoch int, or None when a read
    may go now.

    The list reads /api/explorer/txs first and /api/txs as the fallback, so it is free as soon as EITHER path's backoff
    (fetch_log.next_at) clears; the earliest of the two that is still in the future is the path gate (None when a path
    is free now). A host-wide 429 hold gates both paths on top of that. The next try is the later of the path gate and
    the hold: both must clear. None when no path is backing off and no hold is active. A value at or before now, or a
    non-numeric one, is treated as not pending."""
    now = _num(now)
    now = int(now) if now is not None else int(time.time())
    future = [int(t) for t in (_num(explorer_next_at), _num(txs_next_at)) if t is not None and int(t) > now]
    path_gate = min(future) if future else None
    h = _num(hold_until)
    hold = int(h) if (h is not None and int(h) > now) else None
    if path_gate is None:
        return hold   # a path is free now; only the host-wide hold (if any) gates
    return max(path_gate, hold) if hold is not None else path_gate


def fast_index_may_fill(frozen):
    """Whether the fast index may fill the Tx list: only while workstream 2 says the index is not frozen. `frozen` is
    the first element of fastindex._frozen(...) (True when the index stopped syncing). True means the fast index may be
    read to fill the list; False means fall back to minepoa only. A frozen index cannot have anything newer, so reading
    it to fill the list only spends budget and adds timeouts (the WS2 finding)."""
    return not bool(frozen)


def health_extra(newest_tx_ts, explorer_next_at=None, txs_next_at=None, hold_until=None, now=None):
    """The two additive fields merged into the Tx list health row when POASCAN_TXLIST_V2 is on:
    {"behind_s": ..., "next_try_at": ...}. behind_s is now minus the newest stored tx (None with no tx); next_try_at is
    the soonest a read may go (None when ready now). The caller merges this only with the flag on, so the row is
    byte-identical with the flag off. Pure: no database, no upstream read."""
    now = _num(now)
    now = int(now) if now is not None else int(time.time())
    return dict(behind_s=behind_s(newest_tx_ts, now),
                next_try_at=next_try_at(explorer_next_at, txs_next_at, hold_until, now))
