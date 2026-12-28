"""Live account view from minepoa's keyless GET /api/account/<addr> (go.md, Dec 4 2026).

Used on Agent pages and the full /api/v1/address path when a live address read already ran. The API adds an account object; it does not replace existing balance fields.
Crawler views and the light address path never trigger a read. Cached about 90 s (the edge
copy is already at most ~90 s old). locked is still-vesting emission rewards, not swap escrow
(F53: the field can read 0 while POA is in swap escrow). Open-offer escrow is already excluded
from balance.
"""
import logging, threading, time
from . import indexer as I

log = logging.getLogger("poascan.accountlive")
# WS38 round-3 P1-2: surface (never swallow) durable-watermark persistence/restore failures. Counters the operator and
# the tests can read; also logged. The in-memory watermark still protects the live process when a durable write/read fails.
_WM_PERSIST_FAIL = [0]
_WM_RESTORE_FAIL = [0]

ACCOUNT_EP = "/api/account/:addr"
ACCOUNT_TTL = 90
ACCOUNT_STALE_S = 15 * 60
ADDR_RX = I.ADDR_ID
LOCKED_NOTE = ("Locked is vesting rewards, not swap escrow. Open-offer escrow is already excluded from balance. "
               "A locked value of 0 does not mean no escrow.")

_lock = threading.Lock()
_cache = {}   # addr -> (fresh_until, doc, read_at, err)
_inflight = {}
ACCOUNT_MAX = 4096

# WS37 item 9: a bounded pool for the background account refreshes, so a burst of distinct addresses can never spawn an
# unbounded number of threads. A refresh that cannot claim a worker is skipped (the caller serves the last-known value
# with timed_out True and a refresh hint), never queued. Only used on the WS37 bounded-read path.
REFRESH_MAX = 4
_refresh_sem = threading.BoundedSemaphore(REFRESH_MAX)

def _bg_load(a, ip, crawler):
    """WS37 item 9: run _load on a bounded background worker carrying the triggering request's client context (so
    indexer.fetch_ondemand keeps the per-client upstream budget instead of seeing ip=None), and release the thread's
    SQLite connection and the pool slot when done. Never raises."""
    try:
        try:
            if ip is not None:
                I.CLIENT.ip = ip
            I.CLIENT.crawler = bool(crawler)
        except Exception:
            pass
        _load(a)
    finally:
        try:
            from . import db as _db
            _db.release()
        except Exception:
            pass
        try:
            _refresh_sem.release()
        except ValueError:
            pass

# WS37 item 1: per-address generation counter. A fill bumps it (invalidate). A refresh captures the generation when it
# STARTS; if the generation advanced by the time it stores, the result cannot be proven to reflect the fill and is
# cached stale, so a refresh that began before a fill never stores its pre-fill document as fresh. Read and written only
# under POASCAN_WS37_R17_FIXES (invalidate is a no-op with the flag off), so with the flag off this map stays empty and
# _load is byte-identical to origin/main.
_gen = {}
# WS37 item 3: addresses that a fill just invalidated and that may take ONE post-fill account refresh bypassing the
# per-address ACCOUNT_MIN_S floor (the other upstream caps still apply). One-shot: _load pops it. Written only under the
# flag (invalidate is a no-op off), so off this set stays empty and _load is byte-identical.
_force_refresh = set()

# WS38 item 1 (P1): per-address balance watermark. (ts, pre_balance, pre_nonce, pending): ts is the newest time a
# balance-changing swap event (offer created, fill, cancel, refund, expiry refund) for the address was indexed or
# recorded, recorded from the event, NOT from swaps.updated; pre_balance/pre_nonce are the last PROVEN account reading
# kept from just before the change, so a later reading can be proven to have actually moved; pending (WS38 item 3) is how
# many balance changes have stacked on that baseline with no proven reading in between, so an intermediate reading that
# reflects only the first of several changes is never served fresh. Written only under POASCAN_WS38_R18_FIXES (invalidate
# records it), so with the flag off this map stays empty and the freshness rule is byte-identical to WS37.
_wm = {}
# WS38 item 2 (P1): the watermark is also persisted to a durable table so a restart or an eviction past ACCOUNT_MAX never
# loses freshness protection (the Round 18 NO-GO: an in-memory-only watermark let a pre-change balance read fresh again
# after a restart). The table is created lazily on the first persist, so with the flag off there is no schema change and
# this module is byte-identical to origin/main 816b8dd6.
_WM_TABLE = [False]

def _wm_ensure():
    """WS38 item 2 (flag on only): create the durable watermark table once. Additive and idempotent; never touched with
    the flag off. Returns True when the table is ready."""
    if _WM_TABLE[0]:
        return True
    try:
        from . import db as _db
        _db.write("CREATE TABLE IF NOT EXISTS swap_bal_wm(addr TEXT PRIMARY KEY, ts INTEGER NOT NULL, "
                  "pre_balance TEXT, pre_nonce INTEGER, pending INTEGER, updated INTEGER)")
        _WM_TABLE[0] = True
        return True
    except Exception:
        return False

def _wm_persist(a, ts, pre_bal, pre_nonce, pending, now):
    """WS38 item 2 (flag on only): persist the watermark durably. Monotonic: ts only moves forward (MAX), so a late or
    out-of-order write can never regress the recorded change time, and the pre-change baseline and pending count are kept
    from the newest change only. Never raises; a failed write just leaves the in-memory watermark (still correct until a
    restart)."""
    if not _wm_ensure():
        _WM_PERSIST_FAIL[0] += 1
        log.warning("WS38 watermark table not ready; persist skipped for %s", a)
        return False
    sql = ("INSERT INTO swap_bal_wm(addr, ts, pre_balance, pre_nonce, pending, updated) VALUES(?,?,?,?,?,?) "
           "ON CONFLICT(addr) DO UPDATE SET "
           "pre_balance=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pre_balance ELSE swap_bal_wm.pre_balance END, "
           "pre_nonce=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pre_nonce ELSE swap_bal_wm.pre_nonce END, "
           "pending=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pending ELSE swap_bal_wm.pending END, "
           "ts=MAX(swap_bal_wm.ts, excluded.ts), updated=excluded.updated")
    args = (a, int(ts), pre_bal, pre_nonce, int(pending), int(now))
    try:
        from . import db as _db
        ok = _db.write(sql, args)
        if ok is False:
            # WS38 round-3 P1-2: a request-path write refused by a held lock returns False. Retry once; the durable write
            # is monotonic (ts=MAX), so a retry can never regress it. On a second refusal, surface it (do not swallow):
            # the in-memory watermark keeps freshness protection for this process and the next change re-persists.
            ok = _db.write(sql, args)
            if ok is False:
                _WM_PERSIST_FAIL[0] += 1
                log.warning("WS38 watermark persist refused (write lock busy) for %s", a)
                return False
    except Exception:
        _WM_PERSIST_FAIL[0] += 1
        log.warning("WS38 watermark persist failed for %s", a, exc_info=True)
        return False
    return True

def _wm_restore(a):
    """WS38 item 2 (flag on only): load the durable watermark for an address into memory after a restart or an eviction,
    so freshness protection survives both. Returns the (ts, pre_balance, pre_nonce, pending) tuple, or None when nothing
    is persisted. Fail-safe: any error returns None (the selector then serves by the WS37 rule, never a crash)."""
    try:
        from . import db as _db
        if not _WM_TABLE[0]:
            try: _db.q1("SELECT 1 FROM swap_bal_wm LIMIT 1"); _WM_TABLE[0] = True   # the table may exist from a previous boot
            except Exception: return None   # no table yet: there is genuinely no watermark (not an error)
        r = _db.q1("SELECT ts, pre_balance, pre_nonce, pending FROM swap_bal_wm WHERE addr=?", (a,))
    except Exception:
        # WS38 round-3 P1-2: a read error on an existing table is surfaced (not swallowed). Returns None so the live
        # process serves by the WS37 rule rather than crashing; the in-memory watermark, when present, still applies.
        _WM_RESTORE_FAIL[0] += 1
        log.warning("WS38 watermark restore failed for %s", a, exc_info=True)
        return None
    if not r or r.get("ts") is None:
        return None
    hit = (int(r["ts"]), r.get("pre_balance"), r.get("pre_nonce"), int(r.get("pending") or 1))
    with _lock:
        cur = _wm.get(a)   # a concurrent invalidate may have written a fresher value between the miss and here: keep it
        if cur is None:
            _wm[a] = hit; cur = hit
    return cur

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

def watermark(a):
    """WS38 item 1 (flag off: always None, the map stays empty): the per-address balance watermark, or None when no
    balance-changing swap event has been recorded for the address. Returns dict(ts, pre_balance, pre_nonce). Used by the
    shared balance selector to prove a live account reading reflects the latest change (never by read time alone). Cheap
    in-memory read."""
    if not _ws38_on() or not (isinstance(a, str) and a):
        return None
    with _lock:
        hit = _wm.get(a)
    if not hit:
        hit = _wm_restore(a)   # WS38 item 2: an in-memory miss (restart or eviction) falls back to the durable table
    if not hit:
        return None
    return {"ts": hit[0], "pre_balance": hit[1], "pre_nonce": hit[2], "pending": (hit[3] if len(hit) > 3 else 1)}

def generation(a):
    """WS37: the current invalidation generation for one address (0 when never invalidated). Cheap in-memory read."""
    with _lock:
        return _gen.get(a, 0)

def invalidate(a, now=None):
    """WS37 item 1 (flag off: no-op): a fill touched this address, so the cached account document can no longer be served
    as fresh. Bump the generation and expire the cached entry (set fresh_until to now) while keeping the last-known
    document as a stale fallback, so the next read refreshes but a failed refresh still has a value to serve. Idempotent
    bookkeeping; no upstream read. WS38 (flag on only): also records the per-address balance watermark and persists it
    durably (one small additive write, outside the lock); with the flag off there is no DB write. Never raises."""
    if not _r17_on() or not (isinstance(a, str) and a):
        return
    now = time.time() if now is None else now
    _persist = None
    if _ws38_on() and a not in _wm:
        # WS38 round-3 P1-2: fault the durable watermark into memory before recording, so the first post-restart indexer
        # replay of a historical change stacks on the persisted baseline instead of overwriting it with an empty one
        # (which would regress the watermark below its persisted value). Only on an in-memory miss, so steady state adds
        # no DB read. Best-effort; a miss or a surfaced read error leaves it absent (treated as a fresh change, as today).
        try:
            _wm_restore(a)
        except Exception:
            pass
    with _lock:
        _gen[a] = _gen.get(a, 0) + 1
        _force_refresh.add(a)   # WS37 item 3: the next read may bypass ACCOUNT_MIN_S once (post-fill refresh)
        if len(_force_refresh) > ACCOUNT_MAX:
            _force_refresh.clear()
        hit = _cache.get(a)
        if _ws38_on():
            # WS38 item 1 (flag off: skipped, _wm stays empty): record the per-address balance watermark from this event.
            # Keep the last PROVEN pre-change reading: capture it from the cached document only while that document is a
            # non-stale, usable copy (a reading from BEFORE this change); otherwise keep the pre-change reading already
            # stored, so a chain of invalidations before any refresh never overwrites the pre-change value with a stale
            # one. ts is this record time (NOT swaps.updated), and monotonic (never moves backward). WS38 item 3: pending
            # counts how many changes have stacked on the baseline with no proven reading in between.
            prev = _wm.get(a)
            cdoc = hit[1] if hit is not None else None
            cdoc_at = hit[2] if hit is not None else None
            usable = isinstance(cdoc, dict) and not cdoc.get("warming") and not cdoc.get("stale") and cdoc.get("balance") is not None
            # WS38 round-3 P1-3: reset the pending count and rebase on the cached reading ONLY when that reading is PROVEN
            # to reflect the prior watermark. A non-stale copy is not necessarily proven (a live doc carries no checkpoint
            # and may reflect only an earlier change), so an unproven reading must NOT reset pending and let an
            # intermediate balance read fresh. With no prior change (prev is None) any usable cached reading is a valid
            # pre-change baseline.
            proven = False
            if usable:
                if prev is None:
                    proven = True
                else:
                    try:
                        from . import swapbalance as _SB
                        proven = _SB._balance_proven_fresh(cdoc, cdoc_at, {"ts": prev[0], "pre_balance": prev[1],
                                                            "pre_nonce": prev[2], "pending": (prev[3] if len(prev) > 3 else 1)})
                    except Exception:
                        proven = False
            if proven:
                pre_bal, pre_nonce = cdoc.get("balance"), cdoc.get("next_nonce")
                pending = 1   # WS38 item 3: a PROVEN cached reading is this change's baseline, so exactly one change is pending on it
            elif prev is not None:
                pre_bal, pre_nonce = prev[1], prev[2]
                pending = (prev[3] if len(prev) > 3 else 1) + 1   # WS38 item 3: another change stacked on the same baseline before any proven reading
            else:
                pre_bal, pre_nonce = None, None
                pending = 1
            ts = max(int(now), int(prev[0]) if prev else 0)   # WS38 item 3: monotonic record time
            _wm[a] = (ts, pre_bal, pre_nonce, pending)
            if len(_wm) > ACCOUNT_MAX:
                for k in sorted(_wm, key=lambda k: _wm[k][0])[:len(_wm) - ACCOUNT_MAX]:
                    _wm.pop(k, None)
            _persist = (a, ts, pre_bal, pre_nonce, pending, int(now))   # WS38 item 2: persisted below, outside the lock
        if hit is not None:
            doc = hit[1]
            if isinstance(doc, dict) and not doc.get("stale"):
                doc = dict(doc, stale=True)   # mark the retained document stale in the meantime (item 3)
            _cache[a] = (now, doc, hit[2], hit[3])   # expire freshness; keep the (now stale) doc/read_at as a fallback
    if _persist is not None:
        _wm_persist(*_persist)   # WS38 item 2 (flag on only): durable so a restart or an eviction keeps freshness protection


def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse(d, addr=None):
    """Normalize an /api/account body. None when it is not a usable object."""
    if not isinstance(d, dict):
        return None
    a = d["addr"] if isinstance(d.get("addr"), str) and d["addr"] else addr
    source = d["source"] if isinstance(d.get("source"), str) and d["source"] else ("live" if d.get("as_of") == "live" else None)
    stale = d.get("stale") is True or source == "edge-stale"
    warming = d.get("warming") is True
    raw_as = d.get("as_of")
    if isinstance(raw_as, dict):
        as_of = {"height": _int(raw_as.get("height")), "tail_ts": _int(raw_as.get("tail_ts")),
                 "push_seq": _int(raw_as.get("push_seq")), "live": False}
        as_of_ts = as_of["tail_ts"]
    elif raw_as == "live":
        as_of = {"height": None, "tail_ts": None, "push_seq": None, "live": True}
        as_of_ts = None
    else:
        as_of, as_of_ts = None, None
    raw_nonce = d.get("next_nonce")
    next_nonce = None if stale and raw_nonce is None else _int(raw_nonce)
    return {
        "addr": a,
        "balance": (None if d.get("balance") is None else (d["balance"] if isinstance(d.get("balance"), str) else (f"{float(d['balance']):.6f}" if _num(d.get("balance")) is not None else None))),
        "balance_n": _num(d.get("balance")),
        "spendable": _num(d.get("spendable")),
        "locked": _num(d.get("locked")),
        "next_nonce": next_nonce,
        "epoch": _int(d.get("epoch")),
        "as_of": as_of,
        "as_of_ts": as_of_ts,
        "source": source or "account",
        "stale": stale,
        "warming": warming,
        "locked_is_vesting": True,
        "locked_is_not_escrow": True,
        "note": LOCKED_NOTE,
    }


def _sweep(now):
    for k in [k for k, v in _cache.items() if now - v[2] >= ACCOUNT_STALE_S]:
        _cache.pop(k, None)
    while len(_cache) > ACCOUNT_MAX:
        oldest = min(_cache.items(), key=lambda kv: kv[1][2])[0]
        _cache.pop(oldest, None)


def _load(a):
    gen0 = generation(a)   # WS37: the generation when this read starts; a fill during the read advances it (flag off: always 0)
    forced = False
    if _r17_on():
        with _lock:
            forced = a in _force_refresh
            if forced:
                _force_refresh.discard(a)   # one-shot post-fill refresh (item 3)
    try:
        # WS37 item 3: a post-fill refresh bypasses the ACCOUNT_MIN_S per-address floor ONCE (addr_min_s=0), within the
        # existing per-client, endpoint and global on-demand budgets. Every other read keeps the ACCOUNT_MIN_S floor.
        raw = I.fetch_ondemand(f"/api/account/{a}", ACCOUNT_EP, a, **({"addr_min_s": 0} if forced else {}))
        doc = parse(raw, a)
        err = None if doc else "empty account view"
        with _lock:
            now = time.time()
            if not _r17_on():
                _cache[a] = (now + ACCOUNT_TTL, doc, now, err)   # byte-identical to origin/main when the flag is off
                _sweep(now)
                return doc, err, now
            usable = isinstance(doc, dict) and not doc.get("warming")
            prev = _cache.get(a)
            if usable and _gen.get(a, 0) != gen0:
                # WS37 item 1/6: a fill landed while this read was in flight; it cannot be proven to reflect the fill, so
                # cache it STALE and expire its freshness NOW (fresh_until = now) so the next read refreshes instead of
                # serving this copy fresh for the full TTL. Return the stale-marked copy, not the original doc.
                sdoc = dict(doc, stale=True)
                _cache[a] = (now, sdoc, now, err)
                _sweep(now)
                return sdoc, err, now
            if usable:
                _cache[a] = (now + ACCOUNT_TTL, doc, now, err)
                _sweep(now)
                return doc, err, now
            # WS37 item 6: a warming or failed read must NOT overwrite the last good document with a warming/None copy.
            # Keep the last good document as a stale fallback (freshness expired so the next read refreshes), and return
            # it to the caller rather than None/warming.
            if prev is not None and prev[1] is not None and not prev[1].get("warming"):
                _cache[a] = (now, dict(prev[1], stale=True), prev[2], err)
                _sweep(now)
                return prev[1], err, prev[2]
            # WS37 item 6 nit: no prior good copy to keep. Store what we have (a warming dict or None) but EXPIRE its
            # freshness NOW (fresh_until = now) and stale-mark the dict, so a warming/empty copy is never served fresh for
            # the full TTL and never blocks the next read's refresh.
            sdoc = dict(doc, stale=True) if isinstance(doc, dict) else doc
            _cache[a] = (now, sdoc, now, err)
            _sweep(now)
            return sdoc, err, now
    except Exception as e:
        return None, str(e), None
    finally:
        with _lock:
            ev = _inflight.pop(a, None)
        if ev:
            ev.set()


def account_read(a, force=False):
    """(doc, error, read_at) for one poa1 address. A crawler never triggers a read. Cached ACCOUNT_TTL s.
    A copy older than ACCOUNT_STALE_S is dropped. Missing or failed reads return (None, err, at)."""
    a = (a or "").strip()
    if not ADDR_RX.match(a):
        return None, "not a poa1 address", None
    if I.crawler() and not force:
        return None, None, None
    now = time.time()
    with _lock:
        hit = _cache.get(a)
        if hit and now - hit[2] >= ACCOUNT_STALE_S:
            _cache.pop(a, None)
            hit = None
        ev = _inflight.get(a)
        if hit and now < hit[0] and not force:
            return hit[1], hit[3], hit[2]
        mine = ev is None
        if mine:
            ev = _inflight[a] = threading.Event()
    if hit and not force:
        return hit[1], hit[3], hit[2]
    if not mine:
        ev.wait(I.VISITOR_WAIT)
        with _lock:
            hit2 = _cache.get(a)
        if hit2:
            return hit2[1], hit2[3], hit2[2]
        return (hit[1] if hit else None), "upstream fetch failed", (hit[2] if hit else None)
    doc, err, at = _load(a)
    if err and hit:
        return hit[1], err, hit[2]
    return doc, err, at if at else now


def account_read_bounded(a, timeout_s=3.0, force=False):
    """WS37 item 2 (P1): a bounded, single-flight account read for the quote and address routes. Returns
    (doc, err, read_at, timed_out). Starts or joins ONE background /api/account refresh (so concurrent callers share it)
    and waits at most timeout_s for it. On a fresh cached hit it returns at once (timed_out False). On timeout it returns
    the last-known cached document (or None) with timed_out True while the refresh keeps running off the request thread,
    so a hung upstream never blocks the caller past timeout_s. A crawler never triggers a read. Never raises. Only
    reached under the WS37 flag; callers gate it, so with the flag off no bounded read runs and behaviour is unchanged."""
    a = (a or "").strip()
    if not ADDR_RX.match(a):
        return None, "not a poa1 address", None, False
    if I.crawler() and not force:
        return None, None, None, False
    now = time.time()
    with _lock:
        hit = _cache.get(a)
        if hit and now - hit[2] >= ACCOUNT_STALE_S:
            _cache.pop(a, None)
            hit = None
        if hit and now < hit[0] and not force:
            return hit[1], hit[3], hit[2], False
        ev = _inflight.get(a)
        mine = ev is None
        if mine:
            ev = _inflight[a] = threading.Event()
    if mine:
        ip = getattr(I.CLIENT, "ip", None)        # WS37 item 9: carry the request's client context onto the worker
        crawler = bool(getattr(I.CLIENT, "crawler", False))
        if _refresh_sem.acquire(blocking=False):
            try:
                threading.Thread(target=_bg_load, args=(a, ip, crawler), name="r17-account-bounded", daemon=True).start()
            except Exception:
                try: _refresh_sem.release()
                except ValueError: pass
                with _lock:
                    ev2 = _inflight.pop(a, None)
                if ev2:
                    ev2.set()
                return (hit[1] if hit else None), "refresh start failed", (hit[2] if hit else None), True
        else:
            # WS37 item 9: the bounded refresh pool is saturated; do not spawn another thread. Release the single-flight
            # claim and serve the last-known value with timed_out True so the balance selector marks it stale + pending.
            with _lock:
                ev2 = _inflight.pop(a, None)
            if ev2:
                ev2.set()
            return (hit[1] if hit else None), None, (hit[2] if hit else None), True
    try:
        fired = ev.wait(max(0.0, float(timeout_s)))
    except Exception:
        fired = False
    with _lock:
        cur = _cache.get(a)
    if fired and cur is not None and (hit is None or cur is not hit):
        return cur[1], cur[3], cur[2], False
    return (hit[1] if hit else (cur[1] if cur else None)), None, (hit[2] if hit else (cur[2] if cur else None)), True


def cached_copy(a):
    """WS36 item 4: (doc, read_at) from the in-memory account cache for this address if present and not past
    ACCOUNT_STALE_S, else (None, None). NO upstream read and NO DB write: the balance selector reads the cached account
    document on the request path (quote, light and full address) without triggering an /api/account read."""
    a = (a or "").strip()
    now = time.time()
    with _lock:
        hit = _cache.get(a)
    if hit and hit[1] is not None and now - hit[2] < ACCOUNT_STALE_S:
        return hit[1], hit[2]
    return None, None


def choose_balance(a, acc, acc_at, exp_balance, exp_cp, exp_ts, exp_segment, seg_current, now=None):
    """WS36 item 4 (pure, flag-independent): choose the newest valid balance between the explorer-derived copy (exp_*,
    from views.address_balance) and a cached /api/account document (acc, parsed by parse(); read at acc_at). The account
    endpoint serves the CURRENT segment's live state and already excludes open-offer escrow. Returns
    dict(use, balance, as_of, checkpoint, stale, source); use is True only when the account copy should replace the
    explorer one. Rules:
      - Ignore the account when it is missing, warming, or for a different address (mismatched doc).
      - Preserve a real zero: an account balance of "0.000000" is a valid value, not missing.
      - When the explorer copy is for an earlier segment (exp_segment set and not the current one) the current-segment
        account wins whenever it carries a balance.
      - When both are current, prefer the higher checkpoint height when both have one, else the newer source timestamp.
        A tie keeps the explorer copy (use False).
    Never raises."""
    out = dict(use=False, balance=None, as_of=None, checkpoint=None, stale=False, source=None)
    if not isinstance(acc, dict) or acc.get("warming"):
        return out
    acc_addr = acc.get("addr")
    if a and acc_addr and acc_addr != a:   # a document for a different address never stands in
        return out
    acc_bal = acc.get("balance")
    if acc_bal is None:   # a real "0.000000" is kept; only a truly absent balance is ignored
        return out
    as_of = acc.get("as_of") if isinstance(acc.get("as_of"), dict) else None
    acc_cp = as_of.get("height") if as_of else None
    acc_cp = acc_cp if isinstance(acc_cp, int) and not isinstance(acc_cp, bool) else None
    acc_ts = acc.get("as_of_ts")
    acc_as_of = acc_ts if isinstance(acc_ts, int) and not isinstance(acc_ts, bool) else (int(acc_at) if acc_at else None)
    chosen = dict(use=True, balance=acc_bal, as_of=acc_as_of, checkpoint=acc_cp, stale=bool(acc.get("stale")), source="account")
    if exp_segment not in (None, seg_current):
        return chosen   # the explorer copy is an earlier segment's final checkpoint; the current-segment account is newer
    if exp_balance is None:
        return chosen
    if acc_cp is not None and isinstance(exp_cp, int) and not isinstance(exp_cp, bool):
        return chosen if acc_cp > exp_cp else out
    return chosen if (acc_as_of or 0) > (exp_ts or 0) else out


def merge_display(balance, spendable, locked, account):
    """Pick display balance/spendable/locked from a live account view plus vest-derived spendable/locked.

    Prefer a fresh account balance (it already excludes open-offer escrow). Prefer account spendable/locked
    when they look consistent. If account.locked is 0 and vest locked is greater, keep the vest split
    (F53: locked can read 0 while POA is in escrow; a 0 must not wipe a real vesting amount).
    Never treats locked as escrow. Returns dict(balance, spendable, locked, used_account, used_account_split, note).
    """
    note = None
    used = False
    used_split = False
    bal, sp, lk = balance, spendable, locked
    if not account or account.get("stale") or account.get("warming"):
        return dict(balance=bal, spendable=sp, locked=lk, used_account=False, used_account_split=False, note=None)
    if account.get("balance") is not None:
        bal = account["balance"]
        used = True
    acc_sp, acc_lk = account.get("spendable"), account.get("locked")
    vest_lk = 0 if locked is None else locked
    if acc_lk is not None and acc_sp is not None:
        if acc_lk == 0 and vest_lk > 0.01:
            # keep vest split; still use live balance when present
            note = LOCKED_NOTE
        else:
            sp, lk = acc_sp, acc_lk
            used_split = True
            note = LOCKED_NOTE
    elif used:
        note = LOCKED_NOTE
    return dict(balance=bal, spendable=sp, locked=lk, used_account=used, used_account_split=used_split, note=note)
