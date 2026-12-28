"""WS38 Round 18 round-2 fixes, behind POASCAN_WS38_R18_FIXES. All local, no network, temp database. Proves the six
must-fixes the round-2 review raised:
  * P1 item 1: a watermark is recorded for EVERY balance-changing transition, not just offer ingestion and
    record_node_fill: a cancel (note_swap_change), an offer first seen through the book (apply_book), and a final
    swap-fill known only from swap_events (ingest_swap_tx) each record one.
  * P1 item 2: the watermark is durable. After a simulated restart (the in-memory map cleared, the DB kept) and after an
    eviction past ACCOUNT_MAX, watermark() restores it from the table, so an account read older than a recorded change
    still reads stale (WS37 would have read fresh).
  * P1 item 3: successive changes with no proven reading in between are ordering-safe. A create then a fill leaves two
    pending changes on one baseline; an INTERMEDIATE reading that reflects only the create is NOT served fresh, while a
    single pending change with the same moved reading IS, and a checkpointed document still proves it.
  * P2 item 4: close_memo honors the A.fast budget, so a cold gate miss inside a latency-bounded route raises Busy within
    the budget instead of blocking CM_WAIT + CM_COLD_WAIT (60 s + 240 s); the address and summary budget constants exist.
  * P2 item 5: a nested cold-load join waits for the WHOLE cold load (a 2.3 s compute, over the old 2 s cap), so two
    nested callers run it once, not twice.
  * P2 item 6: store.offer(), store.statuses() and stored_row_detail() all project a final swap-fill known only from
    swap_events, and local txs.final evidence counts even when the swap_events row is not marked final yet.
  * flag off: every new behavior is a no-op, byte-identical to WS37.
Run: python3 tools/swap_ws38_round2_test.py"""
import os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POA_BASE="http://127.0.0.1:9",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws38r2.db"), POASCAN_SEGMENTS="1", POASCAN_SWAP_V2="1")
ALL = ("POASCAN_WS38_R18_FIXES", "POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES",
       "POASCAN_R15_MM_AND_INDEXING")
for k in ALL:
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S, indexer as SI, stored_row_detail as _stored_row_detail
from poascan import accountlive as AL, swapbalance as SB, analytics as AN, server as SRV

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

# ===================== P1 item 1: a watermark on every balance-changing transition =====================
on(); reset_mem(); wipe_wm_table()
# (a) a cancel (the generic change hook) records the maker's watermark
H.note_swap_change([MAKER], change_id="cancel-1")
check("item 1: a cancel records the maker watermark", AL.watermark(MAKER) is not None)
prevts = AL.watermark(MAKER)["ts"]
H.note_swap_change([MAKER], change_id="cancel-1")   # same change id must not re-invalidate (dedup)
check("item 1: the same cancel id does not re-record", AL.watermark(MAKER)["ts"] == prevts)

# (b) an offer first seen through the book records the maker's watermark
reset_mem(); wipe_wm_table()
H.write("DELETE FROM swaps")
SI.apply_book([{"offer_id": OID2, "maker": MAKER2, "poa_locked": 10.0, "state": "open", "expires_ts": T0 + 10 ** 7,
                "want": {"chain": "solana", "asset": "SOL", "amount": 1.0, "to": "soAddr"}, "fee": {"fee_bp": 50}}], T0)
check("item 1: a book-only new offer records the maker watermark", AL.watermark(MAKER2) is not None)
_pend_before = (AL.watermark(MAKER2) or {}).get("pending")   # the single create is pending 1 on the maker
SI.apply_book([{"offer_id": OID2, "maker": MAKER2, "poa_locked": 10.0, "state": "open", "expires_ts": T0 + 10 ** 7,
                "want": {"chain": "solana", "asset": "SOL", "amount": 1.0, "to": "soAddr"}, "fee": {"fee_bp": 50}}], T0 + 5)
check("item 1: re-polling the same book offer does not re-record (dedup)",
      _pend_before == 1 and (AL.watermark(MAKER2) or {}).get("pending") == _pend_before)

# (c) a final swap-fill known only from swap_events (ingest, before resolve) records BOTH parties
reset_mem(); wipe_wm_table()
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_node_fills"); H.write("DELETE FROM swap_events")
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
        (OID, MAKER, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))
SI.ingest_swap_tx({"id": TXID, "type": "swap-fill", "from_addr": TAKER, "ts": T0, "final": True,
                   "body": {"offer": OID, "fill": {"offer": OID}}}, final=True, now=T0)
check("item 1: a swap_events-only fill records the taker watermark", AL.watermark(TAKER) is not None)
check("item 1: a swap_events-only fill records the maker watermark", AL.watermark(MAKER) is not None)

# ===================== P1 item 2: the watermark is durable (restart + eviction) =====================
on(); reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)
check("item 2: invalidate persists the watermark to the durable table",
      (db.q1("SELECT ts, pre_balance FROM swap_bal_wm WHERE addr=?", (MAKER,)) or {}).get("ts") == T0)
# simulate a restart: the in-memory map is lost, the DB survives
with AL._lock: AL._wm.clear()
restored = AL.watermark(MAKER)
check("item 2: watermark() restores from the table after a restart", restored is not None and restored["ts"] == T0)
check("item 2: the restored watermark keeps the pre-change reading", restored["pre_balance"] == PRE)
# the WS37-would-be-fresh read is now stale after the restart-restore
out = quote_out(MAKER, T0 + 30)
SB.apply_r17_account(out, MAKER, live_doc(PRE), T0 + 30, 0, now=T0 + 30, nested=False)
check("item 2: an old live read after a restored cancel still reads stale", out["balance_stale"] is True)
# eviction past ACCOUNT_MAX: force MAKER out of the in-memory map, then watermark() restores it
with AL._lock:
    for i in range(AL.ACCOUNT_MAX + 5):
        AL._wm["poa1evict%034d" % i] = (T0 + 1 + i, None, None, 1)
    AL._wm.pop(MAKER, None)
check("item 2: watermark() restores after an eviction too", AL.watermark(MAKER) is not None)

# ===================== P1 item 3: intermediate reading between two changes is not served fresh =====================
on(); reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)          # change 1 (offer create): baseline PRE, pending 1
AL.invalidate(MAKER, now=T0 + 1)      # change 2 (fill) before any proven reading: still baseline PRE, pending 2
wm = AL.watermark(MAKER)
check("item 3: two stacked changes keep pending >= 2", (wm.get("pending") or 0) >= 2)
check("item 3: two stacked changes keep the original baseline", wm["pre_balance"] == PRE)
# an INTERMEDIATE reading (moved from PRE to MID, reflecting only change 1) read after the latest change: NOT fresh
outm = quote_out(MAKER, T0 + 10)
SB.apply_r17_account(outm, MAKER, live_doc(MID), T0 + 10, 0, now=T0 + 10, nested=False)
check("item 3: an intermediate moved reading is NOT served fresh", outm["balance_stale"] is True)
# contrast: a SINGLE pending change with the same moved reading IS fresh (proves the gate is the pending count)
reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0)
out1 = quote_out(MAKER, T0 + 10)
SB.apply_r17_account(out1, MAKER, live_doc(MID), T0 + 10, 0, now=T0 + 10, nested=False)
check("item 3: a single pending change with a moved reading IS fresh", out1["balance_stale"] is False)
# and a checkpointed document at/after the latest change proves two stacked changes too
reset_mem(); wipe_wm_table(); prime(MAKER, PRE, 39)
AL.invalidate(MAKER, now=T0); AL.invalidate(MAKER, now=T0 + 1)
cp = dict(live_doc(POST)); cp["as_of"] = {"height": 1, "tail_ts": T0 + 2, "push_seq": None, "live": False}; cp["as_of_ts"] = T0 + 2; cp["source"] = "account"
outc = quote_out(MAKER, T0 + 2)
SB.apply_r17_account(outc, MAKER, cp, T0 + 2, 0, now=T0 + 2, nested=False)
check("item 3: a checkpointed doc at/after the latest change reads fresh", outc["balance_stale"] is False)

# ===================== P2 item 4: close_memo honors the fast budget =====================
check("item 4: the address budget constant exists", isinstance(SRV.ADDR_WAIT, float) and SRV.ADDR_WAIT > 0)
check("item 4: the summary snapshot interval constant exists", isinstance(SRV.WS38_SUMMARY_SNAP_S, float))

@AN.close_memo("ws38_r2_memo")
def _memo_fn():
    return 123

on()
# hold the close_memo gate on another thread so the request thread cannot get it, then prove it raises Busy FAST under
# A.fast (not after CM_WAIT + CM_COLD_WAIT). The gate is an RLock, so it must be held by a DIFFERENT thread.
held = threading.Event(); release = threading.Event()
def _hold_gate():
    AN._cm_gate.acquire(); held.set(); release.wait(10); AN._cm_gate.release()
hg = threading.Thread(target=_hold_gate, daemon=True); hg.start(); held.wait(2.0)
with AN._cm_lock:
    for k in list(AN._cm):
        if k[0] == "ws38_r2_memo": AN._cm.pop(k, None)   # cold: no last value to serve
raised = [False]; t0 = time.time()
try:
    with AN.fast(wait=0.4):
        _memo_fn()
except AN.Busy:
    raised[0] = True
elapsed = time.time() - t0
release.set(); hg.join(2)
check("item 4: a cold close_memo under fast raises Busy", raised[0] is True)
check("item 4: it raises within the budget, not after 300 s", elapsed < 10)

# flag off: the same cold gate miss does NOT raise Busy (it blocks until the gate frees, then computes)
off38()
held2 = threading.Event(); release2 = threading.Event()
def _hold_gate2():
    AN._cm_gate.acquire(); held2.set(); release2.wait(10); AN._cm_gate.release()
hg2 = threading.Thread(target=_hold_gate2, daemon=True); hg2.start(); held2.wait(2.0)
with AN._cm_lock:
    for k in list(AN._cm):
        if k[0] == "ws38_r2_memo": AN._cm.pop(k, None)
res = {}
def _call_off():
    try:
        with AN.fast(wait=0.4):
            res["v"] = _memo_fn()
    except AN.Busy:
        res["busy"] = True
co = threading.Thread(target=_call_off, daemon=True); co.start()
time.sleep(1.0)
check("item 4 flag off: a cold close_memo under fast does NOT raise Busy (byte-identical waits)", "busy" not in res)
release2.set(); co.join(5); hg2.join(2)
check("item 4 flag off: it computes once the gate frees", res.get("v") == 123)

# ===================== P2 item 5: a nested cold-load join waits the WHOLE cold load =====================
def run_slow_nested_join(compute_s):
    calls = [0]; started = threading.Event(); results = {}
    @AN.cached("ws38_slow_probe", ttl=15, light=True)
    def probe():
        calls[0] += 1; started.set(); time.sleep(compute_s); return "v-%d" % calls[0]
    def worker(name):
        AN._depth.n = 1; AN._depth.stack = set(); results[name] = probe()
    with AN._lock:
        for kk in list(AN._cache):
            if kk[0] == "ws38_slow_probe": AN._cache.pop(kk, None)
    AN._inflight.clear()
    t1 = threading.Thread(target=worker, args=("a",), daemon=True); t1.start(); started.wait(2.0)
    t2 = threading.Thread(target=worker, args=("b",), daemon=True); t2.start()
    t1.join(10); t2.join(10)
    return calls[0], results

on()
n_on, res_on = run_slow_nested_join(2.3)   # 2.3 s compute: over the old 2 s cap the peer used to give up and run its own
check("item 5: a 2.3 s nested cold load is joined, computed once (not the old double compute)", n_on == 1)
check("item 5: both nested callers get the single value", res_on.get("a") == res_on.get("b") == "v-1")

# ===================== P2 item 6: offer / statuses / stored_row_detail project event-fills + local txs =====================
def seed_open(oid=OID):
    H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_node_fills"); H.write("DELETE FROM swap_events")
    try: H.write("DELETE FROM txs")
    except Exception: pass
    H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
            (oid, MAKER, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))

on(); seed_open()
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,1,0)", (TXID, OID, "swap-fill", MAKER, T0))
check("item 6: store.offer() projects the event-fill to filled", S.offer(OID).get("status") == "filled")
check("item 6: store.statuses() projects the event-fill to filled", S.statuses([OID]).get(OID) == "filled")
check("item 6: stored_row_detail() projects the event-fill to filled", (_stored_row_detail(OID) or {}).get("offer", {}).get("status") == "filled")

# local txs.final evidence even when the swap_events row is NOT marked final yet
seed_open()
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,0,0)", (TXID, OID, "swap-fill", MAKER, T0))
H.write("INSERT INTO txs(id, ts, final) VALUES(?,?,1)", (TXID, T0))
check("item 6: a local final tx (swap_events not yet final) still projects filled", S.offer(OID).get("status") == "filled")

# flag off: none of the read paths project (byte-identical)
off38(); seed_open()
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,1,0)", (TXID, OID, "swap-fill", MAKER, T0))
check("item 6 flag off: store.offer() does not project (reads open)", S.offer(OID).get("status") == "open")
check("item 6 flag off: store.statuses() does not project (reads open)", S.statuses([OID]).get(OID) == "open")

for s in (PRE, MID, POST):
    check("no em/en dash in balance literal", nodash(s))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
