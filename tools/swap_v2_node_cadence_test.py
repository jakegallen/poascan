"""Swap v2 node-recheck cadence wired into indexer.node_candidates (docs/specs/emblem-build-proposal.md workstream 9,
S11.2; poascan #323).

The sibling near_quorum test covers the pure helpers (near_quorum_threshold_v2, near_quorum_fast). This test drives the
real indexer.node_candidates against a temp database to prove the wiring:

  * POASCAN_SWAP_V2 off: the v1 SQL is unchanged. A row near quorum (COALESCE(node_atts, qualified_atts) >= 4) rechecks
    on the fast cadence, the rest on the slow one, regardless of the offer's version.
  * POASCAN_SWAP_V2 on: a v2 attested offer uses external_final_k from /api/params on its qualifying external-final
    count (qualified_attestations). With NO external_final_k published a v2 row stays on the slow cadence (never v1's
    fixed 4); with external_final_k it speeds up at that k. v1 rows are unchanged.

Read only and local: v2 detection reads the offer's own archived swap-offer body. Temp database, no network.
Run: python3 tools/swap_v2_node_cadence_test.py"""
import json
import os
import sys
import tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "v2cadence.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
os.environ.pop("POASCAN_SWAP_V2", None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import indexer as IX

NOW = 10_000
V2_BODY = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": "1.5"}}
V1_BODY = {"want": {"asset": "SOL", "chain": "solana", "amount": "1.5"}}

# oldest attempt first; NODE_RECHECK_S = 600 (slow), NODE_RECHECK_NEAR_QUORUM_S = 60 (fast)
NEAR = NOW - (IX.NODE_RECHECK_NEAR_QUORUM_S + 1)   # older than fast, newer than slow
SLOW = NOW - (IX.NODE_RECHECK_S + 1)               # older than slow too

ROWS = [
    # offer_id, body, node_atts, qualified_atts, node_checked
    ("a" * 64, V2_BODY, None, 9, NEAR),    # v2, high external-final count, near-quorum age
    ("b" * 64, V2_BODY, None, 9, SLOW),    # v2, high count, past the slow cadence
    ("c" * 64, V2_BODY, None, 3, NEAR),    # v2, count 3, near-quorum age
    ("d" * 64, V2_BODY, None, 2, NEAR),    # v2, count 2, near-quorum age
    ("e" * 64, V1_BODY, 4, None, NEAR),    # v1, payment_attestations 4, near-quorum age
    ("f" * 64, V1_BODY, 3, None, NEAR),    # v1, payment_attestations 3, near-quorum age
    ("1" * 64, V1_BODY, 0, None, None),    # never checked -> always due
]
for oid, body, nat, qat, checked in ROWS:
    H.write("INSERT INTO swaps(offer_id, status, node_state, node_atts, qualified_atts, node_checked, updated) VALUES(?,?,?,?,?,?,?)",
            (oid, "held", "held", nat, qat, checked, NOW))
    H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
            ("tx-" + oid, oid, "swap-offer", "poa1maker", NOW - 5000, json.dumps(body), 1, 0))

def due(params):
    H.params = lambda: params   # stub /api/params for the v2 near-quorum threshold
    return set(IX.node_candidates(NOW, limit=100))

# ---------------- pure helper: a v2 row with no external_final_k never leaves the slow cadence ----------------
check("_node_due: v2 no k, near-quorum age -> not due (slow only)", IX._node_due(NOW, True, 9, {}, NEAR) is False)
check("_node_due: v2 no k, past slow age -> due", IX._node_due(NOW, True, 9, {}, SLOW) is True)
check("_node_due: v2 k=3, count 3, near-quorum age -> due (fast)", IX._node_due(NOW, True, 3, {"external_final_k": 3}, NEAR) is True)
check("_node_due: v2 k=3, count 2, near-quorum age -> not due", IX._node_due(NOW, True, 2, {"external_final_k": 3}, NEAR) is False)
check("_node_due: v1 count 4, near-quorum age -> due (fast)", IX._node_due(NOW, False, 4, {}, NEAR) is True)
check("_node_due: v1 count 3, near-quorum age -> not due", IX._node_due(NOW, False, 3, {}, NEAR) is False)
check("_node_due: never checked -> always due", IX._node_due(NOW, True, 0, {}, None) is True)

# ---------------- flag off: the v1 SQL, version-blind, COALESCE(node_atts, qualified_atts) >= 4 is fast ----------------
os.environ.pop("POASCAN_SWAP_V2", None)
off = due({})
check("off: swap_v2_on() is False", H.swap_v2_on() is False)
check("off: near-quorum (count 9) at fast age is due", "a" * 64 in off)
check("off: past-slow row is due", "b" * 64 in off)
check("off: count 3 at fast age is NOT due (below v1 4, slow)", "c" * 64 not in off)
check("off: v1 count 4 at fast age is due", "e" * 64 in off)
check("off: v1 count 3 at fast age is NOT due", "f" * 64 not in off)
check("off: never-checked is due", "1" * 64 in off)
check("off: due set is exactly {a, b, e, 1}", off == {"a" * 64, "b" * 64, "e" * 64, "1" * 64})

# ---------------- flag on, NO external_final_k: a v2 row stays on the slow cadence (the correction) ----------------
os.environ["POASCAN_SWAP_V2"] = "1"
on_nok = due({})
check("on: swap_v2_on() is True", H.swap_v2_on() is True)
check("on no-k: v2 near-quorum age is NOT due (was due with the flag off)", "a" * 64 not in on_nok)
check("on no-k: v2 past the slow cadence is due", "b" * 64 in on_nok)
check("on no-k: v2 count 3 at fast age is not due", "c" * 64 not in on_nok)
check("on no-k: v1 count 4 unchanged, still due", "e" * 64 in on_nok)
check("on no-k: v1 count 3 unchanged, not due", "f" * 64 not in on_nok)
check("on no-k: never-checked is due", "1" * 64 in on_nok)
check("on no-k: due set is exactly {b, e, 1}", on_nok == {"b" * 64, "e" * 64, "1" * 64})

# ---------------- flag on, external_final_k = 3: v2 rows speed up at k, v1 unchanged ----------------
on_k = due({"external_final_k": 3})
check("on k=3: v2 count 9 at fast age is due", "a" * 64 in on_k)
check("on k=3: v2 count 3 at fast age is due (at k)", "c" * 64 in on_k)
check("on k=3: v2 count 2 at fast age is not due (below k)", "d" * 64 not in on_k)
check("on k=3: v1 count 4 still due", "e" * 64 in on_k)
check("on k=3: v1 count 3 still not due", "f" * 64 not in on_k)
check("on k=3: due set is exactly {a, b, c, e, 1}", on_k == {"a" * 64, "b" * 64, "c" * 64, "e" * 64, "1" * 64})

# ---------------- SQL pre-filter: a not-fast-due row is kept out of the scan window (trims offer_bodies) ----------------
# A row checked more recently than the fast cadence is neither fast nor slow due, so _node_due rejects it. The
# pre-filter drops it in SQL too, so store.offer_bodies is never asked for its body and the returned set is unchanged.
RECENT = NOW - (IX.NODE_RECHECK_NEAR_QUORUM_S - 1)   # newer than the fast window: not due on either cadence
H.write("INSERT INTO swaps(offer_id, status, node_state, node_atts, qualified_atts, node_checked, updated) VALUES(?,?,?,?,?,?,?)",
        ("0" * 64, "held", "held", None, 9, RECENT, NOW))
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
        ("tx-" + "0" * 64, "0" * 64, "swap-offer", "poa1maker", NOW - 5000, json.dumps(V2_BODY), 1, 0))

from poascan.swap import store as _ST
_seen = []
_orig_bodies = _ST.offer_bodies
def _spy_bodies(ids):
    _seen.append(list(ids))
    return _orig_bodies(ids)
_ST.offer_bodies = _spy_bodies
try:
    H.params = lambda: {"external_final_k": 3}
    on_k2 = set(IX.node_candidates(NOW, limit=100))
finally:
    _ST.offer_bodies = _orig_bodies
scanned = set(_seen[-1]) if _seen else set()
check("prefilter: not-fast-due row is not in the scanned (offer_bodies) window", "0" * 64 not in scanned)
check("prefilter: a fast-due row is still in the scanned window", "a" * 64 in scanned)
check("prefilter: returned set is unchanged by the pre-filter", on_k2 == {"a" * 64, "b" * 64, "c" * 64, "e" * 64, "1" * 64})

# ---------------- limit is honored on the flag-on path ----------------
H.params = lambda: {"external_final_k": 3}
check("on: limit caps the returned count", len(IX.node_candidates(NOW, limit=2)) == 2)

# ---------------- window ordering: a near-quorum row is not starved past NODE_V2_SCAN_MAX older low-count rows ----------------
# A fresh database: two low-count rows checked long ago (oldest), and one near-quorum row checked more recently but
# still fast-due. With the scan window set to 2, the oldest-first order alone would hold the two low-count rows and
# drop the near-quorum one, hiding its release a cadence. The near-quorum tier brings it into the window instead.
H.write("DELETE FROM swaps")
H.write("DELETE FROM swap_events")
OLDEST = NOW - (IX.NODE_RECHECK_S + 500)     # past the slow cadence, checked long ago
OLDER = NOW - (IX.NODE_RECHECK_S + 400)       # also past the slow cadence
STARVE_ROWS = [
    # offer_id, body, node_atts, qualified_atts, node_checked
    ("2" * 64, V1_BODY, 0, None, OLDEST),     # low count, oldest attempt: slow-due
    ("3" * 64, V1_BODY, 0, None, OLDER),      # low count, next oldest: slow-due
    ("4" * 64, V1_BODY, 5, None, NEAR),       # near quorum (>= NODE_NEAR_QUORUM), newer attempt: fast-due
]
for oid, body, nat, qat, checked in STARVE_ROWS:
    H.write("INSERT INTO swaps(offer_id, status, node_state, node_atts, qualified_atts, node_checked, updated) VALUES(?,?,?,?,?,?,?)",
            (oid, "held", "held", nat, qat, checked, NOW))
    H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
            ("tx-" + oid, oid, "swap-offer", "poa1maker", NOW - 5000, json.dumps(body), 1, 0))
H.params = lambda: {}
_orig_window = IX.NODE_V2_SCAN_MAX
IX.NODE_V2_SCAN_MAX = 2
try:
    starved = set(IX.node_candidates(NOW, limit=100))
finally:
    IX.NODE_V2_SCAN_MAX = _orig_window
check("starve: near-quorum row enters the capped window (not starved by older low-count rows)", "4" * 64 in starved)
check("starve: the oldest low-count row still gets a slot too", "2" * 64 in starved)
check("starve: window cap of 2 is honored (exactly two rows scanned)", len(starved) == 2)

# ---------------- v2 window ordering: a v2 near-quorum row (its own k, not v1's 4) is not starved ----------------
# The v1 tier key COALESCE(node_atts, qualified_atts, 0) >= 4 misses a v2 row near its own external_final_k: such a
# row carries node_atts=0 (COALESCE then reads 0, not qualified_atts) and sits below v1's fixed 4, so a plain
# oldest-first window would starve it behind older low-count rows and hide its release a cadence. The v2 tier clause
# (qualified_atts >= k) brings it forward. Published external_final_k = 3.
H.write("DELETE FROM swaps")
H.write("DELETE FROM swap_events")
V2_STARVE_ROWS = [
    # offer_id, body, node_atts, qualified_atts, node_checked
    ("5" * 64, V2_BODY, 0, None, OLDEST),     # low count, oldest attempt: slow-due (past slow cadence)
    ("6" * 64, V2_BODY, 0, None, OLDER),      # low count, next oldest: slow-due
    ("7" * 64, V2_BODY, 0, 3, NEAR),          # v2 near quorum at k=3; node_atts=0 so the v1 COALESCE tier misses it, fast-due
]
for oid, body, nat, qat, checked in V2_STARVE_ROWS:
    H.write("INSERT INTO swaps(offer_id, status, node_state, node_atts, qualified_atts, node_checked, updated) VALUES(?,?,?,?,?,?,?)",
            (oid, "held", "held", nat, qat, checked, NOW))
    H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, dropped) VALUES(?,?,?,?,?,?,?,?)",
            ("tx-" + oid, oid, "swap-offer", "poa1maker", NOW - 5000, json.dumps(body), 1, 0))
H.params = lambda: {"external_final_k": 3}
IX.NODE_V2_SCAN_MAX = 2
try:
    v2_starved = set(IX.node_candidates(NOW, limit=100))
finally:
    IX.NODE_V2_SCAN_MAX = _orig_window
check("v2 starve: near-quorum v2 row (qualified_atts=k, node_atts 0) enters the capped window", "7" * 64 in v2_starved)
check("v2 starve: the oldest low-count v2 row still gets a slot too", "5" * 64 in v2_starved)
check("v2 starve: window cap of 2 is honored (exactly two rows scanned)", len(v2_starved) == 2)

print()
if fails:
    print("FAILED %d: %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all passed")
