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
        AL._wm_exp.clear(); AL._wm_reload.clear()   # WS38 round-7: the expected-balance and reload side maps clear with _wm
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

# ============ R4 P1-3 (restored): a maker-create-then-taker-fill intermediate stays stale; the TRUE post-fill value
# RECOVERS to fresh on a LIVE document (not only a checkpointed one) ============
# The offer-create records the expected settled balance (a -poa delta from the proven baseline) and the fill carries it
# forward, so an ambiguous stacked non-signer reading recovers on a LIVE doc the moment the served balance matches the
# expectation (MID = create-only, never matches and stays stale; POST = the settled value, matches and recovers). Round-6
# wrongly inverted this to assert the live POST reading stayed stale (it required an exp_balance no caller fed); restored.
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M3, PRE, 5)
AL.invalidate(M3, now=T0, ident="offer:cf:" + M3, signer=True, balance_delta=-5)        # maker SIGNS the create (nonce 5 -> 6): pending 1, signed 1, expected settled MID
AL.invalidate(M3, now=T0 + 1, ident="fill:cf:" + M3, signer=False, balance_delta=-5)    # a taker fills it; the maker does NOT sign: pending 2, signed 1, expected settled POST
wmcf = AL.watermark(M3)
check("R4 P1-3: create then taker-fill stacks pending 2 with signed 1", (wmcf.get("pending") or 0) == 2 and wmcf.get("signed") == 1)
check("R4 P1-3: the stacked expected settled balance is the post-fill value", wmcf.get("exp_balance") == POST)
# the create-only intermediate (MID / nonce 6) reflects ONLY the create: it must NOT be served fresh on a live doc
out_int = quote_out(M3, PRE, T0 + 30)
m_int = SB.apply_r17_account(out_int, M3, live_doc(MID, 6, addr=M3), T0 + 30, 0, now=T0 + 30, nested=False)
check("R4 P1-3: a create-only intermediate LIVE reading (MID / nonce 6) is NOT served fresh", m_int is True and out_int["balance_stale"] is True)
check("R4 P1-3: mark_proven did not settle on the intermediate reading", (AL.watermark(M3) or {}).get("pending") == 2)
# the true post-fill reading (POST / nonce 6) on a LIVE doc (as_of live, tail_ts None) RECOVERS to fresh at once
out_live = quote_out(M3, PRE, T0 + 31)
m_live = SB.apply_r17_account(out_live, M3, live_doc(POST, 6, addr=M3), T0 + 31, 0, now=T0 + 31, nested=False)
check("R4 P1-3: the TRUE post-fill reading (POST / nonce 6) RECOVERS to fresh on a LIVE doc (not only a checkpoint)",
      m_live is False and out_live["balance_stale"] is False)
check("R4 P1-3: the recovered balance is the post-fill value", out_live["balance"] == POST)
check("R4 P1-3: the durable swap_bal_wm row is REBASED to the settled baseline once proven (not deleted)",
      (db.q1("SELECT pending FROM swap_bal_wm WHERE addr=?", (M3,)) or {}).get("pending") == 0)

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

# =====================================================================================================================
# WS38 Round 18 round-5 reproductions (the three P1 items the round-5 review raised). Flag off: every one is a no-op.
# =====================================================================================================================
B100, B95, B93, B90 = "100.000000", "95.000000", "93.000000", "90.000000"

# ----- P1-1: the INDEXER CYCLE records the watermark (no request-path swap read first) -----
# (a) a published escrow refund
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for t in ("swaps", "swap_events", "swap_node_fills", "txs"): H.write("DELETE FROM %s" % t)
OID_ER = "1" * 64; M_ER = "poa1" + "a" * 38
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?,?)",
        (OID_ER, M_ER, 10.0, "expired", T0 - 10000, T0 - 10000, T0 - 9000))
prime(M_ER, PRE, 5)
_orig_er = H.escrow_refunds
H.escrow_refunds = lambda: {OID_ER: {"amount": 10.0, "close_ts": T0, "offer": OID_ER, "maker": M_ER}}
try:
    SI._ws38_record_watermarks(T0)   # the INDEXER cycle, not SAPI.enrich / a request read
finally:
    H.escrow_refunds = _orig_er
check("R5 P1-1: the indexer cycle records the escrow-refund maker watermark (no swap read)", AL.watermark(M_ER) is not None)
out_er = quote_out(M_ER, PRE, T0 + 30)
SB.apply_r17_account(out_er, M_ER, live_doc(PRE, 5, addr=M_ER), T0 + 30, 0, now=T0 + 30, nested=False)
check("R5 P1-1: the pre-refund balance then reads stale (not served fresh)", out_er["balance_stale"] is True)

# (b) a segment-boundary refund
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for t in ("swaps", "swap_events", "swap_node_fills", "txs"): H.write("DELETE FROM %s" % t)
OID_SG = "2" * 64; M_SG = "poa1" + "e" * 38
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, last_open_seen, updated) VALUES(?,?,?,?,?,?)",
        (OID_SG, M_SG, "expired", T0 - 1000, T0 - 100, T0 - 100))
prime(M_SG, PRE, 5)
_orig_cuts = H.segment_cuts
H.segment_cuts = lambda: [{"ts": T0, "label": "seg2", "notice_id": "n1", "txid": "c" * 64, "segment": 2}]
try:
    SI._ws38_record_watermarks(T0)
finally:
    H.segment_cuts = _orig_cuts
check("R5 P1-1: the indexer cycle records the segment-boundary refund maker watermark (no swap read)", AL.watermark(M_SG) is not None)

# (c) a local-txs-only fill (txs.final=1, swap_events.final=0), read before any project/statuses/indexer finalize
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for t in ("swaps", "swap_events", "swap_node_fills", "txs"): H.write("DELETE FROM %s" % t)
OID_LF = "6" * 64; M_LF = "poa1" + "b" * 38; TK_LF = "poa1" + "c" * 38; TX_LF = "d" * 64
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
        (OID_LF, M_LF, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,0,0)", (TX_LF, OID_LF, "swap-fill", TK_LF, T0))
H.write("INSERT INTO txs(id, ts, final) VALUES(?,?,1)", (TX_LF, T0))
SI._ws38_record_watermarks(T0)   # the indexer cycle, not S.project_rows / S.statuses
check("R5 P1-1: the indexer cycle records the maker watermark for a local-txs-only fill", AL.watermark(M_LF) is not None)
check("R5 P1-1: the indexer cycle records the taker watermark for a local-txs-only fill", AL.watermark(TK_LF) is not None)
# flag off: the indexer pass records nothing (byte-identical)
off38(); reset_mem(); wipe_wm_table(); wipe_seen()
SI._ws38_record_watermarks(T0)
check("R5 P1-1 flag off: the indexer pass records no watermark", AL.watermark(M_LF) is None)

# ----- P1-2(a): a non-"no such table" error on the first table check FAILS CLOSED -----
on(); reset_mem(); wipe_wm_table(); wipe_seen()
M_FC = "poa1" + "f" * 38
with AL._lock: AL._wm.pop(M_FC, None)
AL._WM_TABLE[0] = False   # simulate the first table check after a boot
_orig_q1 = db.q1; _orig_write = db.write
def _locked(*a, **k): raise RuntimeError("database is locked")
db.q1 = _locked; db.write = _locked
out_fc = quote_out(M_FC, PRE, T0 + 30)
try:
    wm_fc = AL.watermark(M_FC)   # read while the DB errors: the fail-closed protection is transient
    SB.apply_r17_account(out_fc, M_FC, live_doc(PRE, 5, addr=M_FC), T0 + 30, 0, now=T0 + 30, nested=False)
finally:
    db.q1 = _orig_q1; db.write = _orig_write
AL._WM_TABLE[0] = True   # restore for the following blocks
check("R5 P1-2a: a non-'no such table' first-check error fails closed (unprovable sentinel, pre_balance None)",
      isinstance(wm_fc, dict) and wm_fc.get("pre_balance") is None and bool(wm_fc.get("ts")))
check("R5 P1-2a: the fail-closed sentinel marks the pre-change balance stale", out_fc["balance_stale"] is True)

# ----- P1-2(b): an empty baseline cached during a restore error is RELOADED once the DB recovers -----
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M_RL := "poa1" + "g" * 38, PRE, 5)
AL.invalidate(M_RL, now=T0, ident="offer:b5:" + M_RL, signer=True)   # persists a real durable baseline PRE
check("R5 P1-2b setup: a durable baseline PRE is persisted", (db.q1("SELECT pre_balance FROM swap_bal_wm WHERE addr=?", (M_RL,)) or {}).get("pre_balance") == PRE)
with AL._lock: AL._wm.clear(); AL._cache.clear()   # simulate a restart
_orig_q1 = db.q1; _orig_write = db.write
db.q1 = _locked; db.write = _locked
try:
    AL.invalidate(M_RL, now=T0 + 2, ident="change:b5b:" + M_RL, signer=True)   # restore errors -> empty baseline + reload-marked
finally:
    db.q1 = _orig_q1; db.write = _orig_write
with AL._lock: prov = AL._wm.get(M_RL)
check("R5 P1-2b: an invalidation during a restore error caches an empty baseline and marks it for reload",
      prov is not None and prov[1] is None and M_RL in AL._wm_reload)
wm_rl = AL.watermark(M_RL)   # the DB has recovered: this read reloads the durable baseline, replacing the empty one
check("R5 P1-2b: after DB recovery, watermark() reloads the durable baseline (not the empty one)", (wm_rl or {}).get("pre_balance") == PRE)
check("R5 P1-2b: the reload flag is cleared once reloaded", M_RL not in AL._wm_reload)
out_rl = quote_out(M_RL, PRE, T0 + 40)
m_rl = SB.apply_r17_account(out_rl, M_RL, live_doc(POST, 6, addr=M_RL), T0 + 40, 0, now=T0 + 40, nested=False)
check("R5 P1-2b: a caught-up live reading recovers to fresh after DB recovery (not stuck until a restart)", m_rl is False and out_rl["balance_stale"] is False)

# ----- P1-2(c): mark_proven REBASES the durable row (does not delete it) -----
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M_PC := "poa1" + "h" * 38, PRE, 5)
AL.invalidate(M_PC, now=T0, ident="change:c5:" + M_PC, signer=True)   # a cancel-like change: baseline PRE pending 1
out_pc = quote_out(M_PC, PRE, T0 + 20)
SB.apply_r17_account(out_pc, M_PC, live_doc(POST, 6, addr=M_PC), T0 + 20, 0, now=T0 + 20, nested=False)   # a proven reading settles
row_pc = db.q1("SELECT pre_balance, pending FROM swap_bal_wm WHERE addr=?", (M_PC,))
check("R5 P1-2c: mark_proven rebases the durable row (not deletes it)", row_pc is not None)
check("R5 P1-2c: the rebased durable row is the settled baseline (pending 0, balance POST)",
      (row_pc or {}).get("pending") == 0 and (row_pc or {}).get("pre_balance") == POST)
with AL._lock: AL._wm.clear(); AL._cache.clear()   # simulate a restart (the resolve() replay is skipped by the durable seen row)
out_lag = quote_out(M_PC, PRE, T0 + 40)
SB.apply_r17_account(out_lag, M_PC, live_doc(PRE, 5, addr=M_PC), T0 + 40, 0, now=T0 + 40, nested=False)
check("R5 P1-2c: after a restart a laggy pre-change reading is still stale (durable rebased, not gone)", out_lag["balance_stale"] is True)
out_st = quote_out(M_PC, PRE, T0 + 41)
m_st = SB.apply_r17_account(out_st, M_PC, live_doc(POST, 6, addr=M_PC), T0 + 41, 0, now=T0 + 41, nested=False)
check("R5 P1-2c: after a restart the settled reading still reads fresh", m_st is False and out_st["balance_stale"] is False)

# ----- P1-3: a maker-create-then-taker-fill intermediate reading is NOT proven; the post-fill value is served -----
on(); reset_mem(); wipe_wm_table(); wipe_seen(); prime(M_CF := "poa1" + "j" * 38, B100, 5)
AL.invalidate(M_CF, now=T0, ident="offer:cf5:" + M_CF, signer=True)                               # maker create (nonce 5 -> 6)
AL.invalidate(M_CF, now=T0 + 1, ident="fill:cf5:" + M_CF, signer=False, balance_after=B95)         # taker fill; expected settled 95
wm_cf = AL.watermark(M_CF)
check("R5 P1-3: create-then-fill stacks pending 2 / signed 1 and records the expected settled balance",
      (wm_cf.get("pending") or 0) == 2 and wm_cf.get("signed") == 1 and wm_cf.get("exp_balance") == B95)
out_int = quote_out(M_CF, B100, T0 + 30)
m_int = SB.apply_r17_account(out_int, M_CF, live_doc(B90, 6, addr=M_CF), T0 + 30, 0, now=T0 + 30, nested=False)
check("R5 P1-3: an intermediate create-only reading (90 / nonce 6) is NOT served fresh", m_int is True and out_int["balance_stale"] is True)
check("R5 P1-3: the intermediate value is not served", out_int.get("balance") != B90)
check("R5 P1-3: mark_proven did not settle on the intermediate reading", (AL.watermark(M_CF) or {}).get("pending") == 2)
out_post = quote_out(M_CF, B100, T0 + 31)
m_post = SB.apply_r17_account(out_post, M_CF, live_doc(B95, 6, addr=M_CF), T0 + 31, 0, now=T0 + 31, nested=False)
check("R5 P1-3: the true post-fill reading (95 / nonce 6) is served fresh", m_post is False and out_post["balance_stale"] is False)
check("R5 P1-3: the served balance is the post-fill value", out_post.get("balance") == B95)

# ============ R7 P1-3: the REAL host callers FEED the expected settled balance; the TRUE post-fill value recovers on a
# LIVE doc, and the expectation survives a restart ============
# Round-7: drive note_swap_offer(poa=...) + note_swap_fill(signer=taker, balances_after=...) (NOT AL.invalidate), so the
# fix is proven on the path the indexer uses. The create locks 10 POA (-10 -> expected B90); a partial fill settles the
# maker at B95. The create-only intermediate (B90) stays stale; the true post-fill reading (B95) recovers on a LIVE doc
# (not only a checkpoint); the expectation is durable, so after a restart the live reading still recovers.
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
    with _lk: _mp.clear()
M_RC = "poa1" + "k" * 38
TK_RC = "poa1" + "u" * 38
prime(M_RC, B100, 5)
H.note_swap_offer(M_RC, offer_id="rc" + "0" * 62, poa=10.0)                                              # REAL caller: create locks 10 POA (-10 -> expected B90), pending 1 signed 1
H.note_swap_fill([TK_RC, M_RC], fill_id="rcfill" + "0" * 58, signer=TK_RC, balances_after={M_RC: B95})   # REAL caller: a partial fill settles the maker at B95; the maker is a non-signer change
wm_rc = AL.watermark(M_RC)
check("R7 P1-3 real: note_swap_offer + note_swap_fill(signer=taker) stack pending 2 / signed 1 on the maker",
      (wm_rc.get("pending") or 0) == 2 and wm_rc.get("signed") == 1)
check("R7 P1-3 real: the real callers feed the maker's expected settled balance (B95)", wm_rc.get("exp_balance") == B95)
out_rc = quote_out(M_RC, B100, T0 + 30)
m_rc = SB.apply_r17_account(out_rc, M_RC, live_doc(B90, 6, addr=M_RC), T0 + 30, 0, now=T0 + 30, nested=False)
check("R7 P1-3 real: a create-only intermediate LIVE reading (90 / nonce 6) is NOT served fresh", m_rc is True and out_rc["balance_stale"] is True)
check("R7 P1-3 real: the intermediate value is not served", out_rc.get("balance") != B90)
check("R7 P1-3 real: mark_proven did not settle on the intermediate reading", (AL.watermark(M_RC) or {}).get("pending") == 2)
out_rc2 = quote_out(M_RC, B100, T0 + 31)
m_rc2 = SB.apply_r17_account(out_rc2, M_RC, live_doc(B95, 6, addr=M_RC), T0 + 31, 0, now=T0 + 31, nested=False)
check("R7 P1-3 real: the TRUE post-fill reading (95 / nonce 6) RECOVERS to fresh on a LIVE doc (not only a checkpoint)",
      m_rc2 is False and out_rc2["balance_stale"] is False and out_rc2.get("balance") == B95)
# the expectation is durable: after a restart (in-memory maps cleared) the live reading still recovers
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
    with _lk: _mp.clear()
M_RS = "poa1" + "v" * 38
TK_RS = "poa1" + "s" * 38
prime(M_RS, B100, 5)
H.note_swap_offer(M_RS, offer_id="rs" + "0" * 62, poa=10.0)
H.note_swap_fill([TK_RS, M_RS], fill_id="rsfill" + "0" * 58, signer=TK_RS, balances_after={M_RS: B95})
with AL._lock: AL._wm.clear(); AL._wm_exp.clear(); AL._cache.clear()   # simulate a restart BEFORE any proven reading
wm_rs = AL.watermark(M_RS)
check("R7 P1-3 real: after a restart the stacked expectation is restored from the durable row (pending 2 / signed 1 / exp B95)",
      (wm_rs.get("pending") or 0) == 2 and wm_rs.get("signed") == 1 and wm_rs.get("exp_balance") == B95)
out_rs = quote_out(M_RS, B100, T0 + 40)
m_rs = SB.apply_r17_account(out_rs, M_RS, live_doc(B90, 6, addr=M_RS), T0 + 40, 0, now=T0 + 40, nested=False)
check("R7 P1-3 real: after a restart the create-only intermediate is STILL not served fresh", m_rs is True and out_rs["balance_stale"] is True)
out_rsf = quote_out(M_RS, B100, T0 + 41)
m_rsf = SB.apply_r17_account(out_rsf, M_RS, live_doc(B95, 6, addr=M_RS), T0 + 41, 0, now=T0 + 41, nested=False)
check("R7 P1-3 real: after a restart the TRUE post-fill reading RECOVERS to fresh on a LIVE doc (expectation persisted)",
      m_rsf is False and out_rsf["balance_stale"] is False and out_rsf.get("balance") == B95)

# ============ R7 P1-3: create-then-cancel, post-fill-first and two-taker-fills all still RECOVER ============
# create-then-cancel: the maker signs BOTH the create and the cancel (nonsigned 0), so the post-cancel reading recovers
# via the nonce advance; the released escrow also rebalances the expectation back to B100.
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
    with _lk: _mp.clear()
M_CX = "poa1" + "x" * 38
prime(M_CX, B100, 5)
H.note_swap_offer(M_CX, offer_id="cx" + "0" * 62, poa=10.0)                                  # -10 -> expected B90, pending 1 signed 1
H.note_swap_change([M_CX], change_id="cx-cancel", signer=M_CX, poa=10.0, maker=M_CX)         # the maker signs the cancel: +10 -> expected B100, pending 2 signed 2
wm_cx = AL.watermark(M_CX)
check("R7 create-then-cancel: pending 2 / signed 2 (both signer), expectation rebalanced to B100",
      (wm_cx.get("pending") or 0) == 2 and wm_cx.get("signed") == 2 and wm_cx.get("exp_balance") == B100)
out_cx = quote_out(M_CX, B100, T0 + 30)
m_cx = SB.apply_r17_account(out_cx, M_CX, live_doc(B100, 7, addr=M_CX), T0 + 30, 0, now=T0 + 30, nested=False)
check("R7 create-then-cancel: the post-cancel reading (B100 / nonce 7) recovers to fresh (nonce advanced by the pending count)",
      m_cx is False and out_cx["balance_stale"] is False and out_cx.get("balance") == B100)

# post-fill-first: the first account reading after a create+fill already reflects the fill (B95); it recovers at once.
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock)):
    with _lk: _mp.clear()
M_PF = "poa1" + "y" * 38
TK_PF = "poa1" + "z" * 38
prime(M_PF, B100, 5)
H.note_swap_offer(M_PF, offer_id="pf" + "0" * 62, poa=10.0)
H.note_swap_fill([TK_PF, M_PF], fill_id="pffill" + "0" * 58, signer=TK_PF, balances_after={M_PF: B95})
out_pf = quote_out(M_PF, B100, T0 + 30)
m_pf = SB.apply_r17_account(out_pf, M_PF, live_doc(B95, 6, addr=M_PF), T0 + 30, 0, now=T0 + 30, nested=False)
check("R7 post-fill-first: the first reading already at the post-fill value (B95 / nonce 6) recovers to fresh at once",
      m_pf is False and out_pf["balance_stale"] is False and out_pf.get("balance") == B95)

# two-taker-fills: a maker offer partially filled by two takers stacks three changes (one signer create + two non-signer
# fills); an intermediate single-fill reading stays stale, the final settled reading recovers.
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock)):
    with _lk: _mp.clear()
M_2F = "poa1" + "p" * 38
TK_A = "poa1" + "q" * 38
TK_B = "poa1" + "r" * 38
prime(M_2F, B100, 5)
H.note_swap_offer(M_2F, offer_id="2f" + "0" * 62, poa=10.0)                                          # -10 -> expected B90
H.note_swap_fill([TK_A, M_2F], fill_id="2fa" + "0" * 61, signer=TK_A, balances_after={M_2F: B93})    # first partial fill settles the maker at B93
H.note_swap_fill([TK_B, M_2F], fill_id="2fb" + "0" * 61, signer=TK_B, balances_after={M_2F: B95})    # second partial fill settles the maker at B95
wm_2f = AL.watermark(M_2F)
check("R7 two-taker-fills: three stacked changes (pending 3 / signed 1), expectation at the final settled B95",
      (wm_2f.get("pending") or 0) == 3 and wm_2f.get("signed") == 1 and wm_2f.get("exp_balance") == B95)
out_mid2 = quote_out(M_2F, B100, T0 + 29)
m_mid2 = SB.apply_r17_account(out_mid2, M_2F, live_doc(B93, 6, addr=M_2F), T0 + 29, 0, now=T0 + 29, nested=False)
check("R7 two-taker-fills: an intermediate single-fill reading (B93) is NOT served fresh", m_mid2 is True and out_mid2["balance_stale"] is True)
out_2f = quote_out(M_2F, B100, T0 + 30)
m_2f = SB.apply_r17_account(out_2f, M_2F, live_doc(B95, 6, addr=M_2F), T0 + 30, 0, now=T0 + 30, nested=False)
check("R7 two-taker-fills: the final settled reading (B95 / nonce 6) recovers to fresh",
      m_2f is False and out_2f["balance_stale"] is False and out_2f.get("balance") == B95)

# ============ R6 P1-2 item 2: a provisional change during a restore error is MERGED, not dropped by the reload ============
on(); reset_mem(); wipe_wm_table(); wipe_seen()
for _mp, _lk in ((H._fill_seen, H._fill_seen_lock), (H._offer_seen, H._offer_seen_lock), (H._change_seen, H._change_seen_lock)):
    with _lk: _mp.clear()
M_MG = "poa1" + "w" * 38
prime(M_MG, B100, 5)
H.note_swap_change([M_MG], change_id="mg-cancel-1", signer=M_MG)   # REAL caller: a cancel the maker signs (pending 1, signed 1)
out_mg = quote_out(M_MG, B100, T0 + 20)
SB.apply_r17_account(out_mg, M_MG, live_doc(B95, 6, addr=M_MG), T0 + 20, 0, now=T0 + 20, nested=False)   # a proven reading settles it
row_mg = db.q1("SELECT pending, pre_balance FROM swap_bal_wm WHERE addr=?", (M_MG,))
check("R6 P1-2 item 2 setup: a proven post-cancel reading rebases the durable row to a settled baseline (pending 0, B95)",
      (row_mg or {}).get("pending") == 0 and (row_mg or {}).get("pre_balance") == B95)
with AL._lock: AL._wm.clear(); AL._wm_exp.clear(); AL._cache.clear()   # simulate a restart
with H._change_seen_lock: H._change_seen.clear()
_oq, _ow = db.q1, db.write
db.q1 = _locked; db.write = _locked
try:
    H.note_swap_change([M_MG], change_id="mg-cancel-2", signer=M_MG)   # a NEW cancel while the durable table is unreadable (restore error)
finally:
    db.q1 = _oq; db.write = _ow
with AL._lock: prov_mg = AL._wm.get(M_MG)
check("R6 P1-2 item 2: the new cancel during the outage caches a provisional entry marked for reload",
      prov_mg is not None and M_MG in AL._wm_reload)
wm_mg = AL.watermark(M_MG)   # the DB has recovered: the reload MERGES the provisional change onto the settled durable row
check("R6 P1-2 item 2: the reload adopts the durable proven baseline (B95) and keeps the provisional change (pending >= 1, not settled 0)",
      (wm_mg or {}).get("pre_balance") == B95 and (wm_mg.get("pending") or 0) >= 1)
check("R6 P1-2 item 2: the merged row is PERSISTED (durable pending no longer 0)",
      ((db.q1("SELECT pending FROM swap_bal_wm WHERE addr=?", (M_MG,)) or {}).get("pending") or 0) >= 1)
check("R6 P1-2 item 2: the reload flag is cleared once merged", M_MG not in AL._wm_reload)
out_pre = quote_out(M_MG, B100, T0 + 60)
m_pre = SB.apply_r17_account(out_pre, M_MG, live_doc(B95, 6, addr=M_MG), T0 + 60, 0, now=T0 + 60, nested=False)
check("R6 P1-2 item 2: a pre-new-cancel reading is NOT served fresh (the provisional change was not dropped)",
      m_pre is True and out_pre["balance_stale"] is True)

# ============ R8 P1-3: the cancel / revert / refund REAL callers feed the escrow delta and the non-signer flag ============
# Round-7 closed the main create-then-fill path; round-8 closes the callers that did not pass the delta. Each case drives
# the PRODUCTION caller (_note_fast_final, resolve, api.enrich, state.correct) stacked on a taker fill, and proves the
# maker's expectation tracks the settled balance so the true reading recovers on a LIVE doc instead of staying stale
# forever. (balances_after on note_swap_fill below has no production caller; it is test-only. Offers are all-or-nothing,
# so the production default is a full fill with NO balances_after, covered by the last case.)
B5OID = lambda a, b: (a + b * 62)[:64]
def _clear_all():
    on(); reset_mem(); wipe_wm_table(); wipe_seen()
    for t in ("swaps", "swap_events", "swap_node_fills", "txs"):
        try: H.write("DELETE FROM %s" % t)
        except Exception: pass

# ----- MF1: the _note_fast_final cancel fast path now passes poa/maker (the +poa release) -----
_clear_all()
M_NF = "poa1nfm" + "0" * 35; TK_NF = "poa1nft" + "0" * 35; OID_NF = B5OID("aa", "0"); TID_NF = B5OID("bb", "0")
prime(M_NF, B100, 5)
H.note_swap_offer(M_NF, offer_id=OID_NF, poa=10.0)                               # create: -10 -> exp B90, maker signs (nonce 5->6)
H.note_swap_fill([TK_NF, M_NF], fill_id="nff" + "0" * 61, signer=TK_NF)          # a taker fill stacked (maker non-signer): exp keeps B90
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?,?)",
        (OID_NF, M_NF, 10.0, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,1,0)", (TID_NF, OID_NF, "swap-cancel", M_NF, T0))
SI._note_fast_final(TID_NF, OID_NF, T0 + 2)                                       # REAL caller: cancel releases the escrow (+10 -> exp B100), maker signs (nonce 6->7)
wm_nf = AL.watermark(M_NF)
check("R8 MF1 _note_fast_final cancel: the +poa release is recorded (pending 3 / signed 2 / exp B100)",
      (wm_nf.get("pending") or 0) == 3 and wm_nf.get("signed") == 2 and wm_nf.get("exp_balance") == B100)
out_nfi = quote_out(M_NF, B100, T0 + 29)
m_nfi = SB.apply_r17_account(out_nfi, M_NF, live_doc(B90, 6, addr=M_NF), T0 + 29, 0, now=T0 + 29, nested=False)
check("R8 MF1 _note_fast_final cancel: a create-only intermediate (B90 / nonce 6) stays stale", m_nfi is True and out_nfi["balance_stale"] is True)
out_nf = quote_out(M_NF, B100, T0 + 30)
m_nf = SB.apply_r17_account(out_nf, M_NF, live_doc(B100, 7, addr=M_NF), T0 + 30, 0, now=T0 + 30, nested=False)
check("R8 MF1 _note_fast_final cancel: the true post-cancel reading (B100 / nonce 7) RECOVERS on a LIVE doc",
      m_nf is False and out_nf["balance_stale"] is False and out_nf.get("balance") == B100)

# ----- MF2: resolve() reverting a dropped CANCEL to the book re-locks the escrow (-poa), not another +poa -----
_clear_all()
M_RV = "poa1rvm" + "0" * 35; TK_RV = "poa1rvt" + "0" * 35; OID_RV = B5OID("cc", "0")
prime(M_RV, B100, 5)
H.note_swap_offer(M_RV, offer_id=OID_RV, poa=10.0)                               # create: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_RV, M_RV], fill_id="rvf" + "0" * 61, signer=TK_RV)          # a taker fill stacked (maker non-signer): exp keeps B90
H.note_swap_change([M_RV], change_id="rv-cancel", signer=M_RV, poa=10.0, maker=M_RV)   # the cancel became final: +10 -> exp B100, maker signs (nonce 6->7)
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen, expires_ts) VALUES(?,?,?,?,?,?,?,?)",
        (OID_RV, M_RV, 10.0, "cancelled", T0 - 100, T0 - 100, T0 + 10 ** 7, T0 + 10 ** 7))
SI.resolve(OID_RV, now=T0 + 3)                                                   # REAL caller: the cancel dropped, revert cancelled->book re-locks escrow (-10 -> exp B90) AND undoes the dropped cancel's signer count (nonce never consumed)
wm_rv = AL.watermark(M_RV)
check("R8 MF2 revert dropped cancel: resolve() applies -poa and UNDOES the dropped cancel's signer count (pending 4 / signed 1 / exp B90)",
      (wm_rv.get("pending") or 0) == 4 and wm_rv.get("signed") == 1 and wm_rv.get("exp_balance") == B90)
out_rvp = quote_out(M_RV, B100, T0 + 40)
m_rvp = SB.apply_r17_account(out_rvp, M_RV, live_doc(B100, 7, addr=M_RV), T0 + 40, 0, now=T0 + 40, nested=False)
check("R8 MF2 revert dropped cancel: the pre-revert released reading (B100 / nonce 7) is now stale (escrow re-locked)", m_rvp is True and out_rvp["balance_stale"] is True)
out_rv = quote_out(M_RV, B100, T0 + 41)
m_rv = SB.apply_r17_account(out_rv, M_RV, live_doc(B90, 6, addr=M_RV), T0 + 41, 0, now=T0 + 41, nested=False)
check("R8 MF2 revert dropped cancel: the true re-locked reading (B90 / nonce 6, the real chain state) RECOVERS on a LIVE doc",
      m_rv is False and out_rv["balance_stale"] is False and out_rv.get("balance") == B90)

# ----- MF2: resolve() reverting a dropped FILL to the book is POA-neutral (no delta). R15 on returns early, so the
# delta-0 branch is exercised with R15 off (it is the only state in which a filled row reverts). -----
_clear_all()
M_FR = "poa1frm" + "0" * 35; TK_FR = "poa1frt" + "0" * 35; OID_FR = B5OID("dd", "0")
prime(M_FR, B100, 5)
H.note_swap_offer(M_FR, offer_id=OID_FR, poa=10.0)                                           # create: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_FR, M_FR], fill_id="frf" + "0" * 61, signer=TK_FR, balances_after={M_FR: B90})   # the fill settles the maker at B90 (escrow consumed), non-signer (test-only balances_after)
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen, expires_ts) VALUES(?,?,?,?,?,?,?,?)",
        (OID_FR, M_FR, 10.0, "filled", T0 - 100, T0 - 100, T0 + 10 ** 7, T0 + 10 ** 7))
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "0"                                              # R15 on returns early for a filled->book revert; turn it off to exercise the branch
try:
    SI.resolve(OID_FR, now=T0 + 3)                                                           # REAL caller: filled->book is POA-neutral -> NO delta (exp stays B90), non-signer
finally:
    os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"
wm_fr = AL.watermark(M_FR)
check("R8 MF2 revert dropped fill: resolve() keeps the running expectation (no +poa), non-signer (pending 3 / signed 1 / exp B90)",
      (wm_fr.get("pending") or 0) == 3 and wm_fr.get("signed") == 1 and wm_fr.get("exp_balance") == B90)
out_frl = quote_out(M_FR, B100, T0 + 40)
m_frl = SB.apply_r17_account(out_frl, M_FR, live_doc(B100, 5, addr=M_FR), T0 + 40, 0, now=T0 + 40, nested=False)
check("R8 MF2 revert dropped fill: a laggy pre-trade reading (B100 / nonce 5) stays stale", m_frl is True and out_frl["balance_stale"] is True)
out_fr = quote_out(M_FR, B100, T0 + 41)
m_fr = SB.apply_r17_account(out_fr, M_FR, live_doc(B90, 6, addr=M_FR), T0 + 41, 0, now=T0 + 41, nested=False)
check("R8 MF2 revert dropped fill: the true post-fill reading (B90 / nonce 6) RECOVERS on a LIVE doc (not credited back to B100)",
      m_fr is False and out_fr["balance_stale"] is False and out_fr.get("balance") == B90)

# ----- MF3(a): the request-path escrow refund (api.enrich) feeds the PUBLISHED amount (preferred over swaps.poa) and
# marks the maker a non-signer. The published amount is 5 while swaps.poa is 10, proving the amount is used. -----
_clear_all()
M_E8 = "poa1e8m" + "0" * 35; TK_E8 = "poa1e8t" + "0" * 35; OID_X4 = B5OID("ee", "0"); OID_Z4 = B5OID("ff", "0")
prime(M_E8, B100, 5)
H.note_swap_offer(M_E8, offer_id=OID_X4, poa=10.0)                               # create X: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_E8, M_E8], fill_id="e8f" + "0" * 61, signer=TK_E8)          # a taker fill stacked on X (maker non-signer): exp keeps B90
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?,?)",
        (OID_Z4, M_E8, 10.0, "expired", T0 - 1000, T0 - 1000, T0 - 900))         # offer Z: swaps.poa 10, but the close publishes amount 5
_orig_er = H.escrow_refunds; os.environ["POASCAN_SWAP_V2"] = "0"                  # skip the v2 enrich passes; the escrow-refund hook is not gated under v2
H.escrow_refunds = lambda: {OID_Z4: {"amount": 5.0, "close_ts": T0, "offer": OID_Z4, "maker": M_E8}}
try:
    SAPI.enrich([{"offer_id": OID_Z4, "maker": M_E8, "status": "expired", "poa": 10.0}])   # REAL request-path caller
finally:
    H.escrow_refunds = _orig_er; os.environ["POASCAN_SWAP_V2"] = "1"
wm_e8 = AL.watermark(M_E8)
check("R8 MF3 request-path escrow refund: enrich feeds the PUBLISHED amount 5 (exp B95, not B100 from poa 10), maker non-signer (pending 3 / signed 1)",
      (wm_e8.get("pending") or 0) == 3 and wm_e8.get("signed") == 1 and wm_e8.get("exp_balance") == B95)
out_e8l = quote_out(M_E8, B100, T0 + 40)
m_e8l = SB.apply_r17_account(out_e8l, M_E8, live_doc(B90, 6, addr=M_E8), T0 + 40, 0, now=T0 + 40, nested=False)
check("R8 MF3 request-path escrow refund: a pre-refund reading (B90 / nonce 6) stays stale", m_e8l is True and out_e8l["balance_stale"] is True)
out_e8 = quote_out(M_E8, B100, T0 + 41)
m_e8 = SB.apply_r17_account(out_e8, M_E8, live_doc(B95, 6, addr=M_E8), T0 + 41, 0, now=T0 + 41, nested=False)
check("R8 MF3 request-path escrow refund: the true post-refund reading (B95 / nonce 6) RECOVERS on a LIVE doc",
      m_e8 is False and out_e8["balance_stale"] is False and out_e8.get("balance") == B95)

# ----- MF3(b): the segment-boundary refund (state.correct) feeds poa/maker and marks the maker a non-signer -----
_clear_all()
M_S8 = "poa1s8m" + "0" * 35; TK_S8 = "poa1s8t" + "0" * 35; OID_X5 = B5OID("1a", "0"); OID_W5 = B5OID("1b", "0")
prime(M_S8, B100, 5)
H.note_swap_offer(M_S8, offer_id=OID_X5, poa=10.0)                               # create X: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_S8, M_S8], fill_id="s8f" + "0" * 61, signer=TK_S8)          # a taker fill stacked (maker non-signer): exp keeps B90
_orig_cuts = H.segment_cuts
H.segment_cuts = lambda: [{"ts": T0, "label": "seg2", "notice_id": "n1", "txid": "cd" + "0" * 62, "segment": 2}]
try:
    SST.correct([{"offer_id": OID_W5, "maker": M_S8, "poa": 10.0, "status": "expired", "created_ts": T0 - 1000, "last_open_seen": T0 - 100}])   # REAL caller
finally:
    H.segment_cuts = _orig_cuts
wm_s8 = AL.watermark(M_S8)
check("R8 MF3 segref refund: state.correct feeds +poa (exp B100) and marks the maker non-signer (pending 3 / signed 1)",
      (wm_s8.get("pending") or 0) == 3 and wm_s8.get("signed") == 1 and wm_s8.get("exp_balance") == B100)
out_s8l = quote_out(M_S8, B100, T0 + 40)
m_s8l = SB.apply_r17_account(out_s8l, M_S8, live_doc(B90, 6, addr=M_S8), T0 + 40, 0, now=T0 + 40, nested=False)
check("R8 MF3 segref refund: a pre-refund reading (B90 / nonce 6) stays stale", m_s8l is True and out_s8l["balance_stale"] is True)
out_s8 = quote_out(M_S8, B100, T0 + 41)
m_s8 = SB.apply_r17_account(out_s8, M_S8, live_doc(B100, 6, addr=M_S8), T0 + 41, 0, now=T0 + 41, nested=False)
check("R8 MF3 segref refund: the true post-refund reading (B100 / nonce 6) RECOVERS on a LIVE doc",
      m_s8 is False and out_s8["balance_stale"] is False and out_s8.get("balance") == B100)

# ----- Production default: a FULL fill with NO balances_after keeps the maker at the create expectation (B90). The
# post-fill reading (B90 / nonce 6) recovers on a live doc; a laggy pre-trade reading (B100 / nonce 5) stays stale. -----
_clear_all()
M_PD = "poa1pdm" + "0" * 35; TK_PD = "poa1pdt" + "0" * 35
prime(M_PD, B100, 5)
H.note_swap_offer(M_PD, offer_id=B5OID("2a", "0"), poa=10.0)                     # create: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_PD, M_PD], fill_id="pdf" + "0" * 61, signer=TK_PD)          # PRODUCTION DEFAULT: full fill, NO balances_after -> maker keeps the create expectation B90
wm_pd = AL.watermark(M_PD)
check("R8 production default: a full fill with NO balances_after keeps the create expectation (pending 2 / signed 1 / exp B90)",
      (wm_pd.get("pending") or 0) == 2 and wm_pd.get("signed") == 1 and wm_pd.get("exp_balance") == B90)
out_pdl = quote_out(M_PD, B100, T0 + 29)
m_pdl = SB.apply_r17_account(out_pdl, M_PD, live_doc(B100, 5, addr=M_PD), T0 + 29, 0, now=T0 + 29, nested=False)
check("R8 production default: a laggy pre-trade reading (100.0 / nonce 5) stays stale", m_pdl is True and out_pdl["balance_stale"] is True)
out_pd = quote_out(M_PD, B100, T0 + 30)
m_pd = SB.apply_r17_account(out_pd, M_PD, live_doc(B90, 6, addr=M_PD), T0 + 30, 0, now=T0 + 30, nested=False)
check("R8 production default: the post-fill reading (90.0 / nonce 6) RECOVERS on a live doc",
      m_pd is False and out_pd["balance_stale"] is False and out_pd.get("balance") == B90)

# ----- R9: the ingest_swap_tx cancel path (the core-feed indexer caller) releases the maker's escrow and marks the maker a
# non-signer balance change, stacked on a taker fill, so the maker recovers on a live doc. Round-2 drove only the swap-fill
# path through ingest_swap_tx (swap_ws38_round2_test.py); this drives the production swap-cancel path through it. -----
_clear_all()
M_IG = "poa1igm" + "0" * 35; TK_IG = "poa1igt" + "0" * 35; OID_IG = B5OID("3a", "0"); TID_IG = B5OID("3b", "0")
prime(M_IG, B100, 5)
H.note_swap_offer(M_IG, offer_id=OID_IG, poa=10.0)                               # create: -10 -> exp B90, maker signs (nonce 5->6)
H.note_swap_fill([TK_IG, M_IG], fill_id="igf" + "0" * 61, signer=TK_IG)          # a taker fill stacked (maker non-signer): exp keeps B90
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?,?)",
        (OID_IG, M_IG, 10.0, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))
SI.ingest_swap_tx({"id": TID_IG, "type": "swap-cancel", "from_addr": M_IG, "body": {"offer": OID_IG}, "final": True, "ts": T0}, now=T0 + 2)   # REAL caller: a final cancel releases the escrow (+10 -> exp B100), maker signs (nonce 6->7)
wm_ig = AL.watermark(M_IG)
check("R9 ingest_swap_tx cancel: the +poa release is recorded through the real caller (pending 3 / signed 2 / exp B100)",
      (wm_ig.get("pending") or 0) == 3 and wm_ig.get("signed") == 2 and wm_ig.get("exp_balance") == B100)
out_igi = quote_out(M_IG, B100, T0 + 29)
m_igi = SB.apply_r17_account(out_igi, M_IG, live_doc(B90, 6, addr=M_IG), T0 + 29, 0, now=T0 + 29, nested=False)
check("R9 ingest_swap_tx cancel: a create-only intermediate (B90 / nonce 6) stays stale", m_igi is True and out_igi["balance_stale"] is True)
out_ig = quote_out(M_IG, B100, T0 + 30)
m_ig = SB.apply_r17_account(out_ig, M_IG, live_doc(B100, 7, addr=M_IG), T0 + 30, 0, now=T0 + 30, nested=False)
check("R9 ingest_swap_tx cancel: the true post-cancel reading (B100 / nonce 7) RECOVERS on a LIVE doc",
      m_ig is False and out_ig["balance_stale"] is False and out_ig.get("balance") == B100)

# ----- R10: a SECOND dropped cancel on the SAME offer (reverting to the SAME book status) must NOT be skipped as a
# duplicate. The revert dedupe key now carries the dropped cancel's txid (resolve:<offer>:<book>:<txid>), so the second
# revert re-locks the escrow and undoes that cancel's signer count too. With the old key (resolve:<offer>:<book>) the
# second revert collided with the first, was deduped by note_swap_change, and left the maker stuck at the released
# reading (B100 / nonce 7) forever stale. The revert stays non-signer (it never advances the maker's nonce). -----
_clear_all()
M_2C = "poa12cm" + "0" * 35; TK_2C = "poa12ct" + "0" * 35; OID_2C = B5OID("4a", "0")
C1 = B5OID("4b", "0"); C2 = B5OID("4c", "0")
prime(M_2C, B100, 5)
H.note_swap_offer(M_2C, offer_id=OID_2C, poa=10.0)                               # create: -10 -> exp B90 (nonce 5->6)
H.note_swap_fill([TK_2C, M_2C], fill_id="2cf" + "0" * 61, signer=TK_2C)          # a taker fill stacked (maker non-signer): exp keeps B90
H.note_swap_change([M_2C], change_id=C1, signer=M_2C, poa=10.0, maker=M_2C)      # first cancel C1 final: +10 -> exp B100, maker signs (nonce 6->7)
H.write("INSERT INTO swaps(offer_id, maker, poa, status, created_ts, updated, last_open_seen, expires_ts, cancel_txid) VALUES(?,?,?,?,?,?,?,?,?)",
        (OID_2C, M_2C, 10.0, "cancelled", T0 - 100, T0 - 100, T0 + 10 ** 7, T0 + 10 ** 7, C1))
SI.resolve(OID_2C, now=T0 + 3)                                                   # REAL caller: C1 dropped, revert cancelled->book (key resolve:...:C1) re-locks -10 -> exp B90, undoes C1's signer count
wm_2c1 = AL.watermark(M_2C)
check("R10 two dropped cancels: the FIRST dropped-cancel revert re-locks the escrow and undoes its signer count (exp B90 / signed 1)",
      wm_2c1.get("exp_balance") == B90 and wm_2c1.get("signed") == 1)
H.note_swap_change([M_2C], change_id=C2, signer=M_2C, poa=10.0, maker=M_2C)      # second cancel C2 final on the SAME offer: +10 -> exp B100, maker signs (nonce 6->7 again)
H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, updated=? WHERE offer_id=?", (C2, T0 - 50, OID_2C))
SI.resolve(OID_2C, now=T0 + 6)                                                   # REAL caller: C2 dropped, revert to the SAME book status (key resolve:...:C2) is NOT a duplicate of C1's revert
wm_2c2 = AL.watermark(M_2C)
check("R10 two dropped cancels: the SECOND dropped-cancel revert is NOT skipped as a duplicate (re-locks -poa -> exp B90, undoes signer -> signed 1)",
      wm_2c2.get("exp_balance") == B90 and wm_2c2.get("signed") == 1)
out_2cp = quote_out(M_2C, B100, T0 + 40)
m_2cp = SB.apply_r17_account(out_2cp, M_2C, live_doc(B100, 7, addr=M_2C), T0 + 40, 0, now=T0 + 40, nested=False)
check("R10 two dropped cancels: the stale released reading (B100 / nonce 7) stays stale after the second revert", m_2cp is True and out_2cp["balance_stale"] is True)
out_2c = quote_out(M_2C, B100, T0 + 41)
m_2c = SB.apply_r17_account(out_2c, M_2C, live_doc(B90, 6, addr=M_2C), T0 + 41, 0, now=T0 + 41, nested=False)
check("R10 two dropped cancels: the true re-locked reading (B90 / nonce 6) RECOVERS on a LIVE doc (the maker is NOT left stale)",
      m_2c is False and out_2c["balance_stale"] is False and out_2c.get("balance") == B90)

for s in (B100, B95, B90):
    check("no em/en dash in round-5 balance literal", nodash(s))

for s in (PRE, MID, POST):
    check("no em/en dash in balance literal", nodash(s))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
