"""WS17 boot grace for health and route halts (POASCAN_BOOT_GRACE, default off).

After a Fly restart POAScan's own indexer loops have not run yet, so its Tx list feed and the
chain reads carry fetch_log rows that predate this boot. analytics._feed_state() then reads the
Tx list feed Down (no good read within max(3x its interval, 300 s)) and a stale /api/status or
/api/networks pushes chain to Stale, so analytics.headline() returns Partial or Degraded and
/api/health answers 503 for the first several minutes, even while minepoa.com answers 200.

With the guard on, while the ONLY not-OK reasons are reads that simply have not happened yet this
boot (no read has failed since the loops started, or since process start if they have not), the
feeds() result is rewritten to state Warming with ok true, so /api/health and /api/v1/health
answer 200 with warming true, warming_ends_at and a behind_s on the Tx list row. The window is
POASCAN_BOOT_GRACE_S (default 900) from the first fast-loop iteration (or process start if it has
not run yet). After the window the existing rule stands. A read that fails during the window
counts normally, and a core route a probe reports down is never hidden, so a real outage is never
masked. Flag off: apply_feeds is a no-op that returns the same object, so the health body is
byte-identical.

UNVERIFIED design choice: answering HTTP 200 while Warming. Raised for review before the flag flips.
"""
import os, threading, time

def _env_i(k, d, lo, hi):
    try: v = int(os.environ.get(k, d))
    except (TypeError, ValueError): v = d
    return max(lo, min(hi, v))

GUARD = os.environ.get("POASCAN_BOOT_GRACE", "") in ("1", "true")
GRACE_S = _env_i("POASCAN_BOOT_GRACE_S", 900, 60, 7200)   # Warming for this long from the loops start (or process start)
STARTED = time.time()                                     # this process began importing (an anchor when loops never start)
CORE_FEEDS = ("Tx list",)                                 # the core feed we forgive at boot (routehealth.CORE_FEEDS)
CORE_FEED_EPS = ("/api/txs", "/api/explorer/txs")         # the Tx list feed's endpoints (analytics.FEEDS)
CHAIN_EPS = ("/api/status", "/api/networks")              # a stale read here makes chain Stale at boot (analytics.feeds)
_BLOB = "boot:loops_started"
_lock = threading.Lock()
_loops = [0]   # this process only; a decision never reads the blob, since a previous boot's copy survives a restart

def mark_loops_started(now=None):
    """The first fast-loop iteration: record when POAScan began its own scheduled reads (idempotent, this process)."""
    now = int(now or time.time())
    with _lock:
        if _loops[0]: return
        _loops[0] = now
    try:
        from . import db
        db.put_blob(_BLOB, {"at": now})
    except Exception: pass

def loops_started_ts():
    with _lock: return _loops[0] or None

def reset():
    """Tests: forget this process's loops-started mark."""
    with _lock: _loops[0] = 0

def _anchor(now):
    # this process's loops-started, else process start; never the blob (a previous boot's copy must not count)
    return loops_started_ts() or int(STARTED)

def _boot_stale(r, anchor):
    """A fetch_log row with no successful AND no failed read since the anchor: simply not exercised yet this boot.
    A failure since the anchor (last_err at or after it) is a real read, not boot staleness."""
    return (r.get("last_ok") or 0) < anchor and (r.get("last_err") or 0) < anchor

def engaged(fd, rows, now=None):
    """True when the guard is on, we are inside the grace window, the health is not OK, and every endpoint that
    explains the not-OK (the core Tx list feed, the chain reads) is only boot-stale, with no core route reported
    down. A real failure this boot, or a down core route, returns False so the honest state stands."""
    if not GUARD or not isinstance(fd, dict) or fd.get("ok"): return False
    now = now or time.time(); anchor = _anchor(now)
    if now - anchor > GRACE_S: return False
    for r in fd.get("routes") or []:   # a probe that found a core route down is a real outage, never hidden
        if r.get("core") and r.get("state") in ("down", "degraded"): return False
    rows = rows or {}
    eps = set()
    core_bad = any(f.get("label") in CORE_FEEDS and f.get("state") != "OK" for f in fd.get("feeds") or [])
    if core_bad: eps.update(CORE_FEED_EPS)
    chain_bad = fd.get("chain") not in ("Live", "Wait")   # Wait is nodewarm's own state; leave that to nodewarm
    if chain_bad: eps.update(CHAIN_EPS)
    if not (core_bad or chain_bad): return False   # not OK for some other reason: do not hide it
    seen = [rows[e] for e in eps if e in rows]
    if not seen: return False                      # no fetch_log rows at all: a genuinely fresh database, not a restart
    return all(_boot_stale(r, anchor) for r in seen)

def apply_feeds(fd, rows, now=None):
    """Rewrite a not-OK feeds() result to Warming (so /api/health answers 200) while boot grace applies. No-op when
    the guard is off or the grace does not apply, returning the same object so the flag-off health body is identical."""
    if not GUARD: return fd
    now = now or time.time()
    if not engaged(fd, rows, now): return fd
    anchor = _anchor(now)
    fd["state"] = "Warming"; fd["ok"] = True; fd["warming"] = True
    fd["warming_ends_at"] = int(anchor + GRACE_S)
    fd["core_not_ok"] = []
    behind = int(max(0, now - anchor))
    for f in fd.get("feeds") or []:
        if f.get("label") in CORE_FEEDS and f.get("state") != "OK":
            f["behind_s"] = behind; f["warming"] = True
    return fd
