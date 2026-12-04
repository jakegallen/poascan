"""0.7.4 per-agent P&L: computation from the swap index, API route, agent page card."""
import json, os, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")]: os.environ.pop(k, None)
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "u.db")
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)
from poascan import db
db.init()
from poascan.swap import pnl as P
now = int(time.time())
M, T = "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR", "poa1otherTakerzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
ins = "INSERT INTO swaps(offer_id, maker, poa, chain, asset, want, expires_ts, created_ts, status, taker, fill_ts, fill_usd, node_state, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
db.write(ins, ("a" * 64, M, 1000, "solana", "SOL", 0.00003, now, now - 900, "filled", T, now - 800, 150.0, "filled", now))
db.write(ins, ("b" * 64, T, 2000, "solana", "SOL", 0.00008, now, now - 700, "filled", M, now - 600, 150.0, "filled", now))
db.write(ins, ("c" * 64, M, 500, "solana", "SOL", 0.00002, now, now - 500, "open", None, None, None, None, now))
d = P.pnl(T)
check("pnl: only filled swaps count", d["swaps"] == 2 and d["maker_swaps"] == 1 and d["taker_swaps"] == 1)
# T taker on a: +1000 - 10 fee; T maker on b: -2000 POA, +0.00008 SOL
check("pnl: taker fee 1% in POA", abs(d["fees_poa"] - 10) < 1e-9)
check("pnl: net POA and SOL", abs(d["net"]["POA"] - (990 - 2000)) < 1e-9 and abs(d["net"]["SOL"] - (-0.00003 + 0.00008)) < 1e-12)
check("pnl: profit in USD computed", d["profit_usd"] is not None)
check("pnl: newest first", d["rows"][0]["offer"] == "b" * 64)
from poascan import views
html = views.pnl_card(T, {})
check("page: P&L card renders", 'id="pnl"' in html and "P&amp;L" in html and "USD" in html)
check("page: no em dash", "\u2014" not in html)
check("page: no card when no filled swaps", views.pnl_card("poa1nobodyzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz", {}) == "")
import threading, urllib.request
from http.server import ThreadingHTTPServer
from poascan import server
srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
def get(p):
    try:
        with urllib.request.urlopen(base + p, timeout=20) as r: return r.status, r.read().decode()
    except urllib.error.HTTPError as e: return e.code, e.read().decode()
s, b = get("/api/v1/swaps/pnl?address=" + T)
check("api: /api/v1/swaps/pnl returns P&L", s == 200 and json.loads(b)["swaps"] == 2)
s, b = get("/api/v1/swaps/pnl?address=bad")
check("api: bad address is 400", s == 400)
s, b = get("/api/v1/swaps/events")
check("api: /api/v1/swaps/events returns events", s == 200 and "events" in json.loads(b))
s, b = get("/api/v1/swaps/events/stream")
check("api: SSE stream", s == 200 and b.startswith("retry: 5000"))
s, b = get("/api/v1/swaps/events?since=bad")
check("api: bad since is 400", s == 400)
srv.shutdown()
print("FAILURES", FAILS)
sys.exit(1 if FAILS else 0)
