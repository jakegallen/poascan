"""swap _rc cache eviction (perf-memory-hotpath fix 5). Off by default the cache does a full clear() past 512
entries, dumping the expensive list/status copies with the cheap details. With POASCAN_SWAP_RC_LRU=1 it is a
bounded per-class LRU: the list/status paths are never count-evicted, only the oldest per-offer DETAIL entries
are, and clear() never runs. Usage: python3 tools/swap_rc_lru_test.py (temp db, no network)."""
import importlib, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "rc.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"; os.environ["POASCAN_SWAP_EVIDENCE"] = ""
os.environ["POASCAN_SWAP_RC_LRU"] = "1"; os.environ["POASCAN_SWAP_RC_DETAIL_MAX"] = "8"

from poascan import db; db.init()
import fixture; fixture.seed()
SW = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

check("flag reads on", SW._RC_LRU is True and SW._RC_DETAIL_MAX == 8)

def put(path):
    with SW._rc_lock:
        SW._rc_store(path, (1.0, ("gen", 0), ({}, path == "/api/swaps", "W/\"x\"")))

# store the expensive non-detail copies first
for p in ("/api/swaps", "/api/swaps/status", "/api/price", "/api/swaps/price-history"):
    put(p)
# then flood far more distinct per-offer detail paths than the cap
ids = ["%064x" % i for i in range(100)]
for i in ids:
    put("/api/swaps/" + i)

details = [k for k in SW._rc if SW._rc_is_detail(k)]
check("detail entries are bounded to the cap", len(details) == SW._RC_DETAIL_MAX)
check("the oldest detail entry was evicted", ("/api/swaps/" + ids[0]) not in SW._rc)
check("the newest detail entry survived", ("/api/swaps/" + ids[-1]) in SW._rc)
check("the newest cap-worth of details are exactly the ones kept",
      set(details) == {"/api/swaps/" + i for i in ids[-SW._RC_DETAIL_MAX:]})

# the expensive non-detail copies are NEVER count-evicted (this is the stampede the clear() caused)
for p in ("/api/swaps", "/api/swaps/status", "/api/price", "/api/swaps/price-history"):
    check("non-detail copy survives the detail flood: " + p, p in SW._rc)

# status and price-history are NOT details even though the OFFER regex matches them
check("/api/swaps/status is classified non-detail", SW._rc_is_detail("/api/swaps/status") is False)
check("/api/swaps/price-history is classified non-detail", SW._rc_is_detail("/api/swaps/price-history") is False)
check("a real 64-hex offer path is a detail", SW._rc_is_detail("/api/swaps/" + ids[5]) is True)

# re-inserting an existing detail path must not grow the cache or exceed the cap
n = len(SW._rc)
put("/api/swaps/" + ids[-1])
check("re-putting an existing detail path does not grow the cache", len(SW._rc) == n)
check("no clear() ever wiped the expensive copies (list still present)", "/api/swaps" in SW._rc)

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)   # importing swap.api starts a non-daemon warm thread; exit without waiting on it
