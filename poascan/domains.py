"""PoA Domains mint feed (1.26.445): one background poller for poadomains.link /v1/activity.

1.26.448: a name directory from a trimmed /v1/state copy (name, owner, rights, last event time only,
refreshed every 30 minutes with a bounded read), and a single-name lookup through /v1/resolve (cached per
name, rate capped). Treasury issues and transfers are in the directory, so names issued by the treasury show
even though they never had a Registered receipt. Recently minted stays Registered only.

Cache-first. Short timeouts. No prices, escrow, or payment fields are kept. The Games
catalog does not list this app; the Apps Domains tab does. Not part of /api/health core.
"""
import json, logging, os, re, threading, time, urllib.error, urllib.parse, urllib.request
from html import escape as E

log = logging.getLogger("poascan")

ACTIVITY = "https://poadomains.link/v1/activity"
HOST = "poadomains.link"
PATH = "/v1/activity"
HOLDERS = "https://maximusmaximus.github.io/poa-domains/registry/holders.json"
HOLDERS_HOST = "maximusmaximus.github.io"
HOLDERS_PATH = "/poa-domains/registry/holders.json"
UA = "POAScan-domains/1.0 (+https://poascan.io; read-only)"
STATE = "https://poadomains.link/v1/state"
STATE_PATH = "/v1/state"
RESOLVE = "https://poadomains.link/v1/resolve"
RESOLVE_PATH = "/v1/resolve"
STATE_POLL_S = 1800        # the state document is about 6 MB; 30 minutes keeps poadomains.link load light
STATE_TIMEOUT_S = 25
STATE_MAX_BYTES = 24 * 1024 * 1024
STATE_STALE_AFTER_S = 2 * 3600
RESOLVE_TIMEOUT_S = 4
RESOLVE_TTL_S = 600
RESOLVE_MISS_TTL_S = 120
RESOLVE_PER_MIN = 20       # upstream /v1/resolve calls per minute, all visitors together
RESOLVE_KEEP = 500
NAME_MAX = 64
OFFICIAL_NOTE = "Community name directory, not official PoA naming."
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
# Directory from /v1/state: name -> dict(name, owner, rights, ts). No prices, escrow, checkout or balances.
_dir = dict(names={}, owners={}, transfers=[], sequence=0, ok_at=0, fetched_at=0, error=None)
TRANSFERS_KEEP = 2000   # 1.26.451: newest name transfers kept from /v1/state history (name, from, to, time only; never an amount)
_ADDR = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_resolved = {}             # name -> (stored_at, row or None)
_resolve_calls = []        # monotonic times of recent upstream resolve calls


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


def _allow_state(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme == "https" and u.netloc == HOST and u.path == STATE_PATH and not u.query


def _allow_resolve(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if not (u.scheme == "https" and u.netloc == HOST and u.path == RESOLVE_PATH):
        return False
    q = urllib.parse.parse_qs(u.query)
    return list(q) == ["name"] and len(q["name"]) == 1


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
        _dir.update(names={}, owners={}, transfers=[], sequence=0, ok_at=0, fetched_at=0, error=None)
        _resolved.clear()
        del _resolve_calls[:]


# ---- directory (trimmed /v1/state) and lookup (/v1/resolve) ----

def clean_name(raw):
    """A lookup name as typed: trimmed, lowercased, a trailing .poa dropped. '' when it cannot be a name."""
    n = str(raw or "").strip()
    if n.lower().endswith(".poa"):
        n = n[:-4]
    n = n.strip().lower()
    if not n or len(n) > NAME_MAX or any(c in n for c in "/?#&=%\\ \t\r\n<>\"'"):
        return ""
    if any(ord(c) < 32 for c in n):
        return ""
    return n


def _row(name, deed, ts=0):
    if not isinstance(deed, dict):
        return None
    owner = str(deed.get("owner") or "").strip()
    if not name or not owner or deed.get("retired") or "WITHHELD" in name.upper():
        return None
    rights = deed.get("rights") if isinstance(deed.get("rights"), dict) else {}
    kind = str(rights.get("kind") or "").strip().lower() or "unknown"
    return dict(name=name, owner=owner, rights=kind, ts=int(ts or 0), url=_name_url(name))


def ingest_state(payload):
    """Trim a /v1/state document to {name, owner, rights, ts} rows and swap it in. Prices, escrow, checkout,
    balances, credits, offers and bids are never read. Returns the number of names kept."""
    if not isinstance(payload, dict):
        raise ValueError("state payload must be an object")
    st = payload.get("state")
    if not isinstance(st, dict):
        raise ValueError("state payload has no state object")
    names = st.get("names") if isinstance(st.get("names"), dict) else {}
    deeds = st.get("deeds") if isinstance(st.get("deeds"), dict) else {}
    last = {}
    xfers = []
    hist = payload.get("history")
    if isinstance(hist, list):
        for h in hist:
            if not isinstance(h, dict):
                continue
            n = h.get("name")
            try:
                t = int(h.get("time") or 0)
            except (TypeError, ValueError):
                t = 0
            if isinstance(n, str) and t > last.get(n, 0):
                last[n] = t
            if h.get("action") == "transfer" and isinstance(n, str) and n.strip() and "WITHHELD" not in n.upper():
                fr, to = str(h.get("actor") or ""), str(h.get("recipient") or "")
                if _ADDR.match(fr) and _ADDR.match(to) and fr != to:
                    xfers.append(dict(name=n.strip()[:NAME_MAX], frm=fr, to=to, ts=t))
    xfers.sort(key=lambda x: (-x["ts"], x["name"]))
    xfers = xfers[:TRANSFERS_KEEP]
    rows, owners = {}, {}
    for key, nv in names.items():
        if not isinstance(nv, dict):
            continue
        name = str(nv.get("name") or key or "").strip()
        r = _row(name, deeds.get(nv.get("activeId") or ""), last.get(name, 0))
        if not r:
            continue
        rows[name] = r
        owners.setdefault(r["owner"], []).append(name)
    for v in owners.values():
        v.sort()
    try:
        seq = int(st.get("sequence") or 0)
    except (TypeError, ValueError):
        seq = 0
    now = time.time()
    with _lock:
        if seq and seq < int(_dir.get("sequence") or 0):
            _dir["fetched_at"] = now
            return len(_dir["names"])   # never step back to an older registry copy
        _dir.update(names=rows, owners=owners, transfers=xfers, sequence=seq, ok_at=now, fetched_at=now, error=None)
    return len(rows)


def directory_snapshot():
    with _lock:
        ok_at = float(_dir.get("ok_at") or 0)
        return dict(n=len(_dir["names"]), owners=len(_dir["owners"]), sequence=int(_dir.get("sequence") or 0),
                    ok_at=ok_at, error=_dir.get("error"),
                    stale=bool(ok_at and (time.time() - ok_at) > STATE_STALE_AFTER_S))


def names_for(owner):
    """Names this address owns in the directory cache, sorted. Empty when unknown or not loaded."""
    owner = str(owner or "").strip()
    with _lock:
        return [dict(_dir["names"][n]) for n in _dir["owners"].get(owner, []) if n in _dir["names"]]


def search(q="", owner="", limit=20, offset=0):
    """Directory rows: by owner, or names containing q (exact match first), else every name A to Z."""
    q = clean_name(q) if q else ""
    owner = str(owner or "").strip()
    with _lock:
        if owner:
            rows = [dict(_dir["names"][n]) for n in _dir["owners"].get(owner, []) if n in _dir["names"]]
        elif q:
            rows = [dict(r) for n, r in _dir["names"].items() if q in n]
            rows.sort(key=lambda r: (r["name"] != q, not r["name"].startswith(q), len(r["name"]), r["name"]))
        else:
            rows = [dict(_dir["names"][n]) for n in sorted(_dir["names"])]
    total = len(rows)
    lim = max(1, min(200, int(limit or 20)))
    off = max(0, int(offset or 0))
    if total and off >= total:
        off = (total - 1) // lim * lim
    return rows[off:off + lim], total, off


def transfers(limit=20, offset=0):
    """1.26.451: name transfers from the registry history, newest first: name, from, to, time (never an amount)."""
    with _lock:
        rows = [dict(r, url=_name_url(r["name"])) for r in _dir.get("transfers") or []]
    total = len(rows)
    lim = max(1, min(200, int(limit or 20)))
    off = max(0, int(offset or 0))
    if total and off >= total:
        off = (total - 1) // lim * lim
    return rows[off:off + lim], total, off


def top_owners(limit=20, offset=0):
    """1.26.451: owners by names held in the directory cache (most first, then address A to Z). Counts only."""
    with _lock:
        rows = [(o, len([n for n in v if n in _dir["names"]])) for o, v in _dir["owners"].items()]
    rows = [r for r in rows if r[1] > 0]
    rows.sort(key=lambda r: (-r[1], r[0]))
    total = len(rows)
    lim = max(1, min(200, int(limit or 20)))
    off = max(0, int(offset or 0))
    if total and off >= total:
        off = (total - 1) // lim * lim
    return [dict(owner=o, names=n, rank=off + i + 1) for i, (o, n) in enumerate(rows[off:off + lim])], total, off


def _resolve_budget():
    now = time.monotonic()
    with _lock:
        while _resolve_calls and now - _resolve_calls[0] > 60:
            _resolve_calls.pop(0)
        if len(_resolve_calls) >= RESOLVE_PER_MIN:
            return False
        _resolve_calls.append(now)
        return True


def _resolve_doc(doc, name):
    if not isinstance(doc, dict):
        return None
    deed = doc.get("deed")
    if not isinstance(deed, dict):
        return None
    got = str(doc.get("name") or deed.get("name") or "").strip()
    if got.lower() != name:
        return None
    return _row(got, deed, 0)


def lookup(raw):
    """One name. Returns dict(name, found, row, source, stale). source is resolve, directory or none.
    Cache-first: a recent resolve answer, then a live /v1/resolve inside the rate cap, then the directory."""
    name = clean_name(raw)
    if not name:
        return dict(name="", found=False, row=None, source="none", stale=False)
    now = time.time()
    with _lock:
        hit = _resolved.get(name)
        d_row = _dir["names"].get(name)
        d_ok = float(_dir.get("ok_at") or 0)
    if hit and now - hit[0] < (RESOLVE_TTL_S if hit[1] else RESOLVE_MISS_TTL_S):
        return dict(name=name, found=bool(hit[1]), row=dict(hit[1]) if hit[1] else None, source="resolve", stale=False)
    if _resolve_budget():
        url = RESOLVE + "?" + urllib.parse.urlencode({"name": name})
        try:
            doc = _fetch(url, allow=_allow_resolve, kind="resolve", timeout=RESOLVE_TIMEOUT_S)
            row = _resolve_doc(doc, name)
            if row and d_row and d_row.get("ts"):
                row["ts"] = d_row["ts"]
            with _lock:
                if len(_resolved) >= RESOLVE_KEEP:
                    for k in sorted(_resolved, key=lambda k: _resolved[k][0])[:RESOLVE_KEEP // 4]:
                        _resolved.pop(k, None)
                _resolved[name] = (now, row)
            return dict(name=name, found=bool(row), row=dict(row) if row else None, source="resolve", stale=False)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                with _lock:
                    _resolved[name] = (now, None)
                return dict(name=name, found=False, row=None, source="resolve", stale=False)
            log.warning("domains resolve failed: HTTP %s", e.code)
        except Exception as e:
            log.warning("domains resolve failed: %s", type(e).__name__)
    if hit:
        return dict(name=name, found=bool(hit[1]), row=dict(hit[1]) if hit[1] else None, source="resolve", stale=True)
    stale = bool(not d_ok or now - d_ok > STATE_STALE_AFTER_S)
    if d_row:
        return dict(name=name, found=True, row=dict(d_row), source="directory", stale=stale)
    return dict(name=name, found=False, row=None, source="directory" if d_ok else "none", stale=stale or not d_ok)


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
        d_n, d_o = len(_dir["names"]), len(_dir["owners"])
        have_dir = bool(_dir.get("ok_at")) and d_n > 0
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
    if have_dir:   # 1.26.448: the live registry copy is the authority; the holders mirror ran 1,199 sequences behind
        return dict(memos=d_n, agents=d_o, last=last, series=[])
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


def public_json(limit=20, offset=0, name="", owner="", q=""):
    if name or owner or q:
        return directory_json(limit=limit, offset=offset, name=name, owner=owner, q=q)
    rows, total, off, snap = page(limit, offset)
    return dict(
        official=False,
        official_note=OFFICIAL_NOTE,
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


def directory_json(limit=20, offset=0, name="", owner="", q=""):
    """?name= is one lookup (resolve, cache-first). ?owner= and ?q= read the trimmed /v1/state directory."""
    d = directory_snapshot()
    out = dict(official=False, official_note=OFFICIAL_NOTE, source="poadomains.link",
               directory=dict(names=d["n"], owners=d["owners"], sequence=d["sequence"] or None,
                              fetched_at=int(d["ok_at"]) or None, stale=d["stale"]))
    if name:
        lk = lookup(name)
        r = lk["row"]
        out.update(name=lk["name"] or None, found=lk["found"], lookup_source=lk["source"], stale=lk["stale"],
                   result=(dict(name=r["name"], owner=r["owner"], rights=r["rights"], url=r["url"]) if r else None))
        return out
    rows, total, off = search(q=q, owner=owner, limit=limit, offset=offset)
    out.update(owner=owner or None, q=clean_name(q) or None, total=total, limit=limit, offset=off, stale=d["stale"],
               items=[dict(name=r["name"], owner=r["owner"], rights=r["rights"], ts=r.get("ts") or 0, url=r["url"])
                      for r in rows])
    return out


def _fetch(url, allow=_allow, kind="activity", timeout=TIMEOUT_S, max_bytes=None):
    if not allow(url):
        raise ValueError("blocked %s URL" % kind)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if max_bytes:
            raw = r.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError("%s document too large" % kind)
        else:
            raw = r.read()
    return json.loads(raw.decode("utf-8"))


def poll_state():
    """One /v1/state read, trimmed on ingest. The cache is kept on failure. Returns the name count or None."""
    try:
        payload = _fetch(STATE, allow=_allow_state, kind="state", timeout=STATE_TIMEOUT_S, max_bytes=STATE_MAX_BYTES)
        n = ingest_state(payload)
        del payload
        return n
    except Exception as e:
        log.warning("domains state poll failed: %s", type(e).__name__)
        with _lock:
            _dir["fetched_at"] = time.time()
            _dir["error"] = type(e).__name__
        return None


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
    poll_state()
    waited = 0
    state_waited = 0
    while True:
        time.sleep(POLL_S)
        poll()
        waited += POLL_S
        state_waited += POLL_S
        if waited >= HOLDERS_POLL_S:
            waited = 0
            poll_holders()
        if state_waited >= STATE_POLL_S:
            state_waited = 0
            poll_state()


def start():
    if os.environ.get("POASCAN_INDEXER", "1") != "1":
        return
    if _started[0]:
        return
    _started[0] = True
    threading.Thread(target=_loop, daemon=True, name="domains-poll").start()
