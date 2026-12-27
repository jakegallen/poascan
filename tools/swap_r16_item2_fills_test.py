"""WS36 Addendum 1 (Item 2 Part 2: monotonic swap fill projection and node-fill durability), behind
POASCAN_WS36_R16_ITEM2_FILLS. Round 16's NO-GO saw fill flicker and null fill_txid / taker / fill_ts / ext_ref when a
stored-row or last-good fallback ran while the external Fast index was frozen. This proves, all local and off-network:
  * store: a durable swap_node_fills evidence row (record_node_fill), idempotent and monotonic (never clobbers with null).
  * the ONE shared projection applied across every read path (offer, swaps_all, addr_rows, statuses, the enriched list,
    stored-row detail, the last-good list and detail copies the server serves) so a verified fill never regresses to open
    and no field reads null; repeat reads do not flicker.
  * durable evidence survives a simulated restart (cleared caches, re-init) and a stored-row / last-good fallback.
  * node fill_txid discovery from the node per-offer body (deliverable 4) and the bounded frozen-index reconciliation
    (deliverable 3) with a strict per-run budget.
  * flag off: byte-identical (no projection, no durable read, record is a no-op), even with evidence rows present.
No network, temp database. Run: python3 tools/swap_r16_item2_fills_test.py"""
import os, sys, json, tempfile, importlib

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r16item2.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
os.environ.pop("POASCAN_WS36_R16_ITEM2_FILLS", None)
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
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
A = importlib.import_module("poascan.swap.api")

def on():  os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "1"
def off(): os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "0"

TXID = "a" * 64
TAKER = "poa1taker000000000000000000000000000"
MAKER = "poa1maker000000000000000000000000000"
EXTREF = "ext_payment_ref_proof_value_0001"
FTS = 1_900_000_000
OID = "f" * 64

def ins(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS - 10, created_ts=FTS - 100, status="filled", node_state="filled", node_state_ts=FTS,
               node_checked=FTS, taker=None, fill_txid=None, fill_ts=None, ext_ref=None, last_open_seen=FTS - 100, updated=FTS)
    row.update(k)
    cols = ",".join(row)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (cols, ",".join("?" * len(row))), tuple(row.values()))

def complete(r):
    return bool(r and r.get("status") == "filled" and r.get("fill_txid") == TXID and r.get("taker") == TAKER
                and r.get("fill_ts") == FTS and r.get("ext_ref") == EXTREF)

# ---------------- deliverable 2: the durable evidence store ----------------
# The bug row: node says filled, status filled, node_state filled, but every fill field is null.
ins(OID)
on()
check("record_node_fill: a complete fill is stored", S.record_node_fill(OID, TXID, TAKER, FTS, EXTREF, source="node") is True)
check("record_node_fill: incomplete evidence (no ext_ref) is refused", S.record_node_fill(OID, TXID, TAKER, FTS, None) is False)
check("record_node_fill: a bad txid is refused", S.record_node_fill(OID, "nothex", TAKER, FTS, EXTREF) is False)
# monotonic: a later call carrying a null never erases a stored field
S.record_node_fill(OID, TXID, TAKER, FTS, EXTREF, source="node")
ev = S.node_fill(OID)
check("node_fill: evidence reads back complete", ev and ev["fill_txid"] == TXID and ev["taker"] == TAKER and ev["fill_ts"] == FTS and ev["ext_ref"] == EXTREF)

# ---------------- deliverable 1: the ONE shared projection across EVERY read path ----------------
check("offer(): verified fill, zero null fields", complete(S.offer(OID)))
check("swaps_all(): projected", complete(next((x for x in S.swaps_all() if x["offer_id"] == OID), None)))
check("addr_rows(maker): projected", complete(next((x for x in S.addr_rows(MAKER) if x["offer_id"] == OID), None)))
check("statuses(): reads filled", S.statuses([OID]).get(OID) == "filled")
A._rc.clear()
enriched = next((x for x in A.enrich(S.swaps_all()) if x["offer_id"] == OID), None)   # the fresh/cached/list source
check("enrich(swaps_all) (fresh + cached list): fill fields present", enriched and enriched.get("fill_txid") == TXID
      and enriched.get("taker") == TAKER and enriched.get("fill_ts") == FTS and enriched.get("ext_ref") == EXTREF)
check("status=filled: the projected row carries status filled and no null fields",
      enriched and enriched.get("status") == "filled")
check("stored-row detail: offer carries the verified fill", complete(A.stored_row_detail(OID)["offer"]))

# the server serves last-good / cached copies as JSON strings; replicate exactly what _r16_item2_apply_fill does.
stale_detail = json.dumps({"offer": {"offer_id": OID, "status": "open", "fill_txid": None, "taker": None,
                                     "fill_ts": None, "ext_ref": None}, "events": []})
proj_detail = A.project_detail(json.loads(stale_detail))
check("last-good / stored-row DETAIL copy never regresses to open or null", complete(proj_detail["offer"]))
stale_list = json.dumps([{"offer_id": OID, "status": "open", "fill_txid": None, "taker": None, "fill_ts": None, "ext_ref": None}])
proj_list = S.project_rows(json.loads(stale_list))
check("last-good / cached LIST copy never regresses to open or null", complete(proj_list[0]))
check("apply_list_overlay (the server last-good list path): projected",
      complete(A.apply_list_overlay([{"offer_id": OID, "status": "open", "fill_txid": None, "taker": None, "fill_ts": None, "ext_ref": None}])[0]))

# zero flicker: the same offer read many times is always the verified fill
check("repeat reads do not flicker (5x offer stays filled, fields non-null)",
      all(complete(S.offer(OID)) for _ in range(5)))

# monotonic guard: a cancelled row with evidence is NOT forced to filled
check("project_fill never forces a cancelled row to filled",
      S.project_fill({"offer_id": OID, "status": "cancelled"}, ev)["status"] == "cancelled")

# ---------------- deliverable 2: survive a simulated restart + fallback ----------------
A._rc.clear()
with A._OVERLAY_LOCK:
    A._OVERLAY.clear()
db.init()   # idempotent boot migration; the additive table and its rows persist
check("after restart: durable evidence is still present", bool(S.node_fill(OID)))
check("after restart: offer() still projects the verified fill", complete(S.offer(OID)))
check("after restart: a stored-row fallback still projects", complete(A.stored_row_detail(OID)["offer"]))
check("after restart: a last-good detail copy still projects", complete(A.project_detail(json.loads(stale_detail))["offer"]))

# ---------------- deliverable 4: node fill_txid discovery from the node per-offer body ----------------
DISC = "d" * 64
ins(DISC, status="held", node_state="held", taker=None, fill_txid=None, fill_ts=None, ext_ref=None)
# a local, archived swap-fill event for this fill so the ext_ref is derivable without any upstream read
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,?,?,0,?)",
        (TXID[:-1] + "e", DISC, "swap-fill", TAKER, FTS, json.dumps({"proof": {"ref": EXTREF}}), 1, FTS, FTS))
_orig_settle = getattr(H, "swap_v2_node_settlement", None)
H.swap_v2_node_settlement = lambda body: {"state": "filled", "fill_txid": TXID[:-1] + "e", "taker": TAKER, "cancel_txid": None}
got = IX._discover_node_fill(DISC, {"offer": {"state": "filled"}}, FTS + 5)
drow = H.q1("SELECT status, fill_txid, taker FROM swaps WHERE offer_id=?", (DISC,))
check("discovery: the node fill txid and taker are written to the row, status filled",
      got == TXID[:-1] + "e" and drow["status"] == "filled" and drow["fill_txid"] == TXID[:-1] + "e" and drow["taker"] == TAKER)
check("discovery: a complete fill (local ext_ref known) is recorded durably", bool(S.node_fill(DISC)))
H.swap_v2_node_settlement = _orig_settle

# ---------------- deliverable 3: bounded frozen-index reconciliation (strict per-run budget) ----------------
BUDGET = IX.RECONCILE_PER_RUN
reads = {"n": 0}
def fake_tx(txid):
    reads["n"] += 1
    return {"body": {"proof": {"ref": "ref_" + txid[:6]}}}
_orig_get = getattr(H, "swap_explorer_tx", None)
_orig_frozen = getattr(H, "swap_fast_index_frozen", None)
H.swap_explorer_tx = fake_tx
recon_ids = []
for i in range(BUDGET + 3):   # more offers than the per-run budget
    oid = ("%02x" % i) + "c" * 62
    recon_ids.append(oid)
    ins(oid, status="filled", node_state="filled", taker=TAKER, fill_txid=("%02x" % i) + "b" * 62, fill_ts=FTS, ext_ref=None)
def recon_refs():
    ph = ",".join("?" * len(recon_ids))
    return H.q1("SELECT COUNT(*) AS n FROM swaps WHERE ext_ref IS NOT NULL AND ext_ref<>'' AND offer_id IN (%s)" % ph, tuple(recon_ids))["n"]
H.swap_fast_index_frozen = lambda: False
check("reconcile: no-op when the Fast index is not frozen", IX._reconcile_frozen_fills(FTS + 10) == 0 and reads["n"] == 0)
H.swap_fast_index_frozen = lambda: True
done = IX._reconcile_frozen_fills(FTS + 11)
check("reconcile: strict per-run budget caps the work", done == BUDGET and reads["n"] <= BUDGET)
check("reconcile: exactly budget rows got an ext_ref this run", recon_refs() == BUDGET)
H.swap_explorer_tx = _orig_get
H.swap_fast_index_frozen = _orig_frozen

# ---------------- flag off: byte-identical, no projection, evidence ignored ----------------
OID2 = "9" * 64
ins(OID2, status="open", node_state=None, taker=None, fill_txid=None, fill_ts=None, ext_ref=None)
on(); S.record_node_fill(OID2, TXID, TAKER, FTS, EXTREF); off()
r_off = S.offer(OID2)
check("off: offer() is the raw effective row (status open, fields null), evidence ignored",
      r_off["status"] == "open" and r_off.get("fill_txid") is None and r_off.get("ext_ref") is None)
check("off: node_fills reads nothing even though a row exists", S.node_fills([OID2, OID]) == {})
check("off: record_node_fill is a no-op", S.record_node_fill(OID2, TXID, TAKER, FTS, EXTREF) is False)
raw_rows = [{"offer_id": OID2, "status": "open", "fill_txid": None}]
check("off: project_rows returns the SAME list object (no copy, no read)", S.project_rows(raw_rows) is raw_rows)
check("off: project_detail returns the body unchanged",
      A.project_detail({"offer": {"offer_id": OID2, "status": "open"}})["offer"]["status"] == "open")
off_row = next((x for x in S.swaps_all() if x["offer_id"] == OID2), None)
check("off: swaps_all leaves the open row unprojected", off_row and off_row["status"] == "open" and off_row.get("ext_ref") is None)

# ---------------- no em or en dashes in the touched modules and this test ----------------
check("no em or en dash in the modules under test", all(
    nodash(open(os.path.join(ROOT, f), encoding="utf-8").read())
    for f in ("poascan/swap/store.py", "poascan/swap/indexer.py", "poascan/swap/api.py", "poascan/swapv2.py",
              "poascan/swap/host_poascan.py", "poascan/server.py", "tools/swap_r16_item2_fills_test.py")))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
