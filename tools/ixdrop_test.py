"""Redundant txs indexes (Dec 9 2026): a fresh DB never makes txs_from or txs_to, an old DB has them dropped, and the
address lookups that used them (captured from the test suite, tools/ixdrop_queries.json) still search an index with no
full scan of txs and no extra sort. Usage: python3 tools/ixdrop_test.py"""
import json, os, sys, tempfile
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "ix.db"); os.environ.setdefault("POASCAN_SEGMENTS", "1")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
from poascan import db
fails = []
def check(n, ok, x=""):
    print(("ok   " if ok else "FAIL ") + n + ("" if ok else " " + str(x))); ok or fails.append(n)
db.init()
names = lambda: {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
check("fresh DB has no txs_from / txs_to", not ({"txs_from", "txs_to"} & names()))
check("txs_from_k and txs_to_k are kept", {"txs_from_k", "txs_to_k"} <= names())
qs = json.load(open(os.path.join(HERE, "ixdrop_queries.json")))
def plans():
    out = []
    for q in qs:
        s = q.replace("?", "'x'")
        out.append([r[3] for r in db.conn().execute("EXPLAIN QUERY PLAN " + s)])
    return out
db.write("CREATE INDEX txs_from ON txs(from_addr, ts DESC)"); db.write("CREATE INDEX txs_to ON txs(to_addr, ts DESC)")
before = plans()
check("drop removes both", sorted(db.drop_redundant_indexes()) == ["txs_from", "txs_to"] and not ({"txs_from", "txs_to"} & names()))
check("drop is idempotent", db.drop_redundant_indexes() == [])
after = plans()
for q, p0, p1 in zip(qs, before, after):
    scan = any(x.startswith("SCAN txs") or x.startswith("SCAN t ") for x in p1)
    sorts = sum("TEMP B-TREE" in x for x in p1) > sum("TEMP B-TREE" in x for x in p0)
    check("indexed, no new sort: " + q[:70], not scan and not sorts, p1)
src = open(os.path.join(HERE, "..", "poascan", "db.py"), encoding="utf-8").read()
check("schema no longer creates them", "INDEX IF NOT EXISTS txs_from ON" not in src and "INDEX IF NOT EXISTS txs_to ON" not in src)
if fails: print("FAILED", len(fails)); sys.exit(1)
print("ixdrop ok")
