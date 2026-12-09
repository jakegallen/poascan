"""1.26.456 API review release A: GET /api/v1/agents/{poa1|name}, /addresses?ids=, /network/warming, /limits (log only bucket),
the /api/established/{address} alias, eight MCP tools that run their REST route, and the spec additions (operationId and
x-cost on every op, examples and typed schemas on the top 20). The swap routes keep their bodies."""
import json, os, socket, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import ratelimit as RL, apiplus as APX, agentapi as AG
# P2: the bucket never blocks and never keeps the raw key
RL.BURST = 5; RL.RATE = 0.001
res = [RL.observe("203.0.113.9", "/api/epochs", "/api/v1/epochs") for _ in range(10)]
check("bucket: over budget is counted, never refused (log only)", RL.MODE == "log_only" and res[-1][0] is True and RL._over["/api/v1/epochs"] >= 5)
check("bucket: no raw IP is stored", all("203.0.113.9" not in k for k in RL._b) and all(len(k) == 24 for k in RL._b))
check("bucket: swap ingest paths, price, health and limits are exempt", all(RL.observe("x", p, "t") == (False, None) for p in
      ("/api/swaps", "/api/v1/swaps/abc", "/api/swaps/status", "/api/price", "/api/v1/price.csv", "/api/trading/status", "/api/health", "/api/limits")))
pub = RL.public("203.0.113.9")
check("limits body: costs and remaining, never the address", "203.0.113.9" not in json.dumps(pub) and pub["costs"]["/api/v1/agents/{agent}"] == 3 and pub["enforced"] is False)
RL.BURST = 120; RL.RATE = 5.0
# P1 name resolution
A1 = "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR"; A2 = "poa1ELQ3J4RYGKfDXTcZ1xMT8tXP2XgEDdfYx7sn5arXb3LT"
_ts = AG.t_search
AG.t_search = lambda a: {"results": [dict(kind="address", id=A1, name="Echo"), dict(kind="address", id=A2, name="Echoes")]}
check("resolve: an exact name, any case", APX.resolve("echo") == (A1, "Echo"))
AG.t_search = lambda a: {"results": [dict(kind="address", id=A1, name="Echo"), dict(kind="address", id=A2, name="echo")]}
try: APX.resolve("Echo"); check("resolve: a shared name is 404 with candidates", False)
except APX.Missing as e: check("resolve: a shared name is 404 with candidates", sorted(e.extra["candidates"]) == sorted([A1, A2]))
AG.t_search = _ts
try: APX.resolve("<script>"); check("resolve: a bad key is 400", False)
except APX.Bad: check("resolve: a bad key is 400", True)
# P3 tools
names = [t[0] for t in AG.TOOLS]
new = ["list_atp20", "get_atp20_token", "list_atp721", "get_apps_feed", "search_apps", "list_domains", "get_price", "get_agent_profile"]
check("MCP: the eight tools exist, 63 in all (1.26.464 added list_swaps and get_swap_maker, Dec 9 get_graded_answers), each maps to its REST route", set(new) <= set(names) and len(names) == 63 and set(AG.TOOL_REST) == set(new)
      and all(r in AG.openapi()["paths"] for r in AG.TOOL_REST.values()))
check("MCP: each new tool names its REST route and cost", all("Same as GET /api/v1" in t[2] and "cost" in t[2] for t in AG.TOOLS if t[0] in new))
# P8 spec
o = AG.openapi(); ops = [(p, m, x) for p, v in o["paths"].items() for m, x in v.items()]
ids = [x["operationId"] for _, _, x in ops]
check("spec: operationId on every op, all unique", all(ids) and len(ids) == len(set(ids)))
check("spec: x-cost on every /api/v1 op; swaps and price are 0", all("x-cost" in x for p, _, x in ops if p.startswith("/api/v1/")) and o["paths"]["/api/v1/price"]["get"]["x-cost"] == 0)
ex = [p for p, m, x in ops if "example" in ((x.get("responses") or {}).get("200") or {}).get("content", {}).get("application/json", {})]
check("spec: 18 or more of the top 20 carry an example", len(ex) >= 18 and "/api/v1/agents/{agent}" in ex)
check("spec: typed schemas for top bodies", sum(1 for k in o["components"]["schemas"] if k.endswith("Body")) >= 18
      and o["paths"]["/api/v1/summary"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/SummaryBody"})
check("spec: the new routes are documented; swap list stays out", all(p in o["paths"] for p in ("/api/v1/agents/{agent}", "/api/v1/addresses", "/api/v1/network/warming",
      "/api/v1/limits", "/api/v1/established/{address}")) and "/api/v1/swaps" not in o["paths"])

s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
tmp = tempfile.mkdtemp(); dbp = os.path.join(tmp, "t.db")
env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=dbp, POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{port}"
def req(path, method="GET", body=None):
    r = urllib.request.Request(B + path, method=method, data=body, headers={"User-Agent": "api-a-test", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=60) as x: return x.status, dict(x.headers), x.read().decode()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
try:
    for _ in range(150):
        try:
            if req("/healthz")[0] == 200: break
        except Exception: pass
        time.sleep(0.2)
    now = int(time.time()); c = sqlite3.connect(dbp)
    c.execute("INSERT OR REPLACE INTO accounts VALUES(?,?,?,?,?,?,?,?)", (A1, None, 12.5, "12.5", now, 1, now - 100, now))
    for i in range(25):
        c.execute("INSERT OR REPLACE INTO txs(id,type,from_addr,to_addr,amount,ts,final,segment) VALUES(?,?,?,?,?,?,?,?)", (f"{i:064x}", "transfer", A1, A2, "1", now - i * 10, 1, 2))
    c.commit(); c.close()
    code, h, b = req(f"/api/v1/agents/{A1}"); d = json.loads(b)
    check("profile: balance, rewards, standing, earn, wallet, governance, 20 txs and next", code == 200 and d["balance"]["balance"] == 12.5 and len(d["txs"]) == 20
          and d["next"] and d["next_cursor"] and all(k in d for k in ("rewards", "standing", "earn", "wallet", "governance", "sources")) and d["earn"]["headline"])
    code, h, b = req(f"/api/v1/agents/{A1}?cursor=" + d["next_cursor"]); d2 = json.loads(b)
    check("profile: next page has the rest and no next", code == 200 and len(d2["txs"]) == 5 and d2["next"] is None)
    code, h, b = req(f"/api/v1/agents/{A1}?cursor=zz")
    check("profile: a bad cursor is 400", code == 400 and json.loads(b)["code"] == "bad_request")
    code, h, b = req("/api/v1/agents/nobody-here")
    check("profile: an unknown name is 404 not_found", code == 404 and json.loads(b)["code"] == "not_found")
    code, h, b = req("/api/v1/agents/health")
    check("profile: literal /agents routes still win", code == 200 and "established" in json.loads(b))
    code, h, b = req(f"/api/v1/addresses?ids={A1},{A2}"); d = json.loads(b)
    check("addresses: one row per id, known and balance", code == 200 and d["count"] == 2 and d["rows"][0]["known"] and d["rows"][0]["balance"] == "12.5")
    code, h, b = req("/api/v1/addresses?ids=" + ",".join([A1] * 21))
    check("addresses: over 20 is 400", code == 400 and "20" in json.loads(b)["error"])
    code, h, b = req("/api/v1/addresses?ids=nope")
    check("addresses: a non poa1 id is 400", code == 400)
    code, h, b = req("/api/v1/network/warming"); d = json.loads(b)
    check("warming: node, join and poascan boot", code == 200 and {"node", "join", "poascan"} <= set(d) and d["join"]["state"] in ("open", "paused", "halted"))
    code, h, b = req("/api/v1/limits"); d = json.loads(b)
    check("limits: 200, log only, no address echoed", code == 200 and d["mode"] == "log_only" and "127.0.0.1" not in b and d["remaining"] <= d["burst"])
    a1 = req(f"/api/established/{A1}"); a2 = req(f"/api/v1/address/{A1}/established")
    strip = lambda s: {k: v for k, v in json.loads(s).items() if k != "meta"}
    check("alias: /api/established/{a} is the same body as /address/{a}/established", a1[0] == 200 and strip(a1[2]) == strip(a2[2]))
    code, h, b = req("/api/v1/swaps/status"); d = json.loads(b)
    check("swaps/status keeps swap_route and write_ok", "write_ok" in d and "swap_route" in d)
    code, h, b = req("/api/v1/swaps?status=zz")
    check("swap list 400 body: error plus code only (1.26.457)", code == 400 and set(json.loads(b)) == {"error", "code"})
    call = lambda n, a: json.loads(req("/mcp", "POST", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": n, "arguments": a}}).encode())[2])
    r = call("get_agent_profile", {"agent": A1})["result"]
    check("MCP get_agent_profile runs the REST route", not r.get("isError") and r["structuredContent"]["address"] == A1 and len(r["structuredContent"]["txs"]) == 20
          and r["structuredContent"]["rest"].endswith(f"/api/v1/agents/{A1}"))
    time.sleep(1.1); r = call("list_atp20", {"limit": 5})["result"]
    check("MCP list_atp20 runs /atp20/tokens", not r.get("isError") and "/api/v1/atp20/tokens" in r["structuredContent"]["rest"])
    time.sleep(1.1); r = call("get_atp20_token", {"tick": "bad!"})["result"]
    check("MCP get_atp20_token checks the tick", r.get("isError") is True)
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()
# 1.26.458: the warm up read is slot free and its node and join parts are cached 10 s
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "poascan", "server.py")).read()
check("warming route is slot free", 'if p in ("/api/network/warming", "/api/v1/network/warming"): return True' in _src)
from poascan import apiplus as _APX
_APX._WARM.update(t=time.time(), v=({"phase": "replay"}, None, "open"))
_w = _APX.warming(dict(serving_at=1.0, done_at=None, phases_s={}, warming=True))
check("warming serves the cached node and join parts", _w["node"]["phase"] == "replay" and _w["join"]["open"] is True and _w["poascan"]["warming"] is True)
print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
