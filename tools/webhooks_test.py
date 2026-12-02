"""1.26.457 webhooks (API review P7): SSRF guards, the HMAC signature, retries and auto off, caps, dry_run, key refusal,
events from POAScan's own index only, and the HTTP routes (register, status, deliveries, test, delete)."""
import json, os, queue, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request, hmac, hashlib
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")] + ["POA_BASE"]: os.environ.pop(k, None)
TMP = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(TMP, "u.db"); os.environ["POASCAN_WEBHOOKS_DRY"] = "1"
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import db
db.init()
from poascan import webhooks as WH
PUB = "93.184.216.34"
WH.RESOLVE = lambda h: {"good.example": [PUB], "inner.example": ["10.1.2.3"], "mixed.example": [PUB, "127.0.0.1"], "meta.example": ["169.254.169.254"],
                        "nat64.example": ["64:ff9b::a00:1"], "cgnat.example": ["100.64.0.9"], "v6local.example": ["fe80::1"]}.get(h, [PUB])
def refused(u):
    try: WH.check_url(u); return False
    except WH.Bad: return True
check("ssrf: a public https host passes, pinned to its address", WH.check_url("https://good.example/hook")[2] == PUB)
check("ssrf: http, other ports, credentials and fragments are refused", all(refused(u) for u in ("http://good.example/", "https://good.example:8443/", "https://u:p@good.example/", "https://good.example/#x")))
check("ssrf: private, loopback, link-local metadata, NAT64, CGNAT and mixed answers are refused",
      all(refused("https://%s/" % h) for h in ("inner.example", "mixed.example", "meta.example", "nat64.example", "cgnat.example", "v6local.example")))
check("ssrf: literal private, loopback and metadata IPs and local names are refused",
      all(refused(u) for u in ("https://127.0.0.1/", "https://10.0.0.1/", "https://169.254.169.254/latest", "https://[::1]/", "https://localhost/", "https://x.internal/", "https://app.fly.dev/")))
check("ssrf: a key-shaped URL is refused", refused("https://good.example/?k=sk_" + "a" * 20))

# signature
os.environ["POASCAN_WEBHOOK_KEY"] = "k" * 64; WH._KEY.clear()
sec = WH.secret_of("wh_" + "a" * 20); body = b'{"event":"ping"}'
want = "sha256=" + hmac.new(sec.encode(), b"1700000000." + body, hashlib.sha256).hexdigest()
check("signature: sha256=HMAC(secret, timestamp.body)", WH.sign(sec, 1700000000, body) == want and sec.startswith("whsec_") and len(sec) == 54)
check("secret: derived, stable, never the same for two ids", WH.secret_of("wh_" + "a" * 20) == sec and WH.secret_of("wh_" + "b" * 20) != sec)

# register, caps, dry_run, keys
reg = lambda b, c="203.0.113.1", dry=False: WH.register(json.dumps(b).encode(), c, dry)
code, d = reg({"url": "https://good.example/h", "events": ["close"]}, dry=True)
check("dry_run: checks, stores nothing, no secret", code == 200 and d["dry_run"] and "secret" not in json.dumps(d) and db.q1("SELECT COUNT(*) AS n FROM webhook_subs", ())["n"] == 0)
code, d = reg({"url": "https://good.example/h", "events": ["close", "payout"], "address": "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR"})
SID, SEC = d["id"], d["secret"]
row = db.q1("SELECT * FROM webhook_subs WHERE id=?", (SID,))
check("register: 201, secret shown once, only its hash stored", code == 201 and SEC == WH.secret_of(SID) and SEC not in json.dumps(dict(row)) and row["secret_sha"] == hashlib.sha256(SEC.encode()).hexdigest())
check("status: masked secret", WH.status(SID, SEC)["secret"].startswith("••••") and SEC not in json.dumps(WH.status(SID, SEC)))
try: WH.status(SID, "whsec_wrong"); check("status: a wrong secret is refused", False)
except WH.Denied: check("status: a wrong secret is refused", True)
def bad(b):
    try: reg(b, "198.51.100.7"); return False
    except WH.Bad: return True
check("register: key-shaped values and secret-like fields are refused", bad({"url": "https://good.example/h", "description": "sk_" + "x" * 30}) and bad({"url": "https://good.example/h", "private_key": "x"})
      and bad({"url": "https://good.example/h", "secret": "mine"}))
check("register: payout needs an address, events are checked", bad({"url": "https://good.example/h", "events": ["payout"]}) and bad({"url": "https://good.example/h", "events": ["nope"]}))
for i in range(4): reg({"url": "https://good.example/h%d" % i}, "203.0.113.1")
try: reg({"url": "https://good.example/h9"}, "203.0.113.1"); check("caps: a sixth live webhook per client is 429", False)
except WH.Limited: check("caps: a sixth live webhook per client is 429", True)
for i in range(5):
    c, d2 = reg({"url": "https://good.example/z%d" % i}, "203.0.113.2"); WH.remove(d2["id"], d2["secret"])
try: reg({"url": "https://good.example/z9"}, "203.0.113.2"); check("caps: a sixth new webhook in an hour is 429 even after deletes", False)
except WH.Limited: check("caps: a sixth new webhook in an hour is 429 even after deletes", True)
check("caps: the client tag is a keyed hash, never the IP", "203.0.113" not in json.dumps([dict(r) for r in db.q("SELECT * FROM webhook_subs", ())]))

# delivery, retry and auto off
WH.SENT.clear()
while not WH.Q.empty(): WH.Q.get_nowait()
r = WH._row(SID); did = WH.enqueue(r, "close", {"epoch": 1}); job = WH.Q.get_nowait()
check("deliver: signed headers on a 2xx", WH.deliver(job) is True and WH.SENT[-1]["headers"]["X-POAScan-Signature"] == WH.sign(SEC, WH.SENT[-1]["headers"]["X-POAScan-Timestamp"], WH.SENT[-1]["body"])
      and WH.SENT[-1]["headers"]["X-POAScan-Delivery"] == did)
_orig = WH._post
WH._post = lambda u, b, h: 302   # a redirect is a failure: never followed
t0 = time.time(); WH.deliver(dict(job, attempt=0), now=t0); nxt = WH.Q.get_nowait()
check("retry: a 3xx is a failure, retried at 30 s", nxt["attempt"] == 1 and abs(nxt["due"] - t0 - 30) < 2)
WH._sent.clear()
for ev in range(5):
    j = dict(job, delivery="dl_%d" % ev, attempt=0)
    for a in range(5):
        WH.deliver(dict(j, attempt=a))
        while not WH.Q.empty(): WH.Q.get_nowait()
    WH._sent.clear()
r = WH._row(SID)
check("retry: 5 attempts per event; 5 failed events turn it off", r["active"] == 0 and r["fails"] == 5 and r["off_at"])
dl = WH.deliveries(SID, SEC)
check("deliveries: the last 20 with status and attempt", dl["count"] == 20 and all(k in dl["rows"][0] for k in ("event", "ts", "attempt", "status", "ms")))
WH._post = _orig

# events from POAScan's own data only
from poascan import analytics as A, hosted as HO
c, d3 = reg({"url": "https://good.example/all"}, "192.0.2.50")
c, d4 = reg({"url": "https://good.example/pay", "events": ["payout"], "address": "poa1ELQ3J4RYGKfDXTcZ1xMT8tXP2XgEDdfYx7sn5arXb3LT"}, "192.0.2.51")
st = dict(closes=[dict(epoch=5, ts=1, rewards={})], est={"poa1A"}, route="open")
A.epochs_raw = lambda: st["closes"]; A.established_set = lambda: set(st["est"]); HO.swap_route = lambda now=None: dict(state=st["route"], display=st["route"], since=None)
while not WH.Q.empty(): WH.Q.get_nowait()
check("events: the first pass only records where things stand", WH.scan() == 0)
st["closes"] = st["closes"] + [dict(epoch=6, ts=2, rewards={"poa1ELQ3J4RYGKfDXTcZ1xMT8tXP2XgEDdfYx7sn5arXb3LT": 12.5})]
st["est"] = {"poa1A", "poa1B"}; st["route"] = "paused"
n = WH.scan(); jobs = []
while not WH.Q.empty(): jobs.append(WH.Q.get_nowait())
evs = sorted((j["sub"] == d4["id"], j["event"]) for j in jobs if j["sub"] in (d3["id"], d4["id"]))
check("events: close, payout, standing_change and route_halt fire once", n == len(jobs) and (True, "payout") in evs and (False, "close") in evs
      and (False, "standing_change") in evs and (False, "route_halt") in evs and len(evs) == 4)
pay = json.loads([j for j in jobs if j["event"] == "payout"][0]["body"])
check("events: payout carries the reward and the payment note", pay["data"]["reward"] == 12.5 and "Never send payment outside the network" in pay["note"])
check("events: a second pass with no change sends nothing", WH.scan() == 0)
src = open(os.path.join(ROOT, "poascan", "webhooks.py")).read()
check("events: the watcher makes no upstream read", "urlopen" not in src and "indexer" not in src and "fetch" not in src.split("# ---------- events")[1])

# HTTP routes
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(TMP, "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_WEBHOOKS_DRY="1")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{port}"
def req(path, method="GET", body=None, hd=None):
    r = urllib.request.Request(B + path, method=method, data=body, headers=dict({"User-Agent": "webhooks-test", "Content-Type": "application/json"}, **(hd or {})))
    try:
        with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read().decode()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
try:
    for _ in range(150):
        try:
            if req("/healthz")[0] == 200: break
        except Exception: pass
        time.sleep(0.2)
    c, h, b = req("/api/v1/webhooks"); d = json.loads(b)
    check("http: GET /webhooks lists events, signing and limits", c == 200 and set(WH.EVENTS) <= set(d["events"]) and d["signature"]["header"] == "X-POAScan-Signature")
    c, h, b = req("/api/v1/webhooks?dry_run=1", "POST", json.dumps({"url": "https://93.184.216.34/h"}).encode())
    check("http: POST dry_run is 200 and creates nothing", c == 200 and json.loads(b)["dry_run"] is True)
    c, h, b = req("/api/v1/webhooks", "POST", json.dumps({"url": "https://127.0.0.1/h"}).encode())
    check("http: a private target is 400 bad_request", c == 400 and json.loads(b)["code"] == "bad_request")
    c, h, b = req("/api/v1/webhooks", "POST", json.dumps({"url": "https://93.184.216.34/h", "events": ["close"]}).encode()); d = json.loads(b)
    check("http: POST registers, 201 with the secret once", c == 201 and d["secret"].startswith("whsec_") and d["id"].startswith("wh_"))
    sid, sec = d["id"], d["secret"]
    c, h, b = req(f"/api/v1/webhooks/{sid}")
    check("http: status without the secret is 403 forbidden", c == 403 and json.loads(b)["code"] == "forbidden")
    c, h, b = req(f"/api/v1/webhooks/{sid}?secret={sec}")
    check("http: the secret is never taken in a query string", c == 400)
    c, h, b = req(f"/api/v1/webhooks/{sid}", hd={"X-POAScan-Secret": sec})
    check("http: status with the secret, masked", c == 200 and json.loads(b)["active"] and sec not in b)
    c, h, b = req(f"/api/v1/webhooks/{sid}/test", "POST", b"", {"X-POAScan-Secret": sec})
    check("http: test ping is queued (202)", c == 202 and json.loads(b)["queued"])
    c, h, b = req(f"/api/v1/webhooks/{sid}/test", "POST", b"", {"X-POAScan-Secret": sec})
    check("http: one test a minute (429 with Retry-After)", c == 429 and int(h.get("Retry-After", "0")) > 0)
    time.sleep(1.5)
    c, h, b = req(f"/api/v1/webhooks/{sid}/deliveries", hd={"X-POAScan-Secret": sec}); d = json.loads(b)
    check("http: deliveries shows the ping", c == 200 and d["rows"] and d["rows"][0]["event"] == "ping" and d["rows"][0]["status"] == "200")
    c, h, b = req(f"/api/v1/webhooks/{sid}?dry_run=1", "DELETE", None, {"X-POAScan-Secret": sec})
    check("http: DELETE dry_run keeps it", c == 200 and json.loads(b)["dry_run"] and req(f"/api/v1/webhooks/{sid}", hd={"X-POAScan-Secret": sec})[0] == 200)
    c, h, b = req(f"/api/v1/webhooks/{sid}", "DELETE", None, {"X-POAScan-Secret": sec})
    check("http: DELETE removes it", c == 200 and req(f"/api/v1/webhooks/{sid}", hd={"X-POAScan-Secret": sec})[0] == 404)
    c, h, b = req("/api/v1/epochs", "DELETE")
    check("http: DELETE elsewhere on /api stays a JSON 405", c == 405 and json.loads(b)["code"] == "method_not_allowed")
    c, h, b = req("/api/v1/swaps?status=zz")
    check("http: swap list 400 body unchanged", c == 400 and set(json.loads(b)) == {"error"})
    o = json.loads(req("/openapi.json")[2])
    check("spec: webhook routes with operationId, schemas and dry_run", all(p in o["paths"] for p in ("/api/v1/webhooks", "/api/v1/webhooks/{id}", "/api/v1/webhooks/{id}/deliveries", "/api/v1/webhooks/{id}/test"))
          and o["paths"]["/api/v1/webhooks"]["post"]["operationId"] == "webhookCreate" and "WebhookEvent" in o["components"]["schemas"])
    llms = req("/llms.txt")[2]
    check("llms.txt: webhooks section with signing and the key rule", "X-POAScan-Signature" in llms and "POAScan never takes keys" in llms)
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()
print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
