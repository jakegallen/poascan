"""WS35 item 1 (fill-indexing lag and filled-list flicker), behind POASCAN_R15_MM_AND_INDEXING. Round 15 saw a ledger-
final fill stay held/Pending for 11 to 12 minutes and status=filled flicker for the offer. The fixes, all read-time or
bounded and local:
  * store.effective: a held node_state with a stored status 'filled' (resolve set it from a final swap-fill) reads
    'filled' promptly, not held. A cancel still reads cancelled.
  * indexer.apply_node: never regress a stored node_state 'filled' to a non-filled node answer (lagging replica).
  * indexer.resolve: never reset a 'filled' row to the book state while its fill event is merely unchecked or dropped.
  * api._overlay_remember: merge forward only, so a later held detail never erases a remembered filled (list drop).
  * indexer.node_candidates: in-flight v2 fills recheck on the 30 s fast cadence, bounded, v2 only.
Flag off: byte-identical to 87447980. Temp database, no network. Run: python3 tools/swap_v2_r15_fill_test.py"""
import json, os, sys, tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r15fill.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

import importlib
from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S, indexer as IX
A = importlib.import_module("poascan.swap.api")   # the module (poascan.swap.api as a name re-exports the api() function)

def on():  os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"
def off(): os.environ["POASCAN_R15_MM_AND_INDEXING"] = "0"

# ---------------- store.effective read-time fill rule ----------------
held_filled = {"offer_id": "o1", "node_state": "held", "status": "filled"}
held_open = {"offer_id": "o2", "node_state": "held", "status": "held"}
held_cancel = {"offer_id": "o3", "node_state": "held", "status": "cancelled"}
on()
check("on: held node_state with stored filled reads 'filled'", S.effective(dict(held_filled))["status"] == "filled")
check("on: held node_state with no stored fill still reads 'held'", S.effective(dict(held_open))["status"] == "held")
check("on: a cancelled offer still reads 'cancelled'", S.effective(dict(held_cancel))["status"] == "cancelled")
off()
check("off: held node_state with stored filled reads 'held' (byte-identical)", S.effective(dict(held_filled))["status"] == "held")

# ---------------- apply_node monotonic: never regress a stored filled node_state ----------------
NOW = 2_000_000_000
H.write("INSERT INTO swaps(offer_id, status, node_state, node_state_ts, node_checked, fill_txid, taker, updated) VALUES(?,?,?,?,?,?,?,?)",
        ("f" * 64, "filled", "filled", NOW - 100, NOW - 100, "fx" * 32, "poa1taker", NOW))
on()
IX.apply_node("f" * 64, {"state": "held"}, NOW)
row = H.q1("SELECT node_state FROM swaps WHERE offer_id=?", ("f" * 64,))
check("on: a stale node 'held' after 'filled' does NOT regress node_state", row["node_state"] == "filled")
off()
IX.apply_node("f" * 64, {"state": "held"}, NOW + 10)
row = H.q1("SELECT node_state FROM swaps WHERE offer_id=?", ("f" * 64,))
check("off: apply_node writes the node answer (byte-identical, now 'held')", row["node_state"] == "held")

# ---------------- resolve monotonic: never reset a filled row with no final event ----------------
# a filled row with NO final swap-fill event stored (dropped / unchecked): resolve would reset to book state off-flag.
H.write("INSERT INTO swaps(offer_id, status, expires_ts, last_open_seen, created_ts, updated) VALUES(?,?,?,?,?,?)",
        ("r" * 64, "filled", NOW + 100000, NOW - 99999, NOW - 100000, NOW))
on()
IX.resolve("r" * 64, NOW)
row = H.q1("SELECT status FROM swaps WHERE offer_id=?", ("r" * 64,))
check("on: a filled row with no final fill event stays 'filled'", row["status"] == "filled")
off()
IX.resolve("r" * 64, NOW)
row = H.q1("SELECT status FROM swaps WHERE offer_id=?", ("r" * 64,))
check("off: resolve resets a filled row with no final event to the book state (byte-identical)", row["status"] != "filled")

# ---------------- overlay monotonic: a later held detail never erases a remembered filled ----------------
A._OVERLAY.clear()
on()
A._overlay_remember({"offer_id": "ov", "status": "filled", "fill_txid": "t1", "taker": "poa1t"})
moved = A._overlay_remember({"offer_id": "ov", "status": "held"})
snap = A._OVERLAY["ov"][1]
check("on: a later held detail keeps the remembered 'filled' (merge forward only)", snap.get("status") == "filled")
check("on: the lower-rank update reports no forward move", moved is False)
A._OVERLAY.clear()
off()
A._overlay_remember({"offer_id": "ov", "status": "filled", "fill_txid": "t1"})
A._overlay_remember({"offer_id": "ov", "status": "held"})
check("off: the later held detail replaces the remembered snapshot (byte-identical)", A._OVERLAY["ov"][1].get("status") == "held")

# ---------------- node_candidates: in-flight v2 fills on the 30 s fast cadence ----------------
for t in H.q("SELECT offer_id FROM swaps"):
    H.write("DELETE FROM swaps WHERE offer_id=?", (t["offer_id"],))
V2_BODY = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": "1.5"}}
NOWC = 10_000
# held v2 offer checked 31 s ago: due on the 30 s cadence, not on the 600 s one
H.write("INSERT INTO swaps(offer_id, status, node_state, node_checked, last_open_seen, updated) VALUES(?,?,?,?,?,?)",
        ("h" * 64, "held", "held", NOWC - 31, NOWC - 100, NOWC))
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
        ("ofr-h", "h" * 64, "swap-offer", "poa1m", NOWC - 5000, json.dumps(V2_BODY), 1, 0))
H.params = lambda: {}
on()
cand_on = set(IX.node_candidates(NOWC, limit=3))
check("on: a held v2 offer checked 31 s ago is picked up on the 30 s fast cadence", "h" * 64 in cand_on)
off()
cand_off = set(IX.node_candidates(NOWC, limit=3))
check("off: the same offer is NOT due yet (slow 600 s cadence, byte-identical)", "h" * 64 not in cand_off)
# the fast lane is bounded and v2-only
check("on: the fast in-flight lane is bounded to R15_INFLIGHT_PER_RUN", IX.R15_INFLIGHT_PER_RUN == 6)
off()
check("off: _r15_inflight_candidates returns [] (byte-identical)", IX._r15_inflight_candidates(NOWC, set()) == [])

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
