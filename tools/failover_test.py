"""1.26.459 minepoa.org failover (poascan/upstream.py, indexer.fetch, hosted route and write checks, /api/health, /api/routes).
Local servers stand in for minepoa.com (A) and minepoa.org (B); no network. Usage: python3 tools/failover_test.py"""
import json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp()
for k in [k for k in os.environ if k.startswith("POASCAN_") or k == "POA_BASE"]: del os.environ[k]
os.environ.update(POASCAN_DB=os.path.join(tmp, "f.db"), POASCAN_INDEXER="0")
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db, indexer as I, hosted as HO, upstream as UP, routehealth as RH, routewatch as RW, server as SV
db.init()
CHAIN = {"chain_id": "poa-mainnet-1", "beacon_genesis": 1692803367, "grade_quorum": 3}
db.put_blob("params", CHAIN)

# ---- local hosts ----
class Host:
    def __init__(self, name):
        self.name, self.mode, self.hits, self.chain, self.etag = name, "ok", [], "poa-mainnet-1", None
        h = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                h.hits.append((self.path, self.headers.get("If-None-Match")))
                m = h.mode
                if m == "timeout": time.sleep(2.5); return
                if m == "500": return self._send(500, {"error": "boom"})
                if m == "502": return self._send(502, {"error": "bad gateway"})
                if m == "429": return self._send(429, {"error": "slow down"}, {"Retry-After": "7"})
                if m == "halted": return self._send(503, {"error": "endpoint temporarily halted, API hardening in progress"})
                if m == "warming": return self._send(503, {"error": "warming up", "phase": "replay", "retry_after_seconds": 30, "elapsed": 12}, {"Retry-After": "30"})
                if m == "redirect_status" and self.path.startswith("/api/status"): m = "redirect"
                if m == "redirect": self.send_response(302); self.send_header("Location", other_url()); self.end_headers(); return
                if m == "404": return self._send(404, {"error": "not found"})
                if self.path.startswith("/api/status"): return self._send(200, {"chain_id": h.chain, "checkpoint": {"height": 5, "cutoff_ts": 1}, "epochs_closed": 1, "txs": 3, "supply": "100.0"}, {"ETag": h.etag} if h.etag else {})
                if self.path.startswith("/api/params"): return self._send(200, dict(CHAIN, chain_id=h.chain))
                if self.path.startswith("/api/hosted/"): return self._send(401, {"error": "missing key"})
                return self._send(200, {"active": [], "n": 1})
            def _send(self, code, body, hd=None):
                b = json.dumps(body).encode(); self.send_response(code); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                for k, v in (hd or {}).items(): self.send_header(k, v)
                self.end_headers(); self.wfile.write(b)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
    def n(self, prefix=""): return len([p for p, _ in self.hits if p.startswith(prefix)])
A, B, C = Host("A"), Host("B"), Host("C")   # C: a third host a redirect points at
def other_url(): return C.url + "/api/notices"

# ---- pure rules on the real hostnames ----
check("valid_base: exact https hosts only", UP.valid_base("https://minepoa.org") and UP.valid_base("https://minepoa.com")
      and not any(UP.valid_base(b) for b in ("http://minepoa.org", "https://minepoa.org.evil.io", "https://evil.io", "https://minepoa.org:8443", "https://user@minepoa.org",
                                              "https://minepoa.org/x", "https://www.minepoa.org", "https://minepoa.org?x=1", "https://minepoa.com@evil.io", "")))
check("com has org as its alternate and org has com; a test server has none", UP.alt_for("https://minepoa.com") == "https://minepoa.org"
      and UP.alt_for("https://minepoa.org") == "https://minepoa.com" and UP.alt_for("http://127.0.0.1:9") is None and UP.alt_for("https://minepoa.net") is None)
UP.reset()
check("plan: primary then alternate, one retry at most", UP.plan("https://minepoa.com", "/api/status") == ["https://minepoa.com", "https://minepoa.org"])
check("plan: the close list never fails over", UP.plan("https://minepoa.com", "/api/epochs") == ["https://minepoa.com"])
check("plan: retry off (single-id reads) stays on the primary", UP.plan("https://minepoa.com", "/api/status", retry=False) == ["https://minepoa.com"])
t0 = 1_800_000_000.0
for i in range(UP.FAIL_N): UP.note_fail("https://minepoa.com", "timed out", now=t0 + i)
check("breaker opens after FAIL_N failures in a row", UP.is_open("https://minepoa.com", t0 + UP.FAIL_N) and not UP.is_open("https://minepoa.org", t0))
check("open breaker: alternate first, primary the single retry", UP.plan("https://minepoa.com", "/api/status", now=t0 + 10) == ["https://minepoa.org", "https://minepoa.com"])
check("cool-off over: the primary is probed first again", UP.plan("https://minepoa.com", "/api/status", now=t0 + 2 + UP.COOL_S + 1) == ["https://minepoa.com", "https://minepoa.org"])
for i in range(UP.FAIL_N): UP.note_fail("https://minepoa.org", "timed out", now=t0 + i)
check("both breakers open: primary only, never a pair", UP.plan("https://minepoa.com", "/api/status", now=t0 + 10) == ["https://minepoa.com"])
UP.note_ok("https://minepoa.com", "/api/status"); UP.note_ok("https://minepoa.org")
check("a success closes the breaker", not UP.is_open("https://minepoa.com") and UP.plan("https://minepoa.com", "/api/status")[0] == "https://minepoa.com")

# ---- identity guard rules ----
ok, why = UP.same_chain(dict(CHAIN), dict(chain_id="poa-mainnet-1", beacon_genesis=1692803367))
check("same chain id and genesis: ok", ok)
check("other chain id: refused", not UP.same_chain(dict(CHAIN, chain_id="poa-testnet-9"), dict(chain_id="poa-mainnet-1", beacon_genesis=1692803367))[0])
check("other genesis: refused", not UP.same_chain(dict(CHAIN, beacon_genesis=1), dict(chain_id="poa-mainnet-1", beacon_genesis=1692803367))[0])
check("no stored baseline: refused (never guess a chain)", not UP.same_chain(dict(CHAIN), {})[0] and not UP.same_chain(None, dict(chain_id="x", beacon_genesis=1))[0])

# ---- fetch() against two local hosts ----
_valid0 = UP.valid_base; _hosts0 = UP.ALLOWED_HOSTS; UP.ALLOWED_HOSTS = ("127.0.0.1",)   # local servers show by name; any other base shows as custom
UP.valid_base = lambda b: b in (A.url, B.url)
UP.ALTS = {A.url: B.url}
I.BASE = A.url
UP.GUARD_TIMEOUT_S = 3
def reset(a="ok", b="ok", chain="poa-mainnet-1"):
    UP.reset(); A.hits.clear(); B.hits.clear(); C.hits.clear(); A.mode, B.mode = a, b; A.chain = B.chain = chain; A.etag = None
    db.write("DELETE FROM fetch_log")
    I._hold[0] = 0.0; I._etags.clear(); I._lastmod.clear(); I._valid_host.clear()
def rd(path="/api/status", **kw):
    try: return I.fetch(path, timeout=kw.pop("timeout", 1), **kw)
    except I.Busy as e: return e

reset()
r = rd()
check("good primary: one request to A, none to B", isinstance(r, dict) and A.n("/api/status") == 1 and not B.hits)
check("a good day never reads the identity check", A.n("/api/params") == 0 and B.n("/api/params") == 0)

reset("500"); r = rd()
check("5xx on A: retried once on B, which answers", isinstance(r, dict) and A.n("/api/status") == 1 and B.n("/api/status") == 1)
check("the identity check read B's /api/params once, never A's", B.n("/api/params") == 1 and A.n("/api/params") == 0)
check("served host is B", UP.current_host() == UP.host_of(B.url) and UP.public(A.url)["serving"] == UP.host_of(B.url))
r = rd(); check("a second failover inside the window reuses the identity check", B.n("/api/params") == 1 and B.n("/api/status") == 2)

reset("timeout"); t = time.time(); r = rd(timeout=1)
check("read timeout on A: retried once on B", isinstance(r, dict) and B.n("/api/status") == 1 and time.time() - t < 3.5)
reset("502"); r = rd(); check("502 on A: retried on B", isinstance(r, dict) and B.n("/api/status") == 1)
reset("warming"); r = rd(); check("503 warming on A: retried on B", isinstance(r, dict) and B.n("/api/status") == 1)
reset("500", "500"); r = rd()
check("both fail: the first error is raised, no loop; B was only asked its identity check, which also failed", isinstance(r, I.Busy) and A.n("/api/status") == 1 and B.n("/api/status") == 0 and B.n("/api/params") == 1 and "HTTP 500" in str(r))
reset("halted"); r = rd()
check("503 with the halt text on A: an answer, not a failover case (B not asked)", isinstance(r, I.Notice) and not B.hits)
reset("429"); r = rd()
check("429 on A: no failover and the host-wide hold is set", isinstance(r, I.Busy) and not B.hits and I._hold[0] > time.time())
reset("404"); r = rd("/api/notices"); check("404 on A: no failover", isinstance(r, I.Busy) and not B.hits)
reset("500"); r = rd("/api/explorer/tx/" + "a" * 64, soft=True)
check("single-id (soft) reads never get a second host", isinstance(r, I.Busy) and not B.hits and A.n("/api/explorer/tx/") == 1)
reset("500"); r = rd("/api/epochs")
check("the close list never fails over", isinstance(r, I.Busy) and not B.hits)

# chain identity
reset("500", chain="poa-mainnet-1"); B.chain = "other-chain"; r = rd()
check("B names another chain: its data is never used", isinstance(r, I.Busy) and B.n("/api/status") == 0 and B.n("/api/params") == 1)
check("the refusal is shown in /api/health", UP.public(A.url)["alternate_identity"]["ok"] is False and "differs" in UP.public(A.url)["alternate_identity"]["why"])
reset("500"); B.chain = "other-chain"; UP._guard[B.url] = dict(ok=True, at=time.time(), why="")   # a stale pass, then B turns out to be another chain
r = rd(); check("a status answer from B with another chain_id is refused on arrival", isinstance(r, I.Busy) and UP.public(A.url)["alternate_identity"]["ok"] is False)
db.put_blob("params", {}); reset("500"); r = rd()
check("no stored chain identity: no failover at all", isinstance(r, I.Busy) and B.n("/api/status") == 0)
db.put_blob("params", CHAIN)

# redirects
reset("500"); B.mode = "redirect_status"; r = rd()
check("a redirect from B is not followed (third host never reached)", isinstance(r, I.Busy) and not C.hits and B.n("/api/status") == 1)

# conditional validators stay with their host
reset(); A.etag = '"v1"'; rd(cond=True); r1 = rd(cond=True)
check("validator learned on A is sent back to A", A.hits[-1][1] == '"v1"')
A.mode = "500"; B.hits.clear(); rd(cond=True)
check("validator learned on A is never sent to B", B.n("/api/status") == 1 and B.hits[0][1] is None)

# breaker over real calls
reset("500")
for i in range(UP.FAIL_N): rd()
na = A.n("/api/status"); nb = B.n("/api/status")
check("FAIL_N failed reads: A tried each time, B answered each time", na == UP.FAIL_N and nb == UP.FAIL_N)
r = rd(); check("breaker open: B first, A untouched, one request in total", isinstance(r, dict) and A.n("/api/status") == na and B.n("/api/status") == nb + 1)
UP._hosts[A.url]["open_until"] = time.time() - 1
r = rd(); check("cool-off over: A probed first; still down, so B answers (two requests, never at once)", A.n("/api/status") == na + 1 and B.n("/api/status") == nb + 2 and UP.is_open(A.url))
A.mode = "ok"; UP._hosts[A.url]["open_until"] = time.time() - 1
r = rd(); check("A back: the probe succeeds, breaker closes, B not asked", isinstance(r, dict) and not UP.is_open(A.url) and B.n("/api/status") == nb + 2)
r = rd(); check("and the next read stays on A", A.n("/api/status") == na + 3 and UP.current_host() == UP.host_of(A.url))

# ---- hosted route and write checks (keyless GETs) ----
HO.BASE = A.url
reset("500"); code, body = HO._get("/api/hosted/mine")
check("route check: 5xx on A retried once on B", code == 401 and A.n("/api/hosted/mine") == 1 and B.n("/api/hosted/mine") == 1)
reset("halted"); code, body = HO._get("/api/hosted/mine")
check("route check: the halt answer is an answer (no retry)", code == 503 and b"halted" in body and not B.hits and HO.classify(code, body) == "paused")
reset("timeout"); HO.TIMEOUT = 1; code, body = HO._get("/api/hosted/grade"); HO.TIMEOUT = 10
check("route check: a timeout on A is retried on B", code == 401 and B.n("/api/hosted/grade") == 1)
reset("500", "500"); code, body = HO._get("/api/hosted/mine")
check("route check: 5xx everywhere returns the 5xx as before, A asked once", code == 500 and A.n("/api/hosted/mine") == 1 and B.n("/api/hosted/mine") == 0)
reset("500"); HO.WRITE_TIMEOUT = 3; code, body = HO._write_get(); HO.WRITE_TIMEOUT = 15
check("write check (a GET): read failover to B", code == 401 and B.n("/api/hosted/swap-offer") == 1 and HO.swap_route()["upstream_host"] == UP.host_of(B.url))
req = HO.write_request(B.url)
check("write check request is still keyless, bodyless and on the host asked", req.get_method() == "GET" and req.data is None and req.full_url == B.url + "/api/hosted/swap-offer")
reset("500"); seen = []
def post_do(b): seen.append(b); raise OSError("timed out")
try: UP.call(A.url, "/api/hosted/send", post_do, lambda e: True, method="POST")
except OSError: pass
check("a write (non-GET) stays on the host it started on", seen == [A.url])

# ---- exposure ----
reset("500"); rd("/api/anchors"); rd("/api/explorer/tx/" + "b" * 64, soft=True)
UP.reset(); UP.note_ok(B.url, "/api/anchors"); UP.note_ok(A.url, "/api/explorer/tx/:id")
rts = {r["id"]: r for r in RH.routes([])}
check("routes rows carry upstream_host: anchors from B, tx lookup from A, unread routes null",
      rts["anchors"]["upstream_host"] == UP.host_of(B.url) and rts["tx_lookup"]["upstream_host"] == UP.host_of(A.url) and rts["mining"]["upstream_host"] is None)
pub = RW.public()
check("/api/routes: top level upstream_host, per route upstream_host, upstream block", "upstream_host" in pub and all("upstream_host" in r for r in pub["routes"]) and pub["upstream"]["primary"] == UP.host_of(I.BASE) and "hosts" in pub["upstream"])
h = SV.api("/api/health", {})[0]
check("/api/health: upstream_host, upstream block, every route row has upstream_host", h["upstream_host"] == UP.host_of(A.url) or h["upstream_host"] == UP.host_of(B.url)
      and "upstream" in h and all("upstream_host" in r for r in h["routes"]) and "upstream_host" in h["swap_route"])
check("existing health fields are untouched", all(k in h for k in ("ok", "state", "routes", "feeds", "route_halts", "swap_route", "load_1h", "fast_index")))
UP.valid_base = _valid0; UP.ALLOWED_HOSTS = _hosts0
check("a base outside minepoa.com and .org is shown as custom, never its address", UP.host_of("http://127.0.0.1:9") == "custom" and UP.host_of("https://minepoa.org") == "minepoa.org" and UP.host_of("") is None)
UP.ALTS = {"https://minepoa.com": "https://minepoa.org", "https://minepoa.org": "https://minepoa.com"}
check("public(): primary com, alternate org on the real bases", UP.public("https://minepoa.com")["alternate"] == "minepoa.org" and UP.public("https://minepoa.com")["primary"] == "minepoa.com")
src = open(os.path.join(ROOT, "poascan", "upstream.py"), encoding="utf-8").read()
check("upstream.py reads no key, vault or environment secret", not any(w in src.lower() for w in ("authorization", "vault", "keysafe", "api_key", "secret")))
print("\n%d failed" % len(fails) if fails else "\nall passed"); sys.exit(1 if fails else 0)
