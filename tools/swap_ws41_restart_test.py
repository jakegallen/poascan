"""WS41 "swaps reads serve promptly after a restart", behind POASCAN_WS41_RESTART_SWAPS (on only for exact "1").

Drives the ACTUAL read paths through a socketless handler (the list pregate, the prebuilt full-list snapshot, the boot
warm, the local-facts status and the cold page budget), all local and off-network, so it would catch the same class of
bug the WS37/WS38 reviews found (an unexported function silently never reached). Addendum 1 is folded in: the full
unpaginated list is served as ONE prebuilt serialized snapshot, and last_open_seen is preserved on every path.

Proves:
  1. Flag off: the list pregate, the boot warm and the cold page budget are no-ops, and a cold status is the unknown body
     (byte-identical to origin/main).
  2. (addendum) Flag on, cold cache, all heavy slots held: the FULL unpaginated /api/swaps and /api/v1/swaps, and
     /api/v1/swaps?limit=5, return 200 from the store marked stale within the slot wait budget; the full list returns
     every row; repeated full-list requests serve the SAME prebuilt snapshot without rebuilding or reserializing it.
  3. Filtered and paged cold reads return the filtered page; a bad param is a 400.
  4. A filled or cancelled offer is never shown open from the store-built list.
  5. Boot warms the list before the HTML warm loop and chart warm, and records swaps_list_warm.
  6. Status after a restart reports availability from local facts without waiting on the market block, and never reports
     available from an unknown copy.
  7. Concurrent cold list reads cause ONE store build (single-flight).
  8. A cold /chain/txs and / render past the budget releases the caller with the stored page marked stale (or the busy
     card), and the background render fills the cache.
  9. No new upstream calls on the cold list path (counted, asserted zero).
  plus last_open_seen preserved identically on the fresh full list, the previous-snapshot full list and the local-store
  full list.

No network, temp database. Run: PYTHONPATH=sdk/python python3 tools/swap_ws41_restart_test.py"""
import email.message, importlib, json, os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws41.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW
from poascan.swap import store as S, hoststatus as HS
A = importlib.import_module("poascan.swap.api")
IX = importlib.import_module("poascan.indexer")
GD = SV.GD

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

def on():  os.environ["POASCAN_WS41_RESTART_SWAPS"] = "1"
def off(): os.environ["POASCAN_WS41_RESTART_SWAPS"] = "0"

# The background enriched refresh (kicked when a stale snapshot is served) reads S.swaps_all / enrich / the upstream
# client, which would confound the build and upstream counters below. Replace the kick with a counting stub that starts
# NO thread, so the counters are deterministic and the kick itself is still observable.
_kick = {"n": 0}
A.ws41_kick_refresh = lambda now=None: _kick.__setitem__("n", _kick["n"] + 1)

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FTS = 1_900_000_000
LOS = FTS - 500   # a distinct stored last_open_seen the addendum requires preserved on every path

def seed(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS + 10_000, created_ts=FTS - 100, status="open", taker=None, fill_txid=None,
               fill_ts=None, ext_ref=None, last_open_seen=LOS, updated=FTS)
    row.update(k)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))), tuple(row.values()))

def reset_all():
    try: A._rc.clear()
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

# ===================== 1. flag off: every new path is a no-op (byte-identical) =====================
off()
reset_all()
H.write("DELETE FROM swaps")
seed("1" + "f" * 63, status="open")
hoff = TH("/api/swaps")
check("1 off: list pregate is a no-op (no send, falls through)", hoff._swap_list_pregate() is False and not hoff.sent)
check("1 off: _ws41_srv() is False", SV._ws41_srv() is False)
ph_off = {}
SV._boot_warm_swaps(ph_off)
check("1 off: boot warm records NO swaps_list_warm phase (boot order byte-identical)", "swaps_list_warm" not in ph_off)
check("1 off: no snapshot is published", SW.ws41_snapshot() is None)
HS.reset()
st_off = HS.serve()
check("1 off: a cold status is the unknown body (available false, state unknown)",
      st_off.get("available") is False and st_off.get("state") == "unknown")
on()

# ===================== 2 (addendum). cold cache, all heavy slots held: FULL list + limit=5 from store, stale =====================
on()
reset_all()
H.write("DELETE FROM swaps")
N = 7
for i in range(N):
    seed(("2%01x" % i) + "f" * 62, status="open", want=0.5 + i)
drained = 0
while GD.slots.acquire(blocking=False):
    drained += 1
try:
    t0 = time.time()
    hfull = TH("/api/swaps")
    served = hfull._swap_list_pregate()
    dt = time.time() - t0
    bfull = body_of(hfull)
    check("2: FULL /api/swaps served 200 from store, stale, within the slot wait budget (no slot held)",
          served is True and hfull.sent[-1][0] == 200 and dt < 2.0 and hdr_of(hfull).get("X-Stale") == "true"
          and hdr_of(hfull).get("X-POAScan-Copy") == "store" and "X-POAScan-Copy-Age" in hdr_of(hfull))
    check("2: the full list returns EVERY row", isinstance(bfull, list) and len(bfull) == N)
    hv1 = TH("/api/v1/swaps")
    check("2: FULL /api/v1/swaps served 200 (v1 alias), every row", hv1._swap_list_pregate() is True
          and hv1.sent[-1][0] == 200 and isinstance(body_of(hv1), list) and len(body_of(hv1)) == N)
    hlim = TH("/api/v1/swaps?limit=5")
    check("2: /api/v1/swaps?limit=5 served 200 from store, stale, 5 rows", hlim._swap_list_pregate() is True
          and hlim.sent[-1][0] == 200 and len(body_of(hlim)) == 5 and hdr_of(hlim).get("X-Stale") == "true")
    check("2: serving a stale store snapshot kicks a background refresh", _kick["n"] >= 1)
    # repeated full-list requests serve the SAME prebuilt snapshot without rebuilding or reserializing it
    snap1 = SW.ws41_snapshot()
    _builds = {"n": 0}
    _orig_pub = A._ws41_publish
    def _count_pub(rows, enriched, source, _o=_orig_pub):
        _builds["n"] += 1; return _o(rows, enriched, source)
    A._ws41_publish = _count_pub
    try:
        for _ in range(4):
            hr = TH("/api/swaps"); hr._swap_list_pregate()
        snap2 = SW.ws41_snapshot()
        check("2: repeated full-list requests reuse the prebuilt snapshot (no rebuild, no reserialize)",
              _builds["n"] == 0 and snap2["ts"] == snap1["ts"] and snap2["body"] == snap1["body"])
        check("2: the served full body IS the prebuilt serialized body (not re-serialized per request)",
              body_of(hr) == json.loads(snap1["body"]))
    finally:
        A._ws41_publish = _orig_pub
finally:
    for _ in range(drained):
        GD.slots.release()

# ===================== 3. filtered and paged cold reads; a bad param is a 400 =====================
on()
reset_all()
H.write("DELETE FROM swaps")
seed("3a" + "f" * 62, status="open", want=0.5)
seed("3b" + "f" * 62, status="filled", fill_txid="f3" + "a" * 62, taker=TAKER, fill_ts=FTS, node_state="filled")
seed("3c" + "f" * 62, status="open", want=0.9)
hopen = TH("/api/swaps?status=open"); hopen._swap_list_pregate()
bopen = body_of(hopen)
check("3: status=open returns only open rows", isinstance(bopen, list) and all(r.get("status") == "open" for r in bopen) and len(bopen) == 2)
hpage = TH("/api/swaps?offset=1&limit=1"); hpage._swap_list_pregate()
check("3: offset/limit page returns one row", isinstance(body_of(hpage), list) and len(body_of(hpage)) == 1)
hbad = TH("/api/swaps?status=bogus"); hbad._swap_list_pregate()
check("3: a bad status is a 400", hbad.sent and hbad.sent[-1][0] == 400)
hbad2 = TH("/api/swaps?limit=abc"); hbad2._swap_list_pregate()
check("3: a bad limit is a 400", hbad2.sent and hbad2.sent[-1][0] == 400)

# ===================== 4. a filled/cancelled offer is never shown open from the store-built list =====================
on()
reset_all()
H.write("DELETE FROM swaps")
OF = "4f" + "f" * 62
OC = "4c" + "f" * 62
seed(OF, status="filled", fill_txid="f4" + "a" * 62, taker=TAKER, fill_ts=FTS, node_state="filled")
seed(OC, status="cancelled", cancel_txid="c4" + "a" * 62, cancel_ts=FTS)
hopen4 = TH("/api/swaps?status=open"); hopen4._swap_list_pregate()
b4 = body_of(hopen4)
check("4: the filled offer is not in status=open from the store list", not any(r.get("offer_id") == OF for r in b4))
check("4: the cancelled offer is not in status=open from the store list", not any(r.get("offer_id") == OC for r in b4))
hall4 = TH("/api/swaps"); hall4._swap_list_pregate()
served4 = {r.get("offer_id"): r.get("status") for r in body_of(hall4)}
check("4: the full store list shows the offers filled/cancelled, never open", served4.get(OF) == "filled" and served4.get(OC) == "cancelled")

# ===================== 5. boot warms the list before the HTML warm loop + records swaps_list_warm =====================
on()
reset_all()
H.write("DELETE FROM swaps")
seed("5" + "f" * 63, status="open")
SV._SWAP_LASTGOOD.clear()
ph5 = {}
SV._boot_warm_swaps(ph5)
snap5 = SW.ws41_snapshot()
check("5: boot warm records the swaps_list_warm phase", "swaps_list_warm" in ph5)
check("5: boot warm publishes the store snapshot (stale, source store)", snap5 is not None and snap5["source"] == "store" and snap5["enriched"] is False)
check("5: boot warm populates _SWAP_LASTGOOD for /api/swaps", SV._SWAP_LASTGOOD.get("/api/swaps") is not None)
src = open(os.path.join(ROOT, "poascan/server.py"), encoding="utf-8").read()
i_warm = src.find("_boot_warm_swaps(ph)")
i_html = src.find('name="htmlwarm"')
i_chart = src.find('timed("chart_start"')
check("5: main() warms the swaps list BEFORE the HTML warm loop and chart warm",
      0 < i_warm < i_html and 0 < i_warm < i_chart)

# ===================== 6. status from local facts without waiting on the market block =====================
on()
HS.reset()
db.put_blob("swap_writes", {"state": "open", "checked_at": int(time.time())})   # a fresh OK write probe (local blob)
# prove serve() does not run the market computation on the cold path
_extra_calls = {"n": 0}
_orig_extra = HS._extra
HS._extra = lambda now=None: (_extra_calls.__setitem__("n", _extra_calls["n"] + 1), {})[1]
_mkt_calls = {"n": 0}
from poascan.swap import market as MK
_orig_mkt = MK.swap_status_api
MK.swap_status_api = lambda: (_mkt_calls.__setitem__("n", _mkt_calls["n"] + 1), {})[1]
_orig_refresh = HS.refresh_bg
HS.refresh_bg = lambda now=None: None   # no background build during the assertion
try:
    st6 = HS.serve()
    check("6: a cold status reports available true from local write facts (not the unknown body)",
          st6.get("available") is True and st6.get("state") == "available")
    check("6: the cold status did NOT run the market computation (swap_status_api / _extra)",
          _mkt_calls["n"] == 0 and _extra_calls["n"] == 0)
    # never available from an unknown copy: with no write blob, write route is UNKNOWN -> available false
    db.put_blob("swap_writes", {})
    HS.reset()
    st6b = HS.serve()
    check("6: never reports available from an unknown copy (no fresh write read -> available false)",
          st6b.get("available") is False and st6b.get("state") != "available")
finally:
    HS._extra = _orig_extra; MK.swap_status_api = _orig_mkt; HS.refresh_bg = _orig_refresh
    db.put_blob("swap_writes", {"state": "open", "checked_at": int(time.time())})

# ===================== 7. concurrent cold list reads cause ONE store build (single-flight) =====================
on()
reset_all()
H.write("DELETE FROM swaps")
for i in range(5):
    seed(("7%01x" % i) + "f" * 62, status="open")
_calls = {"n": 0}
_orig_all = S.swaps_all
def _count_all(*a, **k):
    _calls["n"] += 1; time.sleep(0.05); return _orig_all(*a, **k)
S.swaps_all = _count_all
try:
    ths = [TH("/api/swaps") for _ in range(6)]
    workers = [threading.Thread(target=h._swap_list_pregate) for h in ths]
    for w in workers: w.start()
    for w in workers: w.join()
    check("7: concurrent cold list reads cause exactly ONE store build (single-flight)", _calls["n"] == 1)
    check("7: every concurrent caller still answered 200", all(h.sent and h.sent[-1][0] == 200 for h in ths))
finally:
    S.swaps_all = _orig_all

# ===================== 8. cold /chain/txs and / past the budget: stale copy or busy card, bg render fills cache =====================
on()
HC = SV.HC
_orig_render = HC.render
_orig_last = HC.last
_orig_last_disk = HC.last_on_disk
_orig_pin_exp = HC.warm_pin_expired
_orig_budget = SV._WS41_PAGE_BUDGET_S
_orig_enabled = HC.ENABLED
SV._WS41_PAGE_BUDGET_S = 0.3
HC.ENABLED = True
_render_done = {"n": 0}
def _slow_render(*a, **k):
    time.sleep(1.0); _render_done["n"] += 1; return "FRESHPAGE"
try:
    # (a) a stored last-good page exists -> serve it marked stale within the budget; bg render finishes and fills cache
    HC.render = _slow_render
    HC.last = lambda k: "STALEPAGE"
    HC.warm_pin_expired = lambda k: False
    HC.last_on_disk = lambda k: None
    h8 = TH("/chain/txs")
    t0 = time.time(); h8._cold_page_budgeted(); dt = time.time() - t0
    hd8 = hdr_of(h8)
    check("8: a cold /chain/txs past the budget serves the stored page marked stale, promptly",
          h8.sent[-1][0] == 200 and h8.sent[-1][1] == "STALEPAGE" and hd8.get("X-Stale") == "true"
          and hd8.get("X-POAScan-Copy") == "last-good" and dt < 0.9)
    time.sleep(1.2)   # let the background render finish
    check("8: the background render ran to completion (fills the cache)", _render_done["n"] >= 1)
    # (b) no stored copy and not warming -> the busy card (503), still within the budget
    HC.last = lambda k: None
    HC.render = _slow_render
    h8b = TH("/")
    t0 = time.time(); h8b._cold_page_budgeted(); dt = time.time() - t0
    check("8: a cold / with no stored copy serves the busy card (503) within the budget",
          h8b.sent[-1][0] == 503 and dt < 0.9)
finally:
    HC.render = _orig_render; HC.last = _orig_last; HC.last_on_disk = _orig_last_disk
    HC.warm_pin_expired = _orig_pin_exp; SV._WS41_PAGE_BUDGET_S = _orig_budget; HC.ENABLED = _orig_enabled

# ===================== 9. no new upstream calls on the cold list path (counted) =====================
on()
reset_all()
H.write("DELETE FROM swaps")
for i in range(4):
    seed(("9%01x" % i) + "f" * 62, status="open")
_up = {"n": 0}
_orig_fetch = IX.fetch
def _count_fetch(*a, **k):
    _up["n"] += 1
    return _orig_fetch(*a, **k)
IX.fetch = _count_fetch
try:
    h9 = TH("/api/swaps"); h9._swap_list_pregate()
    h9b = TH("/api/v1/swaps?limit=3"); h9b._swap_list_pregate()
    check("9: the cold list path made ZERO upstream reads", _up["n"] == 0 and h9.sent[-1][0] == 200)
finally:
    IX.fetch = _orig_fetch

# ===================== last_open_seen preserved on fresh / previous-snapshot / local-store full lists =====================
on()
reset_all()
H.write("DELETE FROM swaps")
OLS = "10" + "f" * 62
seed(OLS, status="open", last_open_seen=LOS)
# local-store full list
store_snap = SW.ws41_build_store_snapshot()
r_store = next((r for r in store_snap["rows"] if r.get("offer_id") == OLS), None)
check("los: local-store full list preserves the stored last_open_seen",
      r_store is not None and r_store.get("last_open_seen") == LOS)
# fresh (enriched) full list
fresh_snap = A.ws41_build_fresh_snapshot()
r_fresh = next((r for r in (fresh_snap.get("rows") or []) if r.get("offer_id") == OLS), None)
check("los: fresh enriched full list preserves the stored last_open_seen on the open row",
      r_fresh is not None and r_fresh.get("last_open_seen") == LOS)
# previous-snapshot full list: the published snapshot served again (served stale after it ages) keeps the same value
served_prev = SW.ws41_serve_rows()
r_prev = next((r for r in served_prev[0] if r.get("offer_id") == OLS), None)
check("los: previous-snapshot full list preserves the stored last_open_seen",
      r_prev is not None and r_prev.get("last_open_seen") == LOS)

# ===================== no dash in this test =====================
check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws41_restart_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS41 restart-swaps checks passed")
sys.exit(1 if fails else 0)
