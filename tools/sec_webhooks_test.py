"""sec-abuse-hardening: webhooks registry. Flag on: only live rows count toward MAX_SUBS, a global registration rate cap,
expiry of subscriptions with no successful delivery in EXPIRE_DAYS, one in-flight delivery per destination host, and ok_ts
recorded on a successful delivery. Flag off: the caps and schema are unchanged. DRY deliveries, temp DB."""
import json, os, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")] + ["POA_BASE"]: os.environ.pop(k, None)
TMP = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(TMP, "u.db"); os.environ["POASCAN_WEBHOOKS_DRY"] = "1"
os.environ["POASCAN_WEBHOOK_KEY"] = "k" * 64
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import db
db.init()
from poascan import webhooks as WH, clientip as CIP
WH.RESOLVE = lambda h: ["93.184.216.34"]   # a public address so check_url passes without DNS
NOW = 1_700_000_000
def reg(client, host="good.example"):
    return WH.register(json.dumps({"url": "https://%s/h" % host, "events": ["close"]}).encode(), client, now=NOW)
def on(): os.environ["POASCAN_ABUSE_HARDENING"] = "on"
def off(): os.environ.pop("POASCAN_ABUSE_HARDENING", None)

# ---------------- only live rows count toward MAX_SUBS ----------------
WH.MAX_SUBS = 2
a = reg("c1")[1]["id"]; b = reg("c2")[1]["id"]         # two live rows
db.write("UPDATE webhook_subs SET active=0 WHERE id=?", (b,))   # b is now a dead/off row
off()
try: reg("c3"); off_blocked = False
except WH.Limited: off_blocked = True
check("MAX_SUBS flag off: a dead row still counts, so capacity is full", off_blocked)
on()
code, _ = reg("c3")
check("MAX_SUBS flag on: only live rows count, so the dead row frees a slot", code == 201)
WH.MAX_SUBS = 500

# ---------------- global registration rate cap ----------------
on(); WH.GLOBAL_REG_HOUR = 2; WH._hits_all.clear()
r1 = reg("g1")[0]; r2 = reg("g2")[0]
try: reg("g3"); g_blocked = False
except WH.Limited: g_blocked = True
check("global cap flag on: a third registration this hour (any client) is refused", r1 == 201 and r2 == 201 and g_blocked)
off(); WH._hits_all.clear()
try: ro = reg("g4")[0]; g_off = (ro == 201)
except WH.Limited: g_off = False
check("global cap flag off: no global ceiling applies", g_off)
WH.GLOBAL_REG_HOUR = 200

# ---------------- expiry of subscriptions with no successful delivery ----------------
on(); WH._ensure_ok_ts()
e = reg("e1")[1]["id"]
db.write("UPDATE webhook_subs SET created=?, ok_ts=NULL WHERE id=?", (NOW - 40 * 86400, e))
WH.expire(NOW)
check("expire flag on: a subscription with no success in EXPIRE_DAYS is turned off", db.q1("SELECT active FROM webhook_subs WHERE id=?", (e,))["active"] == 0)
d = reg("e2")[1]["id"]   # fresh: created=NOW
WH.expire(NOW)
check("expire flag on: a fresh subscription stays active", db.q1("SELECT active FROM webhook_subs WHERE id=?", (d,))["active"] == 1)

# ---------------- ok_ts recorded on a successful delivery ----------------
on(); WH._ensure_ok_ts()
ok_id = reg("o1")[1]["id"]
WH.deliver(dict(sub=ok_id, event="ping", body=b'{"x":1}', delivery="dl_ok", attempt=0, due=0), now=NOW)
row = db.q1("SELECT ok_ts, delivered FROM webhook_subs WHERE id=?", (ok_id,))
check("ok_ts flag on: a successful DRY delivery records ok_ts and bumps delivered", row["ok_ts"] == NOW and row["delivered"] == 1)

# ---------------- one in-flight delivery per destination host ----------------
on()
hid = reg("h1")[1]["id"]
WH.SENT.clear()
WH._inflight.add("good.example")   # pretend a delivery to this host is already running
r = WH.deliver(dict(sub=hid, event="ping", body=b'{"x":1}', delivery="dl_h", attempt=0, due=0), now=NOW)
WH._inflight.discard("good.example")
check("inflight flag on: a second delivery to a busy host is deferred, not sent", r is None and WH.SENT == [])

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
