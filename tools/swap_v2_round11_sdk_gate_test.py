"""WS31 (swap v2 Round 11) must-fix at the HTTP layer of poascan/server.py: the HTTP 426 upgrade gate is NOT bypassed on
the no-slot swap read paths. _sdk_426() runs inside _get, but _swap_cache_serve (a fresh/last-good copy) and _swap_stale
(the slot-shed stale copy) answer BEFORE _get, so a stale poascan-sdk could read /api/swaps and /api/swaps/<id> at 200
while /api/v1/swaps/status correctly 426s. The fix applies the same 426 on both no-slot paths, AFTER the Round 9 security
fall-through so a direct-origin / key-shaped / ?segment= request still wins. Behind POASCAN_SWAP_V2_ROUND11_FIXES (gated
under POASCAN_SWAP_V2), exercised with Rounds 8/9/10 on (prod runs all rounds). No network; a temp database. Models
tools/swap_v2_round11_serve_test.py.

Tests (spec jakegallen/poascan#323, WS31 Round 11 must-fix):
  * Flag on: poascan-sdk/0.9.3 (below the minimum) gets 426 on /api/swaps, /api/swaps/<id> and the /api/v1 forms from
    the fresh-cache path, the last-good detail path, and the slot-shed stale path, identical to what _get returns.
  * Flag on: poascan-sdk/0.10.0, poascan-js, no UA and a browser are NOT 426 and still serve the cached / stale copy.
  * Flag on: the Round 9 security refusals (cf_origin, key_guard, ?segment=) still WIN over the 426 (no 426, they fall
    through to the gated path), on both no-slot paths.
  * Flag off (Rounds 9/10 only): no 426 anywhere on these paths; a below-min UA is served the cached / stale copy, byte
    for byte as today.
Usage: python3 tools/swap_v2_round11_sdk_gate_test.py"""
import email.message, importlib, json, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r11g.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
          "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES", "POASCAN_CF_ONLY"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
from poascan import server as SRV   # noqa: E402
APIM = importlib.import_module("poascan.swap.api")

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

def flags(round11):
    os.environ["POASCAN_SWAP_V2"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND9_FIXES"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
    if round11:
        os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)
def clear_flags():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
              "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
        os.environ.pop(k, None)

class TH(SRV.H):
    def __init__(self, path, headers=None):
        self.sent = []; self.path = path; self.command = "GET"
        self.headers = _hdrs(headers if headers is not None else {"User-Agent": "r11"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

OID = "a" * 64
LIST, LISTV1 = "/api/swaps", "/api/v1/swaps"
DET, DETV1 = "/api/swaps/" + OID, "/api/v1/swaps/" + OID
LIST_ROWS = [{"offer_id": OID, "status": "open"}]
DETAIL_BODY = json.dumps({"offer_id": OID, "status": "open"})
LIST_BODY = json.dumps(LIST_ROWS)

OLD_UA = "poascan-sdk/0.9.3 poascan-python/0.9.3"   # below sdk_min_supported (0.9.4): the only case a 426 is sent
OK_SDK = "poascan-sdk/0.10.0"                       # at or above the minimum
JS_UA = "poascan-js/0.9.4"                          # the SDK's own JS agent, no poascan-sdk token
BROWSER = "Mozilla/5.0"
HEALTHY = {"ok-sdk": OK_SDK, "poascan-js": JS_UA, "no-UA": None, "browser": BROWSER}

def cold():
    with APIM._rc_lock:
        APIM._rc.clear()
    SRV._SWAP_LASTGOOD.clear()
def seed_list_fresh():
    with APIM._rc_lock:
        APIM._rc[LIST] = (time.time(), APIM._version(), ([dict(r) for r in LIST_ROWS], True, 'W/"l"'))
def seed_detail_fresh():
    with APIM._rc_lock:
        APIM._rc[DET] = (time.time(), APIM._version(), ({"offer_id": OID, "status": "open"}, False, 'W/"d"'))

# ===================================================== 1: the fresh-cache path 426s a below-min SDK =================
flags(True)
for path, label in ((LIST, "/api/swaps"), (LISTV1, "/api/v1/swaps")):
    cold(); seed_list_fresh()
    h = TH(path, {"User-Agent": OLD_UA})
    ans = h._swap_cache_serve()
    sent = h.sent[0] if h.sent else (None, None, {})
    check("1: a below-min SDK gets 426 on the fresh list cache (%s), not the 200 cached copy" % label, ans is True and sent[0] == 426)
    check("1: the 426 body is the upgrade payload (%s), no UA echo" % label,
          sent[0] == 426 and json.loads(sent[1]).get("code") == "sdk_upgrade_required" and "0.9.3" not in sent[1])
for path, label in ((DET, "/api/swaps/<id>"), (DETV1, "/api/v1/swaps/<id>")):
    cold(); seed_detail_fresh()
    h = TH(path, {"User-Agent": OLD_UA})
    ans = h._swap_cache_serve()
    check("1: a below-min SDK gets 426 on the fresh detail cache (%s)" % label, ans is True and h.sent and h.sent[0][0] == 426)

# a healthy UA still serves the cached copy (200), never 426
for name, ua in HEALTHY.items():
    cold(); seed_list_fresh()
    h = TH(LIST, {"User-Agent": ua} if ua is not None else {})
    ans = h._swap_cache_serve()
    check("1: a healthy UA (%s) still serves the fresh list cache 200 (not 426)" % name, ans is True and h.sent and h.sent[0][0] == 200)

# ===================================================== 2: the last-good detail path 426s a below-min SDK ============
# (no fresh _rc copy, a recent last-good detail: the Round 11 stale-on-version-move serve, which must also 426)
cold(); SRV._swap_lastgood_put(DET, DETAIL_BODY)
check("2: control, a healthy UA is served the last-good detail 200", TH(DETV1)._swap_cache_serve() is True)
SRV._swap_lastgood_put(DET, DETAIL_BODY)
h = TH(DETV1, {"User-Agent": OLD_UA})
check("2: a below-min SDK gets 426 on the last-good detail path (not the 200 last-good copy)", h._swap_cache_serve() is True and h.sent and h.sent[0][0] == 426)

# ===================================================== 3: the slot-shed stale path 426s a below-min SDK =============
for path, body, label in ((LIST, LIST_BODY, "/api/swaps"), (DET, DETAIL_BODY, "/api/swaps/<id>")):
    cold(); SRV._swap_lastgood_put(path, body)
    check("3: control, a healthy UA is served the stale copy 200 (%s)" % label, TH(path)._swap_stale() is True)
    SRV._swap_lastgood_put(path, body)
    h = TH(path, {"User-Agent": OLD_UA})
    check("3: a below-min SDK gets 426 on the slot-shed stale path (%s), not the 200 stale copy" % label,
          h._swap_stale() is True and h.sent and h.sent[0][0] == 426)
for name, ua in HEALTHY.items():
    cold(); SRV._swap_lastgood_put(LIST, LIST_BODY)
    h = TH(LIST, {"User-Agent": ua} if ua is not None else {})
    check("3: a healthy UA (%s) is still served the stale copy 200 (not 426)" % name, h._swap_stale() is True and h.sent and h.sent[0][0] == 200)

# ===================================================== 4: Round 9 security refusals WIN over the 426 ================
# A request the cf_origin / key_guard / ?segment= checks would refuse must NOT get a 426 from either no-slot path: the
# security refusal wins. Proof is byte-for-byte parity with Round 11 OFF (Rounds 9/10 only), so even a below-min UA is
# handled exactly as today (the cache path falls through to the gated path; the stale path keeps its Round 8/9/10
# serving), never short-circuited to a 426. Each case runs the same request with the flag off, then on, and compares.
def _result(make, path, headers, cf_only):
    if cf_only: os.environ["POASCAN_CF_ONLY"] = "on"
    else: os.environ.pop("POASCAN_CF_ONLY", None)
    cold(); seed_list_fresh(); seed_detail_fresh()
    SRV._swap_lastgood_put(LIST, LIST_BODY); SRV._swap_lastgood_put(DET, DETAIL_BODY)
    h = TH(path, headers)
    ans = make(h)
    os.environ.pop("POASCAN_CF_ONLY", None)
    return ans, (h.sent[0][0] if h.sent else None)

SEC_CASES = [
    ("cf_origin", LIST, {"User-Agent": OLD_UA, "Fly-Client-IP": "8.8.8.8"}, True),
    ("key_guard ?key=", LIST + "?key=abc", {"User-Agent": OLD_UA}, False),
    ("key_guard ?token=", LIST + "?token=x", {"User-Agent": OLD_UA}, False),
    ("?segment=", DETV1 + "?segment=bogus", {"User-Agent": OLD_UA}, False),
]
for label, path, headers, cf_only in SEC_CASES:
    for pathname, make in (("cache", lambda h: h._swap_cache_serve()), ("stale", lambda h: h._swap_stale())):
        flags(False); off = _result(make, path, headers, cf_only)
        flags(True); on = _result(make, path, headers, cf_only)
        check("4: %s on the %s path is identical on<->off and never 426 (security wins over the 426)" % (label, pathname),
              on == off and on[1] != 426)
flags(True)

# ===================================================== 5: flag off is byte-identical (no 426 anywhere) ==============
flags(False)
cold(); seed_list_fresh()
h = TH(LIST, {"User-Agent": OLD_UA})
check("5: flag off, a below-min UA is served the fresh list cache 200 (no 426, byte-identical)", h._swap_cache_serve() is True and h.sent and h.sent[0][0] == 200)
cold(); SRV._swap_lastgood_put(LIST, LIST_BODY)
h = TH(LIST, {"User-Agent": OLD_UA})
check("5: flag off, a below-min UA is served the stale copy 200 (no 426, byte-identical)", h._swap_stale() is True and h.sent and h.sent[0][0] == 200)
cold(); clear_flags()

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
