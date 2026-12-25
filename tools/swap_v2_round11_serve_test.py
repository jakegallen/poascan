"""WS31 (swap v2 Round 11 fixes) item 2b at the HTTP layer of poascan/server.py: a busy detail (/api/swaps/<id>) whose
cache version moved is served from last-good with no heavy slot (200, X-Stale true) instead of a 503, a stored detail
copy survives the SW._rc 512 clear, and the Round 9 security fall-through still refuses a direct-origin, key-shaped or
?segment= request even on the new stale path. Flag POASCAN_SWAP_V2_ROUND11_FIXES (gated under POASCAN_SWAP_V2), exercised
with Round 10 on (prod runs all rounds). No network; a temp database. Models tools/swap_v2_round10_headers_test.py.

Tests (spec jakegallen/poascan#323):
  4. Flag on: a detail with a stored copy present, version moved: 200 X-Stale true, not 503. No copy: declines (the
     normal gated path 503s under a full pool, as today).
  5. Flag on: SW._rc cleared past 512 entries, the detail last-good still answers (the last-good store is separate).
 10. Flag on: direct-origin, key-shaped query, ?segment=: the no-slot stale path declines (the normal gated path refuses).
Usage: python3 tools/swap_v2_round11_serve_test.py"""
import email.message, json, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r11s.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
          "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
from poascan import server as SRV   # noqa: E402
import importlib   # noqa: E402
APIM = importlib.import_module("poascan.swap.api")

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

def flags(round11):
    os.environ["POASCAN_SWAP_V2"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
    if round11:
        os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)
def clear_flags():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
        os.environ.pop(k, None)

class TH(SRV.H):
    def __init__(self, path, headers=None):
        self.sent = []; self.path = path; self.command = "GET"; self.headers = _hdrs(headers or {"User-Agent": "r11"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

def cold_rc():
    with APIM._rc_lock:
        APIM._rc.clear()

OID = "a" * 64
DETV1 = "/api/v1/swaps/" + OID
DET = TH(DETV1)._norm()   # the normalized detail path (/api/swaps/<id>) last-good is stored under
DETAIL_BODY = json.dumps({"offer_id": OID, "status": "open", "state_label": "Open"})

# ===================================================== test 4: busy detail with a stored copy is served stale =========
flags(True)
cold_rc(); SRV._SWAP_LASTGOOD.clear()
# a completed copy exists in last-good, but SW._rc has no fresh copy for the current version (version moved / evicted)
SRV._swap_lastgood_put(DET, DETAIL_BODY)
h = TH(DETV1)
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("4: a busy detail with a stored copy is served 200 (no slot), not 503", ok is True and sent[0] == 200)
check("4: the served detail is X-Stale true, no-store, last-good", sent[2].get("X-Stale") == "true" and sent[2].get("Cache-Control") == "no-store" and sent[2].get("X-POAScan-Copy") == "last-good")
check("4: the served body is the stored detail copy", sent[1] == DETAIL_BODY)
# a copy older than the 600 s bound is not served (falls through to the normal gated path)
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD[DET]
    SRV._SWAP_LASTGOOD[DET] = (body, time.time() - 700)
h = TH(DETV1)
check("4: a copy older than 600 s is not served on the stale path (falls through)", h._swap_cache_serve() is False and not h.sent)
# no copy at all: declines here (the normal gated path 503s under a full pool), and _swap_stale also declines -> 503
cold_rc(); SRV._SWAP_LASTGOOD.clear()
h = TH(DETV1)
check("4: no stored copy, _swap_cache_serve declines (falls through to the gated path)", h._swap_cache_serve() is False and not h.sent)
h2 = TH(DETV1)
check("4: no stored copy, _swap_stale also declines (the shed then 503s with Retry-After)", h2._swap_stale() is False and not h2.sent)

# ===================================================== test 5: the last-good store survives the SW._rc 512 clear ======
cold_rc(); SRV._SWAP_LASTGOOD.clear()
SRV._swap_lastgood_put(DET, DETAIL_BODY)
# simulate the SW._rc overflow clear (api.py clears the whole _rc past 512 entries): the detail last-good is a separate store
with APIM._rc_lock:
    for i in range(520):
        APIM._rc["/x/%d" % i] = (time.time(), ("v",), ({}, False, "t"))
    if len(APIM._rc) > 512:
        APIM._rc.clear()   # the exact drop api._cached performs
check("5: the SW._rc clear emptied the response cache", len(APIM._rc) == 0)
h = TH(DETV1)
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("5: the detail last-good still answers after the _rc clear (200 X-Stale)", ok is True and sent[0] == 200 and sent[2].get("X-Stale") == "true")

# ===================================================== test 10: security fall-through on the stale path ===============
cold_rc(); SRV._SWAP_LASTGOOD.clear()
SRV._swap_lastgood_put(DET, DETAIL_BODY)
check("10: control, the stale detail serves when not refused", TH(DETV1)._swap_cache_serve() is True)
SRV._swap_lastgood_put(DET, DETAIL_BODY)
os.environ["POASCAN_CF_ONLY"] = "on"
h = TH(DETV1, {"User-Agent": "r11", "Fly-Client-IP": "8.8.8.8"})
check("10: a direct-origin detail hit declines the stale path (does not leak last-good)", h._swap_cache_serve() is False and not h.sent)
os.environ.pop("POASCAN_CF_ONLY", None)
for q in ("?key=abc", "?token=x"):
    SRV._swap_lastgood_put(DET, DETAIL_BODY)
    hq = TH(DETV1 + q)
    check("10: a credential query (%s) declines the stale path" % q, hq._swap_cache_serve() is False and not hq.sent)
SRV._swap_lastgood_put(DET, DETAIL_BODY)
hs = TH(DETV1 + "?segment=bogus")
check("10: ?segment= declines the stale path", hs._swap_cache_serve() is False and not hs.sent)

# ===================================================== flag off: no stale-on-version-move serving ====================
flags(False)
cold_rc(); SRV._SWAP_LASTGOOD.clear()
SRV._swap_lastgood_put(DET, DETAIL_BODY)
h = TH(DETV1)
check("off: Round 11 off (Round 10 only), _swap_cache_serve does NOT serve a detail on a cache miss (byte-identical)", h._swap_cache_serve() is False and not h.sent)
SRV._SWAP_LASTGOOD.clear(); cold_rc(); clear_flags()

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
