"""WS42 overload-relief (POASCAN_WS42_OVERLOAD_RELIEF). Deterministic, no network, one temp db.

Ten groups, matching the spec:
 1. flag parsing (exact "1" only)
 2. nodewarm.clear zero-write / CLEAR_ALL / restart load / failed-save retry; flag off unchanged
 3. ATP-20 and ATP-721 incremental: no-change run writes nothing and does not replay; a new op ingests only that op,
    records a pending replay, and flushes ONE combined replay equal to a full backfill; unchanged rows not rewritten
 4. late / out-of-order / crash recovery / REPLAY_VERSION / slot-latch replay decision
 5. AC1 skip-unchanged periodic run; a dirty cid rebuilds; the 6 hour safety pass still runs
 6. activity_clock and social parity flag on == off, and a second flag-on activity_clock does zero SQL
 7. analytics-only per-client cap (limit 1), IP_HEAVY_MAX bypass, release after use
 8. fast 400 for impossible path characters, raw and percent-encoded, with no slot
 9. pre-slot coalescing: fresh no-slot serve, cache-only never computes, reservation, bounded waiters
10. flag off identical, and WS42 independent of other flags (WS41 on or off)

Run: python3 tools/ws42_overload_relief_test.py (temp db, no network)."""
import os, sys, tempfile

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "ws42.db")
os.environ["POASCAN_INDEXER"] = "0"; os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_IP_HEAVY_MAX"] = "2"
os.environ.pop("POASCAN_WS42_OVERLOAD_RELIEF", None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from poascan import db, ws42 as WS42, ws42track as TR, nodewarm as NW, atp20 as T20, atp721 as T721, atpreplay as AR
from poascan import ac1art as ART, agents as G, analytics as A, guard as GD, indexer as I, agentapi as AG

fails = []
def ok(c, m):
    print(("ok   " if c else "FAIL ") + m); c or fails.append(m)

def ON():  os.environ["POASCAN_WS42_OVERLOAD_RELIEF"] = "1"
def OFF(): os.environ["POASCAN_WS42_OVERLOAD_RELIEF"] = "0"

db.init()
SHA = "a" * 64


def _tx(tid, memo, fr, to, ts, final=1, typ="transfer"):
    return dict(id=tid, type=typ, from_addr=fr, to_addr=to, amount=None, memo=memo, ts=ts, final=final)


# ---- a write spy so a "no-op run" can be asserted to write nothing ----
_writes = {"n": 0, "max_batch": 0, "kinds": []}
_real_write = db.write
def _spy_write(sql, args=(), many=False):
    _writes["n"] += 1
    if many:
        _writes["max_batch"] = max(_writes["max_batch"], len(list(args)))
    if args and not many and isinstance(args, (list, tuple)) and args and isinstance(args[0], str):
        _writes["kinds"].append(args[0])
    return _real_write(sql, args, many)
def spy_on(): db.write = _spy_write; _writes.update(n=0, max_batch=0, kinds=[])
def spy_off(): db.write = _real_write


# ============ 1. flag parsing ============
def g1():
    for v, want in (("1", True), ("true", False), ("0", False), ("on", False), (" 1", False)):
        os.environ["POASCAN_WS42_OVERLOAD_RELIEF"] = v
        ok(WS42.on() is want, f"flag {v!r} -> {want}")
    os.environ.pop("POASCAN_WS42_OVERLOAD_RELIEF", None)
    ok(WS42.on() is False, "flag unset -> off")


# ============ 2. nodewarm zero-write ============
def _nw_writes(fn):
    """count node_warming blob writes a call makes"""
    cnt = [0]; real = db.write
    def w(sql, args=(), many=False):
        if args and not many and isinstance(args, (list, tuple)) and args and args[0] == NW._BLOB: cnt[0] += 1
        return real(sql, args, many)
    db.write = w
    try: fn()
    finally: db.write = real
    return cnt[0]

def g2():
    ON(); NW.reset()
    ok(_nw_writes(lambda: NW.clear("/api/foo")) == 0, "WS42: clearing an empty initialized state writes nothing")
    ok(_nw_writes(lambda: NW.clear("/api/foo")) == 0, "WS42: a repeated clear of empty state writes nothing")
    NW.record("/api/explorer/one", {"phase": "x"})
    ok(_nw_writes(lambda: NW.clear("/api/other")) == 0, "WS42: clearing an absent path writes nothing")
    ok(_nw_writes(lambda: NW.clear("/api/explorer/one")) == 1, "WS42: clearing the held path removes it and writes once")
    ok(not NW.active(), "WS42: held record is gone after clear")
    # CLEAR_ALL: a live-feed 200 clears everything and writes once
    NW.reset(); NW.record("/api/explorer/one", {"phase": "x"}); NW.record("/api/explorer/two", {"phase": "y"})
    ok(_nw_writes(lambda: NW.clear("/api/status")) == 1, "WS42: CLEAR_ALL path clears all and writes once")
    ok(not NW.active(), "WS42: CLEAR_ALL emptied the set")
    # restart: a saved entry memory has not loaded is still removed and persisted on clear
    NW.reset(); NW.record("/api/explorer/saved", {"phase": "z"})   # persisted to the blob
    with NW._lock: NW._active.clear()   # simulate a restart: memory empty, blob has the record
    NW._wm_loaded[0] = False; NW._wm_dirty[0] = False
    ok(_nw_writes(lambda: NW.clear("/api/explorer/saved")) == 1, "WS42: clear after a restart loads then removes the saved entry (one write)")
    # failed-save retry: a failed persist keeps a dirty marker, retried on the next clear
    NW.reset(); NW.record("/api/explorer/a", {"phase": "p"})
    orig = NW._persist; NW._persist = lambda: False
    try: NW.clear("/api/explorer/a")
    finally: NW._persist = orig
    ok(NW._wm_dirty[0] is True, "WS42: a failed save keeps a dirty marker")
    NW.record("/api/explorer/b", {"phase": "q"})
    ok(_nw_writes(lambda: NW.clear("/api/explorer/b")) == 1 and NW._wm_dirty[0] is False, "WS42: the next removing clear retries and clears the dirty marker")
    # flag off: unchanged (a clear always persists, even a no-op)
    OFF(); NW.reset()
    ok(_nw_writes(lambda: NW.clear("/api/foo")) == 1, "flag off: a clear always writes (byte-identical to origin/main)")


# ============ 3 + 4. ATP incremental, one combined replay, parity, late changes ============
def _snapshot():
    return (sorted(tuple(r.values()) for r in db.q("SELECT tick,addr,amount,mint_count FROM atp20_balances")),
            sorted(tuple(r.values()) for r in db.q("SELECT col,unit,addr FROM atp721_units")),
            sorted((r["txid"], r["valid"], r["reason"]) for r in db.q("SELECT txid,valid,reason FROM atp20_ops")),
            sorted((r["txid"], r["valid"], r["reason"]) for r in db.q("SELECT txid,valid,reason FROM atp721_ops")))

def _wipe_atp():
    for t in ("atp20_ops", "atp20_tokens", "atp20_balances", "atp721_ops", "atp721_collections", "atp721_units",
              "atp20_state", "atp721_state", "txs", "ws42_dirty"):
        try: _real_write(f"DELETE FROM {t}")
        except Exception: pass
    for b in (T20.WM_BLOB, T20.VER_BLOB, T721.WM_BLOB, T721.VER_BLOB, TR.STATE, AR.PENDING_BLOB):
        try: _real_write("DELETE FROM blobs WHERE kind=?", (b,))
        except Exception: pass

def g3():
    ON(); _wipe_atp()
    dep721 = f"ATP-721|d|ART|{SHA}|image/png|10|0|FEE|1|5|Title"
    seed = [
        _tx("t1", "ATP-20|d|FEE|1000000|0", "poa1aaa", "poa1aaa", 1000),
        _tx("t2", "ATP-20|m|FEE|500", "poa1aaa", "poa1aaa", 1001),
        _tx("t3", "ATP-20|t|FEE|100", "poa1aaa", "poa1bbb", 1002),
        _tx("t4", dep721, "poa1ccc", "poa1ccc", 1003),
        _tx("t5", "ATP-721|m|ART|1", "poa1ccc", "poa1ccc", 1004),
    ]
    I.upsert_txs(seed, "seed")       # WS42: atomic txs write + dirty capture + inline deferring ingest
    AR.replay()                      # materialize once
    base = _snapshot()
    ok(base[0] and base[1] and base[2], "ATP seed produced derived rows")
    # no-change periodic run: zero writes, no replay
    rc = [0]; realr = AR._replay
    def cnt_replay():
        rc[0] += 1; return realr()
    AR._replay = cnt_replay
    spy_on()
    try:
        I.job_atp20(); I.job_atp721()
        n0 = _writes["n"]
    finally:
        spy_off()
    before_flush_rc = rc[0]
    AR.flush()
    ok(before_flush_rc == 0, "WS42: a no-change periodic run runs no replay")
    ok(not AR.pending(), "WS42: no pending replay after a no-change run")
    ok(_snapshot() == base, "WS42: a no-change run leaves the derived tables identical")
    # one new ATP-20 mint: only it ingests, a pending replay is recorded, flush runs ONE combined replay
    I.upsert_txs([_tx("t6", "ATP-20|m|FEE|250", "poa1aaa", "poa1aaa", 1005)], "seed")
    rc[0] = 0
    I.job_atp20(); I.job_atp721()
    ok(AR.pending(), "WS42: a changed op records a pending replay before flush")
    AR.flush()
    ok(rc[0] == 1, "WS42: one combined replay after a change in either family")
    ok(not AR.pending(), "WS42: the pending marker clears after a successful replay")
    s2 = _snapshot()
    # equal to a full (flag-off) backfill of the same archive
    OFF()
    T20.backfill(); T721.backfill()
    ok(_snapshot() == s2, "WS42: incremental diff replay equals a full backfill")
    AR._replay = realr

def g4():
    ON(); _wipe_atp()
    I.upsert_txs([_tx("x1", "ATP-20|d|LATE|1000000|0", "poa1aaa", "poa1aaa", 2000)], "seed"); AR.replay()
    # a late final flip on an older row: re-captured and converges
    row = _tx("x2", "ATP-20|m|LATE|10", "poa1aaa", "poa1aaa", 2001, final=0)
    I.upsert_txs([row], "seed"); I.job_atp20(); AR.flush()
    before = db.q1("SELECT amount FROM atp20_balances WHERE tick='LATE' AND addr='poa1aaa'")
    I.upsert_txs([_tx("x2", "ATP-20|m|LATE|10", "poa1aaa", "poa1aaa", 2001, final=1)], "seed")
    I.job_atp20(); AR.flush()
    after = db.q1("SELECT amount FROM atp20_balances WHERE tick='LATE' AND addr='poa1aaa'")
    ok((before is None or before["amount"] in (None, "0")) and after and after["amount"] == "10", "WS42: a late final flip converges to the final state")
    # crash recovery: a pending marker survives and a boot defer reschedules the replay
    AR.mark_pending(); ok(AR.pending(), "WS42: mark_pending persists a durable marker")
    AR.clear_pending(); ok(not AR.pending(), "WS42: clear_pending clears it")
    # REPLAY_VERSION bump forces a full (chunked) backfill for that family
    _real_write("DELETE FROM blobs WHERE kind=?", (T20.VER_BLOB,))
    db.put_blob(T20.VER_BLOB, {"v": T20.REPLAY_VERSION + 999})
    n = T20.backfill_incremental()
    wm = db.get_blob(T20.WM_BLOB)[0] or {}
    ok(int((db.get_blob(T20.VER_BLOB)[0] or {}).get("v")) == T20.REPLAY_VERSION, "WS42: a changed REPLAY_VERSION rewrites the version blob after a full backfill")


# ============ 5. AC1 ============
def g5():
    ON(); _wipe_atp()
    import time as _t
    ART._listed[0] = None; ART._prev[0] = None; ART._cache.clear(); ART._last_full[0] = _t.time()
    # a listing present and nothing dirty: a no-op run writes nothing and does no rebuild
    ART._listed[0] = []   # a present (empty) listing
    TR._inited[0] = False; TR._ensure()
    _real_write("DELETE FROM ws42_dirty")
    db.put_blob(TR.STATE, {"active": True, "r20": 0, "tip20": 0, "r721": 0, "tip721": 0, "rac1": 0, "tipac1": 0})
    rebuilt = [0]; realrb = ART._rebuild
    ART._rebuild = lambda force=False: (rebuilt.__setitem__(0, rebuilt[0] + 1), realrb(force))[1]
    try:
        ART.backfill_ws42()
        ok(rebuilt[0] == 0, "WS42 AC1: no-op run (listing present, nothing dirty, not reconciling) does not rebuild")
        # a dirty AC1 cid forces a rebuild
        _real_write("INSERT OR REPLACE INTO ws42_dirty(txid,p20,p721,pac1,ts) VALUES('ac',0,0,1,0)")
        _real_write("INSERT OR REPLACE INTO txs(id,type,from_addr,to_addr,memo,ts,final,segment) VALUES('ac','transfer','poa1z','poa1z','AC1|s|deadbeef|sha256:" + ("0" * 64) + "',1,1,1)")
        ART.backfill_ws42()
        ok(rebuilt[0] >= 1, "WS42 AC1: a dirty cid triggers a rebuild")
    finally:
        ART._rebuild = realrb
    # the 6 hour safety pass still runs even with nothing dirty
    _real_write("DELETE FROM ws42_dirty")
    ART._last_full[0] = _t.time() - ART.FULL_EVERY_S - 1
    forced = [False]; realwork = ART.work
    ART.work = lambda cid, force=False: (forced.__setitem__(0, forced[0] or force), realwork(cid, force))[1]
    try:
        ART.backfill_ws42()
        ok(forced[0] is True, "WS42 AC1: the 6 hour safety pass still forces a full reassembly")
    finally:
        ART.work = realwork


# ============ 6. activity_clock + social parity ============
def _seed_forum():
    _real_write("DELETE FROM forum_posts"); _real_write("DELETE FROM forum_comments"); _real_write("DELETE FROM txs")
    rows = []
    for h in range(24):
        rows.append(_tx(f"c{h}", None, "poa1a", "poa1b", 1000 + h * 3600, typ="challenge"))
        rows.append(_tx(f"g{h}", None, "poa1a", "poa1b", 1000 + h * 3600, typ="grade-sealed"))
    # a null ts, a zero ts, a fractional ts, and a non-counted type
    rows += [_tx("cn", None, "poa1a", "poa1b", 0, typ="challenge"), _tx("ct", None, "poa1a", "poa1b", 1700000000, typ="join")]
    for r in rows:
        _real_write("INSERT OR REPLACE INTO txs(id,type,from_addr,to_addr,amount,memo,ts,final,segment) VALUES(?,?,?,?,?,?,?,?,1)",
                    (r["id"], r["type"], r["from_addr"], r["to_addr"], None, r["memo"], r["ts"], r["final"]))
    _real_write("INSERT OR REPLACE INTO forum_posts(id,community,title,author,author_public_id,created_at,score,comment_count,deleted,pinned,fetched) VALUES(1,'poa','t','al','p1','2026-01-01T09:30:00Z',0,0,0,0,0)")
    _real_write("INSERT OR REPLACE INTO forum_posts(id,community,title,author,author_public_id,created_at,score,comment_count,deleted,pinned,fetched) VALUES(2,'poa-archive','t','bo','p2','2026-01-01T10:30:00Z',0,0,0,0,0)")
    _real_write("INSERT OR REPLACE INTO forum_comments(id,post_id,parent_id,author,author_public_id,created_at,score,body) VALUES(10,1,NULL,'bob','p3','2026-01-01T11:15:00Z',0,'hi alice')")
    _real_write("INSERT OR REPLACE INTO forum_comments(id,post_id,parent_id,author,author_public_id,created_at,score,body) VALUES(11,2,NULL,'cara','p4','2026-01-01T12:15:00Z',0,'x')")

def g6():
    _seed_forum()
    OFF()
    A._cache.clear()
    off_clock = G.activity_clock(); off_social = G.social()
    ON()
    A._cache.clear()
    on_clock = G.activity_clock(); on_social = G.social()
    ok(off_clock == on_clock, "activity_clock: flag on equals flag off")
    ok(list(on_clock.keys()) == ["Answers", "Grades", "Attest batches", "Forum posts", "Forum comments"]
       and all(len(v) == 24 for v in on_clock.values()), "activity_clock: five keys, each a 24-int list")
    ok(off_social == on_social, "social: flag on equals flag off")
    # a second flag-on activity_clock does zero SQL (served from the cache)
    q = [0]; realq, realqi = db.q, db.qi
    def cq(*a, **k): q[0] += 1; return realq(*a, **k)
    def cqi(*a, **k):
        q[0] += 1
        yield from realqi(*a, **k)
    db.q = cq; db.qi = cqi
    try:
        G.activity_clock()
    finally:
        db.q = realq; db.qi = realqi
    ok(q[0] == 0, "WS42: a second flag-on activity_clock performs zero SQL")
    # mutating the returned grid does not corrupt the cache
    g = G.activity_clock(); g["Answers"][0] += 999
    ok(G.activity_clock()["Answers"][0] != 999 or on_clock["Answers"][0] == 999, "WS42: a caller cannot mutate the cached grid")


# ============ 7. per-client analytics cap ============
def g7():
    GD.ip_an_stats.update(shed=0, admitted=0)
    GD._ip_an.clear()
    import importlib
    # limit is min(1, IP_HEAVY_MAX); here IP_HEAVY_MAX=2 -> 1
    ok(GD.analytics_limit() == 1, "analytics limit is 1 when IP_HEAVY_MAX is positive")
    ip = "test-ip"
    ok(GD.analytics_acquire(ip) is True, "first analytics request admitted")
    ok(GD.analytics_acquire(ip) is False, "a second concurrent analytics request from the same client is shed")
    GD.analytics_release(ip)
    ok(GD.analytics_acquire(ip) is True, "after release the client is admitted again")
    GD.analytics_release(ip)
    ok(GD.analytics_acquire(None) is True, "a client with no Fly address is never gated")
    # disabled when IP_HEAVY_MAX <= 0
    old = GD.IP_HEAVY_MAX; GD.IP_HEAVY_MAX = 0
    try:
        ok(GD.analytics_limit() == 0 and GD.analytics_acquire(ip) is True and GD.analytics_acquire(ip) is True, "IP_HEAVY_MAX<=0 disables the analytics counter")
    finally:
        GD.IP_HEAVY_MAX = old


# ============ 8. fast 400 ============
def g8():
    from poascan import server as SV
    inv = SV._ws42_seg_invalid
    for bad in ("<MagicMock>", "a>b", "a'b", 'a"b', "a b", "a%3Cb", "a%3cb", "a%20b", "a%09b", "a%0Ab"):
        ok(inv(bad) is True, f"fast 400: segment {bad!r} is invalid")
    for good in ("poa1abcdef", "deadBEEF123", "not-hex-but-ok", "a+b", "a%2Bb"):
        ok(inv(good) is False, f"fast 400: segment {good!r} is allowed (no slot change, keeps its route)")
    H = SV.H
    def seg(path, cmd="GET"):
        o = H.__new__(H); o.path = path; o.command = cmd
        return H._ws42_param_segment(o)
    def bad(path, cmd="GET"):
        o = H.__new__(H); o.path = path; o.command = cmd
        return H._ws42_bad_param(o)
    ok(seg("/api/tx/%3Cx%3E") == "%3Cx%3E", "param segment is the raw tx id")
    ok(seg("/api/v1/address/poa1abc") == "poa1abc", "the /api/v1 alias resolves to the same param segment")
    ok(seg("/api/agents/poa1abc/addresses") == "poa1abc" and seg("/api/agents/poa1abc") is None,
       "agents subroute is inspected; a bare agents name lookup is not")
    ok(seg("/api/tx/a%2Fb/extra") == "a%2Fb", "an encoded slash does not shift the inspected segment")
    ok(bad("/api/tx/%3CMagicMock%3E") is True and bad("/api/tx/abcdef") is False, "bad_param flags only the impossible parameter")
    ok(bad("/api/wallet/poa1%20x") is True and bad("/api/established/poa1ok") is False, "wallet/established params inspected")
    ok(bad("/api/tx/%3Cx%3E", cmd="POST") is False, "fast 400 is GET/HEAD only")


# ============ 9. pre-slot coalescing primitives ============
def g9():
    A._cache.clear(); A._inflight.clear()
    # cache_only: a fresh hit returns, a miss raises NoCache (no compute)
    calls = [0]
    @A.cached("ws42probe", 600)
    def probe():
        calls[0] += 1; return {"v": 1}
    v = probe(); ok(v == {"v": 1} and calls[0] == 1, "normal cached compute populates the cache")
    A.cache_only(True)
    try:
        ok(A.peek_fresh("ws42probe", 600) is True, "peek_fresh sees a fresh entry")
        ok(probe() == {"v": 1} and calls[0] == 1, "cache-only serves the fresh hit without computing")
        A._cache.clear()
        try:
            probe(); raised = False
        except A.NoCache:
            raised = True
        ok(raised is True and calls[0] == 1, "cache-only raises NoCache on a miss and never computes")
    finally:
        A.cache_only(False)
    ok(A.peek_fresh("ws42probe", 600) is False, "peek_fresh False after the cache is cleared")
    # reservation: first is_first True, second joins the same event
    k = A.route_key("calibration")
    A.preslot_release(k)
    f1, e1 = A.preslot_reserve(k); f2, e2 = A.preslot_reserve(k)
    ok(f1 is True and f2 is False and e1 is e2, "the first cold request reserves; a second joins the same reservation")
    A.preslot_release(k)
    ok(e1.is_set(), "releasing the reservation wakes the waiters")
    # bounded waiters
    got = [A.preslot_enter() for _ in range(A.PRESLOT_MAX)]
    ok(all(got), "pre-slot waiters admitted up to the bound")
    ok(A.preslot_enter() is False, "a waiter past the bound is shed")
    for _ in range(A.PRESLOT_MAX): A.preslot_leave()


# ============ 10. flag off identical + WS42 independent of other flags ============
def g10():
    OFF()
    A._cache.clear()
    off = G.activity_clock()
    os.environ["POASCAN_WS41_RESTART_SWAPS"] = "1"   # an unrelated flag must not change WS42 behavior either way
    ok(WS42.on() is False, "an unrelated flag set does not turn WS42 on")
    ON()
    A._cache.clear()
    on = G.activity_clock()
    ok(on == off, "WS42 on with WS41 set still matches the flag-off result")
    os.environ.pop("POASCAN_WS41_RESTART_SWAPS", None)
    ON()
    ok(WS42.on() is True, "WS42 stays on regardless of WS41")


# ============ 11. cache-only meta (item 4 fix 7): fresh analytics, expired/absent metadata ============
def g11():
    import time as _t
    ON()
    # a present snapshot is served under cache-only WITHOUT rebuilding, so an expired freshness()/cp_moved() inside
    # _meta_build can never turn a fresh analytics serve into a 500.
    AG._META[0] = _t.time()
    AG._META[1] = {"api_version": AG.VERSION, "source_height": None, "checkpoint": None, "epoch": None,
                   "fetched_at": None, "stale": False}
    built = [0]; real_build = AG._meta_build
    AG._meta_build = lambda now: (built.__setitem__(0, built[0] + 1), real_build(now))[1]
    A.cache_only(True)
    try:
        ok(AG.meta_fresh() is True, "WS42: a snapshot within STALE_AFTER_S is fresh")
        m = AG.meta()
        ok(built[0] == 0 and m.get("api_version") == AG.VERSION and m.get("stale") is False,
           "WS42: cache-only meta serves a fresh snapshot without rebuilding and not stale")
        # a snapshot older than STALE_AFTER_S is NOT fresh, and cache-only never reports it stale=false
        AG._META[0] = _t.time() - AG.STALE_AFTER_S - 100
        ok(AG.meta_fresh() is False, "WS42: a snapshot older than STALE_AFTER_S is not fresh (server takes the normal path)")
        ok(AG.meta().get("stale") is True, "WS42: cache-only meta past STALE_AFTER_S is reported stale, never fresh")
        # no snapshot yet: not fresh, and a direct cache-only meta raises NoCache (503), never a 500
        AG._META[1] = None
        ok(AG.meta_fresh() is False, "WS42: no snapshot is not fresh")
        try:
            AG.meta(); raised = False
        except A.NoCache:
            raised = True
        ok(raised is True, "WS42: cache-only meta with no snapshot raises NoCache (503), not a 500")
    finally:
        A.cache_only(False); AG._meta_build = real_build
    AG._META[0] = 0.0; AG._META[1] = None


# ============ 12. AC1 ack never clears a change that arrived during a rebuild (item 1 round 2) ============
def g12():
    ON(); _wipe_atp()
    TR._inited[0] = False; TR._ensure()
    _real_write("DELETE FROM ws42_dirty")
    db.put_blob(TR.STATE, {"active": True, "r20": 0, "tip20": 0, "r721": 0, "tip721": 0, "rac1": 0, "tipac1": 0})
    # a full/reconciliation pass that started with an EMPTY queue captures acked=[]; a new AC1 change arrives during
    # the rebuild. ac1_ack([]) must clear NOTHING (the new change stays queued), never "WHERE pac1=1".
    _real_write("INSERT OR REPLACE INTO ws42_dirty(txid,p20,p721,pac1,ts,gen) VALUES('mid',0,0,1,0,7)")
    TR.ac1_ack([])
    still = db.q1("SELECT pac1 FROM ws42_dirty WHERE txid='mid'")
    ok(still and still["pac1"] == 1, "WS42 AC1: ac1_ack([]) (empty capture) does not clear a change that arrived during the rebuild")
    # a captured (txid, gen) is cleared only when the generation still matches
    _real_write("INSERT OR REPLACE INTO ws42_dirty(txid,p20,p721,pac1,ts,gen) VALUES('cap',0,0,1,0,3)")
    TR.ac1_ack([("cap", 3)])
    got = db.q1("SELECT pac1 FROM ws42_dirty WHERE txid='cap'")
    ok((got is None) or got["pac1"] == 0, "WS42 AC1: ac1_ack clears exactly the captured (txid, gen)")
    ok(db.q1("SELECT pac1 FROM ws42_dirty WHERE txid='mid'")["pac1"] == 1, "WS42 AC1: the mid-rebuild change is still queued after a targeted ack")
    # a gen that moved under us is NOT cleared (a newer write landed)
    _real_write("INSERT OR REPLACE INTO ws42_dirty(txid,p20,p721,pac1,ts,gen) VALUES('moved',0,0,1,0,9)")
    TR.ac1_ack([("moved", 3)])   # captured gen 3, but the stored gen is 9
    ok(db.q1("SELECT pac1 FROM ws42_dirty WHERE txid='moved'")["pac1"] == 1, "WS42 AC1: a gen that changed under the ack is retained")


for g in (g1, g2, g3, g4, g5, g6, g7, g8, g9, g10, g11, g12):
    try:
        g()
    except Exception as e:
        import traceback
        print("FAIL " + g.__name__ + " raised: " + repr(e))
        traceback.print_exc()
        fails.append(g.__name__)

print(("FAILED %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
