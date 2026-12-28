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


def _ws38_on():
    try:
        from . import swapv2 as _V2
        return _V2.ws38_r18_fixes_on()
    except Exception:
        return False


def _balance_proven_fresh(acc_doc, acc_at, wm):
    """WS38 item 1 (P1): True only when the account document is PROVEN to reflect the latest balance change. NEVER uses
    the read time alone (the Round 18 NO-GO bug: a 'live' read carrying the pre-trade balance was dated by when POAScan
    read it and so read fresh). `wm` is accountlive.watermark(addr) (None when no change is known). Proof is one of:
      (a) the document's own checkpoint time (its tail_ts / as_of_ts) is at or after the recorded change; or
      (b) the read happened strictly after the watermark AND the document's balance or next_nonce differs from the
          pre-change reading kept at invalidation (so the value actually moved); or
      (c) there is no balance-changing event for the address (wm is None).
    Otherwise the value cannot be proven post-change and must not read fresh. Pure; never raises."""
    if not wm or not wm.get("ts"):
        return True   # (c) no balance-changing event recorded for this address
    t = acc_doc.get("as_of_ts") if isinstance(acc_doc, dict) else None
    if isinstance(t, int) and not isinstance(t, bool) and t >= int(wm["ts"]):
        return True   # (a) a checkpointed document at or after the change
    read_at = int(acc_at) if acc_at else 0
    if read_at <= int(wm["ts"]):
        return False   # a reading at or before the change can never prove it by value alone
    _p = wm.get("pending")
    pending = int(_p) if isinstance(_p, int) and not isinstance(_p, bool) else 1
    _sg = wm.get("signed")
    signed = int(_sg) if isinstance(_sg, int) and not isinstance(_sg, bool) else pending   # default: all signer (pre-round-4 / absent)
    pre_bal, pre_nonce = wm.get("pre_balance"), wm.get("pre_nonce")
    cur_bal = acc_doc.get("balance") if isinstance(acc_doc, dict) else None
    cur_nonce = acc_doc.get("next_nonce") if isinstance(acc_doc, dict) else None
    if pending <= 0:
        # WS38 round-4 P1-3: a SETTLED baseline (rebased after a proven reading). Fresh only when the reading is at or
        # ahead of it, never an older laggy copy (behind on nonce, or the same nonce with a different edge balance).
        if cur_nonce is not None and pre_nonce is not None:
            try:
                if int(cur_nonce) < int(pre_nonce):
                    return False
                if int(cur_nonce) == int(pre_nonce) and cur_bal is not None and pre_bal is not None and cur_bal != pre_bal:
                    return False
            except (TypeError, ValueError):
                pass
        return True
    # (b) a nonce advance proves a reading is caught up on the changes THIS address signed. WS38 round-4 P1-3: only the
    # signer changes advance this address's nonce, so match the advance against `signed`, not the full `pending` (a
    # maker-create-then-taker-fill advances the maker's nonce once but has two pending changes, so requiring >= pending
    # left the maker stale forever). For the non-signer changes the nonce carries no signal, so the balance must also
    # have moved from the pre-change reading. When every pending change was signed (signed >= pending, the pre-round-4
    # all-signer case) this reduces to the original cumulative-nonce rule.
    signed = max(0, min(signed, pending))
    nonsigned = pending - signed
    # WS38 round-5 P1-3 / round-6: a non-signer change (a taker's fill on the maker, an automatic refund) does not advance
    # this address's nonce, so the nonce can prove only the signer changes. When a non-signer change is STACKED with an
    # earlier signer change (pending > 1), a live reading reflecting ONLY the signer change (the maker's own create) also
    # advanced the nonce once AND also "moved from pre_bal", so neither the nonce nor "balance moved" can tell it from a
    # reading that also reflects the non-signer change (the round-6 hole: a create-only intermediate was served fresh on
    # every real path, because no indexer caller records exp_balance). In that ambiguous case a reading proves fresh ONLY
    # by the exact expected settled balance (exp_balance, when a caller recorded it) or by a checkpointed document at/after
    # the change (condition (a), handled above); "balance moved from pre" alone must NOT prove it. A single pending change
    # (pending == 1, below) or an all-signer set keeps the round-4 "balance moved from pre" proof, byte-identical.
    ambiguous = nonsigned > 0 and pending > 1
    exp = wm.get("exp_balance") if ambiguous else None
    if ambiguous:
        val_ok = _bal_eq(cur_bal, exp) if exp is not None else False
    else:
        val_ok = pre_bal is not None and cur_bal is not None and cur_bal != pre_bal
    if pre_nonce is not None and cur_nonce is not None:
        try:
            d = int(cur_nonce) - int(pre_nonce)
        except (TypeError, ValueError):
            d = None
        if d is not None:
            if nonsigned <= 0:
                if (pending <= 1 and d != 0) or (pending > 1 and d >= pending):
                    return True
            else:
                nonce_ok = (d >= signed) if signed > 0 else True
                if nonce_ok and val_ok:
                    return True
    # a single pending change with the balance moved proves a caught-up reading (one change only): a moved intermediate
    # reading may reflect only the first of several stacked changes, so it never proves a pending > 1 baseline.
    if pending == 1 and val_ok:
        return True   # (b) balance moved versus the pre-change reading (one change pending)
    return False


def _bal_eq(a, b):
    """WS38 round-5 P1-3: True when two balance values are equal to 6 decimal places (string or number). A balance string
    the account endpoint formats to 6 dp compares exactly; this also tolerates a different numeric form. Pure."""
    if a is None or b is None:
        return False
    if a == b:
        return True
    try:
        return round(float(a), 6) == round(float(b), 6)
    except (TypeError, ValueError):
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
    """WS37 item 1 (P1, flag off: no-op, never called): the ONE shared balance selector. It prefers the live minepoa
    /api/account/<addr> reading for ALL FOUR fields together (balance, next_nonce, spendable, locked) and judges freshness
    by the balance actually SERVED, so a value behind a known fill never reads fresh and the served balance can never be
    the stale explorer copy while nonce/spendable come from the account (the Round 17 NO-GO bug).

    `newest_change` is the address's newest stored swap change (store.addr_change_ts, covering swaps, swap_node_fills and
    swap_events). The account's own freshness time (its tail_ts when present, else when it was read) is compared with that
    change, NOT the time POAScan re-read an old explorer copy. When the live account is valid, not stale, not behind the
    change and the bounded read did not time out, it is served for all four fields (the account endpoint serves the
    current-segment live state and already excludes open-offer escrow), fresh. Otherwise the explorer/agent copy already
    in `out` stands, but it is marked balance_stale with balance_refresh 'pending' whenever it is behind the change OR a
    newer account read exists than it could not be served as fresh, and any nested account is demoted from source 'live'.
    Never invents a higher nonce (only copies the account's own) and never double-counts (marks stale, never folds a fill
    amount). Returns True when it marked the served value stale-for-fill. Never raises, never writes the database."""
    if not _r17_on() or not isinstance(out, dict):
        return False
    now = time.time() if now is None else now
    chg = int(newest_change or 0)
    ws38 = _ws38_on()
    wm = None
    gen0 = None
    if ws38:
        # WS38 item 1 (P1, flag off: skipped, WS37 behaviour below is byte-identical): the per-address balance watermark
        # replaces read-time proof. It is kept in memory from the balance-changing event itself (not swaps.updated).
        try:
            from . import accountlive as _AL
            wm = _AL.watermark(addr)
            gen0 = _AL.generation(addr)   # WS38 round-4 P1-3: capture the generation so a proven reading only clears the watermark it proved
        except Exception:
            wm = None
    valid = isinstance(acc_doc, dict) and not acc_doc.get("warming") and acc_doc.get("addr") in (None, addr) and acc_doc.get("balance") is not None
    acc_eff = _acc_effective_ts(acc_doc, acc_at) if valid else None
    acc_stale = bool(valid and acc_doc.get("stale"))
    acc_behind_fill = bool(chg > 0 and (acc_eff is None or acc_eff < chg))
    if valid:
        for k in ("next_nonce", "spendable", "locked"):
            v = acc_doc.get(k)
            if v is not None:
                out[k] = v   # copy the account's own value; never invent a higher nonce
    if ws38:
        # WS38 item 1 (P1): a live account document may be served fresh ONLY when it is PROVEN to reflect the latest
        # change (never by read time alone). Until a proven post-change reading exists, never return balance_stale False.
        account_fresh = valid and not acc_stale and not timed_out and _balance_proven_fresh(acc_doc, acc_at, wm)
    else:
        account_fresh = valid and not acc_stale and not acc_behind_fill and not timed_out
    if account_fresh:
        # the live account is the one fresh source: serve its balance (and so freshness is judged by the SERVED value),
        # never leaving the stale explorer balance next to a fresher nonce/spendable.
        out["balance"] = acc_doc.get("balance")
        out["balance_as_of"] = acc_eff
        out["balance_source"] = acc_doc.get("source") or "account"
        out["balance_stale"] = False
        acc = out.get("account")
        if nested and isinstance(acc, dict):
            acc = dict(acc); acc["stale"] = False
            out["account"] = acc
        if ws38 and wm and wm.get("ts"):
            # WS38 round-4 P1-3: the reading was PROVEN fresh, so clear/rebase the watermark to a settled baseline (it no
            # longer forces re-proof and the durable row stops lingering with an inflated pending). Generation-guarded.
            try:
                from . import accountlive as _AL
                _AL.mark_proven(addr, acc_doc.get("balance"), acc_doc.get("next_nonce"), now=now, gen0=gen0)
            except Exception:
                pass
        return False
    # Fall back to the explorer/agent copy already in `out`. The explorer can re-read a STALE value with a fresh
    # timestamp (it lags a fill), so its own as-of time never proves it reflects the fill. The ONLY proof of a post-fill
    # balance is a verified fresh account read (the account_fresh branch above). Therefore, whenever a fill is known
    # (chg > 0) and we are not serving a verified fresh account, the served value cannot be proven fresh: mark it stale.
    # A timed-out bounded read is stale even without a known change. (This is the Round 17 NO-GO fix.)
    if ws38:
        # WS38 item 1: whenever a balance watermark exists and we are not serving a PROVEN-fresh account, the served
        # value cannot be proven post-change: mark it stale (the Round 18 NO-GO fix). A timed-out bounded read is stale
        # even with no known change.
        behind = bool(timed_out) or bool(wm and wm.get("ts"))
    else:
        behind = bool(timed_out) or chg > 0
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
