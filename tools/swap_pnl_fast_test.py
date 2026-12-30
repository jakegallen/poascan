"""swap pnl short-cache + row cap (perf-memory-hotpath fix 4, pnl). The fast path (POASCAN_SWAP_PNL_FAST) is
output-equivalent to the original below the row ceiling, and folds a burst of identical polls into one build via a
1.5 s single-flight micro-cache. Usage: python3 tools/swap_pnl_fast_test.py (temp db, no network)."""
import importlib, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "p.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"; os.environ["POASCAN_SWAP_EVIDENCE"] = ""
os.environ["POASCAN_SWAP_PNL_FAST"] = "1"

from poascan import db; db.init()
PNL = importlib.import_module("poascan.swap.pnl")

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

A = "poa1" + "A" * 40
B = "poa1" + "B" * 40
base = 1_700_000_000
for i in range(12):
    oid = "%064x" % (0x2000 + i)
    created = base + i * 1000
    maker, taker = (A, B) if i % 2 == 0 else (B, A)   # A is maker on evens, taker on odds
    db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, taker, poa, chain, asset, want, status, fill_ts, fill_usd, fee_bp, created_ts) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             (oid, maker, taker, 10.0 + i, "SOL", "SOL", 1.5, "filled", created + 50, 100.0, 100, created))

check("flag reads on", PNL._PNL_FAST is True)

# equivalence below the ceiling: the fast path matches the original byte-for-byte
PNL._PNL_FAST = False
slow = PNL.pnl(A, offset=0, limit=20)
PNL._PNL_FAST = True; PNL._pnl_cache.clear()
fast = PNL.pnl(A, offset=0, limit=20)
check("fast path equals original (full)", slow == fast)
check("P&L actually computed some swaps", fast["swaps"] > 0)

PNL._PNL_FAST = False
slow2 = PNL.pnl(A, offset=1, limit=3)
PNL._PNL_FAST = True; PNL._pnl_cache.clear()
fast2 = PNL.pnl(A, offset=1, limit=3)
check("fast path equals original (paged offset/limit)", slow2 == fast2)

# single-flight micro-cache: a second poll within the TTL returns the SAME cached object, even after a DB change
PNL._pnl_cache.clear()
r1 = PNL.pnl(A)
db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, taker, poa, chain, asset, want, status, fill_ts, fill_usd, fee_bp, created_ts) "
         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", ("%064x" % 0x3000, A, B, 99.0, "SOL", "SOL", 1.5, "filled", base + 99999, 100.0, 100, base + 99000))
r2 = PNL.pnl(A)
check("a second poll within the TTL returns the cached copy", r1 is r2)

# past the TTL the cache rebuilds and now reflects the new swap
PNL._PNL_TTL = 0.0
r3 = PNL.pnl(A)
check("past the TTL the P&L rebuilds and sees the new swap", r3["swaps"] == r1["swaps"] + 1)

# cache is bounded (does not grow without limit)
PNL._PNL_TTL = 1.5
for i in range(400):
    PNL.pnl("poa1" + ("%040d" % i))
check("the pnl cache stays bounded", len(PNL._pnl_cache) <= 256)

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)
