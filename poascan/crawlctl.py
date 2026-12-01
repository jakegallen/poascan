"""Crawler control for heavy HTML pages (1.26.451). After a restart, self-declared crawlers walked thousands of /tx and
/address pages that were no longer in the page cache, and each miss was a cold render on the one core. A crawler's
page request that MISSES the page cache now spends a token from two buckets, and over either it gets a cheap 429 with
Retry-After before any slot, render, DB or upstream work. A cached page is always served (it costs nothing).

  per client:  (IP or IPv6 /64, crawler name)  CRAWL_IP_RATE per second, CRAWL_IP_BURST
  per crawler: one bucket per named crawler across all of its IPs (CRAWL_UA_RATE, CRAWL_UA_BURST)

Who counts as a crawler is visits.kind() == "bot" (any non-browser or self-declared bot User-Agent). An empty or
generic User-Agent (curl, python, a fetch library) is limited per client only, never as one shared bucket, so no class
of client is blocked wholesale. Agents fetching a page for a person (ChatGPT-User, Claude-User, Perplexity-User) and
people in a browser are never limited here. The first WARM_COST_S after boot a miss costs CRAWL_WARM_COST tokens, so
crawlers back off while the cache refills. In memory only; addresses are never logged or stored."""
import os, re, threading, time
from . import clientip as CIP
from . import visits as VS
from .agentapi import Limiter

IP_RATE = float(os.environ.get("POASCAN_CRAWL_IP_RATE", "0.2"))
IP_BURST = int(os.environ.get("POASCAN_CRAWL_IP_BURST", "20"))
UA_RATE = float(os.environ.get("POASCAN_CRAWL_UA_RATE", "1"))
UA_BURST = int(os.environ.get("POASCAN_CRAWL_UA_BURST", "60"))
WARM_COST = int(os.environ.get("POASCAN_CRAWL_WARM_COST", "3"))
RETRY_MIN = 30
IP_LIMIT = Limiter(IP_RATE, IP_BURST)
UA_LIMIT = Limiter(UA_RATE, UA_BURST)
# Heavy HTML: the per-entity pages and the tab pages that read whole tables. Not the API (its own limits), not static
# files, robots.txt, the sitemap or the discovery files.
HEAVY_RX = re.compile(r"^/(?:tx/[^/]+|address/[^/]+|epoch/\d+|agents(?:/[a-z]+)?|governance|network|live|chain(?:/txs)?|apps|swaps|search)$")
USER_AGENTS = ("chatgpt-user", "claude-user", "perplexity-user", "mistralai-user", "duckassistbot")   # a fetch on behalf of a person
_NAME_RX = re.compile(r"([A-Za-z][A-Za-z0-9._-]{1,40}?(?:bot|spider|crawler|scraper|fetcher)(?:[A-Za-z0-9._-]*)?)", re.I)
_GENERIC = ("python", "curl", "wget", "httpx", "go-http", "okhttp", "java", "node-fetch", "axios", "libwww", "scrapy", "aiohttp", "requests")
stats = dict(limited_ip=0, limited_ua=0, checked=0)
_lock = threading.Lock()

def name(ua):
    """The crawler name a User-Agent declares (lowercase, 'googlebot', 'gptbot', 'ahrefsbot'), or None for an empty,
    browser-like or generic library UA. Only a declared name gets the shared cross-IP bucket."""
    ua = (ua or "").strip()
    if not ua: return None
    lo = ua.lower()
    for b in VS.BOT_NAMES:
        if b.lower() in lo: return b.lower()
    m = _NAME_RX.search(ua)
    if not m: return None
    n = m.group(1).lower()
    return None if any(n.startswith(g) for g in _GENERIC) else n[:48]

def for_person(ua):
    lo = (ua or "").lower()
    return any(u in lo for u in USER_AGENTS)

def check(path, ua, headers, warming=False):
    """0 when this page miss may go on, else Retry-After seconds. Only for a crawler (visits.kind == 'bot') on a heavy
    HTML route, and only with a proxied client address (local runs are never limited)."""
    if not HEAVY_RX.match(path or ""): return 0
    if VS.kind(path, ua or "") != "bot" or for_person(ua): return 0
    ip = CIP.proxied(headers)
    if not ip: return 0
    with _lock: stats["checked"] += 1
    cost = WARM_COST if warming else 1
    n = name(ua)
    ok, wait = IP_LIMIT.allow((CIP.limiter_key(ip), n or "-"), cost)
    if not ok:
        with _lock: stats["limited_ip"] += 1
        return max(RETRY_MIN, wait)
    if n:
        ok, wait = UA_LIMIT.allow(n, cost)
        if not ok:
            with _lock: stats["limited_ua"] += 1
            return max(RETRY_MIN, wait)
    return 0

def state():
    with _lock: s = dict(stats)
    return dict(s, ip_rate=IP_RATE, ip_burst=IP_BURST, ua_rate=UA_RATE, ua_burst=UA_BURST, warm_cost=WARM_COST)
