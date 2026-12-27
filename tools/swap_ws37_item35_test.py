"""WS37 Round 17 items 3 and 5 completion (the parts finished after the first PR 429 pass), behind
POASCAN_WS37_R17_FIXES. All local and off-network:
  * item 5a: every OPEN v2 offer carries a boolean takeable, even one beyond the per-build reservation read budget. A
    row already carrying a bool is left alone; a row completed from already-cached intents takes that value; a row with
    no cached intents (or an unknown chain/expiry) fails closed with takeable False and reservation_stale True, never
    omitting the field or guessing the offer is free. A v1 or non-open row is never touched.
  * item 5b: while POASwap has v1 off (swapflag code v1_off), OPEN v1 offers are hidden from the open list, including an
    explicit version=1 request; historical v1 fills stay listable and open v2 offers are unaffected.
  * item 3a: the read projection surfaces ext_ref from the durable swap_node_fills row on the FIRST filled response,
    under the WS37 flag alone (WS36 item 2 off), and never nulls an ext_ref the swaps row already holds.
  * item 3b: the local-only fill reconciliation runs EARLY in job_swaps (before the slow node reads) and completes a
    filled row's ext_ref from local data with zero upstream reads.
  * flag off: each of these is skipped (byte-identical to origin/main 8fe804c1).
No network, temp database. Run: python3 tools/swap_ws37_item35_test.py"""
import importlib, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37i35.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1")
for k in ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan.swap import store as S
import poascan.swap.indexer as IDX
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

ALL = ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING")
def on():
    for k in ALL: os.environ[k] = "1"
def off():
    for k in ALL: os.environ[k] = "0"

MAKER = "poa1" + "m" * 38
OTHER = "poa1" + "n" * 38
FUTURE = int(time.time()) + 24 * 3600

# ================= item 5a: always-present boolean takeable on open v2 offers =================
on()
# no cached intents for any id (peek returns None), so every open v2 row must fail closed with takeable False
_orig_peek = getattr(H, "swap_v2_intents_cached", None)
H.swap_v2_intents_cached = lambda oid: None
rows = [
    {"offer_id": "a1", "version": 2, "status": "open", "chain": "solana", "expires_ts": FUTURE},          # no takeable -> fail closed
    {"offer_id": "a2", "version": 2, "status": "open", "chain": "solana", "expires_ts": FUTURE, "takeable": True},  # already bool -> keep
    {"offer_id": "a3", "version": 1, "status": "open", "chain": "base", "expires_ts": FUTURE},             # v1 -> untouched
    {"offer_id": "a4", "version": 2, "status": "filled", "chain": "solana", "expires_ts": FUTURE},         # not open -> untouched
]
A._r17_fill_takeable(rows)
check("item5a: open v2 with no cached intents -> takeable False", rows[0].get("takeable") is False and rows[0].get("reservation_stale") is True)
check("item5a: an existing bool takeable is preserved", rows[1].get("takeable") is True and "reservation_stale" not in rows[1])
check("item5a: a v1 open row is never given takeable", "takeable" not in rows[2])
check("item5a: a non-open v2 row is never given takeable", "takeable" not in rows[3])
# cached intents present (empty list = no reservations): a fresh, non-expiring Solana offer reads takeable True from cache
H.swap_v2_intents_cached = lambda oid: []
row = {"offer_id": "a5", "version": 2, "status": "open", "chain": "solana", "expires_ts": FUTURE}
A._r17_fill_takeable([row])
check("item5a: cached intents complete takeable from local data", row.get("takeable") is True)
# cached intents present but the chain is unknown, so the field math cannot decide -> fail closed
row2 = {"offer_id": "a6", "version": 2, "status": "open", "chain": "", "expires_ts": None}
A._r17_fill_takeable([row2])
check("item5a: cached intents but unknown chain/expiry -> fail closed", row2.get("takeable") is False and row2.get("reservation_stale") is True)
if _orig_peek is not None: H.swap_v2_intents_cached = _orig_peek
else: del H.swap_v2_intents_cached

# ================= item 5b: hide open v1 offers while v1 is off =================
V1ROWS = [
    {"offer_id": "v1o", "status": "open", "version": 1, "maker": OTHER},
    {"offer_id": "v2o", "status": "open", "version": 2, "maker": MAKER},
    {"offer_id": "v1f", "status": "filled", "version": 1, "maker": OTHER},
]
_orig_v1off = SV._v1_launch_off
def flt(rows, **params):
    qs = {k: [v] for k, v in params.items()}
    return [r["offer_id"] for r in SV.swap_filter([dict(r) for r in rows], qs)]
on()
SV._v1_launch_off = lambda: True
check("item5b: v1 off hides open v1 from the open list", set(flt(V1ROWS, status="open")) == {"v2o"})
check("item5b: v1 off hides open v1 even on an explicit version=1 request", set(flt(V1ROWS, status="open", version="1")) == set())
check("item5b: a historical v1 fill stays listable", "v1f" in set(flt(V1ROWS, status="filled")))
SV._v1_launch_off = lambda: False
check("item5b: v1 on keeps open v1 offers", set(flt(V1ROWS, status="open")) == {"v1o", "v2o"})
SV._v1_launch_off = lambda: True
off()
check("item5b flag off: v1-off hiding is not applied (byte-identical)", set(flt(V1ROWS, status="open")) == {"v1o", "v2o"})
SV._v1_launch_off = _orig_v1off

# ================= item 3a: ext_ref surfaced on the first filled response (WS37 alone, WS36 item 2 off) =================
def seed_fill(oid, ext_ref_row=None, node_ext=None):
    H.write("DELETE FROM swaps WHERE offer_id=?", (oid,))
    H.write("DELETE FROM swap_node_fills WHERE offer_id=?", (oid,))
    H.write("INSERT INTO swaps(offer_id, maker, status, chain, fill_txid, fill_ts, ext_ref, created_ts, updated, last_open_seen) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", (oid, MAKER, "filled", "base", "f" * 64, 100, ext_ref_row, 1, 2, 1))
    if node_ext is not None:
        H.write("INSERT INTO swap_node_fills(offer_id, fill_txid, taker, fill_ts, ext_ref, source, created_ts, updated) "
                "VALUES(?,?,?,?,?,?,?,?)", (oid, "f" * 64, OTHER, 100, node_ext, "node", 1, 2))

# WS37 on, WS36 item 2 OFF: the durable node-fill ext_ref must still surface through the read projection
os.environ["POASCAN_WS37_R17_FIXES"] = "1"
os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "0"
seed_fill("x1", ext_ref_row=None, node_ext="payref-x1")
o = S.offer("x1")
check("item3a: ext_ref surfaced from swap_node_fills under WS37 alone (offer)", o.get("ext_ref") == "payref-x1")
pr = S.project_rows([{"offer_id": "x1", "status": "filled", "ext_ref": None}])
check("item3a: ext_ref surfaced through project_rows under WS37 alone", pr[0].get("ext_ref") == "payref-x1")
# a known ext_ref on the row is never nulled or overwritten
seed_fill("x2", ext_ref_row="rowref-x2", node_ext="otherref")
o2 = S.offer("x2")
check("item3a: a known row ext_ref is never overwritten", o2.get("ext_ref") == "rowref-x2")
# flag off: the read projection adds nothing, so a null ext_ref stays null
off()
seed_fill("x3", ext_ref_row=None, node_ext="payref-x3")
o3 = S.offer("x3")
check("item3a flag off: ext_ref stays null (byte-identical)", o3.get("ext_ref") in (None, ""))

# ================= item 3b: early local reconcile, local only, before the slow node reads =================
on()
# a filled row with no ext_ref yet, plus its archived swap-fill event carrying the ref locally
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events"); H.write("DELETE FROM swap_node_fills")
H.write("INSERT INTO swaps(offer_id, maker, status, chain, fill_txid, fill_ts, created_ts, updated, last_open_seen) "
        "VALUES(?,?,?,?,?,?,?,?,?)", ("e1", MAKER, "filled", "base", "a" * 64, 100, 1, 2, 1))
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
        ("a" * 64, "e1", "swap-fill", OTHER, 100, '{"ref": "localref-e1"}', 1, 0))
# stub the upstream client so ANY fetch during the reconcile fails the test (it must be local only)
_orig_fetch = IDX.H.fetch
_fetches = []
def _no_fetch(*a, **k):
    _fetches.append(a[0] if a else None)
    raise IDX.H.Busy("no upstream in test")
IDX.H.fetch = _no_fetch
IDX._r17_early_local_reconcile(int(time.time()))
IDX.H.fetch = _orig_fetch
row = H.q1("SELECT ext_ref FROM swaps WHERE offer_id=?", ("e1",))
check("item3b: early local reconcile completes ext_ref from local data", (row or {}).get("ext_ref") == "localref-e1")
check("item3b: the early local reconcile made zero upstream fetches", _fetches == [])

# ordering: job_swaps runs the early reconcile BEFORE the slow node-state reads
order = []
_or_recon, _or_nodes = IDX._r17_early_local_reconcile, IDX.job_node_states
IDX._r17_early_local_reconcile = lambda now: order.append("reconcile")
IDX.job_node_states = lambda now=None: order.append("nodes") or 0
_orig_fetch2 = IDX.H.fetch
IDX.H.fetch = lambda *a, **k: (_ for _ in ()).throw(IDX.H.Busy("no upstream"))
try:
    IDX.job_swaps()
finally:
    IDX.H.fetch = _orig_fetch2
    IDX._r17_early_local_reconcile, IDX.job_node_states = _or_recon, _or_nodes
check("item3b: job_swaps reconciles locally before the node reads",
      "reconcile" in order and "nodes" in order and order.index("reconcile") < order.index("nodes"))
# flag off: job_swaps does not invoke the early reconcile
off()
order2 = []
_or_recon2 = IDX._r17_early_local_reconcile
IDX._r17_early_local_reconcile = lambda now: order2.append("reconcile")
_of = IDX.H.fetch
IDX.H.fetch = lambda *a, **k: (_ for _ in ()).throw(IDX.H.Busy("no upstream"))
try:
    IDX.job_swaps()
finally:
    IDX.H.fetch = _of
    IDX._r17_early_local_reconcile = _or_recon2
check("item3b flag off: the early reconcile is not invoked (byte-identical)", order2 == [])

print(("FAILED " + ", ".join(fails)) if fails else "all WS37 item 3+5 completion checks passed")
sys.exit(1 if fails else 0)
