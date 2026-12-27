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
# This suite exercises WS36 Addendum 1 (Item 2 Part 2) in isolation. WS37 (POASCAN_WS37_R17_FIXES) ALSO reads durable
# evidence and projects independently of WS36, so its "flag off: byte-identical to origin/main" cases only hold with
# BOTH flags off. Force WS37 off here so the suite passes whether or not the outer runner sets WS37=1; the WS37 behaviour
# is covered by the dedicated swap_ws37_* tests. (Round 2 fix 16: scope the off cases to both flags off.)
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
check("record_node_fill: a bad txid is refused", S.record_node_fill(OID, "nothex", TAKER, FTS, EXTREF) is False)
# Round 2 fix 4: PARTIAL evidence (a valid txid anchor, other fields not known yet) is now STORED, not refused, and
# completed monotonically by a later call. A separate offer proves the anchor-then-complete path end to end.
PART = "b" * 64
ins(PART, status="open", node_state="filled", taker=None, fill_txid=None, fill_ts=None, ext_ref=None)
check("record_node_fill: a partial fill (txid anchor only) is stored", S.record_node_fill(PART, TXID, None, None, None) is True)
pev = S.node_fill(PART)
check("partial evidence: txid is anchored, other fields still null", pev and pev["fill_txid"] == TXID and pev["taker"] is None and pev["ext_ref"] is None)
check("partial anchor projects status filled + fill_txid, leaves taker null", (lambda r: r["status"] == "filled" and r["fill_txid"] == TXID and r.get("taker") is None)(S.offer(PART)))
check("record_node_fill: a later call COMPLETES the partial fields", S.record_node_fill(PART, TXID, TAKER, FTS, EXTREF) is True)
check("completed evidence: all four fields now present", complete(S.offer(PART)))
# monotonic: a later call carrying a null never erases a stored field
S.record_node_fill(OID, TXID, None, None, None, source="node")
ev = S.node_fill(OID)
check("node_fill: a later null call never erases a stored field", ev and ev["fill_txid"] == TXID and ev["taker"] == TAKER and ev["fill_ts"] == FTS and ev["ext_ref"] == EXTREF)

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

# ---------------- deliverable 6: recovery of an existing node-filled offer with ALL fill fields null (Round 16) ----------------
# The exact NO-GO row: node_state 'filled' but fill_txid / taker / fill_ts / ext_ref all null, so resolve() never ran
# and node_candidates + reconcile both skip it. Only a LOCAL archived swap-fill event names the fill; recovery uses it.
REC = "a1" + "f" * 62
ins(REC, status="held", node_state="filled", node_state_ts=FTS, taker=None, fill_txid=None, fill_ts=None, ext_ref=None)
REC_FILL = "a2" + "f" * 62
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,?,?,0,?)",
        (REC_FILL, REC, "swap-fill", TAKER, FTS, json.dumps({"proof": {"ref": EXTREF}}), 1, FTS, FTS))
IX._RECON_ATTEMPT.clear()
got_rec = IX._recover_node_fills(FTS + 20)
rrow = H.q1("SELECT status, fill_txid, taker, fill_ts, ext_ref FROM swaps WHERE offer_id=?", (REC,))
check("recovery: a node-filled null-field offer is repaired from the local fill event",
      got_rec >= 1 and rrow["status"] == "filled" and rrow["fill_txid"] == REC_FILL and rrow["taker"] == TAKER and rrow["ext_ref"] == EXTREF)
check("recovery: the repaired offer is anchored in durable evidence", bool(S.node_fill(REC)))
check("recovery: offer() projects the recovered fill", (lambda r: r["status"] == "filled" and r["fill_txid"] == REC_FILL)(S.offer(REC)))

# ---------------- deliverable 3 + fixes 7, 8: bounded, NON-BLOCKING, shed-stop, rotating reconciliation ----------------
BUDGET = IX.RECONCILE_PER_RUN
reads = {"n": 0}
def fake_local_tx(txid):   # a cache-only reader: the already-cached explorer fill body (NO upstream fetch)
    reads["n"] += 1
    return {"body": {"proof": {"ref": "ref_" + txid[:6]}, "from_addr": TAKER, "ts": FTS}}
_orig_local = getattr(H, "swap_explorer_tx_local", None)
_orig_frozen = getattr(H, "swap_fast_index_frozen", None)
H.swap_explorer_tx_local = fake_local_tx
recon_ids = []
for i in range(BUDGET + 3):   # more offers than the per-run budget: proves both the cap and the rotation
    oid = ("%02x" % i) + "c" * 62
    recon_ids.append(oid)
    ins(oid, status="filled", node_state="filled", taker=TAKER, fill_txid=("%02x" % i) + "b" * 62, fill_ts=FTS, ext_ref=None)
def recon_refs():
    ph = ",".join("?" * len(recon_ids))
    return H.q1("SELECT COUNT(*) AS n FROM swaps WHERE ext_ref IS NOT NULL AND ext_ref<>'' AND offer_id IN (%s)" % ph, tuple(recon_ids))["n"]
H.swap_fast_index_frozen = lambda: False
IX._RECON_ATTEMPT.clear()
check("reconcile: no-op when the Fast index is not frozen", IX._reconcile_frozen_fills(FTS + 10) == 0 and reads["n"] == 0)
H.swap_fast_index_frozen = lambda: True
IX._RECON_ATTEMPT.clear()
done1 = IX._reconcile_frozen_fills(FTS + 11)
refs1 = recon_refs()
check("reconcile: strict per-run budget caps the work", done1 == BUDGET and reads["n"] <= BUDGET)
check("reconcile: exactly budget rows got an ext_ref this run", refs1 == BUDGET)
# fix 8: a SECOND run inside the retry window skips the rows already attempted and reaches the older ones (no starvation)
done2 = IX._reconcile_frozen_fills(FTS + 12)
check("reconcile: a second run reaches DIFFERENT (older) rows, not the same newest few", done2 >= 1 and recon_refs() > refs1)
# fix 7: a reader that signals an upstream shed STOPS the run at the first failure (non-blocking, never hammers)
shed = {"n": 0}
def shed_tx(txid):
    shed["n"] += 1
    raise RuntimeError("Shed")
for i in range(BUDGET + 2):
    ins(("5%x" % i) + "d" * 62, status="filled", node_state="filled", taker=TAKER, fill_txid=("5%x" % i) + "e" * 62, fill_ts=FTS, ext_ref=None)
H.swap_explorer_tx_local = shed_tx
IX._RECON_ATTEMPT.clear()
done_shed = IX._reconcile_frozen_fills(FTS + 30)
check("reconcile: stops at the first upstream shed (one read, zero completed)", done_shed == 0 and shed["n"] == 1)
H.swap_explorer_tx_local = _orig_local
H.swap_fast_index_frozen = _orig_frozen

# ---------------- deliverable 9: a durable-only taker appears on the address page and in P&L ----------------
P = importlib.import_module("poascan.swap.pnl")
TKONLY = "c3" + "f" * 62
TK2 = "poa1takeronly0000000000000000000000"
ins(TKONLY, status="filled", node_state="filled", taker=None, fill_txid=TXID[:-2] + "cd", fill_ts=FTS, ext_ref=EXTREF, poa=1000.0, want=0.5, asset="ETH", fee_bp=100)
# the swaps row taker is null; only durable evidence names TK2 as the taker
S.record_node_fill(TKONLY, TXID[:-2] + "cd", TK2, FTS, EXTREF, source="node")
check("address: a durable-only taker is counted on its address page", S.addr_count(TK2) >= 1)
check("address: addr_rows returns the offer with the taker projected",
      any(x["offer_id"] == TKONLY and x.get("taker") == TK2 for x in S.addr_rows(TK2)))
pnl_rows = P.rows_for(TK2)
check("pnl: rows_for includes the durable-taker offer with taker projected",
      any(x.get("offer_id") == TKONLY and x.get("taker") == TK2 for x in pnl_rows))
check("pnl: the offer is counted as a taker swap", any(r.get("side") == "taker" for r in P.pnl(TK2)["rows"]))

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
