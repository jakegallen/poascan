"""Keeps the process answering. Three parts:

1. A cap on request threads. Total threads are MAX_CONNS. Heavy page and API renders share HEAVY_CAP of the
   MAX_WORKERS serving slots. SERVE_RESERVE slots stay for cheap pages (the homepage and /chain), so close ingest
   and a crawl cannot take every slot. Static files and the health checks take none.
2. A watchdog thread that requests /healthz over loopback through the same server. If it fails HANG_FAILS times
   in a row the process exits, so Fly restarts it instead of leaving a running-but-hung machine. A failure while the
   VM is CPU throttled (most of the interval was steal time: a shared vCPU out of burst credit) does not count toward
   that limit, only toward the much larger THROTTLED_FAILS: a restart cannot add CPU, it resets the burst balance to
   a few seconds and reruns startup, which deepened the 2026-10-22 outage into a restart loop.
3. A memory guard: memory freed by Python is handed back to the OS (malloc_trim) at most once a minute, a full
   gc.collect() runs at most every GC_EVERY s (or right before a memory exit is decided), and if the resident size still
   sits above RSS_EXIT_MB the process exits cleanly rather than waiting for the kernel OOM killer.
   2026-10-26: trim() used to run gc.collect() on every 15 s check while RSS sat above RSS_TRIM_MB, which it now always
   does (a ~340 MB working set). A full collection of that heap every 15 s was the largest CPU user in the process and
   ran the shared vCPUs out of burst credit (83% steal, 15 to 40 s responses). due_trim() and due_gc() bound both.
   2026-12-05: a last-chance full gc.collect() when RSS was already over RSS_EXIT_MB wedged the process (3486 MB on a
   4 GB VM); the second over-threshold check never ran and Fly marked the only instance critical. Over the cap, skip
   that collect and exit on the second check.
"""
import ctypes, faulthandler, gc, logging, os, threading, time, urllib.request

log = logging.getLogger("guard")
MAX_WORKERS = int(os.environ.get("POASCAN_MAX_WORKERS", "16"))   # serving slots in all (heavy renders plus the cheap reserve)
SERVE_RESERVE = int(os.environ.get("POASCAN_SERVE_RESERVE", "4"))   # slots heavy renders and close ingest cannot take
MAX_CONNS = int(os.environ.get("POASCAN_MAX_CONNS", "200"))   # total in-flight request threads (far above MAX_WORKERS so /healthz always gets a thread)
CONN_WAIT = float(os.environ.get("POASCAN_CONN_WAIT", "0.5"))   # a new connection waits this long for a thread slot, then is shed (no deep backlog that holds crawler sockets open)
HEAVY_WAIT = float(os.environ.get("POASCAN_HEAVY_WAIT", "2.0"))   # a gated request waits this long for its slot, then 503s with Retry-After
HANG_FAILS = int(os.environ.get("POASCAN_HANG_FAILS", "4"))
THROTTLED_FAILS = int(os.environ.get("POASCAN_THROTTLED_FAILS", "40"))   # about 10 minutes of throttled failures
# 1.26.284 (S1): a legitimately slow render on the one dedicated core must not read as a hang. While heavy serving slots
# are in use the self-check gets a longer timeout, and a miss counts toward a much larger BUSY_FAILS (about 10 minutes,
# like THROTTLED_FAILS) rather than HANG_FAILS. A genuine hang still exits: stuck renders keep the slots busy, so
# BUSY_FAILS is reached and the process restarts, just with more tolerance under heavy-but-live load.
BUSY_FAILS = int(os.environ.get("POASCAN_BUSY_FAILS", "40"))
HANG_SELF_TIMEOUT = float(os.environ.get("POASCAN_HANG_SELF_TIMEOUT", "10"))   # self-check timeout when no heavy render is in flight
BUSY_SELF_TIMEOUT = float(os.environ.get("POASCAN_BUSY_SELF_TIMEOUT", "25"))   # longer timeout while heavy renders hold slots (a slow render must get time to answer)
STEAL_THROTTLED = float(os.environ.get("POASCAN_STEAL_THROTTLED", "0.3"))   # share of CPU time that was steal over a check interval (1.26.82: 0.5 let 40 to 50% steal intervals count as hangs, so a throttled VM still restarted)
CHECK_EVERY = 15
RSS_TRIM_MB = int(os.environ.get("POASCAN_RSS_TRIM_MB", "600"))
RSS_EXIT_MB = int(os.environ.get("POASCAN_RSS_EXIT_MB", "1500"))   # default for the 2048 MB (2 GB) tier; fly.toml [env] overrides to 3200 on the 4 GB VM (1.26.339). 1.26.162 set 860 for the 1 GB tier (~950 MB usable). On 2026-11-06 the steady set was ~860 MB after gc and malloc_trim, so that low a cap restarted a healthy process during a close on the 2048 MB machine. The ceiling always exits well before the kernel OOM.
TRIM_EVERY = int(os.environ.get("POASCAN_TRIM_EVERY", "60"))   # malloc_trim at most this often, over RSS_TRIM_MB or not
GC_EVERY = int(os.environ.get("POASCAN_GC_EVERY", "900"))     # full gc.collect() at most this often (Python's own GC runs anyway)
# 1.26.341 (plan v2, B): when every heavy slot stays held for JAM_CHECKS checks in a row, write a thread-stack dump so the
# jam's slot holders are visible (the 2026-11-14 6:25 AM jam left none). Rate-limited to one per DUMP_EVERY, capped at
# DUMP_KEEP, written to the volume so it survives a restart. Code stacks and counts only: faulthandler writes no variable
# values, so no request data, headers, IPs or tokens are included.
DUMP_DIR = os.environ.get("POASCAN_DUMP_DIR") or os.path.join(os.path.dirname(os.environ.get("POASCAN_DB", "/data/poascan.db")) or "/data", "stuck")
JAM_CHECKS = int(os.environ.get("POASCAN_JAM_CHECKS", "3"))     # consecutive checks with every heavy slot held before a dump
DUMP_EVERY = int(os.environ.get("POASCAN_DUMP_EVERY", "600"))   # at most one dump per this many seconds
DUMP_KEEP = int(os.environ.get("POASCAN_DUMP_KEEP", "5"))       # keep at most this many dumps on the volume
_last_dump = [0.0]

# 1.26.271: leave at least one heavy slot when MAX_WORKERS is 1 (the slot tests). A full reserve on a one slot
# process would give heavy work nothing to take.
_reserve = min(max(0, SERVE_RESERVE), max(0, MAX_WORKERS - 1))
# S2 (1.26.291): HEAVY_CAP is normally MAX_WORKERS minus the cheap reserve (prod: 6 - 2 = 4, right-sized for one core).
# POASCAN_HEAVY_CAP overrides it directly when set, clamped to [1, MAX_WORKERS], so the heavy cap can be lowered for the
# one dedicated core without re-deriving MAX_WORKERS and SERVE_RESERVE. Unset keeps the derived value (no change).
def _heavy_cap():
    base = MAX_WORKERS - _reserve
    raw = (os.environ.get("POASCAN_HEAVY_CAP") or "").strip()
    if not raw: return base
    try: v = int(raw)
    except ValueError: return base
    return max(1, min(MAX_WORKERS, v))
HEAVY_CAP = _heavy_cap()          # page/API renders and close ingest
RESERVE_CAP = _reserve               # homepage and /chain only
slots = threading.BoundedSemaphore(HEAVY_CAP)   # heavy-work cap; health and static never take it, close ingest takes only this
cheap = threading.BoundedSemaphore(RESERVE_CAP) if RESERVE_CAP else None   # None when the process is too small for a reserve (tests)
# 1.26.275: address, tx and epoch-record/rewards reads still take a heavy slot, but only this many at once.
# A request past the cap sheds at once instead of sitting on a worker through a long minepoa wait.
SCRAPE_MAX = int(os.environ.get("POASCAN_SCRAPE_MAX", "3"))
SCRAPE_WAIT = float(os.environ.get("POASCAN_SCRAPE_WAIT", "0.05"))
scrape = threading.BoundedSemaphore(max(1, SCRAPE_MAX))
HEALTH_CONNS = int(os.environ.get("POASCAN_HEALTH_CONNS", "4"))   # 1.26.424: reserved threads /healthz can use when conns is full
conns = threading.BoundedSemaphore(MAX_CONNS)   # 1.26.254: total-thread cap; kept well above MAX_WORKERS so the Fly health check never starves behind a flood of slow renders
health_conns = threading.BoundedSemaphore(max(1, HEALTH_CONNS))
loopback_health = threading.BoundedSemaphore(2)   # dedicated reserve so loopback /healthz cannot be raced

# R2 (1.26.291): a per-IP concurrency gate IN FRONT of the heavy slot. The per-IP PAGE_LIMIT (server.py) is a rate limit
# (a burst of requests a second); it does not stop one IP from holding several heavy slots AT ONCE, which starves other
# visitors on the one core. This caps the heavy requests a single client (clientip.of, Cloudflare aware) may run at the
# same time: past the cap the request is shed before it takes a slot, a cache render or an upstream read. A client that
# sends no Fly address (local runs, the CI tests) is never gated. This is the per-IP gate only; the shared token bucket
# (R1) is a separate, out-of-scope concern.
IP_HEAVY_MAX = int(os.environ.get("POASCAN_IP_HEAVY_MAX", "2"))   # heavy requests one client IP may hold at once (0 or less turns it off)
_ip_heavy = {}   # ip key -> count of heavy requests in flight
_ip_heavy_lock = threading.Lock()
ip_heavy_stats = {"shed": 0, "admitted": 0, "peak": 0}

def ip_heavy_acquire(ip):
    """True when this client may take a heavy slot now, and its in-flight count is reserved. False when the client is
    already at IP_HEAVY_MAX (the caller sheds without a slot). A falsy ip (no Fly address) is always admitted and not
    tracked, so local runs and health paths are untouched. Pair every True with ip_heavy_release(ip)."""
    if not ip or IP_HEAVY_MAX <= 0: return True
    with _ip_heavy_lock:
        n = _ip_heavy.get(ip, 0)
        if n >= IP_HEAVY_MAX:
            ip_heavy_stats["shed"] += 1
            return False
        _ip_heavy[ip] = n + 1
        ip_heavy_stats["admitted"] += 1
        if n + 1 > ip_heavy_stats["peak"]: ip_heavy_stats["peak"] = n + 1
        return True

def ip_heavy_release(ip):
    """Release one in-flight heavy request for this client. A no-op for a falsy ip or an untracked key (never negative)."""
    if not ip or IP_HEAVY_MAX <= 0: return
    with _ip_heavy_lock:
        n = _ip_heavy.get(ip, 0)
        if n <= 1: _ip_heavy.pop(ip, None)
        else: _ip_heavy[ip] = n - 1

def ip_heavy_inflight():
    """Clients with a heavy request in flight right now (diagnostics)."""
    with _ip_heavy_lock:
        return len(_ip_heavy)

# WS42 item 3: a SEPARATE per-client concurrency counter, limit 1, for the heavy analytics API routes only. It sits
# in front of the global per-IP gate and the heavy slot, so one automated client walking the cold analytics routes
# cannot hold several of them at once. It reuses IP_HEAVY_MAX's bypass: off when IP_HEAVY_MAX is 0 or less, and a
# client with no Fly address (local runs, the CI tests) is never gated. The limit is min(1, IP_HEAVY_MAX).
_ip_an = {}
_ip_an_lock = threading.Lock()
ip_an_stats = {"shed": 0, "admitted": 0}

def analytics_limit():
    return 0 if IP_HEAVY_MAX <= 0 else min(1, IP_HEAVY_MAX)

def analytics_acquire(ip):
    """True when this client may run a listed analytics request now (and its count is reserved). False when it is
    already at the analytics limit; the caller sheds. A falsy ip or a disabled limit is always admitted, untracked."""
    if not ip or analytics_limit() <= 0:
        return True
    with _ip_an_lock:
        n = _ip_an.get(ip, 0)
        if n >= analytics_limit():
            ip_an_stats["shed"] += 1
            return False
        _ip_an[ip] = n + 1
        ip_an_stats["admitted"] += 1
        return True

def analytics_release(ip):
    if not ip or analytics_limit() <= 0:
        return
    with _ip_an_lock:
        n = _ip_an.get(ip, 0)
        if n <= 1:
            _ip_an.pop(ip, None)
        else:
            _ip_an[ip] = n - 1

def analytics_inflight():
    with _ip_an_lock:
        return len(_ip_an)

# 1.26.287: one shared token bucket per throttled User-Agent, across every client IP. poa-dashboard/1.0 spread about
# 9 requests a second over ~150 IPs (Nov 9), so a per-IP limit never fired and it held the one core. The match is the
# exact User-Agent string (minepoa-dashboard/1.0 and everyone else are untouched). Checked in server._gated before any
# slot, cache or upstream work, so an over-limit request costs a dict read and a small 429. Comma-separated list.
UA_THROTTLE = tuple(x.strip() for x in os.environ.get("POASCAN_UA_THROTTLE", "poa-dashboard/1.0").split(",") if x.strip())
UA_THROTTLE_RATE = float(os.environ.get("POASCAN_UA_THROTTLE_RATE", "1"))    # tokens per second, shared by all of that UA's IPs
UA_THROTTLE_BURST = float(os.environ.get("POASCAN_UA_THROTTLE_BURST", "5"))  # bucket size
_ua_lock = threading.Lock()
_ua_bucket = {}   # ua -> (tokens, monotonic time of last update)
ua_stats = {"throttled": 0, "allowed": 0}

def ua_throttle(ua, now=None):
    """0 when this request may go on, else the Retry-After seconds. Only an exact UA_THROTTLE match spends a token."""
    if not ua or ua not in UA_THROTTLE: return 0
    now = time.monotonic() if now is None else now
    rate = max(UA_THROTTLE_RATE, 0.001); burst = max(UA_THROTTLE_BURST, 1.0)
    with _ua_lock:
        tok, last = _ua_bucket.get(ua, (burst, now))
        tok = min(burst, tok + max(0.0, now - last) * rate)
        if tok >= 1.0:
            _ua_bucket[ua] = (tok - 1.0, now); ua_stats["allowed"] += 1; return 0
        _ua_bucket[ua] = (tok, now); ua_stats["throttled"] += 1
    return max(1, int((1.0 - tok) / rate + 0.999))

def close_acquire():
    """One heavy slot for close ingest. Never a reserved cheap slot: False when every heavy slot is already held,
    and the reserve stays free for the homepage and /chain."""
    return slots.acquire(blocking=False)

def heavy_busy():
    """Heavy serving slots in use right now (0..HEAVY_CAP): the heavy-work semaphore's occupancy, read under its own
    condition lock. On any error (a different threading internal) it returns 0, which is the safe default: no exemption,
    so the watchdog stays strict rather than ever going soft and never restarting."""
    try:
        with slots._cond:
            return max(0, HEAVY_CAP - slots._value)
    except Exception:
        return 0
state = {"last_ok": time.time(), "fails": 0, "throttled_fails": 0, "busy_fails": 0, "steal": None, "rss_mb": None, "trims": 0, "gcs": 0, "rss_over": 0, "sheds": 0, "sheds_by": {}}

SHED_BUCKETS = ("addr_html", "tx_html", "epoch_html", "agents_html", "chain_html", "page_html", "api", "other")
def note_req(bucket, kind):
    """1.26.362: requests by route bucket and client kind (the shed rate's denominator on /api/status)."""
    rk = state.setdefault("reqs_kind", {}); k = f"{bucket if bucket in SHED_BUCKETS else 'other'}:{kind}"; rk[k] = rk.get(k, 0) + 1

def note_shed(bucket="other", kind=None):
    """1.26.342/343 (plan v2, A and C): count a shed, i.e. a 503 returned because no heavy slot or capacity was free within
    the bounded wait. Total plus a split by coarse route bucket (SHED_BUCKETS), exposed as telemetry `sheds` and `sheds_by`
    on /api/status and /ops so a jam, and which routes drive it, are visible. An HTML shed is cold by construction (a warm
    page serves its cached copy as 200, not a shed), so the route split is also the cold breakdown."""
    state["sheds"] = state.get("sheds", 0) + 1
    sb = state.setdefault("sheds_by", {})
    b = bucket if bucket in SHED_BUCKETS else "other"
    sb[b] = sb.get(b, 0) + 1
    if kind:   # 1.26.362: bot, human or agent, so a crawl surge can be told apart from a regression
        sk = state.setdefault("sheds_kind", {}); k = f"{b}:{kind}"; sk[k] = sk.get(k, 0) + 1

def telemetry():
    """Cheap read of the memory guard and self-check counters for diagnostics (poascan's own, not an upstream probe).
    trims/gcs: malloc_trim and full gc.collect() run counts. rss_mb: last resident size. rss_over: times RSS was seen
    above RSS_EXIT_MB (a second in a row triggers a clean exit, which the restart counter then records on the next boot).
    self_check_fails/throttled_fails: consecutive /healthz self-check misses (throttled ones do not force a restart).
    ua_throttle: the shared per-User-Agent API throttle (1.26.287); throttled counts its 429s since boot."""
    s = state
    return dict(trims=s["trims"], gcs=s["gcs"], rss_mb=s["rss_mb"], rss_exit_mb=RSS_EXIT_MB, rss_trim_mb=RSS_TRIM_MB,
                rss_over=s.get("rss_over", 0), sheds=s.get("sheds", 0), sheds_by=dict(s.get("sheds_by") or {}), sheds_kind=dict(s.get("sheds_kind") or {}), reqs_kind=dict(s.get("reqs_kind") or {}), spikes=s.get("spikes", 0), self_check_fails=s["fails"], throttled_fails=s["throttled_fails"],
                busy_fails=s.get("busy_fails", 0), heavy_busy=heavy_busy(),
                steal=s["steal"], last_ok=s["last_ok"], heavy_cap=HEAVY_CAP, reserve_cap=RESERVE_CAP,
                ua_throttle=dict(agents=list(UA_THROTTLE), rate=UA_THROTTLE_RATE, burst=UA_THROTTLE_BURST,
                                 throttled=ua_stats["throttled"], allowed=ua_stats["allowed"]),
                ip_heavy=dict(max=IP_HEAVY_MAX, inflight=ip_heavy_inflight(), shed=ip_heavy_stats["shed"],
                              admitted=ip_heavy_stats["admitted"], peak=ip_heavy_stats["peak"]))

try:
    _libc = ctypes.CDLL("libc.so.6"); _libc.malloc_trim.argtypes = [ctypes.c_size_t]
except Exception:
    _libc = None

def trim(full=False):
    """Hand freed memory back to the OS; full=True runs a full gc.collect() first (costly on a large heap)."""
    if full: gc.collect(); state["gcs"] += 1
    if _libc:
        try: _libc.malloc_trim(0); state["trims"] += 1
        except Exception: pass

def due_trim(now, last_trim):
    """A trim is due once TRIM_EVERY s have passed, never on every check (RSS over RSS_TRIM_MB no longer forces one)."""
    return now - last_trim >= TRIM_EVERY

def due_gc(now, last_gc, rss=None):
    """A full collection is due every GC_EVERY s. RSS over RSS_EXIT_MB does not force one: a last-chance collect of a
    large heap can wedge the process (2026-12-05). rss is accepted for call-site compatibility and ignored."""
    return now - last_gc >= GC_EVERY

def rss_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"): return int(line.split()[1]) // 1024
    except Exception: return None

def cpu_times(path="/proc/stat"):
    """(steal, total) jiffies from the first line of /proc/stat, or None."""
    try:
        with open(path) as f: v = [int(x) for x in f.readline().split()[1:]]
        return (v[7] if len(v) > 7 else 0), sum(v[:8])
    except Exception: return None

def steal_share(a, b):
    """Share of CPU time that was steal between two cpu_times() samples, or None."""
    if not a or not b or b[1] <= a[1]: return None
    return max(0.0, min(1.0, (b[0] - a[0]) / (b[1] - a[1])))

def on_check(ok, steal, busy=0):
    """Update the failure counters for one self-check; returns the exit reason, or None to keep running. busy is the
    heavy-slot occupancy at the check: a miss while heavy renders are in flight counts toward BUSY_FAILS (a busy but
    answering box is not a hang), not the small HANG_FAILS, but a sustained run still exits."""
    if ok:
        state["fails"] = 0; state["throttled_fails"] = 0; state["busy_fails"] = 0; state["last_ok"] = time.time(); return None
    if steal is not None and steal >= STEAL_THROTTLED:
        state["throttled_fails"] += 1
        log.warning("guard: /healthz self-check failed while CPU throttled (steal %d%%, %d in a row); not restarting", round(steal * 100), state["throttled_fails"])
        if state["throttled_fails"] >= THROTTLED_FAILS: return f"/healthz did not answer {THROTTLED_FAILS} checks in a row while throttled"
        return None
    if busy > 0:
        state["busy_fails"] += 1
        log.warning("guard: /healthz self-check failed while %d heavy render(s) in flight (%d in a row); not restarting yet", busy, state["busy_fails"])
        if state["busy_fails"] >= BUSY_FAILS: return f"/healthz did not answer {BUSY_FAILS} checks in a row under heavy load"
        return None
    state["fails"] += 1
    if state["fails"] >= HANG_FAILS: return f"/healthz did not answer {HANG_FAILS} checks in a row"
    return None

def _prune_dumps():
    try:
        fs = sorted(x for x in os.listdir(DUMP_DIR) if x.startswith("stuck-") and x.endswith(".txt"))
        for old in fs[:-DUMP_KEEP]:
            try: os.remove(os.path.join(DUMP_DIR, old))
            except Exception: pass
    except Exception: pass

def _stuck_dump(busy, jam_n, jam_s):
    """Write a thread-stack dump when every heavy slot has been held for JAM_CHECKS checks, so the jam's slot holders
    (each one's route is in its stack) are visible. Rate-limited to one per DUMP_EVERY and capped at DUMP_KEEP. Code
    stacks and counts only: faulthandler writes no variable values, so no request data, headers, IPs or tokens appear."""
    now = time.time()
    if now - _last_dump[0] < DUMP_EVERY: return
    _last_dump[0] = now
    try:
        os.makedirs(DUMP_DIR, exist_ok=True)
        path = os.path.join(DUMP_DIR, time.strftime("stuck-%Y%m%d-%H%M%SZ.txt", time.gmtime(now)))
        with open(path, "w") as f:
            f.write("POAScan stuck dump %s UTC\n" % time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)))
            f.write("heavy_busy %d/%d held %d checks (~%ds); conns_inflight %d/%d; rss %s MB\n"
                    % (busy, HEAVY_CAP, jam_n, jam_s, MAX_CONNS - conns._value, MAX_CONNS, state.get("rss_mb")))
            f.write("telemetry %r\n\n--- all thread stacks (each heavy-slot holder's route is in its stack) ---\n" % (telemetry(),))
            f.flush()
            faulthandler.dump_traceback(file=f, all_threads=True)
        log.warning("guard: heavy pool full %d checks; wrote stuck dump %s", jam_n, path)
        _prune_dumps()
    except Exception as e:
        log.warning("guard: stuck dump failed: %s", type(e).__name__)

def _stall_dump(why):
    """Thread stacks when the slow indexer loop has not passed for STALL_S, written next to the stuck dumps. Code stacks
    and counts only: faulthandler writes no variable values, so no request data, headers, IPs or tokens appear."""
    try:
        os.makedirs(DUMP_DIR, exist_ok=True)
        now = time.time()
        path = os.path.join(DUMP_DIR, time.strftime("stall-%Y%m%d-%H%M%SZ.txt", time.gmtime(now)))
        with open(path, "w") as f:
            f.write("POAScan stall dump %s UTC: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)), why))
            f.write("rss %s MB\n\n--- all thread stacks ---\n" % state.get("rss_mb"))
            f.flush()
            faulthandler.dump_traceback(file=f, all_threads=True)
        log.warning("guard: indexer stall; wrote %s", path)
        _prune_dumps()
    except Exception as e:
        log.warning("guard: stall dump failed: %s", type(e).__name__)

def _exit(why):
    log.critical("guard: %s; exiting so the machine restarts", why)
    logging.shutdown(); os._exit(70)

def _watch(port):
    url = f"http://127.0.0.1:{port}/healthz"; over = 0; last_trim = 0; last_gc = time.time(); jam = 0; jam_t0 = 0.0
    time.sleep(30)
    cpu = cpu_times()
    while True:
        t0 = time.time()
        busy = heavy_busy()   # S1: heavy renders in flight -> a slow answer is not a hang
        if busy >= HEAVY_CAP:   # 1.26.341 (B): heavy pool full -> after JAM_CHECKS in a row, capture a stuck dump
            if not jam: jam_t0 = t0
            jam += 1
            if jam >= JAM_CHECKS: _stuck_dump(busy, jam, int(time.time() - jam_t0))
        else:
            jam = 0
        try:
            with urllib.request.urlopen(url, timeout=(BUSY_SELF_TIMEOUT if busy > 0 else HANG_SELF_TIMEOUT)) as r: ok = r.status == 200
        except Exception:
            ok = False
        c = cpu_times(); st = steal_share(cpu, c); cpu = c; state["steal"] = st
        if not ok and not (st is not None and st >= STEAL_THROTTLED):
            log.warning("guard: /healthz self-check failed (%.1fs, heavy_busy %d, fails %d/busy_fails %d)", time.time() - t0, busy, state["fails"], state["busy_fails"])
        why = on_check(ok, st, busy)
        if why: _exit(why)
        m = rss_mb(); state["rss_mb"] = m
        now = time.time()
        if m and m > RSS_EXIT_MB:
            # skip last-chance gc/trim: a full collect of a heap this large can wedge the process (2026-12-05)
            over += 1; state["rss_over"] = state.get("rss_over", 0) + 1; log.warning("guard: resident memory %d MB over %d MB (%d)", m, RSS_EXIT_MB, over)
            if over >= 2: _exit(f"resident memory {m} MB stayed over {RSS_EXIT_MB} MB")
        else:
            over = 0
            if due_trim(now, last_trim):
                full = due_gc(now, last_gc, m)
                trim(full); last_trim = now; m = rss_mb(); state["rss_mb"] = m
                if full: last_gc = now
        try:   # 1.26.429: the slow indexer loop can hang on a db write lock or die mid-pass while /healthz stays green
            from . import indexer as _IX
            why = _IX.stall_reason(now)
            if why:
                _stall_dump(why); _exit(why)
        except Exception as e:
            log.warning("guard: indexer stall check failed: %s", type(e).__name__)
        time.sleep(max(1, CHECK_EVERY - (time.time() - t0)))

# 1.26.362: spike catcher. Every SPIKE_EVERY s: when resident memory rose SPIKE_MB or more within SPIKE_WINDOW s, or every
# heavy slot stayed held for SPIKE_FULL_S s, write a spike dump next to the stuck dumps: thread stacks, the requests in
# flight (path, client kind, a per-boot hash of the client network, age) and gc counts. No query strings, headers, IPs
# or tokens. At most one per SPIKE_GAP s, SPIKE_KEEP kept.
SPIKE_EVERY = 2
SPIKE_MB = int(os.environ.get("POASCAN_SPIKE_MB", "150"))
SPIKE_WINDOW = 10
SPIKE_FULL_S = 6
SPIKE_GAP = int(os.environ.get("POASCAN_SPIKE_GAP", "120"))
SPIKE_KEEP = 12
ACTIVE = {}   # thread id -> (start ts, method, path, client kind, client net hash); the server fills it per request

def _spike_dump(why):
    state["spikes"] = state.get("spikes", 0) + 1
    try:
        os.makedirs(DUMP_DIR, exist_ok=True)
        now = time.time()
        path = os.path.join(DUMP_DIR, time.strftime("spike-%Y%m%d-%H%M%SZ.txt", time.gmtime(now)))
        import sys
        with open(path, "w") as f:
            f.write("POAScan spike dump %s UTC: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)), why))
            f.write("rss %s MB; heavy_busy %d/%d; gc counts %r; gc collections %r; py blocks %d\n"
                    % (rss_mb(), heavy_busy(), HEAVY_CAP, gc.get_count(), [g.get("collections") for g in gc.get_stats()], sys.getallocatedblocks()))
            f.write("telemetry %r\n\n--- requests in flight (thread, age s, method, path, kind, net) ---\n" % (telemetry(),))
            for tid, (t0, m, p, k, h) in sorted(list(ACTIVE.items()), key=lambda x: x[1][0]):
                f.write("0x%016x %6.1f %s %s %s %s\n" % (tid, now - t0, m, p, k, h))
            f.write("\n--- all thread stacks ---\n"); f.flush()
            faulthandler.dump_traceback(file=f, all_threads=True)
        log.warning("guard: %s; wrote spike dump %s", why, path)
        ds = sorted(x for x in os.listdir(DUMP_DIR) if x.startswith("spike-"))
        for x in ds[:-SPIKE_KEEP]:
            try: os.remove(os.path.join(DUMP_DIR, x))
            except OSError: pass
    except Exception as e:
        log.warning("guard: spike dump failed: %s", type(e).__name__)

def _spike_watch():
    hist = []; full_since = None; last = 0.0
    time.sleep(30)
    while True:
        try:
            now = time.time(); m = rss_mb(); busy = heavy_busy(); why = None
            if m:
                hist.append((now, m)); hist[:] = [x for x in hist if now - x[0] <= SPIKE_WINDOW]
                lo = min(x[1] for x in hist)
                if m - lo >= SPIKE_MB: why = "rss rose %d MB in %d s (%d to %d)" % (m - lo, SPIKE_WINDOW, lo, m)
            if busy >= HEAVY_CAP:
                full_since = full_since or now
                if why is None and now - full_since >= SPIKE_FULL_S: why = "every heavy slot held %d s" % (now - full_since)
            else:
                full_since = None
            if why and now - last >= SPIKE_GAP:
                last = now; _spike_dump(why); hist.clear()
        except Exception:
            pass
        time.sleep(SPIKE_EVERY)

def start(port):
    threading.Thread(target=_watch, args=(port,), daemon=True, name="guard").start()
    threading.Thread(target=_spike_watch, daemon=True, name="spikewatch").start()
