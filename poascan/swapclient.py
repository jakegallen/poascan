"""The explorer's only way to swap data: the swap module's public API.

In process today (the module is mounted in this app); set POASCAN_SWAP_API to a remote base such as
https://swap.example.com/api/v1 and the same calls go over HTTP instead (cached 30 s, last good copy kept on failure).
Each function returns exactly what the matching endpoint returns."""
import os, json, time, threading, urllib.request

REMOTE = os.environ.get("POASCAN_SWAP_API", "").rstrip("/")
TTL, TIMEOUT = 30, 6
_cache, _lock = {}, threading.Lock()

def _get(path):
    """GET <REMOTE><path> as JSON, cached TTL seconds; on failure the last good copy (or None)."""
    now = time.time()
    with _lock: hit = _cache.get(path)
    if hit and now - hit[0] < TTL: return hit[1]
    try:
        req = urllib.request.Request(REMOTE + path, headers={"User-Agent": "POAScan/1 (+https://poascan.io/about)", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r: d = json.loads(r.read(5_000_000))
        if isinstance(d, dict): d.pop("meta", None)
        with _lock: _cache[path] = (now, d)
        return d
    except Exception:
        return hit[1] if hit else None

def _local(path):
    from . import swap
    try: return swap.api("/api" + path, {})[0]
    except KeyError: return None

def _call(path): return _get(path) if REMOTE else _local(path)

def price():
    """/api/v1/price: the POA/USD reference from fills only."""
    try: return _call("/price") or dict(usd_per_poa=None, usd_per_1m_poa=None, shown=False, thin=None, sig_figs=None)
    except Exception: return dict(usd_per_poa=None, usd_per_1m_poa=None, shown=False, thin=None, sig_figs=None)
def status(strict=False):
    """/api/v1/swaps/status: availability, open offers and market (market cap, FDV, trades, volume, last trade, best ask).
    The live local book, so open_offers is the real count. An unread database returns {} (or raises Busy when strict=True)."""
    if strict:
        return _call("/swaps/status") or {}
    try: return _call("/swaps/status") or {}
    except Exception: return {}
def trading_status():
    """Pinned clearance body used by HTTP /api/v1/swaps/status and /api/v1/trading/status (1.26.320).

    Same fields as the request path: write_ok, swap_writes_up, chain, last_incident, plus the market
    fields when the pin has them. Explorer code must use this instead of importing hoststatus.
    A remote swap API falls back to /swaps/status."""
    if REMOTE:
        try: return _get("/trading/status") or _get("/swaps/status") or {}
        except Exception: return {}
    from .swap import hoststatus as SS
    try: return SS.serve() or {}
    except Exception: return {}
def offers(status=None):
    """/api/v1/swaps: every offer, newest activity first; status filters one state (open, filled, cancelled, expired, delisted).
    WS44 item 2 (in-process, flag on only): SHARE the one WS41/WS43 enriched build (swap.api.ws44_page_offers) instead of
    starting a competing _cached('/api/swaps') build that would hold _rc_build while enrich stalls under load. Off-flag, or
    remote, or on any failure, the normal path runs and the result is byte-identical."""
    if not REMOTE:
        try:
            from . import swap as _SW   # the swap PACKAGE (poascan.swap.__init__ exports ws44_page_offers); NOT the api() function
            shared = _SW.ws44_page_offers()
            if shared is not None:
                return shared if not status else [r for r in shared if r.get("status") == status]
        except Exception:
            pass
    try: rows = _call("/swaps") or []
    except Exception: rows = []
    return rows if not status else [r for r in rows if r.get("status") == status]
def ws47_filter(rows, version=None):
    """WS47 MF2: the shared durable archive-exclusion predicate (swap.ws47_filter), exposed through the API client so the
    server-rendered /swaps page (swaprefund) reaches it WITHOUT importing the swap package directly (the top-level boundary
    only lets the client/server/db/indexer/faq/views reach the swap module). Identity off-flag or on any error."""
    try:
        from . import swap as _SW
        return _SW.ws47_filter(rows, version)
    except Exception:
        return rows
def ws47_archived_ids(oids):
    """WS48 fix 2: the shared durable ARCHIVED (confirmed v1) offer-id set (swap.ws47_archived_ids), exposed through the
    API client so the server-rendered Escrow refunds card (swaprefund) reaches it WITHOUT importing the swap package
    directly (the top-level boundary only lets the client/server/db/indexer/faq/views reach the swap module). An empty set
    off-flag or on any error, so the refund card stays byte-identical when WS47 is off."""
    try:
        from . import swap as _SW
        return _SW.ws47_archived_ids(oids)
    except Exception:
        return frozenset()
def offer(oid):
    """/api/v1/swaps/<offer_id>: {offer, events} or None."""
    try: return _call("/swaps/" + oid) if oid else None
    except Exception: return None
def intents(oid):
    """/api/swap-v2-intents/<offer_id>: {offer, intents} or None (POASCAN_SWAP_V2 on, open v2 offers only)."""
    from . import swapv2 as _SV2
    if not oid or not _SV2.swap_v2_on(): return None
    try: return _call("/swap-v2-intents/" + oid)
    except Exception: return None
def price_history():
    """/api/v1/swaps/price-history."""
    try: return _call("/swaps/price-history") or []
    except Exception: return []

def book():
    """Open unexpired asks and last fill per pair from the ingested book (1.26.322).
    Expired offers are out. Bids are always empty: the book is ask-only and never estimated."""
    if REMOTE:
        rows = offers("open") or []
        hist = price_history() or []
        asks, last = [], {}
        now = time.time()
        for r in rows:
            exp = r.get("expires_ts")
            if exp is not None and float(exp) <= now: continue
            if not r.get("poa") or not r.get("want"): continue
            a = (r.get("asset") or "").upper(); ch = (r.get("chain") or "").lower()
            asks.append(dict(id=r.get("offer_id"), poa=r["poa"], want=r["want"], asset=a, chain=ch, exp=exp,
                             px=r["want"] / r["poa"] * 1e6, maker=r.get("maker")))
        asks.sort(key=lambda o: o["px"])
        for r in sorted([x for x in hist if x.get("price_per_1m_poa") is not None], key=lambda x: -int(x.get("ts") or 0)):
            k = (r.get("asset") or "").upper() + "|" + (r.get("chain") or "").lower()
            if k not in last: last[k] = r["price_per_1m_poa"]
        return dict(asks=asks, last=last, bids=[])
    from .swap import market as M
    try:
        asks, last = M.book()
        return dict(asks=asks, last=last, bids=[])
    except Exception:
        return dict(asks=[], last={}, bids=[])


def events(**params):
    """/api/v1/swaps/events: swap events (offer, intent, payment_landed, fill, release, cancel, expire) from the swap index, since a cursor (0.7.4).
    Read live, never cached: it is a speed hint for agents, and a stale 30 s copy would defeat it."""
    q = {k: (v if isinstance(v, list) else [v]) for k, v in params.items() if v is not None}
    if REMOTE:
        from urllib.parse import urlencode
        path = "/swaps/events" + ("?" + urlencode({k: v[0] for k, v in q.items()}) if q else "")
        try:
            req = urllib.request.Request(REMOTE + path, headers={"User-Agent": "POAScan/1 (+https://poascan.io/about)", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r: d = json.loads(r.read(5_000_000))
            if isinstance(d, dict): d.pop("meta", None)
            return d
        except Exception: return None
    from .swap import events as _E
    return _E.events(**{k: v[0] for k, v in q.items()})
