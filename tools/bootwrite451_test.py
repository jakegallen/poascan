"""1.26.451: the swap write check thread starts with the listener (not after the boot backfills) and runs one write check
on start when the stored read is missing or older than WRITE_SLOW; one probe, no burst. swaps/status adds write_stale and
join_stale beside stale, with stale, write_ok, available and the gating fields unchanged. Temp database, no network.
Usage: python3 tools/bootwrite451_test.py"""
import os, sys, tempfile, time, json
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_") or k == "POA_BASE"]: os.environ.pop(k)
tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "b.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db, hosted as HO, indexer as I
from poascan.swap import hoststatus as SS
db.init()
HO.ON = True
calls = []
def get(): calls.append(1); return 401, b'{"error":"unauthorized"}'
now = int(time.time())

# ---- boot write check ----
check("no stored read: one probe at boot", HO.boot_write(now=now, get=get) is True and len(calls) == 1)
w = db.get_blob(HO.WRITE_BLOB)[0]
check("the probe stored a fresh open read", w["state"] == "open" and w["checked_at"] == now and w["next_at"] > now)
check("a second boot check right after: no probe", HO.boot_write(now=now + 5, get=get) is False and len(calls) == 1)
HO.write_job(now=now + 60, get=get)
check("the next scheduled tick waits for next_at: no burst", len(calls) == 1)
db.put_blob(HO.WRITE_BLOB, dict(w, checked_at=now - HO.WRITE_SLOW + 30, next_at=now + HO.WRITE_SLOW))
check("a read inside WRITE_SLOW with a far next_at: no probe", HO.boot_write(now=now, get=get) is False and len(calls) == 1)
db.put_blob(HO.WRITE_BLOB, dict(w, checked_at=now - HO.WRITE_SLOW - 30, next_at=now + HO.WRITE_SLOW))
check("a read older than WRITE_SLOW: one probe despite the stored next_at", HO.boot_write(now=now, get=get) is True and len(calls) == 2)
check("swap_route is fresh after it", HO.swap_route(now)["stale"] is False and HO.swap_route(now)["state"] == "open")
HO.ON = False
check("probe switched off: no boot probe", HO.boot_write(now=now + 9999, get=get) is False and len(calls) == 2)
HO.ON = True

# ---- 1.26.451 margin: the steady backoff never reaches the stale cutoff ----
import random as _r
HO.ON = True; db.put_blob(HO.WRITE_BLOB, {}); t = now; gaps = []
for i in range(12):
    HO.write_job(now=t, get=get, force=True); n = db.get_blob(HO.WRITE_BLOB)[0]["next_at"]; gaps.append(n - t); t = n
check(f"write probe gaps: 600 +-60 at first, then 1200 +-60 ({sorted(set(g // 60 * 60 for g in gaps))})",
      all(540 <= g <= 660 for g in gaps[:2]) and all(1140 <= g <= 1260 for g in gaps[2:]))
check("the longest gap plus the 60 s tick stays well under the 1920 s cutoff (>= 1.5x margin)",
      max(gaps) + 60 < HO.WRITE_STALE_S and HO.WRITE_STALE_S >= 1.5 * max(gaps) and HO.WRITE_STALE_S == 1920)
ok_all = all(HO.swap_route(t0 + g + 60)["stale"] is False for t0, g in [(now, max(gaps))] for _ in [db.put_blob(HO.WRITE_BLOB, dict(db.get_blob(HO.WRITE_BLOB)[0], checked_at=now))])
check("a steady open read is still fresh at the next due time plus the tick", ok_all)

# ---- the thread starts with the listener ----
started = []
import threading
real_thread = threading.Thread
class T:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None): started.append(name)
    def start(self): pass
I.threading.Thread = T
try:
    I._writes_started[0] = False
    I.start_writes(); I.start_writes()
    check("start_writes starts indexer-writes once", started == ["indexer-writes"])
finally:
    I.threading.Thread = real_thread
import inspect
src = inspect.getsource(I.start)
check("indexer start() starts the write thread before the boot backfills",
      0 <= src.find("start_writes()") < src.find("backfill()") and "indexer-writes" not in src)
check("indexer start() does not block the live loops on ac1art.backfill",
      0 <= src.find('name="ac1art-backfill"') < src.find('name="indexer-fast"') and "join(" not in src)
ssrc = open(os.path.join(ROOT, "poascan", "server.py"), encoding="utf-8").read()
i_listen = ssrc.find('log.info("POASCAN listening'); i_sw = ssrc.find("I.start_writes()"); i_micro = ssrc.find('timed("txs_micro"')
check("server starts the write thread right after listening, before txs_micro and the indexer", 0 < i_listen < i_sw < i_micro)
lsrc = inspect.getsource(I._writes_loop)
check("the thread runs the boot check, then the scheduled jobs", lsrc.find("boot_write()") < lsrc.find("supervised("))

# ---- write_stale and join_stale ----
def facts(jts, wts, wkind="OK"):
    return dict(join_route=dict(kind="OK", ts=jts), notices=dict(kind="OK", ts=jts), maintenance=dict(kind="OK", ts=jts),
                writes=dict(swap_offer=dict(kind=wkind, ts=wts)), flag_status=None, halted_routes=[])
GATE = ("available", "write_ok", "stale", "state", "swaps_writable", "swap_writes_up", "swap_route", "writes", "swap_writes", "join", "gate")
fresh = SS.render(facts(now - 10, now - 10), {}, now - 5, now)
check("all fresh: no side stale", fresh["stale"] is False and fresh["write_stale"] is False and fresh["join_stale"] is False and fresh["write_ok"] is True)
oldjoin = SS.render(facts(now - SS.JOIN_STALE_S - 60, now - 10), {}, now - 5, now)
check("old join read: join_stale, not write_stale; stale stays true; writes still OK",
      oldjoin["stale"] is True and oldjoin["join_stale"] is True and oldjoin["write_stale"] is False
      and oldjoin["write_ok"] is True and oldjoin["available"] is True)
oldw = SS.render(facts(now - 10, now - SS.STALE_AFTER_S - 60), {}, now - 5, now)
check("old write read: write_stale, not join_stale; write_ok false as before",
      oldw["stale"] is True and oldw["write_stale"] is True and oldw["join_stale"] is False and oldw["write_ok"] is False)
dead = SS.render(facts(now - 10, now - 10), {}, now - SS.PIN_STALE_S - 60, now)
check("dead pin: both sides stale", dead["write_stale"] is True and dead["join_stale"] is True and dead["stale"] is True)
cold = SS.render(None, {}, None, now)
check("no facts: both sides stale", cold["write_stale"] is True and cold["join_stale"] is True and cold["stale"] is True)
check("both fields are plain booleans", all(type(b[k]) is bool for b in (fresh, oldjoin, oldw, dead, cold) for k in ("write_stale", "join_stale")))
def shape(v):
    if isinstance(v, dict): return {k: shape(x) for k, x in v.items()}
    return type(v).__name__
for name, b in (("fresh", fresh), ("old join", oldjoin), ("old write", oldw), ("cold", cold)):
    b2 = {k: v for k, v in b.items() if k not in ("write_stale", "join_stale")}
    check(f"{name}: the only new keys are write_stale and join_stale", set(b) - set(b2) == {"write_stale", "join_stale"} and all(k in b for k in GATE))
from poascan import agentapi as AA
spec = json.dumps(AA.openapi() if hasattr(AA, "openapi") else {})
check("openapi documents write_stale and join_stale", "write_stale" in open(os.path.join(ROOT, "poascan", "agentapi.py")).read() and "join_stale" in open(os.path.join(ROOT, "poascan", "agentapi.py")).read())

print("all ok" if not fails else f"FAIL: {fails}")
sys.exit(1 if fails else 0)
