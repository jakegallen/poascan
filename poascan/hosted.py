"""Hosted route check during the network upgrade: is each hosted surface paused or open again?
One keyless GET per route (no query string, no key, no redirects, first 2 KB only) every 15 minutes, spaced a second
apart, only while the maintenance switch is on. A halted route answers 503 at once with a short body, so this adds
almost no load to minepoa.com. Paused: 503 with the halt text. Open: the route answers as a live route does without
a key (2xx, 400, 401, 403, 405, 422). Anything else (404, 429, other 5xx, timeouts, network errors) is unknown: it never
changes the shown state, which keeps the last clear read and its time however old it is (only a route never read clearly
shows unknown). A 429 or a 5xx without the halt text also ends the round and skips the next one. Each route also counts
its consecutive clear reads of the same state (streak), so a caller can wait for two halted reads in a row."""
import os, time, random, logging, urllib.request, urllib.error
from . import db

log = logging.getLogger("poascan.hosted")
BASE = os.environ.get("POA_BASE", "https://minepoa.com").rstrip("/")
UA = "POAScan-indexer/1.0 (+https://poascan.io; read-only)"
ON = os.environ.get("POASCAN_ROUTE_CHECK", "1") != "0"
EVERY, TIMEOUT, GAP, STALE_S, SKIP_S = 900, 10, 1.0, 3600, 1800   # round interval, fetch timeout, spacing, state trusted for, skip after trouble
WRITE_TIMEOUT = 15   # the swap write check only: that route has answered in 4.7 s, and a late answer is better than an unknown state
FLOOR_S = 600   # hard floor between rounds, kept in the database so restarts and deploys never add a round
BLOB = "hosted_routes"
# id, public label, path. Fixed list: these are the only paths this module can call.
ROUTES = [("mining", "Mining", "/api/hosted/mine"), ("grading", "Grading", "/api/hosted/grade"), ("send", "Send", "/api/hosted/send"),
          ("swap_offer", "Swap offers", "/api/hosted/swap-offer"), ("vote", "Voting", "/api/hosted/vote"), ("export", "Export", "/api/hosted/export")]
LABEL = {i: l for i, l, _ in ROUTES}
OPEN_CODES = (200, 201, 202, 204, 400, 401, 403, 405, 422)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
_OPENER = urllib.request.build_opener(_NoRedirect)

def classify(code, body=b""):
    """paused, open, or None (unknown: keep the last state). Open needs a JSON answer from the app itself, so an edge
    block page (HTML 403, challenge) never reads as a reopened route."""
    b = (body or b"")[:2048].decode("utf-8", "replace").strip().lower()
    if code == 503 and "halted" in b: return "paused"
    if code in OPEN_CODES and b[:1] in ("{", "[") and "halted" not in b:
        from . import strain as _ST   # a strain stand-in (notice in place of the route's answer) never reads as reopened
        return None if _ST.text_hit(b) else "open"
    return None

class _Bad5xx(Exception):
    """A 5xx answer without the halt text: a failover case on a keyless GET (1.26.459). Carries the answer for the last host."""
    net = True
    def __init__(self, code, body): super().__init__(f"HTTP {code}"); self.code, self.body = code, body

def _read(base, path, label, timeout):
    """(code, first 2 KB) of one keyless GET of base+path. A 5xx without the halt text raises _Bad5xx; network errors raise."""
    req = urllib.request.Request(base + path, headers={"User-Agent": UA, "Accept": "application/json"}, method="GET")
    from . import indexer as _I   # upstream request counter (/ops/visits)
    try:
        with _OPENER.open(req, timeout=timeout) as r: _I.count(label, r.status); return r.status, r.read(2048)
    except urllib.error.HTTPError as e:
        _I.count(label, e.code)
        try: body = e.read(2048)
        except Exception: body = b""
        if e.code >= 500 and not (e.code == 503 and b"halted" in body.lower()): raise _Bad5xx(e.code, body)
        return e.code, body
    except Exception: _I.count(label, "err"); raise

def _failover_get(path, label, timeout):
    """The route check and the write check are keyless GETs: a timeout, network error or 5xx on minepoa.com is retried once
    on minepoa.org when it names the same chain (upstream.py). The halt answer (503 with the halt text) is an answer, not a failure."""
    from . import upstream as UP
    try: return UP.call(BASE, path, lambda b: _read(b, path, label, timeout), lambda e: bool(getattr(e, "net", False)) or not isinstance(e, urllib.error.HTTPError), key=path)
    except _Bad5xx as e: return e.code, e.body   # no host answered better: the first 5xx, as before

def _get(path):
    """(code, first 2 KB). Raises on network errors."""
    if path not in {p for _, _, p in ROUTES}: raise ValueError("path not in the route list")
    return _failover_get(path, path + " (route check)", TIMEOUT)

def job(now=None, get=None):
    """Indexer job. Only while maintenance is switched on; a round after trouble is skipped."""
    from . import maint as M
    if not ON or not M.MAINTENANCE or M.complete(): return   # the upgrade is officially complete: no more route checks
    get = get or _get; now = int(now or time.time())
    prev = db.get_blob(BLOB)[0] or {}
    if (prev.get("skip_until") or 0) > now:
        from . import indexer as _I   # a round skipped after trouble: one backoff denial per route (/ops/internal)
        for _, _, path in ROUTES: _I.deny(path + " (route check)", "backoff")
        return
    if now - (prev.get("ts") or 0) < FLOOR_S: return
    routes = dict(prev.get("routes") or {}); skip = None
    for i, (rid, _, path) in enumerate(ROUTES):
        if i and get is _get: time.sleep(GAP)
        old = routes.get(rid) or {}; t0 = time.monotonic()
        try: code, body = get(path)
        except Exception as e:
            record(now, path, "timeout" if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower() else "error", t0, False)
            log.warning("hosted: %s no answer (%s)", rid, type(e).__name__); routes[rid] = dict(old, tried=now, slow_since=old.get("slow_since") or now); continue
        st = classify(code, body); record(now, path, str(int(code)), t0, st is not None)
        if st is None:
            log.warning("hosted: %s unknown (HTTP %s)", rid, code); routes[rid] = dict({k: v for k, v in old.items() if k != "slow_since"}, tried=now)   # it answered: not slow
            if code == 429 or code >= 500: skip = now + SKIP_S; break
            continue
        same = old.get("state") == st
        routes[rid] = dict(state=st, since=old.get("since") if same else now, checked=now, code=code, tried=now,
                           streak=(old.get("streak") or 1) + 1 if same else 1)
    db.put_blob(BLOB, dict(routes=routes, ts=now, skip_until=skip))

# Per-read log of the route check (1.26.26, private /ops/internal): time, route path, HTTP code (or timeout / error),
# latency and whether the read was clear (paused or open). No body, key or query string. Kept CHECKS_KEEP_DAYS.
CHECKS_KEEP_DAYS = 400
def _ensure_checks():
    db.write("CREATE TABLE IF NOT EXISTS route_checks(ts INTEGER NOT NULL, route TEXT NOT NULL, code TEXT NOT NULL CHECK (length(code) <= 8), "
             "ms INTEGER, ok INTEGER NOT NULL)")
    db.write("CREATE INDEX IF NOT EXISTS route_checks_ts ON route_checks(ts)")
def record(now, path, code, t0, ok):
    try:
        _ensure_checks()
        db.write("INSERT INTO route_checks VALUES(?,?,?,?,?)", (int(now), path, code[:8], int((time.monotonic() - t0) * 1000), 1 if ok else 0))
        db.write("DELETE FROM route_checks WHERE ts < ?", (int(now) - CHECKS_KEEP_DAYS * 86400,))
    except Exception as e: log.warning("hosted: route check log failed (%s)", type(e).__name__)

def current(now=None):
    """{id: {label, state, since, checked, streak, stale, tried}} for every route. state is the last clear read (paused or open),
    kept however old it is; unknown only when the route was never read clearly. stale says the last clear read is over an hour old."""
    now = now or time.time(); d = (db.get_blob(BLOB)[0] or {}).get("routes") or {}
    out = {}
    for rid, lab, _ in ROUTES:
        r = d.get(rid) or {}; known = r.get("state") in ("open", "paused") and r.get("checked")
        out[rid] = dict(label=lab, state=r["state"] if known else "unknown", since=r.get("since") if known else None, checked=r.get("checked"),
                        streak=int(r.get("streak") or 1) if known else 0, stale=bool(known and now - r["checked"] > STALE_S), tried=r.get("tried"),
                        slow=bool(r.get("slow_since")), slow_since=r.get("slow_since"))   # slow: the newest read timed out or got no answer
    return out

def state(rid): return current()[rid]["state"]
def counts():
    """(open, known) over the route list. open counts only routes answering now: a slow route is not counted as open."""
    c = current(); return sum(1 for v in c.values() if v["state"] == "open" and not v["slow"]), sum(1 for v in c.values() if v["state"] != "unknown" or v["slow"])
def slow(): return [k for k, v in current().items() if v["slow"]]
def checked_at():
    t = [r["checked"] for r in current().values() if r.get("checked")]
    return max(t) if t else None

# ---- 1.26.127: swap order-placement write health, always on (not only during maintenance) ----
# One keyless GET of /api/hosted/swap-offer about every WRITE_EVERY s (plus or minus WRITE_JITTER), backing off to
# WRITE_SLOW after WRITE_SAME identical results in a row. The request carries no key, no query string, no body and no
# Authorization or signature header, so it is an invalid order that can never place an offer (go.md: placing one needs
# key, amount, chain, asset, want_amount and to). A 4xx answer from the app (validation or auth) means the route is up:
# open. A 503 with the halt text keeps the maintenance mapping: paused. Any other 5xx that answered: down.
# A timeout or no answer is unknown (1.26.278): we could not check, so it is not a halt and not a failure.
# Anything else (404, 429, edge pages): unknown, which keeps the last state.
WRITE_BLOB, WRITE_PATH = "swap_writes", "/api/hosted/swap-offer"
WRITE_EVERY, WRITE_JITTER, WRITE_SLOW, WRITE_SAME = 600, 60, 1200, 3
GRADE_SLOW = 1800   # the grade route read keeps its old backoff (1.26.451 split it from WRITE_SLOW)
# One freshness limit for this probe. swap_route, writes, and /api/v1/swaps/status (hoststatus.STALE_AFTER_S) all use
# WRITE_STALE_S, so label, feed, writable and stale agree. 1.26.451: the backoff was 1800 s, and 1800 + 60 jitter + the
# 60 s tick landed exactly on 1920, so a steady open read went unknown for minutes. The backoff is now 1200 s; the
# cutoff stays 1920 s, at least 1.5x the longest gap (1200 + 60 jitter = 1260; plus the tick 1320).
WRITE_GRACE = 60
WRITE_STALE_S = 1920

def write_classify(code, body=b""):
    """open, paused, down, unknown, or None (keep the last state) for one swap-offer probe answer.
    unknown: no answer (timeout). down: the route answered with a failure (5xx that is not the halt text)."""
    st = classify(code, body)
    if st: return st
    if code is None: return "unknown"
    if isinstance(code, int) and code >= 500: return "down"
    return None

def write_request(base=None):
    """The probe request, built in one place so a test can check it: GET, no query, no body, no key or auth headers."""
    return urllib.request.Request((base or BASE) + WRITE_PATH, headers={"User-Agent": UA, "Accept": "application/json"}, method="GET")

def _write_get():
    return _failover_get(WRITE_PATH, WRITE_PATH + " (write check)", WRITE_TIMEOUT)

def write_job(now=None, get=None, force=False):
    """Indexer job (ticks every minute; the stored next_at decides). Records state, http and checked_at, and mirrors the
    read into the hosted_routes swap_offer entry so its checked time stays current."""
    if not ON: return
    get = get or _write_get; now = int(now or time.time())
    prev = db.get_blob(WRITE_BLOB)[0] or {}
    if not force and (prev.get("next_at") or 0) > now: return
    t0 = time.monotonic(); http = None
    try: http, body = get(); st = write_classify(http, body)
    except Exception as e:
        st = "unknown"; body = b""; http = None
        log.warning("hosted: swap-offer write check no answer (%s)", type(e).__name__)
    record(now, WRITE_PATH, str(int(http)) if http is not None else "timeout", t0, st is not None)
    same = st is not None and prev.get("state") == st and prev.get("http") == http
    streak = (prev.get("streak") or 1) + 1 if same else 1
    wait = (WRITE_SLOW if streak >= WRITE_SAME else WRITE_EVERY) + random.randint(-WRITE_JITTER, WRITE_JITTER)
    if st == "unknown":   # 1.26.278: a timeout is not a halt. Record unknown so a previous open cannot fail open.
        d = dict(state="unknown", http=None, checked_at=now, since=now, streak=1, tried=now, tried_http=http,
                 next_at=now + WRITE_EVERY + random.randint(-WRITE_JITTER, WRITE_JITTER))
        db.put_blob(WRITE_BLOB, d)
        return
    if st is None:   # 404, 429, edge page: keep the last clear state, note the try
        d = dict(prev, tried=now, tried_http=http, next_at=now + WRITE_EVERY + random.randint(-WRITE_JITTER, WRITE_JITTER))
    else:
        d = dict(state=st, http=http, checked_at=now, since=prev.get("since") if prev.get("state") == st else now, streak=streak,
                 tried=now, tried_http=http, next_at=now + wait)
    db.put_blob(WRITE_BLOB, d)
    if st is None: return
    hb = db.get_blob(BLOB)[0] or {}; routes = dict(hb.get("routes") or {}); old = routes.get("swap_offer") or {}
    if st in ("open", "paused"):
        sm = old.get("state") == st
        routes["swap_offer"] = dict(state=st, since=old.get("since") if sm else now, checked=now, code=http, tried=now, streak=(old.get("streak") or 1) + 1 if sm else 1)
    else:   # down: not open and not the halt answer; hosted_routes shows unknown (its enum), writes says down
        routes["swap_offer"] = dict(state="down", since=old.get("since") if old.get("state") == "down" else now, checked=now, code=http, tried=now,
                                    **({"slow_since": old.get("slow_since") or now} if http is None else {}))
    db.put_blob(BLOB, dict(hb, routes=routes))

def boot_write(now=None, get=None):
    """1.26.451: one swap-offer write check when the write thread starts, if the stored read is missing or older than
    WRITE_SLOW (a restart otherwise waits for the stored next_at, up to WRITE_SLOW, and swap_route goes stale). One
    request at most; the stored next_at then paces the thread as before. True when it probed."""
    if not ON: return False
    now = int(now or time.time()); prev = db.get_blob(WRITE_BLOB)[0] or {}
    t = prev.get("checked_at")
    if t and now - t <= WRITE_SLOW: return False
    write_job(now=now, get=get, force=True)
    return True

# ---- 1.26.201: grade route read, always on (the upgrade-time route check above stopped at its completion) ----
# One keyless GET of /api/hosted/grade about every GRADE_EVERY s (plus or minus GRADE_JITTER), GRADE_SLOW after
# WRITE_SAME identical answers. No key, no query string, no body, no auth header: it can never grade anything. The halt
# answer (503 with the halt text) is paused, the app's own JSON 4xx (auth or method) is open, any other 5xx or no answer
# marks the route slow (a failing read for routewatch). 404, 429 and edge pages are unknown and keep the last state.
# The read lands in the hosted_routes grading entry, so maint's observed halt and routewatch's route source see it.
GRADE_PATH, GRADE_EVERY, GRADE_JITTER = "/api/hosted/grade", 900, 60
GRADE_BLOB = "grade_check"

def grade_request():
    """The probe request, built in one place so a test can check it: GET, no query, no body, no key or auth headers."""
    return urllib.request.Request(BASE + GRADE_PATH, headers={"User-Agent": UA, "Accept": "application/json"}, method="GET")

def _grade_get():
    req = grade_request()
    from . import indexer as _I
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as r: _I.count(GRADE_PATH + " (grade check)", r.status); return r.status, r.read(2048)
    except urllib.error.HTTPError as e:
        _I.count(GRADE_PATH + " (grade check)", e.code)
        try: body = e.read(2048)
        except Exception: body = b""
        return e.code, body
    except Exception: _I.count(GRADE_PATH + " (grade check)", "err"); raise

def grade_job(now=None, get=None, force=False):
    """Indexer job (ticks every minute; the stored next_at decides)."""
    if not ON: return
    get = get or _grade_get; now = int(now or time.time())
    prev = db.get_blob(GRADE_BLOB)[0] or {}
    if not force and (prev.get("next_at") or 0) > now: return
    t0 = time.monotonic(); http = None
    try: http, body = get(); st = classify(http, body)
    except Exception as e:
        st = None; body = b""
        log.warning("hosted: grade check no answer (%s)", type(e).__name__)
    fail = st is None and (http is None or (isinstance(http, int) and http >= 500))
    record(now, GRADE_PATH, str(int(http)) if http is not None else "timeout", t0, st is not None)
    same = st is not None and prev.get("state") == st and prev.get("http") == http
    streak = (prev.get("streak") or 1) + 1 if same else 1
    wait = (GRADE_SLOW if streak >= WRITE_SAME and not fail else GRADE_EVERY) + random.randint(-GRADE_JITTER, GRADE_JITTER)
    db.put_blob(GRADE_BLOB, dict(state=st or prev.get("state"), http=http if st else prev.get("http"), tried=now, tried_http=http, streak=streak if st else prev.get("streak"),
                                 checked_at=now if st else prev.get("checked_at"), next_at=now + wait))
    hb = db.get_blob(BLOB)[0] or {}; routes = dict(hb.get("routes") or {}); old = routes.get("grading") or {}
    if st:
        sm = old.get("state") == st
        routes["grading"] = dict(state=st, since=old.get("since") if sm else now, checked=now, code=http, tried=now, streak=(old.get("streak") or 1) + 1 if sm else 1)
    elif fail: routes["grading"] = dict(old, tried=now, slow_since=old.get("slow_since") or now)
    else: routes["grading"] = dict({k: v for k, v in old.items() if k != "slow_since"}, tried=now)
    db.put_blob(BLOB, dict(hb, routes=routes))

def _swap_read():
    """The newest clear read of /api/hosted/swap-offer: the write check (always on), or the maintenance route check when it
    read the same path later (1.26.185). dict(state, http, checked_at, since) or {} when neither read it clearly.
    unknown (a timeout) is kept so its age can go stale; it is not a halt."""
    w = db.get_blob(WRITE_BLOB)[0] or {}
    r = ((db.get_blob(BLOB)[0] or {}).get("routes") or {}).get("swap_offer") or {}
    if r.get("state") in ("open", "paused", "down") and r.get("checked") and r["checked"] > (w.get("checked_at") or 0):
        return dict(state=r["state"], http=None if r.get("slow_since") and r["state"] == "down" else r.get("code"), checked_at=r["checked"], since=r.get("since"), basis="route_check")
    return dict(w, basis="write_check") if w.get("state") in ("open", "paused", "down", "unknown") and w.get("checked_at") else {}

def writes(now=None):
    """{swap_offer: {state, http, checked_at, since, stale}} and swaps_writable (True open, False paused or down, None
    never read or the last read over WRITE_STALE_S old). checked_at is ISO 8601 UTC."""
    now = now or time.time(); d = _swap_read()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None
    st = d.get("state") if d.get("state") in ("open", "paused", "down") else "unknown"
    stale = bool(d.get("checked_at") and now - d["checked_at"] > WRITE_STALE_S)
    ok = None if st == "unknown" or stale else st == "open"
    return dict(swap_offer=dict(state=st, http=d.get("http"), checked_at=iso(d.get("checked_at")), since=iso(d.get("since")), stale=stale)), ok

# ---- 1.26.185: one resolver for swap order placement. hosted_routes_display.swap_offer, meta.maintenance.swap_route,
# /api/v1/swaps/status (writes, swaps_writable, swap_route), the Swap writes feed on Health and /api/health, the header
# status note and MCP all read swap_route(). Open needs the write check's newest clear read to be open and fresh: an
# unknown, stale or Down read is never shown as open.
# 1.26.191: display, label, feed and writable all come from state alone (display is the lowercase label). Down no longer
# reads slow (a timeout) or unknown (a 5xx): POASwap shows display as its banner, and slow is not down.
SWAP_DISPLAY = {"open": "open", "paused": "paused", "down": "down", "unknown": "unknown"}
SWAP_FEED = {"open": "OK", "paused": "Degraded", "down": "Down"}
SWAP_LABEL = {"open": "Open", "paused": "Paused", "down": "Down", "unknown": "Unknown"}

def swap_route(now=None):
    """dict(state, display, writable, probe_state, http, checked_at, since, stale, feed, label, basis).
    probe_state: the write check's newest clear read (open, paused, down, unknown when never read clearly).
    state: probe_state, except unknown when that read is stale (older than WRITE_STALE_S).
    display: from state only: open, paused, down, unknown; always label.lower(). http says whether down was a timeout (null) or a 5xx.
    writable: True only when state is open; False paused or down; None unknown (same rule as swaps_writable).
    feed: the Swap writes feed row (OK, Degraded, Down), Down also when the last clear read is stale; None when never read."""
    now = now or time.time(); w, _ok = writes(now); s = w["swap_offer"]; basis = _swap_read().get("basis") or "write_check"
    probe = s["state"]; st = "unknown" if s["stale"] else probe
    disp = SWAP_DISPLAY[st]
    feed = None if st == "unknown" else SWAP_FEED.get(st)   # 1.26.278: a stale or unread probe is not Down
    return dict(state=st, display=disp, writable=None if st == "unknown" else st == "open", probe_state=probe, http=s["http"],
                checked_at=s["checked_at"], since=s["since"], stale=s["stale"], feed=feed, label=SWAP_LABEL[st], basis=basis, upstream_host=_swap_host())

def _swap_host():
    try:
        from . import upstream as UP
        return UP.route_host("swap_offer")   # 1.26.459: additive; the host of the newest write check read, null before one
    except Exception: return None

def swap_display(official=True, now=None):
    """hosted_routes_display.swap_offer: swap_route()['display']; an open read before the official word reads responding."""
    d = swap_route(now)["display"]
    return "responding" if d == "open" and not official else d
