"""ITEM C: serving-path pre-pagination (POASCAN_SWAP_PREPAGE). Off by default the server's _serve_swap_cached runs a full
project_rows + swap_filter + swap_page over the ENTIRE swap list on every request, even for ?limit=20. With the flag on the
projected full list and each filtered+sliced page are memoized, keyed on (version, filter_key), invalidated on a version
move OR a next_flip expiry boundary (store.effective flips open->expired at read time without moving the version). This
proves on-vs-off is byte-identical across every filter/limit/offset combo, that a bad param still 400s, that a swap write
and an expiry crossing both change the result identically, last-good parity, and single-flight. Temp db, no network.
Usage: python3 tools/swap_prepage_test.py"""
import email.message, importlib, json, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "prepage.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0",
                  POASCAN_MAINTENANCE="0", POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_SWAP_PREPAGE="1")

from poascan import db
db.init()
import poascan.server as SRV
import poascan.swap as SW
A = sys.modules["poascan.swap.api"]   # the package shadows the submodule name "api" with the api() function; reach the module via sys.modules
from poascan.swap import store as S

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))

check("flag reads on through the package (what the server gates on)", SW._PREPAGE is True)
check("gate helpers on so the r17/ws38 filters and asset/side are live", SRV._r17_srv() is True and SRV._ws38_srv() is True)

MK1 = "poa1" + "a" * 40; MK2 = "poa1" + "b" * 40
FAR = 2_000_000_000   # expires far in the future: no open row flips during the bulk comparison
def row(i, status, chain, asset, want, poa, ver, takeable, maker, expires=FAR):
    return {"offer_id": "%064x" % (0x9000 + i), "status": status, "chain": chain, "asset": asset, "want": want, "poa": poa,
            "version": ver, "takeable": takeable, "maker": maker, "created_ts": 1_700_000_000 + i, "expires_ts": expires,
            "fill_ts": None, "fill_txid": None, "taker": None, "node_state": None}
DATA = [
    row(0, "open", "SOL", "SOL", 1.5, 10.0, 1, True, MK1),
    row(1, "open", "ETH", "ETH", 2.0, 10.0, 2, False, MK2),
    row(2, "filled", "SOL", "SOL", 1.0, 10.0, 2, True, MK1),
    row(3, "cancelled", "ETH", "ETH", 3.0, 10.0, 1, False, MK2),
    row(4, "expired", "SOL", "SOL", 0.5, 10.0, 1, True, MK1, expires=1_600_000_000),
    row(5, "held", "ETH", "ETH", 4.0, 10.0, 2, True, MK2),
    row(6, "refunded", "SOL", "USDC", 2.5, 10.0, 2, False, MK1),
    row(7, "open", "SOL", "USDC", 0.2, 10.0, 1, True, MK2),
    row(8, "open", "ETH", "ETH", 5.0, 10.0, 2, True, MK1),
    row(9, "filled", "ETH", "ETH", 1.1, 10.0, 1, False, MK2),
    row(10, "open", "SOL", "SOL", 3.3, 10.0, 2, True, MK1),
    row(11, "delisted", "SOL", "SOL", 1.2, 10.0, 1, True, MK2),
]
TAG = 'W/"basetag000000000000"'

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class TH(SRV.H):
    def __init__(self, inm=None):
        self.sent = []; self._t0 = None; self.path = "/api/swaps"; self.command = "GET"
        self.client_address = ("127.0.0.1", 1); self.headers = hdrs({"User-Agent": "t", "Host": "poascan.io", "If-None-Match": inm})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body if isinstance(body, (bytes, bytearray)) else body, dict(extra or {}))); return None

def serve(qs, inm=None):
    h = TH(inm)
    h._serve_swap_cached("/api/swaps", qs, ([dict(r) for r in DATA], True, TAG))
    return h.sent[-1]

def both(qs, inm=None):
    SW._PREPAGE = False
    off = serve(qs, inm)
    SW._PREPAGE = True
    A._prepage.clear(); A._prepage_full.clear(); A._prepage_build.clear(); A._prepage_full_build.clear()
    on = serve(qs, inm)
    return off, on

# ---------------- the exhaustive filter x limit x offset equivalence sweep ----------------
FILTERS = [{}]
for st in ("open", "filled", "cancelled", "expired", "live", "held", "refunded", "delisted"):
    FILTERS.append({"status": [st]})
    FILTERS.append({"status": [st], "include_expired": ["1"]})
FILTERS += [{"version": ["1"]}, {"version": ["2"]}, {"chain": ["SOL"]}, {"chain": ["eth"]},
            {"max_price": ["0.2"]}, {"max_price": ["3.3"]}, {"takeable": ["1"]}, {"takeable": ["0"]},
            {"maker": [MK1]}, {"maker": [MK2]}, {"asset": ["SOL"]}, {"asset": ["ETH"]}, {"side": ["buy"]}, {"side": ["sell"]},
            {"status": ["open"], "chain": ["SOL"]}, {"status": ["open"], "version": ["2"], "takeable": ["1"]},
            {"status": ["open", "filled"], "asset": ["ETH"]}]
LIMITS = [None, "1", "20", "1000", "5000"]
mismatch = None; sweeps = 0
for f in FILTERS:
    for lim in LIMITS:
        off0 = None
        for offv in range(0, len(DATA) + 2):
            qs = dict(f)
            if lim is not None: qs["limit"] = [lim]
            if offv: qs["offset"] = [str(offv)]
            (oc, ob, _), (nc, nb, _) = both(qs)
            sweeps += 1
            if not (oc == nc == 200 and bytes(ob) == bytes(nb) and json.loads(ob) == json.loads(nb)):
                mismatch = (qs, oc, nc); break
            if json.loads(ob) == [] and offv > 0:
                break   # walked to empty
        if mismatch: break
    if mismatch: break
check("every filter x limit x offset combo is byte-identical off-vs-on (%d serves)" % sweeps, mismatch is None)
if mismatch: print("   first mismatch:", mismatch)

# the page really IS the same order + rows as the raw project->filter->page (spot check status=open, limit 20)
SW._PREPAGE = False
raw = json.loads(serve({"status": ["open"], "limit": ["20"]})[1])
ref = SRV.swap_page(SRV.swap_filter(S.project_rows([dict(r) for r in DATA]), {"status": ["open"], "limit": ["20"]}), {"status": ["open"], "limit": ["20"]})
check("the served page equals the direct project->filter->page transform (order + rows)", raw == json.loads(json.dumps(ref, default=str)))

# ---------------- a bad param 400s identically off-vs-on and is NEVER cached ----------------
(oc, ob, _), (nc, nb, _) = both({"status": ["bogus"]})
check("a bad status 400s identically off-vs-on", oc == nc == 400 and json.loads(ob) == json.loads(nb))
check("a bad param is not stored in the page cache", not A._prepage)
(oc2, _, _), (nc2, _, _) = both({"max_price": ["notanumber"]})
check("a bad max_price 400s identically", oc2 == nc2 == 400)

# ---------------- ETag: a matching If-None-Match 304s identically off-vs-on, same headers ----------------
qsf = {"status": ["open"], "limit": ["20"]}
etag = SRV._swap_etag_fold(TAG, "/api/swaps", qsf)
(oc, _, oh), (nc, _, nh) = both(qsf, inm=etag)
check("a matching If-None-Match 304s identically with identical headers", oc == nc == 304 and oh == nh)

# ---------------- a swap write bumps the version so the next page rebuilds (never serves a stale page) ----------------
SW._PREPAGE = True
A._prepage.clear(); A._prepage_full.clear()
fk = SRV._prepage_fkey({"status": ["open"]})
t = 1_700_500_000.0
p1 = SW.prepaged_page("/api/swaps", SW.prepaged_full([dict(r) for r in DATA], now=t), {"status": ["open"]}, fk, SRV.swap_filter, SRV.swap_page, now=t)
p1b = SW.prepaged_page("/api/swaps", SW.prepaged_full([dict(r) for r in DATA], now=t), {"status": ["open"]}, fk, SRV.swap_filter, SRV.swap_page, now=t)
check("a second identical call returns the SAME cached page object (memoized)", p1 is p1b)
db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, created_ts, expires_ts) VALUES(?,?,?,?,?,?,?,?,?)",
         ("%064x" % 0xABCD, MK1, 10.0, "SOL", "SOL", 9.9, "open", 1_700_600_000, FAR))
data2 = [dict(r) for r in DATA] + [{"offer_id": "%064x" % 0xABCD, "status": "open", "chain": "SOL", "asset": "SOL", "want": 9.9, "poa": 10.0,
         "version": 1, "takeable": True, "maker": MK1, "created_ts": 1_700_600_000, "expires_ts": FAR, "fill_ts": None, "node_state": None}]
p2 = SW.prepaged_page("/api/swaps", SW.prepaged_full(data2, now=t), {"status": ["open"]}, fk, SRV.swap_filter, SRV.swap_page, now=t)
ref2 = SRV.swap_page(SRV.swap_filter(S.project_rows(data2), {"status": ["open"]}), {"status": ["open"]})
check("a swap write (bumps the version) rebuilds the page, never serving the pre-write copy", p2 is not p1 and len(p2) == len(p1) + 1 and p2 == ref2)

# ---------------- the SHARED TRAP: an expiry crossing invalidates even though the version does not move ----------------
A._prepage.clear(); A._prepage_full.clear(); A._prepage_build.clear(); A._prepage_full_build.clear()
EXP = 1_800_000_000
open_at_t = [{"offer_id": "e" * 64, "status": "open", "chain": "SOL", "asset": "SOL", "want": 1.0, "poa": 10.0, "version": 1,
              "takeable": True, "maker": MK1, "created_ts": EXP - 100, "expires_ts": EXP, "fill_ts": None, "node_state": None}]
expired_after = [dict(open_at_t[0], status="expired")]   # store.effective would flip it once now >= expires_ts
fko = SRV._prepage_fkey({"status": ["open"]})
T0 = float(EXP - 10)
page_before = SW.prepaged_page("/api/swaps", SW.prepaged_full([dict(r) for r in open_at_t], now=T0), {"status": ["open"]}, fko, SRV.swap_filter, SRV.swap_page, now=T0)
page_before2 = SW.prepaged_page("/api/swaps", SW.prepaged_full([dict(r) for r in open_at_t], now=T0 + 2), {"status": ["open"]}, fko, SRV.swap_filter, SRV.swap_page, now=T0 + 2)
check("before expires_ts: the open offer is served and the entry is reused (now < next_flip)", len(page_before) == 1 and page_before2 is page_before)
T1 = float(EXP + 5)
page_after = SW.prepaged_page("/api/swaps", SW.prepaged_full([dict(r) for r in expired_after], now=T1), {"status": ["open"]}, fko, SRV.swap_filter, SRV.swap_page, now=T1)
ref_after = SRV.swap_page(SRV.swap_filter(S.project_rows([dict(r) for r in expired_after]), {"status": ["open"]}), {"status": ["open"]})
check("at/after expires_ts: the entry is stale (now >= next_flip) and the expired offer is gone, matching the live path", page_after == ref_after and page_after == [])

# ---------------- single-flight: N concurrent cold threads build the page (and the projection) exactly once ----------------
A._prepage.clear(); A._prepage_full.clear(); A._prepage_build.clear(); A._prepage_full_build.clear()
pcount = [0]; fcount = [0]; _pr = S.project_rows
def counting_project(rows):
    pcount[0] += 1; time.sleep(0.02); return _pr(rows)
def counting_filter(rows, qs):
    fcount[0] += 1; time.sleep(0.02); return SRV.swap_filter(rows, qs)
S.project_rows = counting_project
try:
    tz = 1_700_700_000.0; fk2 = SRV._prepage_fkey({"status": ["open"]})
    def worker():
        d = SW.prepaged_full([dict(r) for r in DATA], now=tz)
        SW.prepaged_page("/api/swaps", d, {"status": ["open"]}, fk2, counting_filter, SRV.swap_page, now=tz)
    ts = [threading.Thread(target=worker) for _ in range(8)]
    for x in ts: x.start()
    for x in ts: x.join()
finally:
    S.project_rows = _pr
check("single-flight: 8 concurrent cold threads build the projection once", pcount[0] == 1)
check("single-flight: 8 concurrent cold threads build the page once", fcount[0] == 1)

# ---------------- last-good parity: under round10 the full-list last-good body is byte-identical off-vs-on ----------------
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
if SRV._round10_srv():
    captured = []
    _lg = SRV._swap_lastgood_put
    SRV._swap_lastgood_put = lambda p, b: captured.append(b)
    try:
        SW._PREPAGE = False
        serve({"status": ["open"], "limit": ["5"]}); off_lg = captured[-1]
        SW._PREPAGE = True; A._prepage.clear(); A._prepage_full.clear()
        serve({"status": ["open"], "limit": ["5"]}); on_lg = captured[-1]
        check("round10 last-good: the FULL-list body stored off-vs-on is byte-identical (same projected data)", off_lg == on_lg)
    finally:
        SRV._swap_lastgood_put = _lg
else:
    check("round10 gate available for last-good parity check", False)
os.environ.pop("POASCAN_SWAP_V2", None); os.environ.pop("POASCAN_SWAP_V2_ROUND10_FIXES", None)

check("no em or en dash in this test", not any(c in open(os.path.abspath(__file__), encoding="utf-8").read() for c in DASH))

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)   # importing swap.api starts a non-daemon warm thread; exit without waiting on it
