"""REST token bucket (1.26.456, API review P2). LOG ONLY: it never blocks a request. Each /api call spends its route's
cost from a per-client bucket; a call that would have gone over is counted per route template and logged (template only,
never the client). /api/v1/limits shows the caller its own remaining tokens without echoing any address.

Client keys are an HMAC of the limiter key (IPv4 address or IPv6 /64) under a random key that rotates every UTC day and
lives only in memory, so no raw or stable IP hash is ever kept. The swap ingest paths, /health and /limits are exempt."""
import collections, hashlib, hmac, logging, os, re, threading, time

RATE = float(os.environ.get("POASCAN_REST_RATE", "5"))     # tokens a second
BURST = int(os.environ.get("POASCAN_REST_BURST", "120"))
MODE = "log_only"   # Jake approved log only; enforcement is a later, separate decision
MAX_KEYS = 50_000
# 1.26.457: POASwap's server (its swap ingest and its webhook receiver checks) sends User-Agent "POASwap-..." and is exempt.
# The bucket is log only, so a copied User-Agent gains nothing; it is never a secret and never goes in a URL.
EXEMPT_UA = ("POASwap",)
PARTNER_HOSTS = ("poaswap.io", "www.poaswap.io")   # POASwap's webhook receiver: webhooks.py skips the per webhook hourly cap for these hosts
EXEMPT = re.compile(r"^/api(?:/v1)?/(?:swaps(?:\.csv)?|swaps/.+|price(?:\.csv)?|trading/status|health|limits)$")
# cost per route template (the /api/v1 OpenAPI path); everything else costs DEFAULT
DEFAULT = 1
COSTS = {
    "/api/v1/agents/{agent}": 3, "/api/v1/addresses": 3, "/api/v1/address/{address}": 2, "/api/v1/address/{address}/txs": 2,
    "/api/v1/address/{address}/governance": 2, "/api/v1/address/{address}/standing": 2, "/api/v1/earn/{address}": 3, "/api/v1/earn": 3,
    "/api/v1/tx/{hash}": 2, "/api/v1/search": 2, "/api/v1/resolve": 2, "/api/v1/epoch/{n}/rewards": 2, "/api/v1/receipts": 2,
    "/api/v1/agents/view": 2, "/api/v1/apps/search": 2, "/api/v1/governance/grade-history": 2, "/api/v1/governance/grader-patterns": 2,
}
CSV_COST = 4
log = logging.getLogger("ratelimit")
_lock = threading.Lock()
_b = collections.OrderedDict()   # client hash -> (tokens, last)
_day = {"d": None, "k": None}
_over = collections.Counter()    # route template -> calls that would have been limited (today)
_seen = collections.Counter()    # route template -> calls (today)
_last_log = [0.0]

def _key(limiter_key):
    d = time.strftime("%Y-%m-%d", time.gmtime())
    if _day["d"] != d:
        _day.update(d=d, k=os.urandom(32)); _b.clear(); _over.clear(); _seen.clear()
    return hmac.new(_day["k"], str(limiter_key).encode(), hashlib.sha256).hexdigest()[:24]

def cost_of(template, csv=False):
    return CSV_COST if csv else COSTS.get(template, DEFAULT)

def exempt(path, ua=None):
    return bool(EXEMPT.match(path)) or bool(ua and str(ua).startswith(EXEMPT_UA))

def observe(limiter_key, path, template, ua=None):
    """Spend this call's cost. Returns (would_limit, remaining). Never raises, never blocks."""
    try:
        if exempt(path, ua): return False, None
        c = cost_of(template, path.endswith(".csv"))
        now = time.monotonic()
        with _lock:
            k = _key(limiter_key)
            tok, last = _b.get(k, (float(BURST), now))
            tok = min(float(BURST), tok + (now - last) * RATE)
            over = tok < c
            tok = max(0.0, tok - c)
            _b[k] = (tok, now); _b.move_to_end(k)
            while len(_b) > MAX_KEYS: _b.popitem(last=False)
            _seen[template] += 1
            if over: _over[template] += 1
        if over and now - _last_log[0] > 60:
            _last_log[0] = now; log.info("rest bucket (log only): would limit %s; today %d", template, sum(_over.values()))
        return over, int(tok)
    except Exception:
        return False, None

def remaining(limiter_key):
    now = time.monotonic()
    with _lock:
        k = _key(limiter_key)
        tok, last = _b.get(k, (float(BURST), now))
        return int(min(float(BURST), tok + (now - last) * RATE))

def public(limiter_key):
    """GET /api/v1/limits body: the caller's own bucket, never an address or hash."""
    return dict(mode=MODE, enforced=False, rate_per_s=RATE, burst=BURST, remaining=remaining(limiter_key),
                cost_default=DEFAULT, cost_csv=CSV_COST, costs=dict(sorted(COSTS.items())),
                exempt=["/api/v1/swaps*", "/api/v1/price", "/api/v1/trading/status", "/api/v1/health", "/api/v1/limits"],
                exempt_user_agents=["POASwap* (POASwap's ingest and webhook receiver; prefix match)"],
                mcp=dict(rate_per_s=None, note="MCP keeps its own bucket: 1 call a second per IP, bursts of 30, a batch pays per message; each tool lists its REST route and cost"),
                would_limit_today=sum(_over.values()),
                note="Log only: nothing is refused by this bucket today. Pace to stay above 0 remaining; enforcement would answer 429 rate_limited with Retry-After.")
