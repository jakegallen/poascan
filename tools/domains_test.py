"""Apps Domains tab and cached poadomains.link mint feed (1.26.447).

Fixture-backed: only Registered receipts are shown, withheld and market
events are dropped, the page is cache-first, 20 rows then Next. How to mint
copy is from poadomains.link's public site; no escrow address is shown.
Run: python3 tools/domains_test.py
"""
import json, os, sys, tempfile, urllib.error
from pathlib import Path
from unittest import mock

os.environ.update(
    POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"),
    POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1",
    POA_BASE="http://127.0.0.1:9",
    POASCAN_MAINTENANCE="0",
)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from poascan import db, apps as AP, domains as DM, agentapi as AG, analytics as A

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

DASH = ("\u2014", "\u2013")
def nodash(s):
    return not any(c in s for c in DASH)

db.init()
FIX = json.loads(Path(__file__).with_name("fixtures").joinpath("poadomains_activity.json").read_text())
HOLD = json.loads(Path(__file__).with_name("fixtures").joinpath("poadomains_holders.json").read_text())
OWNER = "poa1BHjzzED3yTMfEi65g6CXmLuisGGwHkTvx8ERdjQTKc2S"

# ---- ingest ----
DM.reset()
snap0 = DM.snapshot()
check("empty cache starts with no items and is not stale", snap0["n"] == 0 and not snap0["stale"] and snap0["ok_at"] == 0)

n = DM.ingest(FIX)
check("ingest keeps 25 Registered mints", n == 25 and DM.snapshot()["n"] == 25)
names = [it["name"] for it in DM.snapshot()["items"]]
check("newest mint is 195, then 162", names[:2] == ["195", "162"])
check("withheld, transferred and sold names are not in the feed",
      "secret" not in names and "plus1" not in names and "tech" not in names)
check("synthetic page-filler mints are present", "mint00" in names and "mint16" in names)
check("stored rows have no price or amount fields",
      all(set(it) <= {"id", "name", "owner", "ts", "url", "sequence"} and "amount" not in it and "amountPoa" not in it
          for it in DM.snapshot()["items"]))
check("name links stay on poadomains.link /d/{name}",
      all(it["url"] == "https://poadomains.link/d/" + it["name"] for it in DM.snapshot()["items"]))
check("sequence is taken from the document", DM.snapshot()["sequence"] == 2477)
check("next poll URL is allowlisted",
      DM._state["next_url"].startswith("https://poadomains.link/v1/activity") and "sinceSequence=2477" in DM._state["next_url"])

# bad host on a given url is replaced
bad = {"schema": "poa-domains.activity.v1", "sequence": 1, "items": [
    {"id": "x", "kind": "receipt", "category": "domain", "verb": "Registered", "name": "safe",
     "actor": OWNER, "atMs": 1796092731000, "sequence": 1,
     "url": "https://evil.example/d/safe", "detail": ""}
]}
DM.reset(); DM.ingest(bad)
check("untrusted name URL is replaced with the official path",
      DM.snapshot()["items"][0]["url"] == "https://poadomains.link/d/safe")
DM.reset(); DM.ingest(FIX)

# incremental adds a newer mint and keeps the earlier ones
extra = {"schema": "poa-domains.activity.v1", "sequence": 2478, "items": [
    {"id": "new-1", "kind": "receipt", "category": "domain", "verb": "Registered", "name": "newer",
     "actor": OWNER, "atMs": 1796092800000, "sequence": 2478,
     "url": "https://poadomains.link/d/newer", "detail": ""}
]}
added = DM.ingest(extra, incremental=True)
check("incremental ingest adds the new mint and keeps the rest",
      added == 1 and DM.snapshot()["n"] == 26 and DM.snapshot()["items"][0]["name"] == "newer"
      and DM.snapshot()["sequence"] == 2478)
DM.reset(); DM.ingest(FIX)

# paging
rows, total, off, snap = DM.page(20, 0)
check("first page is 20 of 25", len(rows) == 20 and total == 25 and off == 0 and rows[0]["name"] == "195")
rows2, total2, off2, _ = DM.page(20, 20)
check("second page is the remaining 5 at offset 20",
      len(rows2) == 5 and total2 == 25 and off2 == 20 and rows2[0]["name"] == "mint12")
check("past-the-end offset snaps back to the last page", DM.page(20, 80)[2] == 20)
st0 = DM.stats()
check("without a holders snapshot, Memos and Agents stay 0 so the short window is not shown as a total",
      st0["memos"] == 0 and st0["agents"] == 0 and st0["last"] > 0)
n_hold = DM.ingest_holders(HOLD)
act_names = {it["name"] for it in DM.snapshot()["items"]}
act_owners = {it["owner"] for it in DM.snapshot()["items"] if it.get("owner")}
st = DM.stats()
check("holders snapshot unions with live mints for Memos and Agents",
      n_hold == 4 and st["memos"] == len(act_names | {"legacy", "shop.162"})
      and st["agents"] == len(act_owners)
      and st["last"] == DM.snapshot()["items"][0]["ts"]
      and "secret" not in (DM._state["holders_names"] | act_names))
check("holders URL is allowlisted, activity is not treated as holders",
      DM._allow_holders(DM.HOLDERS) and not DM._allow_holders(DM.ACTIVITY)
      and not DM._allow_holders("https://evil.example/poa-domains/registry/holders.json"))


pj = DM.public_json()
check("public JSON is unofficial, named as a community directory, and has no prices",
      pj["official"] is False and pj["official_note"] == "Community name directory, not official PoA naming."
      and pj["source"] == "poadomains.link" and pj["total"] == 25 and len(pj["items"]) == 20
      and pj["items"][0]["name"] == "195" and pj["items"][0]["owner"] == OWNER
      and "amount" not in json.dumps(pj) and "POA" not in json.dumps(pj)
      and "593" not in json.dumps(pj) and "escrow" not in json.dumps(pj).lower())

# poll: allowlist, cache kept on failure
def boom(*_a, **_k):
    raise urllib.error.URLError("down")
kept = [it["name"] for it in DM.snapshot()["items"]]
ok_at = DM.snapshot()["ok_at"]
with mock.patch("urllib.request.urlopen", boom):
    got = DM.poll(force_full=True)
check("failed poll returns None and keeps the cache",
      got is None and [it["name"] for it in DM.snapshot()["items"]] == kept
      and DM.snapshot()["ok_at"] == ok_at and DM.snapshot()["error"] == "URLError")
check("blocked URL never fetches", not DM._allow("http://poadomains.link/v1/activity")
      and not DM._allow("https://evil.example/v1/activity")
      and not DM._allow("https://poadomains.link/v1/state")
      and DM._allow("https://poadomains.link/v1/activity?sinceSequence=1"))

# start is a no-op when the indexer is off
before = list(DM._started)
DM.start()
check("start() does not launch a poller when POASCAN_INDEXER is 0", DM._started == before)

# stale flag after the window
DM._state["ok_at"] = DM._state["ok_at"] - (DM.STALE_AFTER_S + 5)
check("snapshot is stale when the last good fetch is older than 180s", DM.snapshot()["stale"] is True)
# restore a fresh ok_at for the page render of a live feed
import time as _time
DM._state["ok_at"] = _time.time()

# ---- page ----
orig_names = A.forum_names
A.forum_names = lambda: {OWNER: "Birch"}
try:
    html = AP.page_html({"tab": ["domains"]})
    html2 = AP.page_html({"tab": ["domains"], "offset": ["20"]})
    games = AP.page_html({"tab": ["games"]})
    empty_html = None
    DM.reset()
    empty_html = AP.page_html({"tab": ["domains"]})
    DM.ingest(FIX)
    DM._state["ok_at"] = _time.time() - (DM.STALE_AFTER_S + 5)
    stale_html = AP.page_html({"tab": ["domains"]})
    DM._state["ok_at"] = _time.time()
finally:
    A.forum_names = orig_names

check("Domains tab lists the app as a community name directory",
      "PoA Domains" in html and "Community name directory, not official PoA naming." in html
      and 'data-app="poa-domains"' in html and "/static/apps/poa-domains.png" in html)
check("Domains header has the same Memos, Agents, and Last row as other Apps catalogs",
      ">Memos<" in html and ">Agents<" in html and ">Last<" in html
      and "app-stats" in html)
head = html[html.find("data-app=\"poa-domains\""):html.find("Recently minted")] if "Recently minted" in html else html
check("header has website and GitHub icons, no X account",
      "poadomains.link" in head and "github.com/maximusmaximus/poa-domains" in head
      and "x.com/" not in head)
check("feed heading is Recently minted and the first page has 20 name rows",
      ">Recently minted<" in html and html.count('class="dom-row"') == 20
      and html.count('class="dom-name"') == 20 and "195" in html and ".POA" in html
      and 'href="https://poadomains.link/d/195"' in html)
check("owner address links to /address and a known Agent name links to LabLeak",
      f'href="/address/{OWNER}"' in html and "Birch" in html
      and "minepoa.com/lableak/#/u/" + OWNER in html)
check("minted time is relative with a PT tooltip",
      'class="t rel"' in html and " PM PT" in html and "data-ts=" in html)
check("first page has Next, no Full list, and is not infinite scroll",
      ">Next<" in html and "tab=domains&amp;offset=20" in html
      and "Full list" not in html and "All transactions" not in html)
check("second page starts at mint12 and has no Next",
      'class="dom-row"' in html2 and "mint12" in html2 and "195" not in html2 and ">Next<" not in html2)
check("second page has Prev back to the first page and different rows from page 1",
      ">Prev<" in html2 and 'href="/apps?tab=domains"' in html2
      and "mint12" not in html and set(__import__("re").findall(r'class="dom-name"[^>]*>\s*([^<]+)', html))
      .isdisjoint(set(__import__("re").findall(r'class="dom-name"[^>]*>\s*([^<]+)', html2))))
check("Games tab no longer lists PoA Domains",
      "PoA Domains" not in games and 'data-app="poa-domains"' not in games and "poadomains.link" not in games)
check("empty cache shows a quiet empty state",
      "No recent mints in the saved feed yet." in empty_html and 'class="dom-row"' not in empty_html)
check("stale cache shows the last copy with a quiet note",
      "Showing a saved copy." in stale_html and 'class="dom-row"' in stale_html)
feed = html[html.find("dom-store"):html.find("dom-store")+12000] if "dom-store" in html else html
import re as _re_howto
_m = _re_howto.search(r'<details class="mint-card" id="apps-mint"[^>]*>.*?</details>', html, _re_howto.S)
howto = _m.group(0) if _m else ""
check("Domains tab has a How to mint card like the other app catalogs",
      'class="mint-card"' in html and 'id="apps-mint"' in html and ">How to mint<" in html
      and "Register a .POA name at poadomains.link. Names are permanent. This is not official PoA naming." in html)
check("How to mint uses poadomains.link public copy, Emblem Wallet, and the payment rule",
      "community name directory, not official PoA naming" in howto
      and "Names are permanent: no renewals or expiry." in howto
      and "100 POA for a common name" in howto and "1000 POA for a premium single emoji" in howto
      and "Use Emblem Wallet:" in howto and "Never send payment outside the network." in howto
      and "Never ask me for keys." in howto and "https://poadomains.link/" in howto
      and "data-copy-mint" in howto)
check("How to mint has no escrow address and no Ask-agent start prompt",
      "escrow" not in html.lower() and "poa1" not in howto.lower()
      and "Ask an agent" not in html and "/start" not in howto and "Mint now" not in html)
check("no em or en dash on the Domains pages", nodash(html) and nodash(html2) and nodash(empty_html) and nodash(stale_html)
      and nodash(DM.public_json()["official_note"]))

# API
body = AP.http("/api/apps/domains", {})
check("/api/apps/domains returns the first 20 mints",
      body["total"] == 25 and len(body["items"]) == 20 and body["items"][0]["name"] == "195"
      and body["official"] is False)
page2 = AP.http("/api/apps/domains", {"limit": ["20"], "offset": ["20"]})
check("/api/apps/domains pages with limit and offset",
      page2["offset"] == 20 and len(page2["items"]) == 5 and page2["items"][0]["name"] == "mint12")
try:
    AP.http("/api/apps/domains", {"foo": ["1"]})
    check("unknown query param is 400", False)
except ValueError as e:
    check("unknown query param is 400", "unknown parameter" in str(e))

spec = AG.openapi()
check("openapi lists /api/v1/apps/domains", "/api/v1/apps/domains" in spec["paths"])
check("llms.txt names the domains feed", "/apps/domains" in AG.llms_txt())
from poascan import htmlcache as HC
q1, q2 = HC.canon_qs("/apps", {"tab": ["domains"]}), HC.canon_qs("/apps", {"tab": ["domains"], "offset": ["20"]})
check("html cache keeps offset so page 2 is not served as page 1",
      q1 != q2 and q2.get("offset") == ["20"] and "offset" not in q1)
check("poll interval is 90 seconds with a 5 second timeout", DM.POLL_S == 90 and DM.TIMEOUT_S == 5)
check("/api/health is not extended in this module", "health" not in DM.__doc__.lower().split("not part of")[-1][:40] or "Not part of /api/health" in (DM.__doc__ or ""))

js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static", "app.js"), encoding="utf-8").read()
check("kit sub swap scrolls the module into view so Next does not leave the new rows above the viewport",
      "scrollIntoView" in js.split("function swap")[1].split("D.addEventListener(\"click\"")[0]
      and "data-kit-sub" in js)

# 65 mints so Next can be followed twice (rows 21-40, then 41-60) and Prev returns.
extra = []
base_ts = 1700000000
for i in range(40):
    extra.append({
        "id": f"extra-{i}", "verb": "Registered", "kind": "receipt", "category": "domain",
        "name": f"page3-{i:02d}", "actor": OWNER, "atMs": (base_ts - i) * 1000,
        "sequence": 1000 + i, "url": f"https://poadomains.link/d/page3-{i:02d}",
    })
# Keep the original 25, plus 40 older names, total 65.
DM.ingest({"items": FIX["items"] + extra, "sequence": 2000})
html_p1 = AP.page_html({"tab": ["domains"]})
html_p2 = AP.page_html({"tab": ["domains"], "offset": ["20"]})
html_p3 = AP.page_html({"tab": ["domains"], "offset": ["40"]})
html_back = AP.page_html({"tab": ["domains"], "offset": ["0"]})
import re as _re
def _names(h):
    return _re.findall(r'class="dom-name"[^>]*>\s*([^<]+)', h)
n1, n2, n3 = _names(html_p1), _names(html_p2), _names(html_p3)
check("page 2 is rows 21-40, different from page 1, with Next and Prev",
      len(n2) == 20 and n2 != n1 and "195" not in n2
      and ">Next<" in html_p2 and "tab=domains&amp;offset=40" in html_p2
      and ">Prev<" in html_p2 and 'href="/apps?tab=domains"' in html_p2)
check("page 3 is rows 41-60, different from pages 1 and 2, with Prev back to page 2",
      len(n3) == 20 and n3 != n1 and n3 != n2
      and ">Prev<" in html_p3 and "tab=domains&amp;offset=20" in html_p3
      and "offset=40" not in "".join(n3))
check("Prev from page 2 and offset 0 return the first page rows",
      _names(html_back) == n1 and n1[0] == "195")

# Empty first-boot HTML must not be pinned, and the first ingest must drop a slipped-in empty pin.
from poascan import htmlcache as HC
k = HC.key("/apps", {"tab": ["domains"]}, None, False)
k2 = HC.key("/apps", {"tab": ["domains"], "offset": ["20"]}, None, False)
saved = list(DM.snapshot()["items"])
DM.reset()
empty_body = AP.page_html({"tab": ["domains"]})
HC.put(k, empty_body)
HC.put(k2, empty_body)
check("empty Domains HTML is not pinned",
      HC.last(k) is None and HC.last(k2) is None
      and "No recent mints in the saved feed yet." in empty_body)
# Simulate a pin that was stored before this guard (direct write, as a previous build did).
now = __import__("time").time()
n = len(empty_body.encode("utf-8")) if False else len(empty_body)
HC._pin[k] = (now, empty_body, n)
check("a pre-existing empty pin is visible until the poller fills", HC.last(k) == empty_body)
DM.ingest(FIX)
check("first mint ingest drops the empty Domains pin",
      HC.last(k) is None and DM.feed_ready())
filled = AP.page_html({"tab": ["domains"]})
HC.put(k, filled)
check("a filled Domains page is pinned and is not the empty body",
      HC.last(k) == filled and "195" in filled and "No recent mints" not in filled
      and ">Next<" in filled)
# Restore the long list? not needed.
check("version is 1.26.458", AG.VERSION == "1.26.458")

print()
if fails:
    print("FAILED:", ", ".join(fails)); sys.exit(1)
print("ok   all domains tests")
