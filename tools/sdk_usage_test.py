"""SDK usage stats: registry cache, User-Agent counts by language and version only, additive sdk.usage, Spec tab cards.
Usage: python3 tools/sdk_usage_test.py"""
import json, os, socket, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.request
from io import BytesIO

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
for k in list(os.environ):
    if k.startswith("POASCAN_") or k == "POA_BASE": os.environ.pop(k, None)

FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "s.db")
os.environ["POASCAN_INDEXER"] = "0"
os.environ["POASCAN_SDK_STATS"] = "0"

from poascan import db, visits as VS, sdkusage as SU, apihub as AH, agentapi as AG, views as V

db.DB_PATH = os.environ["POASCAN_DB"]; db.init()
SU.reset()

# ---- User-Agent parser ----
cases = [
    ("poascan-js/0.4.0 (+https://github.com/jakegallen/poascan/tree/main/sdk)", "js:0.4.0"),
    ("poascan-python/0.3.2 (+https://github.com/jakegallen/poascan/tree/main/sdk)", "python:0.3.2"),
    ("poascan-js/0.1.0", "js:0.1.0"),
    ("MyApp poascan-python/0.4.0", "python:0.4.0"),
    ("@poascan/sdk/0.4.0", "other:0.4.0"),
    ("poascan-sdk/0.2.0", "other:0.2.0"),
    ("poascan-sdk", "other"),
    ("agent @poascan/sdk", "other"),
    ("poascan-sdk-gen/1", None),
    ("poascan-sdk-spec-diff/1", None),
    ("POAScan/1 (+https://poascan.io/about)", None),
    ("python-requests/2.32.0", None),
    ("Mozilla/5.0", None),
    ("", None),
    (None, None),
]
for ua, want in cases:
    got = VS.sdk_client(ua)
    check(f"sdk_client {ua!r} -> {want}", got == want)

# ---- counting: language:version only, no UA in the DB, 7-day sum includes memory ----
clock = [time.time()]
c = VS.Counter(now=lambda: clock[0])
# swap the module counter so sdk_requests_7d sees these hits
old = VS.COUNTER
VS.COUNTER = c
try:
    ua_js = "poascan-js/0.4.0 (+https://github.com/jakegallen/poascan/tree/main/sdk)"
    ua_py = "poascan-python/0.4.0 (+https://github.com/jakegallen/poascan/tree/main/sdk)"
    c.hit("GET", 200, "/api/v1/summary", ua_js, None, lambda: "203.0.113.10")
    c.hit("GET", 200, "/api/v1/summary", ua_js, None, lambda: "203.0.113.10")
    c.hit("GET", 404, "/api/v1/agents/nope", ua_py, None, lambda: "203.0.113.11")
    c.hit("GET", 200, "/mcp", ua_py, None, lambda: "203.0.113.11")
    c.hit("GET", 200, "/", ua_js, None, lambda: "203.0.113.10")  # not API or MCP
    c.hit("GET", 200, "/api/v1/summary", "Mozilla/5.0", None, lambda: "203.0.113.12")
    check("unflushed 7d count is 4 (2 js API, 1 python API, 1 python MCP; home skipped)", VS.sdk_requests_7d(clock[0]) == 4)
    check("flush ok", c.flush())
    check("flushed 7d count stays 4 (memory emptied, rows in DB)", VS.sdk_requests_7d(clock[0]) == 4)
    rows = db.q("SELECT key, n FROM visit_counts WHERE metric='sdk'")
    keys = {r["key"]: r["n"] for r in rows}
    check(f"stored keys are language:version only {keys}", keys == {"js:0.4.0": 2, "python:0.4.0": 2})
    raw = open(os.environ["POASCAN_DB"], "rb").read()
    wal = os.environ["POASCAN_DB"] + "-wal"
    raw += open(wal, "rb").read() if os.path.exists(wal) else b""
    check("raw DB holds no User-Agent string or test IP", b"poascan-js/0.4.0" not in raw and b"203.0.113" not in raw
          and b"github.com/jakegallen/poascan" not in raw)
    # older day in the window
    day0 = VS.today(clock[0] - 3 * 86400)
    db.write("INSERT INTO visit_counts(day,metric,key,n) VALUES (?,?,?,?)", (day0, "sdk", "js:0.3.2", 5))
    check("7d sum includes a day 3 days back", VS.sdk_requests_7d(clock[0]) == 9)
    day_old = VS.today(clock[0] - 8 * 86400)
    db.write("INSERT INTO visit_counts(day,metric,key,n) VALUES (?,?,?,?)", (day_old, "sdk", "js:0.1.0", 99))
    check("a day 8 days back is outside the window", VS.sdk_requests_7d(clock[0]) == 9)
finally:
    VS.COUNTER = old

# ---- migration from a pjoin-only table ----
tmp2 = tempfile.mkdtemp(); dbp2 = os.path.join(tmp2, "m.db")
con = sqlite3.connect(dbp2)
con.executescript("CREATE TABLE visit_counts(day TEXT NOT NULL, metric TEXT NOT NULL CHECK (metric IN ('api','mcp','client','prompt','tag','device','country','edge','search','404','5xx','ms','pjoin')),"
                  " key TEXT NOT NULL CHECK (length(key) <= 64), n INTEGER NOT NULL DEFAULT 0 CHECK (n >= 0), PRIMARY KEY (day, metric, key)) WITHOUT ROWID;"
                  " INSERT INTO visit_counts VALUES('2026-10-01','pjoin','none',2);")
con.commit(); con.close()
r = subprocess.run([sys.executable, "-c",
                    "import os,sys; sys.path.insert(0, os.getcwd()); os.environ['POASCAN_DB']=sys.argv[1]\n"
                    "from poascan import db; db.DB_PATH=sys.argv[1]; db.init(); db.init()\n"
                    "db.write(\"INSERT INTO visit_counts VALUES('2026-12-02','sdk','js:0.4.0',3)\")", dbp2],
                   cwd=ROOT, capture_output=True, text=True)
con = sqlite3.connect(dbp2)
rows = sorted(con.execute("SELECT * FROM visit_counts").fetchall())
sql = con.execute("SELECT sql FROM sqlite_master WHERE name='visit_counts'").fetchone()[0]
left = con.execute("SELECT count(*) FROM sqlite_master WHERE name='visit_counts_new'").fetchone()[0]
con.close()
check(f"pjoin-only table rebuilt with sdk, rows kept ({r.returncode}, {r.stderr[-200:]})",
      r.returncode == 0 and "'sdk'" in sql and "'pjoin'" in sql and left == 0
      and rows == [("2026-10-01", "pjoin", "none", 2), ("2026-12-02", "sdk", "js:0.4.0", 3)])

# ---- registry cache: success, 404 fail-soft, last good kept ----
class Fake:
    def __init__(self, routes): self.routes = routes; self.calls = []
    def __call__(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        self.calls.append(url)
        code, body = self.routes.get(url, (404, b'{"error":"missing"}'))
        if code >= 400:
            raise urllib.error.HTTPError(url, code, "err", hdrs=None, fp=BytesIO(body))
        class R:
            def read(self, n=-1):
                return body if n < 0 or n >= len(body) else body[:n]
            def __enter__(self): return self
            def __exit__(self, *a): pass
        return R()

SU.reset()
ok = Fake({
    SU.NPM_WEEK: (200, b'{"downloads":12,"package":"@poascan/sdk"}'),
    SU.NPM_MONTH: (200, b'{"downloads":40,"package":"@poascan/sdk"}'),
    SU.PYPI_RECENT: (200, b'{"data":{"last_day":5,"last_week":149,"last_month":149},"package":"poascan"}'),
})
check("refresh ok on good registry payloads", SU.refresh(opener=ok, now=1_700_000_000) == "ok")
u = SU.usage()
check(f"usage shape after a good fetch {u}", u["npm_week"] == 12 and u["pypi_week"] == 149 and u["npm_month"] == 40
      and u["pypi_month"] == 149 and u["fetched_at"] == "2023-11-14T22:13:20Z" and isinstance(u["api_requests_7d"], int))
check("static SDK keys unchanged beside usage", {"npm", "pypi", "source", "install"} <= set(AG.SDK) and "usage" not in AG.SDK)
# 404 on npm, pypi still works: keep last npm, update pypi
partial = Fake({
    SU.NPM_WEEK: (404, b'{"error":"package @poascan/sdk not found"}'),
    SU.NPM_MONTH: (404, b'{"error":"package @poascan/sdk not found"}'),
    SU.PYPI_RECENT: (200, b'{"data":{"last_day":6,"last_week":150,"last_month":150},"package":"poascan"}'),
})
st = SU.refresh(opener=partial, now=1_700_000_100)
check(f"npm 404 is partial, last npm kept ({st})", st.startswith("partial:") and "npm_week:HTTP 404" in st)
u = SU.usage()
check("last good npm kept, pypi updated", u["npm_week"] == 12 and u["npm_month"] == 40 and u["pypi_week"] == 150)
# total failure keeps everything
bad = Fake({})
st = SU.refresh(opener=bad, now=1_700_000_200)
check("all-fail refresh keeps the last good value", SU.usage()["npm_week"] == 12 and SU.usage()["pypi_week"] == 150)
# blob survives reset + load
SU.reset()
check("reset clears memory", SU.usage()["npm_week"] is None)
SU._load_blob()
check("last good value reloads from the blob", SU.usage()["npm_week"] == 12 and SU.usage()["pypi_week"] == 150)

# ---- UI cards ----
html = AH.sdk_body()
check("cards for npm, PyPI and Hits when figures exist", 'class="stats three sdkst"' in html and ">npm<" in html and ">PyPI<" in html and ">Hits<" in html
      and "12" in html and "150" in html)
check("SDK block uses no em or en dash", "\u2014" not in html and "\u2013" not in html)
check("cards are watermarked stat cards, no sub-line class", html.count('class="stat"') == 3 and 'class="ss"' not in html)
# hide npm when unknown
SU.reset()
html0 = AH.sdk_body()
check("npm and PyPI cards are omitted when unknown; Hits stays", 'class="stats one sdkst"' in html0 and ">Hits<" in html0
      and ">npm<" not in html0 and ">PyPI<" not in html0 and 'class="stat"' in html0)

# ---- about and privacy ----
# views.about() and privacy() need a lot of data; check the source strings and rendered privacy if cheap
priv = V.privacy()
check("/privacy names SDK request counts, no User-Agent stored, no em dash", "SDK requests." in priv and "The User-Agent itself is not stored." in priv and "\u2014" not in priv)
about = open(os.path.join(ROOT, "poascan", "views.py"), encoding="utf-8").read()
check("/about#sdk-usage explains npm, PyPI, Hits and sdk.usage", 'id="sdk-usage"' in about and "npm_week" in about and "api_requests_7d" in about and "pypistats" in about)

# ---- live index field via a local server (no registry fetch: INDEXER=0) ----
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tempfile.mkdtemp(), "t.db"),
           POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SDK_STATS="0")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    base = f"http://127.0.0.1:{port}"
    for _ in range(150):
        try:
            if urllib.request.urlopen(base + "/healthz", timeout=5).status == 200: break
        except Exception:
            time.sleep(0.2)
    def get(path, headers=None):
        req = urllib.request.Request(base + path, headers=headers or {})
        return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    idx = json.loads(get("/api/v1"))
    usage = idx["sdk"].get("usage") or {}
    check("/api/v1 sdk.usage is additive and keeps install/source",
          idx["sdk"]["install"] == {"npm": "npm i @poascan/sdk", "pip": "pip install poascan"}
          and set(usage) >= {"npm_week", "pypi_week", "api_requests_7d"}
          and usage["npm_week"] is None and usage["pypi_week"] is None and usage["api_requests_7d"] == 0)
    oa = json.loads(get("/openapi.json"))
    check("OpenAPI x-sdk stays the static field (no volatile usage)", oa["info"]["x-sdk"] == AG.SDK)
    get("/api/v1/summary", headers={"User-Agent": "poascan-js/0.4.0 (+https://github.com/jakegallen/poascan/tree/main/sdk)"})
    # index is cached 5 min; call sdk_index via a second path that still reads live usage from the process
    # Force a fresh index by waiting is bad; instead hit usage through the page and accept cache.
    # Clear is not available remotely. Check the Spec tab Hits and /about after a request.
    # The first /api/v1 was 0; the cached index may still say 0. Fetch about and spec html.
    spec = get("/live?tab=spec")
    check("Spec tab always shows the Hits card", ">Hits<" in spec and 'sdkst' in spec and "npm i @poascan/sdk" in spec)
    ab = get("/about")
    check("live /about has the SDK usage method", 'id="sdk-usage"' in ab and "sdk.usage" in ab)
    # confirm the process counted the UA by querying a new server-side path: flush isn't needed for in-memory,
    # but /api/v1 is cached. Check via privacy + a direct second process is heavy.
    # Instead, look at /ops? no token. We'll trust unit counts and only assert the request didn't 500.
    check("SDK UA request did not break /api/v1", "error" not in json.loads(get("/api/v1/summary")))
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
