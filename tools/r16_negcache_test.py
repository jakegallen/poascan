"""WS36 item 3 (F-12 negative caching, CODE side only), behind POASCAN_WS36_R16_FIXES. H.send is the single guarantee
that every negative or unavailable tx response (200 found/available:false, 404, 429, 503), GET or HEAD, carries
Cache-Control, CDN-Cache-Control AND Cloudflare-CDN-Cache-Control: no-store. A positive found tx keeps its caching, and a
pre-existing micro-cache negative entry is discarded and rebuilt. Flag off: byte-identical to 708afa43 (no third header).

No network: poascan.server.api is stubbed; the REAL H.send runs through a header-capturing handler. The Cloudflare edge
cache rule itself is out of scope (Jake's change). Run: python3 tools/r16_negcache_test.py"""
import email.message, io, os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r16negcache.db"), POA_BASE="http://127.0.0.1:9")
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)

from poascan import db
db.init()
import poascan.server as SV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

TID = "a" * 64
NEG = '{"found": false, "available": false, "tx": "%s", "node": "paused"}' % TID
POS = '{"found": true, "id": "%s", "type": "transfer", "final": 1}' % TID

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

class TH(SV.H):
    def __init__(self, path, command="GET"):
        self._t0 = None
        self.path = path; self.command = command
        self.client_address = ("172.16.5.2", 12345)
        self.headers = hdrs({"User-Agent": "test", "Host": "poascan.io"})
        self.out_headers = {}; self.out_code = None; self.wfile = io.BytesIO()
    def send_response(self, code, message=None): self.out_code = code
    def send_header(self, k, v): self.out_headers[k] = v
    def end_headers(self): pass

def emit(path, code, body, ctype="application/json", command="GET"):
    h = TH(path, command); h.send(code, body, ctype); return h.out_code, h.out_headers

THREE = ("Cache-Control", "CDN-Cache-Control", "Cloudflare-CDN-Cache-Control")
def all_nostore(hd):
    return all(hd.get(k) == "no-store" for k in THREE)

# ---------------- flag OFF: byte-identical, no Cloudflare-CDN-Cache-Control added by WS36 ----------------
_, hd = emit("/api/tx/" + TID, 200, NEG)
check("off: negative 200 has NO Cloudflare-CDN-Cache-Control", "Cloudflare-CDN-Cache-Control" not in hd)
_, hd = emit("/api/v1/tx/" + TID, 404, '{"error":"transaction not found"}')
check("off: 404 has NO Cloudflare-CDN-Cache-Control", "Cloudflare-CDN-Cache-Control" not in hd)

# ---------------- flag ON ----------------
os.environ["POASCAN_WS36_R16_FIXES"] = "1"
for route in ("/api/tx/" + TID, "/api/v1/tx/" + TID):
    _, hd = emit(route, 200, NEG)
    check(f"on: {route} negative 200 -> all three no-store", all_nostore(hd))
    _, hd = emit(route, 404, '{"error":"not found"}')
    check(f"on: {route} 404 -> all three no-store", all_nostore(hd))
    _, hd = emit(route, 503, '{"error":"unavailable"}')
    check(f"on: {route} 503 -> all three no-store", all_nostore(hd))
    _, hd = emit(route, 429, '{"error":"rate"}')
    check(f"on: {route} 429 -> all three no-store", all_nostore(hd))
    _, hd = emit(route, 200, NEG, command="HEAD")
    check(f"on: {route} HEAD negative -> all three no-store", all_nostore(hd))

# ---------------- positive tx keeps its caching (not forced no-store by WS36) ----------------
_, hd = emit("/api/tx/" + TID, 200, POS, ctype="application/json")
check("on: positive 200 is NOT forced no-store by WS36", "Cloudflare-CDN-Cache-Control" not in hd)

# ---------------- a non-tx route is untouched ----------------
_, hd = emit("/api/address/poa1" + "q" * 38, 200, NEG)
check("on: non-tx route gets no Cloudflare-CDN-Cache-Control from item 3", "Cloudflare-CDN-Cache-Control" not in hd)

# ---------------- pure helper ----------------
check("helper: 404 negative", SV._r16_tx_negative(404, b"", "application/json") is True)
check("helper: 200 found:false negative", SV._r16_tx_negative(200, NEG, "application/json") is True)
check("helper: 200 positive not negative", SV._r16_tx_negative(200, POS, "application/json") is False)
check("helper: 200 non-json not negative", SV._r16_tx_negative(200, NEG, "text/html") is False)
check("helper: TX_API_RX matches /api/tx/<hex>", bool(SV.TX_API_RX.match("/api/tx/" + TID)))
check("helper: TX_API_RX rejects address", not SV.TX_API_RX.match("/api/address/poa1" + "q" * 38))

os.environ.pop("POASCAN_WS36_R16_FIXES", None)
print(("FAILED " + ", ".join(fails)) if fails else "all r16 negcache checks passed")
sys.exit(1 if fails else 0)
