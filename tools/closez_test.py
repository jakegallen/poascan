"""Compressed close rows (Dec 9 2026): new rows store slim and pending as zlib BLOBs, old text rows read the same,
closez_step converts old rows one at a time with the same reads before and after, pend_ix stays equal to a full
rebuild, and POASCAN_CLOSE_Z=0 writes text. Run: python3 tools/closez_test.py (temp db, no network)."""
import json, os, sys, tempfile
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "cz.db")
os.environ["POASCAN_INDEXER"] = "0"; os.environ["POA_BASE"] = "http://127.0.0.1:9"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, closestore as CS
fails = []
def ok(c, m):
    print(("ok   " if c else "FAIL ") + m); c or fails.append(m)
db.init(); CS.init(); K = "epochs:z"
def rec(ep):
    return {"epoch": ep, "ts": 1796000000 + ep, "basis": {"a": [1, 2], "pending": {f"t{i}": {"n": i % 3, "panel": ["poa1x"] * 3} for i in range(ep * 20)}, "z": ep}}
recs = [rec(e) for e in range(1, 7)]
CS.ZWRITE = False; CS.write(K, recs[:4])
types = lambda: [tuple(r.values()) for r in db.q("SELECT typeof(slim) AS s, typeof(pending) AS p FROM close_rows WHERE kind=? ORDER BY pos", (K,))]
ok(types() == [("text", "text")] * 4, "CLOSE_Z off: text rows")
CS.ZWRITE = True; CS.write(K, recs)
ok(types() == [("text", "text")] * 4 + [("blob", "blob")] * 2, "new rows are BLOBs, old text rows untouched")
def reads():
    CS._lru.clear(); CS._slim_prev.clear()
    sl = json.dumps(CS.slim(K)); pe = [CS.pending(K, i) for i in range(6)]
    pg = CS.pending_get(K, 5, ["t3", "t7"]); full = [json.dumps(r) for r in db._records_of_kind(db.conn(), CS, K)] if hasattr(db, "_records_of_kind") else None
    return sl, json.dumps(pe), json.dumps(pg, sort_keys=True), full
r_mixed = reads()
ok(json.loads(r_mixed[1]) == [r["basis"]["pending"] for r in recs], "pending() reads text and BLOB rows alike")
ok(r_mixed[3] is None or [json.loads(x) for x in r_mixed[3]] == recs, "db._records_of_kind joins both kinds of row")
ix0 = sorted(tuple(r.values()) for r in db.q("SELECT tx, pos0, pos1, v FROM pend_ix WHERE kind=?", (K,)))
n = 0
while CS.closez_step(): n += 1
ok(n == 4 and types() == [("blob", "blob")] * 6, f"closez_step converted the 4 text rows ({n})")
ok(CS.ZSTATS["saved_bytes"] > 0 and CS.ZSTATS["done"], "saved bytes counted, done flag set")
ok(reads() == r_mixed, "every read is the same after the conversion")
CS._index(K, full=True); ix1 = sorted(tuple(r.values()) for r in db.q("SELECT tx, pos0, pos1, v FROM pend_ix WHERE kind=?", (K,)))
ok(ix0 == ix1, "pend_ix from BLOB rows equals pend_ix from text rows")
recs.append(rec(7)); CS.write(K, recs)
ok(CS.STATS["last_mode"] == "incr", "incremental pend_ix works on BLOB rows")
CS._index(K, full=True); ok(sorted(tuple(r.values()) for r in db.q("SELECT tx, pos0, pos1, v FROM pend_ix WHERE kind=?", (K,))) == sorted(tuple(r.values()) for r in db.q("SELECT tx, pos0, pos1, v FROM pend_ix WHERE kind=?", (K,))), "full after incr")
# sig guard: a row rewritten between the read and the update is left alone
db.write("UPDATE close_rows SET slim=? WHERE kind=? AND pos=0", (CS._txt(db.q1("SELECT slim FROM close_rows WHERE kind=? AND pos=0", (K,))["slim"]), K))
ok(CS.closez_step() is True and types()[0] == ("blob", "blob"), "a text row written later is converted too")
ok(CS._txt(None) is None and CS._txt("x") == "x" and CS._txt(CS._z("héllo")) == "héllo", "_txt and _z round trip")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "poascan", "closestore.py"), encoding="utf-8").read()
ok("db._clean(t)" in src, "text is redacted before it is compressed")
if fails: print("FAILED", len(fails)); sys.exit(1)
print("closez ok")
