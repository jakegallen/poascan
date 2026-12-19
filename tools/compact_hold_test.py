"""Compaction runbook (Dec 9 2026): the maintenance hold opens no database, answers /healthz 200 and other paths 503,
and boots normally once the marker is removed; tools/compact_db.py refuses without the hold, then compacts, swaps,
keeps every row and rolls back. Usage: python3 tools/compact_hold_test.py"""
import json, os, socket, sqlite3, subprocess, sys, tempfile, time, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, ".."); sys.path.insert(0, ROOT)
fails = []
def check(n, ok, x=""):
    print(("ok   " if ok else "FAIL ") + n + ("" if ok else " " + str(x))); ok or fails.append(n)
def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
def get(u):
    try:
        with urllib.request.urlopen(u, timeout=5) as f: return f.status, f.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
    except Exception as e: return None, str(e).encode()

# 1. hold mode in the real server process
tmp = tempfile.mkdtemp(); dbp = os.path.join(tmp, "poascan.db"); hold = os.path.join(tmp, "MAINT_HOLD"); open(hold, "w").close()
p = port(); env = dict(os.environ, POASCAN_DB=dbp, PORT=str(p), HOST="127.0.0.1", POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    st = None
    for _ in range(100):
        st, b = get(f"http://127.0.0.1:{p}/healthz")
        if st: break
        time.sleep(0.2)
    check("hold: /healthz 200 maintenance", st == 200 and b"maintenance" in b, (st, b[:80]))
    st, b = get(f"http://127.0.0.1:{p}/"); check("hold: pages 503", st == 503 and b"maintenance" in b, st)
    st, b = get(f"http://127.0.0.1:{p}/api/v1/summary"); check("hold: API 503 JSON", st == 503 and json.loads(b)["error"] == "maintenance", st)
    check("hold: no database file opened or created", not os.path.exists(dbp) and not os.path.exists(dbp + "-wal"))
    os.unlink(hold)
    ok = False
    for _ in range(300):
        st, b = get(f"http://127.0.0.1:{p}/healthz")
        if st == 200 and b"maintenance" not in b and os.path.exists(dbp): ok = True; break
        time.sleep(0.3)
    check("released: the same process boots normally and opens the database", ok and proc.poll() is None, (st, b[:80]))
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()

# 2. compact_db.py end to end on a small WAL database
tmp = tempfile.mkdtemp(); dbp = os.path.join(tmp, "poascan.db")
c = sqlite3.connect(dbp); c.execute("PRAGMA journal_mode=WAL")
c.execute("CREATE TABLE t(i INTEGER PRIMARY KEY, v TEXT)"); c.execute("CREATE INDEX t_v ON t(v)")
c.executemany("INSERT INTO t(v) VALUES(?)", [("x" * 500,) for _ in range(20000)]); c.commit()
c.execute("DELETE FROM t WHERE i % 2 = 0"); c.commit(); c.close()
env = dict(os.environ, POASCAN_DB=dbp, POASCAN_UID=str(os.getuid()))
run = lambda *a: subprocess.run([sys.executable, os.path.join(HERE, "compact_db.py"), *a], env=env, capture_output=True, text=True)
r = run("compact"); check("compact refuses without the hold", r.returncode != 0 and "hold marker" in (r.stderr + r.stdout))
r = run("measure"); m = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {}
check("measure: times VACUUM INTO and removes its scratch file", m.get("output_bytes", 0) > 0 and m["saved_bytes"] > 0 and not os.path.exists(os.path.join(tmp, "poascan.measure-scratch.db")), r.stderr[-300:])
open(os.path.join(tmp, "MAINT_HOLD"), "w").close()
before = os.path.getsize(dbp)
r = run("compact"); check("compact: quick_check ok and counts equal", r.returncode == 0 and '"quick_check": "ok"' in r.stdout, (r.stdout[-300:], r.stderr[-300:]))
r = run("swap"); check("swap: compacted file in place, old copy kept", r.returncode == 0 and os.path.exists(dbp + ".pre-compact") and os.path.getsize(dbp) < before, r.stderr[-300:])
cc = sqlite3.connect(dbp); n = cc.execute("SELECT COUNT(*) FROM t").fetchone()[0]; cc.close(); check("every row kept", n == 10000, n)
r = run("swap"); check("a second swap refuses", r.returncode != 0)
r = run("rollback"); check("rollback puts the old file back", r.returncode == 0 and os.path.getsize(dbp) == before and not os.path.exists(dbp + ".pre-compact"), r.stderr[-300:])
r = run("cleanup"); check("cleanup needs --yes", r.returncode != 0)
if fails: print("FAILED", len(fails)); sys.exit(1)
print("compact runbook ok")
