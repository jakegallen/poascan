"""Cached public download counts for the published SDK, plus POAScan's own request totals.

npm (api.npmjs.org last-week and last-month) and PyPI (pypistats.org recent) are fetched every few hours
and stored. A request never waits on a fetch. A failed fetch keeps the last good value. No visitor data
is sent or stored. API request totals come from visits.py (daily language and version only).
"""
import json, logging, os, threading, time, urllib.error, urllib.parse, urllib.request

from . import db
from . import visits as VS

log = logging.getLogger("sdkusage")

UA = "POAScan/1 (+https://poascan.io/about)"
TTL_S = int(os.environ.get("POASCAN_SDK_STATS_TTL", str(4 * 3600)))
TIMEOUT = 10
MAX_BYTES = 50_000
BLOB = "sdk_usage"
HOSTS = frozenset(("api.npmjs.org", "pypistats.org"))
NPM_WEEK = "https://api.npmjs.org/downloads/point/last-week/%40poascan%2Fsdk"
NPM_MONTH = "https://api.npmjs.org/downloads/point/last-month/%40poascan%2Fsdk"
PYPI_RECENT = "https://pypistats.org/api/packages/poascan/recent"
ENABLED = os.environ.get("POASCAN_SDK_STATS", "1") == "1"

_lock = threading.Lock()
_state = dict(npm_week=None, npm_month=None, pypi_week=None, pypi_month=None, fetched_at=None, ok_ts=None, err=None)

def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None

def _https(url):
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" and u.hostname in HOSTS

def _get(url, opener=None):
    if not _https(url): raise ValueError("host")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    r = (opener or urllib.request.urlopen)(req, timeout=TIMEOUT)
    with r:
        raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES: raise ValueError("too large")
    return json.loads(raw)

def _npm_n(d):
    if not isinstance(d, dict) or not isinstance(d.get("downloads"), int) or d["downloads"] < 0: raise ValueError("shape")
    return d["downloads"]

def _pypi(d):
    data = d.get("data") if isinstance(d, dict) else None
    if not isinstance(data, dict): raise ValueError("shape")
    week, month = data.get("last_week"), data.get("last_month")
    if week is not None and (not isinstance(week, int) or week < 0): raise ValueError("shape")
    if month is not None and (not isinstance(month, int) or month < 0): raise ValueError("shape")
    return week, month

def _load_blob():
    try:
        obj, ts = db.get_blob(BLOB)
    except Exception:
        return
    if not isinstance(obj, dict) or not ts: return
    with _lock:
        if _state["ok_ts"]: return
        for k in ("npm_week", "npm_month", "pypi_week", "pypi_month"):
            v = obj.get(k)
            if isinstance(v, int) and v >= 0: _state[k] = v
        _state["ok_ts"] = int(obj.get("ok_ts") or ts)
        _state["fetched_at"] = obj.get("fetched_at") or _iso(_state["ok_ts"])
        _state["err"] = None

def _save():
    with _lock: snap = dict(_state)
    try:
        db.put_blob(BLOB, {k: snap[k] for k in ("npm_week", "npm_month", "pypi_week", "pypi_month", "fetched_at", "ok_ts")})
    except Exception as e:
        log.warning("sdk usage store: %s", type(e).__name__)

def refresh(opener=None, now=None):
    """One pass over the registry APIs. Never raises. Partial success keeps earlier good fields."""
    now = time.time() if now is None else now
    err = None
    got = {}
    try: got["npm_week"] = _npm_n(_get(NPM_WEEK, opener))
    except Exception as e: err = "npm_week:" + (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__)
    try: got["npm_month"] = _npm_n(_get(NPM_MONTH, opener))
    except Exception as e:
        e2 = "npm_month:" + (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__)
        err = (err + "," + e2) if err else e2
    try:
        w, m = _pypi(_get(PYPI_RECENT, opener)); got["pypi_week"], got["pypi_month"] = w, m
    except Exception as e:
        e2 = "pypi:" + (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__)
        err = (err + "," + e2) if err else e2
    with _lock:
        if got:
            _state.update({k: v for k, v in got.items() if v is not None})
            _state["ok_ts"] = now
            _state["fetched_at"] = _iso(now)
        _state["err"] = err
    if got: _save()
    return "ok" if not err else (err if not got else "partial:" + err)

def usage():
    """Public additive sdk.usage shape. Missing registry figures are null; api_requests_7d is always an int."""
    with _lock: s = dict(_state)
    return dict(npm_week=s["npm_week"], pypi_week=s["pypi_week"], api_requests_7d=VS.sdk_requests_7d(),
                npm_month=s["npm_month"], pypi_month=s["pypi_month"], fetched_at=s["fetched_at"])

def reset():
    """Tests: drop in-memory state (does not delete the blob)."""
    with _lock:
        _state.update(npm_week=None, npm_month=None, pypi_week=None, pypi_month=None, fetched_at=None, ok_ts=None, err=None)

def _loop():
    while True:
        try: refresh()
        except Exception as e: log.warning("sdk usage refresh: %s", type(e).__name__)
        time.sleep(max(60, TTL_S))

def start():
    """Load the last good copy, then refresh in the background when stats are enabled and the indexer is on."""
    try: _load_blob()
    except Exception as e: log.warning("sdk usage load: %s", type(e).__name__)
    if not ENABLED: return
    if os.environ.get("POASCAN_INDEXER", "1") != "1": return
    threading.Thread(target=_loop, daemon=True, name="sdkusage").start()
