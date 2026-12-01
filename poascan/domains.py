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
HOLDERS = "https://maximusmaximus.github.io/poa-domains/registry/holders.json"
HOLDERS_HOST = "maximusmaximus.github.io"
HOLDERS_PATH = "/poa-domains/registry/holders.json"
UA = "POAScan-domains/1.0 (+https://poascan.io; read-only)"
POLL_S = 90
HOLDERS_POLL_S = 600
TIMEOUT_S = 5
LIMIT = 500
KEEP = 500
STALE_AFTER_S = 180
MINT_VERB = "Registered"
MINT_KIND = "receipt"
MINT_CAT = "domain"

_lock = threading.Lock()
_state = dict(items=[], fetched_at=0, ok_at=0, error=None, sequence=0, next_url=None,
              holders_names=set(), holders_owners=set(), holders_ok=0, holders_error=None)
_started = [False]


def _allow(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme == "https" and u.netloc == HOST and u.path == PATH


def _allow_holders(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme == "https" and u.netloc == HOLDERS_HOST and u.path == HOLDERS_PATH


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
        was_empty = not _state["items"]
        items.sort(key=lambda it: (-int(it.get("ts") or 0), -int(it.get("sequence") or 0), it.get("name") or ""))
        if len(items) > KEEP:
            items = items[:KEEP]
        now = time.time()
        _state["items"] = items
        first_ready = was_empty and bool(items)
        _state["fetched_at"] = now
        _state["ok_at"] = now
        _state["error"] = None
        if seq:
            _state["sequence"] = max(int(_state.get("sequence") or 0), seq)
        if next_url:
            _state["next_url"] = next_url
        elif _state["sequence"]:
            _state["next_url"] = _list_url(since_seq=_state["sequence"])
        n = len(mints)
    if first_ready:
        _note_feed_ready()
    return n



def feed_ready():
    """True once the mint cache holds at least one Registered name."""
    with _lock:
        return bool(_state["items"])


def _note_feed_ready():
    """The first successful mint ingest: drop any empty Domains HTML pins so the next view stores the feed."""
    try:
        from . import htmlcache as HC
        n = HC.drop_empty_domains_pins()
        if n:
            log.info("domains: dropped %d empty HTML pin(s) after the first mint cache fill", n)
    except Exception as ex:
        log.warning("domains: drop empty HTML pins failed (%s)", type(ex).__name__)


def reset():
    with _lock:
        _state.update(items=[], fetched_at=0, ok_at=0, error=None, sequence=0, next_url=None,
                      holders_names=set(), holders_owners=set(), holders_ok=0, holders_error=None)


def snapshot():
    with _lock:
        items = list(_state["items"])
        ok_at = float(_state.get("ok_at") or 0)
        err = _state.get("error")
        fetched = float(_state.get("fetched_at") or 0)
        seq = int(_state.get("sequence") or 0)
    stale = bool(ok_at and (time.time() - ok_at) > STALE_AFTER_S)
    return dict(items=items, ok_at=ok_at, fetched_at=fetched, error=err, sequence=seq, stale=stale, n=len(items))


def ingest_holders(payload):
    """Load unique names and owners from the public holders snapshot. Returns how many names were kept."""
    if not isinstance(payload, dict):
        raise ValueError("holders payload must be an object")
    rows = payload.get("holders")
    if not isinstance(rows, list):
        rows = []
    names, owners = set(), set()
    for it in rows:
        if not isinstance(it, dict):
            continue
        owner = str(it.get("owner") or "").strip()
        if owner:
            owners.add(owner)
        for key in ("roots", "subdomains"):
            vals = it.get(key) or []
            if not isinstance(vals, list):
                continue
            for n in vals:
                name = str(n or "").strip()
                if name and "WITHHELD" not in name.upper():
                    names.add(name)
    now = time.time()
    with _lock:
        _state["holders_names"] = names
        _state["holders_owners"] = owners
        _state["holders_ok"] = now
        _state["holders_error"] = None
    return len(names)


def stats():
    """Feat-card figures. Memos and Agents come from the holders snapshot unioned with the live mint cache,
    so a stale mirror still picks up newer Registered names. Last is the newest cached mint.
    Without a holders snapshot, memos and agents stay 0 so the card does not show a short activity window as a total."""
    with _lock:
        have = bool(_state.get("holders_ok"))
        names = set(_state.get("holders_names") or ())
        owners = set(_state.get("holders_owners") or ())
        items = list(_state.get("items") or [])
    if have:
        for it in items:
            if it.get("name"):
                names.add(it["name"])
            if it.get("owner"):
                owners.add(it["owner"])
    last = int(items[0]["ts"]) if items and items[0].get("ts") else 0
    return dict(memos=len(names) if have else 0, agents=len(owners) if have else 0, last=last, series=[])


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
        **{k: stats()[k] for k in ("memos", "agents", "last")},
        items=[dict(name=it["name"], owner=it.get("owner") or "", ts=it.get("ts") or 0,
                    url=it.get("url") or "", sequence=it.get("sequence") or 0) for it in rows],
    )


def _fetch(url, allow=_allow, kind="activity"):
    if not allow(url):
        raise ValueError("blocked %s URL" % kind)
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


def poll_holders():
    """One holders snapshot fetch. Cache is kept on failure. Returns the name count or None."""
    try:
        payload = _fetch(HOLDERS, allow=_allow_holders, kind="holders")
        return ingest_holders(payload)
    except Exception as e:
        log.warning("domains holders poll failed: %s", type(e).__name__)
        with _lock:
            _state["holders_error"] = type(e).__name__
        return None


def _loop():
    # First pass immediately so a fresh boot is not empty for a full interval.
    poll(force_full=True)
    poll_holders()
    waited = 0
    while True:
        time.sleep(POLL_S)
        poll()
        waited += POLL_S
        if waited >= HOLDERS_POLL_S:
            waited = 0
            poll_holders()


def start():
    if os.environ.get("POASCAN_INDEXER", "1") != "1":
        return
    if _started[0]:
        return
    _started[0] = True
    threading.Thread(target=_loop, daemon=True, name="domains-poll").start()
