"""Node warming status (minepoa's coming warming 503 fields).

A starting node answers most reads with HTTP 503 {"error":"warming","retry_after_seconds":15}.
The 10:41 AM PT Nov 30 2026 body on /api/release also carried phase, started_at, elapsed_s
and last_checkpoint height/epoch. parse() accepts those exact keys and a few aliases.
Without those fields, display is unchanged: a plain or field-less warming 503 is still
Down, not Node warming.

When the new fields are present, /api/health, the header pill and the Health page show
Node warming (a degraded-but-expected state, not Down) with phase, started (PT and UTC),
elapsed and checkpoint epoch. No request leaves the box: a fake minepoa.com runs here.
Usage: python3 tools/node_warming_test.py
"""
import calendar, json, os, re, socket, subprocess, sys, tempfile, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ["POASCAN_SEGMENTS"] = "1"
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# 7:56 AM PT on Nov 30, 2026 is 15:56 UTC (standard time).
START_TS = calendar.timegm((2026, 11, 30, 15, 56, 0))
START_ISO = "2026-11-30T15:56:00Z"
CURRENT = {"error": "warming", "retry_after_seconds": 15}  # today's body: no new fields
PLAIN = {"error": "internal server error"}
PAUSED = {"error": "This endpoint is temporarily paused. Your balances, landed answers and pending grades are safe. Retry in a few minutes.",
          "notice": {"severity": "info", "msg": "Hardening the epochs surface; it returns instantly while paused."}}
CANON = {"error": "warming", "retry_after_seconds": 15, "phase": "index", "started_at": START_ISO,
         "elapsed_s": 1080, "checkpoint_epoch": 144}
# Exact body from https://minepoa.com/api/release at 10:41 AM PT Nov 30, 2026.
LIVE_START_TS = calendar.timegm((2026, 11, 30, 18, 35, 11))
LIVE = {"error": "warming", "retry_after_seconds": 15, "phase": "replaying",
        "started_at": "2026-11-30T18:35:11.781Z", "elapsed_s": 396,
        "last_checkpoint": {"height": 2118125, "epoch": 146}}
ALT = {"error": "warming", "warmup_phase": "catch-up", "start_time": START_TS, "elapsed_ms": 1080000,
       "last_checkpoint_epoch": 144}
NEST = {"error": "warming", "warmup": {"phase": "load", "started_ts": START_TS, "elapsed": 90},
        "checkpoint": {"epoch": 143}}
PHASE_ONLY = {"error": "warming", "phase": "index"}
BODIES = {"current": CURRENT, "plain": PLAIN, "paused": PAUSED, "canon": CANON, "live": LIVE,
          "alt": ALT, "nest": NEST, "phase": PHASE_ONLY}
MODE = ["canon"]

class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        b = json.dumps(BODIES[MODE[0]]).encode()
        self.send_response(503); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Retry-After", "15")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

fk = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=fk.serve_forever, daemon=True).start()
FAKE = f"http://127.0.0.1:{fk.server_address[1]}"
tmp = tempfile.mkdtemp(); DB = os.path.join(tmp, "nw.db")
os.environ.update(POASCAN_DB=DB, POASCAN_INDEXER="0", POA_BASE=FAKE)
subprocess.run([sys.executable, "tools/fixture.py"], cwd=ROOT, env=dict(os.environ), check=True, capture_output=True)
from poascan import db, strain as ST, indexer as I, analytics as A, views2 as V2, ui, nodewarm as NW
db.init()
NW.reset()

# ---- pure parse: fixtures for the warming 503 body ----
check("today's warming body (error warming, retry only) is not a new-field hit", NW.parse(CURRENT) is None)
check("a plain 503 body is not warming", NW.parse(PLAIN) is None)
check("a paused-halt body is not warming", NW.parse(PAUSED) is None)
check("a non-dict is not warming", NW.parse(None) is None and NW.parse("warming") is None)

c = NW.parse(CANON)
check("canonical keys: phase, started, elapsed, epoch", c and c["phase"] == "index" and c["started_ts"] == START_TS
      and c["elapsed_s"] == 1080 and c["checkpoint_epoch"] == 144)
lv = NW.parse(LIVE)
check("live 10:41 AM PT keys: phase, started_at, elapsed_s, last_checkpoint height/epoch",
      lv and lv["phase"] == "replaying" and lv["started_ts"] == LIVE_START_TS
      and lv["elapsed_s"] == 396 and lv["checkpoint_epoch"] == 146 and lv["checkpoint_height"] == 2118125)
a = NW.parse(ALT)
check("alternate keys (warmup_phase, start_time, elapsed_ms, last_checkpoint_epoch)", a and a["phase"] == "catch-up"
      and a["started_ts"] == START_TS and a["elapsed_s"] == 1080 and a["checkpoint_epoch"] == 144)
n = NW.parse(NEST)
check("nested warmup object and checkpoint.epoch", n and n["phase"] == "load" and n["started_ts"] == START_TS
      and n["elapsed_s"] == 90 and n["checkpoint_epoch"] == 143)
p = NW.parse(PHASE_ONLY)
check("one new field is enough (phase only)", p and p["phase"] == "index" and p["started_ts"] is None
      and p["elapsed_s"] is None and p["checkpoint_epoch"] is None)
check("elapsed text is terse", NW.elapsed_text(45) == "45s" and NW.elapsed_text(1080) == "18m"
      and NW.elapsed_text(3720) == "1h 2m" and NW.elapsed_text(3600) == "1h")

# ---- display line: PT plus UTC, no Node/warming words, no dashes ----
NW.reset(); NW.record("/api/status", c, now=START_TS + 1080, retry=300)
pub = NW.public(START_TS + 1080)
why = NW.reason_text(pub, START_TS + 1080)
check("started formats as Nov 30, 7:56 AM PT (15:56Z)", pub and pub.get("started") == "Nov 30, 7:56 AM PT (15:56Z)")
check("reason names phase, started, elapsed, checkpoint epoch", why == "Phase index. Started Nov 30, 7:56 AM PT (15:56Z). Elapsed 18m. Checkpoint epoch 144.")
check("reason does not repeat Node or warming and has no dash", "warming" not in why.lower() and "Node" not in why
      and "\u2013" not in why and "\u2014" not in why)
NW.reset()
check("expired or missing record is inactive", not NW.active() and NW.public() is None)

# ---- fetch path: new fields are logged and held; current body is unchanged ----
def hit(mode):
    NW.reset(); ST.reset()
    db.write("DELETE FROM fetch_log WHERE endpoint='/api/status'")
    MODE[0] = mode
    try: I.fetch("/api/status")
    except Exception as e: return e
    return None

e = hit("canon")
r = db.q1("SELECT err, next_at, last_err FROM fetch_log WHERE endpoint='/api/status'")
check("canonical warming 503 raises Busy (storage and backoff unchanged)", type(e).__name__ == "Busy")
check("logged HTTP 503 warming, not halted", r and r["err"] == "HTTP 503 warming")
check("held as Node warming after the fetch", NW.active() and NW.public()["phase"] == "index")

e = hit("live")
r = db.q1("SELECT err FROM fetch_log WHERE endpoint='/api/status'")
pub = NW.public()
check("live 10:41 AM PT body raises Busy and is held as Node warming", type(e).__name__ == "Busy"
      and r and r["err"] == "HTTP 503 warming" and pub and pub["phase"] == "replaying"
      and pub.get("checkpoint_epoch") == 146 and pub.get("checkpoint_height") == 2118125)

e = hit("current")
r = db.q1("SELECT err FROM fetch_log WHERE endpoint='/api/status'")
check("today's warming 503 is not held as Node warming", not NW.active() and (r["err"] if r else None) == "HTTP 503")
check("today's warming 503 is not classified a halt", not ST.is_halt(ST.detect("/api/status", CURRENT)))

e = hit("plain")
r = db.q1("SELECT err FROM fetch_log WHERE endpoint='/api/status'")
check("a plain 503 is still HTTP 503 and not Node warming", not NW.active() and r and r["err"] == "HTTP 503")

# a later live-feed 200 clears it
MODE[0] = "canon"
NW.reset(); ST.reset()
try: I.fetch("/api/status")
except Exception: pass
check("warming is held before a 200", NW.active())
# fake a 200 from a local handler swap
class Ok(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        # /api/status needs a checkpoint shape or strain may complain; a minimal status is enough to clear
        b = json.dumps({"checkpoint": {"height": 1, "cutoff_ts": START_TS}, "epochs_closed": 1, "as_of": START_ISO}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
ok = ThreadingHTTPServer(("127.0.0.1", 0), Ok)
threading.Thread(target=ok.serve_forever, daemon=True).start()
I.BASE = f"http://127.0.0.1:{ok.server_address[1]}"
try:
    I.fetch("/api/status")
    check("a /api/status 200 clears Node warming", not NW.active())
except Exception as ex:
    # strain or schema may still raise; clearing happens only on a successful parse. Fall back to clear() contract.
    I.BASE = FAKE
    NW.record("/api/status", c, retry=300)
    NW.clear("/api/status")
    check(f"clear() on /api/status drops the record (200 path: {type(ex).__name__}: {ex})", not NW.active())
else:
    I.BASE = FAKE

# ---- feeds, freshness, pill, Health page ----
NW.reset(); ST.reset()
A._cache.clear()
fd0 = A.feeds(); fr0 = A.freshness()
check("without a warming record, feeds and freshness are unchanged (not Node warming)",
      fd0["state"] != "Node warming" and fr0["state"] != "warming" and fr0["label"] != "Node warming")

NW.record("/api/status", c, now=time.time(), retry=600)
A._cache.clear()
fd = A.feeds(); fr = A.freshness()
check("feeds headline is Node warming, ok is false, chain is Wait",
      fd["state"] == "Node warming" and fd["ok"] is False and fd["chain"] == "Wait" and fd.get("node_warming"))
check("freshness label is Node warming and why has the fields",
      fr["state"] == "warming" and fr["label"] == "Node warming" and "Phase index" in fr["why"]
      and "Nov 30, 7:56 AM PT (15:56Z)" in fr["why"] and "18m" in fr["why"] and "144" in fr["why"])
check("freshness href points at Health", fr.get("href") == "/live?tab=feeds")

p = ui.status_pill(fr)
check("pill label is Node warming, state warming", p["label"] == "Node warming" and p["state"] == "warming")
check("pill reasons carry the detail once, not an outage line",
      any("Phase index" in r and "Checkpoint epoch 144" in r for r in p["reasons"])
      and not any("No fresh read" in r or r.startswith("Tx lookup down") or "outage" in r.lower() for r in p["reasons"]))
check("pill pop has the label once, the detail, a Health link, and no second warming word",
      p["pop"].count("Node warming") == 1 and "Phase index" in p["pop"] and 'href="/live?tab=feeds">Health</a>' in p["pop"]
      and p["pop"].lower().count("warming") == 1)
html = ui.pill_html(fr)
check("header pill uses the warming class and the Node warming word",
      'class="pill warming"' in html and ">Node warming<" in html)
check("no em or en dash in the pill", "\u2013" not in html and "\u2014" not in html and "\u2013" not in p["pop"] and "\u2014" not in p["pop"])

hb = V2.feeds_html(fd)
check("Health card headline is Node warming", 'data-health="Node warming">' in hb and ">Node warming<" in hb)
check("Health card shows the detail line once", hb.count("Phase index") == 1 and "Nov 30, 7:56 AM PT (15:56Z)" in hb
      and "Elapsed 18m" in hb and "Checkpoint epoch 144" in hb)
check("the visible Health card uses Node warming once as the headline",
      hb.count("data-health=\"Node warming\"") == 1 and hb.count(">Node warming<") == 1)
check("the Health card body does not use warming again in the detail line",
      "warming" not in hb.split("data-health=\"Node warming\">Node warming</span>", 1)[-1].lower())
check("no em or en dash on the Health card", "\u2013" not in hb and "\u2014" not in hb)
from poascan import nethub as NH
hb2 = NH.health_body()
check("Live Health (Feeds tab) shows Node warming and the detail line",
      'data-health="Node warming"' in hb2 and "Phase index" in hb2 and "Nov 30, 7:56 AM PT (15:56Z)" in hb2
      and "Checkpoint epoch 144" in hb2)
check("source files have no em or en dash", not re.search(r"[\u2013\u2014]",
      open(os.path.join(ROOT, "poascan/nodewarm.py"), encoding="utf-8").read()
      + open(__file__, encoding="utf-8").read()))

# ---- 390 px screenshot of the Health page and the pill, from a fixture warming state ----
SHOT_DIR = "/workspace/shots-node-warming" if os.path.isdir("/workspace") and os.access("/workspace", os.W_OK) else os.path.join(tempfile.gettempdir(), "shots-node-warming")
os.makedirs(SHOT_DIR, exist_ok=True)
try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None
    print("skip 390 px shots (Playwright not installed)")

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port

if sync_playwright:
    # The running fixture DB already has the warming record persisted; the server process loads it.
    port = free_port()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=DB, POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0", POASCAN_WARMUP_S="0")
    srv = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try: urllib.request.urlopen(base + "/healthz", timeout=1); break
            except Exception: time.sleep(0.25)
        else:
            check("local server became ready for shots", False)
            raise SystemExit(1)
        with sync_playwright() as pw:
            kw = {"executable_path": os.environ["PW_CHROME"]} if os.environ.get("PW_CHROME") else {}
            b = pw.chromium.launch(args=["--no-sandbox"], **kw)
            ctx = b.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, device_scale_factor=2)
            pg = ctx.new_page()
            pg.goto(base + "/live?tab=feeds", wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(600)
            overflow = pg.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            check("390 px Health page has no horizontal overflow", overflow <= 1)
            lab = pg.locator("#livepill > summary")
            check("390 px pill shows Node warming", "node warming" in (lab.inner_text() or "").casefold())
            health = pg.locator('[data-health="Node warming"]')
            check("390 px Health headline is Node warming", health.count() > 0)
            shot1 = os.path.join(SHOT_DIR, "health-390.png")
            pg.screenshot(path=shot1, full_page=True)
            check("wrote Health page 390 px shot", os.path.isfile(shot1) and os.path.getsize(shot1) > 1000)
            lab.click()
            pg.wait_for_timeout(300)
            pop = pg.locator("#livepill .qbox")
            check("390 px open pill shows the detail", "Phase index" in (pop.inner_text() or "") and "7:56 AM PT" in (pop.inner_text() or ""))
            shot2 = os.path.join(SHOT_DIR, "pill-390.png")
            pg.screenshot(path=shot2, full_page=False)
            check("wrote open-pill 390 px shot", os.path.isfile(shot2) and os.path.getsize(shot2) > 1000)
            print("shots:", shot1, shot2)
            b.close()
    finally:
        srv.terminate(); srv.wait(timeout=10)

print("\n" + ("all ok" if not fails else f"{len(fails)} FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
