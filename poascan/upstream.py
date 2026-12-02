"""1.26.459: failover for POAScan's minepoa reads, minepoa.com first and minepoa.org second.

minepoa.org is an official alternate base URL (G0 notice alt-base-url-minepoa-org, tx d54a0fe0, forum post 3590): the same
API, chain and features as minepoa.com. POAScan keeps minepoa.com as its primary. Only when a read to it fails (connect or
read timeout, network error, a 5xx, or a 503 warming) is the same request retried once on the other host.

What this never does:
- dual-fetch: the second host is asked only after the first failed, one retry at most, so load never goes up on a good day
  and goes up by at most one request per failed read;
- mix chains: before a read is served from the alternate, its /api/params must name the same chain_id and beacon_genesis as
  the copy POAScan stored from the primary (no stored copy: no failover), and a /api/status or /api/params answer is checked
  again on arrival. A mismatch refuses that host for GUARD_BAD_S and is shown in /api/health;
- retry a write: only GET reads fail over (a call that is not a GET stays on the host it started on);
- follow a redirect on the alternate, or use anything but https and an exact host (minepoa.com or minepoa.org);
- fail over a 429 (the rate limit is per client, not per host), a halt notice, a shed single-tx read or the 60 MB close list.

Circuit breaker, per host: FAIL_N failures in a row open it for COOL_S. While the primary's breaker is open reads go to the
alternate first (the primary is the single retry); when the cool-off ends the next read is the probe: primary first again.
A success closes a breaker. State is in memory only (a restart starts closed)."""
import json, logging, os, threading, time, urllib.parse, urllib.request

log = logging.getLogger("poascan.upstream")
ENABLED = os.environ.get("POASCAN_FAILOVER", "1") != "0"
ALLOWED_HOSTS = ("minepoa.com", "minepoa.org")
ALTS = {"https://minepoa.com": "https://minepoa.org", "https://minepoa.org": "https://minepoa.com"}   # exact base -> its official alternate
FAIL_N, COOL_S = 3, 300
GUARD_OK_S, GUARD_BAD_S, GUARD_TIMEOUT_S, GUARD_MAX_BYTES = 600, 300, 15, 2_000_000
IDENTITY_KEYS = ("chain_id", "beacon_genesis")   # fields of /api/params that never change on one chain
NO_FAILOVER = ("/api/epochs",)                    # the close list (60+ MB): a second full read would be the opposite of light
# route id (health, routes) -> the read keys whose newest serving host says where that route's reads came from
ROUTE_KEYS = {"mining": ("/api/hosted/mine",), "hosted_mining": ("/api/hosted/mine",), "grading": ("/api/hosted/grade",),
              "assignments": ("/api/assignments/:addr",), "tx_lookup": ("/api/explorer/tx/:id", "/api/explorer/tx/:id (on demand)"),
              "address_lookup": ("/api/explorer/address/:addr",), "swaps": ("/api/swaps", "/api/hosted/swap-offer"),
              "swap_offer": ("/api/hosted/swap-offer",), "anchors": ("/api/anchors",)}

class ChainMismatch(Exception):
    """An alternate host answered for a different chain than the one POAScan stored. Its data is never used."""

_lock = threading.Lock()
_hosts = {}     # base -> dict(fails, open_until, last_ok, last_fail, last_err)
_guard = {}     # base -> dict(ok, at, why)
_served = {}    # read key -> (base, ts) of the newest successful read
_last = [None]  # (base, ts) of the newest successful read of anything

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
_OPEN = urllib.request.build_opener(_NoRedirect)

def reset():
    with _lock: _hosts.clear(); _guard.clear(); _served.clear(); _last[0] = None

def host_of(base):
    """Host name shown publicly: minepoa.com or minepoa.org. Any other base (a fork or a test server) shows as "custom", never its address."""
    if not base: return None
    h = urllib.parse.urlsplit(base).hostname
    return h if h in ALLOWED_HOSTS else "custom"

def valid_base(b):
    """https, exact host, no path, query, port or credentials."""
    try:
        u = urllib.parse.urlsplit(b)
        return u.scheme == "https" and u.hostname in ALLOWED_HOSTS and u.netloc == u.hostname and u.path in ("", "/") and not (u.query or u.fragment)
    except Exception: return False

def alt_for(base):
    """The official alternate of base, or None (off, an unknown base such as a test server, or an alternate that fails valid_base)."""
    if not ENABLED: return None
    a = ALTS.get((base or "").rstrip("/"))
    return a if a and valid_base(a) else None

def _st(b): return _hosts.setdefault(b, dict(fails=0, open_until=0.0, last_ok=None, last_fail=None, last_err=None))

def is_open(b, now=None):
    with _lock: s = _hosts.get(b); return bool(s and s["fails"] >= FAIL_N and (now or time.time()) < s["open_until"])

def note_ok(b, key=None, now=None):
    now = now or time.time()
    with _lock:
        s = _st(b); s.update(fails=0, open_until=0.0, last_ok=now)
        if key: _served[key] = (b, now)
        _last[0] = (b, now)

def note_fail(b, err="", now=None):
    now = now or time.time()
    with _lock:
        s = _st(b); s["fails"] += 1; s["last_fail"] = now; s["last_err"] = str(err)[:80]
        if s["fails"] >= FAIL_N:
            if now >= s["open_until"]: log.warning("upstream: %s breaker open for %ss after %s failures (%s)", host_of(b), COOL_S, s["fails"], s["last_err"])
            s["open_until"] = now + COOL_S

def plan(base, path=None, retry=True, now=None):
    """Hosts to try, in order, at most two. [base] alone when there is no alternate, the path is excluded, or retry is off and
    the primary is healthy. Breaker open on base: [alternate, base]. Closed or probing: [base, alternate]."""
    alt = alt_for(base)
    if not alt or (path or "").split("?")[0] in NO_FAILOVER: return [base]
    now = now or time.time()
    if is_open(base, now) and not is_open(alt, now): return [alt, base] if retry else [alt]
    if not retry or is_open(alt, now): return [base]
    return [base, alt]

# ---------------------------------------------------------------- chain identity
def _baseline():
    """Identity fields of the /api/params copy stored from the primary, or {}."""
    try:
        from . import db
        d = db.get_blob("params")[0] or {}
        return {k: d.get(k) for k in IDENTITY_KEYS if d.get(k) is not None}
    except Exception: return {}

def _read_json(b, path):
    """One keyless GET of b+path, no redirect, https only for the alternate. Test hook."""
    req = urllib.request.Request(b + path, headers={"User-Agent": "POAScan-indexer/1.0 (+https://poascan.io; read-only)", "Accept": "application/json"})
    with _OPEN.open(req, timeout=GUARD_TIMEOUT_S) as r: return json.loads(r.read(GUARD_MAX_BYTES))

def _count(code):
    try:
        from . import indexer as I
        I.count("/api/params (failover check)", code)
    except Exception: pass

def same_chain(params, base=None):
    """(ok, why) for a /api/params body against the stored baseline."""
    want = base if base is not None else _baseline()
    if len(want) < len(IDENTITY_KEYS): return False, "no stored chain identity to compare"
    if not isinstance(params, dict): return False, "params unreadable"
    for k in IDENTITY_KEYS:
        if params.get(k) != want[k]: return False, f"{k} differs"
    return True, ""

def guard_ok(b, now=None):
    """True when host b may serve reads: valid_base and its /api/params names the stored chain. Cached GUARD_OK_S when it
    passed, GUARD_BAD_S when it did not. At most one small read per window, and only while failing over."""
    now = now or time.time()
    if not valid_base(b): return False
    with _lock:
        g = _guard.get(b)
        if g and now - g["at"] < (GUARD_OK_S if g["ok"] else GUARD_BAD_S): return g["ok"]
    try:
        d = _read_json(b, "/api/params"); ok, why = same_chain(d); _count(200)
    except Exception as e:
        ok, why = False, "params read failed: " + type(e).__name__; _count("err")
    with _lock: _guard[b] = dict(ok=ok, at=now, why=why)
    if not ok: log.warning("upstream: %s refused: %s", host_of(b), why)
    return ok

def verify(b, primary, path, data):
    """After a read from b: a /api/status or /api/params answer from a host other than the primary must name the stored chain."""
    if b == primary: return
    p = path.split("?")[0]
    if p == "/api/status":
        want = _baseline().get("chain_id")
        if want is None or not isinstance(data, dict) or data.get("chain_id") != want: _bad(b, "status chain_id differs")
    elif p == "/api/params":
        ok, why = same_chain(data)
        if not ok: _bad(b, why)

def _bad(b, why):
    with _lock: _guard[b] = dict(ok=False, at=time.time(), why=why)
    raise ChainMismatch(why)

# ---------------------------------------------------------------- the call
def call(base, path, do, net_failure, key=None, method="GET", retry=True):
    """do(b) performs the request against host b and returns its result. net_failure(exc) says whether the exception is a
    failover case (timeout, network error, 5xx, 503 warming). Returns the first success; raises the first failure when no
    other host may serve the read. A non-GET call, or retry=False, never goes to a second host."""
    order = plan(base, path, retry=retry and method == "GET") if method == "GET" else [base]
    first = None
    for b in order:
        if b != base and not guard_ok(b): continue
        try: r = do(b)
        except ChainMismatch as e:
            first = first or e; continue
        except Exception as e:
            if not net_failure(e): note_ok(b); raise   # the host answered (a 429, a halt, a 404): not a failover case
            note_fail(b, e); first = first or e; continue
        note_ok(b, key or path); return r
    if first is None: first = ChainMismatch("no host may serve this read")
    raise first

# ---------------------------------------------------------------- public state
def current_host():
    """Host name of the newest successful minepoa read, or None."""
    return host_of(_last[0][0]) if _last[0] else None

def route_host(rid):
    """Host name that served the newest read behind route rid, or None."""
    best = None
    for k in ROUTE_KEYS.get(rid, ()):
        s = _served.get(k)
        if s and (best is None or s[1] > best[1]): best = s
    return host_of(best[0]) if best else None

def public(primary=None, now=None):
    now = now or time.time()
    try:
        from . import indexer as I
        primary = primary or I.BASE
    except Exception: primary = primary or "https://minepoa.com"
    alt = alt_for(primary)
    with _lock:
        hosts = {host_of(b): dict(state="open" if (s["fails"] >= FAIL_N and now < s["open_until"]) else "closed", fails=s["fails"],
                                  retry_at=int(s["open_until"]) if s["fails"] >= FAIL_N and now < s["open_until"] else None,
                                  last_ok=int(s["last_ok"]) if s["last_ok"] else None, last_fail=int(s["last_fail"]) if s["last_fail"] else None)
                 for b, s in _hosts.items()}
        g = _guard.get(alt) if alt else None
        ident = None if not g else dict(ok=g["ok"], checked=int(g["at"]), why=g["why"] or None)
        last = _last[0]
    return dict(primary=host_of(primary), alternate=host_of(alt) if alt else None, enabled=bool(alt), serving=host_of(last[0]) if last else None,
                serving_as_of=int(last[1]) if last else None, hosts=hosts, alternate_identity=ident,
                rule=f"Reads go to {host_of(primary)}; a failed read is retried once on {host_of(alt) if alt else 'no alternate'} when its chain id and genesis match. "
                     f"{FAIL_N} failures in a row prefer the alternate for {COOL_S // 60} min, then {host_of(primary)} is tried again. Never both at once.")
