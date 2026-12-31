"""WS52 (poascan #323, flag POASCAN_WS52_RESERVED_BUDGET): bound reserved renders, persist /start across deploys, and
finish the WS50 tx page fallback. Item 5 is optional and uses its OWN flag POASCAN_WS52_EPOCH_RECORDS_STALE.

Both flags are off (unset, "0", "true", anything but "1") by default; off, every response, header, status, cache entry,
thread count, snapshot write and boot order is byte-identical to origin/main. This test runs with the production flags
(WS41..WS47, WS49, WS50, WS51 on, POASCAN_WARM_MAX_AGE_S=3600) and exercises WS52 both off and on:

  Fix 1  each reserved render runs on a worker with a time budget; over budget -> skip this cycle, keep the stale copy,
         bound the outstanding workers, retry next cycle; a late result stores only if newer; single flight preserved.
  Fix 2  a /start render that stores (even after its budget) soon-saves the pin snapshot; load restores it across builds.
  Fix 3  the WS50 light /tx build runs under an analytics deadline; a held analytics pool never makes it wait unbounded,
         and it never 500s (local-copy page, or the not-yet-indexed 503).
  Fix 4  a local-copy /tx page never says Final/Confirmed; local-copy + not-yet-indexed pages are 3x no-store (GET+HEAD);
         the backoff not-yet-indexed page from views.tx() adds the ?address= link.
  Fix 5  (own flag) /api/epoch-records under heavy-busy serves the last stamp 200 + X-Stale + 3 no-store, else today's 503.

In-process with an explicit clock, keyless, no upstream read (POA_BASE unreachable). Serial, one process at a time.
Usage: python3 -I tools/ws52_reserved_budget_and_start_persist_test.py"""
import json, os, re, sys, tempfile, threading, time, urllib.parse

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp()
os.environ.update(
    POASCAN_DB=os.path.join(_tmp, "ws52.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1", POASCAN_WARM_MAX_AGE_S="3600",
    POASCAN_SWAP_V2="1", POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS42_OVERLOAD_RELIEF="1",
    POASCAN_WS43_SWAPS_FRESHNESS="1", POASCAN_WS44_ENRICHED_REBUILD="1", POASCAN_WS45_RESERVATION_CHECKS="1",
    POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1", POASCAN_WS49_FALLBACK_TAKER_CREDIT="1",
    POASCAN_WS50_TX_LOCAL_FALLBACK="1", POASCAN_WS51_WARM_STALE="1",
    POASCAN_PRE_MAINNET_HARDENING="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
    POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
)
# small budget so the over-budget paths are fast in-process
os.environ["POASCAN_WS52_RESERVED_BUDGET_S"] = "0.3"

from poascan import db as _db, htmlcache as HC, analytics as A, views as V, server as SV, agentapi as AG
from poascan import txlocal as TXL, indexer as I
_db.init()

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def ws52(on):
    if on: os.environ["POASCAN_WS52_RESERVED_BUDGET"] = "1"
    else: os.environ.pop("POASCAN_WS52_RESERVED_BUDGET", None)

def ws52_epoch(on):
    if on: os.environ["POASCAN_WS52_EPOCH_RECORDS_STALE"] = "1"
    else: os.environ.pop("POASCAN_WS52_EPOCH_RECORDS_STALE", None)

NOSTORE = ("Cache-Control", "CDN-Cache-Control", "Cloudflare-CDN-Cache-Control")

# ------------------------------------------------------------------ flag readers (fail-closed, exact "1", independent)
ws52(True)
check("WS52 flag on only for exact '1'", HC.ws52_on() is True and SV._ws52_srv() is True and V._ws52() is True)
for v in ("0", "true", "2", "on", "", "yes"):
    os.environ["POASCAN_WS52_RESERVED_BUDGET"] = v
    check(f"WS52 flag off for {v!r}", HC.ws52_on() is False and SV._ws52_srv() is False and V._ws52() is False)
ws52(True)
ws52_epoch(False)
check("epoch flag independent + off by default (WS52 on)", SV._ws52_epoch_srv() is False)
ws52_epoch(True); check("epoch flag on only for exact '1'", SV._ws52_epoch_srv() is True)
for v in ("0", "true", "2", ""):
    os.environ["POASCAN_WS52_EPOCH_RECORDS_STALE"] = v
    check(f"epoch flag off for {v!r}", SV._ws52_epoch_srv() is False)
ws52_epoch(False)

check("budget override clamp: default 10, override, >30 clamps to 30, bad -> default", (
    (lambda: (os.environ.__setitem__("POASCAN_WS52_RESERVED_BUDGET_S", ""), HC._ws52_reserved_budget_s())[1])() == 10.0
    and (lambda: (os.environ.__setitem__("POASCAN_WS52_RESERVED_BUDGET_S", "5"), HC._ws52_reserved_budget_s())[1])() == 5.0
    and (lambda: (os.environ.__setitem__("POASCAN_WS52_RESERVED_BUDGET_S", "99"), HC._ws52_reserved_budget_s())[1])() == 30.0
    and (lambda: (os.environ.__setitem__("POASCAN_WS52_RESERVED_BUDGET_S", "-1"), HC._ws52_reserved_budget_s())[1])() == 10.0
    and (lambda: (os.environ.__setitem__("POASCAN_WS52_RESERVED_BUDGET_S", "abc"), HC._ws52_reserved_budget_s())[1])() == 10.0))
os.environ["POASCAN_WS52_RESERVED_BUDGET_S"] = "0.3"

# ------------------------------------------------------------------ Fix 1: reserved render over budget
def reset_hc():
    HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0
    HC._ws51_refresh_at.clear(); HC._ws51_foreign.clear(); HC._ws51_reserved.clear()
    with HC._ws52_lock: HC._ws52_outstanding.clear()
    with HC._lock: HC._inflight.clear()
    HC._ws51_loaded[0] = True; HC._ws51_last_persist[0] = 0.0; HC._last_persist[0] = 0.0

reset_hc()
seg = lambda: None
K_START = HC.key("/start", {}, None, False)
HC.put(K_START, "<html>OLD-START</html>", now=time.time() - 10_000)   # an existing (expired) /start copy, served stale
calls = {}
gate = threading.Event()
def blocking_render(path, qs):
    calls[path] = calls.get(path, 0) + 1
    if path == "/start":
        gate.wait(5.0); return "<html>LATE-START</html>"
    time.sleep(0.01); return f"<html>{path}</html>"

t0 = time.time()
did = HC._ws52_reserved_render_budgeted(blocking_render, seg, "/start", None)
elapsed = time.time() - t0
check("over-budget /start returns False within ~the budget (loop not blocked)", did is False and elapsed < 1.2)
check("over-budget /start is tracked as outstanding (<= 1 per path)", "/start" in HC._ws52_outstanding)
check("the stale /start copy is left in place during the stuck render", HC.last(K_START) == "<html>OLD-START</html>")

# the OTHER reserved pages still render in this cycle while /start is stuck
for p in ("/", "/chain", "/chain/txs", "/about", "/agents"):
    HC._ws52_reserved_render_budgeted(blocking_render, seg, p, None)
check("every other reserved page rendered while /start is over budget",
      all(HC.last(HC.key(p, {}, None, False)) == f"<html>{p}</html>" for p in ("/", "/chain", "/chain/txs", "/about", "/agents")))

# the snapshot is written from the copies already available, even while /start is still over budget
n = HC.persist_pins(force=True)
blob, _ = _db.get_blob(HC.PIN_BLOB)
saved = [e["k"][0] for e in blob["pins"]]
check("snapshot written from available copies while /start stuck", n >= 5 and "/" in saved and "/chain" in saved and "/about" in saved)

# a stored /start is still served stale with X-Stale and the three no-store headers (WS51 serve path, under WS52 flags)
check("stored /start served stale while stuck", HC.ws51_is_stale(K_START) is True)
class _FakeH:
    def send(self, *a, **k): pass
sh = SV.H._ws51_stale_headers(_FakeH(), 123)
check("stale /start headers: X-Stale true + all three no-store", sh.get("X-Stale") == "true" and all(sh.get(h) == "no-store" for h in NOSTORE))

# release the stuck render later: it finished with an OLD logical time, so it must NOT replace a NEWER copy stored meanwhile
HC.put(K_START, "<html>NEWER-START</html>", now=time.time())   # a fresher copy arrived during the block
gate.set(); time.sleep(0.4)
check("a late over-budget render does not replace a newer copy", HC.last(K_START) == "<html>NEWER-START</html>")
check("the outstanding slot is released after the late render settles", "/start" not in HC._ws52_outstanding)
check("the stuck key rendered exactly once (single flight, no duplicate)", calls.get("/start") == 1)

# a late success on a key with NO newer copy does store (store-if-newer), and clears inflight
reset_hc()
K_AG = HC.key("/agents", {}, None, False)
gate2 = threading.Event()
def block_agents(path, qs):
    calls[path] = calls.get(path, 0) + 1
    gate2.wait(5.0); return "<html>LATE-AGENTS</html>"
HC._ws52_reserved_render_budgeted(block_agents, seg, "/agents", None)
check("/agents over budget, no copy yet", HC.last(K_AG) is None and "/agents" in HC._ws52_outstanding)
gate2.set(); time.sleep(0.4)
check("a late success with no newer copy stores the result", HC.last(K_AG) == "<html>LATE-AGENTS</html>")

# ------------------------------------------------------------------ Fix 1: multiple reserved pages stuck + caps
reset_hc(); calls.clear()
g3 = threading.Event()
def block_all(path, qs):
    calls[path] = calls.get(path, 0) + 1
    g3.wait(5.0); return f"<html>{path}</html>"
HC._ws52_reserved_render_budgeted(block_all, seg, "/start", None)
HC._ws52_reserved_render_budgeted(block_all, seg, "/", None)
check("two stuck renders -> both outstanding (<= 2 total)", HC._ws52_outstanding == {"/start", "/"})
before = dict(calls)
HC._ws52_reserved_render_budgeted(block_all, seg, "/chain", None)   # cap (2) reached -> no new worker
check("outstanding cap stops a 3rd new worker", HC._ws52_outstanding == {"/start", "/"} and calls.get("/chain", 0) == before.get("/chain", 0))
# a 2nd render of a key whose over-budget render is still running is not started (single flight / per-path cap)
HC._ws52_reserved_render_budgeted(block_all, seg, "/start", None)
check("no duplicate render of a key still in flight", calls.get("/start") == 1)
g3.set(); time.sleep(0.5)
check("after release the outstanding set drains", len(HC._ws52_outstanding) == 0)

# ------------------------------------------------------------------ Fix 1/2: reserved_loop end to end + cold boot snapshot
reset_hc()
_db.put_blob(HC.PIN_BLOB, {"v": 1, "saved_at": 0, "build": HC._build_id(), "pins": []})
rendered = []
rlock = threading.Lock()
def quick_render(path, qs):
    with rlock: rendered.append(path)
    time.sleep(0.01); return f"<html>{path}</html>"
stop = threading.Event()
_save_every = HC.WARM_EVERY; HC.WARM_EVERY = 0.2
rt = threading.Thread(target=lambda: HC.reserved_loop(quick_render, seg, stop), daemon=True); rt.start()
for _ in range(200):
    if all(HC.last(HC.key(p, {}, None, False)) is not None for p in HC.RESERVED_PATHS): break
    time.sleep(0.05)
stop.set(); time.sleep(0.3)
HC.WARM_EVERY = _save_every
check("budgeted reserved_loop renders /start and / first (cold boot)", rendered[:2] == ["/start", "/"] and set(HC.RESERVED_PATHS) <= set(rendered))
check("cold boot wrote a pin snapshot that includes /start (fix 2)", HC._ws51["snapshot_writes"] >= 1 and "/start" in [e["k"][0] for e in _db.get_blob(HC.PIN_BLOB)[0]["pins"]])

# persist /start across a build change: load_pins restores it stale (foreign), original ts kept
_save_build = HC._build_id
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear()
HC._build_id = lambda: "sha:OTHERBUILD52"
loaded = HC.load_pins()
HC._build_id = _save_build
check("load_pins restores /start from a previous build, served stale (persist across deploy)",
      HC.last(K_START) is not None and K_START in HC._ws51_foreign and HC.ws51_is_stale(K_START) is True)

# a checkpoint before this process renders /start does not erase a previously saved /start
_db.put_blob(HC.PIN_BLOB, {"v": 1, "saved_at": time.time() - 5, "build": HC._build_id(),
                           "pins": [{"k": HC._key_to_list(K_START), "ts": time.time() - 10, "html": "<html>PREV-START</html>"}]})
HC._pin.clear(); HC._c.clear(); HC._bytes[0] = 0; HC._ws51_foreign.clear(); HC._ws51_last_persist[0] = 0.0
HC.persist_pins(force=True)
check("a checkpoint before rendering /start keeps the previous /start (fix 2)",
      "/start" in [e["k"][0] for e in _db.get_blob(HC.PIN_BLOB)[0]["pins"]])

# ------------------------------------------------------------------ flag off: reserved render is the inline WS51 path (no worker, byte-identical)
ws52(False)
reset_hc()
did_off = HC._reserved_render_one(quick_render, seg, "/about", None)
check("flag off: _reserved_render_one renders inline (WS51 path), stored, no ws52 worker spawned",
      did_off is True and HC.last(HC.key("/about", {}, None, False)) == "<html>/about</html>"
      and not any(t.name == "ws52reserved" and t.is_alive() for t in threading.enumerate()))
ws52(True)

# ------------------------------------------------------------------ local tx seeding (for fix 3 / fix 4)
FILL = "7d33c81033ccfecd4b59f99abbc17fb63bf2465fd0b103a051689abfb1a6fd7d"
OFFER = "940bf9e9f329243c33b76d86492e8851616015c29aeeaca675c1a243dbdbac03"
MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FILL_TS = int(time.time()) - 600

def reset_swaps():
    for t in ("swaps", "swap_node_fills", "swap_events", "txs", "tx_detail"):
        _db.write(f"DELETE FROM {t}")

def put_offer_final():
    _db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, fill_txid, fill_ts, "
              "cancel_txid, fee_bp, created_ts, last_open_seen, updated, node_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (OFFER, MAKER, 4057874.618697, "solana", "sol", 10.0, "filled", TAKER, FILL, FILL_TS, None, 100, FILL_TS - 60, FILL_TS - 60, FILL_TS, None))
    _db.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", (FILL, OFFER, "swap-fill", TAKER, FILL_TS, json.dumps({"offer": OFFER, "v": 2}), 1, int(time.time()), 0, FILL_TS))

# pause controls (halted)
I.route_open = lambda rid="tx_lookup": False
I.halted = lambda tpl, now=None: {"text": "halted", "until": int(time.time()) + 3600}
I.halt_notice = lambda tpl, data="indexed", as_of=None, now=None: "tx lookup paused"

reset_swaps(); put_offer_final()
lr_final = TXL.local_tx(FILL)
check("seeded a FINAL local tx record", isinstance(lr_final, dict) and lr_final.get("final") and lr_final.get("confirmation") == "final")

# ------------------------------------------------------------------ Fix 4: finality wording (local-copy page never says Final/Confirmed)
page_on = V.ws52_tx_local_page(FILL, lr_final)
check("WS52 local-copy page: neither 'Final' nor 'Confirmed' even on a final local record", "Final" not in page_on and "Confirmed" not in page_on and "Unconfirmed" in page_on)
check("WS52 local-copy page still shows the Stale banner + local source", "Stale" in page_on and "local index" in page_on)
ws52(False)
page_off = V.ws50_tx_local_page(FILL, lr_final)
check("flag off: a final local record keeps the WS50 'Final (local copy)' label (byte-identical)", "Final (local copy)" in page_off)
ws52(True)

# ------------------------------------------------------------------ Fix 3/4: server light path (FakeReq), headers + deadline
class Hdrs(dict):
    def get(self, k, d=None): return dict.get(self, k, d)
class FakeReq:
    def __init__(self, path, headers=None, cmd="GET"):
        self.command = cmd; self.path = path; self.headers = Hdrs(headers or {}); self.sent = None
    def _path_only(self): return self.path.split("?")[0]
    def _norm(self): return self._path_only()
    def _cf_origin_reject(self): return False
    def _key_guard_reject(self): return False
    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None, pre=None):
        self.sent = (code, body if isinstance(body, str) else str(body), extra or {}); return None
FakeReq._ws50_tx_page_light = SV.H._ws50_tx_page_light
FakeReq._ws50_page_address = SV.H._ws50_page_address
FakeReq._WS50_TX_RX = SV.H._WS50_TX_RX

def light(path, headers=None, cmd="GET"):
    fr = FakeReq(path, headers, cmd); handled = fr._ws50_tx_page_light(); return handled, fr.sent

reset_swaps(); put_offer_final()
for cmd in ("GET", "HEAD"):
    handled, sent = light("/tx/" + FILL, cmd=cmd)
    hd = sent[2] if sent else {}
    check(f"[{cmd}] light local-copy page: 200, X-Stale, all three no-store, never max-age=30",
          handled and sent[0] == 200 and sent[2].get("X-Stale") == "true" and all(hd.get(h) == "no-store" for h in NOSTORE) and "max-age=30" not in json.dumps(hd))
    check(f"[{cmd}] light local-copy page never says Final/Confirmed", "Final" not in sent[1] and "Confirmed" not in sent[1])

reset_swaps()
UNKNOWN = "a" * 64
for cmd in ("GET", "HEAD"):
    handled, sent = light("/tx/" + UNKNOWN, cmd=cmd)
    hd = sent[2] if sent else {}
    check(f"[{cmd}] light not-yet-indexed page: 503, Retry-After 60, all three no-store, never max-age=30",
          handled and sent[0] == 503 and sent[2].get("Retry-After") == "60" and all(hd.get(h) == "no-store" for h in NOSTORE) and "max-age=30" not in json.dumps(hd))

# analytics pool held + stale cache: the build must return within the deadline and never 500 (not raise), both local + unknown
_sv = V.WS52_LIGHT_DEADLINE_S; V.WS52_LIGHT_DEADLINE_S = 0.3
_stale = time.time() - 10_000
# seed stale analytics values so the bounded wait serves them without a slot (the production shape: values are cached,
# the outage was the UNBOUNDED wait, not missing data). feeds/status/health get a stale empty projection (their readers
# in status_pill guard against a missing shape); freshness gets the neutral shell dict; forum_names an empty map.
with A._lock:
    for kname in ("feeds", "status", "health"):
        A._cache[(kname, A.S.selected())] = (_stale, {})
    A._cache[("freshness", A.S.selected())] = (_stale, dict(V._WS52_FRESH_FALLBACK))
    A._cache[("forum_names", A.S.selected())] = (_stale, {})
h1 = A._heavy.acquire(blocking=False); h2 = A._heavy.acquire(blocking=False)   # hold the whole heavy pool
try:
    reset_swaps(); put_offer_final()
    t0 = time.time(); raised = None
    try: handled, sent = light("/tx/" + FILL)
    except Exception as e: raised, handled, sent = e, None, None
    dt_local = time.time() - t0
    check("analytics pool held: light local-copy page returns within the deadline, 200, never 500",
          raised is None and handled and sent[0] == 200 and dt_local < 3.0)
    reset_swaps()
    t0 = time.time(); raised = None
    try: handled, sent = light("/tx/" + UNKNOWN)
    except Exception as e: raised, handled, sent = e, None, None
    check("analytics pool held: light not-yet-indexed 503 returns within the deadline, never 500",
          raised is None and handled and sent[0] == 503 and (time.time() - t0) < 3.0)
finally:
    if h1: A._heavy.release()
    if h2: A._heavy.release()
    V.WS52_LIGHT_DEADLINE_S = _sv

# light_deadline sets and restores the absolute thread-local deadline
_prev = getattr(A._fast, "until", None)
with A.light_deadline(1.0):
    check("light_deadline sets _fast.until", getattr(A._fast, "until", None) is not None)
check("light_deadline restores _fast.until on exit", getattr(A._fast, "until", None) == _prev)

# ------------------------------------------------------------------ Fix 4: backoff address link via views.tx() (?address= passed through)
V.REQ.qs = {}
check("_ws52_tx_page_address: no address known -> None", V._ws52_tx_page_address(UNKNOWN) is None)
V.REQ.qs = {"address": [TAKER]}
check("_ws52_tx_page_address: valid ?address= -> that address", V._ws52_tx_page_address(UNKNOWN) == TAKER)
V.REQ.qs = {"address": ["poa1BAD!!!"]}
check("_ws52_tx_page_address: malformed ?address -> None", V._ws52_tx_page_address(UNKNOWN) is None)

# drive views.tx() on the BACKOFF path (not halted): it must pass the ?address= through to the not-yet-indexed page
_save_hard = os.environ.get("POASCAN_PRE_MAINNET_HARDENING")
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"   # drive the plain tx() read path (no cap_upstream); WS50/WS52 branch unchanged
I.halted = lambda tpl, now=None: None       # backoff, not halted
I.route_open = lambda rid="tx_lookup": True
_orig_gtd = I.get_tx_detail
def _busy_gtd(t, node=True, allow_fetch=True):
    if allow_fetch is False: return None
    raise I.Busy("backing off")
I.get_tx_detail = _busy_gtd
reset_swaps()
try:
    V.REQ.qs = {"address": [TAKER]}
    r = V.tx(UNKNOWN)
    ok_link = isinstance(r, tuple) and r[0] == 503 and ("/address/" + TAKER) in r[1]
    check("backoff views.tx(): valid ?address= -> the 503 page links to that address", ok_link)
    V.REQ.qs = {"address": ["poa1BAD!!!"]}
    r = V.tx(UNKNOWN)
    check("backoff views.tx(): malformed ?address -> no link", isinstance(r, tuple) and r[0] == 503 and "/address/" not in r[1])
    V.REQ.qs = {}
    r = V.tx(UNKNOWN)
    check("backoff views.tx(): no address -> no link, exact message kept", isinstance(r, tuple) and r[0] == 503 and "/address/" not in r[1] and "Still being indexed" in r[1])
finally:
    I.get_tx_detail = _orig_gtd; V.REQ.qs = {}
    if _save_hard is not None: os.environ["POASCAN_PRE_MAINNET_HARDENING"] = _save_hard
    I.halted = lambda tpl, now=None: {"text": "halted", "until": int(time.time()) + 3600}
    I.route_open = lambda rid="tx_lookup": False

# external referer is ignored on the server light path (_ws50_page_address): same-origin only
reset_swaps()
_, sent = light("/tx/" + UNKNOWN, {"Host": "poascan.io", "Referer": "https://evil.example/address/" + TAKER})
check("light path: external Referer is ignored (no address link)", sent and ("/address/" + TAKER) not in sent[1])
_, sent = light("/tx/" + UNKNOWN, {"Host": "poascan.io", "Referer": "https://poascan.io/address/" + TAKER})
check("light path: same-origin Referer gives the address link", sent and ("/address/" + TAKER) in sent[1])

# ------------------------------------------------------------------ Fix 5 (optional, own flag): epoch-records stale shed
class RecH:
    def __init__(self, path="/api/epoch-records", cmd="GET"):
        self.command = cmd; self.path = path; self.headers = Hdrs({}); self.sent = None
    def _path_only(self): return self.path.split("?")[0]
    def _norm(self): return self._path_only()
    def send(self, status, body=b"", ct="application/json", extra=None):
        self.sent = (status, body if isinstance(body, str) else str(body), ct, extra or {}); return None
RecH._ws52_epoch_records_stale = SV.H._ws52_epoch_records_stale

BODY = json.dumps([{"epoch": 180}, {"epoch": 181}])
MH = {"X-API-Version": "1", "X-Fetched-At": "2026-12-31T04:55:00Z", "X-Stale": "false"}
ws52_epoch(True)
SV._WS52_EPOCH_LAST[0] = (BODY, dict(MH))
for cmd in ("GET", "HEAD"):
    rh = RecH(cmd=cmd); served = rh._ws52_epoch_records_stale()
    st, body, ct, hd = rh.sent
    check(f"[{cmd}] epoch-records stale shed: 200 last body, X-Stale, 3 no-store, original fetched_at kept",
          served and st == 200 and body == BODY and hd.get("X-Stale") == "true" and all(hd.get(h) == "no-store" for h in NOSTORE)
          and hd.get("X-Fetched-At") == MH["X-Fetched-At"] and "max-age" not in json.dumps(hd))
check("epoch-records stale shed does not mutate the stored stamp", SV._WS52_EPOCH_LAST[0][1]["X-Stale"] == "false")
# a paged / from read keeps the 503 (no stored copy for it)
rh = RecH(path="/api/epoch-records?from=5"); check("epoch-records paged read falls through to 503 (not served stale)", rh._ws52_epoch_records_stale() is False)
# no stored copy -> fall through to today's 503
SV._WS52_EPOCH_LAST[0] = None
rh = RecH(); check("epoch-records no stored copy -> 503 fall-through", rh._ws52_epoch_records_stale() is False)
# flag off: epoch-records shedding stays byte-identical even with WS52 on
ws52_epoch(False)
check("epoch flag off: shed interception never runs (byte-identical)", SV._ws52_epoch_srv() is False)

# capture: records() remembers the last full body only when the epoch flag is on
class RecCap:
    def __init__(self): self.sent = None; self.headers = Hdrs({}); self.path = "/api/v1/epoch-records"
    def send(self, status, body=b"", ct="application/json", extra=None): self.sent = (status, body, ct, extra or {}); return None
    def _seg_explicit(self): return False
    cond = SV.H.cond
    records = SV.H.records
    _ws51_meta_busy = SV.H._ws51_meta_busy
AG._META[1] = dict(api_version="1", source_height=10, checkpoint=9, epoch=2, node_as_of="t", fetched_at="2026-12-31T05:00:00Z", stale=False)
AG._META[0] = time.time()
ws52_epoch(False); SV._WS52_EPOCH_LAST[0] = None
RecCap().records("/api/epoch-records", {}, "json")
check("epoch flag off: records() does NOT capture a last body (byte-identical)", SV._WS52_EPOCH_LAST[0] is None)
ws52_epoch(True)
RecCap().records("/api/epoch-records", {}, "json")
check("epoch flag on: records() captures the last full body for the shed", SV._WS52_EPOCH_LAST[0] is not None and isinstance(SV._WS52_EPOCH_LAST[0][0], (str, bytes)))
ws52_epoch(False); SV._WS52_EPOCH_LAST[0] = None

# ------------------------------------------------------------------ flag off byte-identical spot checks
ws52(False)
check("flag off: _ws52_page_live == A.freshness() (no light thread-local)", V._ws52_page_live() == A.freshness())
check("flag off: _ws50_label keeps Final (local copy) for a final record", V._ws50_label({"final": 1, "confirmation": "final"}) == "Final (local copy)")
ws52(True)
check("flag on: _ws50_label is Unconfirmed for a final record", V._ws50_label({"final": 1, "confirmation": "final"}) == "Unconfirmed")

# ------------------------------------------------------------------ no em or en dash in the WS52 source or this test
_src = "".join(open(os.path.join(ROOT, "poascan", f), encoding="utf-8").read() for f in ("htmlcache.py", "analytics.py", "views.py", "server.py")) + open(__file__, encoding="utf-8").read()
check("no em or en dash in the touched source or this test", not re.search("[\u2013\u2014]", _src))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS52 reserved-budget / start-persist / tx-page checks passed")
sys.exit(1 if fails else 0)
