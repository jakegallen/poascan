"""WS38 Round 18 round-3 fixes, behind POASCAN_WS38_R18_FIXES. All local, no network, temp database. Proves the four
remaining must-fixes the round-3 review raised:
  * P1-1: a watermark is recorded for a fill final ONLY in local txs (projected filled before resolve/record_node_fill),
    a published escrow refund, and a segment-boundary refund. None recorded one before, so a pre-change balance read fresh.
  * P1-2: the first post-restart indexer replay does NOT regress a watermark below its persisted value (the durable
    baseline is faulted back in before recording), and a refused persist / a failed restore read is surfaced, not swallowed.
  * P1-3: an unproven cached reading does NOT reset the pending count (an intermediate reading then stays stale), and
    after two stacked changes a live reading that is truly caught up (nonce advanced by the pending count) recovers to fresh.
  * P2-4: the address route is capped by a hard overall budget (a 2 s build under a 0.5 s budget returns the light
    last-good payload within the budget), and /api/summary serves the warm swap-status + concentration snapshot instead
    of computing them on the request thread.
  * flag off: every new behavior is a no-op, byte-identical to WS37.
Run: PYTHONPATH=sdk/python python3 tools/swap_ws38_round3_test.py"""
import os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POA_BASE="http://127.0.0.1:9",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws38r3.db"), POASCAN_SEGMENTS="1", POASCAN_SWAP_V2="1")
ALL = ("POASCAN_WS38_R18_FIXES", "POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES",
       "POASCAN_R15_MM_AND_INDEXING")
for k in ALL:
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S, indexer as SI, state as SST
import importlib
SAPI = importlib.import_module("poascan.swap.api")   # the submodule (the package rebinds the name 'api' to a function)
from poascan import accountlive as AL, swapbalance as SB, server as SRV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

def on():
    for k in ALL: os.environ[k] = "1"
def off38():
    os.environ["POASCAN_WS38_R18_FIXES"] = "0"   # WS35/36/37 stay on; only the WS38 flag flips

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
MAKER2 = "poa1" + "n" * 38
OID = "f" * 64
OID2 = "e" * 64
TXID = "a" * 64
T0 = 1_900_000_000
PRE = "3968203.185000"
MID = "3968198.185000"    # reflects only the first of two changes (an intermediate reading)
POST = "3968193.185000"

def live_doc(balance=PRE, nonce=39, addr=MAKER, stale=False, warming=False):
    return {"addr": addr, "balance": balance, "balance_n": None, "spendable": 10.0, "locked": 0.0, "next_nonce": nonce,
            "epoch": None, "as_of": {"height": None, "tail_ts": None, "push_seq": None, "live": True}, "as_of_ts": None,
            "source": "live", "stale": stale, "warming": warming}

def reset_mem():
    with AL._lock:
        AL._cache.clear(); AL._gen.clear(); AL._force_refresh.clear(); AL._wm.clear()
def wipe_wm_table():
    try: db.write("DELETE FROM swap_bal_wm")
    except Exception: pass
def prime(addr=MAKER, balance=PRE, nonce=39, read_at=T0 - 100):
    with AL._lock:
        AL._cache[addr] = (read_at + AL.ACCOUNT_TTL, live_doc(balance, nonce, addr), read_at, None)
def quote_out(addr=MAKER, balance=PRE, as_of=T0):
    return dict(address=addr, balance=balance, balance_as_of=as_of, balance_source="explorer/address", balance_stale=False)
def seed_open(oid=OID, maker=MAKER):
    for t in ("swaps", "swap_events", "swap_node_fills", "txs"):
        try: H.write("DELETE FROM %s" % t)
        except Exception: pass
    H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
            (oid, maker, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))

# ===================== P1-1: a watermark on a local-txs-only fill =====================
on(); reset_mem(); wipe_wm_table(); seed_open()
# a final LOCAL tx (txs.final=1) whose swap_events row is NOT marked final yet: resolve()/record_node_fill have not run
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,0,0)", (TXID, OID, "swap-fill", TAKER, T0))
H.write("INSERT INTO txs(id, ts, final) VALUES(?,?,1)", (TXID, T0))
rows = S.project_rows([{"offer_id": OID, "maker": MAKER, "status": "open"}])
check("P1-1: a local-txs-only fill projects filled", bool(rows) and rows[0].get("status") == "filled")
check("P1-1: a local-txs-only fill records the maker watermark", AL.watermark(MAKER) is not None)
check("P1-1: a local-txs-only fill records the taker watermark", AL.watermark(TAKER) is not None)
off38(); reset_mem(); wipe_wm_table()
rows_off = S.project_rows([{"offer_id": OID, "maker": MAKER, "status": "open"}])
check("P1-1 flag off: no event projection (reads open)", rows_off[0].get("status") == "open")
check("P1-1 flag off: no watermark recorded", AL.watermark(MAKER) is None)

# ===================== P1-1: a watermark on a published escrow refund =====================
on(); reset_mem(); wipe_wm_table()
H.write("DELETE FROM swaps")
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?,?)",
        (OID, MAKER, 10.0, "expired", T0 - 10000, T0 - 10000, T0 - 9000))
_orig_er = H.escrow_refunds
H.escrow_refunds = lambda: {OID: {"amount": 10.0, "epoch": 5, "close_ts": T0, "offer": OID, "maker": MAKER}}
os.environ["POASCAN_SWAP_V2"] = "0"   # skip the v2 enrich passes; the WS38 escrow-refund hook is not gated under v2
try:
    er_rows = SAPI.enrich([dict(r) for r in H.q("SELECT * FROM swaps WHERE offer_id=?", (OID,))])
finally:
    os.environ["POASCAN_SWAP_V2"] = "1"; H.escrow_refunds = _orig_er
check("P1-1: a published escrow refund is applied", bool(er_rows) and er_rows[0].get("escrow_refund"))
check("P1-1: a published escrow refund records the maker watermark", AL.watermark(MAKER) is not None)
# flag off: the refund is still applied but no watermark is recorded
off38(); reset_mem(); wipe_wm_table()
H.escrow_refunds = lambda: {OID: {"amount": 10.0, "epoch": 5, "close_ts": T0, "offer": OID, "maker": MAKER}}
os.environ["POASCAN_SWAP_V2"] = "0"
try:
    er_off = SAPI.enrich([dict(r) for r in H.q("SELECT * FROM swaps WHERE offer_id=?", (OID,))])
finally:
    os.environ["POASCAN_SWAP_V2"] = "1"; H.escrow_refunds = _orig_er
check("P1-1 flag off: the escrow refund is still applied (byte-identical)", bool(er_off) and er_off[0].get("escrow_refund"))
check("P1-1 flag off: no escrow-refund watermark recorded", AL.watermark(MAKER) is None)

# ===================== P1-1: a watermark on a segment-boundary refund =====================
def seg_row(maker=MAKER2):
    return {"offer_id": OID2, "maker": maker, "status": "expired", "created_ts": T0 - 1000, "last_open_seen": T0 - 100,
            "fill_txid": None, "cancel_txid": None}
CUTS = [{"ts": T0, "label": "seg2", "notice_id": "n1", "txid": "c" * 64, "segment": 2}]
on(); reset_mem(); wipe_wm_table()
_orig_cuts = H.segment_cuts
H.segment_cuts = lambda: CUTS
try:
    r_seg = seg_row(); SST.correct([r_seg])
finally:
    H.segment_cuts = _orig_cuts
check("P1-1: a segment-boundary refund is applied", r_seg.get("status") == "refunded" and (r_seg.get("refund_basis") or {}).get("kind") == "segment_boundary")
check("P1-1: a segment-boundary refund records the maker watermark", AL.watermark(MAKER2) is not None)
off38(); reset_mem(); wipe_wm_table()
H.segment_cuts = lambda: CUTS
try:
    r_seg_off = seg_row(); SST.correct([r_seg_off])
finally:
    H.segment_cuts = _orig_cuts
check("P1-1 flag off: the segment refund is still applied (byte-identical)", r_seg_off.get("status") == "refunded")
check("P1-1 flag off: no segment-refund watermark recorded", AL.watermark(MAKER2) is None)

# ===================== P1-2: a post-restart replay does not regress the watermark =====================
on(); reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)          # change 1: baseline PRE, pending 1
AL.invalidate(MAKER, now=T0 + 1)      # change 2 (no proven reading in between): baseline PRE, pending 2
wm0 = AL.watermark(MAKER)
check("P1-2 setup: a persisted baseline PRE with pending >= 2", wm0["pre_balance"] == PRE and (wm0.get("pending") or 0) >= 2)
persisted0 = db.q1("SELECT ts, pre_balance FROM swap_bal_wm WHERE addr=?", (MAKER,)) or {}
# simulate a restart: the in-memory map AND the account cache are empty (as after a boot); dedupe sets are empty too
with AL._lock: AL._wm.clear(); AL._cache.clear()
AL.invalidate(MAKER, now=T0 + 2)      # the first post-restart indexer replay of the historical change
wmR = AL.watermark(MAKER)
check("P1-2: the replay keeps the persisted pre-change baseline (not an empty one)", wmR["pre_balance"] == PRE)
check("P1-2: the replay does not regress the watermark ts below persisted", wmR["ts"] >= persisted0.get("ts"))
check("P1-2: the durable baseline is still PRE after the replay",
      (db.q1("SELECT pre_balance FROM swap_bal_wm WHERE addr=?", (MAKER,)) or {}).get("pre_balance") == PRE)
# a WS37-would-be-fresh old live read is still stale after the restore
out = quote_out(MAKER, T0 + 30)
SB.apply_r17_account(out, MAKER, live_doc(PRE), T0 + 30, 0, now=T0 + 30, nested=False)
check("P1-2: an old live read after the restored replay still reads stale", out["balance_stale"] is True)

# ===================== P1-2: a refused persist / a failed restore are surfaced =====================
on()
AL._wm_ensure()   # make sure the durable table exists so the refusal is the write, not the create
base_p = AL._WM_PERSIST_FAIL[0]
_orig_write = db.write
db.write = lambda *a, **k: False   # simulate the request-path write lock busy (try_write returns False)
try:
    ok = AL._wm_persist(MAKER, T0 + 5, PRE, 39, 1, T0 + 5)
finally:
    db.write = _orig_write
check("P1-2: a refused durable persist returns False", ok is False)
check("P1-2: a refused durable persist is surfaced (counter increments)", AL._WM_PERSIST_FAIL[0] > base_p)
base_r = AL._WM_RESTORE_FAIL[0]
_orig_q1 = db.q1
def _boom(*a, **k): raise RuntimeError("db read down")
db.q1 = _boom
try:
    with AL._lock: AL._wm.pop(MAKER, None)
    rr = AL._wm_restore(MAKER)
finally:
    db.q1 = _orig_q1
check("P1-2: a failed durable restore read returns None", rr is None)
check("P1-2: a failed durable restore read is surfaced (counter increments)", AL._WM_RESTORE_FAIL[0] > base_r)
# flag off: persist is a no-op (invalidate records nothing), byte-identical
off38(); reset_mem()
check("P1-2 flag off: invalidate records no watermark", (AL.invalidate(MAKER, now=T0) or AL.watermark(MAKER)) is None)

# ===================== P1-3: an unproven cached reading does not reset pending =====================
on(); reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)          # change 1: baseline PRE, pending 1
# an UNPROVEN non-stale reading (balance unchanged, nonce unchanged -> not proven against the watermark) lands in cache
with AL._lock: AL._cache[MAKER] = (T0 + 5 + AL.ACCOUNT_TTL, live_doc(PRE, 39), T0 + 5, None)
AL.invalidate(MAKER, now=T0 + 10)     # change 2: the unproven reading must NOT reset pending to 1
wmu = AL.watermark(MAKER)
check("P1-3: an unproven cached reading does not reset the pending count", (wmu.get("pending") or 0) >= 2)
check("P1-3: the original pre-change baseline is kept", wmu["pre_balance"] == PRE)
outm = quote_out(MAKER, T0 + 20)
SB.apply_r17_account(outm, MAKER, live_doc(MID, 39), T0 + 20, 0, now=T0 + 20, nested=False)
check("P1-3: an intermediate reading then stays stale (not falsely fresh)", outm["balance_stale"] is True)

# ===================== P1-3: a live reading recovers to fresh once truly caught up on stacked changes =====================
on(); reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)          # change 1 baseline PRE pending 1
AL.invalidate(MAKER, now=T0 + 1)      # change 2 pending 2 (cached stale after the first invalidate)
check("P1-3 setup: two stacked changes keep pending >= 2", (AL.watermark(MAKER).get("pending") or 0) >= 2)
caught = live_doc(POST, 41)           # a LIVE doc (no checkpoint), nonce advanced by 2 == the pending count: truly caught up
outc = quote_out(MAKER, T0 + 30)
mc = SB.apply_r17_account(outc, MAKER, caught, T0 + 30, 0, now=T0 + 30, nested=False)
check("P1-3: a live doc caught up on all stacked changes (nonce +pending) recovers to fresh", mc is False and outc["balance_stale"] is False)
check("P1-3: the recovered fresh balance is the post-change value", outc["balance"] == POST)
inter = live_doc(MID, 40)             # nonce advanced by only 1 of 2: an intermediate reading
outi = quote_out(MAKER, T0 + 31)
SB.apply_r17_account(outi, MAKER, inter, T0 + 31, 0, now=T0 + 31, nested=False)
check("P1-3: an intermediate live doc (nonce +1 of 2) stays stale", outi["balance_stale"] is True)

# ===================== P2-4: a hard overall budget on the address route =====================
on()
LIGHT = {"address": MAKER, "balance": PRE, "balance_as_of": T0, "balance_source": "last_known"}
def _slow_build():
    time.sleep(2.0); return ({"address": MAKER, "balance": POST, "balance_stale": False}, False)
t0 = time.time()
res, _flag = SRV._bounded_addr(MAKER, _slow_build, 0.5, light=lambda ad: dict(LIGHT))
elapsed = time.time() - t0
check("P2-4: a slow address build is capped at the budget, not held for the full read", elapsed < 1.5)
check("P2-4: the bounded answer is the light last-good payload", res.get("balance") == PRE)
check("P2-4: the bounded answer is marked stale with a refresh hint", res.get("balance_stale") is True and res.get("refresh_pending") is True)
def _fast_build():
    return ({"address": MAKER, "balance": POST, "balance_stale": False}, False)
res2, _f2 = SRV._bounded_addr(MAKER, _fast_build, 5.0, light=lambda ad: dict(LIGHT))
check("P2-4: a fast build returns its real result within the budget", res2.get("balance") == POST)

# ===================== P2-4: /api/summary serves the warm snapshot off the request thread =====================
on()
with SRV._SUMMARY_LOCK:
    SRV._SUMMARY_LAST["swaps"] = {"status": "snap"}; SRV._SUMMARY_LAST["concentration"] = {"c": 1}
_orig_status = SRV.SC.status; _orig_conc = SRV.A.concentration
def _nope(*a, **k): raise RuntimeError("must not compute swap status/concentration on the request thread")
SRV.SC.status = _nope; SRV.A.concentration = _nope
try:
    sw, conc = SRV._summary_swaps_conc()
finally:
    SRV.SC.status = _orig_status; SRV.A.concentration = _orig_conc
check("P2-4: summary serves the warm swap-status snapshot (not computed on the request thread)", sw == {"status": "snap"})
check("P2-4: summary serves the warm concentration snapshot", conc == {"c": 1})
# flag off: the request thread computes on-thread exactly as before (byte-identical)
off38()
with SRV._SUMMARY_LOCK:
    SRV._SUMMARY_LAST["swaps"] = {"status": "snap"}; SRV._SUMMARY_LAST["concentration"] = {"c": 1}
SRV.SC.status = lambda *a, **k: {"status": "computed"}; SRV.A.concentration = lambda *a, **k: {"c": 2}
try:
    sw_off, conc_off = SRV._summary_swaps_conc()
finally:
    SRV.SC.status = _orig_status; SRV.A.concentration = _orig_conc
check("P2-4 flag off: summary computes swap status on the request thread (byte-identical)", sw_off == {"status": "computed"})

# =====================================================================================================================
# WS38 Round 18 round-4 reproductions (the four must-fixes the round-4 review raised). Flag off: every one is a no-op.
# =====================================================================================================================
M3 = "poa1" + "p" * 38      # addresses/ids distinct from the ones above, so a seen-dedupe row from a prior block never collides
T3 = "poa1" + "q" * 38
OID3 = "1" * 64
OID4 = "2" * 64
TXID3 = "3" * 64
TXID4 = "4" * 64

def wipe_seen():
    for t in ("swap_wm_seen",):
        try: db.write("DELETE FROM %s" % t)
        except Exception: pass
    for mp, lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
        try:
            with lk: mp.clear()
        except Exception: pass
    with AL._wm_retry_lock: AL._wm_retry.clear()

# ===================== R4 P1-1: store.statuses() records the watermark, independent of endpoint =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen()
seed_open(OID3, M3)
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,0,0)", (TXID3, OID3, "swap-fill", T3, T0))
H.write("INSERT INTO txs(id, ts, final) VALUES(?,?,1)", (TXID3, T0))
st = S.statuses([OID3])
check("R4 P1-1: statuses() projects a local-txs-only fill filled", st.get(OID3) == "filled")
check("R4 P1-1: statuses() records the maker watermark (endpoint-independent)", AL.watermark(M3) is not None)
check("R4 P1-1: statuses() records the taker watermark (endpoint-independent)", AL.watermark(T3) is not None)
off38(); reset_mem(); wipe_wm_table(); wipe_seen()
st_off = S.statuses([OID3])
check("R4 P1-1 flag off: statuses records no watermark (byte-identical)", AL.watermark(M3) is None)

# ===================== R4 P1-1: fast finalization records the watermark even when resolve() returns early =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _t in ("swaps", "swap_events", "swap_node_fills", "txs"):
    try: H.write("DELETE FROM %s" % _t)
    except Exception: pass
# a final swap-fill event linked to an offer that has NO swaps row: resolve() hits `if not r: return` and records nothing
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,1,?,0,?)",
        (TXID4, OID4, "swap-fill", T3, T0, T0, T0))
reset_mem()
SI.resolve(OID4, T0)
check("R4 P1-1: resolve() alone records no watermark when the swaps row is absent (returns early)", AL.watermark(T3) is None)
SI._note_fast_final(TXID4, OID4, T0)
check("R4 P1-1: fast finalization records the taker watermark even when resolve() returns early", AL.watermark(T3) is not None)
off38(); reset_mem(); wipe_wm_table(); wipe_seen()
SI._note_fast_final(TXID4, OID4, T0); on()
check("R4 P1-1 flag off: fast finalization records no watermark (byte-identical)", AL.watermark(T3) is None)

# ===================== R4 P1-2: a boot replay through the durable dedupe does NOT inflate pending =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M3, PRE, 5)
AL.invalidate(M3, now=T0, ident="offer:boot:" + M3, signer=True)
check("R4 P1-2: the first apply records pending 1", (AL.watermark(M3).get("pending") or 0) == 1)
with AL._lock: AL._wm.clear(); AL._cache.clear()   # simulate a restart: in-memory empty, the durable watermark + seen rows survive
for mp, lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
    with lk: mp.clear()
AL.invalidate(M3, now=T0 + 2, ident="offer:boot:" + M3, signer=True)   # the boot replay of the SAME offer-create
check("R4 P1-2: the boot replay does not inflate pending (durable dedupe)", (AL.watermark(M3).get("pending") or 0) == 1)

# ===================== R4 P1-2: _wm_restore fails CLOSED on a read error (no false-fresh), no baseline wipe =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M3, PRE, 5)
AL.invalidate(M3, now=T0, ident="offer:fc:" + M3, signer=True)
base_pre = (db.q1("SELECT pre_balance FROM swap_bal_wm WHERE addr=?", (M3,)) or {}).get("pre_balance")
with AL._lock: AL._wm.pop(M3, None)   # force a durable restore on the next read
_orig_q1 = db.q1
def _boom_r4(*a, **k): raise RuntimeError("db read down")
db.q1 = _boom_r4
try:
    wmf = AL.watermark(M3)
    outfc = quote_out(M3, PRE, T0 + 30)
    SB.apply_r17_account(outfc, M3, live_doc(PRE, 5, addr=M3), T0 + 30, 0, now=T0 + 30, nested=False)
finally:
    db.q1 = _orig_q1
check("R4 P1-2: a restore read error fails CLOSED (watermark present, not None)", isinstance(wmf, dict) and bool(wmf.get("ts")))
check("R4 P1-2: a pre-change balance reads STALE under a restore read error (not false-fresh)", outfc["balance_stale"] is True)
with AL._lock: AL._wm.pop(M3, None)
db.q1 = _boom_r4
try:
    AL.invalidate(M3, now=T0 + 40, ident="change:fc:" + M3, signer=False)   # an invalidation while the restore read errors
finally:
    db.q1 = _orig_q1
check("R4 P1-2: an invalidation during a restore error does not wipe the durable baseline",
      (db.q1("SELECT pre_balance FROM swap_bal_wm WHERE addr=?", (M3,)) or {}).get("pre_balance") == base_pre)

# ===================== R4 P1-2: a refused persist is retried on a later read and only then marked seen =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M3, PRE, 5)
AL._wm_ensure(); AL._seen_ensure()
_orig_write = db.write
db.write = lambda *a, **k: False   # every durable write refused (write lock busy)
try:
    AL.invalidate(M3, now=T0, ident="offer:retry:" + M3, signer=True)
finally:
    db.write = _orig_write
check("R4 P1-2: a refused persist leaves the identity NOT durably seen (so a restart replays it)", AL._seen_ident("offer:retry:" + M3) is False)
check("R4 P1-2: a refused persist is queued for retry", M3 in AL._wm_retry)
_ = AL.watermark(M3)   # a later read flushes the retry with a working write
check("R4 P1-2: a later read retries the persist (now durable)", (db.q1("SELECT pending FROM swap_bal_wm WHERE addr=?", (M3,)) or {}).get("pending") == 1)
check("R4 P1-2: once the retry lands the identity is marked seen", AL._seen_ident("offer:retry:" + M3) is True)
check("R4 P1-2: the retry queue is drained", M3 not in AL._wm_retry)

# ===================== R4 P1-3: a maker-create-then-taker-fill recovers (signer-nonce), durable cleared once proven =====================
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M3, PRE, 5)
AL.invalidate(M3, now=T0, ident="offer:cf:" + M3, signer=True)       # maker SIGNS the create (nonce 5 -> 6): pending 1, signed 1
AL.invalidate(M3, now=T0 + 1, ident="fill:cf:" + M3, signer=False)   # a taker fills it; the maker does NOT sign: pending 2, signed 1
wmcf = AL.watermark(M3)
check("R4 P1-3: create then taker-fill stacks pending 2 with signed 1", (wmcf.get("pending") or 0) == 2 and wmcf.get("signed") == 1)
caught = live_doc(POST, 6, addr=M3)   # the maker's nonce advanced only once (the create); the balance moved to the post-fill value
outcf = quote_out(M3, PRE, T0 + 30)
mcf = SB.apply_r17_account(outcf, M3, caught, T0 + 30, 0, now=T0 + 30, nested=False)
check("R4 P1-3: a maker-create-then-taker-fill live reading RECOVERS to fresh (not stale forever)", mcf is False and outcf["balance_stale"] is False)
check("R4 P1-3: the recovered balance is the post-fill value", outcf["balance"] == POST)
check("R4 P1-3: the durable swap_bal_wm row is cleared once proven", db.q1("SELECT 1 FROM swap_bal_wm WHERE addr=?", (M3,)) is None)
check("R4 P1-3: without the signer fix (signed == pending) the same reading would stay stale",
      SB._balance_proven_fresh(caught, T0 + 30, {"ts": T0 + 1, "pre_balance": PRE, "pre_nonce": 5, "pending": 2, "signed": 2}) is False)

# ===================== R4 P2: the 5 s address worker inherits the REQUESTED segment =====================
import poascan.segments as _SG
on()
_oldBY, _oldNUM, _oldCUR = _SG.BY_N, _SG.NUMBERS, _SG.CURRENT
try:
    _SG.BY_N = {1: _SG.BY_N.get(1, {"label": "s1"}), 2: {"label": "s2", "chain_id": None}}
    _SG.NUMBERS = (1, 2); _SG.CURRENT = 2   # a two-segment world: the current segment is 2
    _captured = {}
    def _seg_build():
        _captured["seg"] = _SG.selected()   # what the WORKER thread reads
        return ({"address": M3, "balance": PRE}, False)
    _SG.set_selected(1)   # the request names ?segment=1 on the request thread
    SRV._bounded_addr(M3, _seg_build, 5.0, light=lambda ad: {"address": M3, "balance": PRE})
    check("R4 P2: the address worker builds in the REQUESTED segment (1), not the current (2)", _captured.get("seg") == 1)
    _SG.reset(); _captured.clear()
    SRV._bounded_addr(M3, _seg_build, 5.0, light=lambda ad: {"address": M3, "balance": PRE})
    check("R4 P2: with no ?segment= the worker reads the current segment (2)", _captured.get("seg") == 2)
finally:
    _SG.BY_N, _SG.NUMBERS, _SG.CURRENT = _oldBY, _oldNUM, _oldCUR
    _SG.reset()

for s in (PRE, MID, POST):
    check("no em/en dash in balance literal", nodash(s))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
