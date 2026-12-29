"""swap cache version + indexes (perf-memory-hotpath fix 2). Off by default _version() runs COUNT/SUM/MAX full
scans over swaps + swap_events and folds fetch_log timestamps (every upstream poll evicts a fresh copy). With
POASCAN_SWAP_VER_GEN=1 it keys on db.swap_gen() (a swap-table write generation) memoized at most once a second
and does NOT fold the fetch timestamps. Also checks the new idempotent indexes exist.
Usage: python3 tools/swap_vergen_test.py (temp db, no network)."""
import importlib, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "v.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"; os.environ["POASCAN_SWAP_EVIDENCE"] = ""
os.environ["POASCAN_SWAP_VER_GEN"] = "1"

from poascan import db
db.init()

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# the new indexes exist after init() (idempotent CREATE INDEX IF NOT EXISTS)
idx = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
for want in ("idx_swap_events_offer_kind", "idx_swap_events_kind_final_dropped", "idx_swaps_maker", "idx_swaps_taker", "idx_swaps_updated"):
    check("index present: " + want, want in idx)

# db.swap_gen bumps on a swap-table write, not on a non-swap write
g0 = db.swap_gen()
db.write("INSERT OR REPLACE INTO txs(id, type, final) VALUES('ab', 'transfer', 1)")   # non-swap write
check("a non-swap write does not bump swap_gen", db.swap_gen() == g0)
db.write("INSERT OR REPLACE INTO fetch_log(endpoint,last_ok,fails,next_at,bytes) VALUES('/x',1,0,0,1)")   # fetch_log poll
check("a fetch_log write does not bump swap_gen", db.swap_gen() == g0)
db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, status, updated) VALUES(?,?,?,?)", ("f0"*32, "poa1"+"A"*40, "open", 1))
check("a swaps write bumps swap_gen", db.swap_gen() == g0 + 1)
db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, ts, final, dropped) VALUES(?,?,?,?,1,0)", ("c0"*32, "f0"*32, "swap-offer", 1))
check("a swap_events write bumps swap_gen", db.swap_gen() == g0 + 2)

SW = importlib.import_module("poascan.swap.api")

# memoized at most once a second: two quick calls return the same version even across a swap write
v1 = SW._version()
db.write("UPDATE swaps SET updated=2 WHERE offer_id=?", ("f0"*32,))   # bumps swap_gen, but memo still warm
v2 = SW._version()
check("the generation version is memoized within the 1 s window", v1 == v2)
check("the version is the cheap generation shape (no fetch timestamps)", isinstance(v1, tuple) and v1[0] == "gen")

# force past the memo window: the version now reflects the newer swap generation
SW._VER_MEMO_TTL = 0.0
v3 = SW._version()
check("past the memo window the version advances with the swap generation", v3 != v1)

# a fetch_log poll (no swap write) must NOT change the generation version
gbefore = db.swap_gen()
db.write("INSERT OR REPLACE INTO fetch_log(endpoint,last_ok,fails,next_at,bytes) VALUES('/y',99,0,0,1)")
v4 = SW._version()
check("swap_gen unchanged by the fetch_log poll", db.swap_gen() == gbefore)
check("the generation version is unchanged by an upstream poll", v4 == v3)

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.exit(1 if fails else 0)
