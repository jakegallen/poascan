"""WS27 swap v2 Round 8: the server cache-header choice and the last-good swap copy (poascan/server.py), flag
POASCAN_SWAP_V2_ROUND8_FIXES (gated under POASCAN_SWAP_V2). No network. A temp database so importing the server is safe.

Checks the pure helpers server.send()/_shed()/the Busy handlers call:
  item 1  _round8_swap_api(p) picks the swap read paths (/api/swaps, /api/swaps/<id>, /api/status) only when both flags
          are on, and ROUND8_SWAP_CC carries s-maxage=15 and stale-if-error=0; with the flag off it is a pass through.
  item 2  the bounded last-good store round-trips, and _round8_swap_api gates the stale-serve decision.
Run: python3 tools/swap_v2_round8_headers_test.py"""
import os
import sys
import tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r8.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)

from poascan import db
db.init()
from poascan import server as SRV

OID = "a" * 64
SWAP_PATHS = ["/api/swaps", "/api/swaps/" + OID, "/api/status"]
NON = ["/api/txs", "/api/summary", "/", "/api/swaps/bad", "/api/swaps/" + "a" * 63]

# ---------------- flag off: _round8_swap_api is False everywhere (headers byte-identical) ----------------
for p in SWAP_PATHS + NON:
    check("off: _round8_swap_api False " + p, SRV._round8_swap_api(p) is False)

# ---------------- flag on: only the swap read paths select the Round 8 cache header ----------------
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
for p in SWAP_PATHS:
    check("on: _round8_swap_api True " + p, SRV._round8_swap_api(p) is True)
for p in NON:
    check("on: _round8_swap_api False for a non-swap path " + p, SRV._round8_swap_api(p) is False)
check("on: needs BOTH flags (v2 off -> False)", (os.environ.pop("POASCAN_SWAP_V2", None), SRV._round8_swap_api("/api/swaps"))[1] is False)
os.environ["POASCAN_SWAP_V2"] = "1"

# the Round 8 cache-control value: s-maxage bounded + stale-if-error disabled
check("ROUND8_SWAP_CC carries s-maxage=15", "s-maxage=15" in SRV.ROUND8_SWAP_CC)
check("ROUND8_SWAP_CC carries stale-if-error=0", "stale-if-error=0" in SRV.ROUND8_SWAP_CC)
check("ROUND8_SWAP_CC carries stale-while-revalidate=15", "stale-while-revalidate=15" in SRV.ROUND8_SWAP_CC)

# ---------------- item 2: the bounded last-good store round-trips ----------------
SRV._SWAP_LASTGOOD.clear()
check("last-good: empty before any put", SRV._swap_lastgood_get("/api/swaps") is None)
SRV._swap_lastgood_put("/api/swaps", '{"ok":1}')
check("last-good: round-trips the stored body", SRV._swap_lastgood_get("/api/swaps") == '{"ok":1}')
# bounded: never grows past the max
for i in range(SRV._SWAP_LASTGOOD_MAX + 10):
    SRV._swap_lastgood_put("/api/swaps/" + ("%064x" % i), "{}")
check("last-good: bounded at the max", len(SRV._SWAP_LASTGOOD) <= SRV._SWAP_LASTGOOD_MAX)
SRV._SWAP_LASTGOOD.clear()

for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
    os.environ.pop(k, None)

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
