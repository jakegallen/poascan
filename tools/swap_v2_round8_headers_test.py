"""WS27 swap v2 Round 8: the server cache-header choice and the last-good swap copy (poascan/server.py), flag
POASCAN_SWAP_V2_ROUND8_FIXES (gated under POASCAN_SWAP_V2). No network. A temp database so importing the server is safe.

Checks the pure helpers server.send()/_shed()/the Busy handlers call:
  item 1  _round8_swap_api(p) picks the swap read paths (/api/swaps, /api/swaps/<id>, /api/status) only when both flags
          are on, and ROUND8_SWAP_CC carries s-maxage=15 and stale-if-error=0; with the flag off it is a pass through.
  item 2  the bounded last-good store round-trips, and _round8_swap_api gates the stale-serve decision.
Run: python3 tools/swap_v2_round8_headers_test.py"""
import email.message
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
os.environ.update(POASCAN_DB=os.path.join(tmp, "r8.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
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

OID = "a" * 64
SWAP_PATHS = ["/api/swaps", "/api/swaps/" + OID, "/api/status"]
NON = ["/api/txs", "/api/summary", "/", "/api/swaps/bad", "/api/swaps/" + "a" * 63]

# ---------------- flag off: _round8_swap_api is False everywhere (headers byte-identical) ----------------
for p in SWAP_PATHS + NON:
    check("off: _round8_swap_api False " + p, SRV._round8_swap_api(p) is False)

# ---------------- flag on: only the swap read paths select the Round 8 cache header ----------------
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
for p in SWAP_PATHS:
    check("on: _round8_swap_api True " + p, SRV._round8_swap_api(p) is True)
for p in NON:
    check("on: _round8_swap_api False for a non-swap path " + p, SRV._round8_swap_api(p) is False)
check("on: needs BOTH flags (v2 off -> False)", (os.environ.pop("POASCAN_SWAP_V2", None), SRV._round8_swap_api("/api/swaps"))[1] is False)
os.environ["POASCAN_SWAP_V2"] = "1"

# the Round 8 cache-control value: s-maxage bounded + stale-if-error disabled
check("ROUND8_SWAP_CC carries s-maxage=15", "s-maxage=15" in SRV.ROUND8_SWAP_CC)
check("ROUND8_SWAP_CC carries stale-if-error=0", "stale-if-error=0" in SRV.ROUND8_SWAP_CC)
check("ROUND8_SWAP_CC carries stale-while-revalidate=15", "stale-while-revalidate=15" in SRV.ROUND8_SWAP_CC)

# ---------------- item 2: the bounded last-good store round-trips ----------------
SRV._SWAP_LASTGOOD.clear()
check("last-good: empty before any put", SRV._swap_lastgood_get("/api/swaps") is None)
SRV._swap_lastgood_put("/api/swaps", '{"ok":1}')
check("last-good: round-trips the stored body", SRV._swap_lastgood_get("/api/swaps") == '{"ok":1}')
# bounded: never grows past the max
for i in range(SRV._SWAP_LASTGOOD_MAX + 10):
    SRV._swap_lastgood_put("/api/swaps/" + ("%064x" % i), "{}")
check("last-good: bounded at the max", len(SRV._SWAP_LASTGOOD) <= SRV._SWAP_LASTGOOD_MAX)
SRV._SWAP_LASTGOOD.clear()

# ---------------- Round 8 reviewer fix 1: a filtered / paged / non-JSON read is NOT served the default last-good copy
# The last-good store holds only the DEFAULT /api/swaps body. _swap_stale must serve it only for a parameterless read;
# a request carrying status / include_expired / offset / limit / format gets today's 503 instead of the unfiltered
# (or wrong-format) copy. Driven through the real handler method, no socket (mirrors tools/cforigin_test.py).
def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class TH(SRV.H):
    """A handler with no socket: send() is captured; _swap_stale, _norm and _round8_swap_api are the real code."""
    def __init__(self, path):
        self.sent = []; self.path = path; self.command = "GET"; self.headers = _hdrs({"User-Agent": "r8-test"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
SRV._SWAP_LASTGOOD.clear()
SRV._swap_lastgood_put("/api/swaps", '[{"offer_id":"x"}]')   # the default (unfiltered) body
# a parameterless read is served the stale copy
h = TH("/api/v1/swaps"); check("fix1: parameterless /api/swaps is served the last-good copy", h._swap_stale() is True and h.sent and h.sent[0][0] == 200 and h.sent[0][2].get("X-Stale") == "true")
# a filtered / paged / non-JSON read is NOT: _swap_stale returns False and sends nothing (the caller then 503s)
for q in ("status=open", "include_expired=1", "offset=20", "limit=200", "format=csv"):
    h = TH("/api/v1/swaps?" + q)
    check("fix1: /api/swaps?%s is NOT served the unfiltered copy" % q, h._swap_stale() is False and not h.sent)
# flag off: never served (gated), even parameterless
os.environ.pop("POASCAN_SWAP_V2_ROUND8_FIXES", None)
h = TH("/api/v1/swaps"); check("fix1: flag off, parameterless read is not served the stale copy", h._swap_stale() is False and not h.sent)
SRV._SWAP_LASTGOOD.clear()
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
    os.environ.pop(k, None)

# ---------------- WS27 "test 12": HTTP-level flag-off byte-identical + flag-on edge headers (+ fix: the 304) ----------
# A real server subprocess serves the four swap surfaces (list, detail-404, /swaps page, 304). With the flag OFF the
# swap responses carry the baseline edge headers (max-age=15 on a 200/304, max-age=60 and no no-store on the 404) and the
# bodies are the plain pre-Round-8 bodies; the ONLY thing the flag ON changes is the Round 8 edge caching
# (ROUND8_SWAP_CC on the 200 AND the 304, no-store on the 404). The deterministic bodies (empty list, 404) are compared
# flag-off vs flag-on and must be byte-identical, which is why Round 8 is safe to ship behind the flag.
OID64 = "a" * 64
def _serve_and_probe(flag_on):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    tdir = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
    env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"), POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
    if flag_on:
        env.update(POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND8_FIXES="1")
    proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = "http://127.0.0.1:%d" % port
    def req(path, extra=None):
        r = urllib.request.Request(B + path, method="GET", headers=dict({"User-Agent": "r8-test"}, **(extra or {})))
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
        out["detail404"] = req("/api/v1/swaps/" + OID64)
        out["page"] = req("/swaps")
        tag = out["list"][1].get("ETag")
        out["not_modified"] = req("/api/v1/swaps", {"If-None-Match": tag}) if tag else (None, {}, "")
        return out
    finally:
        proc.terminate(); proc.wait(10)

off = _serve_and_probe(False)
on = _serve_and_probe(True)

# flag OFF: the baseline edge headers and bodies (this is the pre-Round-8 / base-commit behavior)
check("test12 off: list 200 Cache-Control max-age=15 (baseline)", off["list"][0] == 200 and off["list"][1].get("Cache-Control") == "max-age=15")
check("test12 off: list body is the plain empty list", off["list"][2] == "[]")
check("test12 off: list carries no last-good copy marker (X-Stale is the baseline meta header)", "X-POAScan-Copy" not in off["list"][1])
check("test12 off: missing-offer 404 Cache-Control max-age=60, no no-store", off["detail404"][0] == 404 and off["detail404"][1].get("Cache-Control") == "max-age=60" and "no-store" not in off["detail404"][1].get("Cache-Control", "") and "CDN-Cache-Control" not in off["detail404"][1])
check("test12 off: /swaps page serves 200", off["page"][0] == 200)
check("test12 off: 304 Cache-Control max-age=15 (baseline)", off["not_modified"][0] == 304 and off["not_modified"][1].get("Cache-Control") == "max-age=15")

# flag ON: ONLY the Round 8 edge caching changes; the deterministic bodies stay byte-identical to flag off
check("test12 on: list 200 Cache-Control is ROUND8_SWAP_CC", on["list"][0] == 200 and on["list"][1].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
check("test12 on: list body byte-identical to flag off", on["list"][2] == off["list"][2])
check("test12 on: missing-offer 404 body byte-identical to flag off", on["detail404"][2] == off["detail404"][2])
check("test12 on: missing-offer 404 is no-store (not edge-cached)", on["detail404"][0] == 404 and "no-store" in on["detail404"][1].get("Cache-Control", "") and on["detail404"][1].get("CDN-Cache-Control") == "no-store")
check("test12 on: the 304 carries ROUND8_SWAP_CC too (note: 304 must not relax the edge headers)", on["not_modified"][0] == 304 and on["not_modified"][1].get("Cache-Control") == SRV.ROUND8_SWAP_CC)
check("test12 on: /swaps page still serves 200 (UI untouched by the flag)", on["page"][0] == 200)

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
