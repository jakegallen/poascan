"""WS33 (swap v2 Round 12) item 3: detail freshness, behind POASCAN_SWAP_V2_ROUND12_FIXES (with POASCAN_SWAP_V2). No
network: a temp database and monkeypatched host hooks / indexer fetch stand in.

Tests (spec jakegallen/poascan#323):
  2. Flag on: swap_node_offer does NOT hand back a last good node copy older than NODE_OFFER_TTL_S after a failed fresh
     read (it is not presented as current); flag off it returns the stale copy as on 639fd3e6.
  3. Flag on: a single-offer DETAIL build reads a stored open (or delisted) v2 row at settlement priority 0 (not 3);
     a LIST build keeps priority 3; flag off a detail is unchanged (priority 3).
  4. Flag on: detail_lastgood_stale is True when the stored row moved on (copy says open, row now filled); off / equal
     statuses return False (serve as on 639fd3e6).
Usage: python3 tools/swap_v2_round12_detail_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402
db.init()
import importlib   # noqa: E402
API = importlib.import_module("poascan.swap.api")   # the MODULE (poascan.swap re-exports api() as a function, which import-as would shadow)
from poascan.swap import host_poascan as HP   # noqa: E402
from poascan import indexer as IDX, swapv2 as V   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

OID = ("a" * 64)
NOW = time.time()

def _set_r12(on):
    if on:
        os.environ["POASCAN_SWAP_V2_ROUND12_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND12_FIXES", None)

# ===================== test 2: node copy age guard on a failed read =====================
# Seed the node-offer cache with an OPEN copy older than NODE_OFFER_TTL_S (60 s), then force the fresh read to raise.
def _fail_fetch(*a, **k):
    raise RuntimeError("minepoa unreachable")
IDX.fetch = _fail_fetch   # swap_node_offer does `from .. import indexer as _I` then _I.fetch(...)
OLD = {"id": OID, "state": "open"}
HP._node_offer_store(OID, time.time() - 120, OLD)   # 120 s old: past the 60 s TTL

_set_r12(False)
off = HP.swap_node_offer(OID)
check("flag off: a 120 s old copy after a failed read is still returned (byte-identical to 639fd3e6)", off == OLD)

HP._node_offer_store(OID, time.time() - 120, OLD)   # re-seed (the failed read did not overwrite)
_set_r12(True)
on = HP.swap_node_offer(OID)
check("flag on: a 120 s old copy after a failed read is NOT presented as current (None)", on is None)

# a FRESH copy is still returned on a failed read (the fresh check short-circuits before the fetch), both flags
HP._node_offer_store(OID, time.time(), OLD)   # fresh
check("flag on: a fresh (< 60 s) copy is returned without a fetch", HP.swap_node_offer(OID) == OLD)

# ===================== test 3: detail reads a stored open v2 row at priority 0 =====================
_r12 = {"on": True}
API.H.swap_v2_round12_on = lambda: _r12["on"]
open_v2 = {"status": "open", "version": 2, "offer_id": OID}

_r12["on"] = True
check("flag on, DETAIL: a stored open v2 row is priority 0 (r8 on)", API._settle_prio(dict(open_v2), False, NOW, r8=True, detail=True) == 0)
check("flag on, LIST: a stored open v2 row stays priority 3 (r8 on)", API._settle_prio(dict(open_v2), False, NOW, r8=True, detail=False) == 3)
check("flag on, DETAIL: a stored open v2 row is priority 0 even with r8 off", API._settle_prio(dict(open_v2), False, NOW, r8=False, detail=True) == 0)
check("flag on, DETAIL: a delisted v2 row is priority 0 with r8 off",
      API._settle_prio({"status": "delisted", "version": 2, "offer_id": OID}, False, NOW, r8=False, detail=True) == 0)
_r12["on"] = False
check("flag off, DETAIL: a stored open v2 row keeps priority 3 (r8 on, byte-identical)", API._settle_prio(dict(open_v2), False, NOW, r8=True, detail=True) == 3)
check("flag off, DETAIL: a stored open v2 row with r8 off is None (byte-identical)", API._settle_prio(dict(open_v2), False, NOW, r8=False, detail=True) is None)

# ===================== test 4: detail last-good invalidation when the stored row moved on =====================
import json
API.S.offer = lambda oid: {"status": "filled", "offer_id": oid}   # the store now has it filled
open_body = json.dumps({"offer": {"offer_id": OID, "status": "open"}, "events": []})
filled_body = json.dumps({"offer": {"offer_id": OID, "status": "filled"}, "events": []})
check("detail_lastgood_stale: copy says open, row now filled -> stale (not served)", API.detail_lastgood_stale(OID, open_body) is True)
check("detail_lastgood_stale: copy already filled, row filled -> not stale (served)", API.detail_lastgood_stale(OID, filled_body) is False)
API.S.offer = lambda oid: None
check("detail_lastgood_stale: no stored row -> not stale (serve as before)", API.detail_lastgood_stale(OID, open_body) is False)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED")
sys.exit(1 if fails else 0)
