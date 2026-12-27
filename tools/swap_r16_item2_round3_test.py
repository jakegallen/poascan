"""WS36 Addendum 1 (Item 2 Part 2) Round 3, behind POASCAN_WS36_R16_ITEM2_FILLS. Proves the two carried-over must-fixes,
all local and off-network:
  A. STARVATION (carryover 8): the recover AND reconcile passes used a fixed newest-N window, so in a backlog larger than
     the window the older rows were NEVER tried. A TRUE rotating offer_id cursor now advances across runs and wraps, so
     every stuck row is eventually reached while the strict per-run budget (RECONCILE_PER_RUN) still holds. Proven with
     20 stuck rows for each pass: a single run reaches only the budget, and ALL 20 are reached across successive runs.
  B. PARTIAL-FILL DURABILITY (carryover 4): a filled row that has a fill_txid but NO fill_ts was never written to
     swap_node_fills. Partial evidence (a valid txid anchor) is now persisted even when fill_ts is still unknown, and a
     later run that learns fill_ts updates the SAME record without dropping it (per-field monotonic COALESCE upsert).
  flag off: these passes are gated at the caller and record_node_fill is a no-op, so nothing is written.
No network, temp database. Run: python3 tools/swap_r16_item2_round3_test.py"""
import os, sys, json, tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r16r3.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
os.environ.pop("POASCAN_WS36_R16_ITEM2_FILLS", None)
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
# WS37 also writes durable node-fill evidence (record_node_fill works under POASCAN_WS37_R17_FIXES too, for item 3), so
# this WS36 suite's "off: record_node_fill is a no-op" cases only hold with BOTH flags off. Force WS37 off here; the WS37
# durable-evidence behaviour is covered by the dedicated swap_ws37_* tests. (Round 2 fix 16: scope off cases both-off.)
os.environ["POASCAN_WS37_R17_FIXES"] = "0"
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S, indexer as IX

def on():  os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "1"
def off(): os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "0"

MAKER = "poa1maker000000000000000000000000000"
TAKER = "poa1taker000000000000000000000000000"
EXTREF = "ext_payment_ref_proof_value_0001"
FTS = 1_900_000_000

def ins(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS - 10, created_ts=FTS - 100, status="filled", node_state="filled", node_state_ts=FTS,
               node_checked=FTS, taker=None, fill_txid=None, fill_ts=None, ext_ref=None, last_open_seen=FTS - 100, updated=FTS)
    row.update(k)
    cols = ",".join(row)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (cols, ",".join("?" * len(row))), tuple(row.values()))

def ev(oid, txid):   # a LOCAL archived swap-fill event so the fill txid, taker, ts and ext_ref are all derivable with no upstream read
    H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,?,?,0,?)",
            (txid, oid, "swap-fill", TAKER, FTS, json.dumps({"proof": {"ref": EXTREF}}), 1, FTS, FTS))

on()
N = 20
BUDGET = IX.RECONCILE_PER_RUN
check("test precondition: backlog (%d) is larger than the fetch window (%d)" % (N, IX.RECONCILE_WINDOW), N > IX.RECONCILE_WINDOW)

# ---------------- A1: recover pass reaches ALL stuck rows across runs (no starvation) ----------------
# 20 node-filled offers with every fill field null (the Round 16 case), each with a local fill event so each is recoverable.
rec_ids = []
for i in range(N):
    oid = ("%02x" % i) + "a" * 62
    rec_ids.append(oid)
    ins(oid, status="held", node_state="filled", taker=None, fill_txid=None, fill_ts=None, ext_ref=None)
    ev(oid, ("%02x" % i) + "f" * 62)
IX._RECON_ATTEMPT.clear(); IX._RECON_CURSOR.clear()

def recovered():
    ph = ",".join("?" * len(rec_ids))
    return H.q1("SELECT COUNT(*) AS n FROM swap_node_fills WHERE offer_id IN (%s)" % ph, tuple(rec_ids))["n"]

first = IX._recover_node_fills(FTS)
check("recover: a single run respects the strict per-run budget", first == BUDGET and recovered() == BUDGET)
# run enough times to sweep the whole backlog (plus a couple spare), advancing the rotating cursor each run
for r in range(1, 12):
    IX._recover_node_fills(FTS + r)
reached_rec = recovered()
check("recover: ALL %d stuck rows are eventually reached (none starve beyond the window)" % N, reached_rec == N)
check("recover: every recovered row carries durable fill evidence with its txid",
      all((lambda e: e and e["fill_txid"] == (("%02x" % i) + "f" * 62))(S.node_fill(rec_ids[i])) for i in range(N)))

# ---------------- A2: reconcile pass reaches ALL stuck rows across runs (no starvation) ----------------
# 20 node-verified fills whose ext_ref is not set yet; frozen index. ext_ref is derivable from the local fill event, so
# reconcile completes them locally and the cursor must still rotate across all 20, not just the newest window.
rc_ids = []
for i in range(N):
    oid = ("%02x" % i) + "c" * 62
    tx = ("%02x" % i) + "b" * 62
    rc_ids.append(oid)
    ins(oid, status="filled", node_state="filled", taker=TAKER, fill_txid=tx, fill_ts=FTS, ext_ref=None)
    ev(oid, tx)
_orig_frozen = getattr(H, "swap_fast_index_frozen", None)
H.swap_fast_index_frozen = lambda: True
IX._RECON_ATTEMPT.clear(); IX._RECON_CURSOR.clear()

def reconciled():
    ph = ",".join("?" * len(rc_ids))
    return H.q1("SELECT COUNT(*) AS n FROM swaps WHERE ext_ref IS NOT NULL AND ext_ref<>'' AND offer_id IN (%s)" % ph, tuple(rc_ids))["n"]

first_rc = IX._reconcile_frozen_fills(FTS)
check("reconcile: a single run respects the strict per-run budget", first_rc == BUDGET and reconciled() == BUDGET)
for r in range(1, 12):
    IX._reconcile_frozen_fills(FTS + r)
reached_rc = reconciled()
check("reconcile: ALL %d stuck rows are eventually reached (none starve beyond the window)" % N, reached_rc == N)
check("reconcile: every reconciled row is anchored in durable evidence", all(bool(S.node_fill(o)) for o in rc_ids))
H.swap_fast_index_frozen = _orig_frozen

# ---------------- B: a filled row with a fill_txid but NO fill_ts is persisted, then backfilled ----------------
IX._RECON_ATTEMPT.clear(); IX._RECON_CURSOR.clear()
BID = "e0" + "f" * 62
BTX = "e1" + "f" * 62
# status filled, a valid fill_txid, but fill_ts (and taker/ext_ref) still unknown: previously this was never mirrored.
ins(BID, status="filled", node_state="filled", taker=None, fill_txid=BTX, fill_ts=None, ext_ref=None)
n1 = IX._mirror_fills(FTS)
pev = S.node_fill(BID)
check("B: a filled row with a fill_txid but null fill_ts IS written to swap_node_fills", bool(pev) and pev["fill_txid"] == BTX)
check("B: the durable partial row has fill_ts still null (anchored on the txid alone)", pev and pev["fill_ts"] is None)
# a later run learns fill_ts (and taker, ext_ref): the SAME record is updated, never dropped or re-keyed
H.write("UPDATE swaps SET fill_ts=?, taker=?, ext_ref=? WHERE offer_id=?", (FTS, TAKER, EXTREF, BID))
IX._RECON_CURSOR.clear()   # a fresh sweep so the row is revisited
n2 = IX._mirror_fills(FTS + 1)
cev = S.node_fill(BID)
check("B: a later run that learns fill_ts updates the record without dropping it",
      bool(cev) and cev["fill_txid"] == BTX and cev["fill_ts"] == FTS and cev["taker"] == TAKER and cev["ext_ref"] == EXTREF)
check("B: still exactly one durable row for the offer (updated in place, not duplicated)",
      H.q1("SELECT COUNT(*) AS n FROM swap_node_fills WHERE offer_id=?", (BID,))["n"] == 1)
# a monotonic guard: once fill_ts is stored, a later partial call carrying null never erases it
S.record_node_fill(BID, BTX, None, None, None, source="mirror", now=FTS + 2)
check("B: a later null fill_ts never erases the stored one", S.node_fill(BID)["fill_ts"] == FTS)

# ---------------- flag off: nothing is written ----------------
off()
OFFID = "f0" + "f" * 62
ins(OFFID, status="filled", node_state="filled", taker=TAKER, fill_txid="f1" + "f" * 62, fill_ts=FTS, ext_ref=EXTREF)
IX._RECON_CURSOR.clear()
check("off: _mirror_fills writes no durable evidence", IX._mirror_fills(FTS) == 0 and S.node_fill(OFFID) is None)
check("off: record_node_fill is a no-op", S.record_node_fill(OFFID, "f1" + "f" * 62, TAKER, FTS, EXTREF) is False)

# ---------------- no em or en dashes ----------------
check("no em or en dash in the modules under test and this test", all(
    nodash(open(os.path.join(ROOT, f), encoding="utf-8").read())
    for f in ("poascan/swap/indexer.py", "poascan/swap/store.py", "tools/swap_r16_item2_round3_test.py")))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
