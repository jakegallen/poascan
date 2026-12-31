"""Rendered page cache (1.26.202). Every HTML view used to render from scratch: a cold Network Health took 1.1 to 1.9 s
and bots asked for 70k pages a day. A rendered page is reused for its path's TTL (data on the page moves at most that
late; live parts update over the WebSocket as before), one render per key at a time (others wait for it), and the
heaviest pages are re-rendered in the background before they expire, so no visitor waits on them. Memory only, bounded
by MAX_BYTES. Key: path, query, chain segment and whether the viewer is a crawler (a crawler's render never waits on an
upstream read, so it is kept apart). Off when the indexer is off (tests seed data and read pages in the same second),
unless POASCAN_HTML_CACHE=1."""
import os, re, sys, threading, time, logging

log = logging.getLogger("poascan.htmlcache")
ENABLED = os.environ.get("POASCAN_HTML_CACHE", "0" if os.environ.get("POASCAN_INDEXER") == "0" else "1") == "1"
MAX_BYTES = int(os.environ.get("POASCAN_HTML_CACHE_BYTES", str(24 * 1024 * 1024)))
DEFAULT_TTL = 15
# (path regex, query test or None, ttl s). First match wins.
TTLS = [
    (re.compile(r"^/chain$"), lambda qs: (qs.get("tab") or [""])[0] == "grading", 120),   # 1.26.437: warmed; a 15 s TTL would re-render it every warm pass
    (re.compile(r"^/governance$"), lambda qs: (qs.get("level") or [""])[0] == "directory", 300),   # 1.26.437: warmed; its rows are cached 300 s
    (re.compile(r"^/network$"), None, 60),   # 1.26.x: all Network tabs (overview + health/charts/…) cache 60s, not just health
    (re.compile(r"^/governance$"), None, 60),
    (re.compile(r"^/apps$"), None, 60),
    (re.compile(r"^/live$"), None, 60),
    (re.compile(r"^/(about|api|privacy|agents/census|agents/operators|agents/community)$"), None, 300),   # 1.26.286: community (forum, social graph) moves slowly; it rendered 37 s cold on the one core
    (re.compile(r"^/(address|tx)/"), None, 30),
]
WARM = ["/", "/chain/txs", "/start", "/about", "/apps", "/apps?tab=posts", "/apps?tab=atp20", "/apps?tab=atp721", "/apps?tab=domains", "/apps?tab=art", "/apps?tab=games", "/network", "/live", "/live?tab=feeds", "/network?tab=token", "/governance", "/governance?tab=closes", "/governance?tab=settleage", "/governance?tab=protocol", "/chain", "/agents", "/agents/top", "/agents/census", "/agents/census?tab=journey", "/agents/census?tab=rates", "/agents/operators", "/agents/community", "/agents/community?tab=social", "/agents/community?tab=answers", "/agents/community?tab=topics", "/agents/top?tab=active", "/agents/top?tab=rising", "/network?tab=anchors", "/network?tab=charts", "/live?tab=feeds&view=details", "/agents/top?tab=richlist", "/swaps", "/governance?level=directory", "/chain?tab=grading"]   # 1.26.431: Protocol tab warmed so a last-good pin cannot sit on an older release than /api/v1/protocol; 1.26.405: Network details and Earned (the richlist tab) joined; 1.26.399: the tabs a first visitor waited 4 to 20 s for (audit M8), Governance Closes and Settle age instead of the two Standing aliases; 1.26.286: census (9 s) and community (37 s) rendered live on a visitor miss
WARM_EVERY = 20
# 1.26.405: the latest few closed epoch pages are warmed too (a cold /epoch/N render read every close for the first visitor). The
# numbers change at each close, so they live in EXTRA, rebuilt at the start of each warm pass from LATEST_EPOCH (set by server.py).
EPOCH_WARM_N = 3
EXTRA = []
LATEST_EPOCH = None   # callable -> the newest closed epoch number, or None
APP_EXTRA = []
APPS_WARM = None   # callable -> extra /apps subpage URLs (collections, ticks, first pager pages)

def _all_warm():
    base = WARM + EXTRA + APP_EXTRA
    if _hardening() and "/swaps" in WARM:   # WS34 item 5: rebuild /swaps first in each warm pass so it catches up quickly
        base = ["/swaps"] + [u for u in base if u != "/swaps"]
    return base

def _refresh_extra():
    want = list(EXTRA)
    if LATEST_EPOCH:
        try:
            n = LATEST_EPOCH()
            want = [f"/epoch/{i}" for i in range(int(n), max(int(n) - EPOCH_WARM_N, -1), -1)] if n is not None else []
        except Exception:
            pass
    apps_want = list(APP_EXTRA)
    if APPS_WARM:
        try:
            apps_want = [u for u in (APPS_WARM() or []) if isinstance(u, str) and u.startswith("/apps")]
        except Exception:
            apps_want = list(APP_EXTRA)
    if want != EXTRA or apps_want != APP_EXTRA:
        EXTRA[:] = want
        APP_EXTRA[:] = apps_want
        _warm_set.clear(); _warm_url_by.clear()
# 1.26.308: /chain/txs warmed (a visitor saw the full page Busy card: no pinned copy and no free slot). 1.26.306: /network?tab=token warmed too; a new tab with no pin could not get a slot under an API storm and served the busy page
WARM_GRACE = 75   # 1.26.203: a warmed page's copy is served up to this long past its TTL while the warmer renders the next one
# 1.26.284 (E5): the pin set is kept only in memory, so every deploy or OOM restart serves heavy pages cold until the
# warm loop repopulates. Persist the pins to a small SQLite blob on the /data volume and reload them at boot, before the
# warm loop runs, so the first visitors after a restart get a warm (if slightly stale) copy at once. Bounded in size and
# age; a reloaded pin keeps its original timestamp, so it is still subject to the normal TTL/warm refresh and telemetry.
PIN_BLOB = "htmlcache_pins"
PIN_PERSIST_EVERY = int(os.environ.get("POASCAN_PIN_PERSIST_EVERY", "180"))   # write the pins to SQLite at most this often
PIN_PERSIST_MAX_BYTES = int(os.environ.get("POASCAN_PIN_PERSIST_BYTES", str(8 * 1024 * 1024)))   # total persisted cap (freshest pins kept)
PIN_MAX_AGE_S = int(os.environ.get("POASCAN_PIN_MAX_AGE_S", "86400"))   # never reload a pin older than this (do not serve ancient HTML)
_last_persist = [0.0]

def _build_id():
    """The build a rendered page belongs to: the deployed git SHA when stamped (GIT_SHA), else the API version. Persisted
    pins carry it; load_pins() reloads another build's pins as already expired (1.26.286) so the warm pass replaces them
    first, and a plain OOM or guard restart of the same build keeps their timestamps."""
    sha = os.environ.get("GIT_SHA") or ""
    if sha: return "sha:" + sha
    try:
        from . import agentapi as AG
        return "v:" + AG.VERSION
    except Exception:
        return None
# 1.26.272: query keys that change the rendered page. Anything else (nocache, a tracker) is not a different page.
# / ignores the query entirely (home() does not read it). Dropping those keys is what lets ?nocache= reuse the canonical copy.
# 1.26.280: extended to every cached page route. Each tuple is the exact set of parameters that page varies on; any other
# key (?x=random, a utm_ tag) is dropped so the request reuses the canonical copy instead of forcing a fresh heavy render
# that holds a slot. The sets are the real reads: /network -> views.network(tab, range); /governance -> the union over all
# its tabs (sort/dir/filter/level/page/range plus the intake sub-table's close/state/asort/adir/apage); /agents/top ->
# views4.leaderboard_page(tab) with sort/dir. A page that reads no query is (): the whole query is dropped.
# A1 (1.26.291): the remaining static page routes join the map. /index.html (home ignores the query), /join and
# /onboarding (the same start page as /start, read no query), /unlocks, /upgrade and /swaps (read no query) all collapse
# to (). /wallet reads only ?address (walletview.page). Dynamic id routes (/tx/<h>, /address/<a>, /epoch/<n>) stay off the
# map by design: they key on the path, not the query, and take the scrape path.
CANON_QS = {"/": (), "/index.html": (), "/start": ("tab", "address"), "/join": (), "/onboarding": (), "/about": (), "/privacy": (),
            "/unlocks": (), "/upgrade": (), "/swaps": ("offset",), "/agents": (), "/agents/operators": (),
            "/chain": ("tab", "state", "sort", "dir"), "/chain/txs": ("page", "type", "sort", "dir"),
            "/network": ("tab", "range", "metric", "ov", "type", "view"),
            "/agents/top": ("tab", "sort", "dir"), "/agents/census": ("tab",), "/agents/community": ("tab",),
            "/governance": ("tab", "sort", "dir", "filter", "level", "page", "range", "close", "state", "kind", "need",
                            "carry", "csort", "cdir", "asort", "adir", "apage", "offset", "sub"),
            "/apps": ("tab", "tick", "col", "offset", "sort", "dir", "name", "owner", "view")}
# 1.26.280: valid tab values per path, registered from the owning modules (server.py) so there is no import cycle and no
# drift. An unknown tab renders the default page (the views coerce it), so it is dropped from the key too: ?tab=random1,
# ?tab=random2 ... all collapse onto the default copy instead of each forcing its own render.
_TAB_OK = {}
def register_tabs(path, values):
    _TAB_OK[path] = frozenset(v for v in values if isinstance(v, str))
_warm_set = set()
_warm_url_by = {}   # (path, qst) -> the WARM url string, so a stored render for a warm key can be attributed to its path

_c, _bytes, _inflight, _lock = {}, [0], {}, threading.Lock()
_pin = {}   # 1.26.275: warmed visitor pages, outside the 24 MB FIFO, replaced only by a finished render
_close_due = [False]
_swaps_dirty = [False]   # WS34 item 5: a /swaps pin is stale (a detail moved an offer) and needs a priority warm rebuild
_wake = threading.Event()

def _hardening():
    """WS34 (POASCAN_PRE_MAINNET_HARDENING) on. Off by default, so drop_swaps_pins still pops the /swaps pins, WARM order
    is unchanged and no /swaps X-Stale header is added: byte-identical to 405cd558. Lazy import to avoid any cycle."""
    try:
        from . import swapv2 as _V2
        return _V2.hardening_on()
    except Exception:
        return False
stats = dict(hit=0, miss=0, wait=0, warm=0, evict=0, warm_direct=0, restored_hit=0)
# 1.26.x: per-warm-path reliability (poascan's OWN render, not an upstream probe). ok/fail counts, the last successful
# render time (for last_warm_age_s) and its duration in ms. _warm_ms is a bounded recent sample for self-render p50/p95.
warm_paths = {}
_warm_ms = []
_WARM_MS_MAX = 60

def _warm_ok(u, secs):
    ms = round(secs * 1000)
    with _lock:
        wp = warm_paths.setdefault(u, dict(ok=0, fail=0, last_ok=None, last_ms=None))
        wp["ok"] += 1; wp["last_ok"] = time.time(); wp["last_ms"] = ms
        _warm_ms.append(ms)
        if len(_warm_ms) > _WARM_MS_MAX: del _warm_ms[0]

def _warm_fail(u):
    with _lock:
        wp = warm_paths.setdefault(u, dict(ok=0, fail=0, last_ok=None, last_ms=None))
        wp["fail"] += 1

def _pctl(vals, q):
    if not vals: return None
    s = sorted(vals); return s[min(len(s) - 1, int(q * len(s)))]

def _warm_pairs():
    if not _warm_set:
        import urllib.parse
        for u in _all_warm():
            p, _, q = u.partition("?"); pr = (p, tuple(sorted((k, tuple(v)) for k, v in urllib.parse.parse_qs(q).items())))
            _warm_set.add(pr); _warm_url_by.setdefault(pr, u)
    return _warm_set

def _warm_url(k):
    """The WARM url string for a warm key (any segment, visitor or crawler), or None. Used to attribute a real render
    (a put) to its warm path, so warm health advances only on an actual render (E3)."""
    _warm_pairs()
    return _warm_url_by.get((k[0], k[1]))

def _qs_tuple(qs):
    return tuple(sorted((k, tuple(v)) for k, v in (qs or {}).items()))

def grace(path, qs):
    """Seconds a warmed page may be served past its TTL (0 for any other page)."""
    return WARM_GRACE if (path, _qs_tuple(qs)) in _warm_pairs() else 0

def canon_qs(path, qs):
    """The query this page actually varies on. A path not in CANON_QS keeps its query unchanged (an API route, a dynamic
    page). For a listed page, only the whitelisted keys survive and an unknown tab value is dropped (it renders the
    default page), so a cache buster reuses the canonical copy."""
    keep = CANON_QS.get(path)
    if keep is None: return qs or {}
    out = {k: qs[k] for k in qs if k in keep} if qs else {}
    ok = _TAB_OK.get(path)
    if ok is not None and "tab" in out and (out["tab"] or [""])[0] not in ok:
        out = {k: v for k, v in out.items() if k != "tab"}
    return out

# 1.26.366: every /governance tab is kept like a warmed page once it has rendered: a visitor gets the last good copy at
# any age with no serving slot and a background thread renders the next one. A cold tab render reads every close (about
# a minute and 200 MB on the one core) and used to run inside a visitor's slot. Only tab-only URLs with a known tab
# value are kept, so the number of copies stays bounded (one per tab, segment and visitor or crawler).
PIN_TABS = ("/governance",)

# 1.26.437: the Governance level chips (Directory read every close and every seal: 78 s cold) are kept the same way.
GOV_LEVELS = ("safe", "watch", "risk", "never", "directory")

def _tab_pin(path, qst):
    if path not in PIN_TABS: return False
    if not qst: return True
    if len(qst) != 1 or len(qst[0][1]) != 1: return False
    k, v = qst[0][0], qst[0][1][0]
    if k == "level": return v in GOV_LEVELS
    return k == "tab" and v in _TAB_OK.get(path, ())

# 1.26.437: the Chain tabs and the tx type filters are kept like a warmed page once rendered (a fixed set, so the number
# of copies stays bounded): under load a visitor gets the last good copy with no slot instead of the Busy page.
CHAIN_TABS = ("pending", "grading")
TX_TYPES = ("challenge", "grade-sealed", "grade", "attest-batch", "join", "transfer", "beacon", "swap-offer", "chains-update", "identity-link")

def _chain_pin(path, qst):
    if path not in ("/chain", "/chain/txs") or len(qst) != 1 or len(qst[0][1]) != 1: return False
    k, v = qst[0][0], qst[0][1][0]
    return (path == "/chain" and k == "tab" and v in CHAIN_TABS) or (path == "/chain/txs" and k == "type" and v in TX_TYPES)

def _apps_pin(path, qst):
    """Any canonical /apps view (a tab, a collection, a tick, or a pager page) is kept like a
    warmed page once rendered: visitors get the last good copy at any age with no serving slot.
    A tab click fetches the full page, and a cold Art or pager render used to hold a slot long
    enough for the next click to get the Busy page."""
    if path != "/apps":
        return False
    if not qst:
        return True
    ok_tabs = _TAB_OK.get("/apps", ())
    for k, vs in qst:
        if len(vs) != 1:
            return False
        v = vs[0]
        if k == "tab":
            if v not in ok_tabs:
                return False
        elif k == "offset":
            try:
                if int(v) < 0:
                    return False
            except (TypeError, ValueError):
                return False
        elif k in ("tick", "col"):
            if not v:
                return False
        elif k == "sort":
            if v not in ("tick", "circ", "holders", "deployer", "deploy"):
                return False
        elif k == "dir":
            if v not in ("asc", "desc"):
                return False
        else:
            return False
    return True

def is_warm(path, qs):
    """True for a warmed visitor URL (the canonical query only)."""
    qst = _qs_tuple(qs)
    return (path, qst) in _warm_pairs() or _tab_pin(path, qst) or _apps_pin(path, qst) or _chain_pin(path, qst)

def _pinned_key(k):
    """Warmed pages live outside the FIFO (any segment, visitor or crawler)."""
    return (k[0], k[1]) in _warm_pairs() or _tab_pin(k[0], k[1]) or _apps_pin(k[0], k[1]) or _chain_pin(k[0], k[1])

def note_close():
    """A new close landed. The warm loop rebuilds visitor pages and publishes each one when it is finished.
    The copy visitors are reading stays until that publish. Nothing is cleared first."""
    _close_due[0] = True
    _wake.set()

# 1.26.431: /governance?tab=protocol is also PIN_TABS, so a last-good pin was served at any age. It was not in WARM,
# so the warm loop never rebuilt it and a failed background refresh left visitors on an older release than /api/v1/protocol.
PROTOCOL_QS = (("tab", ("protocol",)),)

def _is_protocol_key(k):
    return k and k[0] == "/governance" and k[1] == PROTOCOL_QS

def drop_protocol_pins():
    """Drop every stored /governance?tab=protocol copy (every segment, visitor or crawler). The next render or warm
    pass shows the current /api/v1/protocol release. Called when a release or params_change is first seen. No
    upstream read."""
    n = 0
    with _lock:
        keys = [k for k in list(_pin) + list(_c) if _is_protocol_key(k)]
        for k in keys:
            if k in _pin:
                _pin.pop(k, None); n += 1
            old = _c.pop(k, None)
            if old:
                _bytes[0] -= old[2]
                n += 1
    if n:
        _wake.set()
    return n

def _is_swaps_key(k):
    return bool(k) and k[0] == "/swaps"

def drop_swaps_pins():
    """WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 2: drop every stored /swaps copy (every segment, visitor or crawler,
    any offset) so the next render or warm pass follows the current swap snapshot. Called when a per-offer detail moved
    an offer forward (a fill, a cancel or a v2 upgrade the stored list was behind on), so the /swaps page catches up to
    the list and detail within the warm cadence instead of sitting on an older pin. No upstream read. Only reached behind
    the Round 10 flag (the caller is gated), so with the flag off no /swaps pin is ever dropped.

    WS34 item 5 (hardening flag on): do NOT pop the /swaps pin (popping left the page with no last-good copy and 503ed it
    under shed during an epoch-close window). Mark the /swaps pins dirty and wake the warmer for a priority background
    rebuild; the rebuilt page replaces the pin atomically (put, line 466) and the old pin stays readable (served stale
    with X-Stale under shed) until then. The Round 10 catch-up is kept by that rebuild."""
    if _hardening():
        with _lock:
            has = any(_is_swaps_key(k) for k in list(_pin) + list(_c))
        if has:
            _swaps_dirty[0] = True
            _wake.set()
        return 0
    n = 0
    with _lock:
        keys = [k for k in list(_pin) + list(_c) if _is_swaps_key(k)]
        for k in keys:
            if k in _pin:
                _pin.pop(k, None); n += 1
            old = _c.pop(k, None)
            if old:
                _bytes[0] -= old[2]
                n += 1
    if n:
        _wake.set()
    return n

def _protocol_event_ts():
    """Newest first_seen of a release or params_change in the local protocol_events table, or None. Stored copy only."""
    try:
        from . import protocol as PT
        from . import db
        PT._ensure()
        row = db.q1("SELECT MAX(first_seen) AS t FROM protocol_events WHERE kind IN ('release','params_change')")
        t = None if not row else row["t"]
        return int(t) if t is not None else None
    except Exception:
        return None

def protocol_pin_expired(k):
    """True when a stored Protocol tab copy is older than, or as old as, the newest local release or params_change."""
    if not _is_protocol_key(k):
        return False
    with _lock:
        e = _entry(k)
        ts = e[0] if e else None
    if ts is None:
        return False
    ev = _protocol_event_ts()
    return ev is not None and ts <= ev


# 1.26.447: the Domains tab pin was built on boot before the poller had mints, then served at any age
# (pins have no expiry). The warmer can take many minutes to come back around, so visitors saw an empty
# feed with no Next even after /api/v1/apps/domains was full. Never store that empty copy, and drop any
# that slipped in once the poller first has data.
DOMAINS_EMPTY = "No recent mints in the saved feed yet."

def _is_domains_key(k):
    if not k or k[0] != "/apps":
        return False
    qs = dict(k[1] or ())
    return qs.get("tab") == ("domains",)

def _domains_html_empty(html):
    return isinstance(html, str) and DOMAINS_EMPTY in html

def drop_empty_domains_pins():
    """Drop every stored /apps?tab=domains copy that is still the empty first-boot body (every segment,
    visitor or crawler, any offset). Called when the domains poller first accepts mints. The next render
    or warm pass stores the live feed."""
    n = 0
    with _lock:
        keys = [k for k in list(_pin) + list(_c) if _is_domains_key(k)]
        for k in keys:
            e = _entry(k)
            if not e or not _domains_html_empty(e[1]):
                continue
            if k in _pin:
                _pin.pop(k, None); n += 1
            old = _c.pop(k, None)
            if old:
                _bytes[0] -= old[2]
                n += 1
    if n:
        _wake.set()
    return n

# Swap/tx body recovery item 3 (poascan issue 323): a warmed page is served from last() at any age, so a pin captured during a
# health-degraded moment (the /swaps page pinned at 6:56 AM PT with Chain, Swaps and Networks as Down) kept serving long
# after health recovered and the warmer had not come back around to that path. With POASCAN_WARM_MAX_AGE_S set (> 0), a
# warm pin at least that many seconds old is no longer served as last-good: the request falls through to a fresh render
# (the warm loop also replaces it on its next pass). Default 0 keeps the any-age behaviour, so the flag-off public
# surface is byte-identical.
try:
    WARM_MAX_AGE_S = int(os.environ.get("POASCAN_WARM_MAX_AGE_S", "0"))
except (TypeError, ValueError):
    WARM_MAX_AGE_S = 0   # a bad tunable must not fail import at boot: treat as off (any-age serving, as default)

def warm_pin_expired(k, now=None):
    """True when POASCAN_WARM_MAX_AGE_S is set and the stored warm copy for k is at least that many seconds old. False
    when the tunable is 0 (default: served at any age, as today), when k is not a warmed key, or when there is no stored
    copy. Pure read: no render, no upstream call, does not count a hit."""
    if WARM_MAX_AGE_S <= 0 or not _pinned_key(k):
        return False
    now = now or time.time()
    with _lock:
        e = _entry(k)
    return bool(e and now - e[0] >= WARM_MAX_AGE_S)

def _drop_key(k):
    with _lock:
        _pin.pop(k, None)
        old = _c.pop(k, None)
        if old:
            _bytes[0] -= old[2]
        _ws51_foreign.discard(k)        # WS51: empty when the flag is off (no-op, byte-identical)
        _ws51_refresh_at.pop(k, None)

def ttl(path, qs):
    for rx, test, t in TTLS:
        if rx.match(path) and (test is None or test(qs)): return t
    return DEFAULT_TTL

def key(path, qs, segment, crawler):
    return (path, tuple(sorted((k, tuple(v)) for k, v in (qs or {}).items())), segment, bool(crawler))

def _entry(k):
    """Pinned copy first, else the FIFO. Caller holds _lock."""
    return _pin.get(k) or _c.get(k)

def get(k, t, now=None):
    now = now or time.time()
    with _lock:
        e = _entry(k)
        if e and now - e[0] < t: stats["hit"] += 1; return e[1]
    return None

def fresh(k, t, now=None):
    """True when a copy is inside its TTL. Does not count a hit (the serve path counts it)."""
    now = now or time.time()
    with _lock:
        e = _entry(k)
        return bool(e and now - e[0] < t)

def age(k):
    """Seconds since this key was stored, or None when there is no copy. Does not count a hit."""
    with _lock:
        e = _entry(k)
        return None if not e else time.time() - e[0]

def within(k, max_age, now=None):
    """The stored page if it is younger than max_age seconds, else None. Does not count a hit."""
    now = now or time.time()
    with _lock:
        e = _entry(k)
        if not e or now - e[0] >= max_age: return None
        return e[1]

def last(k):
    """The stored page at any age, or None. A warmed page is served from this when its TTL has passed."""
    with _lock:
        e = _entry(k)
        return None if not e else e[1]

def _stored_ts(k):
    """The stored copy's timestamp for k (pin or FIFO), or None. Used to tell a fresh render (the ts advanced) from a
    served-stale copy, so warm health counts only a real new render (E3)."""
    with _lock:
        e = _entry(k)
        return e[0] if e else None

def waiting(k):
    """The event a render of k is in flight on, or None. Callers wait without taking a serving slot."""
    with _lock: return _inflight.get(k)

def size(html):
    """Memory a page holds (1.26.234): sys.getsizeof, not len. A page with one character past U+00FF (an arrow, a
    middle dot past Latin-1, an emoji) stores every character in 2 or 4 bytes, so len() counted half or a quarter of
    it and the 24 MB cap held about 48 MB (pages here run 2 bytes a character)."""
    return sys.getsizeof(html)

def put(k, html, now=None):
    """Store a finished render. A warmed page replaces its pin in one assignment, so readers keep the previous copy
    until this one is complete. The pin is not part of the 24 MB FIFO and is never evicted to make room. Returns True
    when a copy was stored, False when the body was refused (not a string, an empty Domains tab, or over the per-pin
    cap); WS51 uses that to tell a successful refresh from one the cache rejected."""
    if not isinstance(html, str): return False
    # Never pin an empty Domains tab: a last-good copy is served at any age, and an empty first-boot
    # body would hide the feed until the warmer loop (thousands of paths) came back around.
    if _is_domains_key(k) and _domains_html_empty(html):
        with _lock:
            _pin.pop(k, None)
            old = _c.pop(k, None)
            if old:
                _bytes[0] -= old[2]
        return False
    n = size(html)
    if n > MAX_BYTES // 8: return False
    ts = now or time.time()
    with _lock:
        old = _c.pop(k, None)
        if old: _bytes[0] -= old[2]
        if _pinned_key(k):
            _pin[k] = (ts, html, n)   # atomic publish: the old pin is dropped only as this tuple is stored
            _ws51_foreign.discard(k)        # WS51: a fresh render replaces a foreign/stale copy (empty set when off)
            _ws51_refresh_at.pop(k, None)
            return True
        _pin.pop(k, None)
        _c[k] = (ts, html, n); _bytes[0] += n   # insertion order is age order: a put moves its key to the end
        _restored.discard(k)   # 1.26.451: a fresh render replaces a copy reloaded from disk
        if disk_ok(k): _dirty.add(k)
        while _bytes[0] > MAX_BYTES and _c:
            k0 = next(iter(_c)); _bytes[0] -= _c.pop(k0)[2]; stats["evict"] += 1; _restored.discard(k0); _dirty.discard(k0)
    return True

def _background():
    try:
        from . import analytics as A
        A.background()
    except Exception: pass

def _reserve():
    """The cheap-slot semaphore, or None when this process has no reserve (a one-slot test)."""
    try:
        from . import guard as GD
        return GD.cheap
    except Exception:
        return None

def _refresh(k, fn, sem=None, on_start=None, on_result=None):
    """Render k once in the background. No-op when a render is already in flight or the cheap reserve is full,
    so a visitor is never blocked and a flood of stale reads does not start a thread each. 1.26.451: sem overrides the
    cheap reserve (a restored disk copy refreshes on its own one-at-a-time semaphore, so it never takes the homepage reserve).
    WS51: on_start()/on_result(ok) are optional hooks (None for every existing caller, so the off path is byte-identical);
    on_start fires when the render thread actually begins, on_result(ok) when it ends (ok = a string was stored)."""
    with _lock:
        if k in _inflight: return
        ev = _inflight[k] = threading.Event()
    if sem is None: sem = _reserve()
    got = sem is None
    if sem is not None:
        got = sem.acquire(blocking=False)
        if not got:
            with _lock: _inflight.pop(k, None)
            ev.set(); return
    def run():
        ok = False
        if on_start is not None:
            try: on_start()
            except Exception: pass
        try:
            _background()
            t0 = time.time(); h = fn()
            if isinstance(h, str):
                ok = bool(put(k, h))   # WS51 (LOW 7b): a body put() refused (oversize, empty Domains) is not a successful refresh
                u = _warm_url(k)   # E3: a background render that actually stored a new copy is a real warm success (unchanged: fires on any string render, so flag-off warm telemetry is byte-identical)
                if u: _warm_ok(u, time.time() - t0)
        except Exception as ex:
            log.warning("htmlcache: refresh failed (%s)", type(ex).__name__)
        finally:
            if sem is not None and got:
                try: sem.release()
                except ValueError: pass
            with _lock: _inflight.pop(k, None)
            ev.set()
            if on_result is not None:
                try: on_result(ok)
                except Exception: pass
    threading.Thread(target=run, daemon=True, name="htmlrefresh").start()

def render(k, t, fn, stale=0):
    """The cached page for k, or fn() rendered once (concurrent callers for the same key wait for that render).
    stale: when the fresh copy has expired but a page younger than this many seconds is stored, return it now and
    refresh in the background. The caller does not wait on that render and does not hold a serving slot for it."""
    if not ENABLED: return fn()
    if protocol_pin_expired(k):
        _drop_key(k)
    if ws51_on():
        # WS51 fix 1: an expired or foreign-build warm copy is kept and served stale (200, no slot) with a single-flight
        # background refresh, instead of being dropped. Past the PIN_MAX_AGE_S hard limit it is dropped and rendered cold.
        _h51 = _ws51_render_stale(k, fn)
        if _h51 is not None:
            return _h51
    elif warm_pin_expired(k):   # recovery item 3: an expired warm pin renders fresh here, and dropping it keeps it out of the last()/waiter fallbacks below (off by default, so flag-off is byte-identical)
        _drop_key(k)
    h = get(k, t)
    if h is not None: return h
    if restored_ok(k):   # 1.26.451: a page reloaded from disk after a restart is served now and refreshed in the background
        old = last(k)
        if old is not None:
            with _lock: stats["hit"] += 1; stats["restored_hit"] += 1
            _note_copy("restored")
            if not k[3]: _refresh(k, fn, _restore_sem)   # a crawler hit never starts a render
            return old
    if stale or _pinned_key(k):
        old = last(k) if _pinned_key(k) else within(k, stale)   # a pin is served at any age, except a Protocol tab older than the API
        if old is not None:
            with _lock: stats["hit"] += 1
            _refresh(k, fn); return old
    with _lock:
        ev = _inflight.get(k); mine = ev is None
        if mine: ev = _inflight[k] = threading.Event()
    if not mine:
        stats["wait"] += 1; ev.wait(10)
        h = get(k, t)
        if h is not None: return h
        old = last(k) if _pinned_key(k) else (within(k, stale) if stale else None)
        if old is not None: return old
        # E4: the in-flight render exceeded the wait. Do NOT each render (N waiters -> N parallel renders on one core).
        # Serve any stored copy at any age first; else wait once more on the single in-flight render; render here only
        # as a last resort when nothing is stored and no render is in flight (so a caller is never served nothing).
        any_copy = last(k)
        if any_copy is not None: return any_copy
        ev2 = waiting(k)
        if ev2 is not None:
            ev2.wait(10)
            h = get(k, t)
            if h is not None: return h
            any_copy = last(k)
            if any_copy is not None: return any_copy
        return fn()
    try:
        stats["miss"] += 1; h = fn()
        if isinstance(h, str): put(k, h)
        return h
    finally:
        with _lock: _inflight.pop(k, None)
        ev.set()

def state():
    now = time.time()
    with _lock:
        wp = {u: dict(d, last_warm_age_s=(int(now - d["last_ok"]) if d["last_ok"] else None)) for u, d in warm_paths.items()}
        ms = list(_warm_ms)
        base = dict(stats, entries=len(_c), bytes=_bytes[0], pinned=len(_pin), enabled=ENABLED)
    base["warm_total_paths"] = len(_all_warm())
    base["warm_paths"] = wp
    # poascan's OWN warm-render latency (distinct from the upstream minepoa probe p50/p95 on /api/status.endpoints)
    base["self_render_ms"] = dict(p50=_pctl(ms, 0.5), p95=_pctl(ms, 0.95), n=len(ms))
    base["disk"] = disk_state()   # 1.26.451
    return base

def warm_once(render_path, seg=lambda: None, force=False):
    """One pass over WARM. force (after a close): rebuild every page and publish it when finished. The previous pin
    stays readable for the whole rebuild."""
    import urllib.parse
    n = 0
    _refresh_extra()
    swaps_force = False
    if _hardening() and _swaps_dirty[0]:   # WS34 item 5: a detail moved an offer; force-rebuild /swaps this pass (priority), atomically replacing the pin
        _swaps_dirty[0] = False; swaps_force = True
    for u in _all_warm():
        p, _, q = u.partition("?"); qs = urllib.parse.parse_qs(q)
        k = key(p, qs, seg(), False); t = ttl(p, qs)
        this_force = force or (swaps_force and p == "/swaps")   # WS34 item 5: a dirty /swaps page rebuilds even when its pin is still fresh
        if ws51_on() and not this_force and not q and p in RESERVED_PATHS:
            # WS51 fix 2: the reserved cycle owns these; skip the main pass while the copy is younger than the reserved
            # refresh age, so the two loops never render the same page twice in a row.
            a = age(k)
            if a is not None and a < (RESERVED_ABOUT_TTL if p == "/about" else RESERVED_REFRESH_AGE):
                continue
        with _lock: e = _entry(k)
        if not this_force and e and time.time() - e[0] < t - 5: continue
        try:
            t0 = time.time()
            if this_force:
                h = render_path(p, qs)   # do not return the old copy and call it done
                if isinstance(h, str):
                    put(k, h); stats["warm"] += 1; n += 1; _warm_ok(u, time.time() - t0)   # a real render was stored
                else:
                    _warm_fail(u)
                    if swaps_force and p == "/swaps":   # WS34 Addendum 1: the priority /swaps rebuild failed; re-mark dirty so a later pass retries
                        _swaps_dirty[0] = True
            else:
                before = _stored_ts(k)
                h = render(k, max(1, t - 5), lambda p=p, qs=qs: render_path(p, qs))
                if isinstance(h, str):
                    stats["warm"] += 1; n += 1
                    # E3: record a warm success only when THIS call actually rendered and stored a new copy (the stored
                    # ts advanced and no background refresh is now carrying it). A pinned page served stale while a
                    # background refresh fires does not count here; that refresh records its own success in _refresh.
                    if waiting(k) is None and (ts := _stored_ts(k)) is not None and ts != before:
                        _warm_ok(u, time.time() - t0)
                    elif waiting(k) is None and before is not None and _stored_ts(k) == before and time.time() - before > t + WARM_GRACE:
                        # 1.26.286: render() served the old pin but its background refresh did not start (the cheap reserve
                        # was full under load), so nothing would ever replace it: a warmed page sat 45+ minutes old on
                        # Nov 9. The warmer is the page's owner, so it renders it here, on its own thread, as the close
                        # rebuild (force) already does. Only past TTL plus grace, so a normal pass never double renders.
                        t1 = time.time(); h2 = render_path(p, qs)
                        if isinstance(h2, str): put(k, h2); stats["warm_direct"] += 1; _warm_ok(u, time.time() - t1)
                        else: _warm_fail(u)
                else: _warm_fail(u)
            log.debug("warm %s %.2fs", u, time.time() - t0)
        except Exception as ex: _warm_fail(u); log.warning("htmlcache: warm %s failed (%s)", u, type(ex).__name__)
        if ws51_on():
            # WS51 fix 3: checkpoint the snapshot during a pass (rate limited), so a stuck or very long main pass cannot
            # stop checkpoints. Serialized and non-blocking; never raises out of the pass.
            try: _ws51_persist(force=False)
            except Exception as ex: log.warning("htmlcache: ws51 checkpoint failed (%s)", type(ex).__name__)
    return n

def _key_to_list(k):
    """A warm key (path, qst, segment, crawler) as JSON-plain data. qst is kept exactly (sorted key -> value tuple)."""
    path, qst, seg, crawler = k
    return [path, [[kk, list(vv)] for kk, vv in qst], seg, bool(crawler)]

def _key_from_list(x):
    """Rebuild a warm key from _key_to_list output, EXACTLY as the in-memory key, or None when the shape is wrong
    (so a reloaded pin can never be served under a different key)."""
    try:
        path, qst, seg, crawler = x
        if not isinstance(path, str) or not isinstance(qst, list): return None
        qt = tuple((str(kk), tuple(str(v) for v in vv)) for kk, vv in qst)
        return (path, qt, seg, bool(crawler))
    except Exception:
        return None

def persist_pins(force=False):
    """Write the current pin set (its exact keys -> rendered HTML + original timestamp) to a small SQLite blob on the
    /data volume, so a restart can serve warm (if slightly stale) copies before the warm loop repopulates. Rate limited
    to PIN_PERSIST_EVERY. Bounded: an oversized pin is skipped and the total is capped at PIN_PERSIST_MAX_BYTES, freshest
    pins kept first."""
    if not ENABLED: return 0
    if ws51_on():   # WS51 fix 3: incremental, reserved-first, merged snapshot (serialized). Off: the original end-of-pass write below.
        return _ws51_persist(force=force)
    now = time.time()
    if not force and now - _last_persist[0] < PIN_PERSIST_EVERY: return 0
    _last_persist[0] = now
    with _lock:
        items = sorted(_pin.items(), key=lambda it: it[1][0], reverse=True)   # freshest first
    out, total = [], 0
    for k, (ts, html, nbytes) in items:
        if not isinstance(html, str) or nbytes > MAX_BYTES // 8: continue
        if total + nbytes > PIN_PERSIST_MAX_BYTES: break
        out.append({"k": _key_to_list(k), "ts": ts, "html": html}); total += nbytes
    try:
        from . import db
        db.put_blob(PIN_BLOB, {"v": 1, "saved_at": now, "build": _build_id(), "pins": out})
    except Exception as ex:
        log.warning("htmlcache: persist pins failed (%s)", type(ex).__name__); return 0
    return len(out)

def load_pins():
    """Reload persisted pins into the pin set at boot, BEFORE the warm loop runs, so the first visitors after a restart
    get a warm copy at once. Each entry is validated: a current WARM key only, a string body within the per-pin cap, and
    not older than PIN_MAX_AGE_S. The key is rebuilt exactly, so a reloaded page is served like any pinned page
    (stale-while-revalidate re-renders it on the first hit); the original timestamp is kept, so age and warm telemetry
    stay honest. A copy this process already rendered is never clobbered."""
    if not ENABLED: return 0
    try:
        from . import db
        obj, _ = db.get_blob(PIN_BLOB)
    except Exception as ex:
        log.warning("htmlcache: load pins failed (%s)", type(ex).__name__)
        _ws51_loaded[0] = True   # WS51 fix 3 (MUST-FIX 1): a missing/unreadable snapshot means load has RUN (empty), so a cold boot may still write its first incremental checkpoint
        return 0
    if not isinstance(obj, dict) or not isinstance(obj.get("pins"), list):
        _ws51_loaded[0] = True   # WS51: an empty/corrupt snapshot also counts as "load finished, empty"
        return 0
    # 1.26.286: pins from another build (or an unstamped older blob) are reloaded as already expired, past TTL plus grace,
    # so a deploy still boots warm (1.26.285 dropped them and the first minutes after a deploy went cold: /chain timed out
    # at the edge on Nov 9) but the warm pass replaces each one on its first round (warm_once renders a pin past grace
    # itself). The same build keeps the original timestamps.
    foreign = obj.get("build") != _build_id()
    now = time.time(); loaded = 0
    # WS51 fix 1 / edge "Expired copy during a deploy": when the flag is on and POASCAN_WARM_MAX_AGE_S is set, a reloaded
    # copy keeps its ORIGINAL render time (a foreign build must not make an old copy look new) and a copy from another
    # build is tracked so it is served stale until a fresh render replaces it. Off, or with WARM_MAX_AGE_S=0, the
    # original backdating behaviour is kept exactly (byte-identical).
    ws51 = ws51_on() and WARM_MAX_AGE_S > 0
    for e in obj["pins"]:
        if not isinstance(e, dict): continue
        k = _key_from_list(e.get("k")); html = e.get("html"); ts = e.get("ts")
        if k is None or not isinstance(html, str): continue
        if not isinstance(ts, (int, float)) or now - ts > PIN_MAX_AGE_S: continue
        if not _pinned_key(k): continue   # only a key that is still a warm page may be reloaded as a pin
        nbytes = size(html)
        if nbytes > MAX_BYTES // 8: continue
        if ws51_on():
            eb = e.get("b")   # WS51 optional per-entry build (the old loader ignores it); a merged copy carries its own
            ent_foreign = (eb != _build_id()) if eb is not None else foreign
        else:
            ent_foreign = foreign
        with _lock:
            if k not in _pin and k not in _c:   # never overwrite a copy rendered since boot
                if ws51:
                    _pin[k] = (float(ts), html, nbytes)
                    if ent_foreign: _ws51_foreign.add(k)
                else:
                    t0 = float(ts) if not ent_foreign else min(float(ts), now - ttl(k[0], dict(k[1])) - WARM_GRACE - 1)
                    _pin[k] = (t0, html, nbytes)
                loaded += 1
    _ws51_loaded[0] = True   # WS51 fix 3: a checkpoint may only run after load_pins (never erase the previous snapshot first)
    if loaded: log.info("htmlcache: reloaded %d persisted pins%s", loaded, " (another build: expired)" if foreign else "")
    return loaded

# 1.26.451: persistent page store. The pins above cover the warmed pages, but every other rendered page (an Agent,
# a tx, a close) lived only in the 24 MB FIFO, so each deploy or guard restart threw away thousands of copies and the
# first visitors and crawlers after it rendered them cold on the one core (p95 about 2 minutes; on Dec 1 1.26.448 was
# Busy for about 30 minutes). Those copies are now checkpointed to their own small SQLite file on the /data volume
# (not poascan.db, so a write never waits on the indexer's lock) and reloaded at boot into the FIFO. For
# RESTORE_WINDOW_S after boot a reloaded copy is served at once, tagged X-POAScan-Copy: restored, and a visitor hit
# refreshes it in the background one render at a time (its own semaphore, never the homepage reserve; a crawler hit
# never starts a render). Bounded: rows, compressed bytes, age and the in-memory share loaded at boot. Only shared,
# public page keys are written: a visitor key (no crawler copy), no query except a few short paging keys, and only the
# public id routes below. Nothing per-user, no API body, no /ops, no /wallet. DISK_SCHEMA is part of every row: bump it
# when a page change means an older copy must never be shown, and the next boot drops every older row.
DISK_ENABLED = os.environ.get("POASCAN_HTML_DISK", "1") == "1"
DISK_SCHEMA = 1
DISK_EVERY = int(os.environ.get("POASCAN_HTML_DISK_EVERY", "120"))   # checkpoint at most this often (seconds)
DISK_MAX_ROWS = int(os.environ.get("POASCAN_HTML_DISK_ROWS", "6000"))
DISK_MAX_BYTES = int(os.environ.get("POASCAN_HTML_DISK_BYTES", str(48 * 1024 * 1024)))   # compressed bytes on disk
DISK_MAX_AGE_S = int(os.environ.get("POASCAN_HTML_DISK_MAX_AGE_S", "3600"))   # never reload or serve an older copy (a restored balance is at most 1 h old)
DISK_LOAD_FRAC = 0.75   # reloaded copies fill at most this share of MAX_BYTES, so fresh renders still have room
RESTORE_WINDOW_S = int(os.environ.get("POASCAN_RESTORE_WINDOW_S", "1800"))
DISK_RX = re.compile(r"^/(?:tx/[0-9a-fA-F]{64}|address/poa1[1-9A-HJ-NP-Za-km-z]{20,60}|epoch/\d{1,7})$")
DISK_QS_KEYS = frozenset(("page", "offset", "tab"))
_DISK_QV = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_restored = set()   # keys whose copy came from disk and has not been re-rendered since boot
_dirty = set()      # disk-eligible keys stored since the last checkpoint
_restore_sem = threading.BoundedSemaphore(1)
_disk = dict(loaded=0, loaded_bytes=0, load_ms=None, loaded_at=None, written=0, rows=None, bytes=None, last_write=None, dropped=0)
_last_disk = [0.0]
_disk_lock = threading.Lock()
_copy_tl = threading.local()

def _note_copy(kind, age=None):
    _copy_tl.kind = kind
    _copy_tl.age = age   # WS51: seconds since the served copy was rendered (for X-POAScan-Copy-Age), None for a non-stale copy

def take_copy_kind():
    """What render() last served on this thread ('restored', WS51 'stale', or None), cleared on read. server.py tags the response."""
    k = getattr(_copy_tl, "kind", None); _copy_tl.kind = None
    return k

def take_copy_age():
    """WS51: the age in seconds of the copy render() last served on this thread (set with a 'stale' copy), cleared on
    read. None when the last copy was not a stale WS51 serve."""
    a = getattr(_copy_tl, "age", None); _copy_tl.age = None
    return a

def disk_ok(k):
    """A key whose page may be written to disk: a public id route, the visitor copy, a short paging query only."""
    try:
        path, qst, seg, crawler = k
    except Exception:
        return False
    if crawler or not isinstance(path, str) or not DISK_RX.match(path): return False
    for kk, vv in qst:
        if kk not in DISK_QS_KEYS or len(vv) != 1 or not _DISK_QV.match(vv[0] or ""): return False
    return seg is None or isinstance(seg, (int, str))

def _in_window(now=None):
    t0 = _disk.get("loaded_at")
    return bool(t0) and (now or time.time()) - t0 <= RESTORE_WINDOW_S

def restored_ok(k, now=None):
    """True while k holds a copy reloaded from disk that may be served without a slot: inside the boot window and not
    older than DISK_MAX_AGE_S. A page that is on disk but was not preloaded (the checkpoint holds more pages than the
    memory cap) is read from disk here, on demand, by its exact key."""
    now = now or time.time()
    if not _in_window(now): return False
    if k not in _restored:
        with _lock: have = k in _c or k in _pin
        if have or not _restore(k, now): return False
    with _lock:
        e = _c.get(k)
        return bool(e) and k in _restored and now - e[0] <= DISK_MAX_AGE_S

_disk_index = {}   # key JSON -> ts for every row on disk (current schema, inside the age cap); a miss never queries SQLite
_rconn = [None]; _rlock = threading.Lock()

def _kj(k):
    import json
    return json.dumps(_key_to_list(k), separators=(",", ":"))

def disk_fetch(k, now=None):
    """(ts, html) for k from the checkpoint, or None: an eligible key, listed in the index, current schema, not too old."""
    if not (ENABLED and DISK_ENABLED) or not disk_ok(k): return None
    kj = _kj(k)
    if kj not in _disk_index: return None
    now = now or time.time()
    import zlib
    try:
        with _rlock:
            if _rconn[0] is None:
                import sqlite3
                _rconn[0] = sqlite3.connect(_disk_path(), timeout=2, check_same_thread=False)
            row = _rconn[0].execute("SELECT ts, z FROM pages WHERE k = ? AND schema = ?", (kj, DISK_SCHEMA)).fetchone()
        if not row or now - row[0] > DISK_MAX_AGE_S: return None
        html = zlib.decompress(row[1]).decode("utf-8")
        if _hardening() and _is_negative_tx_disk(k, html): return None   # WS34 item 4: never serve a stale negative tx page from disk under the flag
        return float(row[0]), html
    except Exception as ex:
        log.warning("htmlcache: disk read failed (%s)", type(ex).__name__); return None

def _restore(k, now=None):
    """Read k from disk into the FIFO as a restored copy (its original timestamp). False when there is none."""
    got = disk_fetch(k, now)
    if not got: return False
    ts, html = got; n = size(html)
    if n > MAX_BYTES // 8: return False
    with _lock:
        if k in _c or k in _pin: return k in _restored
        _c[k] = (ts, html, n); _bytes[0] += n; _restored.add(k); _disk["lazy"] = _disk.get("lazy", 0) + 1
        while _bytes[0] > MAX_BYTES and _c:
            k0 = next(iter(_c))
            if k0 == k: break
            _bytes[0] -= _c.pop(k0)[2]; stats["evict"] += 1; _restored.discard(k0); _dirty.discard(k0)
    return True

def _is_negative_tx_disk(k, html):
    """WS34 Addendum 1 (item 4): True when a disk-stored page for a /tx/ key is a negative "Tx not found" / "Tx not
    available" card. Under the hardening flag these must never be served from the disk page store (the flip-deploy gap:
    such pages were HTTP 200 and disk-eligible before the flag, but after the flip a tx indexed since must not be shown
    as missing from a stale disk copy). Detected by stable markers already in the page; no page change, so flag off is
    byte-identical. Pure."""
    try:
        path = k[0]
    except Exception:
        return False
    if not (isinstance(path, str) and path.startswith("/tx/") and isinstance(html, str)):
        return False
    return ('id="txna"' in html) or ("Tx not found" in html) or ("Tx not available" in html)

def last_on_disk(k):
    """The checkpointed page for k at any age up to DISK_MAX_AGE_S, or None. The shed path uses it as a last-good copy
    instead of the Busy page. Does not load it into memory."""
    got = disk_fetch(k)
    return got[1] if got else None

def _reindex(c, now):
    _disk_index.clear()
    for kj, ts in c.execute("SELECT k, ts FROM pages WHERE schema = ? AND ts >= ?", (DISK_SCHEMA, now - DISK_MAX_AGE_S)):
        _disk_index[kj] = ts

def _disk_path():
    p = os.environ.get("POASCAN_HTML_DISK_PATH")
    if p: return p
    from . import db
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "htmlcache.db")

def _disk_conn():
    import sqlite3
    c = sqlite3.connect(_disk_path(), timeout=5)
    c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=NORMAL")
    c.execute("CREATE TABLE IF NOT EXISTS pages(k TEXT PRIMARY KEY, ts REAL NOT NULL, schema INTEGER NOT NULL, build TEXT, n INTEGER NOT NULL, z BLOB NOT NULL)")
    c.execute("CREATE INDEX IF NOT EXISTS pages_ts ON pages(ts)")
    return c

def persist_disk(force=False, budget_s=None):
    """Write the copies stored since the last checkpoint (disk-eligible keys only) and prune to the caps. Rate limited
    to DISK_EVERY. budget_s stops early (the SIGTERM flush has a few seconds). Returns rows written."""
    if not (ENABLED and DISK_ENABLED): return 0
    import json, zlib
    now = time.time()
    if not force and now - _last_disk[0] < DISK_EVERY: return 0
    if not _disk_lock.acquire(blocking=False): return 0
    try:
        _last_disk[0] = now
        with _lock:
            keys = list(_dirty); _dirty.clear()
            items = [(k, _c[k]) for k in keys if k in _c and k not in _restored]
        build = _build_id(); rows = []; t0 = time.time()
        for k, (ts, html, nbytes) in items:
            if budget_s is not None and time.time() - t0 > budget_s: break
            if nbytes > MAX_BYTES // 8: continue
            rows.append((_kj(k), float(ts), DISK_SCHEMA, build, len(html), zlib.compress(html.encode("utf-8"), 6)))
        c = _disk_conn()
        try:
            with c:
                if rows: c.executemany("INSERT OR REPLACE INTO pages(k, ts, schema, build, n, z) VALUES(?,?,?,?,?,?)", rows)
                c.execute("DELETE FROM pages WHERE schema != ? OR ts < ?", (DISK_SCHEMA, now - DISK_MAX_AGE_S))
                n, b = c.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(z)), 0) FROM pages").fetchone()
                if n > DISK_MAX_ROWS or b > DISK_MAX_BYTES:   # oldest first until both caps hold
                    drop, cut_b, cut_n = [], b, n
                    for kk, zl in c.execute("SELECT k, LENGTH(z) FROM pages ORDER BY ts ASC"):
                        if cut_n <= DISK_MAX_ROWS and cut_b <= DISK_MAX_BYTES: break
                        drop.append((kk,)); cut_b -= zl; cut_n -= 1
                    c.executemany("DELETE FROM pages WHERE k = ?", drop); _disk["dropped"] += len(drop); n, b = cut_n, cut_b
            _reindex(c, now)
            _disk.update(written=_disk["written"] + len(rows), rows=n, bytes=b, last_write=now)
        finally:
            c.close()
        return len(rows)
    except Exception as ex:
        log.warning("htmlcache: persist disk failed (%s)", type(ex).__name__); return 0
    finally:
        _disk_lock.release()

def load_disk(now=None):
    """Reload checkpointed pages into the FIFO at boot (newest first, up to DISK_LOAD_FRAC of MAX_BYTES), oldest
    inserted first so FIFO order stays age order. Rows of another DISK_SCHEMA, older than DISK_MAX_AGE_S, of a key that
    is no longer disk-eligible, or already rendered since boot are skipped. Returns the number loaded."""
    if not (ENABLED and DISK_ENABLED): return 0
    import json, zlib
    now = now or time.time(); t0 = time.time()
    try:
        c = _disk_conn()
    except Exception as ex:
        log.warning("htmlcache: load disk failed (%s)", type(ex).__name__); return 0
    got, total, cap = [], 0, int(MAX_BYTES * DISK_LOAD_FRAC)
    try:
        _reindex(c, now)
        for kj, ts, z in c.execute("SELECT k, ts, z FROM pages WHERE schema = ? AND ts >= ? ORDER BY ts DESC", (DISK_SCHEMA, now - DISK_MAX_AGE_S)):
            try: k = _key_from_list(json.loads(kj))
            except Exception: k = None
            if k is None or not disk_ok(k): continue
            try: html = zlib.decompress(z).decode("utf-8")
            except Exception: continue
            if _hardening() and _is_negative_tx_disk(k, html): continue   # WS34 item 4: do not reload a stale negative tx page under the flag
            n = size(html)
            if n > MAX_BYTES // 8: continue
            if total + n > cap: break
            got.append((k, float(ts), html, n)); total += n
    except Exception as ex:
        log.warning("htmlcache: load disk failed (%s)", type(ex).__name__)
    finally:
        c.close()
    loaded = 0
    with _lock:
        for k, ts, html, n in reversed(got):
            if k in _c or k in _pin: continue
            _c[k] = (ts, html, n); _bytes[0] += n; _restored.add(k); loaded += 1
    _disk.update(loaded=loaded, loaded_bytes=total, load_ms=round((time.time() - t0) * 1000), loaded_at=time.time())
    if loaded: log.info("htmlcache: reloaded %d pages from disk in %d ms", loaded, _disk["load_ms"])
    return loaded

def disk_state():
    with _lock: restored = len(_restored)
    return dict(_disk, enabled=bool(ENABLED and DISK_ENABLED), restored_live=restored, indexed=len(_disk_index), schema=DISK_SCHEMA, window_s=RESTORE_WINDOW_S,
                max_rows=DISK_MAX_ROWS, max_bytes=DISK_MAX_BYTES, max_age_s=DISK_MAX_AGE_S)

def warm_loop(render_path, seg=lambda: None, stop=None):
    """Background: re-render each WARM page when its copy is within WARM_EVERY s of its TTL. render_path(path, qs) -> html
    (it sets up the request context: current segment, not a crawler); seg() is the segment part of the key.
    A close (note_close) wakes this loop and forces one pass that publishes each new render without clearing the pin first."""
    _background()
    while not (stop and stop.is_set()):
        with _lock:
            force = _close_due[0]
            if force: _close_due[0] = False
        warm_once(render_path, seg, force)
        try: persist_pins()   # E5: checkpoint the warm pins to /data (rate limited), so a restart serves them warm
        except Exception as ex: log.warning("htmlcache: persist pins failed (%s)", type(ex).__name__)
        persist_disk()   # 1.26.451: the other rendered pages (rate limited, never raises)
        _wake.wait(WARM_EVERY)
        _wake.clear()

# ------------------------------------------------------------------ WS51 (POASCAN_WS51_WARM_STALE)
# Keep warmed pages and tx metadata serving through warmup. Five fixes, all gated on the one flag; off (unset, "0",
# "true" or anything other than exactly "1") every response, header, status, cache entry, thread count, snapshot write
# and boot order is byte-identical to origin/main. Fail-closed: any exception reading the flag is off.
def ws51_on():
    try:
        return os.environ.get("POASCAN_WS51_WARM_STALE", "0") == "1"
    except Exception:
        return False

# Fix 2: the reserved pages refreshed on their own short cycle. /start and / first.
RESERVED_PATHS = ["/start", "/", "/chain", "/chain/txs", "/about", "/agents"]
RESERVED_REFRESH_AGE = 60          # refresh a reserved page when its copy reaches this age
RESERVED_ABOUT_TTL = 300           # /about has a 300 s TTL; refresh at that age
RESERVED_SNAPSHOT_SOON = 30        # save the snapshot within this long after a newly rendered reserved page, max 1 write / 30 s

_ws51_lock = threading.Lock()
_ws51 = dict(stale_warm_serves=0, stale_refresh_started=0, stale_refresh_failed=0, snapshot_writes=0, snapshot_failures=0)
_ws51_by = {}                      # reserved path or "other" -> stale serve count
_ws51_reserved = {}                # path -> dict(last_ok, last_ms, ok, fail, inflight)
_ws51_reserved_last_at = [None]    # reserved cycle last tick (epoch seconds)
_ws51_foreign = set()              # keys reloaded from another build (served stale until a fresh render replaces)
_ws51_refresh_at = {}              # key -> last stale-refresh attempt ts (30 s backoff)
_ws51_snapshot = dict(last_saved_at=None, reserved_saved=[])
_ws51_persist_lock = threading.Lock()
_ws51_last_persist = [0.0]
_ws51_loaded = [False]
_WS51_REFRESH_BACKOFF = 30
_WS51_FOREIGN_B = ""   # per-entry snapshot build id for a foreign copy: a sentinel _build_id() never returns, so a reload stays foreign even on a same-build restart

def _ws51_iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None

def _ws51_render_stale(k, fn):
    """Fix 1: if k holds a warm copy that is expired (>= POASCAN_WARM_MAX_AGE_S) or from another build, serve it stale
    (no slot, no wait on an in-flight render), queue one single-flight background refresh, and return the HTML. Past the
    PIN_MAX_AGE_S hard limit, drop it and return None (cold render). Return None otherwise (fall through to the normal
    path), so a fresh pin or a pin past TTL but younger than the max keeps its usual headers. A crawler never starts a
    refresh."""
    if not _pinned_key(k):
        return None
    now = time.time()
    with _lock:
        e = _entry(k); fr = k in _ws51_foreign
    if not e:
        return None
    age_s = now - e[0]
    if not ((WARM_MAX_AGE_S > 0 and age_s >= WARM_MAX_AGE_S) or fr):
        return None
    if age_s > PIN_MAX_AGE_S:
        _drop_key(k)   # hard limit: never serve HTML older than 24 h; fall through to a cold render
        return None
    with _lock:
        stats["hit"] += 1
    _note_copy("stale", int(age_s))
    if not k[3]:
        _ws51_queue_refresh(k, fn)
    return e[1]

def ws51_warm_hit(k, now=None):
    """Fix 1 (serve-path gate, flag on): True when a warm pin for k may be served with no slot (fresh, or expired/foreign
    but within the PIN_MAX_AGE_S hard limit). False only past the hard limit, when the page renders cold. Pure read."""
    now = now or time.time()
    with _lock:
        e = _entry(k)
    return bool(e and now - e[0] <= PIN_MAX_AGE_S)

def ws51_is_stale(k, now=None):
    """True when a stored warm copy for k is expired (older than POASCAN_WARM_MAX_AGE_S > 0) or reloaded from another
    build, and within the hard age limit: a serve of it is a stale serve (X-Stale, all no-store). False when the flag is
    off, k is not a warm key, there is no copy, or the copy is fresh. Pure read."""
    if not ws51_on() or not _pinned_key(k):
        return False
    now = now or time.time()
    with _lock:
        e = _entry(k); fr = k in _ws51_foreign
    if not e:
        return False
    age_s = now - e[0]
    if age_s > PIN_MAX_AGE_S:
        return False
    return (WARM_MAX_AGE_S > 0 and age_s >= WARM_MAX_AGE_S) or fr

def _ws51_queue_refresh(k, fn):
    """Fix 1: start at most one background refresh of a stale warm key, bounded to one attempt per key per 30 s, shared
    single-flight with the warmer, the reserved cycle and visitor renders. Never blocks the request."""
    now = time.time()
    with _lock:
        if k in _inflight:
            return
        last = _ws51_refresh_at.get(k)
        if last is not None and now - last < _WS51_REFRESH_BACKOFF:
            return
    # WS51 (LOW 7a): record the 30 s backoff stamp and count a started refresh only when the render thread ACTUALLY
    # begins (on_start). If _refresh cannot get a slot (cheap reserve full) it never starts: no stamp is set, so the key
    # stays eligible for the reserved cycle / the next visit instead of being blocked for 30 s for nothing.
    def _started():
        with _lock: _ws51_refresh_at[k] = time.time()
        with _ws51_lock: _ws51["stale_refresh_started"] += 1
    def _done(ok):
        if not ok:
            with _ws51_lock: _ws51["stale_refresh_failed"] += 1
    _refresh(k, fn, on_start=_started, on_result=_done)

def ws51_note_stale_serve(path):
    """Fix 5: count one sent stale 200 (server.py calls this exactly once per stale response). Keyed by reserved path or
    'other'. No query strings, addresses or tx ids are recorded."""
    key_by = path if path in RESERVED_PATHS else "other"
    with _ws51_lock:
        _ws51["stale_warm_serves"] += 1
        _ws51_by[key_by] = _ws51_by.get(key_by, 0) + 1

# ---- Fix 2: reserved cycle ------------------------------------------------------------------------
def _ws51_reserved_due(k, path, now):
    with _lock:
        if k in _inflight:
            return False   # the main warmer, a visitor or a prior tick is already rendering this key
        e = _entry(k)
    if e is None:
        return True
    return (now - e[0]) >= (RESERVED_ABOUT_TTL if path == "/about" else RESERVED_REFRESH_AGE)

def _ws51_reserved_render(render_path, seg, path, reset=None):
    """Render one reserved page on the reserved thread (no GD slot), single-flight via _inflight. Returns True when it
    actually stored a fresh copy. reset() (fix 2: "reset the request context afterwards") clears the request context the
    render_path set, so the long-lived reserved thread does not leave a segment/crawler/ip set between renders. Never raises."""
    qs = {}
    k = key(path, qs, seg(), False)
    now = time.time()
    if not _ws51_reserved_due(k, path, now):
        return False
    with _lock:
        if k in _inflight:
            return False
        ev = _inflight[k] = threading.Event()
    with _ws51_lock:
        _ws51_reserved.setdefault(path, dict(last_ok=None, last_ms=None, ok=0, fail=0, inflight=False))["inflight"] = True
    ok = False; t0 = time.time()
    try:
        h = render_path(path, qs)
        if isinstance(h, str):
            put(k, h); ok = True
            u = _warm_url(k) or path
            if u: _warm_ok(u, time.time() - t0)
    except Exception as ex:
        log.warning("htmlcache: ws51 reserved %s failed (%s)", path, type(ex).__name__)
    finally:
        with _lock:
            _inflight.pop(k, None); ev.set()
        with _ws51_lock:
            rs = _ws51_reserved.setdefault(path, dict(last_ok=None, last_ms=None, ok=0, fail=0, inflight=False))
            rs["inflight"] = False
            if ok:
                rs["ok"] += 1; rs["last_ok"] = time.time(); rs["last_ms"] = round((time.time() - t0) * 1000)
            else:
                rs["fail"] += 1
        if reset is not None:
            try: reset()   # fix 2: reset the request context the render set (segment, crawler, ip), like _warm_render's caller teardown
            except Exception: pass
    return ok

def _ws51_boot_order(seg):
    s = seg()
    def has(p):
        with _lock:
            return _entry(key(p, {}, s, False)) is not None
    prio = ["/start", "/"]
    missing = [p for p in prio if not has(p)]
    present = [p for p in prio if has(p)]
    rest = [p for p in RESERVED_PATHS if p not in prio]
    return missing + present + rest

def reserved_loop(render_path, seg=lambda: None, stop=None, reset=None):
    """Fix 2: refresh the reserved CHEAP_PATHS on their own short cycle, independent of warm_once() and the 2683-path
    pass, so a cold boot renders /start early. One dedicated thread, never a GD slot, single-flight shared with the main
    warmer and visitor renders. Checkpoints the snapshot (fix 3) off the main pass. reset() clears the request context
    after each render. Stops cleanly on stop."""
    if not (ENABLED and ws51_on()):
        return
    _background()
    for p in _ws51_boot_order(seg):
        if stop and stop.is_set():
            return
        did = _reserved_render_one(render_path, seg, p, reset, stop)
        if did:
            _ws51_checkpoint_reserved(p)
    while not (stop and stop.is_set()):
        with _ws51_lock:
            _ws51_reserved_last_at[0] = time.time()
        for p in RESERVED_PATHS:   # /start and / first
            if stop and stop.is_set():
                return
            did = _reserved_render_one(render_path, seg, p, reset, stop)
            if did:
                _ws51_checkpoint_reserved(p)
        try:
            # WS51 fix 3 (MED 5): while a rendered reserved page is still missing from the last snapshot, keep asking for
            # a soon (30 s gate) save each tick, so the 2nd reserved page of a cold boot is saved within ~30 s instead of
            # waiting for the 180 s timer. Still at most one write per 30 s. Otherwise the ordinary 180 s checkpoint.
            with _ws51_lock:
                saved = set(_ws51_snapshot["reserved_saved"])
                pending = any(d.get("ok", 0) > 0 and p not in saved for p, d in _ws51_reserved.items())
            _ws51_persist(force=False, soon=pending)
        except Exception as ex: log.warning("htmlcache: ws51 checkpoint failed (%s)", type(ex).__name__)
        if stop: stop.wait(WARM_EVERY)
        else: time.sleep(WARM_EVERY)

# ---- Fix 3: incremental, reserved-first, merged snapshot ------------------------------------------
def _ws51_checkpoint_reserved(path):
    """Save the snapshot sooner after a reserved page that is missing from the last saved snapshot was rendered (within
    30 s, max one write per 30 s)."""
    with _ws51_lock:
        saved = list(_ws51_snapshot["reserved_saved"])
    if path not in saved:
        try: _ws51_persist(force=False, soon=True)
        except Exception as ex: log.warning("htmlcache: ws51 checkpoint failed (%s)", type(ex).__name__)

def _ws51_build_snapshot(now):
    """Reserved visitor pages first (/ and /start, then the other CHEAP_PATHS), then /swaps, then the remaining pins
    freshest first. Keeps PIN_PERSIST_MAX_BYTES and the per-pin size limit. Returns (entries, reserved_saved_paths)."""
    with _lock:
        items = list(_pin.items())
        foreign = set(_ws51_foreign)
    build = _build_id()
    out, used, total, reserved_saved = [], set(), [0], []
    def add(k, v):
        ts, html, nbytes = v
        if not isinstance(html, str) or nbytes > MAX_BYTES // 8:
            return False
        if total[0] + nbytes > PIN_PERSIST_MAX_BYTES:
            return False
        # WS51 fix 3 (HIGH 2): a foreign key is stamped with a sentinel _build_id() can never return (""), so on reload
        # "b" != _build_id() stays True even on a same-build restart; otherwise the live build id. Never None for a
        # foreign key (None would fall back to the file-level build and reload an old-build copy as fresh).
        out.append({"k": _key_to_list(k), "ts": ts, "html": html, "b": (_WS51_FOREIGN_B if k in foreign else build)})
        total[0] += nbytes; used.add(k)
        return True
    priority = ["/", "/start"] + [p for p in RESERVED_PATHS if p not in ("/", "/start")] + ["/swaps"]
    for path in priority:
        for k, v in items:
            if k in used or k[0] != path or k[3]:
                continue
            if add(k, v) and path in RESERVED_PATHS and path not in reserved_saved:
                reserved_saved.append(path)
    for k, v in sorted((it for it in items if it[0] not in used), key=lambda it: it[1][0], reverse=True):
        if not add(k, v):
            break   # freshest first, stop at the byte cap (as the off-path snapshot does)
    return out, reserved_saved, total[0]

def _ws51_merge_prev(out, obj_prev, now, total):
    """Keep a reserved visitor page from the previous snapshot that this process has not rendered yet, so a checkpoint
    before any render never erases reserved pages from the previous snapshot. WS51 fix 3 (MED 4): merged entries honour
    the per-pin size limit (MAX_BYTES // 8) and the running PIN_PERSIST_MAX_BYTES budget left by _ws51_build_snapshot,
    stay reserved visitor pages only, keep their exact key (segment included, so a copy is never served for another
    segment), and are younger than PIN_MAX_AGE_S. Returns the merged list."""
    if not isinstance(obj_prev, dict) or not isinstance(obj_prev.get("pins"), list):
        return out
    have = set()
    for e in out:
        kk = _key_from_list(e.get("k"))
        if kk is not None:
            have.add(kk)
    prev_build = obj_prev.get("build")
    for e in obj_prev["pins"]:
        if not isinstance(e, dict):
            continue
        k = _key_from_list(e.get("k")); ts = e.get("ts"); html = e.get("html")
        if k is None or not isinstance(html, str) or not isinstance(ts, (int, float)):
            continue
        if k in have or k[0] not in RESERVED_PATHS or k[3]:   # reserved visitor pages only, exact key kept (segment-correct)
            continue
        if now - ts > PIN_MAX_AGE_S:
            continue
        nbytes = size(html)
        if nbytes > MAX_BYTES // 8 or total + nbytes > PIN_PERSIST_MAX_BYTES:   # same per-pin and total caps as the live snapshot
            continue
        out.append({"k": e["k"], "ts": ts, "html": html, "b": e.get("b") if e.get("b") is not None else prev_build})
        have.add(k); total += nbytes
    return out

def _ws51_persist(force=False, soon=False):
    """Fix 3: write the pin snapshot (reserved first, merged with the previous one) as one atomic v:1 blob, serialized so
    two checkpoints never overlap and a newer copy is never overwritten by an older one. Rate limited (30 s for a soon
    save after a new reserved page, else PIN_PERSIST_EVERY). Never before load_pins() ran. A failed write logs, counts a
    failure and retries on the next checkpoint. Returns the number of entries written (0 when skipped)."""
    if not ENABLED:
        return 0
    if not _ws51_loaded[0]:
        return 0
    now = time.time()
    gap = RESERVED_SNAPSHOT_SOON if soon else PIN_PERSIST_EVERY
    if not force and now - _ws51_last_persist[0] < gap:
        return 0
    # Serialize writers. A forced flush (SIGTERM) waits briefly for an in-flight checkpoint so the final snapshot is not
    # skipped just because a checkpoint was mid-write (LOW 7e); a normal checkpoint never blocks a visitor path.
    if not (_ws51_persist_lock.acquire(timeout=3) if force else _ws51_persist_lock.acquire(blocking=False)):
        return 0   # a checkpoint is already running; serialize writers
    try:
        _ws51_last_persist[0] = now
        _last_persist[0] = now   # keep the off-path field advanced so a flag flip does not double-write at once
        from . import db
        try:
            obj_prev, _ = db.get_blob(PIN_BLOB)
        except Exception:
            obj_prev = None
        if isinstance(obj_prev, dict) and isinstance(obj_prev.get("saved_at"), (int, float)) and obj_prev["saved_at"] > now:
            return 0   # never overwrite a newer snapshot with an older one
        out, reserved_saved, total = _ws51_build_snapshot(now)
        out = _ws51_merge_prev(out, obj_prev, now, total)
        db.put_blob(PIN_BLOB, {"v": 1, "saved_at": now, "build": _build_id(), "pins": out})
        with _ws51_lock:
            _ws51["snapshot_writes"] += 1
            _ws51_snapshot["last_saved_at"] = now
            _ws51_snapshot["reserved_saved"] = reserved_saved
        return len(out)
    except Exception as ex:
        with _ws51_lock:
            _ws51["snapshot_failures"] += 1
        log.warning("htmlcache: ws51 persist failed (%s)", type(ex).__name__)
        return 0
    finally:
        _ws51_persist_lock.release()

# ---- Fix 5: diagnostics ---------------------------------------------------------------------------
def ws51_diag(reserved_age):
    """Fix 5: the ws51 diagnostics object (in-memory, reset on restart, thread safe). reserved_age(path) -> int|None is
    supplied by server.py (it knows the current segment). Omitted from /api/status etc. when the flag is off."""
    now = time.time()
    with _ws51_lock:
        c = dict(_ws51); by = dict(_ws51_by)
        rsv = {p: dict(d) for p, d in _ws51_reserved.items()}
        last_at = _ws51_reserved_last_at[0]
        snap = dict(_ws51_snapshot)
    reserved = {}
    for p in RESERVED_PATHS:
        d = rsv.get(p, {})
        reserved[p] = dict(age_s=reserved_age(p), last_ok=_ws51_iso(d.get("last_ok")), last_ms=d.get("last_ms"),
                           ok=d.get("ok", 0), fail=d.get("fail", 0), inflight=bool(d.get("inflight", False)))
    return dict(
        stale_warm_serves=c["stale_warm_serves"],
        stale_warm_serves_by={**{p: by.get(p, 0) for p in RESERVED_PATHS}, "other": by.get("other", 0)},
        stale_refresh_started=c["stale_refresh_started"],
        stale_refresh_failed=c["stale_refresh_failed"],
        reserved=reserved,
        reserved_cycle_last_at=_ws51_iso(last_at),
        snapshot=dict(last_saved_at=_ws51_iso(snap["last_saved_at"]), writes=c["snapshot_writes"],
                      failures=c["snapshot_failures"], reserved_saved=list(snap["reserved_saved"])))

# ------------------------------------------------------------------ WS52 (POASCAN_WS52_RESERVED_BUDGET)
# Fix 1: give each reserved render a time budget so one stuck render (the Dec 31 /start render was blocked 1,137,399 ms
# on the analytics lock) can no longer hold the whole reserved cycle and the first snapshot. The budgeted render runs on
# a worker; the loop thread waits at most the budget, then skips the page for this cycle, keeps any stale copy, and moves
# on. A late result stores only if newer. Fix 2: a /start that finishes (even after its budget) is soon-saved into the
# pin snapshot so the next boot loads it. Off (unset, "0", "true", anything but "1") the reserved loop renders inline
# exactly as WS51 (byte-identical: same renders, same stores, same snapshot, no extra thread). Fail-closed.
def ws52_on():
    try:
        return os.environ.get("POASCAN_WS52_RESERVED_BUDGET", "0") == "1"
    except Exception:
        return False

WS52_RESERVED_BUDGET_DEFAULT_S = 10.0   # same length as the WS41 cold-render budget
WS52_OUTSTANDING_MAX = 2                # at most this many over-budget reserved renders running at once (<= 1 per path)
_ws52_lock = threading.Lock()
_ws52_outstanding = set()               # reserved paths whose over-budget worker is still running (bounds extra threads)

def _ws52_reserved_budget_s():
    """The per-reserved-render budget: default 10 s, POASCAN_WS52_RESERVED_BUDGET_S override clamped to a positive value
    no larger than 30 s (a non-positive, blank or non-numeric value, or one over 30, reads as the default/clamp)."""
    raw = os.environ.get("POASCAN_WS52_RESERVED_BUDGET_S")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return WS52_RESERVED_BUDGET_DEFAULT_S
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return WS52_RESERVED_BUDGET_DEFAULT_S
    if v <= 0:
        return WS52_RESERVED_BUDGET_DEFAULT_S
    return min(v, 30.0)

def _ws52_store_if_newer(k, html, ts):
    """Store a late (over-budget) reserved render only when it is newer than the copy already stored for k, so a result
    that finally returns can never replace a fresher copy nor clear a newer timestamp. Returns True when it stored."""
    if not isinstance(html, str):
        return False
    with _lock:
        e = _entry(k)
        if e is not None and e[0] >= ts:
            return False   # a newer (or equal) copy is already stored: keep it
    return bool(put(k, html, now=ts))

def _reserved_render_one(render_path, seg, path, reset=None, stop=None):
    """WS52 fix 1: render one reserved page on a worker with a time budget (the flag on), so a stuck render never blocks
    the reserved loop thread; the original inline WS51 render (byte-identical) when the flag is off."""
    if ws52_on():
        return _ws52_reserved_render_budgeted(render_path, seg, path, reset, stop)
    return _ws51_reserved_render(render_path, seg, path, reset)

def _ws52_reserved_render_budgeted(render_path, seg, path, reset=None, stop=None):
    """WS52 fix 1: render one reserved page on a worker and wait at most the budget. Over budget -> skip for this cycle,
    keep any stored copy (served stale by WS51), bound the outstanding workers (<= 1 per path, <= WS52_OUTSTANDING_MAX
    total), and retry next cycle. Single-flight via _inflight (never a 2nd render of a key whose over-budget render is
    still running). A late success stores only if newer and, for /start, soon-saves the snapshot (fix 2). Returns True
    when the render finished within budget AND stored a fresh copy. Never raises."""
    qs = {}
    k = key(path, qs, seg(), False)
    now = time.time()
    if not _ws51_reserved_due(k, path, now):
        return False
    with _ws52_lock:
        if path in _ws52_outstanding:
            return False   # this path's over-budget worker is still running: at most one outstanding per path
        if len(_ws52_outstanding) >= WS52_OUTSTANDING_MAX:
            return False   # the total outstanding cap is reached: skip, spawn no new worker, retry next cycle
    with _lock:
        if k in _inflight:
            return False   # the main warmer, a visitor or a prior render already holds this key
        ev = _inflight[k] = threading.Event()
    with _ws51_lock:
        _ws51_reserved.setdefault(path, dict(last_ok=None, last_ms=None, ok=0, fail=0, inflight=False))["inflight"] = True
    t0 = time.time()
    done = threading.Event()
    state = {"settled": False, "over": False, "ok": False}
    def run():
        ok = False
        _background()   # WS52 MUST-FIX: the worker is a fresh thread; mark it a background renderer so its cold render takes the bounded _bg_heavy slot (as the WS51 reserved-loop thread did), NOT a visitor _heavy slot unbounded
        try:
            h = render_path(path, qs)
            if isinstance(h, str):
                with _ws52_lock:
                    over = state["over"]
                ok = _ws52_store_if_newer(k, h, t0) if over else bool(put(k, h, now=time.time()))
                if ok:
                    u = _warm_url(k) or path
                    if u:
                        _warm_ok(u, time.time() - t0)
        except Exception as ex:
            log.warning("htmlcache: ws52 reserved %s failed (%s)", path, type(ex).__name__)
        finally:
            with _lock:
                _inflight.pop(k, None); ev.set()
            with _ws51_lock:
                rs = _ws51_reserved.setdefault(path, dict(last_ok=None, last_ms=None, ok=0, fail=0, inflight=False))
                rs["inflight"] = False
                if ok:
                    rs["ok"] += 1; rs["last_ok"] = time.time(); rs["last_ms"] = round((time.time() - t0) * 1000)
                else:
                    rs["fail"] += 1
            late_ok = False
            with _ws52_lock:
                state["settled"] = True; state["ok"] = ok
                if state["over"]:
                    _ws52_outstanding.discard(path)
                    late_ok = ok   # a render that stored after its budget still needs a soon snapshot (fix 2)
            if reset is not None:
                try: reset()
                except Exception: pass
            if late_ok:
                try: _ws51_checkpoint_reserved(path)   # fix 2: persist a /start that finished after its budget (soon save, <= 1 write / 30 s)
                except Exception as ex: log.warning("htmlcache: ws52 late checkpoint failed (%s)", type(ex).__name__)
            done.set()
    threading.Thread(target=run, daemon=True, name="ws52reserved").start()
    # WS52 SHOULD-FIX: wait at most the budget, but in short slices tied to `stop`, so a SIGTERM is not delayed up to the
    # budget by an over-budget render (the worker is a daemon; the process exit reaps it).
    deadline = time.time() + _ws52_reserved_budget_s()
    while not done.wait(0.05):
        if (stop is not None and stop.is_set()) or time.time() >= deadline:
            break
    if done.is_set():
        with _ws52_lock:
            return bool(state["ok"] and not state["over"])
    with _ws52_lock:
        if not state["settled"]:
            state["over"] = True            # over budget (or shutting down): leave the worker running, track it, keep the stale copy
            _ws52_outstanding.add(path)
    return False
