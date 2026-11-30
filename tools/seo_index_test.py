"""GSC page indexing (1.26.438): every sitemap URL is its own canonical, carries no noindex and is not a moved (301) route;
Apps and Live tabs are self-canonical; internal links on /about do not point at a 301. No network.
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
      and canon("/apps?tab=posts") == "https://poascan.io/apps" and canon("/apps?tab=zzz") == "https://poascan.io/apps" and canon("/apps?tab=art&offset=20") == "https://poascan.io/apps?tab=art")
check("Live tabs are self-canonical; REST is the bare path", canon("/live?tab=feeds") == "https://poascan.io/live?tab=feeds" and canon("/live?tab=rest") == "https://poascan.io/live"
      and canon("/live?sel=/api/v1/txs") == "https://poascan.io/live")
check("the default Apps tab is not listed twice", "/apps?tab=posts" not in SV.STATIC_ROUTES and "/apps" in SV.STATIC_ROUTES)
check("other tabbed pages unchanged", canon("/governance?tab=closes") == "https://poascan.io/governance?tab=closes" and canon("/network?tab=token") == "https://poascan.io/network?tab=token"
      and canon("/agents?sort=x") == "https://poascan.io/agents")
from poascan import views as V
src = open(V.__file__).read()
check("/about links Check my wallet at its home, not the /wallet 301", 'href="/wallet"' not in src)
print("\n" + (f"{len(fails)} failed" if fails else "all passed")); sys.exit(1 if fails else 0)
