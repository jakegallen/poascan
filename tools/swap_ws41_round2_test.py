"""WS41 PR 436 round 2 must-fix repros, behind POASCAN_WS41_RESTART_SWAPS (on only for exact "1").

Drives the ACTUAL read paths through a socketless handler, all local and off-network, proving the five round-2 fixes:

  M1: the list pregate reads the cached freshness stamp (AG._META[1]) WITHOUT calling AG.meta(); with the stamp None and
      AG.meta() raising analytics.Busy (as it does right after a restart before the first meta build), GET /api/v1/swaps
      still returns 200 promptly instead of raising or blocking on a meta rebuild.
  M2: a fresh enriched snapshot holding an open offer is invalidated the moment a durable fill is recorded; the next
      GET /api/v1/swaps and GET /api/v1/swaps?status=open never show that offer open (served from the projected store).
  M3: while v1 is off, an open v1 offer is hidden from the UNFILTERED GET /api/v1/swaps (matching ?status=open), and
      shown again once v1 is back on; a historical filled v1 offer stays listable.
  M4: the cold page budget is restricted to the canonical UNPARAMETERIZED / and /chain/txs (a parameterized request keeps
      a query string, so the gate skips it), the worker cap stops a new ws41-page-budget worker once it is full, and the
      served copy kind is read on the worker thread (a restored copy is tagged X-POAScan-Copy: restored).
  M5: concurrent cold /api/swaps/status polls cause exactly ONE _facts build (single-flight + pin), not one per request.

No network, temp database. Run: PYTHONPATH=sdk/python python3 tools/swap_ws41_round2_test.py"""
import email.message, importlib, json, os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
# M6 coverage: POASCAN_SWAP_VER_GEN is live in prod, so run the whole file once more under it (the WS41 row
# version must stay on the content signature and never key on swap_gen). Guard prevents infinite recursion.
if os.environ.get("POASCAN_SWAP_VER_GEN") in (None, "", "0") and os.environ.get("_WS41_R2_VERGEN") != "1":
    import subprocess
    _r = subprocess.run([sys.executable, os.path.abspath(__file__)],
                        env=dict(os.environ, POASCAN_SWAP_VER_GEN="1", _WS41_R2_VERGEN="1"))
    if _r.returncode != 0:
        print("FAILED: swap_ws41_round2_test re-run under POASCAN_SWAP_VER_GEN=1"); sys.exit(1)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws41r2.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW
from poascan.swap import store as S, hoststatus as HS
from poascan import analytics as A, agentapi as AG, swapflag as FLAG
A_api = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

# No background enriched refresh during the assertions (it would re-publish and confound the counters). Replace the kick
# with a counting stub that starts NO thread, so the serve path still invalidates/rebuilds from the LOCAL store.
_kick = {"n": 0}
A_api.ws41_kick_refresh = lambda now=None: _kick.__setitem__("n", _kick["n"] + 1)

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

def reset_all():
    try: A_api._rc.clear()
    except Exception: pass
    SW.ws41_reset()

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

# ===================== M1: pregate does not call AG.meta(); a None stamp + a busy meta still serves 200 =====================
reset_all()
H.write("DELETE FROM swaps")
seed("a1" + "f" * 62, status="open")
AG._META[0], AG._META[1] = 0.0, None   # the state right after a restart: no meta built yet
_meta_called = {"n": 0}
_orig_meta = AG.meta
def _busy_meta(*a, **k):
    _meta_called["n"] += 1
    raise A.Busy("meta busy, retry shortly")
AG.meta = _busy_meta
try:
    hm1 = TH("/api/v1/swaps")
    t0 = time.time(); served = hm1._swap_list_pregate(); dt = time.time() - t0
    check("M1: GET /api/v1/swaps answers 200 with the meta stamp None and AG.meta() busy, promptly",
          served is True and hm1.sent and hm1.sent[-1][0] == 200 and dt < 2.0)
    check("M1: the pregate did NOT call AG.meta() (read AG._META[1] directly)", _meta_called["n"] == 0)
    check("M1: minimal headers carry X-API-Version and Access-Control-Expose-Headers",
          hdr_of(hm1).get("X-API-Version") == AG.VERSION and "Access-Control-Expose-Headers" in hdr_of(hm1))
finally:
    AG.meta = _orig_meta
# restore a real stamp for the remaining sections
try: AG._META[1] = None; AG.meta()
except Exception: pass

# ===================== M2: a durable fill recorded after the snapshot is never served open =====================
reset_all()
H.write("DELETE FROM swaps")
OF = "a2" + "f" * 62
seed(OF, status="open", want=0.5)
fresh = A_api.ws41_build_fresh_snapshot()   # the enriched snapshot, OF open
r_in = next((r for r in (fresh.get("rows") or []) if r.get("offer_id") == OF), None)
check("M2: the fresh enriched snapshot shows the offer open", r_in is not None and r_in.get("status") == "open")
check("M2: the snapshot stored the build version and v1_off state", "ver" in fresh and "v1_off" in fresh)
# a durable node fill lands AFTER the snapshot was built (fill_ts, taker, txid)
S.record_node_fill(OF, "f2" + "a" * 62, TAKER, FTS, None)
hfull = TH("/api/v1/swaps"); hfull._swap_list_pregate()
served_full = {r.get("offer_id"): r.get("status") for r in (body_of(hfull) or [])}
check("M2: the next full /api/v1/swaps shows the offer filled, never open", served_full.get(OF) == "filled")
check("M2: the full list was served stale (store copy) after the version advanced", hdr_of(hfull).get("X-Stale") == "true")
hopen = TH("/api/v1/swaps?status=open"); hopen._swap_list_pregate()
check("M2: ?status=open does not include the just-filled offer",
      not any(r.get("offer_id") == OF for r in (body_of(hopen) or [])))

# ===================== M3: v1-off hides an open v1 offer from the UNFILTERED list, matching ?status=open =====================
reset_all()
H.write("DELETE FROM swaps")
OV1 = "a3" + "f" * 62        # open v1 (default version)
OV1F = "a3" + "e" * 62       # a historical filled v1 (stays listable)
seed(OV1, status="open")
seed(OV1F, status="filled", fill_txid="f3" + "a" * 62, taker=TAKER, fill_ts=FTS, node_state="filled")
_orig_cur = FLAG.current
FLAG.current = lambda *a, **k: {"code": "v1_off"}   # POASwap's launch flag says v1 is off
try:
    reset_all()
    hv = TH("/api/v1/swaps"); hv._swap_list_pregate()
    full = body_of(hv) or []
    check("M3: v1 off hides the OPEN v1 offer from the unfiltered /api/v1/swaps",
          not any(r.get("offer_id") == OV1 for r in full))
    check("M3: a historical FILLED v1 offer stays listable while v1 is off",
          any(r.get("offer_id") == OV1F for r in full))
    # the unfiltered list and ?status=open agree (neither shows the open v1 offer)
    hvo = TH("/api/v1/swaps?status=open"); hvo._swap_list_pregate()
    check("M3: ?status=open also hides the open v1 offer (unfiltered and filtered agree)",
          not any(r.get("offer_id") == OV1 for r in (body_of(hvo) or [])))
finally:
    FLAG.current = _orig_cur
# with v1 back on, a flip invalidates the snapshot and the open v1 offer shows again
hv2 = TH("/api/v1/swaps"); hv2._swap_list_pregate()
check("M3: with v1 back on, the open v1 offer is shown again (the launch flip invalidated the snapshot)",
      any(r.get("offer_id") == OV1 for r in (body_of(hv2) or [])))

# ===================== M4: cold page budget is unparameterized-only, capped, and reads copy kind on the worker =====================
# (a) the gate predicate: a parameterized /chain/txs?... keeps a query string, so the cold-budget gate skips it
import urllib.parse as _UP
hpar = TH("/chain/txs?cursor=x")
hcan = TH("/chain/txs")
check("M4: a parameterized /chain/txs?... has a query string (gate skips the cold budget, stays on the slot path)",
      bool(_UP.urlparse(hpar.path).query) and hpar._norm() == "/chain/txs")
check("M4: the canonical /chain/txs has no query string (eligible for the cold budget)",
      not _UP.urlparse(hcan.path).query and hcan._norm() == "/chain/txs")
# (b) the worker copy kind is captured on the worker thread: a 'restored' render is tagged
HC = SV.HC
_o = dict(render=HC.render, enabled=HC.ENABLED, budget=SV._WS41_PAGE_BUDGET_S)
SV._WS41_PAGE_BUDGET_S = 3.0
HC.ENABLED = True
def _restored_render(*a, **k):
    HC._note_copy("restored"); return "RPAGE"   # sets the thread-local copy kind, as a disk-restored render does
try:
    HC.render = _restored_render
    hr = TH("/")
    hr._cold_page_budgeted()
    check("M4: a restored cold render is tagged X-POAScan-Copy: restored (copy kind read on the worker thread)",
          hr.sent and hr.sent[-1][0] == 200 and hr.sent[-1][1] == "RPAGE" and hdr_of(hr).get("X-POAScan-Copy") == "restored")
finally:
    HC.render = _o["render"]; HC.ENABLED = _o["enabled"]; SV._WS41_PAGE_BUDGET_S = _o["budget"]
# (c) the worker cap: with the semaphore full, a cold render serves the stored page stale and spawns NO new worker
_o2 = dict(render=HC.render, last=HC.last, pin=HC.warm_pin_expired, disk=HC.last_on_disk, enabled=HC.ENABLED)
_render_calls = {"n": 0}
def _count_render(*a, **k):
    _render_calls["n"] += 1; return "SHOULD_NOT_RUN"
SV._WS41_PAGE_SEM.acquire(); SV._WS41_PAGE_SEM.acquire()   # fill the cap (2)
try:
    HC.ENABLED = True
    HC.render = _count_render
    HC.last = lambda k: "STOREPAGE"
    HC.warm_pin_expired = lambda k: False
    HC.last_on_disk = lambda k: None
    hcap = TH("/chain/txs")
    hcap._cold_page_budgeted()
    check("M4: with the worker cap full, the cold render serves the stored page stale and spawns no new worker",
          hcap.sent and hcap.sent[-1][0] == 200 and hcap.sent[-1][1] == "STOREPAGE"
          and hdr_of(hcap).get("X-Stale") == "true" and _render_calls["n"] == 0)
finally:
    HC.render = _o2["render"]; HC.last = _o2["last"]; HC.warm_pin_expired = _o2["pin"]
    HC.last_on_disk = _o2["disk"]; HC.ENABLED = _o2["enabled"]
    SV._WS41_PAGE_SEM.release(); SV._WS41_PAGE_SEM.release()

# ===================== M5: concurrent cold status polls cause ONE _facts build (single-flight + pin) =====================
HS.reset()
db.put_blob("swap_writes", {"state": "open", "checked_at": int(time.time())})
HS.refresh_bg = (lambda now=None: None)   # no background build racing the assertion
_facts_calls = {"n": 0}
_orig_facts = HS._facts
def _count_facts(now):
    _facts_calls["n"] += 1; time.sleep(0.05); return _orig_facts(now)
HS._facts = _count_facts
try:
    results = []
    workers = [threading.Thread(target=lambda: results.append(HS.serve())) for _ in range(6)]
    for w in workers: w.start()
    for w in workers: w.join()
    check("M5: concurrent cold /api/swaps/status polls cause exactly ONE _facts build (single-flight)", _facts_calls["n"] == 1)
    check("M5: every concurrent cold status poll still got a body", len(results) == 6 and all(isinstance(r, dict) for r in results))
    check("M5: the cold local-facts body is pinned after the build", HS._ws41_local["body"] is not None)
finally:
    HS._facts = _orig_facts

# ===================== M6: routine polling does not rebuild on the request path; fills/cancels never served open =====================
def _bust_ver():
    with A_api._WS41_VER_LOCK:
        A_api._WS41_VER["ts"] = 0.0; A_api._WS41_VER["v"] = None   # drop the ~1 s row-version cache so the next read recomputes
    with A_api._ver_memo_lock:   # and the VER_GEN generation memo (main #441), so _version() recomputes under POASCAN_SWAP_VER_GEN too
        A_api._ver_memo[0] = 0.0; A_api._ver_memo[1] = None
OM6 = "a6" + "f" * 62
_book = [{"offer_id": OM6, "maker": MAKER, "poa_locked": 1000.0,
          "want": {"chain": "ethereum", "asset": "ETH", "amount": 0.5, "to": "0xpay"},
          "expires_ts": FTS + 10_000, "state": "open", "fee": {"fee_bp": 0}}]
_rebuilds = {"n": 0}
_orig_store = A_api.ws41_build_store_snapshot
def _count_store(now=None):
    _rebuilds["n"] += 1; return _orig_store(now)
A_api.ws41_build_store_snapshot = _count_store
try:
    # ---- item 1: two identical apply_book polls (which upsert updated/last_open_seen=now every run) do NOT move the
    #      row version and do NOT rebuild on the request path ----
    reset_all(); H.write("DELETE FROM swaps")
    A_api.IX.apply_book(_book, FTS)              # first poll seeds the offer
    A_api.ws41_build_fresh_snapshot()            # publish the enriched snapshot that holds OM6 open
    _bust_ver(); rv0 = A_api._ws41_row_version()
    A_api.IX.apply_book(_book, FTS + 120)        # a later routine poll: same book, updated/last_open_seen bump to now
    _bust_ver(); rv1 = A_api._ws41_row_version()
    check("M6: an identical apply_book poll does not move the row version (updated/last_open_seen excluded)", rv1 == rv0)
    _rebuilds["n"] = 0
    h = TH("/api/v1/swaps"); h._swap_list_pregate()
    served = {r.get("offer_id"): r.get("status") for r in (body_of(h) or [])}
    check("M6: a routine poll serves the offer open and does NOT rebuild from the store on the request path",
          served.get(OM6) == "open" and _rebuilds["n"] == 0)
    # ---- item 1 (background blobs): moving only fetch_log last_ok / the fx blob does not move the row version either ----
    _bust_ver(); rv2, fv2 = A_api._ws41_row_version(), A_api._version()
    H.write("INSERT OR REPLACE INTO fetch_log(endpoint,last_ok,last_err,err,fails) VALUES(?,?,?,?,?)",
            (A_api.C.SWAPS_EP, int(time.time()) + 999, None, None, 0))
    db.put_blob("fx", {"usd": {"ETH": 1234.0}, "m6_nudge": time.time()})
    _bust_ver(); rv3, fv3 = A_api._ws41_row_version(), A_api._version()
    check("M6: a background-only change moves the full version but NOT the row-changing version", fv3 != fv2 and rv3 == rv2)
    _rebuilds["n"] = 0
    h2 = TH("/api/v1/swaps"); h2._swap_list_pregate()
    check("M6: moving only last_ok / the fx blob does not rebuild on the request path", _rebuilds["n"] == 0)
    # ---- item 2: a durable fill is served FILLED (never open) via the serve-time overlay, even within the version cache
    #      window (no rebuild required for the never-open guarantee) ----
    S.record_node_fill(OM6, "f6" + "a" * 62, TAKER, FTS, None)   # version cache still warm from the serve above
    h3 = TH("/api/v1/swaps"); h3._swap_list_pregate()
    served3 = {r.get("offer_id"): r.get("status") for r in (body_of(h3) or [])}
    check("M6: a fill inside the version-cache window is overlaid and served filled, never open", served3.get(OM6) == "filled")
    _bust_ver()
    check("M6: a real fill does advance the row version once the cache clears", A_api._ws41_row_version() != rv3)
    # ---- item 2 (single-flight loser): a cancel lands, the store build is held (slow build), the loser gets the old
    #      snapshot back, yet the overlay never serves the cancelled offer as open ----
    reset_all(); H.write("DELETE FROM swaps")
    OC = "a7" + "f" * 62
    seed(OC, status="open")
    A_api.ws41_build_fresh_snapshot()             # enriched snapshot holds OC open
    H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, updated=? WHERE offer_id=?", ("c7" + "a" * 62, FTS, OC))
    A_api._WS41_STORE_FLIGHT.acquire()            # stand in for a slow in-flight store build: the serve path loses the single-flight
    try:
        hl = TH("/api/v1/swaps"); hl._swap_list_pregate()
        servedl = {r.get("offer_id"): r.get("status") for r in (body_of(hl) or [])}
        check("M6: the single-flight loser never serves a cancelled offer as open", servedl.get(OC) == "cancelled")
        hlo = TH("/api/v1/swaps?status=open"); hlo._swap_list_pregate()
        check("M6: ?status=open from the loser excludes the cancelled offer",
              not any(r.get("offer_id") == OC for r in (body_of(hlo) or [])))
    finally:
        A_api._WS41_STORE_FLIGHT.release()
finally:
    A_api.ws41_build_store_snapshot = _orig_store

# ===================== no dash in this test =====================
check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws41_round2_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS41 round 2 must-fix checks passed")
sys.exit(1 if fails else 0)
