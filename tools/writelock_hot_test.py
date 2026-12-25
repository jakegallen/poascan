"""Write-lock hotfix: /address, /api/swaps and /tx stay responsive while the SQLite write lock is held.
Request threads must not run history._build, and read-path telemetry writes (_probe, link_seal) must not wait.
Usage: python3 tools/writelock_hot_test.py (temp db, in-process, no network)."""
import json, os, sys, tempfile, threading, time, urllib.error, urllib.request
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "w.db")
os.environ["POASCAN_INDEXER"] = "0"
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_HEAVY_WAIT"] = "2.0"
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from poascan import db, analytics as A, closestore as CS, segments as S, history as HI, indexer as I, fastindex as FX
import poascan.server as SV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

db.init()
A.params = lambda: {}
T0 = int(time.time()) - 21600 * 4
G = "poa1" + "G" * 40
ANS = "a" * 64
SEAL = "b" * 64
TX = "c" * 64

def close(n):
    p = {ANS: {"kind": "short", "panel": [G], "since": 0, "grades": [{"grader": G, "ts": T0 + n}]}}
    st = [{"answer": ANS, "passed": True, "jury": [{"grader": G}]}] if n else []
    return {"epoch": n, "ts": T0 + 21600 * n, "pool": "10", "basis": {"pending": p, "settled": st}, "rewards": {G: "1"}}

kind = S.blob_kind(); seg = str(S.CURRENT)
CS.append_records(kind, [close(n) for n in range(3)])
A._cache.clear(); A._epochs.clear()
HI.grading_index()   # off the request path: builds gx_rec so later request reads have stored rows
check("seed build stored gx rows", db.q1("SELECT 1 AS x FROM gx_rec WHERE seg=? LIMIT 1", (seg,)) is not None)

# Force a cache miss and a fingerprint mismatch so a request would previously have run _build under the write lock.
HI._gx["keys"].clear(); HI._gx.update(key=None, v=None)
db.write("UPDATE close_rows SET sig='changed' WHERE kind=? AND pos=1", (kind,)); CS._ver[kind] += 1; CS._lru.clear()
A._epochs.clear(); A._cache.clear()

held = threading.Event(); release = threading.Event()
def hold():
    db._wlock.acquire(); held.set(); release.wait(20); db._wlock.release()
threading.Thread(target=hold, daemon=True).start()
check("test holds the SQLite write lock", held.wait(2))

I.CLIENT.ip = "127.0.0.1"
t0 = time.time(); ix = HI.grading_index(); dt = time.time() - t0
check("request grading_index returns while the write lock is held (%.0f ms)" % (dt * 1000), dt < 0.5 and ix is not None)
t0 = time.time(); HI.assignments(G, None, 1); dt = time.time() - t0
check("request assignments returns while the write lock is held (%.0f ms)" % (dt * 1000), dt < 1.0)

t0 = time.time(); I._probe("/api/swaps", True, time.time(), "200"); dt = time.time() - t0
check("_probe does not wait on the write lock (%.0f ms)" % (dt * 1000), dt < 0.3)

FX.init()
d = {"id": SEAL, "type": "grade-sealed", "ts": T0, "body": {"assignment": ANS, "ts": T0}}
t0 = time.time(); ok = FX.link_seal(d); dt = time.time() - t0
check("link_seal does not wait on the write lock (%.0f ms)" % (dt * 1000), ok is True and dt < 0.3)

release.set(); time.sleep(0.05)
I.CLIENT.ip = None
now = int(time.time())
db.write("INSERT INTO txs(id, type, from_addr, epoch, ts, atts, k, final, first_seen, last_seen, source, segment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
         (TX, "transfer", G, None, now, 5, 5, 1, now, now, "test", S.CURRENT))
db.write("INSERT OR REPLACE INTO tx_detail VALUES(?,?,?,?)",
         (TX, json.dumps({"id": TX, "type": "transfer", "from_addr": G, "ts": now, "final": True, "atts": 5,
                          "body": {"type": "transfer", "from": G, "ts": now}}), now, 1))

held2 = threading.Event(); release2 = threading.Event()
def hold2():
    db._wlock.acquire(); held2.set(); release2.wait(20); db._wlock.release()
threading.Thread(target=hold2, daemon=True).start()
check("test holds the write lock for HTTP", held2.wait(2))

srv = SV.Server(("127.0.0.1", 0), SV.H); base = "http://127.0.0.1:%d" % srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
HUMAN = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

def get(path):
    rq = urllib.request.Request(base + path, headers={"User-Agent": HUMAN})
    t0 = time.time()
    try:
        r = urllib.request.urlopen(rq, timeout=3); return r.status, r.read(), time.time() - t0
    except urllib.error.HTTPError as e:
        return e.code, e.read(), time.time() - t0
    except Exception as e:
        return None, str(e).encode(), time.time() - t0

for path in ("/api/swaps", "/api/health"):
    c, body, dt = get(path)
    check("%s answers while the write lock is held (%s, %.0f ms)" % (path, c, dt * 1000), c in (200, 503) and dt < 2.0)

c, body, dt = get("/tx/" + TX)
check("/tx/<id> answers while the write lock is held (%s, %.0f ms)" % (c, dt * 1000), c == 200 and dt < 2.0)

c, body, dt = get("/address/" + G)
check("/address/<addr> answers while the write lock is held (%s, %.0f ms)" % (c, dt * 1000), c == 200 and dt < 2.5)

release2.set()
print("FAILED: " + "; ".join(fails) if fails else "all ok"); sys.exit(1 if fails else 0)
