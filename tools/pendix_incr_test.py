"""Incremental pend_ix (1.26.465): after every kind of close write the incremental index equals a full rebuild, and an
appended close writes only the runs open at the previous close plus the new one (not the whole table).
Run: python3 tools/pendix_incr_test.py (temp db, no network)."""
import json, os, random, sys, tempfile
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "pi.db")
os.environ["POASCAN_INDEXER"] = "0"; os.environ["POA_BASE"] = "http://127.0.0.1:9"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, closestore as CS
fails = []
def ok(c, m):
    print(("ok   " if c else "FAIL ") + m); c or fails.append(m)
db.init(); CS.init()
K = "epochs:t"; rnd = random.Random(7)

def rec(ep, pend):
    return {"epoch": ep, "ts": 1796000000 + ep * 21600, "basis": {"a": 1, "pending": pend, "z": ep}}

def gen(prev, ep):
    p = {}
    for t, v in prev.items():
        x = rnd.random()
        if x < 0.15: continue                       # answer leaves the list
        p[t] = {"n": v["n"] + 1} if x < 0.35 else v   # value changes or stays
    for i in range(rnd.randint(3, 12)): p[f"tx{ep}_{i}"] = {"n": 0}
    if ep % 4 == 0 and prev: p["back"] = {"n": ep}   # one answer that comes and goes
    return p

def snap():
    return sorted(tuple(r.values()) for r in db.q("SELECT tx, pos0, pos1, v FROM pend_ix WHERE kind=?", (K,)))

def full_snap():
    CS._index(K, full=True); return snap()

recs = []; p = {}
for ep in range(1, 9):
    p = gen(p, ep); recs.append(rec(ep, p))
CS.write(K, recs)
ok(CS.STATS["full"] >= 1, "first index is a full one (no meta)")
base = snap(); ok(base == full_snap(), "full equals full")

# appends one at a time (the per-close path), each compared to a full rebuild
for ep in range(9, 30):
    p = gen(p, ep); recs.append(rec(ep, p))
    f0 = CS.STATS["full"]; i0 = CS.STATS["incr"]
    CS.write(K, recs)
    inc = snap(); m = CS.STATS["last_rows"]
    ok(CS.STATS["incr"] == i0 + 1 and CS.STATS["full"] == f0, f"E{ep}: appended close is incremental")
    ok(m <= len(p) + len(recs[-2]["basis"]["pending"]) + 1, f"E{ep}: wrote {m} runs, about one close's answers, not the table")
    ok(inc == full_snap(), f"E{ep}: incremental equals a full rebuild")

# append_records path (indexer)
p = gen(p, 30); r30 = rec(30, p); recs.append(r30)
CS.append_records(K, [r30]); inc = snap()
ok(CS.STATS["last_mode"] == "incr" and inc == full_snap(), "append_records: incremental equals full")
p = gen(p, 31); r31 = rec(31, p); recs.append(r31); p = gen(p, 32); r32 = rec(32, p); recs.append(r32)
CS.append_records(K, [r31], reindex=False); CS.append_records(K, [r32], reindex=False); CS.finalize(K); inc = snap()
ok(CS.STATS["last_mode"] == "incr" and inc == full_snap(), "two appends then finalize: incremental equals full")

# an existing close changes: must go full
recs[10] = rec(11, {"changed": {"n": 99}, **recs[10]["basis"]["pending"]})
f0 = CS.STATS["full"]; CS.write(K, recs)
ok(CS.STATS["full"] == f0 + 1, "a changed old close forces a full rebuild"); ok(snap() == full_snap(), "and it is right")
# shrink: must go full
recs = recs[:-3]; f0 = CS.STATS["full"]; CS.write(K, recs)
ok(CS.STATS["full"] == f0 + 1 and snap() == full_snap(), "a shorter list forces a full rebuild")
# sig of the last indexed close tampered out of band: full
db.write("UPDATE close_rows SET sig='x' WHERE kind=? AND pos=?", (K, len(recs) - 1))
p = gen(recs[-1]["basis"]["pending"], 40); recs.append(rec(40, p)); f0 = CS.STATS["full"]; CS.write(K, recs)
ok(CS.STATS["full"] == f0 + 1 and snap() == full_snap(), "a changed sig at n-1 forces a full rebuild")
# no change: noop
n0 = CS.STATS["noop"]; CS._index(K); ok(CS.STATS["noop"] == n0 + 1, "nothing new: no write")
# seed_meta adopts an existing full index, refuses a broken one
db.write("DELETE FROM pend_ix_meta WHERE kind=?", (K,))
ok(CS.seed_meta(K) is True and CS._ix_meta(K)[0] == len(recs), "seed_meta adopts a good pend_ix")
db.write("DELETE FROM pend_ix_meta WHERE kind=?", (K,))
db.write("DELETE FROM pend_ix WHERE kind=? AND pos1=?", (K, len(recs) - 1))
ok(CS.seed_meta(K) is False and CS._ix_meta(K) is None, "seed_meta refuses a pend_ix missing the last close")
p = gen(p, 41); recs.append(rec(41, p)); CS.write(K, recs)
ok(CS.STATS["last_mode"] == "full" and snap() == full_snap(), "and the next index is full and right")
# readers still work
pos = 5; want = {t: v for t, v in recs[pos]["basis"]["pending"].items()}
ok(CS.pending_get(K, pos, list(want)) == want, "pending_get reads the right rows")
if fails: print("FAILED", len(fails)); sys.exit(1)
print("pendix incremental ok")
