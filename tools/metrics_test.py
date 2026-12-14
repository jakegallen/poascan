"""WS11 observability (poascan/metrics.py, flag POASCAN_METRICS) and GET /ops/metrics.
* render(): valid Prometheus text (HELP and TYPE per family, label escaping, None samples skipped, integer-valued
  floats printed without a decimal point).
* gather()/text(): a real snapshot over a temp DB parses, carries the build version, the page cache counters and the
  process RSS gauge, and never an IP, address, user agent, referrer or 64-hex id.
* Auth as the rest of /ops: flag on with the right Bearer token is 200 Prometheus text; the env unset, no header, a wrong
  token or a non-Bearer scheme is the normal 404; a query parameter with the right token is a 400.
* Flag off: /ops/metrics is never routed, so it is byte-identical to an unknown route's 404 even with the right token,
  and the pinned surface stays 146 OpenAPI paths and 63 MCP tools with /ops/metrics in neither.
* No upstream call: POA_BASE points at a local counter that must see zero requests; the indexer is off.
Test tokens are generated at runtime. Usage: python3 tools/metrics_test.py"""
import os, re, secrets, socket, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

EMDASH = chr(0x2014)
IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
HEX64 = re.compile(r"\b[0-9a-fA-F]{64}\b")
ADDR = "poa1" + "Q" * 40

def unit():
    from poascan import metrics as M
    # render(): families to text
    fams = [
        {"name": "t_count_total", "type": "counter", "help": "a help\\line", "samples": [(None, 5)]},
        {"name": "t_gauge", "type": "gauge", "help": "g", "samples": [({"k": 'a"b', "j": "c\\d"}, 2.0), (None, 3.5), (None, None)]},
        {"name": "t_empty", "type": "gauge", "help": "none", "samples": [(None, None)]},
    ]
    txt = M.render(fams)
    lines = txt.splitlines()
    check("render HELP and TYPE for a family", "# HELP t_count_total a help\\\\line" in lines and "# TYPE t_count_total counter" in lines)
    check("render integer counter sample", "t_count_total 5" in lines)
    check("render label escaping", 't_gauge{k="a\\"b",j="c\\\\d"} 2' in lines)
    check("render integer-valued float has no point", 't_gauge{k="a\\"b",j="c\\\\d"} 2' in lines and "t_gauge 3.5" in lines)
    check("render drops a None sample (two t_gauge data lines)", len([l for l in lines if l.startswith("t_gauge{") or l == "t_gauge 3.5"]) == 2 and not any(l.endswith(" None") for l in lines))
    check("render omits an all-None family (no HELP line)", "t_empty" not in txt)
    check("render ends in a newline", txt.endswith("\n"))

    # gather()/text(): a real snapshot over a temp DB
    tmp = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(tmp, "u.db")
    from poascan import db, agentapi as AG
    db.DB_PATH = os.environ["POASCAN_DB"]; db._local.c = None; db.init()
    body = M.text()
    bl = body.splitlines()
    check(f"text parses ({len(bl)} lines)", bool(bl) and all(l.startswith("#") or (" " in l) for l in bl))
    check(f"carries the build version ({AG.VERSION})", ('poascan_build_info{version="%s"} 1' % AG.VERSION) in body)
    check("carries page cache hit and miss counters", "# TYPE poascan_page_cache_hits_total counter" in body and "poascan_page_cache_misses_total" in body)
    check("carries the process RSS gauge", "# TYPE poascan_process_resident_memory_bytes gauge" in body and re.search(r"poascan_process_resident_memory_bytes \d+", body))
    check("carries a memstats passthrough with group and stat labels", re.search(r'poascan_memstats\{group="[a-z]+",stat="[^"]+"\} ', body) is not None)
    check("every sample line has a numeric value", all(re.search(r" -?\d+(?:\.\d+)?(?:e[+-]?\d+)?$", l) for l in bl if not l.startswith("#")))

    # privacy: counts only
    check("no IPv4 in the body", not IPV4.search(body))
    check("no 64-hex id in the body", not HEX64.search(body))
    check("no address in the body", "poa1" not in body and ADDR not in body)
    for bad in ("User-Agent", "user_agent", "Referer", "referrer", "Authorization", "Bearer", "Cookie"):
        check(f"no {bad!r} in the body", bad not in body)

    check("enabled() follows the flag", (os.environ.pop("POASCAN_METRICS", None), os.environ.update(POASCAN_METRICS="0"), not M.enabled(),
                                         os.environ.update(POASCAN_METRICS="1"), M.enabled(), os.environ.update(POASCAN_METRICS="true"), M.enabled())[2] and M.enabled())
    os.environ.pop("POASCAN_METRICS", None)
    check("no em dash in the module or the body", EMDASH not in body and EMDASH not in open(os.path.join(ROOT, "poascan", "metrics.py")).read())

    # pinned surface is untouched: /ops/metrics is private, never in OpenAPI or MCP
    paths = AG.openapi()["paths"]
    check(f"OpenAPI stays 146 paths ({len(paths)})", len(paths) == 146 and not any("metrics" in p for p in paths))
    check(f"MCP stays 63 tools ({len(AG.TOOL_FN)})", len(AG.TOOL_FN) == 63 and not any("metric" in t.lower() for t in AG.TOOL_FN))


def cache():
    """text() memoizes the rendered body for _TTL_S under a lock, so a burst of scrapes runs the sampled gather() walk
    once; an expired window rebuilds."""
    from poascan import metrics as M
    calls = [0]
    orig = M.gather
    def counting():
        calls[0] += 1
        return [{"name": "t_c", "type": "counter", "help": "c", "samples": [(None, calls[0])]}]
    M.gather = counting
    try:
        M._cache["at"] = 0.0; M._cache["body"] = None
        b1 = M.text(); b2 = M.text()
        check(f"two scrapes inside the window run gather once ({calls[0]})", calls[0] == 1)
        check("the second scrape serves the same cached body", b1 == b2 and "t_c 1" in b1)
        M._cache["at"] = time.monotonic() - M._TTL_S - 1.0
        b3 = M.text()
        check(f"an expired window rebuilds ({calls[0]})", calls[0] == 2 and "t_c 2" in b3)
    finally:
        M.gather = orig; M._cache["at"] = 0.0; M._cache["body"] = None


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def req(base, path, headers=None):
    r = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=20) as f: return f.status, dict(f.headers), f.read()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read()

UPSTREAM = []
class Counter(BaseHTTPRequestHandler):
    def do_GET(self): UPSTREAM.append(self.path); self.send_response(503); self.end_headers()
    do_HEAD = do_POST = do_GET
    def log_message(self, *a): pass

def serve(dbp, token, up, flag):
    port = free_port(); env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=dbp, POASCAN_INDEXER="0", POA_BASE=up)
    env.pop("POASCAN_STATS_TOKEN", None); env.pop("POASCAN_METRICS", None)
    if token: env["POASCAN_STATS_TOKEN"] = token
    if flag: env["POASCAN_METRICS"] = "1"
    p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try: urllib.request.urlopen(base + "/healthz", timeout=2); break
        except Exception: time.sleep(0.2)
    return p, base

MPID = re.compile(rb'"mp\d+"')   # CSP nonce in a page varies per request; strip it before a byte compare
def norm(b): return MPID.sub(b"", b)

def server():
    up = ThreadingHTTPServer(("127.0.0.1", 0), Counter); threading.Thread(target=up.serve_forever, daemon=True).start()
    upb = f"http://127.0.0.1:{up.server_address[1]}"
    tmp = tempfile.mkdtemp(); dbp = os.path.join(tmp, "s.db"); tok = secrets.token_urlsafe(32); wrong = secrets.token_urlsafe(32)
    from poascan import db
    db.DB_PATH = dbp; db._local.c = None; db.init(); db._local.c.close(); db._local.c = None

    # flag off: the route is not registered, so /ops/metrics is the normal 404 for that path, token or not. That exact
    # body is the reference an authorized-but-flag-on failure must match (a bad token looks like the route is absent).
    p, base = serve(dbp, tok, upb, flag=False)
    try:
        cmt, _, bmt = req(base, "/ops/metrics", {"Authorization": "Bearer " + tok})
        cmn, _, bmn = req(base, "/ops/metrics")
        check(f"flag off: /ops/metrics is 404 with or without a token ({cmt},{cmn})", cmt == 404 and cmn == 404 and norm(bmt) == norm(bmn))
        ref = norm(bmn)
    finally:
        p.terminate(); p.wait(timeout=10)

    # flag on, token set
    p, base = serve(dbp, tok, upb, flag=True)
    try:
        ca, ha, ba = req(base, "/ops/metrics", {"Authorization": "Bearer " + tok})
        check(f"flag on, right token: 200 ({ca})", ca == 200)
        check(f"flag on: Prometheus content type ({ha.get('Content-Type')})", (ha.get("Content-Type") or "").startswith("text/plain; version=0.0.4"))
        check("flag on: body is metrics", b"poascan_build_info" in ba)
        check(f"flag on: no-store, noindex ({ha.get('Cache-Control')})", ha.get("Cache-Control") == "no-store" and "noindex" in (ha.get("X-Robots-Tag") or ""))
        cn, _, bn = req(base, "/ops/metrics")
        check(f"flag on, no token: 404 byte-identical to the route being absent ({cn})", cn == 404 and norm(bn) == ref)
        cw, _, bw = req(base, "/ops/metrics", {"Authorization": "Bearer " + wrong})
        check(f"flag on, wrong token: 404 byte-identical ({cw})", cw == 404 and norm(bw) == ref)
        cs, _, _ = req(base, "/ops/metrics", {"Authorization": "Token " + tok})
        check(f"flag on, non-Bearer scheme: 404 ({cs})", cs == 404)
        cq, _, _ = req(base, "/ops/metrics?foo=bar", {"Authorization": "Bearer " + tok})
        check(f"flag on, a query parameter: 400 ({cq})", cq == 400)
    finally:
        p.terminate(); p.wait(timeout=10)

    up.shutdown()
    check(f"no upstream call ({len(UPSTREAM)})", not UPSTREAM)


if __name__ == "__main__":
    unit(); cache(); server()
    print(("FAIL " + ", ".join(fails)) if fails else "all metrics checks passed")
    sys.exit(1 if fails else 0)
