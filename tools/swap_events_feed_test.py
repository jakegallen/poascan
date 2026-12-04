"""0.7.4 swap event feed: events derived from POAScan's own swap rows, cursor paging, filters, SSE catch-up, the opt-in "swap" webhook."""
import json, os, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")]: os.environ.pop(k, None)
TMP = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(TMP, "u.db"); os.environ["POASCAN_WEBHOOKS_DRY"] = "1"
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)
from poascan import db
db.init()
from poascan.swap import events as E
from poascan import webhooks as WH
WH.RESOLVE = lambda h: ["93.184.216.34"]

now = int(time.time())
A, B = "a" * 64, "b" * 64
M, T = "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR", "poa1otherTakerXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
db.write("INSERT INTO swaps(offer_id, maker, poa, chain, asset, want, pay_to, expires_ts, created_ts, status, taker, fill_txid, fill_ts, node_state, node_state_ts, payment_landed, payment_landed_at, updated) "
         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (A, M, 1000, "solana", "SOL", 0.00003, "A6Cf", now + 86400, now - 600, "filled", T, "f" * 64, now - 300, "filled", now - 200, 1, now - 400, now))
db.write("INSERT INTO swaps(offer_id, maker, poa, chain, asset, want, pay_to, expires_ts, created_ts, status, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
         (B, M, 500, "ethereum", "ETH", 0.00001, "0x" + "1" * 40, now + 86400, now - 500, "open", now))
d = E.events(now=now)
types = [(e["offer"][0], e["type"]) for e in d["events"]]
check("feed: offer, intent-free held, payment_landed, fill and release come from swap rows", ("a", "offer") in types and ("a", "payment_landed") in types and ("a", "fill") in types and ("a", "release") in types)
check("feed: oldest first", [e["ts"] for e in d["events"]] == sorted(e["ts"] for e in d["events"]))
check("feed: ids are ts|type|offer", all(e["id"] == "%d|%s|%s" % (e["ts"], e["type"], e["offer"]) for e in d["events"]))
check("feed: speed-hint note", "speed hint" in d["note"])
d2 = E.events(since=d["events"][1]["id"], now=now)
check("feed: since is exclusive", d2["events"] == d["events"][2:])
d3 = E.events(offers=[B], now=now)
check("feed: offer filter", d3["events"] and all(e["offer"] == B for e in d3["events"]))
d4 = E.events(agent=T, now=now)
check("feed: agent filter (maker or taker)", d4["events"] and all(e["offer"] == A for e in d4["events"]))
d5 = E.events(limit=2, now=now)
check("feed: limit and more", len(d5["events"]) == 2 and d5["more"] is True)
for bad in ("x", "1|nope|" + A, "1|fill|zz"):
    try: E.events(since=bad, now=now); check("feed: bad since refused " + bad, False)
    except E.BadQuery: check("feed: bad since refused " + bad, True)
sse = E.events_sse({}, None)
check("feed: SSE has retry, ids and event names", sse.startswith("retry: 5000") and "\nid: " in sse and "event: fill" in sse)

# opt-in webhook
c, r = WH.register(json.dumps({"url": "https://good.example/h"}).encode(), "203.0.113.9")
c2, r2 = WH.register(json.dumps({"url": "https://good.example/s", "events": ["swap"], "address": M}).encode(), "203.0.113.10")
row = db.q1("SELECT events FROM webhook_subs WHERE id=?", (r["id"],))
check("webhook: swap is not in the default event list", "swap" not in json.loads(row["events"]))
row2 = db.q1("SELECT events FROM webhook_subs WHERE id=?", (r2["id"],))
check("webhook: swap can be asked for by name", "swap" in json.loads(row2["events"]))
WH.scan()   # first scan sets the cursor to now
q0 = db.q1("SELECT COUNT(*) AS n FROM webhook_deliveries", ())["n"] if db.q1("SELECT name FROM sqlite_master WHERE name='webhook_deliveries'", ()) else 0
C = "c" * 64
db.write("INSERT INTO swaps(offer_id, maker, poa, chain, asset, want, expires_ts, created_ts, status, updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
         (C, M, 10, "solana", "SOL", 0.1, now + 86400, int(time.time()) + 1, "open", now))
WH.scan()
rows = db.q("SELECT * FROM webhook_deliveries", ()) if db.q1("SELECT name FROM sqlite_master WHERE name='webhook_deliveries'", ()) else []
while not WH.Q.empty():
    j = WH.Q.get_nowait(); rows.append({"event": j["event"], "sub": j["sub"]})
sw = [x for x in rows if x["event"] == "swap"]
check("webhook: a new offer after the cursor queues one swap event for the swap subscriber only", len(sw) == 1)
print("FAILURES", FAILS)
sys.exit(1 if FAILS else 0)
