"""WS44 "let the WS43 enriched swaps rebuild complete under live load", behind POASCAN_WS44_ENRICHED_REBUILD (on only for
exact "1") and effective only when POASCAN_WS41_RESTART_SWAPS and POASCAN_WS43_SWAPS_FRESHNESS are also on.

Drives the ACTUAL read paths all local and off-network, proving the six WS44 fixes:

  1. LIGHT once-per-build epoch index: enrich() resolves fill_epoch from the ONE epochs_raw-backed close index and NEVER
     calls the per-row heavy epoch_of_ts, so the build finishes under a fully saturated heavy pool and still publishes
     a fresh enriched snapshot with timeline / maker_chains / fill_epoch / fee_poa populated.
  1b. PARITY: the close index reproduces host_poascan.epoch_of_ts EXACTLY (Segment 1, Segment 2, epoch 0 -> None, the
     exact-close-second boundary, open-epoch fills), both via the pure resolver and via the real H.epoch_close_index.
  2. NO WARMER CONTENTION: swapclient.offers() (the /swaps page warmer) reads the shared snapshot via ws44_page_offers
     without ever touching _rc_build (a held build lock does not block it); and _ws43_rebuild_list ADOPTS an already-fresh
     _rc copy when a book poll moved swap_gen but the ROW version is unchanged, keeping the entry's ORIGINAL built_ts.
  3. UPSTREAM BUDGET: a WS44 background build stops starting new upstream reads once POASCAN_WS44_UPSTREAM_BUDGET_S
     elapses and still publishes enriched.
  4/5. HONEST FRESHNESS + OBSERVABILITY: a swallowed build exception is recorded (class name only, no secret) and the
     ws44 counters / timings surface through ws44_stats().
  6/f. the serve-time overlay still holds: a durable fill or a book poll is never served open with WS44 on.
  h. FLAG OFF is byte-identical: ws44_page_offers() is None, enrich falls back to the per-row epoch_of_ts, and no ws44
     counter moves.

VER_GEN is live in prod, so the whole file re-runs once under POASCAN_SWAP_VER_GEN=1 (guarded against recursion), the
pattern tools/swap_ws43_freshness_test.py uses, and the required cache/overload flags are on for both passes.

No network, temp database. Run: PYTHONPATH=sdk/python python3 tools/swap_ws44_enriched_rebuild_test.py"""
import contextlib, email.message, importlib, json, os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
# VER_GEN coverage: run the whole file once more under POASCAN_SWAP_VER_GEN=1 (guard against recursion), so the WS44
# adoption (row version matches even when swap_gen moved) is exercised with _version() as the generation token.
if os.environ.get("POASCAN_SWAP_VER_GEN") in (None, "", "0") and os.environ.get("_WS44_VERGEN") != "1":
    import subprocess
    _r = subprocess.run([sys.executable, os.path.abspath(__file__)],
                        env=dict(os.environ, POASCAN_SWAP_VER_GEN="1", _WS44_VERGEN="1"))
    if _r.returncode != 0:
        print("FAILED: swap_ws44_enriched_rebuild_test re-run under POASCAN_SWAP_VER_GEN=1"); sys.exit(1)
# All the cache + overload flags that are live in prod, plus the WS41/WS43/WS44 chain, so the fast paths WS44 rides on
# are real. POASCAN_WS44_PAGE_WAIT_S is kept short so the page-warmer wait path cannot stall the box.
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws44.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1",
                  POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_WS44_ENRICHED_REBUILD="1", POASCAN_SWAP_PREPAGE="1",
                  POASCAN_RESP_BYTES_CACHE="1", POASCAN_SWAP_RC_LRU="1", POASCAN_WS42_OVERLOAD_RELIEF="1",
                  POASCAN_WS44_PAGE_WAIT_S="0.5")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW
from poascan.swap import store as S
from poascan import analytics as A, agentapi as AG, swapclient as SC, swapv2 as SV2
A_api = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

# Deterministic background refresh: no real thread (mirrors the WS43 test); synchronous builds are called directly. The
# kick is counted so the follow-up-refresh wiring (item 4) can be observed.
_kick = {"n": 0}
A_api.ws41_kick_refresh = lambda now=None: _kick.__setitem__("n", _kick["n"] + 1)
A_api._WS43_BG_WAIT_S = 0.5

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
MADDR = "0x" + "a" * 40

# Close archive the light index reads from (epochs_raw) and the legacy epoch_of_ts reads from (epoch_rows_all/epoch_rows),
# kept consistent so both resolve the same epoch. A fill at ts 2500 falls in epoch 3.
CLOSES = [{"epoch": 1, "ts": 1000}, {"epoch": 2, "ts": 2000}, {"epoch": 3, "ts": 3000}]
FILL_TS = 2500
A.epochs_raw = lambda: CLOSES
A.epoch_rows_all = lambda: [dict(close_ts=c["ts"], epoch=c["epoch"], g=c["epoch"], segment=1) for c in CLOSES]
A.epoch_rows = lambda: [dict(close_ts=c["ts"], epoch=c["epoch"]) for c in CLOSES]
db.put_blob("status", {"epochs_closed": 3, "as_of": "2099-01-01T00:00:00Z"})
db.put_blob("chains", {MAKER: {"ethereum": {"verified": True, "addr": MADDR}}})

# No real minepoa: the explorer/node settlement reads are no-ops (settlement is not what WS44 is about).
H.swap_node_offer = lambda oid: None
H.swap_explorer_tx = lambda txid: None

# Count the per-row heavy epoch hook so we can prove the WS44 build never calls it (and the flag-off build does).
_ep = {"n": 0}
_orig_epoch_of_ts = H.epoch_of_ts
def _counting_epoch_of_ts(ts):
    _ep["n"] += 1
    return _orig_epoch_of_ts(ts)
H.epoch_of_ts = _counting_epoch_of_ts

def hx(p2, i): return (p2 + "%062x" % i)[:64]   # a 64-hex id: a 2 hex-char tag + the index (so fill txids satisfy the 64-hex anchor check)

def seed_many(spec):
    """spec: list of (status, count). Seeds `count` rows of each status with a shared maker (so maker_chains appears) and,
    for filled rows, a fill txid + fill_ts + fee_bp (so fill_epoch / fee_poa / a timeline entry appear)."""
    cols = ("offer_id", "maker", "poa", "chain", "asset", "want", "pay_to", "expires_ts", "created_ts", "status",
            "taker", "fill_txid", "fill_ts", "ext_ref", "cancel_txid", "cancel_ts", "fee_bp", "memo", "last_open_seen", "updated")
    rows, evs = [], []
    i = 0
    for status, n in spec:
        for _ in range(n):
            i += 1
            oid = hx("aa", i)
            exp = 1_900_010_000 if status in ("open", "delisted") else 1_000_000  # open/delisted in the future; others ancient
            taker = TAKER if status == "filled" else None
            ftx = hx("ff", i) if status == "filled" else None
            fts = FILL_TS if status == "filled" else None
            ctx = hx("cc", i) if status == "cancelled" else None
            cts = 1_500_000 if status == "cancelled" else None
            rows.append((oid, MAKER, 1000.0, "ethereum", "ETH", 0.5, "0xpay", exp, 1_000_000 + i, status,
                         taker, ftx, fts, None, ctx, cts, 100, None, 1_900_000_000, 1_900_000_000 + i))
            if status == "filled":
                evs.append((ftx, oid, "swap-fill", TAKER, fts))
    sql = "INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols)))
    for j in range(0, len(rows), 400):
        H.write(sql, rows[j:j + 400], many=True)
    if evs:
        esql = "INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, final, checked, dropped) VALUES(?,?,?,?,?,1,0,0)"
        for j in range(0, len(evs), 400):
            H.write(esql, evs[j:j + 400], many=True)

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

check("WS44 is on and so are WS43 and WS41 (WS44 only takes effect with both)", A_api._ws44() and A_api._ws43() and A_api._ws41())

# ===================== item 1b: PARITY of the pure resolver vs the legacy epoch_of_ts (Segment 1/2, epoch 0, boundary, open) =====================
# A two-"segment" merged close archive: seg1 e1..e3, then a seg2 genesis/cut close (epoch 0), then seg2 e1..e2 (current).
MERGED = [(1000, 1, 1), (2000, 2, 2), (3000, 3, 3), (3500, 4, 0), (4000, 5, 1), (5000, 6, 2)]   # (close_ts, g, epoch)
CUR = [{"epoch": 0}, {"epoch": 1}, {"epoch": 2}]   # the current (seg2) epoch rows; len 3, last 2
TS = [0, 500, 1500, 2000, 3200, 3500, 4500, 6000]
def parity(epochs_closed):
    _oall, _orows = A.epoch_rows_all, A.epoch_rows
    A.epoch_rows_all = lambda: [dict(close_ts=t, epoch=e, g=g, segment=1 if e in (1, 2, 3) and t <= 3000 else 2) for (t, g, e) in MERGED]
    A.epoch_rows = lambda: [dict(r) for r in CUR]
    db.put_blob("status", {"epochs_closed": epochs_closed, "as_of": "2099-01-01T00:00:00Z"})
    try:
        ref = [_orig_epoch_of_ts(t) for t in TS]
    finally:
        A.epoch_rows_all, A.epoch_rows = _oall, _orows
    st, read_ts = db.get_blob("status")
    import datetime as _dt
    try: as_of = int(_dt.datetime.fromisoformat(str(st.get("as_of")).replace("Z", "+00:00")).timestamp())
    except Exception: as_of = None
    seen = min([x for x in (as_of, read_ts) if x] or [0])
    res = SV2.epoch_close_resolver(MERGED, 3, 2, epochs_closed, seen)
    cand = [res(t) for t in TS]
    return ref, cand
ref_pos, cand_pos = parity(3)   # epochs_closed == cur_len: the open-epoch fill resolves to 3
check("parity: the pure resolver matches epoch_of_ts across Segment 1/2, epoch 0 (None), the close boundary and an open fill",
      ref_pos == cand_pos)
check("parity: epoch 0 (genesis/cut) resolves to None, not 0", cand_pos[TS.index(3200)] is None)
check("parity: a tx at a close's exact second belongs to the NEXT epoch", cand_pos[TS.index(2000)] == 3)
check("parity: an open-epoch fill after the newest close resolves to the current open epoch", cand_pos[TS.index(6000)] == 3)
ref_neg, cand_neg = parity(2)   # epochs_closed != cur_len: the open-epoch fill is not yet known (None)
check("parity: with epochs_closed != the current close count, an after-newest fill is None in both",
      ref_neg == cand_neg and cand_neg[TS.index(6000)] is None)
db.put_blob("status", {"epochs_closed": 3, "as_of": "2099-01-01T00:00:00Z"})   # restore the single-segment status

# ===================== item 1b: PARITY of the REAL H.epoch_close_index (single segment) vs epoch_of_ts =====================
TS2 = [0, 500, 1500, 2000, 3000, 3500]
res = H.epoch_close_index()
check("parity: the real H.epoch_close_index matches epoch_of_ts on the single-segment archive",
      [res(t) for t in TS2] == [_orig_epoch_of_ts(t) for t in TS2])

# ===================== item 1 / item 5: a saturated heavy pool, the ~1550-row enriched build completes WITHOUT epoch_of_ts =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
seed_many([("open", 100), ("filled", 385), ("cancelled", 900), ("expired", 100), ("delisted", 65)])
n_rows = H.q1("SELECT COUNT(*) AS n FROM swaps")["n"]
check("fixture: ~1550 rows seeded", 1500 <= n_rows <= 1600)
_ep["n"] = 0
_held = 0
while A._heavy.acquire(blocking=False):   # drain every _heavy slot (POASCAN_HEAVY_MAX, default 2)
    _held += 1
got_bg = A._bg_heavy.acquire(blocking=False)
try:
    t0 = time.time()
    snap = A_api.ws41_build_fresh_snapshot()
    dt = time.time() - t0
finally:
    for _ in range(_held): A._heavy.release()
    if got_bg: A._bg_heavy.release()
check("item1: the enriched build completes in well under 2 s even with both heavy slots held", dt < 2.0)
check("item1: it published a FRESH enriched live snapshot", snap is not None and snap.get("enriched") is True and snap.get("source") == "live")
check("item1: enrich NEVER called the per-row heavy epoch_of_ts (the light index was used)", _ep["n"] == 0)
check("item1: ws44 counters recorded a built_fresh with a build time", A_api.ws44_stats().get("built_fresh") >= 1 and A_api.ws44_stats().get("last_build_ms") is not None)
_fr = next((r for r in (snap.get("rows") or []) if r.get("status") == "filled"), None)
check("item1: a filled row carries fill_epoch (from the light index), fee_poa, maker_chains and a timeline",
      _fr is not None and _fr.get("fill_epoch") == 3 and _fr.get("fee_poa") == 10.0
      and _fr.get("maker_chains") == {"ethereum": MADDR} and bool(_fr.get("timeline")))
h = TH("/api/v1/swaps"); h._swap_list_pregate()
check("item1: the list serves X-Stale false (a fresh enriched snapshot, not a store copy)", hdr_of(h).get("X-Stale") != "true")

# ===================== item 2 (fix 1): swapclient.offers() REACHES ws44_page_offers (the shared build), not _cached =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OW = hx("bb", 1)
seed(OW, status="open")
A_api.ws41_build_fresh_snapshot()   # a current enriched copy now lives in _rc
_page = {"n": 0}; _cachedn = {"n": 0}
_opage, _ocached = SW.ws44_page_offers, A_api._cached
def _spy_page(now=None):
    _page["n"] += 1; return _opage(now)
def _spy_cached(path):
    _cachedn["n"] += 1; return _ocached(path)
SW.ws44_page_offers = _spy_page   # swapclient calls `from . import swap as _SW; _SW.ws44_page_offers()` -> this
A_api._cached = _spy_cached
lk = A_api._rc_build.setdefault("/api/swaps", threading.Lock())
lk.acquire()   # hold the build lock: a warmer that competed on _cached would block here (or at least call _cached)
try:
    t0 = time.time()
    rows = SC.offers()
    dt = time.time() - t0
finally:
    lk.release()
    SW.ws44_page_offers = _opage; A_api._cached = _ocached
check("item2 (fix1): swapclient.offers() actually REACHED ws44_page_offers (not dead code falling through to _cached)",
      _page["n"] >= 1 and _cachedn["n"] == 0)
check("item2 (fix1): offers() returned the shared snapshot WITHOUT blocking on the held _rc_build lock",
      row_in(rows, OW) is not None and dt < 0.3)
check("item2: ws44_page_offers returns the enriched rows directly (shared build, no competing _cached)",
      row_in(A_api.ws44_page_offers(), OW) is not None)

# ===================== item 2: _ws43_rebuild_list ADOPTS a current-row-version _rc copy after a book poll moved swap_gen =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OA = hx("ba", 2)
seed(OA, status="open")
A_api.ws41_build_fresh_snapshot()                       # real build -> _rc copy + _WS44_ADOPT recorded
with A_api._rc_lock:
    _ts0 = A_api._rc["/api/swaps"][0]
before = A_api.ws44_stats().get("adopted_rc")
H.write("UPDATE swaps SET last_open_seen=last_open_seen+1, updated=updated+1 WHERE offer_id=?", (OA,))   # a book poll: bumps swap_gen, NOT the row content
bust_ver()
payload, rebuilt, built_ts = A_api._ws43_rebuild_list(0.5)
check("item2: the book-poll build ADOPTS the existing current-row-version _rc copy instead of rebuilding",
      payload is not None and payload[1] and rebuilt is False)
check("item2: the adopted copy keeps its ORIGINAL built_ts (old is never relabelled new)", abs((built_ts or 0) - _ts0) < 0.001)
check("item2: ws44 counters recorded the adoption", A_api.ws44_stats().get("adopted_rc") > before)

# ===================== item 2 (fix 2a): after a book poll the page peek still accepts the adopted _rc copy (no 2 s spin) =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OP = hx("bc", 1)
seed(OP, status="open")
A_api.ws41_build_fresh_snapshot()
H.write("UPDATE swaps SET last_open_seen=last_open_seen+1, updated=updated+1 WHERE offer_id=?", (OP,))   # book poll: swap_gen moves, rows do not
bust_ver()
t0 = time.time()
rows = A_api.ws44_page_offers()
dt = time.time() - t0
check("item2 (fix2a): the page peek accepts the row-version-matched _rc copy after a book poll (no full-wait spin)",
      row_in(rows, OP) is not None and dt < 0.3)

# ===================== item 2 (fix 2b): a cancel after the _rc build is never returned OPEN (the serve-time overlay is applied) =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OC = hx("bd", 1)
seed(OC, status="open")
A_api.ws41_build_fresh_snapshot()   # _rc holds OC OPEN
H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, updated=? WHERE offer_id=?", (hx("cd", 1), 1_900_000_500, OC))
le = A_api._ws44_last_enriched(time.time())
check("item2 (fix2b): _ws44_last_enriched overlays terminal status, so the cancelled offer is NOT returned open",
      (row_in(le, OC) or {}).get("status") == "cancelled")

# ===================== item 3: a slow upstream run is bounded by POASCAN_WS44_UPSTREAM_BUDGET_S and still publishes enriched =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
for i in range(25):
    seed(hx("dd", i + 1), status="open")
_intents = {"n": 0}
_ov, _of = H.swap_v2_version, H.swap_v2_reservation_fields
_oi = H.swap_v2_intents
H.swap_v2_version = lambda body: (2, "attested")     # make every row an open v2 offer so reservation reads it
H.swap_v2_reservation_fields = lambda intents, chain, exp, now: {"takeable": True, "reservation_state": "free"}
def _slow_intents(oid):
    _intents["n"] += 1
    time.sleep(0.5)   # each on-demand reservation read is slow
    return []
H.swap_v2_intents = _slow_intents
os.environ["POASCAN_WS44_UPSTREAM_BUDGET_S"] = "0.3"
try:
    t0 = time.time()
    snap = A_api.ws41_build_fresh_snapshot()
    dt = time.time() - t0
finally:
    H.swap_v2_version, H.swap_v2_reservation_fields, H.swap_v2_intents = _ov, _of, _oi
    os.environ.pop("POASCAN_WS44_UPSTREAM_BUDGET_S", None)
check("item3: the 0.3 s upstream budget stopped starting new reads (far fewer than the 25 open offers)", _intents["n"] <= 2)
check("item3: the build still finished promptly, not after 25 x 0.5 s", dt < 3.0)
check("item3: it still published an enriched live snapshot", snap is not None and snap.get("enriched") is True and snap.get("source") == "live")

# ===================== item 3 (fix 3): a thin-body open v2 offer KNOWN via the seen set gets a real reservation (not fail-closed) =====================
# _apply_v2_seen must run BEFORE reservation: an open offer with NO archived body detects v1, but is known v2 (the seen
# set from a prior build). With the buggy order (reservation before seen) it stayed takeable:false / reservation_stale.
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OT = hx("be", 1)
seed(OT, status="open")           # no archived swap-offer body -> _apply_versions detects v1
A_api._v2_seen_add(OT)            # but a prior build remembered it as v2
_of2, _oi2 = H.swap_v2_reservation_fields, H.swap_v2_intents
H.swap_v2_reservation_fields = lambda intents, chain, exp, now: {"takeable": True, "reservation_state": "free"}
H.swap_v2_intents = lambda oid: []   # a GOOD read (not None, not stale)
try:
    snap = A_api.ws41_build_fresh_snapshot()
finally:
    H.swap_v2_reservation_fields, H.swap_v2_intents = _of2, _oi2
_rt = row_in(snap.get("rows"), OT)
check("item3 (fix3): the seen-tagged thin-body open v2 offer is v2 and got a REAL reservation (seen ran before reservation)",
      _rt is not None and _rt.get("version") == 2 and _rt.get("reservation_state") == "free" and _rt.get("takeable") is True
      and _rt.get("reservation_stale") is not True)

# ===================== item 4 (fix 4): the follow-up refresh survives the worker finally (not clobbered) =====================
# 4a: the pending-flag mechanism directly: _ws44_followup records pending; the worker-finally consumer kicks ONCE and clears it.
with A_api._WS44_FOLLOWUP_LOCK:
    A_api._WS44_FOLLOWUP["last"] = 0.0; A_api._WS44_FOLLOWUP["pending"] = False
A_api._ws44_followup(time.time())
k0 = _kick["n"]
A_api._ws44_followup_consume()
check("item4 (fix4a): a pending follow-up kicks exactly one single-flight refresh from the worker finally", _kick["n"] == k0 + 1)
check("item4 (fix4a): the pending flag is cleared after the consume (no repeat kick)", A_api._WS44_FOLLOWUP.get("pending") is False)
k1 = _kick["n"]; A_api._ws44_followup_consume()
check("item4 (fix4a): a second consume with nothing pending does not kick again", _kick["n"] == k1)
# 4b: a row-version change DURING the build arranges the follow-up, and the worker finally runs it AFTER clearing running.
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
with A_api._WS44_FOLLOWUP_LOCK:
    A_api._WS44_FOLLOWUP["last"] = 0.0; A_api._WS44_FOLLOWUP["pending"] = False
seed(hx("ac", 1), status="open")
inv0 = A_api.ws44_stats().get("invalidated_after_publish"); k0 = _kick["n"]
_orig_build_f = A_api._build
def _racing_build_f(path):
    d = _orig_build_f(path)
    if path == "/api/swaps":
        seed(hx("ac", 2), status="open")   # a NEW offer moves the row version DURING the build
        bust_ver()                          # expire the ~1 s row-version cache so the post-build read sees it
    return d
A_api._build = _racing_build_f
with A_api._WS41_REFRESH_LOCK:
    A_api._WS41_REFRESH["running"] = True   # as ws41_kick_refresh sets it before spawning the one worker
try:
    A_api._ws41_refresh_worker()            # run the single background worker synchronously (build + finally)
finally:
    A_api._build = _orig_build_f
check("item4 (fix4b): a mid-build row-version change recorded invalidated_after_publish",
      A_api.ws44_stats().get("invalidated_after_publish") > inv0)
check("item4 (fix4b): the worker finally ran the follow-up kick AFTER clearing running (not clobbered)",
      _kick["n"] > k0 and A_api._WS41_REFRESH["running"] is False)

# ===================== item 6 / f: a durable fill after the snapshot is never served open (overlay still holds under WS44) =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
OFILL = hx("ee", 1)
seed(OFILL, status="open")
A_api.ws41_build_fresh_snapshot()
S.record_node_fill(OFILL, hx("fc", 9001), TAKER, FILL_TS, None)   # a durable fill lands after the snapshot
hf = TH("/api/v1/swaps"); hf._swap_list_pregate()
check("f: a durable fill after the snapshot is served FILLED, never open (WS44 on)",
      (row_in(body_of(hf), OFILL) or {}).get("status") == "filled")
ho = TH("/api/v1/swaps?status=open"); ho._swap_list_pregate()
check("f: ?status=open excludes the just-filled offer", row_in(body_of(ho), OFILL) is None)

# ===================== item 5 / item 4: a swallowed build exception is recorded (class only, no secret) =====================
reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
seed(hx("ab", 1), status="open")
A_api.ws41_build_fresh_snapshot()   # a clean build first: records last_build_ms
exc0 = A_api.ws44_stats().get("exception")
seed(hx("ab", 2), status="open"); bust_ver()
_orig_build = A_api._build
def _raising_build(path):
    if path == "/api/swaps":
        raise ValueError("boom-secret-should-not-leak")
    return _orig_build(path)
A_api._build = _raising_build
try:
    A_api.ws41_build_fresh_snapshot()
finally:
    A_api._build = _orig_build
st = A_api.ws44_stats()
check("g: a build exception is recorded, not swallowed silently (store fallback may follow as last_outcome)", st.get("exception") > exc0)
check("g: last_err is the exception CLASS NAME only (no message / secret leaked)", st.get("last_err") == "ValueError")
check("g: a prior successful build's last_build_ms is still surfaced", st.get("last_build_ms") is not None)
check("g: ws44_stats also surfaces the snapshot state (source / enriched / age)", "snap_source" in st and "snap_enriched" in st and "snap_age_s" in st)

# ===================== h: FLAG OFF is byte-identical (per-row epoch_of_ts, no shared page path, no ws44 counters) =====================
os.environ["POASCAN_WS44_ENRICHED_REBUILD"] = "0"
try:
    check("h: _ws44() is off while WS43 and WS41 stay on", (not A_api._ws44()) and A_api._ws43() and A_api._ws41())
    check("h: ws44_page_offers() is None off-flag, so swapclient keeps its normal path", A_api.ws44_page_offers() is None)
    reset_all(); H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_events")
    seed(hx("fa", 1), status="filled", taker=TAKER, fill_txid=hx("fb", 7001), fill_ts=FILL_TS)
    base = dict(A_api.ws44_stats())
    _ep["n"] = 0
    snap = A_api.ws41_build_fresh_snapshot()
    check("h: enrich falls back to the per-row epoch_of_ts with the flag off", _ep["n"] >= 1)
    _fh = next((r for r in (snap.get("rows") or []) if r.get("status") == "filled"), None)
    check("h: the filled row still carries the SAME fill_epoch (3) via the legacy path", _fh is not None and _fh.get("fill_epoch") == 3)
    now = dict(A_api.ws44_stats())
    moved = [k for k in ("built_fresh", "adopted_rc", "lock_timeout", "analytics_busy", "exception", "store_fallback", "invalidated_after_publish")
             if now.get(k) != base.get(k)]
    check("h: no ws44 counter moved during an off-flag build", moved == [])
finally:
    os.environ["POASCAN_WS44_ENRICHED_REBUILD"] = "1"
check("WS44 is back on after the flag-off section", A_api._ws44())

# ===================== item 5 (fix 5): server._ws44_srv() gates on WS41 + WS43 + WS44 (no diag leak with WS43 off) =====================
os.environ["POASCAN_WS43_SWAPS_FRESHNESS"] = "0"   # WS44 still "1", but WS43 off -> WS44 is NOT effective
try:
    check("fix5: with WS43 off, swap.api._ws44() is off (WS44 only effective with WS43+WS41)", not A_api._ws44())
    check("fix5: server._ws44_srv() ALSO reads off (no diagnostics.swap_ws44 leak), matching _ws44()", not SV._ws44_srv())
finally:
    os.environ["POASCAN_WS43_SWAPS_FRESHNESS"] = "1"
check("fix5: both back on after restoring WS43", A_api._ws44() and SV._ws44_srv())

check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws44_enriched_rebuild_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS44 enriched-rebuild checks passed")
sys.exit(1 if fails else 0)
