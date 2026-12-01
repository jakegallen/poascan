"""1.26.451 performance: the AC1 art listing (read by every Apps tab) never waits on the 5-minute backfill or on a cold
reassembly. A Dec 1 spike dump showed three /apps renders holding heavy slots for 290 to 322 s behind ac1art's global
lock while the backfill reassembled every work. In-process, temp database, no request leaves the box.
Usage: python3 tools/perf451_test.py"""
import os, sys, tempfile, threading, time
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "p.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, ac1art as R
db.init()
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

CIDS = ["aaaa1111", "bbbb2222", "cccc3333"]
calls = []
def slow_assemble(cid, rows=None):
    calls.append(cid); time.sleep(0.4); return dict(ok=False, reason="incomplete")
R.discover_cids = lambda: list(CIDS)
R.assemble = slow_assemble
R.KNOWN.clear() if isinstance(R.KNOWN, dict) else None

R._blob_tried[0] = True   # no stored listing in this temp database path either way
R._bf_running[0] = True   # as at boot: the backfill is running
t = time.time(); first = R.works(); cold = time.time() - t
R._bf_running[0] = False
check(f"1.26.452: a cold read during the boot backfill never assembles on the request thread ({cold*1000:.0f} ms, empty)", cold < 0.05 and first == [])
for _ in range(100):
    if not R._rebuilding[0]: break
    time.sleep(0.05)
first = R.works()
check(f"cold listing builds once in the background ({len(calls)} assemblies)", len(calls) == 3)
blob = db.get_blob(R.LISTING_BLOB)[0]
check("the listing is stored for the next boot", isinstance(blob, list))
R._prev[0] = None; R._listed[0] = None; R._blob_tried[0] = False; db.put_blob(R.LISTING_BLOB, [{"id": "stored"}])
t = time.time(); got = R.works(); dt = time.time() - t
check(f"next boot: the stored listing is served at once ({dt*1000:.0f} ms)", got == [{"id": "stored"}] and dt < 0.05)
for _ in range(100):
    if not R._rebuilding[0]: break
    time.sleep(0.05)
first = R.works()
R._last_full[0] = 0.0   # make the next backfill a full pass
t = time.time(); R.works(); check("warm listing is instant", time.time() - t < 0.05)

bf = threading.Thread(target=R.backfill); bf.start(); time.sleep(0.1)
t = time.time(); got = R.works(); dt = time.time() - t
check(f"during backfill the listing is served at once ({dt*1000:.0f} ms)", dt < 0.05 and got == first)
t = time.time(); w = R.work(CIDS[2]); dt = time.time() - t
check(f"during backfill a cached work is read at once ({dt*1000:.0f} ms)", dt < 0.05 and w.get("id") == CIDS[2])
bf.join()
check("the first backfill reassembled every work once more (full pass)", len(calls) == 6)
R.backfill()
check("the next backfill inside FULL_EVERY_S assembles nothing that is cached", len(calls) == 6)

R.invalidate([CIDS[0]])
t = time.time(); got = R.works(); dt = time.time() - t
check(f"after an ingest invalidation the previous listing is served at once ({dt*1000:.0f} ms) and rebuilt in the background", dt < 0.05 and R.stats["stale_served"] >= 1)
for _ in range(40):
    if not R._rebuilding[0]: break
    time.sleep(0.05)
check("the background rebuild reassembled only the invalidated work", len(calls) == 7 and R._listed[0] is not None)
th = [threading.Thread(target=lambda: R.invalidate() or R.works()) for _ in range(5)]
[x.start() for x in th]; [x.join() for x in th]
for _ in range(80):
    if not R._rebuilding[0]: break
    time.sleep(0.05)
check(f"five concurrent stale reads start one rebuild, not five ({len(calls) - 7} assemblies)", len(calls) - 7 <= 2 * len(CIDS))

n0 = len(calls); R.invalidate(); R.works(); time.sleep(0.1); R.invalidate()   # a new memo lands while the rebuild runs
for _ in range(100):
    if not R._rebuilding[0]: break
    time.sleep(0.05)
check(f"an invalidate during a background rebuild gets one more pass, then a current listing ({len(calls) - n0} assemblies)",
      R._listed[0] is not None and len(calls) - n0 == len(CIDS) + 1 and all(c in R._cache for c in CIDS))

print("PASS" if not fails else f"FAIL {len(fails)}: {fails}")
sys.exit(1 if fails else 0)
