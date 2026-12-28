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
# WS38 round-5 P1-3: the expected address balance AFTER the newest pending change, when a caller can supply it (the
# "expected balance effect" of a non-signer change). The maker's nonce does not advance on a taker's fill, so a live
# reading reflecting ONLY the maker's own create cannot be told from one reflecting create+fill by nonce or by
# "balance moved" alone; recording the expected settled balance lets the selector prove the TRUE post-change live
# reading fresh at once (an exact match), rather than waiting for a checkpointed reading. WS38 round-6: this is a
# fast-path OPTIMISATION, not the security gate. The security-relevant expectation -- that a non-signer change is
# STACKED and so a create-only intermediate must NOT prove fresh by "balance moved" alone -- lives in the durable
# pending/signed columns (persisted since round-4), so it survives a restart on its own; losing _wm_exp on a restart
# only delays the TRUE reading's live recovery to the next checkpointed read (condition (a)), which is the fail-safe
# direction (an intermediate is never served fresh). In-memory only; written only under the flag (invalidate records it
# when balance_after is given, which today is only the round-5 test), so with the flag off this map stays empty.
_wm_exp = {}
# WS38 round-5 P1-2: addresses whose in-memory watermark was written while the durable table was UNREADABLE (an empty
# baseline, pre_balance=None). watermark() reloads the durable row for these once a read succeeds, so a real persisted
# baseline replaces the empty one after the DB recovers (the round-4 regression: the empty baseline stuck until a
# restart). Written only under the flag.
_wm_reload = set()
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
                  "pre_balance TEXT, pre_nonce INTEGER, pending INTEGER, signed INTEGER, exp_balance TEXT, updated INTEGER)")
        try: _db.write("ALTER TABLE swap_bal_wm ADD COLUMN signed INTEGER")   # WS38 round-4 P1-3: additive, idempotent; a table created by round-3 lacks this column
        except Exception: pass
        try: _db.write("ALTER TABLE swap_bal_wm ADD COLUMN exp_balance TEXT")   # WS38 round-7 P1-3: additive, idempotent; persists the expected settled balance so the non-signer gate survives a restart
        except Exception: pass
        _WM_TABLE[0] = True
        return True
    except Exception:
        return False

def _wm_persist(a, ts, pre_bal, pre_nonce, pending, now, signed=None, exp=None):
    """WS38 item 2 (flag on only): persist the watermark durably. Monotonic: ts only moves forward (MAX), so a late or
    out-of-order write can never regress the recorded change time, and the pre-change baseline, pending and signed counts
    are kept from the newest change only. `signed` (WS38 round-4 P1-3) is how many of the pending changes THIS address
    signed (nonce-advancing); None means unknown and is treated as all-signer by the selector (the pre-round-4 default).
    `exp` (WS38 round-7 P1-3) is the expected settled balance for the non-signer gate (None when none is known), persisted
    so a stacked non-signer expectation survives a restart (round-6 kept it in memory only, so it was lost on restart).
    Never raises; a failed write just leaves the in-memory watermark (still correct until a restart)."""
    if not _wm_ensure():
        _WM_PERSIST_FAIL[0] += 1
        log.warning("WS38 watermark table not ready; persist skipped for %s", a)
        return False
    sql = ("INSERT INTO swap_bal_wm(addr, ts, pre_balance, pre_nonce, pending, signed, exp_balance, updated) VALUES(?,?,?,?,?,?,?,?) "
           "ON CONFLICT(addr) DO UPDATE SET "
           "pre_balance=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pre_balance ELSE swap_bal_wm.pre_balance END, "
           "pre_nonce=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pre_nonce ELSE swap_bal_wm.pre_nonce END, "
           "pending=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.pending ELSE swap_bal_wm.pending END, "
           "signed=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.signed ELSE swap_bal_wm.signed END, "
           "exp_balance=CASE WHEN excluded.ts>=swap_bal_wm.ts THEN excluded.exp_balance ELSE swap_bal_wm.exp_balance END, "
           "ts=MAX(swap_bal_wm.ts, excluded.ts), updated=excluded.updated")
    _sg = int(signed) if isinstance(signed, int) and not isinstance(signed, bool) else None
    _ex = None if exp is None else str(exp)
    args = (a, int(ts), pre_bal, pre_nonce, int(pending), _sg, _ex, int(now))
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

# WS38 round-4 P1-2: a request-path watermark persist refused by a held write lock is retried beyond the inline retry.
# The (addr -> (persist-args, ident)) queue is flushed on the next invalidate and on every watermark() read, so a later
# read re-persists it; the durable "seen" row for its identity is written ONLY after the persist lands, so if the
# process restarts before the retry succeeds the indexer replay re-applies the change (never silently lost). Flag-gated.
_wm_retry_lock = threading.Lock()
_wm_retry = {}

def _enqueue_wm_retry(a, args, ident):
    with _wm_retry_lock:
        _wm_retry[a] = (args, ident)
        if len(_wm_retry) > ACCOUNT_MAX:
            for k in list(_wm_retry)[:len(_wm_retry) - ACCOUNT_MAX]:
                _wm_retry.pop(k, None)

def _flush_wm_retries():
    """WS38 round-4 P1-2 (flag on only): retry any watermark persist a held write lock refused earlier, and mark its
    identity durably seen once it lands. Never raises."""
    with _wm_retry_lock:
        if not _wm_retry:
            return
        pend = list(_wm_retry.items())
    for a, (args, ident) in pend:
        try:
            ok = _wm_persist(*args)
        except Exception:
            ok = False
        if ok:
            with _wm_retry_lock:
                _wm_retry.pop(a, None)
            if ident is not None:
                _mark_seen(ident)

# WS38 round-4 P1-2: the durable dedupe of balance-change identities. The in-memory host maps (_fill_seen etc.) stop a
# re-fire WITHIN a process; this table stops a boot REPLAY (resolve()/the read-path projection re-firing an already
# applied offer/fill/cancel) from inflating pending and turning an already fresh balance stale. An identity is marked
# ONLY after its watermark persist succeeds, so a refused persist is re-applied by the replay instead of lost. Created
# lazily on the first mark, so with the flag off there is no schema change.
_SEEN_TABLE = [False]
_SEEN_MAX = 16384
_SEEN_WRITES = [0]

def _seen_ensure():
    if _SEEN_TABLE[0]:
        return True
    try:
        from . import db as _db
        _db.write("CREATE TABLE IF NOT EXISTS swap_wm_seen(ident TEXT PRIMARY KEY, ts INTEGER)")
        _SEEN_TABLE[0] = True
        return True
    except Exception:
        return False

def _seen_ident(ident):
    """WS38 round-4 P1-2 (flag on only): True when this identity's balance change was already folded into a persisted
    watermark in a prior run, so a boot replay must NOT re-record it. Durable read; fail-safe False (re-record, the safe
    direction: at worst a spurious stale, never a false-fresh). Never raises."""
    if not ident:
        return False
    try:
        from . import db as _db
        if not _SEEN_TABLE[0]:
            try: _db.q1("SELECT 1 FROM swap_wm_seen LIMIT 1"); _SEEN_TABLE[0] = True
            except Exception: return False   # no table yet: nothing has been marked
        return bool(_db.q1("SELECT 1 AS x FROM swap_wm_seen WHERE ident=?", (ident,)))
    except Exception:
        return False

def _mark_seen(ident, now=None):
    """WS38 round-4 P1-2 (flag on only): durably record that this identity's change is folded into the persisted
    watermark, so a restart does not replay it. Called ONLY after the watermark persist succeeds. Never raises."""
    if not ident or not _seen_ensure():
        return
    now = int(time.time() if now is None else now)
    try:
        from . import db as _db
        _db.write("INSERT INTO swap_wm_seen(ident, ts) VALUES(?,?) ON CONFLICT(ident) DO UPDATE SET ts=excluded.ts", (ident, now))
        _SEEN_WRITES[0] += 1
        if _SEEN_WRITES[0] % 256 == 0:   # light, infrequent prune so the table never grows without bound
            try:
                n = (_db.q1("SELECT COUNT(*) AS n FROM swap_wm_seen") or {}).get("n") or 0
                if n > _SEEN_MAX:
                    _db.write("DELETE FROM swap_wm_seen WHERE ident IN (SELECT ident FROM swap_wm_seen ORDER BY ts LIMIT ?)", (int(n - _SEEN_MAX),))
            except Exception:
                pass
    except Exception:
        pass

def _wm_restore_ex(a, force=False):
    """WS38 item 2 (flag on only): load the durable watermark into memory after a restart or an eviction. Returns
    (hit, errored): hit is the (ts, pre_balance, pre_nonce, pending, signed) tuple or None; errored is True ONLY on a DB
    read error against an existing table (not the no-table / no-row cases). WS38 round-4 P1-2: the selector FAILS CLOSED
    on errored (marks the balance stale until a verified read or a successful restore) rather than fail-open to a fresh
    pre-change balance. WS38 round-5 P1-2: `force` is the empty-baseline reload path: replace an in-memory entry that was
    written while the table was unreadable with the real persisted row once a read succeeds."""
    try:
        from . import db as _db
        if not _WM_TABLE[0]:
            _wm_ensure()   # WS38 round-4: idempotently migrate the schema (adds the signed column) before the first read
        if not _WM_TABLE[0]:
            try:
                _db.q1("SELECT 1 FROM swap_bal_wm LIMIT 1"); _WM_TABLE[0] = True   # ensure's write was refused but the table may exist from a prior boot
            except Exception as e:
                # WS38 round-5 P1-2: only a genuine "no such table" is the no-watermark case (fail open is safe: nothing
                # recorded). ANY OTHER error (a locked or corrupt DB) must FAIL CLOSED, so the selector marks the balance
                # stale rather than serve a pre-change value as fresh (the round-4 bug treated every error as no-table).
                if "no such table" in str(e).lower():
                    return None, False
                _WM_RESTORE_FAIL[0] += 1
                log.warning("WS38 watermark table check failed for %s", a, exc_info=True)
                return None, True
        r = _db.q1("SELECT ts, pre_balance, pre_nonce, pending, signed, exp_balance FROM swap_bal_wm WHERE addr=?", (a,))
    except Exception:
        # WS38 round-3 P1-2: a read error on an existing table is surfaced (not swallowed) and (round-4) fails closed.
        _WM_RESTORE_FAIL[0] += 1
        log.warning("WS38 watermark restore failed for %s", a, exc_info=True)
        return None, True
    if not r or r.get("ts") is None:
        return None, False
    _sg = r.get("signed")
    _pend = r.get("pending")   # WS38 round-5 P1-2: preserve a stored pending of 0 (a mark_proven settled baseline); `or 1` turned 0 into 1
    _exp = r.get("exp_balance")   # WS38 round-7 P1-3: restore the expected settled balance so the non-signer gate survives a restart
    hit = (int(r["ts"]), r.get("pre_balance"), r.get("pre_nonce"), (int(_pend) if _pend is not None else 1),
           (int(_sg) if isinstance(_sg, int) and not isinstance(_sg, bool) else None))
    with _lock:
        cur = _wm.get(a)   # a concurrent invalidate may have written a fresher value between the miss and here: keep it
        if cur is None or force:   # WS38 round-5 P1-2: `force` replaces the provisional empty baseline with the durable row
            _wm[a] = hit; cur = hit
            if _exp is not None:   # WS38 round-7 P1-3: adopt the durable expected balance alongside the restored baseline
                _wm_exp[a] = _exp
            else:
                _wm_exp.pop(a, None)
    return cur, False

def _wm_restore(a):
    """WS38 item 2 (flag on only): the restored (ts, pre_balance, pre_nonce, pending, signed) tuple, or None when nothing
    is persisted or a read error occurs. Back-compat wrapper over _wm_restore_ex (round-3 tests and invalidate call it)."""
    hit, _err = _wm_restore_ex(a)
    return hit

def _wm_read_row(a):
    """WS38 round-6 P1-2 item 2: read one durable watermark row WITHOUT mutating the in-memory map, for the reload-MERGE
    path (watermark() below). Returns (hit, errored): hit is (ts, pre_balance, pre_nonce, pending, signed) or None;
    errored is True ONLY on a DB read error against an existing table (same fail-closed contract as _wm_restore_ex, so the
    caller keeps the provisional entry rather than dropping it). Never raises."""
    try:
        from . import db as _db
        if not _WM_TABLE[0]:
            _wm_ensure()
        if not _WM_TABLE[0]:
            try:
                _db.q1("SELECT 1 FROM swap_bal_wm LIMIT 1"); _WM_TABLE[0] = True
            except Exception as e:
                if "no such table" in str(e).lower():
                    return None, False
                _WM_RESTORE_FAIL[0] += 1
                log.warning("WS38 watermark row read table check failed for %s", a, exc_info=True)
                return None, True
        r = _db.q1("SELECT ts, pre_balance, pre_nonce, pending, signed FROM swap_bal_wm WHERE addr=?", (a,))
    except Exception:
        _WM_RESTORE_FAIL[0] += 1
        log.warning("WS38 watermark row read failed for %s", a, exc_info=True)
        return None, True
    if not r or r.get("ts") is None:
        return None, False
    _sg = r.get("signed")
    _pend = r.get("pending")
    hit = (int(r["ts"]), r.get("pre_balance"), r.get("pre_nonce"), (int(_pend) if _pend is not None else 1),
           (int(_sg) if isinstance(_sg, int) and not isinstance(_sg, bool) else None))
    return hit, False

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
    try: _flush_wm_retries()   # WS38 round-4 P1-2: a later read retries a persist a held write lock refused earlier
    except Exception: pass
    with _lock:
        hit = _wm.get(a)
        needs_reload = a in _wm_reload
    if hit is not None and needs_reload:
        # WS38 round-5 P1-2: this in-memory entry was written while the durable table was unreadable (an empty baseline,
        # pre_balance None). Now that a read can be attempted, reload the durable row so a real persisted baseline is
        # adopted and a caught-up live reading can prove fresh again (the round-4 regression: the empty baseline stuck
        # until a restart). WS38 round-6 P1-2 item 2: MERGE the durable row onto the provisional entry rather than
        # REPLACING it, so a balance change recorded during the outage is NOT dropped and a SETTLED durable row (pending 0)
        # cannot hide it. Adopt the durable row's proven baseline (pre_balance / pre_nonce) but keep the stacked change
        # count as the MAX of the two pendings/signeds, so neither the durable pre-outage changes nor the provisional
        # outage change is lost, then PERSIST the merged row so it survives a further restart. On a still-failing read,
        # keep the provisional entry (fail closed) and retry later.
        drow, derr = _wm_read_row(a)
        merged = None
        if not derr:
            with _lock:
                prov = _wm.get(a)
                if drow is not None and prov is not None:
                    d_pending = int(drow[3]) if len(drow) > 3 and drow[3] is not None else 1
                    p_pending = int(prov[3]) if len(prov) > 3 and prov[3] is not None else 1
                    d_signed = int(drow[4]) if len(drow) > 4 and drow[4] is not None else d_pending
                    p_signed = int(prov[4]) if len(prov) > 4 and prov[4] is not None else p_pending
                    m_pending = max(d_pending, p_pending)
                    m_signed = min(max(d_signed, p_signed), m_pending)
                    merged = (max(int(drow[0]), int(prov[0])), drow[1], drow[2], m_pending, m_signed)
                    _wm[a] = merged
                elif drow is not None:
                    _wm[a] = drow; merged = drow
                else:
                    merged = prov   # nothing durable yet: keep the provisional entry and persist it so it is not lost
                _wm_reload.discard(a)
                hit = _wm.get(a)
            if merged is not None:
                with _lock:
                    _mexp = _wm_exp.get(a)   # round-7: carry the running expectation onto the merged durable row
                try:
                    _wm_persist(a, int(merged[0]), merged[1], merged[2], (int(merged[3]) if len(merged) > 3 else 1),
                                int(time.time()), (merged[4] if len(merged) > 4 else None), _mexp)
                except Exception:
                    pass
    if not hit:
        hit, err = _wm_restore_ex(a)   # WS38 item 2: an in-memory miss (restart or eviction) falls back to the durable table
        if err:
            # WS38 round-4 P1-2: FAIL CLOSED. A durable read error must not serve a pre-change balance as fresh; an
            # unprovable sentinel keeps the balance stale until a verified read or a successful restore.
            return {"ts": int(time.time()), "pre_balance": None, "pre_nonce": None, "pending": 1, "signed": 0}
    if not hit:
        return None
    with _lock:
        exp = _wm_exp.get(a)   # WS38 round-5 P1-3: the expected settled balance after the newest change, when recorded
    return {"ts": hit[0], "pre_balance": hit[1], "pre_nonce": hit[2], "pending": (hit[3] if len(hit) > 3 else 1),
            "signed": (hit[4] if len(hit) > 4 else None), "exp_balance": exp}


def mark_proven(a, balance, next_nonce, now=None, gen0=None):
    """WS38 round-4 P1-3 (flag on only): the shared balance selector just served a PROVEN-fresh reading for this address,
    so the watermark has done its job. Rebase it to a SETTLED baseline (the proven reading is current, nothing pending)
    so it stops forcing re-proof and the durable row does not linger with an inflated pending, while an OLDER laggy copy
    is still judged stale (its read time is at or before the settled ts, or it is behind on nonce/balance). Guarded by
    the invalidation generation: if a change landed since gen0 was captured, keep the newer watermark. Never raises."""
    if not _ws38_on() or not (isinstance(a, str) and a):
        return
    with _lock:
        if gen0 is not None and _gen.get(a, 0) != gen0:
            return   # a change landed since the reading was taken: do not clobber the newer watermark
        if a not in _wm:
            return
        ts = int(_wm[a][0])   # keep the change ts (a checkpointed doc at/after it must still prove condition (a))
        _wm[a] = (ts, balance, next_nonce, 0, 0)   # settled baseline in memory: pending 0, signed 0 (an older laggy copy is still judged stale)
        _wm_exp.pop(a, None)   # WS38 round-5 P1-3: the reading was proven and settled; the expected-balance gate is done
    # WS38 round-5 P1-2: REBASE the durable row to the settled baseline (do NOT delete it). After a restart the durable
    # restore then loads the settled baseline (pending 0), so a laggy pre-change live reading is still judged stale. The
    # round-4 regression deleted the row, leaving the watermark None after a restart (its resolve() replay skipped by the
    # durable seen row), and a laggy pre-change reading was then served fresh. The persist is monotonic (ts=MAX) and the
    # CASE-WHEN keeps a newer durable baseline, so rebasing at the same ts only replaces THIS settled change. Never raises.
    try:
        _wm_persist(a, ts, balance, next_nonce, 0, int(time.time() if now is None else now), 0, None)   # round-7: a settled baseline clears exp_balance durably too
    except Exception:
        pass

def generation(a):
    """WS37: the current invalidation generation for one address (0 when never invalidated). Cheap in-memory read."""
    with _lock:
        return _gen.get(a, 0)

def _bal_add(base, delta):
    """WS38 round-7 P1-3: a base balance (6dp string or number) plus a signed POA delta, returned as a 6dp string that
    matches the /api/account balance format exactly, or None when base cannot be parsed. Pure; never raises."""
    try:
        return "%.6f" % (float(base) + float(delta))
    except (TypeError, ValueError):
        return None

def invalidate(a, now=None, ident=None, signer=None, balance_after=None, balance_delta=None, revert=False):
    """WS37 item 1 (flag off: no-op): a fill touched this address, so the cached account document can no longer be served
    as fresh. Bump the generation and expire the cached entry (set fresh_until to now) while keeping the last-known
    document as a stale fallback, so the next read refreshes but a failed refresh still has a value to serve. Idempotent
    bookkeeping; no upstream read. WS38 (flag on only): also records the per-address balance watermark and persists it
    durably (one small additive write, outside the lock); with the flag off there is no DB write.

    WS38 round-4: `ident` is a durable identity for this balance-change event per address (the fill tx, the offer id, the
    change id). A change already folded into a persisted watermark in a prior run is SKIPPED on a boot replay so pending
    is not inflated and an already fresh balance is not turned stale. `signer` is whether THIS address signed the change
    (nonce-advancing): True for the maker on an offer-create or the taker on a fill, False for a non-signer balance change
    (the maker on a taker's fill, an automatic refund); None (the default and the pre-round-4 callers) counts as a signer
    change, so existing behaviour is unchanged. WS38 round-9 P1-3: `revert` UNDOES one prior signer change on the running
    target: a dropped cancel reverting to the book never consumed the nonce it was counted for, so the signed target steps
    back down (else the maker's freshness gate waits on a nonce the chain never reaches and stays stale forever).

    WS38 round-5/round-7 P1-3: `balance_after` / `balance_delta` record the expected settled balance for the non-signer
    gate (the selector requires the served balance to equal it before proving an ambiguous stacked reading fresh, so an
    intermediate reading is never served fresh and mark_proven never settles on it):
      * `balance_after` (absolute): the caller knows the exact settled balance (a partial fill; the round-5 direct test).
      * `balance_delta` (signed POA change this one event makes): offer-create locks -poa into escrow (excluded from the
        displayed balance), a cancel/refund releases +poa back. Added to the running expectation, or to the proven
        pre-change baseline when this is the first change, so the expectation tracks the settled balance across a stack of
        escrow changes WITHOUT the host ever needing the absolute balance (which it does not have).
      * neither (round-7): KEEP any running expectation unchanged. A taker's fill on the maker is POA-neutral (the
        escrowed POA already left the displayed balance at offer-create), so the offer-create's expectation still stands.
    It never fabricates an expectation from the pre-change balance alone, which would let a laggy pre-trade reading read
    fresh. Lost on a restart only for the delay to the next checkpointed read; persisted since round-7. Never raises."""
    if not _r17_on() or not (isinstance(a, str) and a):
        return
    now = time.time() if now is None else now
    ws38 = _ws38_on()
    seen = False
    restore_err = False
    _persist = None
    if ws38:
        try: _flush_wm_retries()   # WS38 round-4 P1-2: land any persist a held write lock refused earlier
        except Exception: pass
        if ident is not None:
            try: seen = _seen_ident(ident)   # WS38 round-4 P1-2: an already-applied change (a boot replay) is not re-recorded
            except Exception: seen = False
        if not seen and a not in _wm:
            # WS38 round-3 P1-2: fault the durable watermark into memory before recording, so the first post-restart indexer
            # replay of a historical change stacks on the persisted baseline instead of overwriting it with an empty one.
            try:
                _, restore_err = _wm_restore_ex(a)
            except Exception:
                restore_err = True
    sinc = -1 if revert else (0 if signer is False else 1)   # WS38 round-4 P1-3: None/True -> a signer (nonce-advancing) change (pre-round-4 default). WS38 round-9 P1-3: revert -> undo a dropped signer change
    with _lock:
        _gen[a] = _gen.get(a, 0) + 1
        _force_refresh.add(a)   # WS37 item 3: the next read may bypass ACCOUNT_MIN_S once (post-fill refresh)
        if len(_force_refresh) > ACCOUNT_MAX:
            _force_refresh.clear()
        hit = _cache.get(a)
        if ws38 and not seen:
            # WS38 item 1 (flag off: skipped, _wm stays empty): record the per-address balance watermark from this event.
            # Keep the last PROVEN pre-change reading: capture it from the cached document only while that document is a
            # non-stale, usable copy (a reading from BEFORE this change); otherwise keep the pre-change reading already
            # stored, so a chain of invalidations before any refresh never overwrites the pre-change value with a stale
            # one. ts is this record time (NOT swaps.updated), and monotonic. WS38 item 3: pending counts how many changes
            # have stacked on the baseline with no proven reading in between; signed how many of those THIS address signed.
            prev = _wm.get(a)
            cdoc = hit[1] if hit is not None else None
            cdoc_at = hit[2] if hit is not None else None
            usable = isinstance(cdoc, dict) and not cdoc.get("warming") and not cdoc.get("stale") and cdoc.get("balance") is not None
            # WS38 round-3 P1-3: reset the pending count and rebase on the cached reading ONLY when that reading is PROVEN
            # to reflect the prior watermark. A non-stale copy is not necessarily proven, so an unproven reading must NOT
            # reset pending. With no prior change (prev is None) any usable cached reading is a valid pre-change baseline.
            proven = False
            if usable:
                if prev is None:
                    proven = True
                else:
                    try:
                        from . import swapbalance as _SB
                        proven = _SB._balance_proven_fresh(cdoc, cdoc_at, {"ts": prev[0], "pre_balance": prev[1],
                                       "pre_nonce": prev[2], "pending": (prev[3] if len(prev) > 3 else 1),
                                       "signed": (prev[4] if len(prev) > 4 else None)})
                    except Exception:
                        proven = False
            if proven:
                pre_bal, pre_nonce = cdoc.get("balance"), cdoc.get("next_nonce")
                pending = 1; signed = sinc   # a PROVEN cached reading is this change's baseline: exactly one change is pending on it
            elif prev is not None:
                pre_bal, pre_nonce = prev[1], prev[2]
                pending = (prev[3] if len(prev) > 3 else 1) + 1
                _psg = prev[4] if len(prev) > 4 and prev[4] is not None else (prev[3] if len(prev) > 3 else 1)
                signed = _psg + sinc   # another change stacked on the same baseline before any proven reading
            else:
                pre_bal, pre_nonce = None, None
                pending = 1; signed = sinc
            signed = max(0, signed)   # WS38 round-9 P1-3: a revert undoes a signer change but never drives the signed target below the baseline
            ts = max(int(now), int(prev[0]) if prev else 0)   # WS38 item 3: monotonic record time
            _wm[a] = (ts, pre_bal, pre_nonce, pending, signed)
            # WS38 round-5/round-7 P1-3: record the expected settled balance for the non-signer gate. An absolute
            # balance_after sets it directly; a balance_delta adds to the running expectation (or to this change's proven
            # baseline when it is the first change), so a stack of escrow changes tracks the settled balance without the
            # host knowing the absolute; neither KEEPS the running expectation (a POA-neutral fill on the maker leaves the
            # offer-create's expectation standing). Never fabricated from pre_bal alone (that would read a laggy pre-trade
            # balance fresh). round-7: lives in the durable row below, so it survives a restart.
            if balance_after is not None:
                _wm_exp[a] = balance_after
            elif balance_delta is not None:
                base = _wm_exp.get(a)
                if base is None:
                    base = pre_bal
                nb = _bal_add(base, balance_delta)
                if nb is not None:
                    _wm_exp[a] = nb
            # else: keep any running expectation unchanged (round-7)
            if restore_err:
                _wm_reload.add(a)   # WS38 round-5 P1-2: this is a provisional empty baseline (the durable table was unreadable); reload it once reads succeed
            if len(_wm) > ACCOUNT_MAX:
                for k in sorted(_wm, key=lambda k: _wm[k][0])[:len(_wm) - ACCOUNT_MAX]:
                    _wm.pop(k, None)
                    _wm_exp.pop(k, None); _wm_reload.discard(k)   # keep the side maps bounded with _wm
            _persist = (a, ts, pre_bal, pre_nonce, pending, int(now), signed, _wm_exp.get(a))   # WS38 item 2 / round-7: persisted below (incl. exp_balance), outside the lock
        if hit is not None:
            doc = hit[1]
            if isinstance(doc, dict) and not doc.get("stale"):
                doc = dict(doc, stale=True)   # mark the retained document stale in the meantime (item 3)
            _cache[a] = (now, doc, hit[2], hit[3])   # expire freshness; keep the (now stale) doc/read_at as a fallback
    if ws38 and not seen and _persist is not None and not restore_err:
        ok = _wm_persist(*_persist)   # WS38 item 2 (flag on only): durable so a restart or an eviction keeps freshness protection
        if ok:
            if ident is not None:
                _mark_seen(ident, now)   # WS38 round-4 P1-2: mark seen ONLY after a successful persist, so a refused write is re-applied by replay
        else:
            _enqueue_wm_retry(a, _persist, ident)   # WS38 round-4 P1-2: retry on a later read/invalidate
    # WS38 round-4 P1-2: when the durable restore ERRORED, the in-memory watermark still protects this process, but we do
    # NOT persist (it could overwrite a real durable baseline with a possibly-empty one); the next clean read restores it.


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
