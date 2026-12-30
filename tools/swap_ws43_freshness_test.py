"""WS43 "keep the WS41 swaps snapshot current under load", behind POASCAN_WS43_SWAPS_FRESHNESS (on only for exact "1")
and effective only when POASCAN_WS41_RESTART_SWAPS is also on.

Drives the ACTUAL read paths through a socketless handler, all local and off-network, proving the WS43 fixes:

  1. HONEST FRESHNESS: with the analytics build busy, and separately with the _cached build lock held, a refresh does
     NOT publish the previous cache entry as a new fresh snapshot: the published snapshot keeps its ORIGINAL version and
     timestamp (source stays unchanged, never re-stamped live with ts=now).
  3. SERVE-TIME last_open_seen OVERLAY: after a book poll bumps last_open_seen (which the WS41 row version excludes, so
     the snapshot stays "fresh"), a served OPEN row shows the current stored value, with NO request-path store rebuild.
  2/4/5. A new open offer the snapshot lacks is detected (item 4): the response is marked stale and the offer appears in
     the served list once the background fallback catches up, even while the enriched rebuild is blocked (store fallback).
  overlay survives: a durable fill and a later cancel are never served open with WS43 on.
  5. FLAG OFF is byte-identical: the overlay is absent (a bumped last_open_seen is NOT shown), and the original refresh
     behaviour (a previous copy re-stamped as fresh) is intact, so off-flag matches origin/main.

VER_GEN is live in prod, so the whole file re-runs once under POASCAN_SWAP_VER_GEN=1 (guarded against recursion), the
pattern tools/swap_ws41_round2_test.py uses, and the required cache/overload flags are on for both passes.

No network, temp database. Run: PYTHONPATH=sdk/python python3 tools/swap_ws43_freshness_test.py"""
import email.message, importlib, json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
# VER_GEN coverage: POASCAN_SWAP_VER_GEN is live in prod, so run the whole file once more under it (the WS41 row version
# and the WS43 honest-freshness build must stay correct when _version() is the generation token). Guard against recursion.
if os.environ.get("POASCAN_SWAP_VER_GEN") in (None, "", "0") and os.environ.get("_WS43_VERGEN") != "1":
    import subprocess
    _r = subprocess.run([sys.executable, os.path.abspath(__file__)],
                        env=dict(os.environ, POASCAN_SWAP_VER_GEN="1", _WS43_VERGEN="1"))
    if _r.returncode != 0:
        print("FAILED: swap_ws43_freshness_test re-run under POASCAN_SWAP_VER_GEN=1"); sys.exit(1)
# The cache + overload flags that are live in prod must all be on for this test (and the VER_GEN re-run above), so the
# fast paths the freshness work rides on (prepage, response-bytes cache, the per-class RC LRU, overload relief) are real.
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws43.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1",
                  POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_SWAP_PREPAGE="1", POASCAN_RESP_BYTES_CACHE="1",
                  POASCAN_SWAP_RC_LRU="1", POASCAN_WS42_OVERLOAD_RELIEF="1")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW
from poascan.swap import store as S
from poascan import analytics as A, agentapi as AG, swapflag as FLAG
A_api = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

# Make the background enriched refresh deterministic: no real thread. Keep the bg build-lock wait short so a held-lock
# subtest returns quickly (prod default is 5 s; the bounded WAIT itself is asserted in the MF3 section).
_kick = {"n": 0}
A_api.ws41_kick_refresh = lambda now=None: _kick.__setitem__("n", _kick["n"] + 1)
A_api._WS43_BG_WAIT_S = 0.3

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FTS = 1_900_000_000
LOS = FTS - 500

def seed(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS + 10_000, created_ts=FTS - 100, status="open", taker=None, fill_txid=None,
               fill_ts=None, ext_ref=None, last_open_seen=LOS, updated=FTS)
    row.update(k)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))), tuple(row.values()))

def bust_ver():
    with A_api._WS41_VER_LOCK:
        A_api._WS41_VER["ts"] = 0.0; A_api._WS41_VER["v"] = None
    with A_api._ver_memo_lock:
        A_api._ver_memo[0] = 0.0; A_api._ver_memo[1] = None

def reset_all():
    try: A_api._rc.clear(); A_api._rc_build.clear()
    except Exception: pass
    SW.ws41_reset()
    bust_ver()

def rate_limit_store_fb():
    with A_api._WS43_STORE_FB_LOCK:
        A_api._WS43_STORE_FB["last"] = time.time()   # keep the store fallback inside its window so it does not republish

def drop_open_memo():
    with A_api._WS43_OPEN_LOCK:
        A_api._WS43_OPEN.update(ts=0.0, los=None, ids=None)

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class TH(SV.H):
    def __init__(self, path):
        self.sent = []; self._t0 = None; self.path = path; self.command = "GET"
        self.client_address = ("172.16.5.2", 1); self.headers = hdrs({"User-Agent": "t", "Host": "poascan.io"})
    def send(self, code, body=b"", ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None
def body_of(h):
    return json.loads(h.sent[-1][1]) if h.sent and h.sent[-1][1] else None
def hdr_of(h):
    return h.sent[-1][2] if h.sent else {}
def row_in(body, oid):
    return next((r for r in (body or []) if r.get("offer_id") == oid), None)

# Deliberately do NOT prime AG.meta(): with the indexer off the cached meta reads as stale, and the pregate merges
# AG.meta_headers() which would inject X-Stale into EVERY response (a test-env artifact), masking the WS43 freshness
# signal. Left None, the pregate uses minimal headers and X-Stale reflects only the real serve-time stale flag.
check("WS43 is on and WS41 is on (the WS43 work only takes effect with WS41 on)", A_api._ws43() and A_api._ws41())

# ===================== item 1: a busy / lock-held refresh never re-stamps a previous copy as fresh =====================
def honest_freshness(label, block):
    """Build a clean enriched snapshot, advance the version, block a real rebuild via `block()` (a context manager), and
    assert the refresh does NOT republish the stale copy as a fresh live snapshot (same ver, same ts, source live)."""
    reset_all(); H.write("DELETE FROM swaps")
    OF = "b1" + "f" * 62
    seed(OF, status="open")
    s0 = A_api.ws41_build_fresh_snapshot()   # a real enriched build (populates _rc for the current version, publishes live)
    check("item1 %s: the clean refresh published a fresh enriched live snapshot" % label,
          s0 is not None and s0.get("enriched") is True and s0.get("source") == "live")
    T0, V0 = s0.get("ts"), s0.get("ver")
    seed("b1" + "e" * 62, status="open")   # a second offer advances the row version, so the _rc copy is now PREVIOUS
    bust_ver()
    rate_limit_store_fb()                   # the store fallback is inside its window, so it cannot republish either
    with block():
        s1 = A_api.ws41_build_fresh_snapshot()
    check("item1 %s: the stale copy was NOT re-stamped as a fresh live snapshot (ver and ts unchanged)" % label,
          s1 is not None and s1.get("ver") == V0 and s1.get("ts") == T0 and s1.get("source") == "live")

import contextlib
@contextlib.contextmanager
def analytics_busy():
    orig = A_api._build
    def busy(path):
        if path == "/api/swaps":
            raise A.Busy("analytics busy, retry shortly")
        return orig(path)
    A_api._build = busy
    try: yield
    finally: A_api._build = orig

@contextlib.contextmanager
def build_lock_held():
    lk = A_api._rc_build.setdefault("/api/swaps", __import__("threading").Lock())
    lk.acquire()
    try: yield
    finally:
        try: lk.release()
        except Exception: pass

honest_freshness("analytics busy", analytics_busy)
honest_freshness("build lock held", build_lock_held)

# ===================== item 3: a book poll's last_open_seen is overlaid on a served open row, no request rebuild =====================
reset_all(); H.write("DELETE FROM swaps")
OF = "b3" + "f" * 62
seed(OF, status="open", last_open_seen=LOS)
s0 = A_api.ws41_build_fresh_snapshot()
r_in = row_in(s0.get("rows"), OF)
check("item3: the fresh snapshot holds the offer open at the built last_open_seen", r_in is not None and r_in.get("last_open_seen") == LOS)
NEWLOS = LOS + 1234
H.write("UPDATE swaps SET last_open_seen=? WHERE offer_id=?", (NEWLOS, OF))   # a routine book poll bumps only last_open_seen
bust_ver()
check("item3: the row-changing version did NOT move (last_open_seen is excluded, so the snapshot stays fresh)",
      A_api._ws41_row_version() == s0.get("ver"))
drop_open_memo()
_rebuilds = {"n": 0}
_orig_store = A_api.ws41_build_store_snapshot
A_api.ws41_build_store_snapshot = lambda now=None: (_rebuilds.__setitem__("n", _rebuilds["n"] + 1), _orig_store(now))[1]
try:
    h = TH("/api/v1/swaps"); h._swap_list_pregate()
    served = row_in(body_of(h), OF)
    check("item3: the served open row shows the CURRENT stored last_open_seen via the serve-time overlay",
          served is not None and served.get("status") == "open" and served.get("last_open_seen") == NEWLOS)
    check("item3: the overlay did NOT rebuild from the store on the request path", _rebuilds["n"] == 0)
    check("item3 (nonblocking): a last_open_seen-only overlay on an otherwise-fresh snapshot stays FRESH, not X-Stale",
          hdr_of(h).get("X-Stale") != "true")
finally:
    A_api.ws41_build_store_snapshot = _orig_store

# ===================== item 4 / 2 / 5: a new open offer the snapshot lacks is flagged stale, then appears from the store =====================
reset_all(); H.write("DELETE FROM swaps")
OF1 = "b4" + "f" * 62
seed(OF1, status="open")
s0 = A_api.ws41_build_fresh_snapshot()
V0 = s0.get("ver")
OF2 = "b4" + "e" * 62
seed(OF2, status="open")                       # a new open offer lands in the local store AFTER the snapshot was built
with A_api._WS41_VER_LOCK:                      # pin the ~1 s row-version cache to the OLD value, so the snapshot still LOOKS current
    A_api._WS41_VER["ts"] = time.time(); A_api._WS41_VER["v"] = V0
with analytics_busy():                          # the enriched rebuild is blocked throughout
    h1 = TH("/api/v1/swaps"); h1._swap_list_pregate()
    b1 = body_of(h1)
    check("item4: while the snapshot still looks current, the missing new offer is NOT yet served",
          row_in(b1, OF2) is None and row_in(b1, OF1) is not None)
    check("item4: the response that lacks the new offer is marked stale", hdr_of(h1).get("X-Stale") == "true")
    # the missing-offer detection dropped the pinned row-version cache, so the next serve recomputes it, invalidates the
    # snapshot and rebuilds from the LOCAL store (the enriched build is still blocked) -> the new offer now appears.
    drop_open_memo()
    h2 = TH("/api/v1/swaps"); h2._swap_list_pregate()
    b2 = body_of(h2)
    check("item2/5: the new store offer appears in the served list while the enriched rebuild is blocked (store fallback)",
          row_in(b2, OF2) is not None and row_in(b2, OF1) is not None)
    check("item2/5: that catch-up copy is served stale", hdr_of(h2).get("X-Stale") == "true")

# ===================== overlay survives: a durable fill and a later cancel are never served open with WS43 on =====================
reset_all(); H.write("DELETE FROM swaps")
OFILL = "b5" + "f" * 62
seed(OFILL, status="open")
A_api.ws41_build_fresh_snapshot()                # the snapshot holds OFILL open
S.record_node_fill(OFILL, "f5" + "a" * 62, TAKER, FTS, None)   # a durable fill lands after the snapshot
hf = TH("/api/v1/swaps"); hf._swap_list_pregate()
check("overlay: a durable fill after the snapshot is served FILLED, never open (WS43 on)",
      (row_in(body_of(hf), OFILL) or {}).get("status") == "filled")
hfo = TH("/api/v1/swaps?status=open"); hfo._swap_list_pregate()
check("overlay: ?status=open excludes the just-filled offer", row_in(body_of(hfo), OFILL) is None)
reset_all(); H.write("DELETE FROM swaps")
OCAN = "b6" + "f" * 62
seed(OCAN, status="open")
A_api.ws41_build_fresh_snapshot()
H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, updated=? WHERE offer_id=?", ("c6" + "a" * 62, FTS, OCAN))
bust_ver()
hc = TH("/api/v1/swaps"); hc._swap_list_pregate()
check("overlay: a later cancel is served CANCELLED, never open (WS43 on)",
      (row_in(body_of(hc), OCAN) or {}).get("status") == "cancelled")

# ===================== MUST-FIX 1: v1_off + an open v1 offer stays fresh (no permanent stale / refresh-kick loop) =====================
reset_all(); H.write("DELETE FROM swaps")
OV1 = "c1" + "f" * 62            # a plain (v1) open offer
seed(OV1, status="open")
_orig_cur = FLAG.current
FLAG.current = lambda *a, **k: {"code": "v1_off"}   # POASwap's launch flag says v1 is off, so _ws41_publish hides open v1 offers
try:
    reset_all()
    s0 = A_api.ws41_build_fresh_snapshot()
    check("MF1: with v1 off the open v1 offer is hidden from the snapshot body",
          row_in(s0.get("rows"), OV1) is None)
    check("MF1: the snapshot recorded the hidden v1 offer id", OV1 in (s0.get("v1_hidden") or frozenset()))
    drop_open_memo()
    k0 = _kick["n"]
    h1 = TH("/api/v1/swaps"); h1._swap_list_pregate()
    h2 = TH("/api/v1/swaps"); h2._swap_list_pregate()
    check("MF1: a hidden open v1 offer is NOT treated as missing, so the response stays fresh (no permanent X-Stale)",
          hdr_of(h1).get("X-Stale") != "true" and hdr_of(h2).get("X-Stale") != "true")
    check("MF1: and it does NOT kick the background refresh on every request (no refresh-kick loop)", _kick["n"] == k0)
finally:
    FLAG.current = _orig_cur

# ===================== MUST-FIX 2: a found current-version copy keeps its ORIGINAL ts; a swap_gen race does not discard a build =====================
reset_all(); H.write("DELETE FROM swaps")
OM2 = "c2" + "f" * 62
seed(OM2, status="open")
A_api._cached("/api/swaps")                          # populate _rc with a current-version enriched copy
OLD = time.time() - 25
with A_api._rc_lock:                                 # backdate that copy so it is current-version but 25 s old
    ts0, ver0, payload0 = A_api._rc["/api/swaps"]
    A_api._rc["/api/swaps"] = (OLD, ver0, payload0)
s = A_api.ws41_build_fresh_snapshot()
check("MF2: a 25 s-old current-version cache copy is published with its ORIGINAL build ts, NOT re-stamped 30 s-fresh",
      s is not None and s.get("enriched") is True and abs((s.get("ts") or 0) - OLD) < 1.0)

reset_all(); H.write("DELETE FROM swaps")
ORC = "c2" + "e" * 62
seed(ORC, status="open")
_orig_build = A_api._build
def _racing_build(path):
    d = _orig_build(path)
    if path == "/api/swaps":
        H.write("UPDATE swaps SET updated=updated+1 WHERE offer_id=?", (ORC,))   # a swap write bumps swap_gen DURING the build
    return d
A_api._build = _racing_build
try:
    bust_ver(); pre_ver = A_api._version()
    s = A_api.ws41_build_fresh_snapshot()
    bust_ver(); post_ver = A_api._version()
    check("MF2: a swap_gen bump DURING the enriched build does not discard the completed build (published live, not store)",
          s is not None and s.get("enriched") is True and s.get("source") == "live" and post_ver != pre_ver)
finally:
    A_api._build = _orig_build

# ===================== MUST-FIX 3: the bg refresh WAITS boundedly on the build lock and runs as background work =====================
import threading as _threading
reset_all(); H.write("DELETE FROM swaps")
OM3 = "c3" + "f" * 62
seed(OM3, status="open")
_bg_calls = {"n": 0}
_orig_bg = getattr(H, "analytics_background", None)
H.analytics_background = lambda: (_bg_calls.__setitem__("n", _bg_calls["n"] + 1), _orig_bg() if _orig_bg else None)[1]
try:
    s = A_api.ws41_build_fresh_snapshot()   # a clean build: it must run and mark the thread background
    check("MF3: a real background build runs and marks the thread background (heavy reads capped to one slot)",
          s is not None and s.get("enriched") is True and _bg_calls["n"] >= 1)
finally:
    if _orig_bg is not None: H.analytics_background = _orig_bg
# bounded WAIT on the build lock: hold it with a previous (stale) _rc copy present, time the rebuild helper
A_api._cached("/api/swaps")                          # a current _rc copy exists
seed("c3" + "e" * 62, status="open"); bust_ver()     # advance the version so the existing copy is now PREVIOUS
lk = A_api._rc_build.setdefault("/api/swaps", _threading.Lock())
lk.acquire()
try:
    t0 = time.time()
    payload, rebuilt, built_ts = A_api._ws43_rebuild_list(0.5)
    dt = time.time() - t0
    check("MF3: with the build lock held, the bg rebuild WAITS the bounded window instead of giving up instantly",
          payload is None and rebuilt is False and 0.45 <= dt < 2.0)
finally:
    lk.release()

# ===================== MF3 (re-review): a SATURATED heavy pool bounds the refresh and falls back to the store =====================
# Both analytics._heavy slots held + a cold heavy read in the build: the bg refresh must raise AnalyticsBusy within the
# budget and fall back to the store copy (never block for the whole hold, never leave the build lock or refresh flag set).
reset_all(); H.write("DELETE FROM swaps")
OSAT = "c4" + "f" * 62
seed(OSAT, status="open")                            # a NEW open offer the store holds
A_api._WS43_BG_WAIT_S = 0.5
_orig_build2 = A_api._build
def _cold_heavy_build(path):
    if path == "/api/swaps":
        # a genuinely COLD analytics heavy read: with both _heavy slots held and the fast budget it raises A.Busy (the
        # lambda body never runs because the slot is never granted), exactly the saturated-pool condition from prod
        A.cached("ws43_satur_probe_%d" % int(time.time() * 1000), ttl=300)(lambda: {"x": 1})()
        return _orig_build2(path)
    return _orig_build2(path)
A_api._build = _cold_heavy_build
_held = 0
while A._heavy.acquire(blocking=False):              # drain every _heavy slot (POASCAN_HEAVY_MAX, default 2)
    _held += 1
try:
    with A_api._WS41_REFRESH_LOCK:
        A_api._WS41_REFRESH["running"] = True        # as ws41_kick_refresh sets it before spawning the one worker
    t0 = time.time()
    A_api._ws41_refresh_worker()                     # run the single background worker synchronously
    dt = time.time() - t0
    snap = SW.ws41_snapshot()
    _bl = A_api._rc_build.get("/api/swaps")
    check("MF3sat: the bg refresh RETURNS within ~budget under a saturated heavy pool (not blocked for the whole hold)",
          dt < 2.0)
    check("MF3sat: it falls back to a STORE snapshot (source store, not a live enriched copy)",
          snap is not None and snap.get("source") == "store" and snap.get("enriched") is False)
    check("MF3sat: the new open offer is visible in the store fallback", row_in(snap.get("rows"), OSAT) is not None)
    check("MF3sat: the build lock is released and the refresh running flag is cleared afterward",
          (_bl is None or not _bl.locked()) and A_api._WS41_REFRESH["running"] is False)
finally:
    for _ in range(_held):
        A._heavy.release()
    A_api._build = _orig_build2
    A_api._WS43_BG_WAIT_S = 0.3

# ===================== item 5 flag off: the overlay is absent and the original refresh behaviour is intact =====================
os.environ["POASCAN_WS43_SWAPS_FRESHNESS"] = "0"
try:
    check("flagoff: _ws43() is off while WS41 stays on", (not A_api._ws43()) and A_api._ws41())
    # (a) the serve-time last_open_seen overlay is gone: a bumped last_open_seen is NOT shown
    reset_all(); H.write("DELETE FROM swaps")
    OFF = "b7" + "f" * 62
    seed(OFF, status="open", last_open_seen=LOS)
    s0 = A_api.ws41_build_fresh_snapshot()
    H.write("UPDATE swaps SET last_open_seen=? WHERE offer_id=?", (LOS + 9999, OFF))
    bust_ver(); drop_open_memo()
    hoff = TH("/api/v1/swaps"); hoff._swap_list_pregate()
    check("flagoff: a bumped last_open_seen is NOT overlaid (byte-identical to origin/main)",
          (row_in(body_of(hoff), OFF) or {}).get("last_open_seen") == LOS)
    # (b) the original refresh behaviour: a blocked build DOES re-stamp the previous copy as a fresh live snapshot
    reset_all(); H.write("DELETE FROM swaps")
    OB = "b8" + "f" * 62
    seed(OB, status="open")
    s0 = A_api.ws41_build_fresh_snapshot()
    T0 = s0.get("ts")
    seed("b8" + "e" * 62, status="open"); bust_ver()
    time.sleep(0.01)
    with build_lock_held():
        s1 = A_api.ws41_build_fresh_snapshot()
    check("flagoff: the original refresh re-stamps the previous copy as fresh (ts reset to now) -- the pre-WS43 behaviour",
          s1 is not None and s1.get("source") == "live" and s1.get("ts") != T0)
finally:
    os.environ["POASCAN_WS43_SWAPS_FRESHNESS"] = "1"

check("WS43 is back on after the flag-off section", A_api._ws43())
check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws43_freshness_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS43 freshness checks passed")
sys.exit(1 if fails else 0)
