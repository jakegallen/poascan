"""ITEM D: response-bytes cache (POASCAN_RESP_BYTES_CACHE). The generic _micro cache deliberately skips swap reads, so a
swap LIST read is re-serialized + re-prepped + re-gzipped on every request. With the flag on the final response bytes
(post prep + r16 fill-apply), the folded ETag and the 200 header set are cached per (path, canonical filter qs, version,
v1off), stale on a version move OR a next_flip expiry boundary (the SHARED TRAP, same as item C). This drives the REAL
H.send (gzip, headers, 304) through a socketless handler and proves: off-vs-on identical status + body (identity AND
gzip-decompressed) + headers; If-None-Match 304 same headers; a swap write changes body+ETag both modes; an unrelated
fetch_log write does NOT move a VER_GEN entry; an expiry crossing changes the body at the same moment; a bad param 400s
identically and is never stored; csv/segment are never stored; N parallel cold builds the bytes once. Temp db, no network.
Usage: python3 tools/swap_resp_bytes_test.py"""
import email.message, gzip, hashlib, io, json, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "respbytes.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0",
                  POASCAN_MAINTENANCE="0", POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
                  POASCAN_RESP_BYTES_CACHE="1", POASCAN_SWAP_VER_GEN="1")

from poascan import db
db.init()
import poascan.server as SRV
import poascan.swap as SW
A = sys.modules["poascan.swap.api"]   # the package shadows the submodule name "api"; reach the module via sys.modules
from poascan.swap import store as S

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))

check("flag reads on", SRV._RESP_BYTES is True)

MK1 = "poa1" + "a" * 40
FAR = 2_000_000_000
def row(i, status="open", chain="SOL", asset="SOL", want=1.5, poa=10.0, ver=1, expires=FAR):
    return {"offer_id": "%064x" % (0x9000 + i), "status": status, "chain": chain, "asset": asset, "want": want, "poa": poa,
            "version": ver, "takeable": True, "maker": MK1, "created_ts": 1_700_000_000 + i, "expires_ts": expires,
            "fill_ts": None, "fill_txid": None, "taker": None, "node_state": None}
DATA = [row(i, status=("open" if i % 2 else "filled"), chain=("SOL" if i % 3 else "ETH"), want=1.0 + i * 0.1) for i in range(12)]
def tag_for(data):   # the data-derived base tag _build/_cached stores as cached[2], so a data change gives a new ETag
    return 'W/"' + hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
TAG = tag_for(DATA)

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class RH(SRV.H):
    def __init__(self, path, headers=None):
        self.path = path; self.command = "GET"; self.client_address = ("127.0.0.1", 1)
        self.headers = _hdrs(dict({"User-Agent": "t", "Host": "poascan.io"}, **(headers or {})))
        self._status = None; self._hlist = []; self.wfile = io.BytesIO()
    def send_response(self, code, *a): self._status = code
    def send_header(self, k, v): self._hlist.append((k, str(v)))
    def end_headers(self): pass
    def log_message(self, *a): pass

def serve(qs, headers=None, data=None, path="/api/swaps"):
    d = DATA if data is None else data
    h = RH(path + ("?" + "&".join("%s=%s" % (k, v[0]) for k, v in qs.items()) if qs else ""), headers)
    h._serve_swap_cached("/api/swaps", qs, ([dict(r) for r in d], True, tag_for(d)))
    return h._status, h._hlist, h.wfile.getvalue()

def decoded(status, hlist, body):
    hd = {}
    for k, v in hlist: hd.setdefault(k.lower(), v)
    plain = gzip.decompress(body) if hd.get("content-encoding") == "gzip" else body
    return status, hlist, plain

GZ = {"Accept-Encoding": "gzip"}
def both(qs, headers=None, data=None, clear=True):
    SRV._RESP_BYTES = False
    off = decoded(*serve(qs, headers, data))
    SRV._RESP_BYTES = True
    if clear:
        with SRV._rb_lock: SRV._rb.clear(); SRV._rb_build.clear()
    cold = decoded(*serve(qs, headers, data))     # cold: builds + stores
    warm = decoded(*serve(qs, headers, data))     # warm: served from cache
    return off, cold, warm

# ---------------- off-vs-on identical status + body (identity AND gzip) + headers, cold and warm ----------------
FILTERS = [{}, {"status": ["open"]}, {"status": ["filled"], "include_expired": ["1"]}, {"version": ["1"]},
           {"chain": ["SOL"]}, {"max_price": ["1.5"]}, {"takeable": ["1"]}, {"maker": [MK1]}, {"asset": ["ETH"]},
           {"side": ["buy"]}, {"limit": ["3"]}, {"offset": ["2"], "limit": ["4"]}, {"status": ["open"], "chain": ["SOL"]}]
bad = None
for f in FILTERS:
    for hz in (None, GZ):
        off, cold, warm = both(f, hz)
        if not (off[0] == cold[0] == warm[0] == 200 and off[2] == cold[2] == warm[2] and off[1] == cold[1] == warm[1]):
            bad = (f, hz, off[0], cold[0], warm[0]); break
    if bad: break
check("off-vs-on (cold AND warm): identical status, body bytes (identity + gzip-decompressed) and header list", bad is None)
if bad: print("   first mismatch:", bad)

# identity and gzip of the SAME request agree once decompressed, and the gzip Content-Length matches between cold+warm
io_, ig_ = both({"status": ["open"]}, None)[2], both({"status": ["open"]}, GZ)[2]
check("identity body == gzip body decompressed (same request)", io_[2] == ig_[2] and dict(ig_[1]).get("Content-Encoding") == "gzip")

# ---------------- If-None-Match -> 304 with identical headers both modes, warm too ----------------
etag = SRV._swap_etag_fold(TAG, "/api/swaps", {"status": ["open"]})
SRV._RESP_BYTES = False
o304 = serve({"status": ["open"]}, {"If-None-Match": etag})
SRV._RESP_BYTES = True
with SRV._rb_lock: SRV._rb.clear()
serve({"status": ["open"]}, GZ)                              # warm the entry first (a 304 is never stored as an entry)
n304 = serve({"status": ["open"]}, {"If-None-Match": etag})  # warm hit -> 304 from the stored tag
check("If-None-Match matches -> 304 identical status + headers off-vs-on", o304[0] == n304[0] == 304 and o304[1] == n304[1])
check("a 304 is not stored as a cache entry (only 200 bodies are)", all(e[1] for e in SRV._rb.values()))   # every stored entry carries a tag; 304 added none

# ---------------- a swap write changes body + ETag in BOTH modes ----------------
def etag_of(hlist): return dict((k.lower(), v) for k, v in hlist).get("etag")
with SRV._rb_lock: SRV._rb.clear()
SRV._RESP_BYTES = True
_s1, _h1, _b1 = serve({}, GZ); serve({}, GZ)                 # cold then warm (cache populated)
db.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, created_ts, expires_ts) VALUES(?,?,?,?,?,?,?,?,?)",
         ("%064x" % 0xBEEF, MK1, 10.0, "SOL", "SOL", 7.7, "open", 1_700_900_000, FAR))
A._ver_memo[0] = 0.0   # the swap write bumped swap_gen; drop the 1 s version memo so the new generation is seen now
data2 = [dict(r) for r in DATA] + [row(99, status="open", want=7.7)]
_s2, _h2, _b2 = serve({}, GZ, data=data2)                   # version bumped -> new key -> rebuild from new data
on_changed = (_b1 != _b2 and etag_of(_h1) != etag_of(_h2))
SRV._RESP_BYTES = False
_o1 = serve({}, GZ); _o2 = serve({}, GZ, data=data2)
off_changed = (_o1[2] != _o2[2] and etag_of(_o1[1]) != etag_of(_o2[1]))
check("a swap write changes body + ETag in both modes (version-keyed rebuild)", on_changed and off_changed)

# ---------------- an unrelated fetch_log write does NOT move a VER_GEN entry (served from cache) ----------------
SRV._RESP_BYTES = True
SRV._RESP_BYTES_DEBUG = True
A._ver_memo[0] = 0.0   # drop the 1 s version memo so the next read recomputes the generation token
try:
    with SRV._rb_lock: SRV._rb.clear()
    serve({"status": ["open"]}, GZ)                          # cold: store under the current version
    db.write("INSERT OR REPLACE INTO fetch_log(endpoint,last_ok,fails,next_at,bytes) VALUES(?,?,0,0,100)", (A.C.SWAPS_EP, int(time.time())))
    A._ver_memo[0] = 0.0
    s, hl, _ = serve({"status": ["open"]}, GZ)               # VER_GEN on: the token did not move -> warm hit
    hit = dict((k.lower(), v) for k, v in hl).get("x-poascan-resp-cache")
    check("VER_GEN on: an unrelated fetch_log poll leaves the entry a HIT (not rebuilt)", hit == "hit")
finally:
    SRV._RESP_BYTES_DEBUG = False

# the body is still byte-identical to a flag-off serve after that fetch_log write (correctness, not just a hit)
SRV._RESP_BYTES = False
oa = decoded(*serve({"status": ["open"]}, GZ))
SRV._RESP_BYTES = True
na = decoded(*serve({"status": ["open"]}, GZ))
check("body stays byte-identical off-vs-on after the fetch_log write", oa[2] == na[2] and oa[1] == na[1])

# ---------------- the SHARED TRAP: an expiry crossing changes the body at the same moment both modes ----------------
A._VER_GEN = False   # scan-based version is stable across a pure clock advance (no DB write), so only next_flip invalidates
EXP = 1_800_000_000
open_row = [row(0, status="open", expires=EXP)]
expired_row = [dict(open_row[0], status="expired")]
_realtime = time.time; CLK = [float(EXP - 10)]
time.time = lambda: CLK[0]
try:
    with SRV._rb_lock: SRV._rb.clear()
    SRV._RESP_BYTES = True
    b_before = decoded(*serve({"status": ["open"]}, GZ, data=open_row))[2]      # cold at T < expires
    b_before2 = decoded(*serve({"status": ["open"]}, GZ, data=open_row))[2]     # warm at T < expires (now < next_flip)
    CLK[0] = float(EXP + 5)
    b_after = decoded(*serve({"status": ["open"]}, GZ, data=expired_row))[2]     # now >= next_flip -> rebuild, offer gone
    SRV._RESP_BYTES = False
    o_after = decoded(*serve({"status": ["open"]}, GZ, data=expired_row))[2]
    ok = (json.loads(b_before) == json.loads(b_before2) and len(json.loads(b_before)) == 1
          and json.loads(b_after) == json.loads(o_after) == [])
    check("expiry crossing: body held before next_flip, then rebuilt to the expired result at the boundary, matching flag-off", ok)
finally:
    time.time = _realtime
    A._VER_GEN = True

# ---------------- a bad param 400s identically and is NEVER stored; csv/segment are never stored ----------------
with SRV._rb_lock: SRV._rb.clear()
SRV._RESP_BYTES = True
_n = len(SRV._rb)
sb, _, bodyb = serve({"status": ["nope"]}, GZ)
check("a bad param 400s and stores nothing", sb == 400 and len(SRV._rb) == _n)
SRV._RESP_BYTES = False
sb0, _, body0 = serve({"status": ["nope"]}, GZ)
check("the 400 body is identical off-vs-on", sb0 == 400 and body0 == bodyb)
SRV._RESP_BYTES = True
with SRV._rb_lock: SRV._rb.clear()
serve({"format": ["csv"]}, GZ)
check("a csv request is not stored in the response-bytes cache", not SRV._rb)
serve({"segment": ["a"]}, GZ)
check("a segment request is not stored in the response-bytes cache", not SRV._rb)

# ---------------- single-flight: N parallel cold requests build the bytes exactly once ----------------
with SRV._rb_lock: SRV._rb.clear(); SRV._rb_build.clear()
cnt = [0]; _entry = SRV.H._swap_list_entry
def counting(self, *a):
    cnt[0] += 1; time.sleep(0.03); return _entry(self, *a)   # one call == one real response-bytes build
SRV.H._swap_list_entry = counting
try:
    def worker(): serve({"status": ["open"]}, GZ)
    ts = [threading.Thread(target=worker) for _ in range(8)]
    for x in ts: x.start()
    for x in ts: x.join()
finally:
    SRV.H._swap_list_entry = _entry
check("single-flight: 8 parallel cold requests build the response bytes once", cnt[0] == 1)

check("no em or en dash in this test", not any(c in open(os.path.abspath(__file__), encoding="utf-8").read() for c in DASH))

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)   # importing swap.api starts a non-daemon warm thread; exit without waiting on it
