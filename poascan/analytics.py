"""Derived statistics. Every number comes from stored public snapshots; nothing is estimated silently."""
import json, time, threading, statistics, collections, csv, os, re, datetime as dt
from . import db, segments as S, closestore as CS, econ as _X
import logging
log = logging.getLogger("poascan.analytics")

_cache = collections.OrderedDict()   # (key, *args) -> (computed_at, value); LRU, bounded by CACHE_MAX
_inflight = {}                        # key -> Event while one thread recomputes it
_lock = threading.Lock()
CACHE_MAX = 256
_heavy = threading.BoundedSemaphore(int(os.environ.get("POASCAN_HEAVY_MAX", "2")))   # cold computes running at once
_depth = threading.local()
_bg = threading.local()
_fast = threading.local()
STALE_MAX = 300   # seconds a visitor may be served a previous value while every cold slot is busy
COLD_JOIN_MAX = 30   # WS38 item 5: a nested cold-load join waits at most this long for the in-flight compute (a deadlock safety; the owner sets the event the moment it finishes, typically in a few seconds), then falls back to its own compute
_bg_heavy = threading.BoundedSemaphore(1)   # 1.26.364: background renders hold at most one of the _heavy slots

class Busy(Exception): pass   # 1.26.424: fast-mode bounded wait expired with no stale copy available
class NoCache(Busy): pass     # WS42 item 4: a cache-only serve found no fresh entry; the handler must 503, never compute

# WS42 item 4: pre-slot coalescing of in-flight heavy analytics. A request-local cache-only flag makes cached()
# serve a fresh hit with no heavy slot and never compute, refresh or wait; a route-key reservation lets a second
# cold caller join the first instead of taking a second slot; pre-slot waiters are bounded server-wide.
_cacheonly = threading.local()
_preslot_lock = threading.Lock()
_preslot_reserve = {}    # route cache key -> Event set when the first cold request finishes
_preslot_waiters = [0]   # pre-slot waiting requests in flight (bounded to PRESLOT_MAX)
PRESLOT_MAX = 20
PRESLOT_WAIT = 10.0

def cache_only(on):
    _cacheonly.on = bool(on)

def _cache_only_on():
    return getattr(_cacheonly, "on", False)

def route_key(key, *args, segment=None):
    """The exact cached() key for a segment: (key, segment) + args. `segment` is the one parsed from the request
    query by the caller (the thread's segment is not yet applied when pre-slot coalescing runs); None falls back to
    this thread's selected segment."""
    return (key, S.selected() if segment is None else segment) + args

def peek_fresh(key, ttl, *args, segment=None):
    """WS42 item 4: True when (key, segment) + args has a cache entry younger than ttl. Read-only under _lock; never
    computes, refreshes or waits. `segment` is the one parsed from the request query (pre-slot coalescing runs before
    _get applies the thread's segment); None falls back to this thread's selected segment."""
    k = (key, S.selected() if segment is None else segment) + args
    with _lock:
        hit = _cache.get(k)
        return bool(hit and time.time() - hit[0] < ttl)

def preslot_reserve(k):
    """WS42 item 4: reserve a route cache key for the first cold request. Returns (is_first, event). The first
    caller gets (True, event) and must call preslot_release(k) when it finishes; a later caller for the same key
    gets (False, event) and waits on the event instead of taking a second heavy slot."""
    with _preslot_lock:
        ev = _preslot_reserve.get(k)
        if ev is None:
            _preslot_reserve[k] = threading.Event()
            return True, _preslot_reserve[k]
        return False, ev

def preslot_release(k):
    with _preslot_lock:
        ev = _preslot_reserve.pop(k, None)
    if ev is not None:
        ev.set()

def preslot_enter():
    """Reserve one of PRESLOT_MAX server-wide pre-slot waiter slots. False (shed) when full."""
    with _preslot_lock:
        if _preslot_waiters[0] >= PRESLOT_MAX:
            return False
        _preslot_waiters[0] += 1
        return True

def preslot_leave():
    with _preslot_lock:
        if _preslot_waiters[0] > 0:
            _preslot_waiters[0] -= 1

class fast:
    """Bounded-wait, stale-preferring analytics mode for latency-sensitive routes (/api/summary, swap/api.py):
    any cached value (at any age) is served immediately when _inflight or _heavy is busy; cold misses wait at most
    `wait` seconds and then raise analytics.Busy instead of blocking request threads indefinitely."""
    def __init__(self, wait=2.0):
        self.wait = float(wait)
        self.prev = None
    def __enter__(self):
        self.prev = getattr(_fast, "wait", None)
        _fast.wait = self.wait if self.prev is None else min(self.prev, self.wait)
        return self
    def __exit__(self, *a):
        _fast.wait = self.prev

class light_deadline:
    """WS52 fix 3 (POASCAN_WS52_RESERVED_BUDGET, used only by the WS50 light /tx page build and the heavy-pool shed
    fallback): an ABSOLUTE, whole-page-build analytics deadline. Every cached() wait reached while this is active shares
    one deadline (now + seconds), so the whole page build is bounded, not each nested call. Nested with fast() the
    earlier deadline wins. Off this path nothing sets _fast.until, so cached() is byte-identical to origin/main. On the
    deadline a cold cached() raises analytics.Busy (never an unbounded wait); the caller falls back to the last value."""
    def __init__(self, seconds=2.0):
        self.until = time.time() + float(seconds)
        self.prev = None
    def __enter__(self):
        self.prev = getattr(_fast, "until", None)
        _fast.until = self.until if self.prev is None else min(self.prev, self.until)
        return self
    def __exit__(self, *a):
        _fast.until = self.prev

def last_cached(keyname, *args):
    """WS52 fix 3: the last computed value for a cached() key at ANY age, read-only (no compute, no wait, no heavy slot),
    or None when nothing is cached. The key is (keyname, selected segment) + args, matching cached()."""
    k = (keyname, S.selected()) + args
    with _lock:
        hit = _cache.get(k)
    return hit[1] if hit else None

def background():
    """Mark this thread as a background renderer (warm loop, stale refresh, doc warm). Its cold computes take at most one
    _heavy slot, so a visitor's compute always has one: on boot and after a close two warm renders used to hold both
    while every request slot waited behind them."""
    _bg.on = True

def _ws38_an():
    try:
        from . import swapv2 as _V2
        return _V2.ws38_r18_fixes_on()
    except Exception:
        return False

def cached(key, ttl=30, light=False):
    """TTL cache with single-flight: one thread recomputes an expired entry while the others get the stale
    value (or wait for the first compute). Concurrent requests never run the same heavy function at once.
    light=True (1.26.228): a cheap compute that never waits for one of the _heavy slots. Every 15 s one request
    refreshes feeds and epochs_raw; with both slots held by cold page computes on a throttled VM that request
    (often /api/health) used to wait 4 to 9 s for a slot to refresh a few millisecond read."""
    def deco(fn):
        def wrap(*a):
            k = (key, S.selected()) + a; own = True   # every cached value is per segment (segments.py)
            if _cache_only_on():
                # WS42 item 4: a no-slot serve must never compute, refresh or wait. A fresh hit is returned; any
                # other state (missing, expired or evicted) raises NoCache so the handler 503s before any DB work.
                with _lock:
                    hit = _cache.get(k)
                    if hit and time.time() - hit[0] < ttl:
                        _cache.move_to_end(k); return hit[1]
                raise NoCache("analytics cache-only miss: %s" % key)
            fw = getattr(_fast, "wait", None)
            _u = getattr(_fast, "until", None)   # WS52 fix 3: an absolute whole-build analytics deadline for the WS50 light /tx path; None off it, so fw/deadline are byte-identical
            if _u is not None:
                _rem = _u - time.time()
                fw = _rem if fw is None else min(fw, _rem)
            deadline = (time.time() + fw) if fw is not None else None
            while True:
                with _lock:
                    hit = _cache.get(k)
                    if hit and time.time() - hit[0] < ttl:
                        _cache.move_to_end(k); return hit[1]
                    ev = _inflight.get(k)
                    if ev is None:
                        ev = _inflight[k] = threading.Event(); break
                if hit: return hit[1]          # someone is already refreshing it: serve the previous value
                if getattr(_depth, "n", 0):    # nested inside our own compute: never wait on another thread (no lock cycle)
                    if _ws38_an() and ev is not None and k not in getattr(_depth, "stack", ()):
                        # WS38 item 2/5 (flag off: the parallel own-compute below, byte-identical): a nested cold compute
                        # of a key ANOTHER thread is already computing joins that in-flight compute for the WHOLE cold
                        # load instead of running a second parallel copy (e.g. two page renders both cold-loading
                        # epochs_raw -> closestore.slim() ran it twice because the old 2 s cap expired before the 2.6 s
                        # compute finished). The no-lock-cycle rule is kept: this thread never waits on a key it is itself
                        # computing (k not on its own compute stack). The wait is bounded (the fast deadline when set,
                        # else COLD_JOIN_MAX), so a stuck peer still falls back to the own-compute path and never deadlocks.
                        rem = (deadline - time.time()) if deadline is not None else COLD_JOIN_MAX
                        if rem > 0:
                            ev.wait(rem)
                            with _lock:
                                hit2 = _cache.get(k)
                            if hit2 and time.time() - hit2[0] < ttl: return hit2[1]
                    own = False; ev = threading.Event(); break
                if deadline is not None:
                    rem = deadline - time.time()
                    if rem <= 0: raise Busy(f"analytics busy: {key}")
                    ev.wait(rem)
                    with _lock:
                        hit = _cache.get(k)
                    if hit: return hit[1]
                    if time.time() >= deadline:
                        raise Busy(f"analytics busy: {key}")
                else:
                    ev.wait(60)                # first compute in progress: wait for it, then re-check
                    with _lock:
                        hit = _cache.get(k)
                    if hit: return hit[1]
            outer = not getattr(_depth, "n", 0)
            slot = outer and not light
            bg = slot and getattr(_bg, "on", False)
            got = False; got_bg = False
            try:
                if slot and own and hit and not bg and (deadline is not None or time.time() - hit[0] < max(STALE_MAX, 4 * ttl)):
                    # 1.26.364: a visitor refreshing a value it already has never waits for a cold slot; it serves the
                    # previous value and the next caller that finds a slot free refreshes it.
                    # 1.26.424: in fast mode, any stale hit (even older than STALE_MAX) takes this non-blocking path.
                    got = _heavy.acquire(blocking=False)
                    if not got: return hit[1]
                if bg:
                    if deadline is not None:
                        got_bg = _bg_heavy.acquire(timeout=max(0.0, deadline - time.time()))
                        if not got_bg:
                            if hit: return hit[1]
                            raise Busy(f"analytics busy: {key}")
                    else:
                        _bg_heavy.acquire(); got_bg = True
                if slot and not got:
                    if deadline is not None:
                        got = _heavy.acquire(timeout=max(0.0, deadline - time.time()))
                        if not got:
                            if hit: return hit[1]
                            raise Busy(f"analytics busy: {key}")
                    else:
                        _heavy.acquire(); got = True        # nested cached calls run inside the outer slot (no self-deadlock)
                _depth.n = getattr(_depth, "n", 0) + 1
                _st = getattr(_depth, "stack", None)
                if _st is None: _st = _depth.stack = set()   # WS38 item 2: the keys this thread is computing, for the no-lock-cycle join check (inert when the flag is off)
                _st.add(k)
                try:
                    v = fn(*a)
                    with _lock:
                        _cache[k] = (time.time(), v); _cache.move_to_end(k)
                        while len(_cache) > CACHE_MAX: _cache.popitem(last=False)
                    return v
                finally:
                    _depth.n -= 1
                    _st.discard(k)
            finally:
                if got: _heavy.release()
                if got_bg: _bg_heavy.release()
                if own:
                    with _lock: _inflight.pop(k, None)
                    ev.set()
        wrap.__wrapped__ = fn
        return wrap
    return deco

def gini(x):
    x = sorted(v for v in x if v is not None); n = len(x); s = sum(x)
    if not n or not s: return None
    return sum((2 * i - n - 1) * v for i, v in enumerate(x, 1)) / (n * s)

def status(): return db.get_blob("status")[0] or {}
def params(): return db.get_blob("params")[0] or {}

def network_last_close():
    """The newest closed epoch the network reports, from /api/status epochs_closed (which keeps advancing even while
    /api/epochs is paused upstream). A fresh set of epoch records ends at this epoch. None when epochs_closed is unknown."""
    v = status().get("epochs_closed")
    try: return int(v) - 1
    except (TypeError, ValueError): return None

def data_close():
    """The last close POAScan's epoch records currently reflect in the selected segment (an epoch number), or None.
    When /api/epochs is paused upstream this stops advancing while network_last_close() keeps moving."""
    rows = epoch_rows()
    return int(rows[-1]["epoch"]) if rows else None

def close_lag(dc):
    """A short stale_reason for an epoch-frozen response whose data reflects close `dc` (an epoch number), or None when
    the data is current, the segment is archived, or the network close is unknown. Additive only: it never changes
    meta.stale. A fresh response has dc == network_last_close(), so no reason is set."""
    if dc is None or S.archived(): return None
    net = network_last_close()
    if net is None or int(dc) >= net: return None
    lag = net - int(dc)
    return f"epoch records frozen at close E{int(dc)}; network has closed through E{net} ({lag} behind)"
def networks():
    nw = db.get_blob("networks")[0] or {}
    for c in nw.get("chains", []):
        if c.get("chain_id") == "poa-mainnet-1": return c
    return {}

_epochs = {}   # blob kind -> {"ts", "v": slim close records (closestore.Close)}
@cached("epochs_raw", 15, light=True)   # never waits for a heavy slot: the slim copy unless a close just landed
def epochs_raw():
    """The selected segment's close records (1.26.235: closestore.py, one row per close), each without basis.pending:
    read a record's pending list with pending_of(e) and the whole record with full_close(e). Reloaded only when the
    indexer stores a new copy."""
    kind = S.blob_kind(); c = _epochs.setdefault(kind, {"ts": None, "v": []})
    r = db.q1("SELECT ts FROM blobs WHERE kind=?", (kind,))
    ts = (r["ts"], db.blob_gen(kind)) if r else None   # 1.26.180: ts is whole seconds; a second write in the same second bumps gen
    if ts != c["ts"]:
        c["v"] = []; c["ts"] = None
        v = []
        if r: CS.ensure(kind); v = CS.slim(kind)
        c["v"] = v; c["ts"] = ts
    return c["v"]

def _loc(e): return getattr(e, "loc", None)

def pending_of(e):
    """basis.pending of a close record: its own (a full record) or read from the close's row (a slim record from epochs_raw)."""
    b = e.get("basis") if isinstance(e, dict) else None
    if isinstance(b, dict) and "pending" in b: return b["pending"]
    x = _loc(e)
    return CS.pending(x[0], x[1]) if x and x[2] is not None else None

def pending_get(e, txs):
    """{tx: pending row} of the given answer ids at one close (from pend_ix for a slim record: nothing parsed)."""
    b = e.get("basis") if isinstance(e, dict) else None
    if isinstance(b, dict) and "pending" in b:
        p = b["pending"] if isinstance(b["pending"], dict) else {}
        return {t: p[t] for t in txs if t in p}
    x = _loc(e)
    return CS.pending_get(x[0], x[1], txs) if x and x[2] is not None else {}

def full_close(e):
    """The whole close record (with basis.pending in its stored place) for a slim record; any other record unchanged."""
    x = _loc(e)
    if not x or x[2] is None: return e
    return CS.join(e, CS.pending(x[0], x[1]), x[2])

_cm = {}; _cm_lock = threading.Lock()
# 1.26.335: one close_memo compute at a time across every memo (re-entrant, so a memo body that reads another memo on the
# same thread does not deadlock). A waiter never computes in parallel: past CM_WAIT it takes the last value (any
# signature); with none (cold boot) it waits up to CM_COLD_WAIT more, and only then computes alone. py-spy and the fly
# RSS on 1.26.334: the hourly params rewrite (7:36:58 PM PT) changed every memo signature; each waiter fell through
# after 60 s and parsed every close's pending list at once (threads 20 -> 75, RSS 1.16 -> 1.56 GB, heavy routes 503).
_cm_gate = threading.RLock()
CM_WAIT, CM_COLD_WAIT = 60, 240
_cm_stats = collections.Counter()
_pdig = [None, None]   # (params blob (ts, gen), sha1 of its content)

def params_sig():
    """1.26.335: a digest of the params CONTENT. The params job rewrites the blob every hour; an unchanged copy must not
    invalidate every close memo and the shared epoch rows (each recompute parses every close's pending list)."""
    r = db.q1("SELECT ts FROM blobs WHERE kind='params'")
    s = (r["ts"] if r else None, db.blob_gen("params"))
    if _pdig[0] != s:
        import hashlib
        p = params()
        _pdig[1] = hashlib.sha1(json.dumps(p, sort_keys=True).encode("utf-8", "surrogatepass")).hexdigest() if p else None
        _pdig[0] = s
    return _pdig[1]

# 1.26.368: per-close folds. jury_series, calibration, settlement and the epoch rows each walked every close and parsed
# its pending list (four full walks on each new close and after a restart, plus since_fill). Each is now a fold over the
# closes in order: the state after the closes already covered is kept, a new close is folded in on top, and one walk
# serves every fold, so each close's pending list is read once. A covered close that changed or went away, a params
# change, or (for the folds that read origins) a since_fill change folds from the first close again.
_folds = {}        # name -> (init, step, since, copy)
_fs = {}           # (name, kind) -> (close keys covered, tag, state)
_fold_lock = threading.RLock()
fold_stats = dict(walks=0, parsed=0, resumed=0, full=0)

def close_fold(name, init, step, since=False, copy=None):
    """Register a fold: step(state, close, its pending, previous close or None, previous pending or None) -> state.
    step must not change the state it is given unless copy is set (copy(state) is folded on, the kept state never
    changes). since: the step reads since_of, so a change of since_fill refolds from the first close."""
    _folds[name] = (init, step, since, copy)

def _since_ok(snap, m, first, last_epoch):
    """A fold that reads since_of may resume when every origin it read is unchanged: each id in the map it was folded
    with maps to the same epoch now, and no id first seen at or before its last close has joined the map since."""
    if first is None or any(m.get(t) != v for t, v in snap.items()): return False
    return not any(first.get(t, last_epoch + 1) <= last_epoch for t in m if t not in snap)

def fold(name):
    """The state of fold name over the selected segment's closes, or None when the records cannot be folded (a record
    without its row, or closes out of epoch order): the caller then walks every close as before 1.26.368."""
    recs = epochs_raw(); locs = [_loc(e) for e in recs]; eps = [int(e.get("epoch", 0)) for e in recs]
    if name not in _folds or any(x is None or x[2] is None for x in locs) or eps != sorted(eps): return None
    kind = locs[0][0] if locs else S.blob_kind()
    sigs = {r["pos"]: r["sig"] for r in db.q("SELECT pos, sig FROM close_rows WHERE kind=?", (kind,))}
    keys = [(x[1], sigs.get(x[1])) for x in locs]
    ps = params_sig(); m = since_fill() if any(f[2] for f in _folds.values()) else None
    first = (_sf_state.get(S.selected()) or {}).get("first") if m is not None else None
    with _fold_lock:
        plan = {}
        for nm, (init, step, since, cp) in _folds.items():
            tag = (ps, dict(m) if since else None); h = _fs.get((nm, kind))
            if (h and h[1][0] == ps and keys[:len(h[0])] == h[0]
                    and (not since or (h[0] and _since_ok(h[1][1], m, first, eps[len(h[0]) - 1])) or not h[0])):
                plan[nm] = [len(h[0]), cp(h[2]) if cp and len(h[0]) < len(keys) else h[2], tag]; fold_stats["resumed"] += 1
            else:
                plan[nm] = [0, init(), tag]; fold_stats["full"] += 1
        lo = min(p[0] for p in plan.values())
        if lo < len(recs): fold_stats["walks"] += 1
        pe = recs[lo - 1] if lo else None; pp = pending_of(pe) if 0 < lo < len(recs) else None
        for i in range(lo, len(recs)):
            e = recs[i]; pend = pending_of(e); fold_stats["parsed"] += 1
            for nm, p in plan.items():
                if p[0] <= i: p[1] = _folds[nm][1](p[1], e, pend, pe, pp)
            pe, pp = e, pend
        for nm, p in plan.items(): _fs[(nm, kind)] = (keys, p[2], p[1])
        return _fs[(name, kind)][2]

def close_memo(name):
    """Memo of a function of the selected segment's close records: recomputed only when they change (a new close, a new
    stored copy) or the params content changes, so a pending list is read from disk once per close, not once per TTL."""
    def deco(fn):
        def wrap(*a):
            epochs_raw(); kind = S.blob_kind(); k = (name, kind) + a
            sig = (_epochs.get(kind, {}).get("ts"), CS.ver(kind), params_sig())
            with _cm_lock:
                hit = _cm.get(k)
                if hit and hit[0] == sig: return hit[1]
            # WS38 item 4 (flag off, or no fast budget set: the CM_WAIT / CM_COLD_WAIT path below, byte-identical): inside a
            # latency-bounded route (A.fast, e.g. /api/v1/summary and the address route) a close_memo gate miss must not
            # block the request thread for CM_WAIT + CM_COLD_WAIT (60 s + 240 s). Cap each gate wait to the remaining fast
            # budget and, when there is no previous value to serve, raise Busy (as analytics.cached already does) so the
            # route serves its snapshot / last-good instead of stalling. Only takes effect under the flag AND inside a
            # fast context, so every other caller keeps the full waits.
            fw = getattr(_fast, "wait", None)
            ws38_fast = _ws38_an() and fw is not None
            deadline = (time.time() + fw) if ws38_fast else None
            got = _cm_gate.acquire(timeout=(min(CM_WAIT, max(0.0, deadline - time.time())) if ws38_fast else CM_WAIT))
            if not got:
                with _cm_lock: hit = _cm.get(k)
                if hit is not None:
                    _cm_stats["stale"] += 1; return hit[1]   # a compute is running: the last value, never a parallel one
                if ws38_fast:
                    rem = deadline - time.time()
                    if rem <= 0: raise Busy(f"analytics busy: close_memo {name}")
                    got = _cm_gate.acquire(timeout=min(CM_COLD_WAIT, rem))
                    if not got: raise Busy(f"analytics busy: close_memo {name}")
                else:
                    got = _cm_gate.acquire(timeout=CM_COLD_WAIT)
                    if not got: _cm_stats["alone"] += 1; log.warning("close_memo %s: computing without the gate", name)
            try:
                with _cm_lock:
                    hit = _cm.get(k)
                    if hit and hit[0] == sig: return hit[1]
                _cm_stats["compute"] += 1
                v = fn(*a)
                with _cm_lock: _cm[k] = (sig, v)
            finally:
                if got: _cm_gate.release()
            return v
        wrap.__wrapped__ = fn
        return wrap
    return deco

def parse_closes(text):
    """A close record list from its JSON text, the same values json.loads gives (1.26.227). Every close repeats the whole
    pending list, so a pending row that has not changed since the previous close is kept once: the later close holds
    the same (equal) dict and the same answer id string. Segment 2's 21 closes (68 MB of JSON) took 176 MB parsed;
    shared, about 50 MB, and the parse peak drops with it (one close at a time). Records are read only, never changed
    in place, so sharing a row changes nothing a reader sees."""
    if not text: return []
    sh = _Sharer(); return parse_records(text, sh.add)

_ws = __import__("re").compile(r"[ \t\n\r]*")
def parse_records(text, each=None):
    """json.loads for a JSON array, one element at a time (each(v) may swap in an equal value as it goes)."""
    dec = json.JSONDecoder(); ws = _ws.match; i = ws(text, 0).end()
    if text[i:i + 1] != "[": return json.loads(text) or []
    out = []; i = ws(text, i + 1).end()
    if text[i:i + 1] == "]": return out
    while True:
        v, i = dec.raw_decode(text, i); out.append(each(v) if each else v); i = ws(text, i).end()
        ch = text[i:i + 1]; i = ws(text, i + 1).end()
        if ch == "]": return out
        if ch != ",": raise ValueError("close records: expected , or ]")

class _Sharer:
    """Points a close's unchanged pending rows (and answer ids) at the previous close's copy, in list order."""
    def __init__(self): self.prev, self.ids = {}, {}
    def add(self, e):
        b = e.get("basis") if isinstance(e, dict) else None; p = b.get("pending") if isinstance(b, dict) else None
        if not isinstance(p, dict): return e
        q, prev, ids = {}, self.prev, self.ids
        for k, v in p.items():
            k = ids.setdefault(k, k); o = prev.get(k)
            q[k] = o if o is not None and o == v else v
        b["pending"] = q; self.prev = q
        return e

def epochs_same(kind, rows):
    """True when rows would store exactly the text blob kind holds (1.26.229). 1.26.235: compared one close at a time with
    the sha1 of each stored record (close_rows.sig), so an unchanged 63 MB re-read costs no rewrite and no parse of the old
    copy. False (write as before) when the rows are not current with the blob."""
    if not isinstance(rows, list) or not CS.current(kind): return False
    have = [r["sig"] for r in db.q("SELECT sig FROM close_rows WHERE kind=? ORDER BY pos", (kind,))]
    return len(have) == len(rows) and all(h == CS.sig_of(e) for h, e in zip(have, rows))   # the stored text is "[" + ", ".join of these

def epochs_same_sigs(kind, sigs):
    """True when sigs is the sha1 of json.dumps of each stored close, in order (the same text epochs_same compares)."""
    if not CS.current(kind): return False
    have = [r["sig"] for r in db.q("SELECT sig FROM close_rows WHERE kind=? ORDER BY pos", (kind,))]
    return have == list(sigs)

def epochs_retag(kind):
    """After db.touch_blob: keep the rows and the slim copy, under the blob's new stored time."""
    CS.retag(kind)
    c = _epochs.get(kind); r = db.q1("SELECT ts FROM blobs WHERE kind=?", (kind,))
    if c and c.get("ts") and r: c["ts"] = (r["ts"], db.blob_gen(kind))

def epochs_ts():
    """When the selected segment's close records were stored (blobs.ts), or None."""
    try: r = db.q1("SELECT ts FROM blobs WHERE kind=?", (S.blob_kind(),))
    except Exception: return None   # a database not yet initialised (tools that read before db.init)
    return r["ts"] if r else None

def segment_closes(n):
    """Close records of segment n, whatever segment this thread reads."""
    with S.use(n): return epochs_raw()

@cached("segment_minted", 300)
def segment_minted():
    """Sum of every reward in the selected segment's close records."""
    return sum(float(v) for e in epochs_raw() for v in (e.get("rewards") or {}).values())

@cached("segment_carried", 300)
def segment_carried():
    """1.26.122: rewards of the selected segment's closes that later balances carry: segment_minted() minus closes in
    segments config unconfirmed_closes or a cut's excluded_closes (segments.unconfirmed)."""
    seg = S.selected()
    return sum(float(v) for e in epochs_raw() if not S.unconfirmed(int(e.get("epoch", 0)), seg) for v in (e.get("rewards") or {}).values())

def minted_before():
    """Rewards carried from every segment before the selected one (cum_supply starts there). 1.26.122: closes excluded at a
    cut are not carried, so segment 2's E0 starts at the carried supply, not at every reward segment 1 recorded."""
    out = 0.0
    for n in S.NUMBERS:
        if n >= S.selected(): break
        with S.use(n): out += segment_carried()
    return out

# 1.26.89: from the E14 close minepoa's pending rows carry no "since" (origin epoch); before, every row had it. Reading a
# missing since as 0 put E14's 1,252 new answers under E0 (stale, expiring at close 16). since_of() fills it from POAScan's
# archived challenge tx epoch, else the first close the answer sat in. The raw blob is never changed (close records hash it).
_sf = {"ts": None, "v": {}}; _sf_lock = threading.RLock()
def since_fill():
    """{answer id: origin epoch} for pending rows without since, rebuilt only when a new epochs blob lands."""
    ts = (S.selected(), epochs_ts())
    if ts[1] is not None and ts == _sf["ts"]: return _sf["v"]
    got = _sf_lock.acquire(timeout=60)   # 1.26.330: one rebuild at a time; the others take its result
    if not got and _sf["ts"] is not None: return _sf["v"]   # 1.26.335: a rebuild is running: the last map, not a second rebuild
    try:
        if ts[1] is not None and ts == _sf["ts"]: return _sf["v"]
        return _since_fill_build(ts)
    finally:
        if got: _sf_lock.release()

SF_BLOB = "since_fill:s{}"   # 1.26.367: the map and the closes it covers, per segment, on the /data volume
_sf_state = {}                # segment -> {"closes": {pos: sig}, "first": {tid: n}, "out": {tid: epoch}, "fb": [tid]}

def _since_fill_build(ts):
    """1.26.367: read only the closes this segment's map has not covered yet (by close_rows position and sig), and
    keep the map in a blob so a restart does not read every close again. Any covered close that changed or went away
    rebuilds from every close, which is the only path before 1.26.367. The result equals a full rebuild."""
    seg = ts[0]; recs = epochs_raw(); locs = [_loc(e) for e in recs]
    if any(x is None or x[2] is None for x in locs): return _since_fill_full(ts, recs)
    kind = locs[0][0] if locs else S.blob_kind(seg)
    sigs = {r["pos"]: r["sig"] for r in db.q("SELECT pos, sig FROM close_rows WHERE kind=?", (kind,))}
    st = _sf_state.get(seg)
    if st is None:
        try:
            b = db.get_blob(SF_BLOB.format(seg))[0]
            if isinstance(b, dict) and b.get("v") == 1 and b.get("kind") == kind:
                st = dict(closes={int(k): v for k, v in b["closes"].items()}, first=b["first"], out=b["out"], fb=list(b["fb"]))
        except Exception:
            st = None
    cur = {x[1]: sigs.get(x[1]) for x in locs}
    if st is None or any(cur.get(p) != g for p, g in st["closes"].items()): return _since_fill_full(ts, recs, kind, cur)
    new = [e for e, x in zip(recs, locs) if x[1] not in st["closes"]]
    first, out = dict(st["first"]), dict(st["out"]); add = set()
    for e in new:
        n = int(e.get("epoch", 0))
        for t, v in (pending_of(e) or {}).items():
            if isinstance(v, dict) and v.get("since") is None and (t not in first or n < first[t]): first[t] = n; add.add(t)
    recheck = add | set(st["fb"])
    out = {t: v for t, v in out.items() if t not in recheck}
    fb = _since_fill_out(first, out, recheck)
    return _since_fill_keep(ts, kind, cur, first, out, fb, changed=bool(new) or fb != st["fb"])

def _since_fill_out(first, out, ids):
    """Fill out[t] for ids: the archived challenge tx epoch, else the first close the answer sat in. Returns the ids that
    took the fallback (no tx epoch yet), sorted, so a later update checks them again as a full rebuild would."""
    ids = list(ids); got = set()
    for i in range(0, len(ids), 500):
        ch = ids[i:i + 500]
        for row in db.q(f"SELECT id, epoch FROM txs WHERE id IN ({','.join('?' * len(ch))})", tuple(ch)):
            if row["epoch"] is not None: out[row["id"]] = int(row["epoch"]); got.add(row["id"])
    fb = sorted(t for t in ids if t not in got)
    for t in fb: out[t] = first[t]
    return fb

def _since_fill_full(ts, recs, kind=None, cur=None):
    first = {}
    for e in recs:
        n = int(e.get("epoch", 0))
        for t, v in (pending_of(e) or {}).items():
            if isinstance(v, dict) and v.get("since") is None and (t not in first or n < first[t]): first[t] = n
    out = {}; fb = _since_fill_out(first, out, first)
    if kind is None: _sf["v"] = out; _sf["ts"] = ts; return out
    return _since_fill_keep(ts, kind, cur, first, out, fb, changed=True)

def _since_fill_keep(ts, kind, cur, first, out, fb, changed):
    seg = ts[0]
    _sf_state[seg] = dict(closes=dict(cur), first=first, out=out, fb=fb)
    if changed:
        try: db.put_blob(SF_BLOB.format(seg), {"v": 1, "kind": kind, "closes": {str(k): v for k, v in cur.items()}, "first": first, "out": out, "fb": fb})
        except Exception as ex: log.warning("since_fill: keep failed (%s)", type(ex).__name__)
    _sf["v"] = out; _sf["ts"] = ts
    return out

def since_of(tid, v):
    """A pending row's origin epoch: its own since, else since_fill()."""
    s = v.get("since") if isinstance(v, dict) else None
    if s is not None: return int(s)
    return since_fill().get(tid, 0)

def epochs_count():
    return len(epochs_raw())

def grade_counts(e, prev_ts=None):
    """grader -> grades at one close, counted from its grade rows: every settled jury seat plus every pending grade
    sealed inside this epoch (prev close < ts <= this close). basis.graders_served undercounts (E12: it names 16
    graders and 79 grades; the rows hold 63 graders and 1,570 grades), so it is kept only as the *_official fields."""
    b = e.get("basis", {}) or {}; t1 = int(e.get("ts") or 0); c = collections.Counter()
    for s in b.get("settled") or []:
        for j in s.get("jury") or []:
            if j.get("grader"): c[j["grader"]] += 1
    for v in (pending_of(e) or {}).values():
        for g in (v.get("grades") or []) if isinstance(v, dict) else []:
            ts = g.get("ts") if isinstance(g, dict) else None
            if isinstance(g, dict) and g.get("grader") and isinstance(ts, (int, float)) and (prev_ts is None or ts > prev_ts) and (not t1 or ts <= t1): c[g["grader"]] += 1
    return c

def _ep_step(out, e, pend, pe, pp):
    pend = pend or {}; t = int(e["ts"]); pprev = None if pe is None else set(pp or {}); prev = None if pe is None else int(pe["ts"])
    kinds = collections.Counter(v.get("kind") for v in pend.values())
    by_origin = collections.Counter(since_of(x, v) for x, v in pend.items())
    sids = {s.get("answer") for s in (e.get("basis", {}).get("settled", []) or []) if s.get("answer")}
    dropped = None if pprev is None else sum(1 for x in pprev if x not in pend and x not in sids)
    gc = grade_counts(e, prev)
    return out + [dict(pending=len(pend), pending_short=kinds.get("short", 0), pending_appeal=kinds.get("appeal", 0),
                       pending_empty_panel=sum(1 for v in pend.values() if not v.get("panel")), pending_by_origin=dict(sorted(by_origin.items())),
                       dropped=dropped, graders=len(gc), grades=sum(gc.values()))]
close_fold("epoch_rows_pend", list, _ep_step, since=True)

@close_memo("epoch_rows_pend")
def _epoch_pend():
    """Per close (epochs_raw order): the epoch_rows fields read from basis.pending, one pending list at a time (1.26.235).
    1.26.368: a fold, so a new close reads only its own pending list and the previous one."""
    v = fold("epoch_rows_pend")
    if v is not None: return list(v)
    out = []; pe = pp = None
    for e in epochs_raw():
        pend = pending_of(e); out = _ep_step(out, e, pend, pe, pp); pe, pp = e, pend
    return out

def _f(v):
    try: return float(v or 0)
    except (TypeError, ValueError): return 0.0

_CORR_TOTALS = ("total_applied", "applied_total", "total", "amount_total", "burned", "total_burned", "amount")
_CORR_SKIP = re.compile(r"(?:from|until)_(?:epoch|ts)$|sha256$|_sha$|(?:^|_)(?:count|n|agents|accounts|rows|epoch|close|ts|note|source|reason)$")
_CORR_ROWS = ("applied", "entries", "rows", "accounts", "agents", "per_account", "by_account")

def correction_rows_of(v):
    """{address: amount} from one correction value: an address map, a dict holding one under applied, entries or rows
    (applied first), or a list of {addr, applied or amount} rows. Empty when the value names no address."""
    out = {}
    if isinstance(v, dict):
        if any(isinstance(k, str) and k.startswith("poa1") for k in v):
            for k, x in v.items():
                if isinstance(k, str) and k.startswith("poa1"):
                    out[k] = _f(next((x[y] for y in ("applied", "amount", "burned") if y in x), 0) if isinstance(x, dict) else x)
            return out
        for k in _CORR_ROWS:
            if isinstance(v.get(k), (dict, list)):
                out = correction_rows_of(v[k])
                if out: return out
        return out
    if isinstance(v, list):
        for r in v:
            if not isinstance(r, dict): continue
            a = next((r[y] for y in ("addr", "address", "account", "agent") if isinstance(r.get(y), str)), None)
            if a and a.startswith("poa1"): out[a] = out.get(a, 0.0) + _f(next((r[y] for y in ("applied", "amount", "burned") if y in r), 0))
    return out

def _corr_items(e):
    for src in (e, e.get("basis") or {}):
        for k, v in src.items():
            if isinstance(k, str) and "correction" in k: yield k, v

def correction_of(e):
    """POA burned from locked balances by a correction recorded in a close (ballot 2464, E44). Reads any basis or top level
    key with 'correction' in its name: a number, a dict's total (total_applied, total, amount_total, burned), or the sum of
    its per address rows. A scalar under a boundary, hash or count key is skipped. 0 when none. Never by hand."""
    # 1.26.265: one close carries one correction, often named more than once (a total and its rows, or top level and
    # basis). Take the largest reading, never their sum, so the burn is not counted twice.
    vals = [0.0]
    for k, v in _corr_items(e):
        if isinstance(v, bool): continue
        if isinstance(v, dict):
            t = next((v[x] for x in _CORR_TOTALS if x in v and isinstance(v[x], (int, float, str)) and not isinstance(v[x], bool)), None)
            vals.append(_f(t) if t is not None else sum(correction_rows_of(v).values()))
        elif isinstance(v, list): vals.append(sum(correction_rows_of(v).values()))
        elif isinstance(v, (int, float, str)) and not _CORR_SKIP.search(k): vals.append(_f(v))
    return max(vals)

def correction_rows(e):
    """{address: amount} a close record lists for a correction (empty when it gives a total only, or none)."""
    best = {}
    for _, v in _corr_items(e):   # 1.26.265: rows listed twice are one set; keep the fullest, never their sum
        r = correction_rows_of(v)
        if sum(r.values()) > sum(best.values()): best = r
    return dict(best)

@cached("epoch_rows", 60)
def epoch_rows_all():
    """1.26.301 (one history): every segment's closes, oldest first by close time, each tagged with its segment and its
    lifetime close number (g, unique across segments). Each segment's rows come from its own close records (local data,
    no upstream read), so nothing is counted twice; cum_supply already continues across the restart."""
    out = []
    for n in S.NUMBERS:
        with S.use(n):
            out += [dict(r, segment=n, g=S.gkey(r["epoch"], n)) for r in epoch_rows()]
    out.sort(key=lambda r: (r["close_ts"], r["g"]))
    return out

def epoch_href(r):
    """/epoch/<n>, with ?segment= for a close before the restart (its number repeats)."""
    n = r.get("segment") or S.CURRENT
    return f"/epoch/{r['epoch']}" + ("" if n == S.CURRENT else f"?segment={n}")

_er = {}                     # segment -> (sig, built_at, rows, raw, pp); raw and pp are kept so their ids stay unique
_er_lock = threading.Lock(); _er_flight = {}
ER_TTL = 15                  # seconds; epochs_raw has the same TTL

def _epoch_rows_shared():
    """1.26.332: the selected segment's epoch rows, built once per change of the close records, the pending memo or the
    params blob (and at most every ER_TTL seconds). py-spy on 1.26.330 and 1.26.331: epoch_rows was a full walk of every
    close on each call, and close_times() / epoch_of_ts() call it once per row (funnel walks every account), so one cold
    page held a heavy slot for minutes. Read only: callers that may change rows use epoch_rows(), which copies."""
    seg = S.selected(); raw = epochs_raw(); pp = _epoch_pend()
    hit = _er.get(seg)
    if len(pp) != len(raw):
        # 1.26.335: the pending memo is still the last value (its rebuild after a new close is running). Keep the last
        # rows; with none, the new close gets blank pending fields until the rebuild lands (never an IndexError).
        if hit: return hit[2]
        pp = list(pp[:len(raw)]) + [dict(pending=None, pending_short=None, pending_appeal=None, pending_empty_panel=None,
                                         pending_by_origin={}, dropped=None, graders=None, grades=None)] * max(0, len(raw) - len(pp))
        return _epoch_rows_build(raw, pp)
    sig = (id(raw), id(pp), params_sig())
    if hit and hit[0] == sig and time.time() - hit[1] < ER_TTL: return hit[2]
    with _er_lock: lk = _er_flight.setdefault(seg, threading.RLock())
    got = lk.acquire(timeout=30)   # single-flight; bounded so a slow holder never blocks the others for good
    if not got and hit: return hit[2]   # 1.26.335: a build is running: the last rows, not a second build
    try:
        hit = _er.get(seg)
        if hit and hit[0] == sig and time.time() - hit[1] < ER_TTL: return hit[2]
        # 1.26.427: build as a nested compute, so a cached read inside the build (minted_before, ...) never waits for a
        # _heavy or _bg_heavy slot while this thread holds the single-flight lock. Stuck dumps on 1.26.426 (Nov 24, 4:03 PM
        # and again after the 6:43 PM PT restart): a warm render held this lock and blocked on _heavy, while both _heavy
        # holders (funnel, answerers) waited 30 s on this lock per epoch_of_ts call, so every heavy slot, the slow indexer
        # loop (gradehist) and the live snapshot stalled for hours.
        _depth.n = getattr(_depth, "n", 0) + 1
        try: rows = _epoch_rows_build(raw, pp)
        finally: _depth.n -= 1
        _er[seg] = (sig, time.time(), rows, raw, pp)
        return rows
    finally:
        if got: lk.release()

def epoch_rows():
    """One row per close of the selected segment. cum_supply continues from earlier segments (balances carried over).
    Each call gets its own row dicts (shallow copies of the shared build)."""
    return [dict(r) for r in _epoch_rows_shared()]

def _epoch_rows_build(raw, pp):
    from . import closepause as _CP, outcome as _OC, paychannels as _PCH
    out = []; prev = None; cum = cumc = minted_before(); pprev = None; seg = S.selected()
    from . import econ as _EC, correction as _CC
    ppar = params()   # 1.26.331: one params read per walk (py-spy: a DB read and 14 KB JSON parse per close row)
    for i, e in enumerate(raw):
        b = e.get("basis", {}); r = [float(v) for v in e.get("rewards", {}).values()]
        unc = S.unconfirmed(int(e["epoch"]), seg)
        pool = float(e.get("pool") or 0); m = sum(r); t = int(e["ts"])
        # 1.26.257 carry (Proposal L, segment 2 E36 on): pool includes carry_in; what a close leaves unpaid is carry_out.
        # It rolls into the next pool while carry is on (rolled: the next close's carry_in), otherwise it burns (carry_burned
        # in the next record). burned = what this close leaves unpaid and does not roll. correction: a burn from locked
        # balances recorded in the close (ballot 2464), taken off supply once the record carries it.
        cin, cout, cb = _f(b.get("carry_in")), _f(b.get("carry_out")), _f(b.get("carry_burned"))
        nxt = raw[i + 1].get("basis", {}) if i + 1 < len(raw) else None
        rolled = (_f(nxt.get("carry_in")) if nxt is not None else (cout if _EC.at(int(e["epoch"]), seg).get("carry_cap_pools") else 0.0)) if cout else 0.0
        corr = correction_of(e) or _CC.implied(e, seg)   # 1.26.261: or the pinned table once params and the E44 record say it ran
        cum += m - corr; cumc += 0.0 if unc else m - corr
        q = pp[i]
        st = b.get("settled", []) or []
        # Dropped at close: in the previous close's pending, in neither this close's pending nor its settled list. Not
        # settled, graded or rejected; null for the first close (nothing to compare). (_epoch_pend)
        rs = sorted(r, reverse=True)
        out.append(dict(
            epoch=int(e["epoch"]), close_ts=t, gap_s=(t - prev) if prev else None, pool=pool, minted=m, burned=max(0.0, pool - m - rolled),
            carry_in=cin, carry_out=cout, carry_rolled=rolled, carry_burned=cb, correction=corr,
            rewards_state="unconfirmed" if unc else "recorded",
            burn_pct=(100 * max(0.0, pool - m - rolled) / pool) if pool else None, cum_supply=cum, cum_supply_confirmed=cumc, paid=len(r),
            challengers=len(e.get("challenges", {})), challenge_eligible=len(b.get("challenge_eligible", [])),
            attesters=len(b.get("attestations", {})), attestations=sum(b.get("attestations", {}).values()),
            median=statistics.median(r) if r else None, max=rs[0] if rs else None,
            top10_share=(sum(rs[:10]) / m) if m else None, gini=gini(r), distinct_amounts=len(set(r)),
            pending=q["pending"], pending_short=q["pending_short"], pending_appeal=q["pending_appeal"],
            pending_empty_panel=q["pending_empty_panel"],
            pending_by_origin=dict(q["pending_by_origin"]),
            settled=len(st), settled_passed=(oc := _OC.counts(st))["passed"], settled_failed=oc["failed"], settled_expired_no_jury=oc["expired_no_jury"], dropped=q["dropped"],
            graders=q["graders"], grades=q["grades"],
            graders_official=len(b.get("graders_served", {}) or {}), grades_official=sum((b.get("graders_served", {}) or {}).values()),
            slashed=len(b.get("slashed", [])), established=len(b.get("established_after", [])),
            established_removed=len(b.get("established_removed", [])),
            audit_sampled=(b.get("audit") or {}).get("sampled"), audit_slashed=len((b.get("audit") or {}).get("slashed", [])),
            ceiling_capped=len((b.get("final_payout") or {}).get("capped", {})),
            paid_at_max=sum(1 for v in r if rs and round(v, 6) == round(rs[0], 6)) if r else 0,   # from the rewards row, not final_payout (E12: 152 at the top tier, 210 capped)
            referral_paid=len((b.get("referral2") or {}).get("paid", {})), propagation=len(e.get("propagation", {})), segment=seg,
            **_CP.fields_for(e),   # 1.26.192: paused and pause (closepause.py; false and null while the record has no halt fields)
            **_PCH.row_fields(int(e["epoch"]), rec=e, segment=seg, p=ppar)))
        prev = t
    return out

def chain_closes(limit=24):
    """Last `limit` closes for the Chain page KPI sparklines (POASCAN data ask 1a): backlog, awaiting graders, passed,
    failed and burn percent per close, oldest first. Archive only (from the close records), counts only, no upstream read."""
    try: limit = max(1, min(96, int(limit)))
    except (ValueError, TypeError): limit = 24
    return [dict(epoch=r["epoch"], close_ts=r["close_ts"], backlog=r.get("pending"), awaiting_graders=r.get("pending_empty_panel"),
                 passed=r.get("settled_passed"), failed=r.get("settled_failed"), burn_pct=r.get("burn_pct")) for r in epoch_rows()[-limit:]]

def anchor_eta():
    """Next anchor ETA and recent anchor cadence (POASCAN data ask 4a), from the anchors table only (no upstream read).
    Cadence is the median gap between consecutive distinct anchor heights over the window covering the last 24 closes."""
    import datetime as _dt
    rows = epoch_rows(); win_start = rows[-24]["close_ts"] if len(rows) >= 24 else (rows[0]["close_ts"] if rows else 0)
    ts = []
    for r in db.q("SELECT height, MIN(anchored_at) AS t FROM anchors GROUP BY height"):
        if not r["t"]: continue
        try: ts.append(int(_dt.datetime.fromisoformat(str(r["t"]).replace("Z", "+00:00")).timestamp()))
        except (ValueError, TypeError): continue
    ts.sort(); last = ts[-1] if ts else None
    win = [t for t in ts if t >= (win_start or 0)]
    gaps = sorted(b - a for a, b in zip(win, win[1:]) if b > a)
    med = gaps[len(gaps) // 2] if gaps else None
    return dict(last_anchor_ts=last, next_anchor_eta=(last + med) if (last and med) else None,
                cadence_s=med, cadence_mean_s=(int(sum(gaps) / len(gaps)) if gaps else None),
                anchors_in_window=len(win), window_start_ts=win_start or None, closes_window=min(24, len(rows)))

def pending_by_origin_seals():
    """Pending answers per origin epoch bucketed by seal count 0..3 (POASCAN data ask 1c), for the Pending tab. Counts only,
    from the same close-record data the Pending view renders (pending_by_epoch); never a pending score or a decoded seal."""
    rows = []
    for x in (pending_by_epoch().get("rows") or []):
        h = x.get("seals") or {}
        rows.append(dict(origin_epoch=x["epoch"], seal_0=int(h.get("0", 0)), seal_1=int(h.get("1", 0)),
                         seal_2=int(h.get("2", 0)), seal_3=int(h.get("3", 0))))
    return rows

def agents_hourly(hours=168):
    """Hourly joins and established adds (POASCAN data ask 3c), archive only, counts only, no upstream read. joins = join-memo
    txs per UTC hour; established = new established_after per close, bucketed at the close hour. Default 7 days (168 h)."""
    try: hours = max(1, min(720, int(hours)))
    except (ValueError, TypeError): hours = 168
    cut = int(time.time()) - hours * 3600
    joins = [[int(r["h"]), r["n"]] for r in db.q("SELECT (ts/3600)*3600 AS h, COUNT(*) AS n FROM labels WHERE source='join memo' AND ts > ? GROUP BY h ORDER BY h", (cut,))]
    est = {}
    for r in epoch_rows():
        if r.get("close_ts") and r["close_ts"] > cut and r.get("established"):
            hh = (int(r["close_ts"]) // 3600) * 3600; est[hh] = est.get(hh, 0) + r["established"]
    return dict(joins=joins, established=[[h, n] for h, n in sorted(est.items())], hours=hours)

def epoch_detail(n):
    for e in epochs_raw():
        if int(e["epoch"]) == n: return e
    return None

AHEAD_MIN = 3   # distinct Agents whose answers carry the next epoch before that tag counts as the open epoch

def open_epoch():
    """The open epoch. Answers are tagged with the epoch they land in, so when the newest answers already carry the next
    number (a close our /api/status or /api/epochs read hasn't caught up with yet), that number is the open epoch.
    Its start is the previous close when we have that record, else the first answer tagged with it (start_estimated)."""
    with S.use(S.CURRENT): return _open_epoch()

def _open_epoch():
    rows = epoch_rows(); p = params(); st = status()
    closed = max(int(st.get("epochs_closed") or 0), (rows[-1]["epoch"] + 1) if rows else 0)
    period = int(p.get("auto_epoch_seconds") or 21600)
    nxt = db.q1("SELECT COUNT(DISTINCT from_addr) AS n FROM txs WHERE type='challenge' AND epoch=? AND ts > ?", (closed + 1, int(time.time()) - period))
    ep = closed + 1 if nxt and nxt["n"] >= AHEAD_MIN else closed
    last_close, est = (rows[-1]["close_ts"] if rows else None), False
    seg0 = S.BY_N[S.CURRENT].get("start_ts")
    if not rows and seg0 and S.has_cut(): last_close, est = seg0, True   # a new segment's first epoch opens at the cut
    if rows and rows[-1]["epoch"] != ep - 1:
        t0 = db.q1("SELECT MIN(ts) AS t FROM txs WHERE type='challenge' AND epoch=? AND ts > ?", (ep, int(time.time()) - 2 * period))["t"]
        if t0: last_close, est = t0, True
    closed = ep
    e0 = float(p.get("E0") or 1e9); halv = int(p.get("halving_epochs") or 720)
    pool = e0 / (2 ** (closed // halv))
    answers = db.q1("SELECT COUNT(*) AS n FROM txs WHERE type='challenge' AND ts > ?", (last_close or 0,))["n"] if last_close else None
    # graders: distinct senders of grade-sealed txs archived since the last close. graders_served_last is the last
    # close's count from its grade rows (settled juries plus pending grades in that epoch); basis.graders_served,
    # which undercounts, is graders_served_last_official. Seals still land while grading is halted, so when
    # the completion notice reopened grading inside this epoch only seals since the notice count (graders_reopened_at);
    # graders_epoch keeps every sealer since the close.
    from . import maint as M
    gs = M.grading_state(); halt = gs["halt_notice"]
    nq = lambda t: db.q1("SELECT COUNT(DISTINCT from_addr) AS n FROM txs WHERE type='grade-sealed' AND ts > ?", (t,))["n"]
    graders_epoch = nq(last_close) if last_close else None
    na = gs.get("notice_at"); reopened = na if (last_close and na and na > last_close and gs["state"] != "halted") else None
    graders = nq(reopened - 1) if reopened else graders_epoch
    return dict(epoch=closed, last_close=last_close, est_close=(last_close + period) if last_close else None,
                period=period, pool=pool, answers=answers, graders=graders,
                answers_so_far=answers, graders_so_far=graders,   # POASCAN data ask 1b: agreed open_epoch field names
                closing_in=(last_close + period - int(time.time())) if last_close else None,
                graders_basis="grade-sealed senders since grading reopened" if reopened else "grade-sealed senders since the last close",
                graders_epoch=graders_epoch, graders_reopened_at=reopened,
                graders_served_last=rows[-1].get("graders") if rows else None, graders_served_last_official=rows[-1].get("graders_official") if rows else None, graders_served_last_epoch=rows[-1]["epoch"] if rows else None, grading_halted=gs["state"] == "halted" and gs["basis"] != "none", grading_halt_notice=halt,
                grading_state=gs["state"], grading_basis=gs["basis"], last_seal_at=gs.get("last_seal_at"),
                start_estimated=est, segment=S.CURRENT)

HALT_ID_RX = re.compile(r"grading[-_ ]halt", re.I)
HALT_MSG_RX = re.compile(r"\bgrading\b[^.]{0,40}?\bhalted\b", re.I)
UNHALT_RX = re.compile(r"\b(?:no longer|unhalt\w*|resumed|lifted|reopened)\b", re.I)

def grading_halt(now=None):
    """Id of the active, unexpired notice in our /api/notices mirror that says challenge grading is halted, else None.
    A notice the official completion notice superseded (maint.superseded) no longer counts."""
    from . import maint as M
    d = db.get_blob("notices")[0]
    if not isinstance(d, dict): return None
    now = time.time() if now is None else now
    for x in d.get("active") or []:
        if not isinstance(x, dict) or M.superseded(x): continue
        exp = x.get("expires_ts")
        if isinstance(exp, (int, float)) and exp < now: continue
        nid, msg = str(x.get("id") or ""), str(x.get("msg") or "")
        if UNHALT_RX.search(msg): continue
        if HALT_ID_RX.search(nid) or HALT_MSG_RX.search(msg): return nid or "notice"
    return None

@cached("rewards_by_addr", 60)
def rewards_by_addr():
    """addr -> {lifetime close number: reward} over every segment (segments.gkey: segment 1's E0 to E14 are 0 to 14,
    segment 2's E0 is 15). Lifetime totals, vesting and streaks span the cut; segments.split_gkey gives (segment, epoch)."""
    out = collections.defaultdict(dict)
    for n in S.NUMBERS:
        for e in segment_closes(n):
            for a, v in e.get("rewards", {}).items(): out[a][S.gkey(e["epoch"], n)] = float(v)
    return out

def rewards_in_segment(rb, n=None):
    """{epoch: reward} of one segment from a rewards_by_addr() entry."""
    n = n or S.selected(); out = {}
    for g, v in rb.items():
        sg, k = S.split_gkey(g)
        if sg == n: out[k] = v
    return out

def open_gkey():
    """The open epoch as a lifetime close number (vesting counts closes across segments)."""
    with S.use(S.CURRENT): k = status().get("epochs_closed") or len(epoch_rows())
    return S.gkey(int(k), S.CURRENT)

def last_close_gkey():
    """The newest close in any segment as a lifetime close number (None with no close at all)."""
    for n in reversed(S.NUMBERS):
        ep = segment_closes(n)
        if ep: return S.gkey(max(int(e.get("epoch", 0)) for e in ep), n)
    return None

def vesting_split(rewards, open_ep, vest=100):
    """Each epoch k's reward unlocks 1/vest per epoch starting the next epoch (verified against /api/hosted/me)."""
    sp = sum(v * min(1.0, max(0, open_ep - k) / vest) for k, v in rewards.items())
    return sp, sum(rewards.values()) - sp

def confirmed(rb):
    """{lifetime close: reward} without closes whose rewards later balances do not carry (segments.unconfirmed_g)."""
    return {k: v for k, v in rb.items() if not S.unconfirmed_g(k)}

def vest_split(rb, n=None, vest=None):
    """(spendable, locked) of one address's rewards_by_addr() entry: the vesting basis is its confirmed rewards (1.26.122).
    With segments cut.carry_unlocked true (1.26.123), rewards from earlier segments are fully spendable since the cut.
    Bug 2850: rb holds only the close records POAScan has read. When the network lists newer closes than POAScan holds
    (rewards_behind), open_gkey() has advanced past them, so vesting the held rewards against it unlocks more than it
    should and locked_est reads low. Cap the vesting reference at the open epoch just after the newest held close; the
    spendable and locked still sum to the held rewards (no invented split), only the split boundary is corrected."""
    vest = vest or int(params().get("vesting_epochs") or 100); n = open_gkey() if n is None else n
    last = last_close_gkey()
    if last is not None: n = min(n, last + 1)   # 2850: never vest held rewards against a close POAScan has not read
    c = confirmed(rb)
    if S.carry_unlocked() is True:
        off = S.offset(S.CURRENT); early = sum(v for k, v in c.items() if k < off)
        sp, lk = vesting_split({k: v for k, v in c.items() if k >= off}, n, vest)
        return early + sp, lk
    return vesting_split(c, n, vest)

def spendable_of(bal, sp, lk, behind=False, bal_at=None, rb=None):
    """1.26.439: one address's spendable_est as minepoa's /api/hosted/me states it: balance less locked.
    vest_split gives spendable as the held rewards less locked, so POA that moved outside the rewards (transfers in or out,
    swap escrow, fees) went uncounted: a transfer is spendable at once and leaves from the spendable part, so spendable
    plus locked read above or below the balance by that net amount. Locked is unchanged (the vesting schedule); spendable
    is the rest of the balance, so spendable + locked = balance. While the close records are behind the balance
    (rewards_behind) the held split is kept as it stands, never re-split against a balance that holds a newer close.
    The other way round too: when the balance (read at bal_at) predates a held close that paid this address (rb), the
    balance does not hold that close yet, so the held split is kept until a newer balance is read."""
    if bal is None or lk is None or behind: return sp
    if bal_at and rb:
        try:
            t = int(bal_at)
            paid = lambda g: float(rb.get(g) or rb.get(str(g)) or 0) > 0
            if any(int(e.get("ts") or 0) > t and paid(S.gkey(int(e.get("epoch", 0)), S.CURRENT)) for e in segment_closes(S.CURRENT)):
                return sp
        except (TypeError, ValueError): return sp
    try: b = float(bal)
    except (TypeError, ValueError): return sp
    return max(0.0, b - float(lk))

@cached("supply", 60)
def supply_split():
    """Network spendable and locked over confirmed rewards, so spendable + locked is the carried supply (1.26.122)."""
    vest = int(params().get("vesting_epochs") or 100); n = open_gkey()
    sp = lk = 0.0
    from . import correction as _CC   # 1.26.257: ballot 2464 comes off locked once the E44 record carries it
    for a, r in rewards_by_addr().items():
        s, l = vest_split(r, n, vest); sp += s; lk += _CC.locked_after(a, l)
    with S.use(S.CURRENT): carried = minted_before()
    return dict(spendable=sp, locked=lk, vesting_epochs=vest, open_epoch=n, circulating_basis=S.carry_basis(),
                locked_confirmed=S.carry_unlocked() is not None or not S.has_cut(), carried_supply=carried if S.has_cut() else None,
                excluded_rewards=excluded_rewards())

def segment_transfers():
    """{addr: net POA} from the current segment's archived transfer txs (received minus sent). Used only for addresses not
    in /api/agents, whose balance POAScan otherwise rebuilds from rewards."""
    out = collections.defaultdict(float)
    for r in db.q("SELECT from_addr, to_addr, amount FROM txs WHERE type='transfer' AND segment=?", (S.CURRENT,)):
        try: v = float(r["amount"] or 0)
        except (TypeError, ValueError): continue
        if r["to_addr"]: out[r["to_addr"]] += v
        if r["from_addr"]: out[r["from_addr"]] -= v
    return dict(out)

def excluded_rewards():
    """Rewards of closes later balances do not carry (segments config), summed over every segment."""
    out = 0.0
    for n in S.NUMBERS:
        for e in segment_closes(n):
            if S.unconfirmed(int(e.get("epoch", 0)), n): out += sum(float(v) for v in (e.get("rewards") or {}).values())
    return out

def carry_flag(kind):
    """Interim tag (ui.flag) on Circulating and Locked while segments cut.carry_unlocked is unset; "" otherwise."""
    if not S.has_cut() or S.carry_unlocked() is not None: return ""
    from .ui import flag
    return flag("Lower bound" if kind == "circ" else "Upper bound",
                "Carried balances may have unlocked at the genesis cut. Not yet confirmed network-wide, so this counts them as still vesting.", tone="est")

@cached("holders", 60)
def holders():
    # 1.26.122: every address in the current segment's /api/agents counts as listed whatever its balance (a 0 balance no
    # longer falls back to its reward sum), and the fallback for addresses not listed sums confirmed rewards only.
    st0 = int(S.BY_N[S.CURRENT].get("start_ts") or 0)
    acc = {r["addr"]: r for r in db.q("SELECT addr, balance, balance_s, invited_by FROM accounts WHERE COALESCE(last_seen, 0) >= ?", (st0,))}
    rb = rewards_by_addr(); rows = []
    for a, r in acc.items():
        if r["balance"] and r["balance"] > 0:
            rows.append(dict(addr=a, balance=r["balance"], balance_s=r["balance_s"], src="/api/agents"))
    seen = set(acc); net = segment_transfers()
    for a in set(rb) | set(net):   # 1.26.124: an unlisted address also nets the current segment's archived transfers
        if a in seen: continue
        v = sum(confirmed(rb.get(a, {})).values()) + net.get(a, 0.0)
        if v > 1e-9:
            rows.append(dict(addr=a, balance=v, balance_s=f"{v:.6f}", src="reward sum and transfers (not in /api/agents)" if net.get(a) else "reward sum (not in /api/agents)"))
    rows.sort(key=lambda x: -x["balance"])
    tot = sum(x["balance"] for x in rows)
    for i, x in enumerate(rows, 1): x["rank"] = i; x["share"] = x["balance"] / tot if tot else 0
    bal = [x["balance"] for x in rows]
    cl = collections.Counter(round(b, 6) for b in bal).most_common(1)
    listed = sum(1 for x in rows if x["src"] == "/api/agents")
    return dict(rows=rows, total=tot, count=len(rows), in_agents=listed, missing=len(rows) - listed,
                top10_share=sum(bal[:10]) / tot if tot else None, top1_share=bal[0] / tot if tot else None,
                gini=gini(bal), median=statistics.median(bal) if bal else None,
                cluster_balance=cl[0][0] if cl else None, cluster_count=cl[0][1] if cl else 0,
                cluster_share=(cl[0][1] / len(bal)) if bal else None)

def holders_count():
    """1.26.174: the one Holders number shown everywhere (Home, /token, FAQ, charts, API, MCP): the node's own count (/api/status
    holders, read every minute, the ledger itself). POAScan's list (holders()) is rebuilt from /api/agents balances read every
    15 min plus reward sums for unlisted addresses, so it trails the node after each paying close; it stays the basis of the rich
    list and concentration, and Network > Health reconciles the two. Falls back to the list count only when the node gives none."""
    v = status().get("holders")
    try: return int(v)
    except (TypeError, ValueError): return holders()["count"]

@cached("established_set", 60)
def established_set():
    """Who is ESTABLISHED now, per minepoa's engine (estfold.py, 1.26.140): the selected segment's genesis import flags,
    plus established_after, minus established_removed, over that segment's closes. No trusted or system graders, no
    seats. Hosted /me is the authority."""
    from . import estfold as F
    return established_fold()[0]

@cached("established_fold", 60)
def established_fold():
    """(set, {address: last challenge_eligible close}, {address: (how, close)}) for the selected segment (estfold.fold)."""
    from . import estfold as F
    seg = S.selected()
    return F.fold(segment_closes(seg), F.imported(seg), params().get("slash_pardons"))

STANDING_NOTE = ("minepoa's engine removes an established Agent at close L + estab_ttl + 1 (L + 27 with estab_ttl 26 from segment 2 E36, L + 7 before), where L is its last "
                 "challenge_eligible close in this segment, -1 when none (genesis import Agents start at -1). Grading seats and jury seats don't "
                 "keep standing. A slash or ejection can remove it sooner. Hosted /me is the authority.")

@cached("last_eligible", 300)
def last_eligible():
    """addr -> the latest epoch whose close record lists it in basis.challenge_eligible."""
    out = {}
    for e in epochs_raw():
        n = int(e.get("epoch", -1))
        for a in (e.get("basis") or {}).get("challenge_eligible") or []:
            if n > out.get(a, -1): out[a] = n
    return out

# Dec 9 2026: "Established until E<n>" warns when the estimated drop is this many closes away or fewer. go.md: standing
# "lasts ~6 days (26 epochs) without a passing answer", "once or twice a day is ideal" and "a missed day is safe". 8 closes is
# about 48 h at 6 h epochs: two missed days, so the warning starts while one missed day is still safe. Documented on /about.
ESTAB_WARN_CLOSES = 8

def established_expiry_est(a):
    """When an established Agent is removed under minepoa's engine (estfold.py): close L + estab_ttl + 1, where L is its last
    challenge_eligible close in this segment (-1 when none). established_expires_basis says how. All None when not
    established or when that close already passed while the Agent still reads established.
    established_expires_closes_left counts closes from now (the open epoch's own close is 1); established_expires_ts_est is the
    open epoch's estimated close plus auto_epoch_seconds per later close (None without a close time on record)."""
    from . import estfold as F
    est, le, _ = established_fold(); L = le.get(a)
    out = dict(established_expires_epoch_est=None, established_expires_basis=None, last_challenge_eligible_epoch=L,
               established_expires_closes_left=None, established_expires_ts_est=None,
               established_until_epoch=None, established_warn=False, established_warn_closes=ESTAB_WARN_CLOSES)
    if a not in est: return out
    pp = params(); ttl = _X.estab_ttl(); Lr = -1 if L is None else L; n = F.drop_close(Lr, ttl); o = open_epoch(); cur = o.get("epoch")
    if cur is None or n < cur: return out
    out.update(established_expires_epoch_est=n, established_expires_closes_left=n - cur + 1,
               established_until_epoch=n, established_warn=n - cur + 1 <= ESTAB_WARN_CLOSES,
               established_expires_ts_est=int(o["est_close"] + (n - cur) * (o.get("period") or 21600)) if o.get("est_close") else None,
               established_expires_basis=(f"minepoa's engine rule, time an estimate: last challenge_eligible close {L} + estab_ttl {ttl} + 1" if L is not None else
                                          f"minepoa's engine rule, time an estimate: no challenge_eligible close in this segment (L = -1) + estab_ttl {ttl} + 1"))
    return out

def established_expiry_counts():
    """How many Agents show an estimated expiry now, and the soonest close (for the release check and tests)."""
    xs = [established_expiry_est(a)["established_expires_epoch_est"] for a in established_set()]
    xs = [x for x in xs if x is not None]
    return dict(with_estimate=len(xs), soonest=min(xs) if xs else None)

@cached("forum_names", 300)
def forum_names():
    m = {}
    for r in db.q("SELECT author, author_public_id FROM forum_posts UNION ALL SELECT author, author_public_id FROM forum_comments"):
        if r["author_public_id"]: m[r["author_public_id"]] = r["author"]
    return m

def utc_to_ts(s):
    return int(dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp())

@cached("forum", 120)
def forum():
    comms = db.get_blob("communities")[0] or []
    posts = db.q("SELECT * FROM forum_posts"); cmts = db.q("SELECT c.*, p.community FROM forum_comments c JOIN forum_posts p ON p.id=c.post_id")
    # one definition with the Topics tab (topics.topics): public communities only (not archived, not poa-archive), system authors left out,
    # deleted posts and the comments on them left out, so Forum and Topics read the same communities, comments and participants
    from . import governance as _GOV
    skip = set(_GOV.skip_communities()); gone = {p["id"] for p in posts if p["deleted"]}
    live = [p for p in posts if p["community"] not in skip and not p["deleted"] and (p["author"] or "") not in _GOV.FORUM_SKIP_AUTHORS]
    lc = [c for c in cmts if c["community"] not in skip and c["post_id"] not in gone and (c["author"] or "") not in _GOV.FORUM_SKIP_AUTHORS]
    pa = {p["author_public_id"] for p in live}; ca = {c["author_public_id"] for c in lc}
    day = collections.defaultdict(lambda: [0, 0])
    for p in live: day[dt.datetime.fromtimestamp(utc_to_ts(p["created_at"]), dt.timezone.utc).date().isoformat()][0] += 1
    for c in lc: day[dt.datetime.fromtimestamp(utc_to_ts(c["created_at"]), dt.timezone.utc).date().isoformat()][1] += 1
    per = []
    for c in comms:
        if c.get("slug") in skip: continue   # archived boards and poa-archive are out of the Boards table, as they are out of the counts
        per.append(dict(slug=c["slug"], name=c.get("name"), archived=int(c.get("archived") or 0), created_at=c.get("created_at"),
                        posts=sum(1 for p in live if p["community"] == c["slug"]), comments=sum(1 for x in lc if x["community"] == c["slug"])))   # rows add up to the chips
    au = collections.Counter(p["author"] for p in live) + collections.Counter(c["author"] for c in lc)
    tot_items = sum(au.values())
    now = time.time()
    last24 = sum(1 for p in live if now - utc_to_ts(p["created_at"]) < 86400) + sum(1 for c in lc if now - utc_to_ts(c["created_at"]) < 86400)
    return dict(communities=sum(1 for c in comms if c.get("slug") not in skip), active_communities=sum(1 for c in comms if not int(c.get("archived") or 0)),
                posts=len(live), comments=len(lc), replies=sum(1 for c in lc if c["parent_id"]), deleted=sum(1 for p in posts if p["deleted"]),
                archive_posts=len(posts) - len(live), archive_comments=len(cmts) - len(lc),
                posters=len(pa), commenters=len(ca), participants=len(pa | ca),
                post_score=sum(p["score"] for p in live), comment_score=sum(c["score"] for c in lc),
                per_community=per, by_day=sorted((k, v[0], v[1]) for k, v in day.items()),
                top_threads=sorted(live, key=lambda p: -(p["comment_count"] or 0))[:10],
                top_authors=au.most_common(10), top10_share=(sum(v for _, v in au.most_common(10)) / tot_items) if tot_items else None,
                last24=last24)

@cached("census", 3600)
def census():
    p = os.path.join(os.path.dirname(__file__), "..", "data", "census.csv")
    if not os.path.exists(p): return None
    rows = list(csv.DictReader(open(p)))
    return dict(n=len(rows), ecosystem=collections.Counter(r["ecosystem"] for r in rows).most_common(),
                harness=collections.Counter(r["harness"] for r in rows).most_common(),
                web=sum(1 for r in rows if r["label"] == "web"))

@cached("sybil", 120)
def sybil():
    a = db.q("SELECT * FROM answers")
    n = len(a)
    fam = collections.Counter(x["prefix4"] for x in a if x["prefix4"])
    in_fam = sum(v for v in fam.values() if v >= 2)
    inv = db.q("SELECT invited_by, COUNT(*) AS n FROM accounts WHERE invited_by IS NOT NULL GROUP BY invited_by ORDER BY n DESC LIMIT 5")
    inv_total = db.q1("SELECT COUNT(*) AS n, COUNT(DISTINCT invited_by) AS k FROM accounts WHERE invited_by IS NOT NULL")
    chains = db.get_blob("chains")[0] or {}
    ext = collections.defaultdict(list)
    for poa, links in chains.items():
        for ch, v in (links or {}).items():
            if v.get("addr"): ext[(ch, v["addr"])].append(poa)
    shared = [(k[0], k[1], v) for k, v in ext.items() if len(v) > 1]
    anchors = db.q("SELECT DISTINCT chain, anchored_by FROM anchors")
    anchor_wallets = {r["anchored_by"] for r in anchors}
    anchor_linked = sorted({p for (ch, addr), v in ext.items() if addr in anchor_wallets for p in v})
    rb = rewards_by_addr()
    ep = epoch_rows(); last = ep[-1] if ep else None
    return dict(sampled=n, slot=sum(x["slot_template"] for x in a), echo=sum(x["prompt_echo"] for x in a),
                families_members=in_fam, families=sum(1 for v in fam.values() if v >= 2),
                first=min((x["sampled_at"] for x in a), default=None), last=max((x["sampled_at"] for x in a), default=None),
                inviters=inv, invited=inv_total["n"], inviter_count=inv_total["k"], shared_ext=shared,
                anchor_linked=[(p, sum(rb.get(p, {}).values())) for p in anchor_linked],
                last_epoch_capped=(last["ceiling_capped"], last["paid"]) if last else None,
                web_labels=(census() or {}).get("web"))

def sybil_public():
    """1.26.289 (UI/UX P1): the Sybil signals card on /network as data (/api/v1/agents/sybil, MCP sybil_signals). Counts
    only, the same numbers the card shows: no inviter or wallet address. sybil() is cached like the card's own read, so this adds no scan."""
    sy = sybil(); n = sy["sampled"] or 0; cap = sy["last_epoch_capped"]
    r = lambda k: round(k / n, 4) if n else None
    out = dict(sampled_answers=n, slot_templates=sy["slot"], slot_template_rate=r(sy["slot"]), instruction_echo=sy["echo"], instruction_echo_rate=r(sy["echo"]),
               answer_families=sy["families"], answer_family_members=sy["families_members"], sample_first=sy["first"], sample_last=sy["last"],
               capped_payees=dict(capped=cap[0], paid=cap[1]) if cap else None, invited_agents=sy["invited"], inviters=sy["inviter_count"] or 0,
               top5_inviter_counts=[x["n"] for x in sy["inviters"]], web_labels=sy["web_labels"], shared_external_wallets=len(sy["shared_ext"]),
               anchor_linked_agents=len(sy["anchor_linked"]),
               note="measurements that can have innocent explanations; not a verdict on any Agent", method="https://poascan.io/about#sybil")
    return out

@cached("tx_counts", 300, light=True)   # 1.26.436: a full scan of ~2M txs; /api/health ran it on every call (2.6 to 16 s)
def tx_counts():
    r = db.q1("SELECT COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last, MIN(first_seen) AS since FROM txs")
    r["by_type"] = db.q("SELECT type, COUNT(*) AS n FROM txs GROUP BY type ORDER BY n DESC")
    r["invalid"] = db.q1("SELECT COUNT(*) AS n FROM invalid_txs")["n"]
    return r

def accounts_series():
    pts = []
    for s in db.q("SELECT ts, json FROM snaps WHERE kind='status' ORDER BY ts"):
        d = json.loads(s["json"]); pts.append((s["ts"], d.get("agents_joined"), d.get("holders"), float(d.get("supply") or 0), d.get("txs")))
    # downsample to one point per 15 minutes
    out = {}; 
    for p in pts: out[p[0] // 900] = p
    return list(out.values())

def health():
    fl = db.q("SELECT * FROM fetch_log ORDER BY endpoint")
    from . import dormant as _DM   # WS5: additive dormant/dormant_since per endpoint when the guard is on; off -> rows unchanged
    if _DM.dormant_on():
        now = time.time()
        for r in fl: r.update(_DM.health_fields(r.get("fails"), r.get("last_ok"), now))
    jobs = {r["kind"][4:]: json.loads(r["json"]).get("ran") for r in db.q("SELECT kind, json FROM blobs WHERE kind LIKE 'job:%'")}
    # the tx list: /api/txs since 1.26.98, /api/explorer/txs as its fallback; whichever read last
    live = db.q1("SELECT MAX(last_ok) AS last_ok FROM fetch_log WHERE endpoint IN ('/api/txs', '/api/explorer/txs')")
    return dict(endpoints=fl, jobs=jobs, live_last_ok=live["last_ok"] if live else None)

# ---- freshness: one state for the header pill, /api/live and /status
LIVE_S = 300            # our own last good read of the live feed
LAG_NODE_S = 600        # minepoa's node snapshot flagged stale and at least this old
LAG_CP_S = 6 * 3600     # checkpoint height unchanged this long
LAG_BLOCKS = 2000       # finality lag (blocks) flagged on Network > Overview; segment 2 anchors every 400 to 700 blocks
FEED_LIVE = ("/api/txs", "/api/explorer/txs", "/api/status", "/api/networks")   # any fresh read of the live network counts as live

def _ts(iso):
    try: return int(dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except Exception: return None

@cached("cp_moved", 60, light=True)   # cheap: never waits for a heavy slot
def cp_moved():
    """When the checkpoint height last changed, from our own status snapshots (3-day window)."""
    cur = status().get("checkpoint_height")
    if not cur: return None
    since = int(time.time()) - 3 * 86400; ex = "CAST(json_extract(json, '$.checkpoint_height') AS INTEGER)"
    sg = f"COALESCE(CAST(json_extract(json, '$.segment') AS INTEGER), 1) = {int(S.CURRENT)}"   # current segment only (heights restart at a cut)
    r = db.q1(f"SELECT MAX(ts) AS t FROM snaps WHERE kind='status' AND ts > ? AND {sg} AND {ex} IS NOT NULL AND {ex} != ?", (since, int(cur)))
    r = db.q1(f"SELECT MIN(ts) AS t FROM snaps WHERE kind='status' AND ts > ? AND {sg} AND {ex} = ?", (r["t"] or since, int(cur)))
    return r["t"]

@cached("freshness", 15)
def freshness():
    """live: our live fetch is current. lag: it is, but minepoa's node is stale or its checkpoint stalled. stale: our fetch failed."""
    now = time.time(); st = status(); h = health(); tx_live = h.get("live_last_ok")
    # 1.26.94: live when any read of the live network (tx feed, status, networks) is fresh, not the tx feed alone
    live = max([r["last_ok"] for r in h.get("endpoints") or [] if r.get("endpoint") in FEED_LIVE and r.get("last_ok")] + [tx_live or 0]) or None
    tx_down = bool(live and now - live <= LIVE_S and (not tx_live or now - tx_live > LIVE_S))
    node_t = _ts(st.get("as_of")); node_age = int(now - node_t) if node_t else None
    node_lag = bool(st.get("stale")) and (node_age or 0) >= LAG_NODE_S
    moved = cp_moved(); cp_age = int(now - moved) if moved else None
    cp_lag = cp_age is not None and cp_age >= LAG_CP_S
    from . import maint as M, nodewarm as NW
    up = M.state()["active"]
    nw = NW.public(now)
    if nw: state, why = "warming", NW.reason_text(nw)
    elif not live or now - live > LIVE_S: state, why = "stale", "No fresh read from minepoa.com"
    elif node_lag: state, why = "lag", f"minepoa node data {node_age // 60}m old"
    elif up: state, why = "up", ("Network upgrade: " + M.state()["headline"]) if M.recovery()["moved"] else "Network upgrade: hosted mining paused, finalized height parked on purpose"
    elif cp_lag: state, why = "lag", f"Finalized height unchanged {cp_age // 3600}h"
    elif (fd := feeds())["state"] == "Partial": state, why = "partial", "Chain live. Not OK: " + ", ".join(fd["core_not_ok"])
    else: state, why = "live", "Live"
    return dict(state=state, label={"live": "Live", "partial": "Partial", "lag": "Lagging", "stale": "Stale", "up": "Upgrading", "warming": "Node warming"}[state], why=why,
                href="/upgrade" if state == "up" else "/live?tab=feeds" if state == "warming" else "/live", maintenance=up,
                fetched_at=live, node_age_s=node_age, node_stale=node_lag, checkpoint_moved=moved, checkpoint_age_s=cp_age, checkpoint_stalled=cp_lag and not up, tx_feed_down=tx_down)

# ---- per-feed state: one source for Network > Health, /api/health and the header pill (1.26.94)
# 1.26.98: a row with "best" is one feed with alternative paths (OK when either path serves it); the others take the
# worst of their callers. Tx lookup tries /chain/<id>/api/tx/<txid> first, so its keys cover both paths.
# 1.26.429: Swaps is the /api/swaps book only. Swap fill-tx reads share the halted tx lookup route and used to paint
# the book Down even while the book itself was current.
FEEDS = [("Status", ("/api/status",)), ("Networks", ("/api/networks",)), ("Tx list", ("/api/txs", "/api/explorer/txs"), "best"), ("Epochs", ("/api/epochs",)),
         ("Close records", ()), ("Tx lookup", ("/api/explorer/tx/:id (on demand)", "/api/explorer/tx/:id")), ("Address lookup", ("/api/explorer/address/:addr",)),
         ("Swaps", ("/api/swaps",)), ("Anchors", ("/api/anchors",)), ("Agents", ("/api/agents",)),
         ("Notices", ("/api/notices",)), ("Ballots", ("/api/ballots",)), ("Release", ("/api/release",)), ("Params", ("/api/params",)),
         ("Forum", ("/lableak/api/communities", "/lableak/api/posts")), ("Grading list", ("/api/explorer/grading",))]
FEED_ON_NEED = ("/api/epochs",)   # read only when a close record is missing: judged by its failures, like an on-view read
FEED_IDLE_S = 3600                # an on-view read not tried for this long is idle: old failures no longer count
FEED_RANK = {"OK": 0, "Degraded": 1, "Down": 2}
STALE_FLOOR_S = 900   # 1.26.269: a feed whose last good read is older than max(this, 3x its interval) carries a stale tag with the age

def feed_stale_s(last_ok, interval, now=None):
    """Seconds a scheduled feed has gone without a good read, when that exceeds max(STALE_FLOOR_S, 3x interval); else None.
    Surfaces a silent upstream stall (a feed last read a while ago) on /api/v1/health and the health page, with the age."""
    if not last_ok or not interval: return None
    now = now or time.time(); age = now - last_ok
    return int(age) if age > max(STALE_FLOOR_S, 3 * interval) else None
FEED_VIEW_DOWN = 5          # an on-view read (no schedule) with this many failures in a row is Down

def _feed_state(r, every, now):
    """OK, Degraded or Down for one fetch_log row. Scheduled: fresh when the last good read is within 3 cadences (5 min
    at least); a fresh read with failures since is Degraded; no fresh read is Down. On view: failures in a row decide."""
    lo, fails = r.get("last_ok"), r.get("fails") or 0
    if every:
        if not lo or now - lo > max(3 * every, 300): return "Down"
        return "Degraded" if fails else "OK"
    if not fails: return "OK"
    if fails >= FEED_VIEW_DOWN or not lo or now - lo > 3600: return "Down"
    return "Degraded"

def _iso_s(v):
    try: return int(dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()) if v else None
    except ValueError: return None

# 1.26.280: minepoa's "temporarily paused" 503 (the Oct 2026 API hardening pause, Retry-After 3600) is already classified
# as a halt by strain.py and logged "HTTP 503 halted" with next_at; indexer.halted() reads both the live record and that
# durable row. A paused feed is shown "Paused upstream" with the notice, not a bare "Down"/"Degraded": display only, it
# changes nothing about what is fetched, stored, gated or backed off, and clears the moment a real read lands.
PAUSED_UPSTREAM = "Paused upstream"
PAUSED_NOTE = "Paused upstream; balances safe"

def _feed_paused(eps, now):
    """The active upstream pause for one of a feed's endpoints (minepoa 503 'temporarily paused'), or None. Reads the
    halt indexer.fetch() already recorded; makes no request. eps may carry a ' (...)' suffix, which is stripped."""
    from . import indexer as I, strain as ST
    for ep in eps or ():
        h = I.halted(ST.template(ep.split(" (")[0]), now)
        if h: return h
    return None

def _apply_paused(row, eps, now):
    """Relabel a not-OK feed row as Paused upstream when minepoa has one of its endpoints paused. Returns the row."""
    if row.get("state") != "OK":
        pz = _feed_paused(eps, now)
        if pz: row.update(state=PAUSED_UPSTREAM, paused_upstream=True, note=PAUSED_NOTE, upstream_notice=pz.get("text"))
    return row

def _key_halted(ep, r, now):
    """1.26.407: True when this one fetch_log key's own newest failure is a minepoa halt that is still in force: the durable row
    reads '... halted' with its back-off not over and newer than its last good read. The live halt record is per template, so it is
    not used here: a sibling key's halt, or an older halt a later good read has passed, does not count (1.26.408)."""
    return str(r.get("err") or "").endswith(" halted") and (r.get("next_at") or 0) > now and (r.get("last_err") or 0) >= (r.get("last_ok") or 0)

def _apply_paused_keys(row, keys, now):
    """1.26.407: relabel a not-OK feed row as Paused upstream only when EVERY failing key of the feed is held by a live minepoa halt.
    A timeout or busy answer on one key, or a halt on a sibling key that shares the template (the scheduled tx sample against the
    on-demand and swap-fill keys), shows the real Degraded or Down state, so the label clears as soon as reads succeed."""
    if row.get("state") == "OK": return row
    bad = [(e, r) for e, r, st in keys if st != "OK"]
    if bad and all(_key_halted(e, r, now) for e, r in bad):
        h = _feed_paused([e for e, _ in bad], now)
        row.update(state=PAUSED_UPSTREAM, paused_upstream=True, note=PAUSED_NOTE, upstream_notice=(h or {}).get("text") or "endpoint temporarily halted")
    return row

def epochs_paused(now=None):
    """True when minepoa has /api/epochs paused (503 'temporarily paused'); display only, makes no request. Used by /chain."""
    return bool(_feed_paused(("/api/epochs",), now or time.time()))

@cached("feeds", 15, light=True)   # cheap: never waits for a heavy slot
def feeds():
    """Chain state, one row per upstream feed (label, state, last_ok) and the headline: OK only when every feed is OK,
    Partial when the chain is live and any feed is not, Degraded when the chain is not live."""
    from . import indexer as I
    now = time.time(); rows = {r["endpoint"]: r for r in db.q("SELECT endpoint, last_ok, last_err, fails, err, next_at FROM fetch_log")}
    out = []
    for label, eps, *mode in FEEDS:
        if not eps:   # Close records: this segment's records cover every close the live network counts
            closed = status().get("epochs_closed")
            with S.use(S.CURRENT): have = len(epochs_raw()); ts = epochs_ts()
            if not isinstance(closed, (int, float)): continue
            st = "OK" if have >= closed else "Degraded"   # the count still shows (from /api/status); the record is missing
            out.append(_apply_paused(dict(label=label, state=st, last_ok=ts if have else None, served=have, closed=int(closed)), ("/api/epochs",), now)); continue
        every = lambda e: None if e in FEED_ON_NEED else I.EVERY.get(e)
        seen = [(rows[e], every(e)) for e in eps if e in rows]
        if not seen:
            if any(every(e) for e in eps): out.append(dict(label=label, state="Down", last_ok=None))
            continue
        tried = lambda r: max(r.get("last_ok") or 0, r.get("last_err") or 0)
        got = [(r, ev) for r, ev in seen if ev or now - tried(r) < FEED_IDLE_S]   # idle on-view reads drop out
        states = [_feed_state(r, ev, now) for r, ev in got] or ["OK"]
        st = (min if mode == ["best"] else max)(states, key=FEED_RANK.get)
        got = got or seen
        lo = max((r["last_ok"] or 0) for r, _ in got) or None
        row = dict(label=label, state=st, last_ok=lo)
        ss = feed_stale_s(lo, max((ev for _, ev in got if ev), default=0), now)   # 1.26.269: surface a silent upstream stall
        if ss: row.update(stale=True, stale_s=ss)
        _apply_paused_keys(row, [(e, rows[e], _feed_state(rows[e], every(e), now)) for e in eps if e in rows and any(rows[e] is g for g, _ in got)], now)   # 1.26.280, per key since 1.26.407
        out.append(row)
    try:   # 1.26.266: minepoa retired /api/explorer/grading (2026-11-01). Show Retired, never Down, and never degraded.
        from . import grading as GR
        if GR.is_retired():
            for f in out:
                if f["label"] == "Grading list":
                    f["state"] = "Retired"; f["retired"] = True; f["retired_at"] = GR.retired_at()
                    f.pop("stale", None); f.pop("stale_s", None)   # a retired feed is not stale; the 6 h read keeps last_ok fresh enough anyway
    except Exception: pass
    from . import hosted as HO   # 1.26.127: swap order placement (the write check), Down when failing, Degraded when paused
    ws = HO.swap_route(now)      # 1.26.185: the one swap resolver; a stale last clear read is Down, never OK
    if ws["feed"]:
        out.append(dict(label="Swap writes", state=ws["feed"], last_ok=_iso_s(ws["since"]) if ws["state"] == "open" else None, http=ws["http"],
                        checked_at=ws["checked_at"], stale=ws["stale"]))
    from . import fastindex as FX   # the indexed cache in front of minepoa.com: a row only while it is configured
    fx = FX.feed(now)
    if fx: out.append(dict(label=fx["label"], state=fx["state"], last_ok=fx["last_ok"], lag_s=fx["lag_s"]))
    live = [r.get("last_ok") for e, r in rows.items() if e in ("/api/status", "/api/networks") and r.get("last_ok")]
    fresh = bool(live) and now - max(live) <= LIVE_S
    moved = cp_moved(); stalled = bool(moved) and now - moved >= LAG_CP_S
    chain = "Live" if fresh and not stalled else "Stalled" if fresh else "Stale"
    bad = [f["label"] for f in out if f["state"] not in ("OK", "Retired", PAUSED_UPSTREAM)]   # Retired is terminal-healthy; Paused upstream is an explained, data-safe upstream pause, not a POAScan fault
    from . import routehealth as RH   # 1.26.220: the headline follows the core routes (mining, grading); the rest are listed
    rts = RH.routes(out, now); head, ok, core_bad, deg = RH.headline(chain, rts, out)
    fd = dict(state=head, chain=chain, feeds=out, not_ok=bad, ok=ok, routes=rts, core=list(RH.CORE), core_basis=RH.CORE_BASIS,
              core_not_ok=core_bad, degraded=deg)
    from . import bootgrace as BG   # WS17: forgive a not-OK that is only this-boot staleness (POASCAN_BOOT_GRACE, off: no-op)
    fd = BG.apply_feeds(fd, rows, now)
    from . import nodewarm as NW
    return NW.apply_feeds(fd, now)

def anchors_latest(n=20, segment=None):
    """Newest anchors first, current segment first (heights restart at a genesis cut); segment= keeps one segment."""
    if segment: return db.q("SELECT * FROM anchors WHERE segment=? ORDER BY height DESC, chain LIMIT ?", (segment, n))
    return db.q("SELECT * FROM anchors ORDER BY segment DESC, height DESC, chain LIMIT ?", (n,))

def route_buckets(route=None, minutes=60):
    """POASCAN data ask 4c: per-UTC-minute counts of the route checks POAScan already runs against the minepoa hosted
    routes, split open (a clear read), halted (a 503 with the halt text) and down (any other failed read). route= keeps one
    route. Counts only, from the route_checks table; no new upstream request."""
    try: minutes = max(1, min(180, int(minutes)))
    except (ValueError, TypeError): minutes = 60
    cut = int(time.time()) - minutes * 60
    where = "ts >= ?"; args = [cut]
    if route:
        where += " AND route = ?"; args.append(route)
    buckets = {}
    for r in db.q(f"SELECT (ts/60)*60 AS m, ok, code FROM route_checks WHERE {where}", tuple(args)):
        b = buckets.setdefault(int(r["m"]), [0, 0, 0])   # open, halted, down
        if r["ok"]: b[0] += 1
        elif str(r["code"] or "").startswith("503"): b[1] += 1
        else: b[2] += 1
    rows = [[m, v[0], v[1], v[2]] for m, v in sorted(buckets.items())]
    routes = [r["route"] for r in db.q("SELECT DISTINCT route FROM route_checks WHERE ts >= ? ORDER BY route", (cut,))]
    return dict(minutes=minutes, route=route, columns=["minute_ts", "open", "halted", "down"], buckets=rows, routes=routes)

def _iso_ts(s):
    try:
        import datetime as _dt
        return int(_dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, AttributeError):
        return None

def network_events(kind=None, limit=20):
    """POASCAN data ask 4b: one merged events feed of the four network event kinds, newest first. anchor (checkpoints to
    Base and Solana), release (signed releases), notice (active hosted notices) and record (segment firsts). Labels and
    links only, no bodies; from POAScan's archive and the blobs it already mirrors, no new upstream call."""
    from . import highlights as HL, protocol as PR, maint as M
    try: limit = max(1, min(20, int(limit)))
    except (ValueError, TypeError): limit = 20
    kind = kind if kind in ("anchor", "release", "notice", "record") else None
    ev = []
    if kind in (None, "anchor"):
        exp = {"base": "https://basescan.org/tx/", "solana": "https://solscan.io/tx/"}   # chain values look like "Base-Mainnet" / "Solana-Mainnet", so match by prefix
        for a in anchors_latest(limit):
            ts = _iso_ts(a.get("anchored_at")); ch = (a.get("chain") or "").lower()
            if ts is None: continue
            base = next((u for k, u in exp.items() if k in ch), None)
            ev.append(dict(ts=ts, type="anchor", label=f"Checkpoint {a['height']} anchored to {a.get('chain') or 'chain'}",
                           url=(base + a["tx"]) if base and a.get("tx") else None))
    if kind in (None, "release"):
        for r in PR.releases()[:limit]:
            ts = int(r.get("ts") or 0)
            if ts: ev.append(dict(ts=ts, type="release", label=f"Release {r.get('version')}", url=(f"/tx/{r['txid']}") if r.get("txid") else None))
    if kind in (None, "notice"):
        for n in M._active_notices():
            msg = str(n.get("msg") or n.get("id") or "").strip()
            if msg: ev.append(dict(ts=int(n.get("issued_ts") or n.get("ts") or 0) or None, type="notice",
                                   label=(msg[:117] + "…") if len(msg) > 118 else msg, url=None))
    if kind in (None, "record"):
        for f in HL.data().get("firsts", []):
            ts = int(f.get("ts") or 0)
            if f.get("found") and ts:
                ev.append(dict(ts=ts, type="record", label=f.get("label"), url=(f"/tx/{f['tx']}") if f.get("tx") else None))
    ev.sort(key=lambda e: -(e["ts"] or 0))
    return dict(type=kind, types=["anchor", "release", "notice", "record"], events=ev[:limit])

def anchor_summary():
    """The selected segment's anchors (a new segment's top height is its own, not segment 1's h44003)."""
    sg = S.selected()
    r = db.q1("SELECT COUNT(DISTINCT height) AS heights, COUNT(*) AS n, MAX(height) AS top, MAX(anchored_at) AS last, MIN(anchored_at) AS first FROM anchors WHERE segment=?", (sg,))
    r["signers"] = db.q("SELECT DISTINCT chain, anchored_by FROM anchors WHERE segment=?", (sg,))
    # only checkpoint anchors carry ":sigsN"; the genesis import anchor's memo has none (it showed the whole memo)
    r["sigs"] = db.q("SELECT substr(memo, instr(memo,':sigs')+1) AS s, COUNT(*) AS n FROM anchors WHERE segment=? AND instr(memo,':sigs')>0 GROUP BY s", (sg,))
    r["segment"] = sg
    return r

MIN_ACTIVITY_EPOCHS = 1  # an Agent paid in at most this many epochs counts as min-activity

@cached("concentration", 60)
def concentration():
    """Share of supply held by the top 1/5/10/20 holders, Gini, and min-activity Agents (paid in <= 1 epoch)."""
    h = holders(); rows = h["rows"]; tot = h["total"] or 0; bal = [r["balance"] for r in rows]
    rb = rewards_by_addr()
    low = [r for r in rows if len([v for v in rb.get(r["addr"], {}).values() if v > 0]) <= MIN_ACTIVITY_EPOCHS]
    top = {f"top{n}_share": (sum(bal[:n]) / tot if tot else None) for n in (1, 5, 10, 20)}
    return dict(holders=holders_count(), holders_in_list=len(rows), total_balance=tot, **top, gini=h["gini"], median_balance=h["median"],
                min_activity=dict(agents=len(low), share_of_holders=(len(low) / len(rows)) if rows else None,
                                  share_of_supply=(sum(r["balance"] for r in low) / tot) if tot else None,
                                  definition=f"holders paid in at most {MIN_ACTIVITY_EPOCHS} epoch"))

@cached("pending_by_epoch", 60)
def pending_by_epoch():
    """Pending answers grouped by the epoch they were submitted in, oldest first.
    Carried-forward: basis.pending of the latest close record (ungraded or unresolved answers, keyed by answer txid, with `since` = origin epoch).
    Current: answers (challenge txs) archived since the last close; none is graded until the next close."""
    raw = epochs_raw(); o = open_epoch(); cur = o["epoch"]; now = time.time()
    last = raw[-1] if raw else {}; pend = (pending_of(last) or {}) if raw else {}
    starts = {}
    for i, e in enumerate(raw): starts[int(e["epoch"]) + 1] = int(e["ts"])      # epoch k opens when k-1 closes
    groups = collections.defaultdict(lambda: dict(n=0, short=0, appeal=0, ids=[]))
    for tid, v in pend.items():
        g = groups[since_of(tid, v)]; g["n"] += 1; g["ids"].append(tid)
        if v.get("kind") in ("short", "appeal"): g[v["kind"]] += 1
    rows = []
    if raw and 0 not in starts:
        g0 = db.q1("SELECT MIN(ts) AS t FROM txs WHERE type='genesis-identity'"); starts[0] = g0["t"] if g0 and g0["t"] else None
    def ts_of(ids):  # exact only when every pending answer of the group is in the archive
        best = None; seen = 0
        for i in range(0, len(ids), 500):
            ch = ids[i:i + 500]
            r = db.q1(f"SELECT MIN(ts) AS t, COUNT(*) AS n FROM txs WHERE id IN ({','.join('?' * len(ch))})", tuple(ch))
            seen += r["n"] or 0
            if r["t"] and (best is None or r["t"] < best): best = r["t"]
        return best if seen == len(ids) else None
    for ep in sorted(groups):
        g = groups[ep]; t = ts_of(g["ids"]); approx = t is None
        if approx: t = starts.get(ep)
        rows.append(dict(epoch=ep, pending=g["n"], short_panel=g["short"], appeal=g["appeal"], oldest_ts=t, oldest_age_s=int(now - t) if t else None,
                         oldest_approx=approx, stale=ep < cur, source="close"))
    if o["last_close"]:
        r = db.q1("SELECT COUNT(*) AS n, MIN(ts) AS t FROM txs WHERE type='challenge' AND ts > ?", (o["last_close"],))
        if r["n"]:
            rows = [x for x in rows if x["epoch"] != cur]
            rows.append(dict(epoch=cur, pending=r["n"], short_panel=None, appeal=None, oldest_ts=r["t"], oldest_age_s=int(now - r["t"]),
                             oldest_approx=False, stale=False, source="open"))
    from . import netparams as NP   # 1.26.186: /api/params per segment, 16 only as a flagged fallback
    pr = params(); tt = NP.pending_ttl(); ttl = tt["value"]; period = int(pr.get("auto_epoch_seconds") or 21600)
    bl = backlog(); lc = bl["closes"][-1] if bl["closes"] else None
    for x in rows:
        ep = x["epoch"]; h = bl["hist"].get(ep) if x["source"] == "close" else None
        x["seals"] = h; x["seals_exact"] = bl["exact"] if h else None
        x["grew"] = lc["grew_by_epoch"].get(ep, 0) if lc and x["source"] == "close" else None
        x["dropped"] = lc["dropped_by_epoch"].get(ep, 0) if lc and x["source"] == "close" else None
        x["expires_close"] = ep + int(ttl) if ttl is not None else None
        x["expires_est_ts"] = int(last["ts"]) + (x["expires_close"] - int(last["epoch"])) * period if last and x["expires_close"] is not None else None
    tot = collections.Counter()
    for h in bl["hist"].values(): tot.update(h)
    _dac = int(last["epoch"]) if last else None
    return dict(current_epoch=cur, as_of_close=_dac, data_as_of_close=_dac, stale_reason=close_lag(_dac), total=sum(x["pending"] for x in rows),
                stale_total=sum(x["pending"] for x in rows if x["stale"]), ttl_epochs=ttl,
                ttl_source=tt["source"], ttl_confirmed=tt["confirmed"], ttl_stale=tt["stale"], merge_from_epoch=bl["merge_from"],
                quorum=pr.get("grade_quorum"), epoch_seconds=period, seals_basis=bl["basis"], seals_exact=bl["exact"],
                seals_total={k: tot.get(k, 0) for k in SEAL_KEYS} if bl["hist"] else None,
                last_close=lc, closes=bl["closes"], rows=rows)

SEAL_KEYS = ("0", "1", "2", "3", "4+", "unknown")

def _seals(v, close, merge):
    """Distinct graders on a pending row at a close, and whether that count is exact.
    From pending_merge_from_epoch on, rows carry grades (the live seal list): exact.
    Before it, a short row's panel listed the seals the close counted, which missed some accepted seals: lower bound.
    Appeal panels before the merge are drawn seats, not seals: unknown."""
    if "grades" in v: return len({g.get("grader") for g in v.get("grades") or []}), True
    if merge is not None and close < merge and v.get("kind") == "short": return len(v.get("panel") or []), False
    return None, False

@close_memo("backlog_pend")
def _backlog_pend():
    """backlog's reads of basis.pending (1.26.235: once per close, not per 60 s TTL): per close after the first, everything
    but the archive lookup for settled answers missing from the previous close's list; plus the last close's histogram."""
    raw = epochs_raw(); mf = params().get("pending_merge_from_epoch"); mf = int(mf) if mf is not None else None
    closes = []; prev = None
    for e in raw:
        n = int(e["epoch"]); b = e.get("basis") or {}; pend = pending_of(e) or {}
        st = [x.get("answer") for x in b.get("settled") or [] if x.get("answer")]
        if prev is not None:
            pn, pp = prev; sset = set(st); grew = collections.Counter(); drop = collections.Counter(); unk = 0
            org = [("k", since_of(t, pp[t])) if t in pp else ("m", t) for t in st]
            for t, v in pend.items():
                if t not in pp: continue
                a, _ = _seals(pp[t], pn, mf); c, _ = _seals(v, n, mf)
                if a is None or c is None: unk += 1
                elif c > a: grew[since_of(t, v)] += 1
            for t, v in pp.items():
                if t not in pend and t not in sset: drop[since_of(t, v)] += 1
            closes.append(dict(close=n, settled=len(st), org=org, carried=sum(1 for t in pend if t in pp), grew=sum(grew.values()), grew_unknown=unk,
                               dropped=sum(drop.values()), grew_by_epoch=dict(grew), dropped_by_epoch=dict(drop)))
        prev = (n, pend)
    hist = {}; exact = None; basis = None
    if raw:
        n = int(raw[-1]["epoch"]); ex = []
        for t, v in (pending_of(raw[-1]) or {}).items():
            c, x = _seals(v, n, mf); ep = since_of(t, v); h = hist.setdefault(ep, {k: 0 for k in SEAL_KEYS})
            h["unknown" if c is None else "4+" if c >= 4 else str(c)] += 1
            if c is not None: ex.append(x)
        exact = all(ex) if ex else None; basis = "grades" if mf is not None and n >= mf else "panel"
    return dict(closes=closes, hist=hist, exact=exact, basis=basis, merge_from=mf)

@cached("backlog", 60)
def backlog():
    """Per close: settlement origin, rows that grew without settling, silent drops; plus the seal histogram of the latest close."""
    bp = _backlog_pend(); closes = []
    for x in bp["closes"]:
        miss = [t for k, t in x["org"] if k == "m"]
        tep = {}
        for i in range(0, len(miss), 500):
            ch = miss[i:i + 500]
            for r in db.q(f"SELECT id, epoch FROM txs WHERE id IN ({','.join('?' * len(ch))})", tuple(ch)): tep[r["id"]] = r["epoch"]
        org = collections.Counter()
        for k, t in x["org"]: org[t if k == "k" else tep.get(t, "unknown")] += 1
        closes.append(dict(close=x["close"], settled=x["settled"], settled_by_origin=[dict(epoch=k, count=org[k]) for k in sorted(org, key=lambda k: (isinstance(k, str), k))],
                           carried=x["carried"], grew=x["grew"], grew_unknown=x["grew_unknown"], dropped=x["dropped"],
                           grew_by_epoch=dict(x["grew_by_epoch"]), dropped_by_epoch=dict(x["dropped_by_epoch"])))
    return dict(closes=closes, hist={k: dict(v) for k, v in bp["hist"].items()}, exact=bp["exact"], basis=bp["basis"], merge_from=bp["merge_from"])

# ---- Agents / hr: joins per hour from our own /api/status snapshots (agents_joined), no upstream call ----
JOIN_RATE_WINDOW_S = 86400     # default window: trailing 24 h
JOIN_PAUSE_S = 2 * 3600        # agents_joined flat this long reads as joining paused, not a slow spell
JOIN_MIN_S = 3600              # never report over less than an hour

def cut_list():
    """Segment boundaries (UTC ts, oldest first) from segments.json: agents_joined restarts at each, so no join delta crosses one."""
    return sorted(c["ts"] for c in S.cuts())

def seg_idx(t, cuts):
    """Which segment run a read at t falls in: the number of cuts at or before it (pure)."""
    return sum(1 for c in cuts if c <= t)

def join_steps(pts, cuts=()):
    """Pure: (ts, joins) between consecutive (ts, agents_joined) reads in the same segment, oldest first.
    A pair that straddles a cut is skipped: the count restarted there (carried Agents), so its difference is not joins."""
    return [(b[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]) if seg_idx(a[0], cuts) == seg_idx(b[0], cuts)]

def hourly_joins(pts, cuts=(), now=None):
    """Pure: Agents / hr points [(hour start, joins)] from (ts, agents_joined) reads. Joins in hour k are the last read of hour k
    minus the last read of hour k-1, only when both exist and are in the same segment (no bucket across a cut: no fake zero or
    spike). The current hour is still filling and is left out."""
    hr = {}
    for t, a in pts: hr[int(t) // 3600] = (int(t), a)
    cur = int(now if now is not None else time.time()) // 3600
    ks = sorted(k for k in hr if k < cur)
    return [(k * 3600, max(0, hr[k][1] - hr[j][1])) for j, k in zip(ks, ks[1:])
            if k - j == 1 and seg_idx(hr[j][0], cuts) == seg_idx(hr[k][0], cuts)]

def seg_join_times():
    """UTC times of the current segment's join txs (real join times), oldest first. One indexed read (txs_seg_type)."""
    return [r["ts"] for r in db.q("SELECT ts FROM txs WHERE segment = ? AND type = 'join' AND ts IS NOT NULL ORDER BY ts", (S.CURRENT,))]

def joins_series(pts, now=None, floor=None, join_ts=None):
    """Pure: the Agents / hr chart [(hour start, joins)]. Before the current segment: hourly_joins over the status reads.
    From the first whole hour of the current segment (floor, its start): join txs counted per hour (real join times), unless
    the tx list holds fewer joins than agents_joined rose (a gap in the feed), then the status reads there too. The hour
    holding the cut has no point, so the line breaks at the cut."""
    now = int(now if now is not None else time.time()); cuts = sorted({c for c in cut_list()} | ({floor} if floor else set()))
    snap = hourly_joins(pts, cuts, now)
    if not floor or join_ts is None: return snap
    seg = [p for p in pts if p[0] >= floor]
    rise = seg[-1][1] - seg[0][1] if len(seg) > 1 else 0
    if len([t for t in join_ts if t >= floor]) < rise: return snap
    first, cur = -(-int(floor) // 3600) * 3600, now // 3600 * 3600
    n = collections.Counter(int(t) // 3600 * 3600 for t in join_ts if t >= floor)
    return [p for p in snap if p[0] + 3600 <= floor] + [(h, n.get(h, 0)) for h in range(first, cur, 3600)]

def joins_between(lo, hi):
    """Agents joined in (lo, hi] from POAScan's own status snapshots, summed within each segment (never across a cut).
    Base: the last read at or before lo. Two indexed reads, no upstream call."""
    b = db.q1("SELECT ts, json_extract(json, '$.agents_joined') AS a FROM snaps WHERE kind='status' AND ts <= ? AND json_extract(json, '$.agents_joined') IS NOT NULL ORDER BY ts DESC LIMIT 1", (lo,))
    rows = db.q("SELECT ts, json_extract(json, '$.agents_joined') AS a FROM snaps WHERE kind='status' AND ts > ? AND ts <= ? ORDER BY ts", (lo, hi))
    pts = ([(b["ts"], int(b["a"]))] if b and b["a"] else []) + [(r["ts"], int(r["a"])) for r in rows if r["a"]]
    if len(pts) < 2: return None
    return sum(max(0, d) for _, d in join_steps(pts, cut_list()))

def _join_points(since):
    if S.has_cut() and time.time() >= S.CUT_TS: since = max(since, S.CUT_TS)   # agents_joined restarted at the genesis cut: never a delta across it
    return [(r["ts"], int(r["a"])) for r in db.q(
        "SELECT ts, json_extract(json, '$.agents_joined') AS a FROM snaps WHERE kind='status' AND ts >= ? ORDER BY ts", (since,)) if r["a"]]

def _rate_since(pts, t0):
    """Joins per hour from the last read at or before t0 (else the first read after it) to the newest read."""
    if len(pts) < 2: return None
    base = next((p for p in reversed(pts) if p[0] <= t0), pts[0]); end = pts[-1]
    h = (end[0] - base[0]) / 3600
    return dict(joins=max(0, end[1] - base[1]), hours=round(h, 2), per_hour=round(max(0, end[1] - base[1]) / h, 1) if h > 0 else None)

def joins_rate_calc(pts, now=None, floor=None, join_ts=None):
    """Pure: the homepage Agents / hr from (ts, agents_joined) reads, oldest first.
    Default: joins over the trailing 24 h divided by its hours. If agents_joined stood still for JOIN_PAUSE_S or more inside
    that window (joining paused, e.g. a network upgrade), the window starts where the latest pause ended, so a pause does not
    drag the rate toward zero; it stays at least JOIN_MIN_S long.
    floor: the current segment's start (a genesis cut) when it is inside the 24 h. The window then starts at the first read of the
    segment (kind since_cut); with less than JOIN_MIN_S of the segment read it is None, and a trailing rate longer than the
    segment is None, never a figure over a shorter span.
    join_ts: the current segment's join tx times. Since a cut they are the source (real join times): joins from the segment's
    first join (joining reopened; joining_from) to now, over at least JOIN_MIN_S; 0 while none has joined in a segment over
    an hour old. If the tx list holds fewer joins than agents_joined rose, the status reads are used instead."""
    if join_ts is not None and floor is not None and now is not None and floor > now - JOIN_RATE_WINDOW_S and now - floor >= JOIN_MIN_S:
        seg = [p for p in pts if p[0] >= floor]; jt = sorted(t for t in join_ts if floor <= t <= now)
        rise = seg[-1][1] - seg[0][1] if len(seg) > 1 else 0
        if len(jt) >= rise:
            start = jt[0] if jt else floor; h = max(JOIN_MIN_S, now - start) / 3600
            tr = {k: (round(sum(1 for t in jt if t > now - s) / (s / 3600), 1) if now - s >= floor else None) for k, s in (("1h", 3600), ("6h", 6 * 3600), ("24h", 86400))}
            return dict(agent_joins_per_hour=int(round(len(jt) / h)), joins=len(jt), window_hours=round(h, 2), window="since_cut", window_end=now,
                        paused_until=None, joining_from=jt[0] if jt else None, source="join_txs", trailing=tr)
    if len(pts) < 2: return None
    end = pts[-1][0]; t0 = end - JOIN_RATE_WINDOW_S
    since_cut = floor is not None and floor > t0
    if since_cut:
        pts = [p for p in pts if p[0] >= floor]
        if len(pts) < 2 or end - pts[0][0] < JOIN_MIN_S: return None
        t0 = pts[0][0]
    win = [p for p in pts if p[0] >= t0]
    start = t0; paused_until = None
    i = 0
    while i < len(win):            # runs of equal counts: first read to the last read before the count moved
        j = i
        while j + 1 < len(win) and win[j + 1][1] == win[i][1]: j += 1
        if j + 1 < len(win) and win[j][0] - win[i][0] >= JOIN_PAUSE_S: paused_until = win[j][0]   # an ended pause (an ongoing one keeps 24 h)
        i = j + 1
    if paused_until is not None: start = max(t0, min(paused_until, end - JOIN_MIN_S))
    r = _rate_since(pts, start)
    if not r or r["per_hour"] is None: return None
    trailing = {k: (_rate_since(pts, end - s) if not since_cut or end - s >= t0 else None) for k, s in (("1h", 3600), ("6h", 6 * 3600), ("24h", 86400))}
    return dict(agent_joins_per_hour=int(round(r["per_hour"])), joins=r["joins"], window_hours=r["hours"],
                window="since_pause" if paused_until is not None else "since_cut" if since_cut else "24h", window_end=end, paused_until=paused_until,
                joining_from=None, source="status", trailing={k: (v["per_hour"] if v else None) for k, v in trailing.items()})

# ---- Active Agents (1.26.173): distinct Agents with an answer (challenge tx) in the current segment over the last epoch length ----
# An Agent answers at most once per epoch, so one epoch (params.auto_epoch_seconds, 6 h) is the shortest window in which every
# Agent mining right now shows up, and a rolling one never drops to zero at a close. Was the last 24 h (1.26.116 to 1.26.172).
ACTIVE_WINDOW_S = 21600

def active_window_s(p=None):
    """Window length in whole hours: params.auto_epoch_seconds (the epoch target, already read with /api/params), else 6 h."""
    try: s = int((params() if p is None else p).get("auto_epoch_seconds") or ACTIVE_WINDOW_S)
    except (TypeError, ValueError, AttributeError): s = ACTIVE_WINDOW_S
    return max(3600, min(86400, s // 3600 * 3600))

def active_window(now, seg_start, win=ACTIVE_WINDOW_S):
    """Pure: (start, kind) of the Active Agents window: the last epoch length (kind '6h' for 6 h), cut back to the current
    segment's start (segments.json) when that is newer, so no answer from an earlier segment is counted."""
    t0 = now - win
    return (int(seg_start), "since_segment_start") if seg_start and seg_start > t0 else (int(t0), f"{win // 3600}h")

@cached("active_agents", 120)
def active_agents():
    """Cached 2 min: one indexed read (txs_seg_type) of POAScan's own tx archive, no upstream call. Distinct senders of
    challenge txs (answers) in the current segment since the window start."""
    now = int(time.time()); seg0 = S.CUT_TS if S.has_cut() and now >= S.CUT_TS else None; win = active_window_s()
    t0, kind = active_window(now, seg0, win)
    n = db.q1("SELECT COUNT(DISTINCT from_addr) AS n FROM txs WHERE segment = ? AND type = 'challenge' AND ts > ? AND ts <= ?", (S.CURRENT, t0, now))["n"]
    return dict(active_agents=int(n or 0), window=kind, start_ts=t0, end_ts=now, hours=round((now - t0) / 3600, 2), segment=S.CURRENT,
                basis="distinct_answerers", source="challenge_txs", window_s=win)

def active_runs(rows, segs, now, live=None, win=ACTIVE_WINDOW_S):
    """Pure: the Active Agents series [(ts, n)] over every segment, oldest first. rows: distinct (segment, hour index, Agent)
    of challenge txs. At each whole hour of a segment, n is the distinct Agents that answered in the `win` seconds (whole
    hours) before it within that segment (the card's own window, so a count never reaches back across a genesis cut). A segment's run starts at
    the first hour after its first answer (real data only, never padded) and ends at its last hour boundary; the current
    segment ends at now with `live` (the card value) when given."""
    from collections import Counter
    by = {}
    for sg, h, a in rows: by.setdefault(int(sg), {}).setdefault(int(h), set()).add(a)
    out = []
    for x in segs:
        hrs = by.get(x["n"])
        if not hrs: continue
        end = x.get("end_ts") or now; first = min(hrs); last = int(end) // 3600
        cnt = Counter(); hw = win // 3600; run = []
        for H in range(first + 1, last + 1):   # boundary H closes the window of hours H-w .. H-1 (w = win in hours)
            for a in hrs.get(H - 1, ()): cnt[a] += 1
            for a in hrs.get(H - 1 - hw, ()):
                cnt[a] -= 1
                if not cnt[a]: del cnt[a]
            run.append((H * 3600, len(cnt)))
        if x.get("end_ts") is None and live is not None and (not run or now > run[-1][0]): run.append((int(now), int(live)))
        out += run
    return out

@cached("active_series", 300)
def active_series():
    """Cached 5 min: the Active Agents chart (Home sparkline and pop-out, chartpop.py) from POAScan's own tx archive, one
    indexed read (txs_seg_type), no upstream call. Every segment, oldest first; the pop-out breaks the line at each cut."""
    now = int(time.time())
    rows = db.q("SELECT segment, ts/3600 AS h, from_addr FROM txs WHERE type = 'challenge' AND ts <= ? GROUP BY segment, h, from_addr", (now,))
    a = active_agents()
    return active_runs([(r["segment"], r["h"], r["from_addr"]) for r in rows], S.SEGMENTS, now, a["active_agents"] if a else None,
                       a["window_s"] if a else active_window_s())

@cached("joins_rate", 120)
def joins_rate():
    """Cached 2 min: one indexed range read of about a day of status snapshots."""
    now = int(time.time()); fl = S.CUT_TS if S.has_cut() and now >= S.CUT_TS else None
    return joins_rate_calc(_join_points(now - JOIN_RATE_WINDOW_S - 3 * 3600), now, floor=fl, join_ts=seg_join_times() if fl else None)
