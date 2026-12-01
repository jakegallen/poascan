"""PoA Domains mint feed (1.26.445): one background poller for poadomains.link /v1/activity.

Cache-first. Short timeouts. No prices, escrow, or payment fields are kept. The Games
catalog does not list this app; the Apps Domains tab does. Not part of /api/health core.
"""
import json, logging, os, threading, time, urllib.error, urllib.parse, urllib.request
from html import escape as E

log = logging.getLogger("poascan")

ACTIVITY = "https://poadomains.link/v1/activity"
HOST = "poadomains.link"
PATH = "/v1/activity"
UA = "POAScan-domains/1.0 (+https://poascan.io; read-only)"
POLL_S = 90
TIMEOUT_S = 5
LIMIT = 500
KEEP = 500
STALE_AFTER_S = 180
MINT_VERB = "Registered"
MINT_KIND = "receipt"
MINT_CAT = "domain"

_lock = threading.Lock()
_state = dict(items=[], fetched_at=0, ok_at=0, error=None, sequence=0, next_url=None)
_started = [False]


def _allow(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme == "https" and u.netloc == HOST and u.path == PATH


def _list_url(since_seq=None, since_ms=None, limit=LIMIT):
    q = {"category": MINT_CAT, "sort": "newest", "limit": str(int(limit))}
    if since_seq is not None:
        q["sinceSequence"] = str(int(since_seq))
    if since_ms is not None:
        q["sinceMs"] = str(int(since_ms))
    return ACTIVITY + "?" + urllib.parse.urlencode(q)


def _name_url(name, given=""):
    want_path = "/d/" + urllib.parse.quote(name, safe="")
    if given:
        try:
            u = urllib.parse.urlparse(given)
        except ValueError:
            u = None
        if u and u.scheme == "https" and u.netloc == HOST and u.path.rstrip("/") == want_path.rstrip("/"):
            return given
    return "https://poadomains.link" + want_path


def _withheld(it):
    blob = " ".join(str(it.get(k) or "") for k in ("name", "detail", "label", "id"))
    return "WITHHELD" in blob.upper() or "PUBLIC_RECORD_WITHHELD" in blob.upper()


def _mint(it):
    if not isinstance(it, dict):
        return None
    if (it.get("verb") or "") != MINT_VERB:
        return None
    if (it.get("category") or MINT_CAT) != MINT_CAT:
        return None
    if (it.get("kind") or MINT_KIND) != MINT_KIND:
        return None
    name = str(it.get("name") or "").strip()
    if not name or _withheld(it):
        return None
    try:
        ts = int(it.get("atMs") or 0) // 1000
    except (TypeError, ValueError):
        ts = 0
    if not ts and it.get("atIso"):
        from .ui import iso_ts
        ts = int(iso_ts(it["atIso"]) or 0)
    try:
        seq = int(it.get("sequence") or 0)
    except (TypeError, ValueError):
        seq = 0
    mid = str(it.get("id") or "") or f"{seq}:{name}:{ts}"
    owner = str(it.get("actor") or "").strip()
    return dict(id=mid, name=name, owner=owner, ts=ts, url=_name_url(name, str(it.get("url") or "")), sequence=seq)


def ingest(payload, incremental=False):
    """Merge a parsed activity document into the cache. Returns the number of mints accepted."""
    if not isinstance(payload, dict):
        raise ValueError("activity payload must be an object")
    rows = payload.get("items")
    if not isinstance(rows, list):
        rows = []
    mints = [m for m in (_mint(it) for it in rows) if m]
    nxt = payload.get("nextPollUrl")
    if isinstance(nxt, str) and _allow(nxt):
        next_url = nxt
    else:
        next_url = None
    try:
        seq = int(payload.get("sequence") or 0)
    except (TypeError, ValueError):
        seq = 0
    with _lock:
        if incremental:
            by_id = {it["id"]: it for it in _state["items"]}
            for m in mints:
                by_id[m["id"]] = m
            items = list(by_id.values())
        else:
            items = mints
        items.sort(key=lambda it: (-int(it.get("ts") or 0), -int(it.get("sequence") or 0), it.get("name") or ""))
        if len(items) > KEEP:
            items = items[:KEEP]
        now = time.time()
        _state["items"] = items
        _state["fetched_at"] = now
        _state["ok_at"] = now
        _state["error"] = None
        if seq:
            _state["sequence"] = max(int(_state.get("sequence") or 0), seq)
        if next_url:
            _state["next_url"] = next_url
        elif _state["sequence"]:
            _state["next_url"] = _list_url(since_seq=_state["sequence"])
        return len(mints)


def reset():
    with _lock:
        _state.update(items=[], fetched_at=0, ok_at=0, error=None, sequence=0, next_url=None)


def snapshot():
    with _lock:
        items = list(_state["items"])
        ok_at = float(_state.get("ok_at") or 0)
        err = _state.get("error")
        fetched = float(_state.get("fetched_at") or 0)
        seq = int(_state.get("sequence") or 0)
    stale = bool(ok_at and (time.time() - ok_at) > STALE_AFTER_S)
    return dict(items=items, ok_at=ok_at, fetched_at=fetched, error=err, sequence=seq, stale=stale, n=len(items))


def page(limit=20, offset=0):
    snap = snapshot()
    items = snap["items"]
    total = len(items)
    off = max(0, int(offset or 0))
    lim = max(1, min(200, int(limit or 20)))
    if total and off >= total:
        off = (total - 1) // lim * lim
    return items[off:off + lim], total, off, snap


def public_json(limit=20, offset=0):
    rows, total, off, snap = page(limit, offset)
    return dict(
        official=False,
        official_note="Community name directory, not official naming.",
        source="poadomains.link",
        fetched_at=int(snap["ok_at"] or 0) or None,
        stale=bool(snap["stale"]),
        total=total,
        limit=limit,
        offset=off,
        items=[dict(name=it["name"], owner=it.get("owner") or "", ts=it.get("ts") or 0,
                    url=it.get("url") or "", sequence=it.get("sequence") or 0) for it in rows],
    )


def _fetch(url):
    if not _allow(url):
        raise ValueError("blocked activity URL")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8"))


def poll(force_full=False):
    """One fetch. Never raises to the caller of start(). Returns accepted mint count or None on failure."""
    with _lock:
        nxt = _state.get("next_url")
        seq = int(_state.get("sequence") or 0)
        have = bool(_state.get("items"))
    incremental = bool(have and seq and not force_full)
    url = nxt if (incremental and nxt and _allow(nxt)) else _list_url(since_seq=(seq if incremental else None))
    try:
        payload = _fetch(url)
        n = ingest(payload, incremental=incremental)
        return n
    except Exception as e:
        log.warning("domains poll failed: %s", type(e).__name__)
        with _lock:
            _state["fetched_at"] = time.time()
            _state["error"] = type(e).__name__
        return None


def _loop():
    # First pass immediately so a fresh boot is not empty for a full interval.
    poll(force_full=True)
    while True:
        time.sleep(POLL_S)
        poll()


def start():
    if os.environ.get("POASCAN_INDEXER", "1") != "1":
        return
    if _started[0]:
        return
    _started[0] = True
    threading.Thread(target=_loop, daemon=True, name="domains-poll").start()
