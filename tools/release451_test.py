"""1.26.451: rendered pages persist to /data across a restart, crawler cache misses on heavy pages are rate limited, and
the Ask your agent Perplexity link is copy-first. In-process plus one local server on a temp database; no request leaves
the box. Prints the measured restart-to-warm time. Usage: python3 tools/release451_test.py"""
import os, sys, tempfile, time, json, socket, subprocess, sqlite3, urllib.request, urllib.error
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r.db"), POA_BASE="http://127.0.0.1:9", POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1")
from poascan import htmlcache as HC, crawlctl as CC, join as J, db, segments as SG
db.init()
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
def nodash(s): return "\u2014" not in s and "\u2013" not in s

H64 = lambda i: f"{i:064x}"
ADDR = "poa1" + "A" * 44
seg = SG.selected()
# ---- A: which keys may be written
check("disk: public tx, address and epoch visitor keys only",
      HC.disk_ok(HC.key(f"/tx/{H64(1)}", {}, seg, False)) and HC.disk_ok(HC.key(f"/address/{ADDR}", {"page": ["2"]}, seg, False))
      and HC.disk_ok(HC.key("/epoch/12", {}, seg, False)))
check("disk: never a crawler copy, an API body, /wallet, /ops, /start or a query with any other key",
      not HC.disk_ok(HC.key(f"/tx/{H64(1)}", {}, seg, True)) and not HC.disk_ok(HC.key("/api/v1/txs", {}, seg, False))
      and not HC.disk_ok(HC.key("/wallet", {"address": [ADDR]}, seg, False)) and not HC.disk_ok(HC.key("/ops/visits", {}, seg, False))
      and not HC.disk_ok(HC.key("/start", {}, seg, False)) and not HC.disk_ok(HC.key(f"/address/{ADDR}", {"key": ["abc"]}, seg, False))
      and not HC.disk_ok(HC.key(f"/address/{ADDR}", {"page": ["../x"]}, seg, False)) and not HC.disk_ok(HC.key("/tx/nothex", {}, seg, False)))

# ---- A: checkpoint and reload
now = time.time()
for i in range(40): HC.put(HC.key(f"/tx/{H64(i)}", {}, seg, False), f"<html>tx {i}</html>", now=now - 60 + i)
HC.put(HC.key(f"/tx/{H64(99)}", {}, seg, True), "<html>crawler copy</html>")
HC.put(HC.key("/wallet", {"address": [ADDR]}, seg, False), "<html>wallet</html>")
w = HC.persist_disk(force=True)
c = sqlite3.connect(HC._disk_path()); rows = c.execute("SELECT k, schema FROM pages").fetchall(); c.close()
check(f"checkpoint writes the 40 eligible pages and nothing else ({w}, {len(rows)})", w == 40 and len(rows) == 40
      and all("/tx/" in k for k, _ in rows) and all(s == HC.DISK_SCHEMA for _, s in rows))
check("restored copies are at most 1 h old by default", HC.DISK_MAX_AGE_S == 3600)
check("checkpoint is in its own file beside the database, not poascan.db", HC._disk_path() == os.path.join(tmp, "htmlcache.db"))
check("a second checkpoint with nothing new writes nothing", HC.persist_disk(force=True) == 0)

def wipe():
    with HC._lock: HC._c.clear(); HC._bytes[0] = 0; HC._restored.clear(); HC._dirty.clear()
wipe()
n = HC.load_disk()
k0 = HC.key(f"/tx/{H64(0)}", {}, seg, False)
check(f"reload puts every page back ({n})", n == 40 and HC.restored_ok(k0))
calls = []
def fn(): calls.append(1); return "<html>fresh</html>"
h = HC.render(k0, 30, fn)
check("a restored page is served at once with the restored tag", h == "<html>tx 0</html>" and HC.take_copy_kind() == "restored" and HC.take_copy_kind() is None)
for _ in range(50):
    if calls and not HC.waiting(k0): break
    time.sleep(0.05)
check("a visitor hit refreshes it once in the background, then the fresh copy is served", len(calls) == 1 and HC.render(k0, 30, fn) == "<html>fresh</html>" and not HC.restored_ok(k0))
kc = HC.key(f"/tx/{H64(1)}", {}, seg, True)
with HC._lock: HC._c[kc] = HC._c[HC.key(f"/tx/{H64(1)}", {}, seg, False)]; HC._restored.add(kc)
c2 = []
check("a crawler hit on a restored copy never starts a render", HC.render(kc, 30, lambda: c2.append(1) or "x") == "<html>tx 1</html>" and (time.sleep(0.2) or not c2))
k2 = HC.key(f"/tx/{H64(2)}", {}, seg, False)
HC._disk["loaded_at"] = time.time() - HC.RESTORE_WINDOW_S - 1
check("after the boot window a restored copy is no longer served without a render", not HC.restored_ok(k2))
HC._disk["loaded_at"] = time.time()

# ---- A: versioning, age and caps
wipe(); old_schema = HC.DISK_SCHEMA; HC.DISK_SCHEMA = old_schema + 1
check("a DISK_SCHEMA bump loads nothing from older rows", HC.load_disk() == 0)
HC.put(HC.key(f"/tx/{H64(500)}", {}, seg, False), "<html>new</html>"); HC.persist_disk(force=True)
c = sqlite3.connect(HC._disk_path()); left = c.execute("SELECT COUNT(*), MIN(schema) FROM pages").fetchone(); c.close()
check(f"and the next checkpoint deletes them ({left})", left == (1, old_schema + 1))
HC.DISK_SCHEMA = old_schema
c = sqlite3.connect(HC._disk_path()); c.execute("DELETE FROM pages"); c.commit(); c.close()
wipe(); HC.put(HC.key(f"/tx/{H64(600)}", {}, seg, False), "<html>ancient</html>", now=time.time() - HC.DISK_MAX_AGE_S - 10); HC.persist_disk(force=True)
wipe()
check("a page older than DISK_MAX_AGE_S is never reloaded", HC.load_disk() == 0)
rows_cap = HC.DISK_MAX_ROWS; HC.DISK_MAX_ROWS = 25
wipe()
for i in range(60): HC.put(HC.key(f"/tx/{H64(1000 + i)}", {}, seg, False), f"<html>{i}</html>", now=time.time() - 60 + i)
HC.persist_disk(force=True)
c = sqlite3.connect(HC._disk_path()); kept = [k for (k,) in c.execute("SELECT k FROM pages")]; c.close()
check(f"row cap keeps the newest ({len(kept)})", len(kept) == 25 and any(H64(1059) in k for k in kept) and not any(H64(1000) in k for k in kept))
HC.DISK_MAX_ROWS = rows_cap
st = HC.state()["disk"]
check("page_cache.disk telemetry: counts only", st["enabled"] and isinstance(st["rows"], int) and "html" not in json.dumps(st))
mb = HC.MAX_BYTES; HC.MAX_BYTES = 4000; wipe()
check("reload never fills more than DISK_LOAD_FRAC of the memory cap", HC.load_disk() * HC.size("<html>59</html>") <= int(4000 * HC.DISK_LOAD_FRAC))
HC.MAX_BYTES = mb
wipe(); HC._disk_index.clear(); HC._disk["loaded_at"] = time.time()
kl = HC.key(f"/tx/{H64(1059)}", {}, seg, False)
check("a page not preloaded and not indexed is not read from disk", not HC.restored_ok(kl))
c = sqlite3.connect(HC._disk_path()); HC._reindex(c, time.time()); c.close()
check("an indexed page is read from disk on demand and served restored", HC.restored_ok(kl) and HC.render(kl, 30, lambda: "x") == "<html>59</html>" and HC.take_copy_kind() == "restored")
check("the shed path reads a checkpointed page at any age inside the cap", HC.last_on_disk(HC.key(f"/tx/{H64(1058)}", {}, seg, False)) == "<html>58</html>"
      and HC.last_on_disk(HC.key(f"/tx/{H64(1058)}", {}, seg, True)) is None)

# ---- B: crawler control
IP = lambda s: {"Fly-Client-IP": s}
BROWSER = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1"
GPT = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)"
AH = "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)"
check("names: declared crawlers only", CC.name(GPT) == "gptbot" and CC.name(AH).startswith("ahrefsbot") and CC.name("") is None
      and CC.name("python-requests/2.31") is None and CC.name("curl/8.5") is None and CC.name(BROWSER) is None)
tx = f"/tx/{H64(7)}"
check("a person in a browser is never limited", all(CC.check(tx, BROWSER, IP("198.51.100.1")) == 0 for _ in range(200)))
check("an agent fetching for a person (ChatGPT-User) is never limited",
      all(CC.check(tx, "Mozilla/5.0 AppleWebKit/537.36 (compatible; ChatGPT-User/1.0; +https://openai.com/bot)", IP("198.51.100.2")) == 0 for _ in range(200)))
check("no proxied client address (local runs) is never limited", all(CC.check(tx, AH, {}) == 0 for _ in range(200)))
check("light paths are never limited (robots, sitemap, API, static, start)",
      all(CC.check(p, AH, IP("198.51.100.3")) == 0 for p in ("/robots.txt", "/sitemap.xml", "/api/v1/txs", "/static/app.js", "/start", "/healthz") for _ in range(100)))
r = [CC.check(tx, "", IP("198.51.100.4")) for _ in range(CC.IP_BURST + 1)]
check(f"an empty User-Agent is limited per client after its burst, with Retry-After >= {CC.RETRY_MIN}", r[:-1] == [0] * CC.IP_BURST and r[-1] >= CC.RETRY_MIN)
check("another empty-UA client is unaffected (no wholesale empty-UA block)", CC.check(tx, "", IP("198.51.100.5")) == 0)
check("python-requests from another client is unaffected too", CC.check(tx, "python-requests/2.31", IP("198.51.100.6")) == 0)
CC.UA_LIMIT.b.clear()
spread = [CC.check(f"/address/{ADDR}", GPT, IP(f"203.0.113.{i % 250}")) for i in range(CC.UA_BURST + 5)]
check("a named crawler rotating IPs shares one bucket", spread[:CC.UA_BURST] == [0] * CC.UA_BURST and all(x >= CC.RETRY_MIN for x in spread[CC.UA_BURST:]))
CC.IP_LIMIT.b.clear(); CC.UA_LIMIT.b.clear()
warm = [CC.check("/epoch/3", AH, IP("192.0.2.9"), warming=True) for _ in range(CC.IP_BURST)]
check("during warm-up a crawler miss costs more", warm.count(0) == CC.IP_BURST // CC.WARM_COST)

# ---- C: Ask your agent Perplexity is copy-first
apps = J.apps()
check("Ask your agent: Perplexity copies then opens the bare site, no ?q=",
      'data-cpopen="https://www.perplexity.ai/"' in apps and 'data-app="Perplexity"' in apps and "perplexity.ai/search?q=" not in apps
      and 'data-pre=""' in apps.split('data-app="Perplexity"')[0].rsplit("<button", 1)[-1])
check("Ask your agent: ChatGPT, Claude and Grok links unchanged",
      "https://chatgpt.com/?q=" in apps and "https://claude.ai/new?q=" in apps and "https://grok.com/?q=" in apps)
check("Ask your agent: Perplexity stays in the top row", 'data-app="Perplexity"' in apps.split("data-more")[0])
check("Ask your agent markup has no em or en dash", nodash(J.ask_modal()))

# ---- 390 px pass: touch targets
css = open(os.path.join(ROOT, "static", "style.css"), encoding="utf-8").read()
check("touch: short table links and footer links get a 24 px hit area on coarse pointers only",
      "@media (pointer:coarse){\n table td>a:not([class]){position:relative}" in css and "min-width:24px" in css.split("1.26.451 (390 px pass)")[1])

# ---- live server: restart-to-warm with a checkpoint on disk
def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def get(base, u, h=None):
    try:
        with op.open(urllib.request.Request(base + u, None, h or {}), timeout=30) as f:
            return f.status, {k.lower(): v for k, v in f.headers.items()}, f.read()
    except urllib.error.HTTPError as e: return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
N = int(os.environ.get("RESTART_PAGES", "2700"))
c = sqlite3.connect(HC._disk_path()); c.execute("DELETE FROM pages"); c.commit(); c.close()
wipe(); big = "<html>" + ("<tr><td>row</td><td>0.000123</td></tr>" * 300) + "</html>"   # about 11 KB of HTML a page
for i in range(N):   # checkpoints between batches, as the warm loop does every DISK_EVERY seconds
    HC.put(HC.key(f"/tx/{H64(10_000 + i)}", {}, seg, False), big.replace("row", f"r{i}", 1), now=time.time() - 30)
    if i % 500 == 499: HC.persist_disk(force=True)
HC.persist_disk(force=True); wipe()
port = free_port(); base = f"http://127.0.0.1:{port}"
env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, "r.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9",
           POASCAN_MAINTENANCE="0", POASCAN_HTML_CACHE="1")
t0 = time.time()
srv = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    up = None
    for _ in range(300):
        try:
            if get(base, "/healthz")[0] == 200: up = time.time() - t0; break
        except Exception: pass
        time.sleep(0.05)
    lat = []; ok = 0
    sample = list(range(0, N, max(1, N // 200)))
    for i in sample:
        a = time.time(); code, hd, body = get(base, f"/tx/{H64(10_000 + i)}", {"User-Agent": BROWSER}); lat.append(time.time() - a)
        good = code == 200 and hd.get("x-poascan-copy") == "restored" and f"r{i}".encode() in body and hd.get("cache-control") == "no-store"
        ok += good
        if not good and os.environ.get("DEBUG451"): print("miss", i, code, hd.get("x-poascan-copy"), hd.get("cache-control"), body[:80])
    lat.sort()
    p95 = lat[int(0.95 * (len(lat) - 1))] if lat else None
    print(f"measured: {N} pages on disk; boot to first 200 /healthz {up:.2f}s; {ok}/{len(sample)} sampled pages served restored; p50 {lat[len(lat)//2]*1000:.0f} ms, p95 {p95*1000:.0f} ms")
    check(f"restart: every sampled page is served from the checkpoint at once ({ok}/{len(sample)})", up is not None and ok == len(sample) and p95 < 1.0)
    code, hd, _ = get(base, "/robots.txt")
    check("robots.txt still 200", code == 200)
finally:
    srv.terminate()
    try: srv.wait(10)
    except Exception: srv.kill()

print("PASS" if not fails else f"FAIL {len(fails)}: {fails}")
sys.exit(1 if fails else 0)
