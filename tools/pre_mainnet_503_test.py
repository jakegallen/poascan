"""WS34 Addendum 1 C2, C4 and C5 (Round 13 intermittent 503s) at the HTTP layer of poascan/server.py, behind
POASCAN_PRE_MAINNET_HARDENING. No network; a temp database and a network-free TH handler (models
tools/swap_v2_round10_headers_test.py).

Tests (spec jakegallen/poascan#323 addendum 1):
  17 (C2) pool full, a swap last-good copy 900 s old: _swap_stale serves 200 X-Stale no-store (flag on), where flag off
     (Round 10) refuses a copy older than 600 s; no copy at all still 503s.
  19 (C4) /api/health body carries reason and process_ok under the flag; _health_budgeted serves the last-good body with
     X-Stale when the build blocks past the budget, and keeps 503 when ok is false.
  20 (C5) in the health-reserve mode, /api/health and /api/v1/health are let through (flag on); other paths still 503;
     flag off, /api/health 503s at the reserve guard.
  22 flag off: the above are byte-identical to 405cd558.
Run: python3 tools/pre_mainnet_503_test.py"""
import email.message, json, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "p503.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES", "POASCAN_SWAP_V2_ROUND10_FIXES",
          "POASCAN_SWAP_V2_ROUND11_FIXES", "POASCAN_SWAP_V2_ROUND12_FIXES", "POASCAN_PRE_MAINNET_HARDENING"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db
db.init()
from poascan import server as SRV
from poascan import agentapi as AG

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

class TH(SRV.H):
    def __init__(self, path, headers=None):
        self.sent = []; self.path = path; self.command = "GET"; self.headers = _hdrs(headers or {"User-Agent": "p503"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

def _rounds_on():
    os.environ["POASCAN_SWAP_V2"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
def _harden(on):
    if on: os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
    else: os.environ.pop("POASCAN_PRE_MAINNET_HARDENING", None)

NEW = "9" * 64
ROWS = [{"offer_id": NEW, "status": "open", "poa": 10}, {"offer_id": "2" * 64, "status": "open", "poa": 5}]

# ============================================================ test 17 (C2): 900 s copy served under the flag ==========
_rounds_on()
def _put_aged(age):
    SRV._SWAP_LASTGOOD.clear()
    SRV._swap_lastgood_put("/api/swaps", json.dumps([dict(r) for r in ROWS]))
    with SRV._SWAP_LASTGOOD_LOCK:
        body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
        SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - age)

_harden(False)
_put_aged(900)
h = TH("/api/v1/swaps")
check("17 flag off: a 900 s copy is NOT served (Round 10 600 s bound), 503", h._swap_stale() is False and not h.sent)

_harden(True)
_put_aged(900)
h = TH("/api/v1/swaps")
ok = h._swap_stale()
sent = h.sent[0] if h.sent else (None, None, {})
check("17 flag on: a 900 s copy is served 200 (any-age last-good)", ok is True and sent[0] == 200)
check("17 flag on: served X-Stale true, no-store, last-good",
      sent[2].get("X-Stale") == "true" and sent[2].get("Cache-Control") == "no-store" and sent[2].get("X-POAScan-Copy") == "last-good")
SRV._SWAP_LASTGOOD.clear()
h = TH("/api/v1/swaps")
check("17 flag on: no copy at all still 503s (_swap_stale False)", h._swap_stale() is False and not h.sent)

# ============================================================ test 20 (C5): health reserve lets /api/health through ===
SRV._HEALTH_ONLY.on = True
try:
    _harden(False)
    h = TH("/api/health")
    check("20 flag off: /api/health 503s at the reserve guard", h._health_reserve_guard() is True and h.sent and h.sent[0][0] == 503)
    _harden(True)
    h = TH("/api/health")
    check("20 flag on: /api/health is let through the reserve guard (not sent here)", h._health_reserve_guard() is False and not h.sent)
    h = TH("/api/v1/health")
    check("20 flag on: /api/v1/health is let through too", h._health_reserve_guard() is False and not h.sent)
    h = TH("/healthz")
    check("20 flag on: /healthz still answered 200 at the reserve", h._health_reserve_guard() is True and h.sent and h.sent[0][0] == 200)
    h = TH("/api/v1/txs")
    check("20 flag on: another path still 503s at the reserve", h._health_reserve_guard() is True and h.sent and h.sent[0][0] == 503)
finally:
    SRV._HEALTH_ONLY.on = False

# ============================================================ test 19 (C4): health reason / process_ok + budget ========
_harden(True)
data, _ = SRV.api("/api/health", {})
check("19 flag on: /api/health body has process_ok true", data.get("process_ok") is True)
check("19 flag on: /api/health body has a reason field (null when ok, a string when not)",
      ("reason" in data) and (data.get("reason") is None or isinstance(data.get("reason"), str)))
if not data.get("ok"):
    check("19 flag on: not ok -> reason is a known string", data.get("reason") in ("chain_stale", "core_route", "degraded"))
else:
    check("19 flag on: ok -> reason null", data.get("reason") is None)

_harden(False)
data_off, _ = SRV.api("/api/health", {})
check("22 flag off: /api/health body has no process_ok / reason (byte-identical)",
      "process_ok" not in data_off and "reason" not in data_off)

# budget fallback: prime a last-good body with a generous budget so the build completes and caches, then make the build
# block past a tiny budget -> last-good + X-Stale. Single-flight: one build at a time across concurrent polls.
_harden(True)
SRV._HEALTH_LAST["body"] = None; SRV._HEALTH_INFLIGHT["ev"] = None
SRV._HEALTH_BUDGET_S = 5.0
h = TH("/api/v1/health")
h._health_budgeted("/api/health", {})
check("19 flag on: a fresh budgeted build answers (200 or 503) and caches last-good",
      h.sent and h.sent[0][0] in (200, 503) and SRV._HEALTH_LAST.get("body") is not None)
_orig_meta = AG.meta
try:
    SRV._HEALTH_BUDGET_S = 0.2
    AG.meta = lambda *a, **k: (time.sleep(1.0) or {})   # block past the 0.2 s budget
    h = TH("/api/v1/health")
    h._health_budgeted("/api/health", {})
    sent = h.sent[0] if h.sent else (None, None, {})
    check("19 flag on: build over budget -> last-good body served with X-Stale true", sent[2].get("X-Stale") == "true")
    check("19 flag on: the stale served body still carries process_ok true", json.loads(sent[1]).get("process_ok") is True)
    # single-flight: a second concurrent poll while the first build is still in flight does NOT spawn a second build
    check("19 flag on: a build is in flight (single-flight owner holds the event)", SRV._HEALTH_INFLIGHT["ev"] is not None)
    before_ev = SRV._HEALTH_INFLIGHT["ev"]
    h2 = TH("/api/v1/health")
    h2._health_budgeted("/api/health", {})
    check("19 flag on: a concurrent poll shares the in-flight build (same event, no new owner)",
          SRV._HEALTH_INFLIGHT["ev"] is before_ev and h2.sent and h2.sent[0][2].get("X-Stale") == "true")
finally:
    AG.meta = _orig_meta
# let the in-flight build finish so it does not leave the event set for later tests
time.sleep(1.2)
SRV._HEALTH_INFLIGHT["ev"] = None

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
