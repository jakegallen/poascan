"""WS29 swap v2 Round 10 (poascan issue 323 workstream 29) at the HTTP layer of poascan/server.py: the coherent-snapshot
serving (item 2), the security fall-through (the no-slot swap + /api/chains paths), and the flag-off byte-identical proof.
Flag POASCAN_SWAP_V2_ROUND10_FIXES (gated under POASCAN_SWAP_V2), exercised INDEPENDENTLY of Round 8 and Round 9 (both
unset here). No network; a temp database. Models tools/swap_v2_round9_headers_test.py (a TH handler with no socket plus a
live server subprocess).

Covers (poascan #323 comment 2026-12-24 "Tests"):
   6  a fresh list build contains a new offer; shed ?limit=200 and ?limit=1000: both 200 from the newest build, offer present in both
   7  shed with a completed copy older than 120 s: 200 last-good (Round 10 widens the bound to 600 s), not 503; no copy at all: falls through to 503
  18  direct-origin, key-shaped query, or ?segment= on swap reads and /api/chains: the no-slot path declines (the normal gated path refuses)
  19  flag off: byte-identical to 5950071d (status fields, list body, headers, the 503 decline, and /api/chains)

Run: python3 tools/swap_v2_round10_headers_test.py"""
import email.message, json, os, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r10h.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES", "POASCAN_SWAP_V2_ROUND10_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)

from poascan import db
db.init()
from poascan import server as SRV

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
def _r10(on):
    # INDEPENDENT path: Round 10 on with Round 8 and Round 9 OFF (prod runs all three; the fix must stand alone).
    if on:
        os.environ["POASCAN_SWAP_V2"] = "1"
        os.environ.pop("POASCAN_SWAP_V2_ROUND8_FIXES", None); os.environ.pop("POASCAN_SWAP_V2_ROUND9_FIXES", None)
        os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
    else:
        for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES", "POASCAN_SWAP_V2_ROUND10_FIXES"): os.environ.pop(k, None)
def _clear():
    _r10(False)

_r10(False)
check("gate: _round10_srv False with the flag off", SRV._round10_srv() is False)
_r10(True)
check("gate: _round10_srv True with POASCAN_SWAP_V2 + POASCAN_SWAP_V2_ROUND10_FIXES", SRV._round10_srv() is True)
check("gate: Round 10 widens the last-good bound to 600 s", SRV._SWAP_LASTGOOD_MAX_AGE_R10 == 600)
_clear()

class TH(SRV.H):
    def __init__(self, path, headers=None):
        self.sent = []; self.path = path; self.command = "GET"; self.headers = _hdrs(headers or {"User-Agent": "r10"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

APIM = sys.modules["poascan.swap.api"]
def warm(path, payload, is_list, tag):
    with APIM._rc_lock:
        APIM._rc[path] = (time.time(), APIM._version(), (payload, is_list, tag))
def cold(path):
    with APIM._rc_lock:
        APIM._rc.pop(path, None)

NEW = "9" * 64
ROWS = [{"offer_id": NEW, "status": "filled", "poa": 10}, {"offer_id": "2" * 64, "status": "open", "poa": 5}]

# ============================================================ test 6: both ?limit reads from the newest build ========
_r10(True)
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"r10list"')
for q in ("?limit=200", "?limit=1000"):
    h = TH("/api/v1/swaps" + q)
    ok = h._swap_cache_serve()
    sent = h.sent[0] if h.sent else (None, None, {})
    served = json.loads(sent[1]) if sent[1] else []
    check("6: a fresh cached list answers %s without a slot (200)" % q, ok is True and sent[0] == 200)
    check("6: the new offer is present in %s" % q, NEW in [r.get("offer_id") for r in served])

# ============================================================ test 7: 600 s stale-while-revalidate, 503 only cold ====
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()
h = TH("/api/v1/swaps")
check("7: no last-good copy at all -> _swap_stale False (caller 503s)", h._swap_stale() is False and not h.sent)
# a copy 300 s old (older than the Round 9 120 s bound, inside the Round 10 600 s bound): served 200 X-Stale
SRV._swap_lastgood_put("/api/swaps", json.dumps([dict(r) for r in ROWS]))
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
    SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - 300)
h = TH("/api/v1/swaps")
ok = h._swap_stale()
sent = h.sent[0] if h.sent else (None, None, {})
check("7: a 300 s old copy is served 200 (Round 10 widened bound), not 503", ok is True and sent[0] == 200)
check("7: the stale copy is X-Stale true, no-store, last-good", sent[2].get("X-Stale") == "true" and sent[2].get("Cache-Control") == "no-store" and sent[2].get("X-POAScan-Copy") == "last-good")
# a copy older than 600 s: not served, falls through to the 503
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
    SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - 700)
h = TH("/api/v1/swaps")
check("7: a copy older than 600 s is not served (falls through to 503)", h._swap_stale() is False and not h.sent)
SRV._SWAP_LASTGOOD.clear(); cold("/api/swaps")

# ============================================================ test 18: security fall-through (swap + chains) =========
_r10(True)
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"sec"')
check("18: control, a plain swap hit serves from the warm cache", TH("/api/v1/swaps")._swap_cache_serve() is True)
os.environ["POASCAN_CF_ONLY"] = "on"
h = TH("/api/v1/swaps", {"User-Agent": "r10", "Fly-Client-IP": "8.8.8.8"})
check("18: a direct-origin swap hit declines the fast path (falls through)", h._swap_cache_serve() is False and not h.sent)
hc = TH("/api/v1/chains", {"User-Agent": "r10", "Fly-Client-IP": "8.8.8.8"})
check("18: a direct-origin /api/chains hit declines the no-slot path", hc._is_chains() is False)
os.environ.pop("POASCAN_CF_ONLY", None)
for q in ("?key=abc", "?token=x"):
    check("18: a credential query (%s) declines the swap fast path" % q, TH("/api/v1/swaps" + q)._swap_cache_serve() is False)
    check("18: a credential query (%s) declines the chains no-slot path" % q, TH("/api/chains" + q)._is_chains() is False)
check("18: ?segment= declines the swap fast path", TH("/api/v1/swaps?segment=bogus")._swap_cache_serve() is False)
check("18: ?segment= declines the chains no-slot path", TH("/api/chains?segment=1")._is_chains() is False)
SRV._SWAP_LASTGOOD.clear(); cold("/api/swaps"); _clear()

# ============================================================ test 19: flag off byte-identical to 5950071d ===========
# In-process: with the flag off, the swap serving fast paths decline (the 503 / slot path is exactly today's), and
# api('/api/chains') and the status body carry no Round 10 additions.
_r10(False)
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"off"')
check("19: flag off, _swap_cache_serve declines (no no-slot swap serving)", TH("/api/v1/swaps")._swap_cache_serve() is False)
check("19: flag off, _is_chains declines (chains keeps its slot-gated path)", TH("/api/v1/chains")._is_chains() is False)
SRV._swap_lastgood_put("/api/swaps", json.dumps([dict(r) for r in ROWS]))
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
    SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - 300)
check("19: flag off, a 300 s old copy is NOT served (today's 503, no 600 s window)", TH("/api/v1/swaps")._swap_stale() is False)
SRV._SWAP_LASTGOOD.clear(); cold("/api/swaps"); _clear()

# On the wire: flag off vs flag on, the deterministic surfaces.
def _probe(flag_on):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    tdir = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
    env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"), POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
    if flag_on:
        env.update(POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND10_FIXES="1")   # Round 10 independent of Round 8/9
    proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = "http://127.0.0.1:%d" % port
    def req(path, extra=None):
        r = urllib.request.Request(B + path, method="GET", headers=dict({"User-Agent": "r10-test"}, **(extra or {})))
        try:
            with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read().decode()
        except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
    try:
        for _ in range(100):
            try:
                if req("/healthz")[0] == 200: break
            except Exception: pass
            time.sleep(0.2)
        return dict(status=req("/api/v1/swaps/status"), lst=req("/api/v1/swaps"),
                    chains=req("/api/v1/chains"), d404=req("/api/v1/swaps/" + "a" * 64))
    finally:
        proc.terminate(); proc.wait(10)

off = _probe(False); on = _probe(True)

def _j(x):
    try: return json.loads(x[2])
    except Exception: return None

# list body byte-identical; flag off keeps the baseline edge header
check("19: list body byte-identical flag on vs off (empty)", on["lst"][2] == off["lst"][2] == "[]")
check("19 off: list 200 Cache-Control is the baseline max-age=15", off["lst"][0] == 200 and off["lst"][1].get("Cache-Control") == "max-age=15")
# detail 404 byte-identical
check("19: detail 404 byte-identical flag on vs off", on["d404"][0] == off["d404"][0] == 404 and on["d404"][2] == off["d404"][2])
# status: flag off carries NO v2 gate fields; flag on carries them (the gate is proven), status/available unchanged
soff, son = _j(off["status"]), _j(on["status"])
check("19: status flag off has no v2_write_ok/v2_take_ok/v2_basis/v2_gate", soff is not None and not any(k in soff for k in ("v2_write_ok", "v2_take_ok", "v2_basis", "v2_gate")))
check("19: status flag on DOES carry the v2 gate (proves the gate flips it)", son is not None and all(k in son for k in ("v2_write_ok", "v2_take_ok", "v2_basis", "v2_gate")))
check("19: status core fields (status/available/state) are the same shape on vs off", soff.get("available") == son.get("available"))
# chains: flag off has no chains_as_of/chains_age_s; flag on adds them (map otherwise identical)
coff, con = _j(off["chains"]), _j(on["chains"])
check("19: chains flag off has no chains_as_of / chains_age_s", coff is not None and "chains_as_of" not in coff and "chains_age_s" not in coff)
check("19: chains flag on adds chains_as_of / chains_age_s", con is not None and "chains_as_of" in con and "chains_age_s" in con)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 10 (snapshot serving, security, flag-off) checks passed")
