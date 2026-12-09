"""WAL cap (1.26.464): the checkpoint pass leaves a small WAL alone, runs PASSIVE over the soft size, TRUNCATE over the hard size,
cuts the file back, survives a pinned reader without raising or blocking, and journal_size_limit is set on both connection kinds.
Usage: python3 tools/wal_cap_test.py"""
import os, sqlite3, sys, tempfile, threading, time
tmp = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(tmp, "t.db")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db
fails = []
def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + (" " + str(extra) if extra and not ok else ""))
    if not ok: fails.append(name)

db.init()
check("conn() journal_size_limit", db.conn().execute("PRAGMA journal_size_limit").fetchone()[0] == db.WAL_LIMIT)
bc = db._big_conn(); check("_big_conn() journal_size_limit", bc.execute("PRAGMA journal_size_limit").fetchone()[0] == db.WAL_LIMIT); bc.close()

# a writer connection that never auto-checkpoints, so the WAL grows like it did in production
w = sqlite3.connect(db.DB_PATH, timeout=30); w.execute("PRAGMA wal_autocheckpoint=0"); w.execute("PRAGMA journal_mode=WAL")
w.execute("CREATE TABLE IF NOT EXISTS pad(i INTEGER PRIMARY KEY, v TEXT)")
def grow(mb):
    n = 0
    while db.wal_size() < mb * 1024 * 1024:
        w.executemany("INSERT INTO pad(v) VALUES(?)", [("x" * 4000,) for _ in range(500)]); w.commit(); n += 1
grow(3)
r = db.wal_checkpoint_once(soft=8 << 20, hard=64 << 20)
check("small WAL is left alone", r[0] is None and db.wal_size() >= 3 << 20, r)
grow(10)
sz = db.wal_size(); r = db.wal_checkpoint_once(soft=8 << 20, hard=64 << 20)
check("over soft: PASSIVE", r[0] == "PASSIVE" and r[1] == 0, r)
check("PASSIVE does not shrink the file", db.wal_size() >= sz - 4096, (sz, db.wal_size()))
# over hard: TRUNCATE empties the file
r = db.wal_checkpoint_once(soft=1 << 20, hard=2 << 20)
check("over hard: TRUNCATE, not busy", r[0] == "TRUNCATE" and r[1] == 0, r)
check("TRUNCATE cuts the WAL to 0", db.wal_size() == 0, db.wal_size())
# a pinned reader: the pass must return (busy) in about WAL_BUSY_MS and not raise
grow(6)
rd = sqlite3.connect(db.DB_PATH); rd.execute("BEGIN"); rd.execute("SELECT count(*) FROM pad").fetchall()
grow(8)
db.WAL_BUSY_MS = 300
t0 = time.time(); r = db.wal_checkpoint_once(soft=1 << 20, hard=2 << 20); dt = time.time() - t0
check("pinned reader: no exception, bounded wait", dt < 5, dt)
rd.rollback(); rd.close()
r = db.wal_checkpoint_once(soft=1 << 20, hard=2 << 20)
check("reader gone: TRUNCATE succeeds", r[0] == "TRUNCATE" and r[1] == 0 and db.wal_size() == 0, (r, db.wal_size()))
st = db.wal_stats(); check("stats", st["truncates"] >= 2 and st["max_seen"] > 0 and "wal_bytes" in st, st)
# the thread starts once
t1 = db.start_wal_checkpointer(); t2 = db.start_wal_checkpointer()
check("checkpointer thread starts once", t1 is t2 and t1.is_alive() and t1.daemon)
w.close()
if fails: print("FAILED:", fails); sys.exit(1)
print("wal cap ok")
