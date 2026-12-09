"""0.8.0: swap take history and maker records. Read only: nothing here takes, signs, holds a key or pays.

POAScan keeps minepoa's per-offer `takes` and `take_path` on every swap row (GET /api/v1/swaps) and serves each maker's
10 close record at GET /api/v1/swaps/maker/<poa1 address>, cached, so you do not call minepoa yourself.

    c = Client()
    rows = c.scan.list_swaps(status="open", limit=20)
    t = swap_takes(rows[0])                      # {"known": True, "registered": 2, "released": 0, ..., "take_path": None}
    rec = c.scan.get_maker_record(rows[0]["maker"])
    rec["rate_label"]                            # "83%" or "No resolved takes" (never 0%)

get_maker_record keeps the last good record per address. A 503 or 429 with Retry-After is waited out by the client (up to
max_wait); when it still fails, the last good copy comes back with stale=True and retry_after_s, and the address is not asked
again until that wait is over. With no copy yet the error is raised."""
import re
import threading
import time

from . import errors as E

ADDR_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
MAKER_PATH = "/api/v1/swaps/maker/"
SWAPS_PATH = "/api/v1/swaps"
#: A cached record younger than this (seconds) is returned without a request. POAScan itself caches a maker for 10 minutes.
MAKER_FRESH_S = 300.0
#: The wait after a failed read that gave no Retry-After (minepoa asks for 30 s after a restart).
MAKER_RETRY_S = 30.0
#: A last good copy is kept this long (7 days) and at most this many addresses.
MAKER_KEEP_S = 7 * 24 * 3600.0
MAKER_MAX_ENTRIES = 512
#: The label for a maker with no resolved takes in the window ("No resolved takes"). Show it, never 0%.
NO_RESOLVED_TAKES = "No resolved takes"
#: The take paths a held or filled swap row can carry: hosted, node or self_custody.
TAKE_PATHS = ("hosted", "node", "self_custody")
_TAKE_KEYS = ("registered", "released", "lapsed_unsigned", "other", "pending")


def _count(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float) and v == int(v) and v >= 0:
        return int(v)
    return None


def _ts(v):
    n = _count(v)
    return n if n else None


def swap_takes(row):
    """The take history of one swap row, normalized. Missing is unknown, never 0:
    {"known": False, ...all None} when the row carries no `takes`; otherwise the five counts as ints (None for one the row
    leaves out), last_take_ts (unix seconds, None when nobody has taken it) and take_path ("hosted", "node", "self_custody" or None).
    take_path is only on held and filled rows, and only when the node publishes it."""
    r = row if isinstance(row, dict) else {}
    t = r.get("takes") if isinstance(r.get("takes"), dict) else None
    out = {"known": t is not None}
    for k in _TAKE_KEYS:
        out[k] = _count(t.get(k)) if t else None
    out["last_take_ts"] = _ts(t.get("last_take_ts")) if t else None
    p = r.get("take_path")
    out["take_path"] = p if p in TAKE_PATHS else None
    return out


def rate_label(rate):
    """"83%" from a release rate (0 to 1; a value above 1 is already a percent), "No resolved takes" for None. Never 0% for none."""
    if rate is None or isinstance(rate, bool) or not isinstance(rate, (int, float)):
        return NO_RESOLVED_TAKES
    v = rate * 100 if rate <= 1 else rate
    return f"{int(v + 0.5)}%"


def _origins(v):
    if not isinstance(v, dict):
        return None
    out = {}
    for k in TAKE_PATHS:
        d = v.get(k, v.get("sc") if k == "self_custody" else None)
        if isinstance(d, dict):
            out[k] = {n: _count(d.get(n)) for n in ("released", "lapsed_unsigned", "other")}
    return out


def parse_maker_record(body, addr=None):
    """Normalize a GET /api/v1/swaps/maker/<addr> body. rate is the release rate over the last 10 closes (0 to 1) or None when
    nothing resolved; rate_label is "83%" or "No resolved takes". Counts are ints or None (unknown)."""
    d = body if isinstance(body, dict) else {}
    rate = d.get("release_rate_10c")
    rate = float(rate) if isinstance(rate, (int, float)) and not isinstance(rate, bool) else None
    w = d.get("window_epochs")
    w = [_count(w[0]), _count(w[1])] if isinstance(w, (list, tuple)) and len(w) == 2 else None
    return {
        "address": d["address"] if isinstance(d.get("address"), str) and d["address"] else addr,
        "rate": rate,
        "rate_label": rate_label(rate),
        "released": _count(d.get("released")),
        "lapsed_unsigned": _count(d.get("lapsed_unsigned")),
        "resolved": _count(d.get("resolved")),
        "other": _count(d.get("other")),
        "unreceipted_offers": _count(d.get("unreceipted_offers")),
        "released_all_time": _count(d.get("released_all_time")),
        "window_epochs": w,
        "by_origin": _origins(d.get("by_origin")),
        "as_of": d.get("as_of") if isinstance(d.get("as_of"), (str, int)) and not isinstance(d.get("as_of"), bool) else None,
        "read_at": d.get("read_at") if isinstance(d.get("read_at"), str) else None,
        "stale": d.get("stale") is True,
        "raw": d,
    }


def _retry_after_of(e):
    ra = getattr(e, "retry_after", None)
    return float(ra) if isinstance(ra, (int, float)) and ra >= 0 else None


class MakerRecords:
    """A small per client cache of maker records: last good copy per address, a wait after a failed read. Thread safe."""

    def __init__(self, fresh_s=MAKER_FRESH_S, keep_s=MAKER_KEEP_S, clock=time.time):
        self.fresh_s, self.keep_s, self.clock = float(fresh_s), float(keep_s), clock
        self._lock = threading.Lock()
        self._rec = {}      # addr -> (record, stored_at)
        self._wait = {}     # addr -> not before (clock time)

    def forget(self, addr=None):
        with self._lock:
            if addr is None:
                self._rec.clear(); self._wait.clear()
            else:
                self._rec.pop(addr, None); self._wait.pop(addr, None)

    def get(self, scan, addr, max_age_s=None, force=False, **opts):
        """scan: a ScanClient (or any object with .request). Returns the normalized record plus from_cache, stale and
        retry_after_s (0 unless the last read failed and this is the last good copy)."""
        a = str(addr or "").strip()
        if not ADDR_RE.match(a):
            raise TypeError("address must be a poa1 address")
        age = self.fresh_s if max_age_s is None else float(max_age_s)
        now = self.clock()
        with self._lock:
            hit = self._rec.get(a)
            if hit and now - hit[1] >= self.keep_s:
                self._rec.pop(a, None); hit = None
            wait = self._wait.get(a, 0) - now
        if hit and not force and now - hit[1] < age and wait <= 0:
            return dict(hit[0], from_cache=True, retry_after_s=0)
        if wait > 0:   # a failed read asked us to wait: do not ask again yet
            if hit:
                return dict(hit[0], from_cache=True, stale=True, retry_after_s=int(wait) + 1)
            raise E.Unavailable("maker record not available yet", 503, None, wait, {}, False)
        try:
            body = scan.request("GET", MAKER_PATH + a, **opts)
        except E.PoascanError as e:
            if E.classify_error(e)["kind"] != "retryable":
                raise
            w = max(MAKER_RETRY_S, _retry_after_of(e) or 0)
            with self._lock:
                self._wait[a] = self.clock() + w
            if hit:
                return dict(hit[0], from_cache=True, stale=True, retry_after_s=int(w))
            raise
        rec = parse_maker_record(body, a)
        with self._lock:
            if len(self._rec) >= MAKER_MAX_ENTRIES:
                for k in sorted(self._rec, key=lambda k: self._rec[k][1])[:MAKER_MAX_ENTRIES // 8]:
                    self._rec.pop(k, None)
            self._rec[a] = (rec, self.clock()); self._wait.pop(a, None)
        return dict(rec, from_cache=False, retry_after_s=0)


def list_swaps(scan, status=None, offset=None, limit=None, **opts):
    """GET /api/v1/swaps: the offer rows, each with takes (and take_path on held and filled rows). status is a comma separated
    list of states. Returns the list of rows; use swap_takes(row) for the normalized history."""
    q = {}
    if status is not None:
        q["status"] = status
    if offset is not None:
        q["offset"] = int(offset)
    if limit is not None:
        q["limit"] = int(limit)
    body = scan.request("GET", SWAPS_PATH, query=q or None, **opts)
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for k in ("rows", "offers", "swaps", "items"):
            if isinstance(body.get(k), list):
                return body[k]
    return []
