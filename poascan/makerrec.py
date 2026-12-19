"""1.26.464: a swap maker's record, from minepoa's keyless GET /api/swaps/maker/<poa1 address> (Dec 9 2026).

The read is 10 closes of counts: release_rate_10c (null when nothing resolved), released, lapsed_unsigned, resolved, unreceipted
offers and window_epochs. POAScan never reads it per row. Pages render what is cached and a small script (static/mrec.js)
asks POAScan's own /api/v1/swaps/maker/<address> for the rest, one maker at a time. That route reads this cache first
(10 minutes fresh), then makes at most one budgeted minepoa read per address. minepoa answers 503 with Retry-After right
after a restart: the wait is honoured (30 s at least, per address) and the last good copy keeps showing, tagged stale.
A crawler's page view never triggers a read."""
import threading, time
from html import escape as E
from . import indexer as I

FRESH_S = 600           # a cached record younger than this is served without a read
KEEP_S = 7 * 86400      # a last good copy is kept (and shown as stale) this long
RETRY_MIN_S = 30        # the least wait after a failed or 503 read of one address
MAX_ENTRIES = 2048
ADDR_RX = I.ADDR_ID
_lock = threading.Lock()
_cache = {}      # addr -> (doc, read_at)
_wait = {}       # addr -> not before (unix s)
_inflight = set()

# minepoa's names (Dec 9 2026) first, then the plain ones. POAScan serves the plain ones.
SRC = {"released": ("released_10c", "released"), "lapsed_unsigned": ("lapsed_unsigned_10c", "lapsed_unsigned"),
       "resolved": ("takes_resolved_10c", "resolved"), "unreceipted_offers": ("offers_unreceipted_10c", "unreceipted_offers"),
       "other": ("other_10c", "other"), "released_all_time": ("released_all_time",)}
COUNTS = tuple(SRC)
ORIGINS = (("hosted", "hosted"), ("node", "node"), ("self_custody", "sc"))

def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

def _rate(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)): return None
    return float(v) if v == v and 0 <= v <= 100 else None

def _pick(d, names):
    for n in names:
        if n in d: return d[n]
    return None

def _window(v):
    """[first epoch, last epoch] as two ints, else None."""
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in v): return [v[0], v[1]]
    return None

def _origins(v):
    """by_origin: {hosted, node, self_custody} each {released, lapsed_unsigned, other}; minepoa calls self custody sc."""
    if not isinstance(v, dict): return None
    out = {}
    for ours, theirs in ORIGINS:
        o = v.get(ours, v.get(theirs))
        if isinstance(o, dict): out[ours] = {k: _count(o.get(k)) for k in ("released", "lapsed_unsigned", "other")}
    return out or None

def parse(raw, addr=None):
    """The record POAScan serves: release_rate_10c (null when nothing resolved), released, lapsed_unsigned, resolved,
    unreceipted_offers, other, released_all_time, window_epochs ([first, last]), by_origin and as_of. A missing or malformed
    field is null, never 0. None when the body is not an object."""
    if not isinstance(raw, dict): return None
    a = next((raw[k] for k in ("addr", "maker", "address") if isinstance(raw.get(k), str) and raw[k]), addr)
    out = dict(address=a, release_rate_10c=_rate(_pick(raw, ("release_rate_10c", "release_rate"))))
    for k, names in SRC.items(): out[k] = _count(_pick(raw, names))
    out["window_epochs"] = _window(raw.get("window_epochs"))
    out["by_origin"] = _origins(raw.get("by_origin"))
    ao = raw.get("as_of")
    out["as_of"] = ao if isinstance(ao, (str, int)) and not isinstance(ao, bool) else None
    return out

def _empty(addr):
    return dict(address=addr, release_rate_10c=None, window_epochs=None, by_origin=None, as_of=None, **{k: None for k in COUNTS})

def peek(addr):
    """(record or None, read_at or None) from the cache only. No read, ever."""
    with _lock: hit = _cache.get(addr)
    if not hit or time.time() - hit[1] >= KEEP_S: return None, None
    return hit

def read(addr, fetch=True):
    """(record or None, read_at or None, stale, retry_s). record is a fresh or last good copy; stale is true when it is older
    than FRESH_S; retry_s is how long a failed read asks the caller to wait (0 when none). Never raises."""
    now = time.time()
    doc, at = peek(addr)
    if doc is not None and now - at < FRESH_S: return doc, at, False, 0
    with _lock:
        wait = _wait.get(addr, 0) - now
        busy = addr in _inflight
    if not fetch or I.crawler() or busy or wait > 0 or not ADDR_RX.match(addr or ""):
        return doc, at, doc is not None, max(0, int(wait) + 1) if wait > 0 else 0
    with _lock: _inflight.add(addr)
    try:
        try:
            raw = I.fetch_ondemand("/api/swaps/maker/" + addr, I.MAKER_EP, addr)
            new = parse(raw, addr)
            if new is None: raise I.Busy("unreadable maker record", RETRY_MIN_S)
        except I.Missing:
            new = _empty(addr)   # minepoa knows no offers for this address: nothing resolved
        t = time.time()
        with _lock:
            if len(_cache) >= MAX_ENTRIES:
                for k in sorted(_cache, key=lambda k: _cache[k][1])[:MAX_ENTRIES // 8]: _cache.pop(k, None)
            _cache[addr] = (new, t); _wait.pop(addr, None)
        return new, t, False, 0
    except I.Busy as e:
        w = max(RETRY_MIN_S, int(getattr(e, "retry", None) or 0))
        with _lock: _wait[addr] = time.time() + w
        return doc, at, doc is not None, w
    except Exception:
        with _lock: _wait[addr] = time.time() + RETRY_MIN_S
        return doc, at, doc is not None, RETRY_MIN_S
    finally:
        with _lock: _inflight.discard(addr)

def api(addr, fetch=True):
    """The /api/v1/swaps/maker/<address> body, or (None, retry_s) when nothing is known and the read failed."""
    doc, at, stale, retry = read(addr, fetch)
    if doc is None: return None, retry
    return dict(doc, address=addr, read_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(at))), stale=bool(stale),
                window="10 closes", source="minepoa.com/api/swaps/maker"), retry

# ---------------- display ----------------
NONE_TXT = "No resolved takes"

def pct(rate):
    """83% from a rate (0 to 1; a value above 1 is already a percent). Whole percent, 0.5 rounds up."""
    if rate is None: return None
    v = rate * 100 if rate <= 1 else rate
    return f"{int(v + 0.5)}%"

def _n(v): return f"{v:,}" if isinstance(v, int) else "···"

def _cell(doc, f, chips=False):
    """The text of one data-mf slot of the record, from a record or None (unread). In chips a count that is unknown is empty
    (the slot hides); in the figure rows it reads ···."""
    if doc is None: return "" if chips and f != "rate" else "···"
    if f == "rate": return pct(doc.get("release_rate_10c")) or NONE_TXT
    key = {"released": "released", "lapsed_unsigned": "lapsed_unsigned", "unreceipted_offers": "unreceipted_offers"}.get(f)
    if key is None: return "···"
    v = doc.get(key)
    if not isinstance(v, int): return "" if chips else "···"
    return f"{v:,} " + {"released": "released", "lapsed_unsigned": "lapsed unsigned", "unreceipted_offers": "unreceipted"}[f] if chips else f"{v:,}"

def html(addr, mode="rate"):
    """One maker's record as markup the script can fill. mode rate: the release rate alone (table rows). mode chips: rate and
    the three counts inline (offer detail). mode kv: four figures (address page). Served from the cache; ready is 1 when a
    copy rendered, else the script fills the slots."""
    doc, at = peek(addr)
    head = f'data-maker="{E(addr)}" data-ready="{"1" if doc is not None else "0"}"'
    def slot(f, cls="", tag="span", chips=False):
        return f'<{tag}{" class=" + chr(34) + cls + chr(34) if cls else ""} data-mf="{f}">{E(_cell(doc, f, chips))}</{tag}>'
    if mode == "rate":
        return f'<span class="mrec" data-mode="rate" {head}>{slot("rate")}</span>'
    if mode == "chips":
        return (f'<span class="mrec" data-mode="chips" {head}>{slot("rate", "mrate")} '
                f'{slot("released", "tag ok", chips=True)} {slot("lapsed_unsigned", "tag warn", chips=True)} {slot("unreceipted_offers", "tag", chips=True)}</span>')
    figs = [("Release rate", "rate"), ("Released", "released"), ("Lapsed unsigned", "lapsed_unsigned"), ("Unreceipted", "unreceipted_offers")]
    body = "".join(f'<div><span class="lbl">{E(l)}</span>{slot(f, "num", "b")}</div>' for l, f in figs)
    return f'<div class="mrec kit-figs" data-mode="kv" {head}>{body}</div>'
