"""WS28 swap v2 Round 9 item C (poascan issue 323 workstream 28): fewer swap 503s, the Retry-After guard, and the cache
headers, at the HTTP layer of poascan/server.py. Flag POASCAN_SWAP_V2_ROUND9_FIXES (gated under POASCAN_SWAP_V2). No
network; a temp database so importing the server is safe. Models tools/swap_v2_round8_headers_test.py (a TH handler with
no socket that drives the real handler methods, plus a live server subprocess for the real on-the-wire headers).

The slot-shed cases are driven through the exact methods _gated() consults BEFORE it takes a heavy slot: _swap_cache_serve()
(a fresh SW._rc copy answers with no slot) and _swap_stale() (the last-good copy answers on a shed). A True return from
either is precisely "answered without a heavy slot", because _gated returns on it before any slots.acquire(). The real
send() Retry-After guard is exercised with a captured-primitive handler; the byte-identical surfaces run in a subprocess.

Covers (poascan #323 comment 2026-12-24 "Tests"):
   10  slot shed on /api/swaps?limit=200 with a fresh cached list: 200 from memory, ROUND8_SWAP_CC, rows == paged fresh
   11  slot shed on ?status=filled with only a last-good full list: 200, filtered, X-Stale: true, no-store
   12  shed with no copy, or a last-good copy older than the bound: falls through to a 503 that carries Retry-After
   13  any 503 without Retry-After gets Retry-After: 2 with the flag on; an existing Retry-After is unchanged
   14  a fresh detail 200 and its 304 carry ROUND8_SWAP_CC; a last-good 200 carries no-store
   15  flag off: byte-identical headers and bodies for list, paged list, detail, 404, 503 and /tx

Run: python3 tools/swap_v2_round9_headers_test.py"""
import email.message
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r9.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES"):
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
from poascan import swap as SW

OID = "a" * 64
def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
def _r9(on):
    # WS28 round9 must-fix 2: exercise the INDEPENDENT path, Round 9 on with Round 8 OFF (POASCAN_SWAP_V2=1,
    # POASCAN_SWAP_V2_ROUND8_FIXES unset, POASCAN_SWAP_V2_ROUND9_FIXES=1), so item C must still deliver ROUND8_SWAP_CC,
    # the last-good copy and the stale serve under Round 9 alone.
    if on:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ.pop("POASCAN_SWAP_V2_ROUND8_FIXES", None); os.environ["POASCAN_SWAP_V2_ROUND9_FIXES"] = "1"
    else:
        for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES"): os.environ.pop(k, None)
def _clear():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES"): os.environ.pop(k, None)

# ---------------- flag gate + the item C1 constants ----------------
_r9(False)
check("off: _round9_on is False", SRV._round9_on() is False)
_r9(True)
check("on: _round9_on is True (both flags)", SRV._round9_on() is True)
os.environ.pop("POASCAN_SWAP_V2", None)
check("on: needs POASCAN_SWAP_V2 too (v2 off -> False)", SRV._round9_on() is False)
_clear()
check("item C1: last-good age bound is 120 s", SRV._SWAP_LASTGOOD_MAX_AGE == 120)
# _swap_lastgood_hit round-trips with an age
SRV._SWAP_LASTGOOD.clear()
check("last-good hit: None before any put", SRV._swap_lastgood_hit("/api/swaps") is None)
SRV._swap_lastgood_put("/api/swaps", "[]")
hit = SRV._swap_lastgood_hit("/api/swaps")
check("last-good hit: (body, age) after a put", hit and hit[0] == "[]" and 0 <= hit[1] < 5)
SRV._SWAP_LASTGOOD.clear()

# ============================================================ TH handler: the pre-slot serve methods ===============
class TH(SRV.H):
    """A handler with no socket: send() is captured, every other method (_norm, _swap_cache_serve, _swap_stale, prep,
    swap_filter/swap_page) is the real server code."""
    def __init__(self, path):
        self.sent = []; self.path = path; self.command = "GET"; self.headers = _hdrs({"User-Agent": "r9-test"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

ROWS = [{"offer_id": "1" * 64, "status": "filled", "poa": 10}, {"offer_id": "2" * 64, "status": "open", "poa": 5},
        {"offer_id": "3" * 64, "status": "filled", "poa": 7}]
# SW is the swap package; the response cache lives on the api submodule.
APIM = sys.modules["poascan.swap.api"]
def warm(path, payload, is_list, tag):
    with APIM._rc_lock:
        APIM._rc[path] = (time.time(), APIM._version(), (payload, is_list, tag))
def cold(path):
    with APIM._rc_lock:
        APIM._rc.pop(path, None)

# --- case 10: a fresh cached list answers ?limit=200 from memory with ROUND8_SWAP_CC, rows == the paged fresh body ---
_r9(True)
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"listtag"')
h = TH("/api/v1/swaps?limit=2")
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("C10: a fresh cached list is served without a heavy slot (True)", ok is True and sent[0] == 200)
check("C10: the fast-path 200 carries ROUND8_SWAP_CC", sent[2].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
check("C10: the served rows equal the paged fresh body (limit=2)", json.loads(sent[1]) == [dict(r) for r in ROWS][:2])
# a fresh fast-path answer is edge-cacheable (ROUND8_SWAP_CC, not no-store) and carries NO last-good copy marker; the
# X-Stale meta header reflects upstream freshness, not the last-good fallback, so it is not asserted here.
check("C10: a fresh fast-path answer is NOT a last-good copy (edge-cacheable, no last-good marker)",
      sent[2].get("X-POAScan-Copy") != "last-good" and "no-store" not in sent[2].get("Cache-Control", ""))

# --- case 14 (fresh detail): a fresh cached detail 200 and its 304 carry ROUND8_SWAP_CC ---
cold("/api/swaps/" + OID)
warm("/api/swaps/" + OID, {"offer": {"offer_id": OID, "status": "filled"}}, False, 'W/"dtag"')
h = TH("/api/v1/swaps/" + OID)
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("C14: a fresh cached detail is served from memory (200)", ok is True and sent[0] == 200)
check("C14: the fresh detail 200 carries ROUND8_SWAP_CC", sent[2].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
# the 304: a matching If-None-Match on the list tag
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"etag304"')
h = TH("/api/v1/swaps"); h.headers = _hdrs({"User-Agent": "r9", "If-None-Match": 'W/"etag304"'})
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("C14: a matching ETag on the fast path returns 304 with ROUND8_SWAP_CC", ok is True and sent[0] == 304 and sent[2].get("Cache-Control") == SRV.ROUND8_SWAP_CC)

# --- cache-serve gating: flag off, non-GET, and a csv/format request fall through (return False, no send) ---
_r9(False)
h = TH("/api/v1/swaps")
check("C: flag off, _swap_cache_serve falls through (no slot bypass)", h._swap_cache_serve() is False and not h.sent)
_r9(True)
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"t"')
h = TH("/api/v1/swaps?format=csv")
check("C: a format=csv request is NOT served by the JSON fast path", h._swap_cache_serve() is False and not h.sent)
h = TH("/api/v1/swaps"); h.command = "POST"
check("C: a non-GET is not served by the fast path", h._swap_cache_serve() is False and not h.sent)
cold("/api/swaps")
h = TH("/api/v1/swaps")
check("C: no fresh copy -> fast path falls through to normal gating", h._swap_cache_serve() is False and not h.sent)

# --- SEC (#406 round 2, must-fix 1): the fast path runs in _gated BEFORE _get's cf_origin_blocked()/key_guard()/?segment=
# checks, so a request those would refuse must FALL THROUGH to the normal gated path (which sends the 403/400), never be
# answered from the SW cache. With r9=1 and a warm cache so a fall-through below is the guard, not a cold miss. ---
_r9(True)
warm("/api/swaps", [dict(r) for r in ROWS], True, 'W/"sec"')
h = TH("/api/v1/swaps")
check("SEC: control, a plain hit is served from the warm cache (200)", h._swap_cache_serve() is True and h.sent and h.sent[0][0] == 200)
# a direct-origin hit (POASCAN_CF_ONLY on, a public non-Cloudflare Fly-Client-IP) falls through, serving nothing here
os.environ["POASCAN_CF_ONLY"] = "on"
h = TH("/api/v1/swaps"); h.headers = _hdrs({"User-Agent": "r9", "Fly-Client-IP": "8.8.8.8"})
check("SEC: a blocked direct-origin hit does NOT serve from cache (falls through)", h._swap_cache_serve() is False and not h.sent)
os.environ.pop("POASCAN_CF_ONLY", None)
# a key-shaped / credential query falls through so the normal path can 400 it (never cached, echoed or served)
for q in ("?key=abc", "?token=x"):
    h = TH("/api/v1/swaps" + q)
    check("SEC: a credential query (%s) does NOT serve from cache (falls through)" % q, h._swap_cache_serve() is False and not h.sent)
# an archived-segment read stays on the normal path (the fast path has no segment-selected copy)
h = TH("/api/v1/swaps?segment=bogus")
check("SEC: ?segment= stays on the normal path (fast path declines)", h._swap_cache_serve() is False and not h.sent)
# once no guard trips, the plain hit is served again (the fall-through is the guard, not a dead cache)
h = TH("/api/v1/swaps")
check("SEC: a plain hit is served again once the guards do not trip", h._swap_cache_serve() is True and h.sent and h.sent[0][0] == 200)
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()   # leave r9 on: case 11 below runs under the flag

# --- case 11: a last-good full list answers ?status=filled, filtered, X-Stale: true, no-store (on a shed) ---
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()
SRV._swap_lastgood_put("/api/swaps", json.dumps([dict(r) for r in ROWS]))
h = TH("/api/v1/swaps?status=filled")
ok = h._swap_stale()
sent = h.sent[0] if h.sent else (None, None, {})
check("C11: a filtered list is answerable from the last-good full list (True)", ok is True and sent[0] == 200)
check("C11: the last-good answer is filtered to status=filled", [r["offer_id"] for r in json.loads(sent[1])] == ["1" * 64, "3" * 64])
check("C11: the last-good 200 is X-Stale: true, no-store (not edge-cached)",
      sent[2].get("X-Stale") == "true" and sent[2].get("Cache-Control") == "no-store" and sent[2].get("X-POAScan-Copy") == "last-good")
# a paged last-good read too (?offset=1)
h = TH("/api/v1/swaps?offset=1")
h._swap_stale()
check("C11: a paged (?offset=1) request is also answerable from last-good, X-Stale",
      h.sent and h.sent[0][0] == 200 and h.sent[0][2].get("X-Stale") == "true")

# --- case 12: no copy, or a copy older than the 120 s bound -> _swap_stale False (the caller then 503s) ---
cold("/api/swaps"); SRV._SWAP_LASTGOOD.clear()
h = TH("/api/v1/swaps?status=filled")
check("C12: no last-good copy -> _swap_stale False (falls through to 503)", h._swap_stale() is False and not h.sent)
# a copy older than the age bound: backdate its stored timestamp
SRV._swap_lastgood_put("/api/swaps", json.dumps([dict(r) for r in ROWS]))
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
    SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - (SRV._SWAP_LASTGOOD_MAX_AGE + 30))
h = TH("/api/v1/swaps")
check("C12: a last-good copy older than 120 s is NOT served (falls through to 503)", h._swap_stale() is False and not h.sent)
# a detail with no copy at all: _swap_cache_serve and _swap_stale both decline
cold("/api/swaps/" + OID); SRV._SWAP_LASTGOOD.clear()
h = TH("/api/v1/swaps/" + OID)
check("C12: a detail with no copy builds under a slot as today (fast path False, stale False)",
      h._swap_cache_serve() is False and h._swap_stale() is False and not h.sent)
SRV._SWAP_LASTGOOD.clear(); cold("/api/swaps"); _clear()

# ============================================================ case 13: the Retry-After guard in the real send() =====
class CH(SRV.H):
    """A handler that keeps the REAL send() but captures its output primitives (no socket). Used to assert the item C4
    guard adds Retry-After: 2 to a 503 that carries none, and never touches a 503 that already set one."""
    def __init__(self, path="/swaps"):
        self.path = path; self.command = "GET"; self._t0 = None
        self.headers = _hdrs({"User-Agent": "r9-test"}); self.client_ip = "1.2.3.4"
        self.wfile = io.BytesIO(); self._status = None; self._out = {}
    def send_response(self, code, message=None): self._status = code
    def send_header(self, k, v): self._out[k] = v
    def end_headers(self): pass

_r9(True)
c = CH(); c.send(503, "server busy\n", SRV.TXT, {"Cache-Control": "no-store"})
check("C13: flag on, a 503 with no Retry-After gets Retry-After: 2", c._out.get("Retry-After") == "2" and c._status == 503)
c = CH(); c.send(503, "server busy\n", SRV.TXT, {"Cache-Control": "no-store", "Retry-After": "15"})
check("C13: an existing Retry-After is unchanged (15, not overwritten)", c._out.get("Retry-After") == "15")
c = CH(); c.send(200, "ok", SRV.TXT, {"Cache-Control": "no-store"})
check("C13: a 200 never gets a Retry-After from the guard", "Retry-After" not in c._out)
_r9(False)
c = CH(); c.send(503, "server busy\n", SRV.TXT, {"Cache-Control": "no-store"})
check("C13: flag off, a 503 with no Retry-After is left untouched (byte-identical)", "Retry-After" not in c._out)
_clear()

# ---------------- case 15 (503 surface): a swap 503 already carries Retry-After, so the body+headers are byte-identical
# flag on vs flag off (the guard is a no-op when Retry-After is present). Captured through the real send().
def _swap_503(flag_on):
    _r9(flag_on)
    try:
        c = CH("/api/swaps"); c.send(503, "server busy, retry shortly", SRV.TXT, {"Retry-After": "15", "Cache-Control": "no-store"})
        return c._status, dict(c._out), c.wfile.getvalue()
    finally:
        _clear()
s_off = _swap_503(False); s_on = _swap_503(True)
check("C15: a swap 503 (with Retry-After) is byte-identical flag on vs off (status+headers+body)", s_off == s_on and s_off[0] == 503)

# ============================================================ live subprocess: on-the-wire byte-identical surfaces ===
OID64 = "a" * 64
def _serve_and_probe(flag_on):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    tdir = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
    env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"), POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
    if flag_on:
        env.update(POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1")   # must-fix 2: Round 9 independent of Round 8 (r8 unset)
    proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = "http://127.0.0.1:%d" % port
    def req(path, extra=None):
        r = urllib.request.Request(B + path, method="GET", headers=dict({"User-Agent": "r9-test"}, **(extra or {})))
        try:
            with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read().decode()
        except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
    try:
        for _ in range(100):
            try:
                if req("/healthz")[0] == 200: break
            except Exception: pass
            time.sleep(0.2)
        out = {}
        out["list"] = req("/api/v1/swaps")
        out["paged"] = req("/api/v1/swaps?offset=0&limit=200")
        out["detail404"] = req("/api/v1/swaps/" + OID64)
        out["tx"] = req("/tx/" + OID64)
        tag = out["list"][1].get("ETag")
        out["not_modified"] = req("/api/v1/swaps", {"If-None-Match": tag}) if tag else (None, {}, "")
        return out
    finally:
        proc.terminate(); proc.wait(10)

off = _serve_and_probe(False)
on = _serve_and_probe(True)

# case 15: flag off vs on byte-identical bodies for the deterministic surfaces (empty list, paged list, 404, /tx)
check("C15: list body byte-identical flag on vs off", on["list"][2] == off["list"][2] == "[]")
check("C15: paged list body byte-identical flag on vs off", on["paged"][2] == off["paged"][2] == "[]")
check("C15: detail 404 body byte-identical flag on vs off", on["detail404"][2] == off["detail404"][2] and on["detail404"][0] == off["detail404"][0] == 404)
check("C15: /tx page status byte-identical flag on vs off", on["tx"][0] == off["tx"][0])
check("C15: /tx page body byte-identical flag on vs off", on["tx"][2] == off["tx"][2])
# flag off keeps the baseline edge headers (the Round 9 flag never changes a fresh header by itself)
check("C15 off: list 200 Cache-Control max-age=15 (baseline)", off["list"][0] == 200 and off["list"][1].get("Cache-Control") == "max-age=15")
check("C15 off: 404 Cache-Control max-age=60, no no-store (baseline)", off["detail404"][1].get("Cache-Control") == "max-age=60" and "no-store" not in off["detail404"][1].get("Cache-Control", ""))
check("C15 off: 304 Cache-Control max-age=15 (baseline)", off["not_modified"][0] == 304 and off["not_modified"][1].get("Cache-Control") == "max-age=15")

# case 14 (fresh, on the wire): a fresh list 200 and its 304 carry ROUND8_SWAP_CC under the flag; the 404 is no-store.
# (Round 8 already sets ROUND8_SWAP_CC under its own flag; Round 9 is on top and must not disturb it.)
check("C14: fresh list 200 carries ROUND8_SWAP_CC under the flag", on["list"][0] == 200 and on["list"][1].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
check("C14: the fresh 304 carries ROUND8_SWAP_CC under the flag", on["not_modified"][0] == 304 and on["not_modified"][1].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
check("C14: the missing-offer 404 is no-store under the flag", on["detail404"][0] == 404 and "no-store" in on["detail404"][1].get("Cache-Control", ""))

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
