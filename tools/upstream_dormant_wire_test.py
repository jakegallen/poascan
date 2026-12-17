"""WS5 dormant mode wiring (dormant.py wired into indexer.py and analytics.py, flag POASCAN_UPSTREAM_DORMANT): a temp
database, no network. The pure decision helpers have their own test (tools/upstream_dormant_test.py); this one checks the
three wire points. While dormant and not yet due for a probe, indexer.fetch raises Busy("dormant") at once with no upstream
call (no worker thread held); when a probe is due it falls through to the real read; the /api/txs read timeout drops to 20 s
while dormant; analytics.health() carries the additive dormant and dormant_since for a dead endpoint; and with the flag off
every one of these is byte-identical to today. Usage: python3 tools/upstream_dormant_wire_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"   # minepoa.com unreachable: a read we did not expect fails, never hangs on the net
os.environ["POASCAN_UPSTREAM_DORMANT"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from poascan import db, indexer as I, analytics as A, dormant as D

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

db.init()
NOW = int(time.time())
DAY = 86400

def set_ep(ep, last_ok=None, last_err=None, nfails=0, next_at=0):
    db.write("DELETE FROM fetch_log WHERE endpoint=?", (ep,))
    db.write("INSERT INTO fetch_log(endpoint,last_ok,last_err,fails,next_at,err) VALUES(?,?,?,?,?,NULL)",
             (ep, last_ok, last_err, nfails, next_at))

def flag(on): os.environ["POASCAN_UPSTREAM_DORMANT"] = "1" if on else "0"

# ---- the fetch gate: dormant + not due -> Busy("dormant") at once, no upstream call ----
_real_call = I._UP.call
I._UP.call = lambda *a, **k: "REACHED"   # stands in for the real network path: proves the gate let the read through
try:
    # dormant, last try 5 s ago: a probe is not due, so the gate must short-circuit before _UP.call
    set_ep("/api/txs", last_ok=int(time.time()) - 2 * DAY, last_err=int(time.time()) - 5, nfails=60)
    t0 = time.time()
    try:
        I.fetch("/api/txs", cond=True); check("dormant + not due raises instead of reading", False)
    except I.Busy as e:
        check("dormant + not due raises Busy", True)
        check("the Busy says dormant", str(e) == "dormant")
    check("gate returned at once, no thread held", time.time() - t0 < 1.0)

    # dormant, last try well over the probe window: a probe is due, so the read goes through to the network path
    set_ep("/api/txs", last_ok=int(time.time()) - 2 * DAY, last_err=int(time.time()) - 2 * 3600, nfails=60)
    check("dormant + probe due falls through to the read", I.fetch("/api/txs", cond=True) == "REACHED")

    # healthy endpoint (few fails): never gated
    set_ep("/api/txs", last_ok=int(time.time()) - 5, last_err=None, nfails=0)
    check("healthy endpoint is never gated", I.fetch("/api/txs", cond=True) == "REACHED")

    # flag off: the gate is skipped even for a dead row
    flag(False)
    set_ep("/api/txs", last_ok=int(time.time()) - 2 * DAY, last_err=int(time.time()) - 5, nfails=60)
    check("flag off: no gate, the read goes through", I.fetch("/api/txs", cond=True) == "REACHED")
    flag(True)
finally:
    I._UP.call = _real_call

# ---- /api/txs read timeout drops to 20 s while dormant ----
seen = {}
_real_fetch = I.fetch
I.fetch = lambda path, timeout=60, **kw: (seen.__setitem__("t", timeout), I.NOT_MODIFIED)[1]
try:
    set_ep("/api/txs", last_ok=int(time.time()) - 2 * DAY, last_err=int(time.time()) - 5, nfails=60)
    I._txs_read("fallback"); check("dormant /api/txs read uses the 20 s timeout", seen.get("t") == 20)
    set_ep("/api/txs", last_ok=int(time.time()) - 5, last_err=None, nfails=0)
    I._txs_read("fallback"); check("healthy /api/txs read keeps the 60 s timeout", seen.get("t") == 60)
    flag(False)
    set_ep("/api/txs", last_ok=int(time.time()) - 2 * DAY, last_err=int(time.time()) - 5, nfails=60)
    I._txs_read("fallback"); check("flag off: /api/txs keeps the 60 s timeout", seen.get("t") == 60)
    flag(True)
finally:
    I.fetch = _real_fetch

# ---- /api/health endpoints[] additive dormant / dormant_since ----
set_ep("/api/txs", last_ok=NOW - 2 * DAY, last_err=NOW - 5, nfails=60)
set_ep("/api/status", last_ok=NOW - 10, last_err=None, nfails=0)
eps = {r["endpoint"]: r for r in A.health()["endpoints"]}
check("health marks the dead endpoint dormant", eps["/api/txs"].get("dormant") is True)
check("health carries dormant_since (last_ok + DORMANT_S)", eps["/api/txs"].get("dormant_since") == (NOW - 2 * DAY) + D.DORMANT_S)
check("health adds no dormant key to a healthy endpoint", "dormant" not in eps["/api/status"])

# ---- flag off: health is byte-identical (no dormant fields anywhere) ----
flag(False)
try:
    check("flag off: no dormant key on any health row", all("dormant" not in r and "dormant_since" not in r for r in A.health()["endpoints"]))
finally:
    flag(True)

print(("FAILED: " + ", ".join(fails)) if fails else "all passed")
sys.exit(1 if fails else 0)
