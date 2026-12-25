"""POASwap's public USD reference, read only (flag POASCAN_PRICE_PARITY). POAScan's own /api/v1/price and every USD
figure it shows should match POASwap, the venue that settles the fills, not a separate float computation that drifted to
more than 3000x POASwap's number. This module reads two POASwap routes, server side, GET only, at most once per POLL_S
each, and keeps the last good copy in a blob with the time it was fetched:
  * GET {base}/api/v1/price  the market's POA/USD with POASwap's own test and small-fill exclusions
  * GET {base}/api/v1/fx     the rate POASwap prices against (a string or null, with a stale flag)
Nothing is written to POASwap, no visitor data is sent, no key, token or cookie, no other poaswap.io route. When POASwap
is unreachable or its copy is older than KEEP_S, POAScan computes locally with the same rules and never shows a guessed
rate. Money is Decimal or a string here; there is no float in this module (a deploy test greps for it)."""
import json, re, threading, time, urllib.error, urllib.request
from decimal import Decimal, InvalidOperation
from . import host as H, config as C

UA = "POAScan/1 (+https://poascan.io/about)"
SRC = "POASwap"                     # provenance label for the fx rate and usd_ref when parity is on (set here, the one module that reads the venue)
POLL_S = 60                         # at most one read of each route per this many seconds (failures count too)
TIMEOUT = 3
KEEP_S = 600                        # a POASwap copy older than this is not used: local takes over
STALE_FX_S = 1800                   # a CoinGecko fallback rate older than this reads as null (no USD)
MIN_FILL_POA = Decimal("1000")      # POASwap's small-fill floor, used when its /price does not send one
PRICE_WINDOW_S = 7 * 86400
MEDIAN_N, THIN_FILLS = 5, 5
THIN_USD = Decimal("100")

# ---------------- read-only POASwap client ----------------
_lock = threading.Lock()
# ts is the last refresh attempt (failures included, for the POLL_S floor); fetched_at is the fetch time of the current
# good body only. Both live in memory so a request-path read never touches the network or the DB for the age.
_mem = {"price": dict(body=None, ts=None, fetched_at=None, err=None), "fx": dict(body=None, ts=None, fetched_at=None, err=None)}
_loaded = [False]


def _dec(v):
    """A Decimal from a string or number, or None. Never raises, and never routes through a binary float."""
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _https(u):
    return u if isinstance(u, str) and re.fullmatch(r"https://[A-Za-z0-9.-]+(/[^\s\"'<>]*)?", u) else None


def _url(route):
    base = _https(C.POASWAP_API_BASE)
    return (base + "/api/v1/" + route) if base else None


def _get(route, opener=None):
    url = _url(route)
    if not url:
        return None, "bad base"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        r = (opener or urllib.request.urlopen)(req, timeout=TIMEOUT)
        with r:
            d = json.loads(r.read(200_000))
        return (d, None) if isinstance(d, dict) else (None, "shape")
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:                       # timeout, DNS, refused, bad JSON
        return None, type(e).__name__


def _load_once():
    """Seed the in-memory copies from the blob once per process, so a restart keeps the last good POASwap reference."""
    if _loaded[0]:
        return
    _loaded[0] = True
    for route in ("price", "fx"):
        b = H.get_blob("pxref:" + route)[0]
        if isinstance(b, dict) and isinstance(b.get("body"), dict):
            with _lock:
                fa = b.get("fetched_at")
                _mem[route] = dict(body=b["body"], ts=fa, fetched_at=fa, err=None)


def refresh(route, now=None, opener=None):
    """One read of 'price' or 'fx', honoring the POLL_S floor (failures included, so a down POASwap is not hammered).
    Called off the request path from the indexer job, never from a reader. Single flight: the attempt time is stamped
    before the read, under the lock, so N callers that arrive together make one upstream read, not N. Keeps the last
    good body and its fetch time on failure. Writes a good body to the blob with its fetch time. Never raises."""
    now = time.time() if now is None else now
    _load_once()
    with _lock:
        last = _mem[route]["ts"]
        if last is not None and now - last < POLL_S:
            return "throttled"
        _mem[route]["ts"] = now            # claim the slot before the read: one upstream call under concurrency
    d, err = _get(route, opener)
    if d is not None:
        with _lock:
            _mem[route] = dict(body=d, ts=now, fetched_at=now, err=None)
        H.put_blob("pxref:" + route, dict(body=d, fetched_at=int(now)))
        return "ok"
    with _lock:
        _mem[route]["err"] = err           # ts already stamped above; keep the last good body and fetched_at
    return err


def _copy(route, now):
    """The last good POASwap copy and its age, read from memory only: no network and no DB read on the request path.
    The indexer job keeps the copy fresh. (body, age_s, err)."""
    _load_once()
    with _lock:
        m = dict(_mem[route])
    body = m["body"]
    ft = m.get("fetched_at")
    age = int(now - ft) if ft is not None else None
    return body, age, m["err"]


def market_price(now=None):
    """POASwap /api/v1/price as a passthrough, with the age of our copy, or (None, age) when we have no fresh copy.
    Memory-only reader: never reads the network. The indexer job (job_pxref) refreshes the copy off the request path."""
    now = time.time() if now is None else now
    body, age, _ = _copy("price", now)
    if not isinstance(body, dict) or age is None or age > KEEP_S:
        return None, age
    return body, age


def fx_rate(asset="SOL", now=None):
    """POASwap's rate for one asset as a Decimal, with as_of and staleness. POASwap sends a string or null and a stale
    flag; a stale or null rate is None (POAScan then shows no USD). Returns (Decimal|None, as_of_iso|None, stale_bool)."""
    now = time.time() if now is None else now
    body, age, _ = _copy("fx", now)
    if not isinstance(body, dict) or age is None or age > KEEP_S:
        return None, None, True
    pair = str(body.get("pair") or "")
    if asset and pair and pair.split("-", 1)[0].upper() != asset.upper():
        return None, body.get("as_of"), bool(body.get("stale"))
    if body.get("stale") is True:
        return None, body.get("as_of"), True
    rate = _dec(body.get("rate"))
    return (rate, body.get("as_of"), False) if rate and rate > 0 else (None, body.get("as_of"), True)


# ---------------- local computation: POASwap's rules, Decimal only ----------------
def _sig(d, n):
    """d rounded to n significant figures as a Decimal, or None. No float on the path."""
    if d is None or d == 0:
        return d
    q = d.adjusted()                       # power of ten of the most significant digit
    return d.quantize(Decimal(1).scaleb(q - (n - 1))).normalize()


WEIGHTED_MIN = 3   # WS34 item 2: with at least this many qualifying fills in the window, the volume-weighted median wins

def _weighted_median(win):
    """The POA-weighted median price over win rows (ts, price, usd, poa), Decimal only. Sort by price ascending, then
    pick the price at which the cumulative POA weight first reaches half the total (the lower weighted median). Pure."""
    rows = sorted(win, key=lambda r: r[1])
    total = sum((r[3] for r in rows), Decimal(0))
    if total <= 0:
        return rows[len(rows) // 2][1]
    acc = Decimal(0)
    for _ts, px, _usd, poa in rows:
        acc += poa
        if acc * 2 >= total:
            return px
    return rows[-1][1]


def local_price(fills, now=None, window_s=PRICE_WINDOW_S, min_fill_poa=MIN_FILL_POA, min_usd=None, weighted_median=False):
    """POA/USD from fills with POASwap's exclusions, Decimal only. A fill is a dict with ts, poa, usd (the fill's value
    in USD) and an optional test marker. Drops fills POASwap marks test and fills under min_fill_poa, then takes the
    median of the last MEDIAN_N in the window (or the last fill when fewer). thin means 2 significant figures, not 3.
    Returns a dict shaped like /api/v1/price's own fields (strings for money), with reference_source 'local'.

    WS34 item 2 (hardening headline-price path): min_usd, when set, additionally drops any fill whose USD value is below
    it (the $5 notional guard, so a sub-cent wash-trade self-fill cannot set the price). weighted_median, when set and at
    least WEIGHTED_MIN fills qualify in the window, replaces the last-fill/5-count median with the POA-weighted median
    (basis volume_weighted_median). Both default off, so the parity and flag-off round11 callers are byte-identical."""
    now = time.time() if now is None else now
    minp = min_fill_poa if isinstance(min_fill_poa, Decimal) else (_dec(min_fill_poa) or MIN_FILL_POA)
    mu = min_usd if (min_usd is None or isinstance(min_usd, Decimal)) else _dec(min_usd)
    rows = []
    for f in fills:
        if f.get("test") in (True, 1, "1", "true"):
            continue
        poa, usd, ts = _dec(f.get("poa")), _dec(f.get("usd")), f.get("ts")
        if poa is None or poa < minp or usd is None or usd <= 0 or ts is None:
            continue
        if mu is not None and usd < mu:   # WS34 item 2: the $5 USD notional guard
            continue
        rows.append((int(ts), usd / poa, usd, poa))
    rows.sort(key=lambda r: -r[0])
    win = [r for r in rows if r[0] >= now - window_s]
    vol = sum((r[2] for r in win), Decimal(0))
    out = dict(usd_per_poa=None, usd_per_1m_poa=None, shown=False, thin=None, basis=None, sig_figs=None,
               fills_7d=len(win), volume_7d_usd=str(vol.quantize(Decimal("0.01"))), min_fill_poa=str(minp),
               reference_source="local")
    if not win:
        return out
    thin = len(win) < THIN_FILLS or vol < THIN_USD
    if weighted_median and len(win) >= WEIGHTED_MIN:
        px = _weighted_median(win); basis = "volume_weighted_median"
    elif len(win) >= MEDIAN_N:
        pxs = sorted(r[1] for r in win[:MEDIAN_N]); px = pxs[len(pxs) // 2]; basis = "median_last_5_fills"
    else:
        px = win[0][1]; basis = "last_fill"
    n = 2 if thin else 3
    return dict(out, usd_per_poa=str(_sig(px, n)), usd_per_1m_poa=str(_sig(px * Decimal(10) ** 6, n)),
                shown=True, thin=thin, basis=basis, sig_figs=n)


def _agrees(a, b, tol=Decimal("0.01")):
    """Two POA/USD numbers agree within tol (1% by default). None when either is missing."""
    a, b = _dec(a), _dec(b)
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return abs(a - b) / b <= tol
