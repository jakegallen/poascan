"""1.26.455 API review: one JSON error shape on /api, 405 with Allow, 414 over 4 KB, leaderboard unknown tab 400, the /api/v1
index, /.well-known/api-catalog, Link and Deprecation headers, the spec additions, the llms.txt limits section and minepoa
warming (ready_eta_seconds, x-poa-warming). The swap routes POASwap ingests keep their bodies byte for byte."""
import json, os, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import nodewarm as NW
NW._active.clear()
f = NW.parse({"error": "warming", "phase": "replay", "ready_eta_seconds": 90})
check("warming: ready_eta_seconds is read", f and f.get("ready_eta_s") == 90 and f.get("phase") == "replay")
check("warming: the bare {error, retry_after_seconds} shape is still not a record", NW.parse({"error": "warming", "retry_after_seconds": 15}) is None)
check("warming: the x-poa-warming header alone marks a warming 503", (NW.parse({"error": "busy"}, {"x-poa-warming": "index"}) or {}).get("phase") == "index")
check("warming: an implausible ETA is ignored", "ready_eta_s" not in (NW.parse({"error": "warming", "phase": "x", "ready_eta_seconds": 10 ** 9}) or {}))
NW._save = lambda: None
NW.record("/api/status", f, now=1000.0, retry=15)
pub = NW.public(now=1030.0)
check("warming: public() gives ready_at and a counting down ready_eta_seconds", pub and pub["ready_at"] == 1090 and pub["ready_eta_seconds"] == 60)
NW._active.clear()

s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
tmp = tempfile.mkdtemp()
env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{port}"
def req(path, method="GET"):
    r = urllib.request.Request(B + path, method=method, headers={"User-Agent": "api-review-test"})
    try:
        with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read().decode()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
try:
    for _ in range(100):
        try:
            if req("/healthz")[0] == 200: break
        except Exception: pass
        time.sleep(0.2)
    c, h, b = req("/api/v1/nope")
    check("404 on an unknown route: error and code not_found, CORS", c == 404 and json.loads(b) == {"error": "unknown endpoint", "code": "not_found"} and h.get("Access-Control-Allow-Origin") == "*")
    c, h, b = req("/api/v1/leaderboard/bogus"); d = json.loads(b)
    check("leaderboard unknown tab is a 400 (was 200) with tabs and code", c == 400 and d["code"] == "bad_request" and "richlist" in d["tabs"])
    c, h, b = req("/api/v1/epochs", "POST"); d = json.loads(b)
    check("POST on /api is a JSON 405 with Allow", c == 405 and d["code"] == "method_not_allowed" and d["allow"] == ["GET", "HEAD"] and h.get("Allow") == "GET, HEAD")
    c, h, b = req("/api/v1/epochs", "DELETE")
    check("DELETE on /api is a JSON 405", c == 405 and json.loads(b)["code"] == "method_not_allowed")
    c, h, b = req("/api/v1/epochs?x=" + "a" * 5000)
    check("a query string over 4096 characters is 414 uri_too_long", c == 414 and json.loads(b)["code"] == "uri_too_long")
    c, h, b = req("/api/v1/epochs?limit=abc")
    check("400 keeps its message and adds code", c == 400 and json.loads(b) == {"error": "limit must be an integer from 1 to 1000", "code": "bad_request"})
    c, h, b = req("/api/v1/swaps?status=zz")
    check("swap list 400 body: error plus code only (1.26.457, POASwap agreed)", c == 400 and set(json.loads(b)) == {"error", "code"})
    c, h, b = req("/api/v1/swaps/nope")
    check("swap offer 404 body: error plus code only", c == 404 and b == '{"error": "unknown endpoint", "code": "not_found"}')
    c, h, b = req("/api/v1/swaps?x=" + "a" * 5000)
    check("the swap list is not given the 414", c != 414)
    c, h, b = req("/api/v1/health"); d = json.loads(b)
    check("/health keeps its own 503 body (ok false, no code)", c in (200, 503) and "ok" in d and "code" not in d)
    c, h, b = req("/mcp", "PUT")
    check("/mcp is not given the /api error shape", "code" not in b)
    c, h, b = req("/api/v1"); d = json.loads(b)
    check("/api/v1 is a JSON index with docs, groups, limits and errors", c == 200 and d["docs"]["openapi"].endswith("/openapi.json") and d["groups"] and d["endpoints"] > 100
          and d["errors"]["codes"]["uri_too_long"] == 414 and 'rel="service-desc"' in h.get("Link", ""))
    import http.client
    hc = http.client.HTTPConnection("127.0.0.1", port, timeout=30); hc.request("GET", "/api", headers={"User-Agent": "api-review-test"}); r = hc.getresponse(); r.read()
    check("/api stays the docs redirect", r.status == 301 and (r.getheader("Location") or "").startswith("/live")); hc.close()
    c, h, b = req("/.well-known/api-catalog"); d = json.loads(b)
    check("api-catalog is an RFC 9727 linkset", c == 200 and h["Content-Type"].startswith("application/linkset+json") and d["linkset"][0]["service-desc"][0]["href"].endswith("/openapi.json"))
    c, h, b = req("/openapi.json"); o = json.loads(b)
    check("openapi.json carries the Link header", 'rel="api-catalog"' in h.get("Link", ""))
    check("spec: governance settlement, standing-changes, never-established, community-topics and /earn are documented",
          all(p in o["paths"] for p in ("/api/v1/governance/settlement", "/api/v1/governance/standing-changes", "/api/v1/governance/never-established", "/api/v1/governance/community-topics", "/api/v1/earn")))
    check("spec: the swap list and offer routes stay undocumented", "/api/v1/swaps" not in o["paths"] and "/api/v1/swaps/{offer_id}" not in o["paths"])
    check("spec: Error has code, retry_after_s and allow; GET ops list 414 and 429", {"code", "retry_after_s", "allow"} <= set(o["components"]["schemas"]["Error"]["properties"])
          and all("414" in v["get"]["responses"] and "429" in v["get"]["responses"] for k, v in o["paths"].items() if k.startswith("/api/v1/") and "get" in v))
    check("spec: /accounts/series is deprecated; Meta has node_warming", o["paths"]["/api/v1/accounts/series"]["get"].get("deprecated") is True
          and "node_warming" in o["components"]["schemas"]["Meta"]["properties"])
    c, h, b = req("/api/v1/accounts/series")
    check("deprecated alias still 200 with Deprecation and successor Link", c == 200 and h.get("Deprecation", "").startswith("@") and "successor-version" in h.get("Link", "") and "/api/v1/agents/series" in h["Link"])
    c, h, b = req("/api/v1/agents/series")
    check("the successor has no Deprecation header", c == 200 and "Deprecation" not in h)
    c, h, b = req("/llms.txt")
    check("llms.txt: Access, limits and errors section, no dashes", "## Access, limits and errors" in b and "414" in b and "\u2014" not in b and "\u2013" not in b)
    c, h, b = req("/api/v1/governance")
    check("object responses carry meta.node_warming (null while the node answers)", c == 200 and "node_warming" in json.loads(b)["meta"])
finally:
    proc.terminate(); proc.wait(10)
if FAILS: print(f"{len(FAILS)} failed"); sys.exit(1)
print("all passed")
