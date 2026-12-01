"""GSC page indexing (1.26.438; Googlebot Agent pages 1.26.441): every sitemap URL is its own canonical, carries no noindex and is not a moved (301) route;
Apps, Live and Governance tabs are self-canonical; internal links on /about do not point at a 301. No network.
Usage: python3 tools/seo_index_test.py"""
import os, sys, tempfile
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "seo.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
import urllib.parse
from poascan import db, ui as U, server as SV
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
db.init()
def canon(u):
    path, _, q = u.partition("?"); U.REQ.path = path; U.REQ.qs = urllib.parse.parse_qs(q); return U.canonical()
bad = [p for p in SV.STATIC_ROUTES if canon(p) != "https://poascan.io" + (p if p != "/" else "/")]
check(f"every static sitemap route is its own canonical (bad: {bad})", not bad)
check("no sitemap route is a 301 or leaves the site", not [p for p in SV.STATIC_ROUTES if SV.moved(p.partition('?')[0], {}) or SV.offsite(p)])
check("no sitemap route is robots-blocked", not [p for p in SV.STATIC_ROUTES if SV.sitemap_blocked(p)])
check("Apps tabs are self-canonical; the default tab and an unknown tab are the bare path",
      canon("/apps?tab=atp20") == "https://poascan.io/apps?tab=atp20" and canon("/apps?tab=games") == "https://poascan.io/apps?tab=games"
      and canon("/apps?tab=domains") == "https://poascan.io/apps?tab=domains"
      and canon("/apps?tab=posts") == "https://poascan.io/apps" and canon("/apps?tab=zzz") == "https://poascan.io/apps" and canon("/apps?tab=art&offset=20") == "https://poascan.io/apps?tab=art")
check("Live tabs are self-canonical; REST is the bare path", canon("/live?tab=feeds") == "https://poascan.io/live?tab=feeds" and canon("/live?tab=rest") == "https://poascan.io/live"
      and canon("/live?sel=/api/v1/txs") == "https://poascan.io/live")
check("Governance tabs that render their own view are self-canonical (Protocol no longer names Proposals)",
      all(canon(f"/governance?tab={t}") == f"https://poascan.io/governance?tab={t}" for t in
          ("protocol", "closes", "payouts", "graders", "proposals", "rules", "queue", "at-risk", "never", "directory", "settlement", "changes", "intake", "settleage")))
check("Governance: the default and pure aliases name the tab they render; subtabs name their own URL",
      canon("/governance") == "https://poascan.io/governance" and canon("/governance?tab=overview") == "https://poascan.io/governance"
      and canon("/governance?tab=established") == "https://poascan.io/governance" and canon("/governance?tab=charts") == "https://poascan.io/governance?tab=closes"
      and canon("/governance?tab=forum") == "https://poascan.io/governance?tab=proposals" and canon("/governance?tab=zzz") == "https://poascan.io/governance"
      and canon("/governance?tab=graders&sub=queue") == "https://poascan.io/governance?tab=queue" and canon("/governance?tab=proposals&sub=protocol") == "https://poascan.io/governance?tab=protocol"
      and canon("/governance?tab=proposals&sub=ballots") == "https://poascan.io/governance?tab=proposals&sub=ballots" and canon("/governance?tab=protocol&offset=20") == "https://poascan.io/governance?tab=protocol")
check("the default Apps tab is not listed twice", "/apps?tab=posts" not in SV.STATIC_ROUTES and "/apps" in SV.STATIC_ROUTES)
check("other tabbed pages unchanged", canon("/governance?tab=closes") == "https://poascan.io/governance?tab=closes" and canon("/network?tab=token") == "https://poascan.io/network?tab=token"
      and canon("/agents?sort=x") == "https://poascan.io/agents")
from poascan import views as V
src = open(V.__file__).read()
check("/about links Check my wallet at its home, not the /wallet 301", 'href="/wallet"' not in src)

# ---- 1.26.441: Googlebot may crawl Agent pages; everyone else stays off /address/; /tx/ stays off for all
import re as _re
def _groups(txt):
    """[(agents, [(allow, pattern)])] in Google's reading of robots.txt."""
    out, agents, rules = [], [], None
    for ln in txt.splitlines():
        k, _, v = ln.partition(":"); k, v = k.strip().lower(), v.strip()
        if k == "user-agent":
            if rules is not None: out.append((agents, rules)); agents, rules = [], None
            agents.append(v.lower())
        elif k in ("allow", "disallow"):
            rules = rules if rules is not None else []; rules.append((k == "allow", v))
    if agents: out.append((agents, rules or []))
    return out
class _RP:
    """Google's rules: the most specific matching user-agent group only; within it the longest matching path wins, Allow on a tie."""
    def __init__(s, txt): s.g = _groups(txt)
    def can_fetch(s, ua, url):
        path = "/" + url.split("://", 1)[-1].split("/", 1)[-1]; ua = ua.lower()
        best = max(((len(a), r) for ags, r in s.g for a in ags if a != "*" and a in ua), default=None, key=lambda x: x[0])
        rules = best[1] if best else next((r for ags, r in s.g if "*" in ags), [])
        hit = None
        for allow, pat in rules:
            rx = "^" + _re.escape(pat).replace(r"\*", ".*").replace(r"\$", "$")
            if pat and _re.match(rx, path) and (hit is None or len(pat) > hit[0] or (len(pat) == hit[0] and allow)): hit = (len(pat), allow)
        return True if hit is None else hit[1]
rp = _RP(SV.ROBOTS)
A1 = "https://poascan.io/address/poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR"; T1 = "https://poascan.io/tx/" + "a" * 64
check("robots: Googlebot may fetch an Agent page, not a tx page", rp.can_fetch("Googlebot", A1) and not rp.can_fetch("Googlebot", T1))
check("robots: * (Bingbot), GPTBot and CCBot stay off Agent and tx pages", not any(rp.can_fetch(b, A1) or rp.can_fetch(b, T1) for b in ("Bingbot", "GPTBot", "CCBot", "SomeBot")))
g = SV.ROBOTS.split("User-agent: *", 1)[0]
check("robots: the Googlebot group keeps /tx/, /ws, /fragment/ and sorted copies off", all(x in g for x in ("Disallow: /tx/", "Disallow: /ws", "Disallow: /fragment/", "Disallow: /*sort=")) and "Disallow: /address/" not in g)
check("sitemap_blocked: Agent pages only for the Googlebot group", SV.sitemap_blocked("/address/poa1abc") and not SV.sitemap_blocked("/address/poa1abc", googlebot=True) and SV.sitemap_blocked("/tx/ab", googlebot=True))
from poascan import analytics as A
real = A.rewards_by_addr
fake = {f"poa1{'A' * 40}{i:04d}".replace("0", "Z").replace("I", "J").replace("O", "P").replace("l", "k"): {1: float(i)} for i in range(1, 900)}
A.rewards_by_addr = lambda: dict(fake, notanaddr={1: 9e9})
try:
    top = SV.sitemap_agents()
    check(f"sitemap Agents: capped at {SV.SITEMAP_AGENTS}, largest lifetime rewards first, poa1 only", len(top) == SV.SITEMAP_AGENTS and fake[top[0]][1] == 899.0 and all(a.startswith("poa1") for a in top))
    SV._SITEMAP[:] = [0, ""]; sm = SV.sitemap()
    check("sitemap lists the capped Agent pages", sm.count("/address/") == SV.SITEMAP_AGENTS and "/tx/" not in sm)
    U.REQ.path = "/address/" + top[0]; U.REQ.qs = {}
    check("an Agent page names itself as canonical", U.canonical() == "https://poascan.io/address/" + top[0])
finally:
    A.rewards_by_addr = real; SV._SITEMAP[:] = [0, ""]

# crawler cache and the one-render gate
SV.crawl_addr_put("/address/x", "<html>x</html>", now=1000)
check("crawler copy served inside its TTL, dropped after", SV.crawl_addr_get("/address/x", now=1000 + SV.CRAWL_ADDR_TTL - 1) == "<html>x</html>" and SV.crawl_addr_get("/address/x", now=1001 + SV.CRAWL_ADDR_TTL) is None)
import random as _r; _r.seed(7)
big = "".join(_r.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(SV.CRAWL_ADDR_BYTES // 14))   # barely compressible
for i in range(30): SV.crawl_addr_put(f"/address/b{i}", big)
st = SV.crawl_addr_stats()
check(f"crawler copies stay inside their own byte budget ({st['bytes']} <= {SV.CRAWL_ADDR_BYTES})", st["bytes"] <= SV.CRAWL_ADDR_BYTES and st["evict"] > 0)
class FakeH:
    def __init__(s): s.sent = []
    def send(s, code, body="", ctype=None, extra=None): s.sent.append((code, (extra or {}))); return True
    def _html_hit(s): return False
    def _scrape_gated(s, fn): return fn()
h = FakeH(); SV.H._crawler_address.__get__(h)(lambda: h.sent.append(("rendered", {})), "/address/b29")
check("a kept crawler copy is served with no render", h.sent and h.sent[0][0] == 200 and h.sent[0][1].get("X-POAScan-Copy") == "crawler")
held = [SV.CRAWL_ADDR_SEM.acquire(blocking=False) for _ in range(SV.CRAWL_ADDR_MAX)]
h = FakeH(); SV.H._crawler_address.__get__(h)(lambda: h.sent.append(("rendered", {})), "/address/new1")
for ok in held:
    if ok: SV.CRAWL_ADDR_SEM.release()
check("a second crawler render while one runs gets 503 with Retry-After, no render", h.sent == [(503, {"Retry-After": str(SV.CRAWL_ADDR_RETRY), "Cache-Control": "no-store"})])
h = FakeH(); SV.H._crawler_address.__get__(h)(lambda: h.sent.append(("rendered", {})), "/address/new2")
check("with the render slot free the crawler render runs and releases the slot", h.sent == [("rendered", {})] and SV.CRAWL_ADDR_SEM.acquire(blocking=False) and (SV.CRAWL_ADDR_SEM.release() or True))
print("\n" + (f"{len(fails)} failed" if fails else "all passed")); sys.exit(1 if fails else 0)
