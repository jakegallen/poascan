"""WS45 "move the v2 reservation checks OUT of the swaps rebuild", behind POASCAN_WS45_RESERVATION_CHECKS (on only for
exact "1") and effective only when POASCAN_WS41_RESTART_SWAPS, POASCAN_WS43_SWAPS_FRESHNESS and POASCAN_WS44_ENRICHED_REBUILD
are also on.

Drives the ACTUAL read paths all local and off-network, proving the five WS45 fixes:

  1. DECOUPLED REBUILD: enrich() under WS45 does NO upstream reservation fetch, so a 5 s-sleeping / raising swap_v2_intents
     never blocks the build; _ws43_rebuild_list completes well under 1500 ms, built_fresh advances, X-Stale:false serves,
     and the WS44 double-pass budget guard honours an exhausted budget even on a first read.
  2. BOUNDED REFRESHER: the token bucket caps the global RPM, the warm set is non-dust-first largest-first, a failing
     offer (tracked by last ATTEMPT) does not monopolise the rotation, demand gating idles after 120 s, and the real
     fixed thread pool is bounded (<= RESV_WORKERS inflight, exactly RESV_WORKERS + 1 threads) and stops cleanly.
  3. STRICT FAIL-CLOSED OVERLAY: a free intent read at t0 serves takeable:true at t0+19 s and FLIPS to
     takeable:false / reservation_stale:true at t0+20.1 s with NO rebuild, on a fresh snapshot (not forced stale) and
     through a conditional If-None-Match request; a held intent surfaces reservation_state / reserved_until /
     reservation_take_path and clears cleanly when it frees.
  4. BOOT AnalyticsBusy: epoch_close_index() raising AnalyticsBusy propagates to _ws43_rebuild_list's except abusy
     (records analytics_busy, store fallback) instead of the per-row heavy epoch_of_ts.
  5. LIVE DIAGNOSTICS + FLAG OFF: GET /api/v1/swaps/diagnostics is slot-exempt, no-store, live-advancing swap_ws44 /
     swap_ws45 counters even with the heavy pool saturated; the per-read deadline is passed to the host and a 429 /
     three consecutive timeouts engage the backoff brake; flag off is byte-identical (route 404s, no ws45 threads,
     enrich reads reservation inline).

No network, temp database. Run: PYTHONPATH=sdk/python python3 tools/swap_ws45_reservation_test.py"""
import email.message, importlib, os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
# All the cache + overload flags that are live in prod, plus the WS41/WS43/WS44/WS45 chain, so the fast paths WS45 rides
# on are real. The reservation timeout floor is 0.5 s; the demand window is left at the 120 s default.
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws45.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1",
                  POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_WS44_ENRICHED_REBUILD="1",
                  POASCAN_WS45_RESERVATION_CHECKS="1", POASCAN_SWAP_PREPAGE="1", POASCAN_RESP_BYTES_CACHE="1",
                  POASCAN_SWAP_RC_LRU="1", POASCAN_WS42_OVERLOAD_RELIEF="1", POASCAN_WS44_PAGE_WAIT_S="0.5")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
import poascan.swap.host_poascan as HP
from poascan import swap as SW
from poascan.swap import store as S
from poascan import analytics as A, agentapi as AG, swapv2 as SV2
A_api = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

# Deterministic background WS41 refresh: no real thread; synchronous builds are called directly.
_kick = {"n": 0}
A_api.ws41_kick_refresh = lambda now=None: _kick.__setitem__("n", _kick["n"] + 1)
A_api._WS43_BG_WAIT_S = 0.5
# Keep the dedicated WS45 refresher thread pool OUT of the deterministic logic tests; the real start is restored only for
# the one bounded-thread integration check below.
_REAL_START = A_api._ws45_resv_start
A_api._ws45_resv_start = lambda: None

MAKER = "poa1" + "m" * 38
MADDR = "0x" + "a" * 40
A.epochs_raw = lambda: [{"epoch": 1, "ts": 1000}, {"epoch": 2, "ts": 2000}, {"epoch": 3, "ts": 3000}]
A.epoch_rows_all = lambda: [dict(close_ts=c["ts"], epoch=c["epoch"], g=c["epoch"], segment=1) for c in A.epochs_raw()]
A.epoch_rows = lambda: [dict(close_ts=c["ts"], epoch=c["epoch"]) for c in A.epochs_raw()]
db.put_blob("status", {"epochs_closed": 3, "as_of": "2099-01-01T00:00:00Z"})
db.put_blob("chains", {MAKER: {"ethereum": {"verified": True, "addr": MADDR}}})
# No real minepoa: the explorer/node settlement reads are no-ops.
H.swap_node_offer = lambda oid: None
H.swap_explorer_tx = lambda txid: None
# Count the per-row heavy epoch hook so the AnalyticsBusy test can prove the build never falls back to it.
_ep = {"n": 0}
_orig_epoch_of_ts = H.epoch_of_ts
def _counting_epoch_of_ts(ts):
    _ep["n"] += 1
    return _orig_epoch_of_ts(ts)
H.epoch_of_ts = _counting_epoch_of_ts
# Every offer reads as an open v2 offer (so the reservation paths are exercised); the reservation fields stay the REAL
# pure helper so takeable / held accuracy is genuine.
H.swap_v2_version = lambda body: (2, "attested")

def hx(p2, i): return (p2 + "%062x" % i)[:64]

def seed(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=1_900_010_000, created_ts=1_000_000, status="open", taker=None, fill_txid=None,
               fill_ts=None, ext_ref=None, cancel_txid=None, cancel_ts=None, fee_bp=100, memo=None,
               last_open_seen=1_900_000_000, updated=1_900_000_000)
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
    with HP._V2_INTENTS_LOCK:
        HP._V2_INTENTS.clear()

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
    import json as _j
    return _j.loads(h.sent[-1][1]) if h.sent and h.sent[-1][1] else None
def hdr_of(h):
    return h.sent[-1][2] if h.sent else {}
def code_of(h):
    return h.sent[-1][0] if h.sent else None
def row_in(body, oid):
    return next((r for r in (body or []) if r.get("offer_id") == oid), None)

check("WS45 is on and so are WS44, WS43, WS41 (WS45 only takes effect with all)",
      A_api._ws45() and A_api._ws44() and A_api._ws43() and A_api._ws41())
check("server _ws45_srv() mirrors _ws45()", SV._ws45_srv())

# ===================== item 1: a 5 s-sleeping / raising swap_v2_intents NEVER blocks the enriched rebuild =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
for i in range(25):
    seed(hx("aa", i + 1), status="open")
_intents = {"n": 0}
def _slow_intents(oid, timeout=None):
    _intents["n"] += 1
    time.sleep(5.0)   # if the build ever fetched reservation, this would stall it for 5 s per offer
    return []
H.swap_v2_intents = _slow_intents
H.swap_v2_reservation_fields = lambda intents, chain, exp, now: {"takeable": True}
try:
    t0 = time.time(); snap = A_api.ws41_build_fresh_snapshot(); dt = time.time() - t0
finally:
    H.swap_v2_intents = lambda oid, timeout=None: []
check("item1: the enriched build completed well under 1500 ms despite a 5 s-sleeping swap_v2_intents", dt < 1.5)
check("item1: the build made ZERO upstream reservation reads (reservation is decoupled from the rebuild)", _intents["n"] == 0)
check("item1: it published a FRESH enriched live snapshot", snap is not None and snap.get("enriched") is True and snap.get("source") == "live")
check("item1: ws44 counters recorded a built_fresh", A_api.ws44_stats().get("built_fresh") >= 1)
h = TH("/api/v1/swaps"); h._swap_list_pregate()
check("item1: the list serves X-Stale false (a fresh enriched snapshot, not a store copy)", hdr_of(h).get("X-Stale") != "true")
_r = row_in(body_of(h), hx("aa", 1))
check("item1: an open v2 row with no cached intents fails closed (takeable false, reservation_stale true)",
      _r is not None and _r.get("takeable") is False and _r.get("reservation_stale") is True)

# ===================== item 1: the WS44 double-pass budget guard honours an exhausted budget on a first read (WS45 on) =====
# Directly: with the budget already elapsed, a fresh _apply_v2_reservation pass must start NO read when read == 0.
_seen = {"n": 0}
H.swap_v2_intents = lambda oid, timeout=None: _seen.__setitem__("n", _seen["n"] + 1) or []
A_api._WS44_UP.deadline = time.monotonic() - 1.0   # the shared build upstream budget already elapsed
A_api._WS44_UP.spent = 0.0
try:
    rows = [dict(offer_id=hx("bb", 1), version=2, status="open", chain="ethereum", expires_ts=1_900_010_000, poa=1000.0)]
    A_api._apply_v2_reservation(rows)
finally:
    A_api._WS44_UP.deadline = None
check("item1: with WS45 on, an exhausted build budget starts NO read even on the first row of a pass", _seen["n"] == 0)
H.swap_v2_intents = lambda oid, timeout=None: []

# ===================== item 3: STRICT fail-closed serve-time TTL (unit: _ws45_resv_decide) =====================
H.swap_v2_reservation_fields = SV2.reservation_fields   # the REAL pure field math
OID = hx("cc", 1)
BASE = 1_000_000.0
EXP = BASE + 100000   # far future so a free offer past the 3600 s ethereum cutoff is takeable
HP._v2_intents_store(OID, BASE, [])   # a FREE read (no holding intent) at t0 = BASE
def mk(oid=OID):
    return dict(offer_id=oid, version=2, status="open", chain="ethereum", expires_ts=EXP)
r19 = mk(); A_api._ws45_resv_decide(r19, BASE + 19)
check("item3: a free read 19 s old serves takeable:true, reservation_stale:false", r19.get("takeable") is True and r19.get("reservation_stale") is False)
r201 = mk(); A_api._ws45_resv_decide(r201, BASE + 20.1)
check("item3: the SAME read 20.1 s old FAILS CLOSED (takeable:false, reservation_stale:true) with no rebuild",
      r201.get("takeable") is False and r201.get("reservation_stale") is True)
# A stored row that already carried takeable:true + a stale reservation_state is re-decided and the stale fields dropped.
r_stale = mk(); r_stale.update(takeable=True, reservation_state="reserved", reserved_until=BASE + 9, reservation_take_path="hosted")
A_api._ws45_resv_decide(r_stale, BASE + 25)
check("item3: a stale cached takeable:true is flipped false and the stale reservation_state/reserved_until/take_path dropped",
      r_stale.get("takeable") is False and r_stale.get("reservation_stale") is True
      and "reservation_state" not in r_stale and "reserved_until" not in r_stale and "reservation_take_path" not in r_stale)

# ===================== item 3: held reservation accuracy, then a clean clear on the next refresh =====================
HELD = hx("cd", 1)
HP._v2_intents_store(HELD, BASE, [{"state": "reserved", "created": int(BASE), "ttl_s": 600, "take_path": "hosted"}])
rh = mk(HELD); A_api._ws45_resv_decide(rh, BASE + 5)
check("item3: a held intent overlays takeable:false + reservation_state + reserved_until + reservation_take_path",
      rh.get("takeable") is False and rh.get("reservation_state") == "reserved"
      and rh.get("reserved_until") == int(BASE) + 600 and rh.get("reservation_take_path") == "hosted"
      and rh.get("reservation_stale") is False)
HP._v2_intents_store(HELD, BASE + 5, [])   # the hold cleared on the next refresh
rc = mk(HELD); A_api._ws45_resv_decide(rc, BASE + 6)
check("item3: when the hold clears the offer is takeable again and the held fields are gone",
      rc.get("takeable") is True and "reservation_state" not in rc and "reserved_until" not in rc and "reservation_take_path" not in rc)

# ===================== item 3: the overlay on a FRESH snapshot does not force stale, and a 304 cannot extend a stale takeable =====
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OL = hx("ce", 1)
seed(OL, status="open")
snap = A_api.ws41_build_fresh_snapshot()
snap_ts = snap.get("ts")
HP._v2_intents_store(OL, snap_ts, [])   # a free read stored at the snapshot's build second
served = A_api.ws41_serve_rows(now=snap_ts + 19)    # fresh snapshot, read 19 s old -> takeable true, not stale
rows19, body19, etag19, stale19, _src, _age = served
check("item3: a 19 s-old free read serves takeable:true on a fresh snapshot without forcing stale",
      (row_in(rows19, OL) or {}).get("takeable") is True and stale19 is False)
served2 = A_api.ws41_serve_rows(now=snap_ts + 20.1)  # same snapshot (within CACHE_TTL 30 s), read now 20.1 s old
rows201, body201, etag201, stale201, _s2, _a2 = served2
check("item3: at 20.1 s the SAME fresh snapshot flips the row to takeable:false, still NOT forced stale",
      (row_in(rows201, OL) or {}).get("takeable") is False and (row_in(rows201, OL) or {}).get("reservation_stale") is True and stale201 is False)
check("item3: the flip reserialized a NEW ETag, so a conditional request with the old (takeable:true) ETag cannot 304 a stale body",
      etag201 is not None and etag201 != etag19)

# ===================== item 2: the token bucket enforces the RPM cap (burst 6, 0.5 req/s at RPM 30) =====================
import time as _realtime
class FClock:
    def __init__(self, t): self.t = t
    def monotonic(self): return self.t
    def __getattr__(self, n): return getattr(_realtime, n)
_fc = FClock(5000.0)
_real_time = A_api.time
A_api.time = _fc
try:
    A_api._WS45_TB["tokens"] = float(A_api._WS45_RESV_BURST); A_api._WS45_TB["ts"] = _fc.t
    allowed = sum(1 for _ in range(50) if A_api._ws45_tb_take())   # frozen clock: only the burst is available
    check("item2: a frozen-instant burst is capped at 6 (never the full RPM at once)", allowed == A_api._WS45_RESV_BURST)
    check("item2: once the burst is spent the next take is refused", A_api._ws45_tb_take() is False)
    _fc.t += 2.0   # 2 s at 0.5 req/s refills exactly one token
    check("item2: the sustained rate is RPM/60 = 0.5 req/s (one token per 2 s)", A_api._ws45_tb_take() is True and A_api._ws45_tb_take() is False)
finally:
    A_api.time = _real_time

# ===================== item 2: warm set non-dust-first largest-first; a failing offer does not monopolise the rotation =====
offers = [(hx("da", i), 2000.0 - i) for i in range(10)]              # 10 non-dust (poa 2000..1991)
offers += [(hx("db", i), 900.0 - i) for i in range(90)]               # 90 dust (poa < 1000)
with A_api._WS45_SCHED_LOCK:
    A_api._WS45_LAST_ATTEMPT.clear()
order = A_api._ws45_refresh_order(offers, 9000.0)                      # all due (never attempted)
warm_n = max(1, int(A_api._ws45_resv_rpm() * A_api._ws45_resv_refresh_s() / 60.0))
check("item2: the warm set size is floor(RPM*REFRESH_S/60) = 7", warm_n == 7)
top7 = [hx("da", i) for i in range(7)]                                 # the 7 highest-poa non-dust
check("item2: the warm set is the 7 largest non-dust offers (non-dust outrank dust, largest first)", order[:7] == top7)
check("item2: every non-dust offer is ranked before any dust offer", order.index(hx("da", 9)) < order.index(hx("db", 0)))
# A failing offer keeps getting attempted (last ATTEMPT advances); a long-untouched offer rotates in first.
with A_api._WS45_SCHED_LOCK:
    A_api._WS45_LAST_ATTEMPT[hx("da", 0)] = 9000.0        # just attempted (still failing) -> not due within REFRESH_S
    A_api._WS45_LAST_ATTEMPT[hx("da", 1)] = 9000.0 - 100  # attempted long ago -> due, rotates ahead
order2 = A_api._ws45_refresh_order(offers, 9000.0)
check("item2: a just-attempted (failing) offer is NOT due again within REFRESH_S, so it cannot monopolise the queue", hx("da", 0) not in order2)
check("item2: a long-untouched offer is due and re-enters the order", hx("da", 1) in order2)

# ===================== item 2: demand gating idles after the 120 s window =====================
A_api._WS45_DEMAND["last"] = 20000.0
check("item2: a read 119 s ago keeps the refresher active", A_api._ws45_demand_active(20000.0 + 119))
check("item2: no read in the last 120 s idles the refresher (no calls)", A_api._ws45_demand_active(20000.0 + 121) is False)

# ===================== item 5: the per-read deadline is passed to the host; timeouts and 429 engage the backoff brake =====
os.environ["POASCAN_WS45_RESV_TIMEOUT_S"] = "0.5"
A_api._ws45_reset_backoff()
_got_timeout = {"v": None}
def _hung(oid, timeout=None):
    _got_timeout["v"] = timeout
    time.sleep(0.5)            # a hung read that the per-read deadline (0.5 s) bounds
    return H.V2_INTENTS_STALE
H.swap_v2_intents = _hung
for _ in range(2):
    A_api._ws45_do_refresh(hx("ea", 1))
check("item5: the worker passes RESV_TIMEOUT_S (0.5 s) to the host read", _got_timeout["v"] == 0.5)
check("item5: two slow stale reads are classed timeout and do NOT yet brake (< 3 consecutive)",
      A_api.ws45_stats().get("resv_timeout") >= 2 and A_api._ws45_backoff_active(time.monotonic()) is False)
A_api._ws45_do_refresh(hx("ea", 1))   # the third consecutive timeout engages the brake
check("item5: three consecutive timeouts engage the exponential backoff brake", A_api._ws45_backoff_active(time.monotonic()) is True)
check("item5: ws45_stats surfaces resv_backoff_active and resv_rpm_cap", A_api.ws45_stats().get("resv_backoff_active") is True and A_api.ws45_stats().get("resv_rpm_cap") == 30)
os.environ.pop("POASCAN_WS45_RESV_TIMEOUT_S", None)
# A 429 (the LIMITED sentinel on the refresher path) brakes at once and resets the consec counter on the next good read.
A_api._ws45_reset_backoff()
b429 = A_api.ws45_stats().get("resv_429")
H.swap_v2_intents = lambda oid, timeout=None: H.V2_INTENTS_LIMITED
A_api._ws45_do_refresh(hx("eb", 1))
check("item5: a single 429 brakes immediately and bumps resv_429", A_api.ws45_stats().get("resv_429") == b429 + 1 and A_api._ws45_backoff_active(time.monotonic()) is True)
H.swap_v2_intents = lambda oid, timeout=None: []
A_api._ws45_do_refresh(hx("eb", 1))
check("item5: a first good read resets the backoff brake and bumps resv_ok",
      A_api._ws45_backoff_active(time.monotonic()) is False and A_api.ws45_stats().get("resv_ok") >= 1)

# ===================== item 2: the REAL fixed thread pool is bounded, respects demand, and stops cleanly =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
for i in range(6):
    seed(hx("fa", i + 1), status="open")
A_api.ws41_build_fresh_snapshot()   # a snapshot the refresher reads open v2 ids from
os.environ["POASCAN_WS45_RESV_WORKERS"] = "2"
_conc = {"cur": 0, "max": 0}; _conc_lock = threading.Lock()
def _busy(oid, timeout=None):
    with _conc_lock:
        _conc["cur"] += 1; _conc["max"] = max(_conc["max"], _conc["cur"])
    time.sleep(0.05)
    with _conc_lock:
        _conc["cur"] -= 1
    return []
H.swap_v2_intents = _busy
before = [t for t in threading.enumerate() if t.name.startswith("ws45-")]
A_api._ws45_resv_start = _REAL_START   # restore the real lazy-start for this check only
try:
    A_api._ws45_note_demand()
    A_api._ws45_resv_start()
    during = [t for t in threading.enumerate() if t.name.startswith("ws45-")]
    time.sleep(1.2)   # let the scheduler + workers run a few bounded ticks
    ncalls = A_api.ws45_stats().get("resv_ok")
    A_api._ws45_resv_stop()
    time.sleep(0.2)
    after = [t for t in threading.enumerate() if t.name.startswith("ws45-")]
finally:
    A_api._ws45_resv_start = lambda: None
check("item2: exactly RESV_WORKERS + 1 ws45 threads run (2 workers + 1 scheduler), no unbounded spawn",
      len(before) == 0 and len(during) == 3)
check("item2: the refresher actually refreshed some offers while demand was active", (ncalls or 0) >= 1)
check("item2: in-flight never exceeded RESV_WORKERS (2)", _conc["max"] <= 2)
check("item2: the pool stops cleanly (no ws45 thread survives the stop)", len(after) == 0)
H.swap_v2_intents = lambda oid, timeout=None: []

# ===================== item 4: a boot AnalyticsBusy close-index read falls back to the store, not per-row epoch_of_ts =====
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
seed(hx("ga", 1), status="filled", taker="poa1" + "t" * 38, fill_txid=hx("gf", 1), fill_ts=2500)
_orig_cidx = H.epoch_close_index
def _busy_cidx():
    raise H.AnalyticsBusy("analytics busy at cold boot")
H.epoch_close_index = _busy_cidx
_ep["n"] = 0
ab0 = A_api.ws44_stats().get("analytics_busy")
try:
    snap = A_api.ws41_build_fresh_snapshot()
finally:
    H.epoch_close_index = _orig_cidx
check("item4: an AnalyticsBusy close-index read did NOT fall back to the per-row heavy epoch_of_ts", _ep["n"] == 0)
check("item4: _ws43_rebuild_list recorded analytics_busy (propagated to its except abusy)", A_api.ws44_stats().get("analytics_busy") > ab0)

# ===================== item 5: the slot-exempt live diagnostics endpoint, heavy pool saturated 4/4 =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
seed(hx("ha", 1), status="open")
A_api.ws41_build_fresh_snapshot()
hd = TH("/api/v1/swaps/diagnostics")
check("item5: /api/v1/swaps/diagnostics is slot-exempt (served out of _gated with no heavy slot)", hd._is_swap_diag() is True)
_held = 0
while A._heavy.acquire(blocking=False):   # saturate every heavy slot
    _held += 1
_bg = A._bg_heavy.acquire(blocking=False)
try:
    t0 = time.time(); hd._get(); dt = time.time() - t0
finally:
    for _ in range(_held): A._heavy.release()
    if _bg: A._bg_heavy.release()
check("item5: the diagnostics endpoint answered 200 under a saturated heavy pool, without waiting on a slot", code_of(hd) == 200 and dt < 0.5)
dbody = body_of(hd)
check("item5: it is no-store + CDN-Cache-Control no-store (never cached at the edge)",
      hdr_of(hd).get("Cache-Control") == "no-store" and hdr_of(hd).get("CDN-Cache-Control") == "no-store")
check("item5: the body carries live swap_ws44 and swap_ws45 counter objects", isinstance(dbody, dict) and isinstance(dbody.get("swap_ws44"), dict) and isinstance(dbody.get("swap_ws45"), dict))
ok0 = dbody["swap_ws45"].get("resv_ok")
A_api._ws45_record_outcome("ok", 7)   # a counter advances
hd2 = TH("/api/v1/swaps/diagnostics"); hd2._get()
check("item5: the counters are LIVE (advance between reads, not a frozen snapshot)", body_of(hd2)["swap_ws45"].get("resv_ok") == (ok0 or 0) + 1)

# ===================== h: FLAG OFF is byte-identical (route 404s, no ws45 threads, enrich reads reservation inline) =====
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
os.environ["POASCAN_WS45_RESERVATION_CHECKS"] = "0"
try:
    check("h: _ws45() is off while WS44/WS43/WS41 stay on", (not A_api._ws45()) and A_api._ws44() and A_api._ws43() and A_api._ws41())
    check("h: server _ws45_srv() reads off too", SV._ws45_srv() is False)
    hoff = TH("/api/v1/swaps/diagnostics")
    check("h: the diagnostics route is not slot-exempt off-flag", hoff._is_swap_diag() is False)
    hoff._get()
    check("h: GET /api/v1/swaps/diagnostics 404s off-flag (unknown endpoint, byte-identical to origin/main)", code_of(hoff) == 404)
    # enrich reads reservation INLINE off-flag (WS44 behavior): a build fetches swap_v2_intents.
    seed(hx("hb", 1), status="open")
    _inl = {"n": 0}
    H.swap_v2_intents = lambda oid, timeout=None: _inl.__setitem__("n", _inl["n"] + 1) or []
    H.swap_v2_reservation_fields = lambda intents, chain, exp, now: {"takeable": True}
    A_api.ws41_build_fresh_snapshot()
    check("h: with WS45 off, enrich() fetches reservation INLINE during the build (WS44 behavior restored)", _inl["n"] >= 1)
    check("h: no ws45 refresher thread exists off-flag", [t for t in threading.enumerate() if t.name.startswith("ws45-")] == [])
finally:
    os.environ["POASCAN_WS45_RESERVATION_CHECKS"] = "1"
    H.swap_v2_intents = lambda oid, timeout=None: []
    H.swap_v2_reservation_fields = SV2.reservation_fields
check("h: WS45 is back on after the flag-off section", A_api._ws45())

reset_all()
check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws45_reservation_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS45 reservation checks passed")
sys.exit(1 if fails else 0)
