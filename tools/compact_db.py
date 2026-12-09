"""POAScan database compaction (Dec 9 2026). Run ON the Fly machine (fly ssh console), as root, with python3.
See /workspace/poascan-diskfull/COMPACT-RUNBOOK.md (box) for the full procedure.

  python3 compact_db.py precheck            sizes, free space, whether the hold is on and the DB is closed
  python3 compact_db.py measure             VACUUM INTO a scratch file from the live DB (read only on the source), time it, delete the scratch file
  python3 compact_db.py compact             hold must be on: checkpoint, VACUUM INTO poascan.compact.db, quick_check, row counts equal
  python3 compact_db.py swap                hold must be on: poascan.db -> poascan.db.pre-compact, poascan.compact.db -> poascan.db
  python3 compact_db.py rollback            hold must be on: put poascan.db.pre-compact back
  python3 compact_db.py cleanup --yes       delete poascan.db.pre-compact (only after the site is verified)

Paths: POASCAN_DB (default /data/poascan.db); the hold marker is MAINT_HOLD beside it (poascan/holdmode.py)."""
import json, os, shutil, sqlite3, sys, time

DB = os.environ.get("POASCAN_DB", "/data/poascan.db")
D = os.path.dirname(os.path.abspath(DB))
NEW = os.path.join(D, "poascan.compact.db")
OLD = DB + ".pre-compact"
SCRATCH = os.path.join(D, "poascan.measure-scratch.db")
HOLD = os.environ.get("POASCAN_HOLD_FILE") or os.path.join(D, "MAINT_HOLD")
UID = int(os.environ.get("POASCAN_UID", "10001"))

def gb(n): return "%.2f GB" % (n / 1e9)
def size(p):
    try: return os.path.getsize(p)
    except OSError: return 0
def free(): return shutil.disk_usage(D).free

def openers(path):
    """PIDs with path (or its -wal/-shm) open, from /proc (no lsof on the image)."""
    want = {os.path.realpath(path + s) for s in ("", "-wal", "-shm")}; out = set()
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == os.getpid(): continue
        try:
            for fd in os.listdir(f"/proc/{p}/fd"):
                try:
                    if os.path.realpath(os.readlink(f"/proc/{p}/fd/{fd}")) in want: out.add(int(p))
                except OSError: pass
        except OSError: pass
    return sorted(out)

def need_hold():
    if not os.path.exists(HOLD): sys.exit(f"refusing: hold marker {HOLD} is missing (touch it and restart the machine first)")
    o = openers(DB)
    if o: sys.exit(f"refusing: {DB} is open by pid {o} (the server is not in hold)")

def counts(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ts = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in ts}, \
               sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'"))
    finally: c.close()

def vacuum_into(src, dst, ro=True):
    if os.path.exists(dst): sys.exit(f"refusing: {dst} already exists")
    c = sqlite3.connect(f"file:{src}?mode=ro" if ro else src, uri=ro, timeout=60)
    t0 = time.time()
    try: c.execute("VACUUM INTO ?", (dst,))
    finally: c.close()
    return time.time() - t0

def precheck():
    d = dict(db=DB, db_bytes=size(DB), wal_bytes=size(DB + "-wal"), free_bytes=free(), hold=os.path.exists(HOLD), open_by=openers(DB),
             new_exists=os.path.exists(NEW), old_exists=os.path.exists(OLD))
    d["need_free_bytes"] = d["db_bytes"] + d["wal_bytes"] + (1 << 30)
    d["enough_space"] = d["free_bytes"] >= d["need_free_bytes"]
    print(json.dumps(d, indent=1)); return d

def measure():
    d = precheck()
    if not d["enough_space"]: sys.exit("not enough free space to measure")
    dt = vacuum_into(DB, SCRATCH)
    out = size(SCRATCH)
    try: os.unlink(SCRATCH)
    except OSError: pass
    print(json.dumps(dict(vacuum_into_s=round(dt, 1), source_bytes=d["db_bytes"], output_bytes=out, saved_bytes=d["db_bytes"] - out)))

def compact():
    need_hold(); d = precheck()
    if not d["enough_space"]: sys.exit("not enough free space")
    c = sqlite3.connect(DB, timeout=60)
    try: print("checkpoint", c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
    finally: c.close()
    dt = vacuum_into(DB, NEW, ro=False)
    c = sqlite3.connect(NEW)
    try:
        qc = c.execute("PRAGMA quick_check").fetchall()
        c.execute("PRAGMA journal_mode=WAL")
    finally: c.close()
    if qc != [("ok",)]: sys.exit(f"quick_check failed on {NEW}: {qc[:5]} (nothing swapped)")
    a, ai = counts(DB); b, bi = counts(NEW)
    if a != b or ai != bi:
        diff = {t: (a.get(t), b.get(t)) for t in set(a) | set(b) if a.get(t) != b.get(t)}
        sys.exit(f"row counts or indexes differ (nothing swapped): {diff} {set(ai) ^ set(bi)}")
    c = sqlite3.connect(DB, timeout=60)
    try: c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally: c.close()
    os.chown(NEW, UID, UID)
    print(json.dumps(dict(vacuum_into_s=round(dt, 1), old_bytes=size(DB), new_bytes=size(NEW), saved_bytes=size(DB) - size(NEW), tables=len(a), rows=sum(a.values()), quick_check="ok")))

def _mv(a, b):
    if os.path.exists(a): os.rename(a, b); print("mv", a, b)

def swap():
    need_hold()
    if not os.path.exists(NEW): sys.exit("no compacted file; run compact first")
    if os.path.exists(OLD): sys.exit(f"refusing: {OLD} exists (an earlier swap was not cleaned up)")
    if size(DB + "-wal"): sys.exit(f"refusing: {DB}-wal is not empty; run compact again (it checkpoints first)")
    _mv(DB, OLD)
    for s in ("-wal", "-shm"): _mv(DB + s, OLD + s)
    for s in ("-wal", "-shm"): _mv(NEW + s, NEW + s + ".unused")
    _mv(NEW, DB)
    for p in (DB, OLD):
        if os.path.exists(p): os.chown(p, UID, UID)
    print(json.dumps(dict(swapped=True, db_bytes=size(DB), kept_old=OLD, free_bytes=free())))

def rollback():
    need_hold()
    if not os.path.exists(OLD): sys.exit(f"nothing to roll back: {OLD} is missing")
    tag = time.strftime("%Y%m%d-%H%M%S")
    for s in ("", "-wal", "-shm"): _mv(DB + s, f"{DB}.failed-{tag}{s}")
    _mv(OLD, DB)
    for s in ("-wal", "-shm"): _mv(OLD + s, DB + s)
    os.chown(DB, UID, UID)
    print(json.dumps(dict(rolled_back=True, db_bytes=size(DB))))

def cleanup(args):
    if "--yes" not in args: sys.exit("cleanup deletes the pre-compact copy; pass --yes")
    if not os.path.exists(OLD): sys.exit("nothing to clean up")
    if openers(OLD): sys.exit("pre-compact copy is open; refusing")
    for s in ("", "-wal", "-shm"):
        if os.path.exists(OLD + s): os.unlink(OLD + s); print("rm", OLD + s)
    print(json.dumps(dict(free_bytes=free())))

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"precheck": precheck, "measure": measure, "compact": compact, "swap": swap, "rollback": rollback}.get(cmd, lambda: None)() if cmd != "cleanup" else cleanup(sys.argv[2:])
    if cmd not in ("precheck", "measure", "compact", "swap", "rollback", "cleanup"): print(__doc__); sys.exit(2)
