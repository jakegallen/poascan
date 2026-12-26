"""WS35 item 2 (F-12 API negative cache), behind POASCAN_R15_MM_AND_INDEXING. A negative, not-found or unavailable
answer on /api/tx/<hex>, /api/v1/tx/<hex>, /api/address/<poa1> and /api/v1/address/<poa1> must never stick at the
browser or Cloudflare and must never be micro-cached, so a tx or address indexed seconds later is not masked by a cached
miss. A positive answer keeps today's headers and micro-cache behavior. Flag off: byte-identical to 87447980.

No network: poascan.server.api is stubbed to return a chosen body or raise NotFound, and the real do_GET runs through a
socketless handler whose send() is captured (same pattern as tools/cforigin_test.py). Run: python3 tools/r15_negcache_test.py"""
import email.message, os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r15negcache.db"), POA_BASE="http://127.0.0.1:9")
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)
os.environ.pop("POASCAN_PRE_MAINNET_HARDENING", None)

from poascan import db
db.init()
import poascan.server as SV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

TID = "a" * 64
ADDR = "poa1" + "q" * 38
API_CALLS = []

def stub_api(negative=True, raise_notfound=False):
    def _api(p, qs):
        API_CALLS.append(p)
        if raise_notfound:
            raise SV.NotFound("transaction not found", found=False, tx=TID)
        if negative:
            return dict(found=False, available=False, tx=TID, node="paused", source=None), False
        return dict(found=True, id=TID, type="transfer", final=1, source="archive"), False
    SV.api = _api

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

class TH(SV.H):
    def __init__(self, path, command="GET"):
        self.sent = []; self._t0 = None
        self.path = path; self.command = command
        self.client_address = ("172.16.5.2", 12345)
        self.headers = hdrs({"User-Agent": "test", "Host": "poascan.io"})
    def send(self, code, body=b"", ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

def drive(path):
    h = TH(path); h.do_GET(); return h.sent[-1]

def reset():
    SV._micro.clear(); API_CALLS.clear()

# ---------------- item 2 flag ON: negative tx 200 is no-store and not micro-cached ----------------
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"
stub_api(negative=True)
for route in ("/api/tx/" + TID, "/api/v1/tx/" + TID):
    reset()
    c1, _, e1 = drive(route)
    c2, _, e2 = drive(route)
    check(f"on: {route} negative 200 carries Cache-Control no-store",
          c1 == 200 and e1.get("Cache-Control") == "no-store")
    check(f"on: {route} negative 200 carries CDN-Cache-Control no-store",
          e1.get("CDN-Cache-Control") == "no-store")
    check(f"on: {route} negative 200 is NOT micro-cached (handler reached twice)",
          len(API_CALLS) == 2 and c2 == 200)

# ---------------- item 2 flag ON: 404 on tx and address API routes is no-store ----------------
stub_api(raise_notfound=True)
reset()
c, _, e = drive("/api/tx/" + TID)
check("on: tx API 404 carries no-store + CDN no-store",
      c == 404 and e.get("Cache-Control") == "no-store" and e.get("CDN-Cache-Control") == "no-store")
reset()
c, _, e = drive("/api/address/" + ADDR)
check("on: address API 404 carries no-store + CDN no-store",
      c == 404 and e.get("Cache-Control") == "no-store" and e.get("CDN-Cache-Control") == "no-store")

# ---------------- item 2 flag ON: a positive tx keeps max-age and IS micro-cached ----------------
stub_api(negative=False)
reset()
c1, _, e1 = drive("/api/tx/" + TID)
c2, _, e2 = drive("/api/tx/" + TID)
check("on: a found tx keeps today's Cache-Control (max-age, not no-store)",
      c1 == 200 and "no-store" not in (e1.get("Cache-Control") or "") and "CDN-Cache-Control" not in e1)
check("on: a found tx IS micro-cached (second request served without the handler)",
      len(API_CALLS) == 1 and c2 == 200)

# ---------------- flag OFF: byte-identical (negative 200 cacheable + micro-cached, 404 max-age=60) ----------------
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "0"
stub_api(negative=True)
reset()
c1, _, e1 = drive("/api/tx/" + TID)
c2, _, e2 = drive("/api/tx/" + TID)
check("off: negative tx 200 keeps today's Cache-Control (no no-store override)",
      c1 == 200 and "no-store" not in (e1.get("Cache-Control") or "") and "CDN-Cache-Control" not in e1)
check("off: negative tx 200 IS micro-cached (byte-identical to 87447980)",
      len(API_CALLS) == 1 and c2 == 200)
stub_api(raise_notfound=True)
reset()
c, _, e = drive("/api/tx/" + TID)
check("off: tx API 404 keeps max-age=60 (byte-identical)",
      c == 404 and e.get("Cache-Control") == "max-age=60" and "CDN-Cache-Control" not in e)

# ---------------- the pure helper ----------------
check("helper: negative tx body detected", SV._r15_txaddr_neg_body("/api/tx/" + TID, {"found": False}) is True)
check("helper: available false detected", SV._r15_txaddr_neg_body("/api/address/" + ADDR, {"available": False}) is True)
check("helper: positive body not flagged", SV._r15_txaddr_neg_body("/api/tx/" + TID, {"found": True}) is False)
check("helper: non tx/address route not flagged", SV._r15_txaddr_neg_body("/api/swaps", {"found": False}) is False)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
