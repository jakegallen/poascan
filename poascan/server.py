"""POASCAN HTTP server: pages, read-only JSON/CSV API, static files. Python stdlib only."""
import json, hashlib, os, re, csv, collections, zlib, io, gzip, time, logging, mimetypes, signal, threading, traceback, urllib.parse
from html import escape as E
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from . import guard as GD
from . import clientip as CIP
from . import visits as VS
from . import ratelimit as RL
from . import webhooks as WH
from . import network as NW
from . import keysafe as KS
from . import names as NM
from . import opsinternal as OI
from . import checkin as CK
from . import wallet as WB, walletview as WV
from . import opsdash as OD
from . import chartpop as CP
from . import protocol as PT
from . import standing as SD
from . import governance as GV, gradingview as GVW
from . import kin as KN
from . import segments as SG
from . import htmlcache as HC
from . import crawlctl as CC
from . import db, analytics as A, agents as G, indexer as I, views as V, views2 as V2, views3 as V3, views4 as V4, live as L, agentapi as AG, start as ST, faq as FQ, ui as UI, og as OG, receipts as RC, records as RR, history as HI, calibration as CA, cohorts as CO, reconcile as RE, maint as MT, swap as SW, swapclient as SC, links as LK
from . import addrlight as AL
from . import apitel as APT
from . import apisamples as ASM
from . import agentshub as AH
from . import apps as AP
from . import healthedge as HE

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")
ROOT_FILES = {"/favicon.ico": ("favicon.ico", "image/x-icon"), "/favicon.svg": ("favicon.svg", "image/svg+xml"),
              "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"), "/apple-touch-icon-precomposed.png": ("apple-touch-icon.png", "image/png"),
              "/site.webmanifest": ("site.webmanifest", "application/manifest+json")}
WH_RX = re.compile(r"^/api(?:/v1)?/webhooks(?:/wh_[A-Za-z0-9]{20}(?:/test)?)?$")   # 1.26.457: webhook writes
EST_RX = re.compile(r"^/api(?:/v1)?/(?:address/poa1\w+/established|established/poa1\w+)$")   # 1.26.361: served without a heavy slot (_is_free)
log = logging.getLogger("server")
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
STARTED = int(time.time())
_TRACK_SALT = os.urandom(8).hex()   # 1.26.362: per-boot salt for the spike dump's client net hash; never stored
_HEALTH_ONLY = threading.local()   # 1.26.424: True when a thread came from the /healthz connection reserve
SUMMARY_WAIT = float(os.environ.get("POASCAN_SUMMARY_WAIT_S", "3.0"))
ADDR_WAIT = float(os.environ.get("POASCAN_ADDR_WAIT_S", "5.0"))   # WS38 item 4: the full /api/address/* route's analytics budget (flag on only)
WS38_SUMMARY_SNAP_S = float(os.environ.get("POASCAN_WS38_SUMMARY_SNAP_S", "20"))   # WS38 item 4: how often the background summary snapshot refreshes (flag on only)
_SUMMARY_LAST = {"swaps": None, "concentration": None}
_SUMMARY_LOCK = threading.Lock()
# 1.26.464: the last good /api/summary body, kept on the volume. After a restart the first live snapshot can take minutes
# (the Dec 8 2026 7:20 AM PT outage answered 503 for that whole window and POASwap had no good read). Until the first
# snapshot is built, or while swaps and concentration are not ready, this copy is served as a 200 marked
# served "last_good" with X-Stale true. Never cached at the edge. Written at most every SUMMARY_DISK_EVERY seconds.
SUMMARY_DISK = os.path.join(os.path.dirname(os.environ.get("POASCAN_DB", "/data/poascan.db")) or "/data", "summary-last.json")
SUMMARY_DISK_EVERY = 60
SUMMARY_DISK_MAX_AGE = 6 * 3600
_SUMMARY_DISK = {"saved": 0.0}

def summary_disk_save(body, now=None):
    now = now or time.time()
    if now - _SUMMARY_DISK["saved"] < SUMMARY_DISK_EVERY: return False
    _SUMMARY_DISK["saved"] = now
    try:
        tmp = SUMMARY_DISK + ".tmp"
        with open(tmp, "w") as f: f.write(body)
        os.replace(tmp, SUMMARY_DISK); return True
    except OSError: return False

def summary_disk_load(now=None):
    """(body, saved_ts) of the last good summary, marked served last_good, or None when missing or over SUMMARY_DISK_MAX_AGE."""
    try:
        at = os.path.getmtime(SUMMARY_DISK)
        if (now or time.time()) - at > SUMMARY_DISK_MAX_AGE: return None
        with open(SUMMARY_DISK) as f: d = json.load(f)
    except (OSError, ValueError): return None
    if not isinstance(d, dict): return None
    d.update(served="last_good", served_as_of=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(at))), stale=True)
    return json.dumps(d, default=str), at
COMMIT = os.environ.get("GIT_SHA") or None   # deployed git SHA (Dockerfile ENV from the deploy build-arg); None in local builds
# Process start/restart count, persisted in a DB blob on the Fly volume so it survives restarts (the guard exits the
# process on a hang or an OOM, Fly restarts it, and the next boot bumps this). boot_at is this process's start time;
# count/first_at are null until _record_start() runs at boot (tests that call api() directly never bump it).
STARTS = {"count": None, "boot_at": STARTED, "first_at": None}

def _record_start():
    """Bump the persisted start counter once, at boot. Never raises."""
    try:
        prev = db.get_blob("proc_starts")[0] or {}
        n = int(prev.get("count") or 0) + 1
        first = prev.get("first_at") or STARTED
        db.put_blob("proc_starts", {"count": n, "first_at": first, "last_at": STARTED})
        STARTS.update(count=n, first_at=first)
    except Exception as e:
        log.warning("start counter: %s", type(e).__name__)

NUM_RX = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
def cell(v):
    """CSV cell (SC-015): a text value a spreadsheet would run as a formula (=, +, -, @, tab, CR) gets a leading
    apostrophe. Numbers, and text that is just a number such as "-1.5", are left as they are."""
    if isinstance(v, (dict, list)): v = json.dumps(v)
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") and not NUM_RX.match(v): return "'" + v
    return v

def to_csv(rows):
    if not rows: return ""
    buf = io.StringIO(); keys = list(dict.fromkeys(k for r in rows for k in r.keys()))   # union: optional fields still get a column
    w = csv.DictWriter(buf, fieldnames=[cell(k) for k in keys], extrasaction="ignore"); w.writeheader()
    for r in rows: w.writerow({cell(k): cell(v) for k, v in r.items()})
    return buf.getvalue()

INT_RX = re.compile(r"^[+-]?\d{1,18}$")
def qint(qs, k, default, lo, hi):
    """An integer query parameter (SC-002): missing or empty is the default, anything else non-integer is a 400,
    and the value is clamped to [lo, hi]."""
    v = (qs.get(k) or [""])[0].strip()
    if v == "": return default
    if not INT_RX.match(v): raise BadRequest(f"{k} must be an integer from {lo} to {hi}")
    return max(lo, min(hi, int(v)))

TXS_MAX, OFFSET_MAX = 1000, 10_000   # 1.26.280: a 10M OFFSET makes SQLite walk every skipped row (a cheap DoS); 10k is plenty for the API and deep paging uses the keyset cursor (/api/v1/address/<a>/txs?cursor=)
TYPE_RX = re.compile(r"^[a-z][a-z-]{0,30}$")   # 1.26.280: tx type is a lowercase-hyphen token (e.g. grade-sealed); reject junk before it reaches the query (the value is already a bound parameter, so this is input hygiene, not injection defence)

SWAP_STATUSES = ("open", "held", "filled", "cancelled", "expired", "delisted", "refunded")
def swap_filter(rows, qs):
    """/api/v1/swaps?status=a,b (live is an alias of open) and include_expired=1 (adds expired offers to a status
    filter). Without status the default list already holds every offer, expired ones included, so include_expired
    alone changes nothing. An unknown status is a 400."""
    want = {x.strip().lower() for v in qs.get("status", []) for x in v.split(",") if x.strip()}
    want = {"open" if x == "live" else x for x in want}
    bad = sorted(want - set(SWAP_STATUSES))
    if bad: raise BadRequest("status must be one or more of live, " + ", ".join(SWAP_STATUSES) + f" (got {', '.join(bad)})")
    ie = (qs.get("include_expired") or [""])[0]
    if ie not in ("", "0", "1", "true", "false"): raise BadRequest("include_expired must be 1 or 0")
    if want:
        if ie in ("1", "true"): want.add("expired")
        rows = [r for r in rows if r.get("status") in want]
    if _r17_srv():   # WS37 item 5 (flag off: skipped, byte-identical): version/chain/max_price/takeable/maker filters
        rows = _swap_filter_r17(rows, qs)
    if _ws47_srv():
        # WS47 item 3 (flag off: skipped, byte-identical): the durable archive exclusion and the redefined ?version
        # semantics, applied AFTER the other filters and BEFORE swap_page (so counts, totals and Next links are correct).
        # Uses the DURABLE classification only, never the served (version or 1) label the old hide used; a confirmed v2 a
        # store copy labelled v1 is kept (and relabelled 2), a confirmed v1 is archived out of the default and ?version=2
        # views, and ?version=1 returns the archived confirmed v1 only. A direct offer detail (store.offer) is unaffected.
        rows = SW.ws47_filter(rows, (qs.get("version") or [""])[0])
    return rows

def _status_filled_only(qs):
    """WS37 item 2: True when the request's status filter is exactly filled (status=filled, possibly repeated). 'live'
    aliases open, so it never counts as filled. Pure."""
    want = {x.strip().lower() for v in qs.get("status", []) for x in v.split(",") if x.strip()}
    return want == {"filled"}

def _swap_price(r):
    """native asset per POA (want / poa), the same price the quote uses, or None. Pure."""
    try:
        return (r.get("want") or 0) / (r.get("poa") or 0) if r.get("poa") else None
    except (TypeError, ZeroDivisionError):
        return None

def _offer_side(r):
    """WS38 item 3: the taker's side for a swap row. Every current offer locks POA for the maker (the taker buys POA),
    and no stored row carries a reliable maker-wants-POA marker, so every current offer is side 'buy'. Documented so a
    sell filter correctly matches none until such an offer exists. Pure."""
    return "buy"

def _swap_filter_r17(rows, qs):
    """WS37 item 5 (only reached with the flag on): the version, chain, max_price, takeable and maker filters for
    /api/swaps and /api/v1/swaps, combined with AND and applied after projection (so a projected-filled offer is already
    excluded from status=open) and before swap_page. An invalid value raises BadRequest (400). Pure read; no upstream."""
    def one(k):
        v = qs.get(k) or []
        return (v[0] or "").strip() if v else ""
    out = rows
    ver = one("version").lower()
    if ver:
        if ver in ("1", "v1"): vset = {1}
        elif ver in ("2", "v2"): vset = {2}
        else: raise BadRequest("version must be 1 or 2")
        # WS47 (flag off: the served-label filter as today): under WS47 the ?version filter is applied on the DURABLE
        # classification by SW.ws47_filter after this pass, so the served (version or 1) filter is skipped here (it would
        # wrongly keep an unknown as v1 and drop a store-mislabelled v2). The value is still validated above (400 on a bad one).
        if not _ws47_srv():
            out = [r for r in out if (r.get("version") or 1) in vset]
    chain = one("chain")
    if chain:
        c = chain.lower()
        out = [r for r in out if (r.get("chain") or "").lower() == c]
    mp = one("max_price")
    if mp:
        try: mpv = float(mp)
        except ValueError: raise BadRequest("max_price must be a number")
        import math as _math
        if mpv < 0 or not _math.isfinite(mpv): raise BadRequest("max_price must be a non-negative number")   # reject NaN and +/-inf
        out = [r for r in out if (_swap_price(r) is not None and _swap_price(r) <= mpv)]
    tk = one("takeable").lower()
    if tk:
        if tk in ("1", "true"): tv = True
        elif tk in ("0", "false"): tv = False
        else: raise BadRequest("takeable must be 1 or 0")
        out = [r for r in out if bool(r.get("takeable")) is tv]
    mk = one("maker")
    if mk:
        if not V.ADDR_RX.match(mk): raise BadRequest("maker must be a poa1 address")
        out = [r for r in out if (r.get("maker") or "") == mk]
    if _ws38_srv():
        # WS38 item 3 (flag off: asset and side are ignored as today, byte-identical): the open-swap asset and side
        # filters, combined with AND with every filter above and applied after projection and before swap_page. Pure
        # read; an invalid value is a 400 (as the quote does for asset).
        asset = one("asset").upper()
        if asset:
            if asset not in ("SOL", "ETH", "USDC"): raise BadRequest("asset must be SOL or ETH")
            out = [r for r in out if (r.get("asset") or "").upper() == asset]
        side = one("side").lower()
        if side:
            if side not in ("buy", "sell"): raise BadRequest("side must be buy or sell")
            # side is the taker's side (as in the SDK quote): buy means the taker buys POA, matching offers whose maker
            # locks POA. Every current offer locks POA (there is no reliable per-row field for the other direction), so
            # buy matches every offer and sell matches none until a maker-wants-POA offer exists.
            out = [r for r in out if _offer_side(r) == side]
    if _v1_launch_off() and not _ws47_srv():
        # WS37 item 5 (flag off: never reached): while POASwap has v1 off, hide OPEN v1 offers from every open list and
        # from the quote's open_offers, including an explicit version=1 request (the default while v1 is off). Historical
        # v1 fills and cancels stay listable, and a direct offer detail (store.offer, not this filter) stays readable.
        # WS47 (flag on): this served-label hide is REPLACED by SW.ws47_filter's durable-confirmed-v1 archive exclusion
        # (never the served label), so a store-mislabelled v2 is not hidden even if POASwap later reports v1_off.
        out = [r for r in out if not (r.get("status") == "open" and (r.get("version") or 1) == 1)]
    return out

SWAP_PAGE_MAX = 1000
def swap_page(rows, qs):
    """1.26.347: /api/swaps honours ?offset (rows to skip, default 0) and ?limit (at most SWAP_PAGE_MAX; default is
    every remaining row). Both must be non-negative integers. Applied after swap_filter, so paging and the status
    filter compose. The default list (no offset, no limit) is unchanged."""
    def _n(k):
        v = (qs.get(k) or [None])[0]
        if v in (None, ""): return None
        if not v.isdigit(): raise BadRequest(k + " must be a non-negative integer")
        return int(v)
    off = _n("offset") or 0
    lim = _n("limit")
    if lim is not None: lim = min(lim, SWAP_PAGE_MAX)
    return rows[off:(off + lim) if lim is not None else None]

# WS37 item 14: ALL the /api/swaps filter + paging params. ETag folding and the last-good "default body" gate must use
# the full set (not just status/include_expired/offset/limit), or a copy filtered by a new filter (version, chain,
# max_price, takeable, maker) shares an ETag with another body or is stored as the default last-good copy.
_SWAP_FILTER_KEYS = ("status", "include_expired", "offset", "limit", "version", "chain", "max_price", "takeable", "maker")
_SWAP_FILTER_KEYS_R16 = ("status", "include_expired", "offset", "limit")   # the pre-WS37 fold set (flag off: byte-identical)
# WS38 item 3: asset and side join the fold set so a copy filtered by them gets a distinct ETag and is not stored as the
# default last-good copy (flag off: the WS37 set, byte-identical).
_SWAP_FILTER_KEYS_WS38 = _SWAP_FILTER_KEYS + ("asset", "side")

def _swap_filter_keys():
    if _ws38_srv():
        return _SWAP_FILTER_KEYS_WS38
    return _SWAP_FILTER_KEYS if _r17_srv() else _SWAP_FILTER_KEYS_R16

def _swap_is_filtered(p, qs):
    """True when an /api/swaps request carries ANY filter/paging param, so its body is NOT the default last-good copy.
    WS37 folds the new filters in too; flag off it is the pre-WS37 set (byte-identical)."""
    return p == "/api/swaps" and any(k in qs for k in _swap_filter_keys())

def _prepage_fkey(qs):
    """ITEM C: the canonical filter key for the pre-pagination cache -- the present filter/paging params (status,
    include_expired, offset, limit, and, under their flags, version/chain/max_price/takeable/maker/asset/side) in the
    canonical order of _swap_filter_keys(). Two requests with the same filter_key resolve to the same filtered+sliced
    page. Pure."""
    return tuple((k, tuple(qs[k])) for k in _swap_filter_keys() if k in qs)

def _swap_etag_fold(tag, p, qs):
    """WS37 item 14 (flag off: the pre-WS37 fold, byte-identical): fold ALL the swap filter/paging params AND the v1
    launch state into a /api/swaps ETag, so a filtered copy or one varied only by the v1-off hiding never shares a tag
    with another body (which would 304 the wrong one). Non-/api/swaps tags and a None tag pass through unchanged."""
    if not (tag and p == "/api/swaps"):
        return tag
    if _r17_srv():
        parts = [k + "=" + ",".join(qs[k]) for k in _swap_filter_keys() if k in qs]   # WS38 item 3: _swap_filter_keys() adds asset/side when on; flag off it is _SWAP_FILTER_KEYS, byte-identical
        parts.append("v1off=" + ("1" if _v1_launch_off() else "0"))   # the launch-state hiding is applied after _cached, so fold it here
        return 'W/"' + hashlib.sha1((tag + "|" + "|".join(parts)).encode()).hexdigest()[:20] + '"'
    if any(k in qs for k in _SWAP_FILTER_KEYS_R16):
        _k = "|".join(k + "=" + ",".join(qs[k]) for k in _SWAP_FILTER_KEYS_R16 if k in qs)
        return 'W/"' + hashlib.sha1((tag + "|" + _k).encode()).hexdigest()[:20] + '"'
    return tag

_PARAMS_LAST = {}   # last non-empty params mirror copy: served if a later blob read is empty, so the mirror never goes blank
def _params_mirror():
    """The body of /api/params and its /api/v1 alias: the hourly upstream params POAScan already caches in the "params"
    blob (indexer.job_hourly_meta reads minepoa.com/api/params once an hour and stores the whole copy). 1.26.407: the
    swap_fee* keys (swap_fee_bp, swap_fee_from_ts, swap_fee_wallet) pass through too, as upstream publishes them; no page
    prints them (the 1% fee is shown once, on /swaps). Every upstream key passes straight through, including the emission set (seal_load_frozen_from_epoch,
    emission_ceiling, emission_carry_from_epoch and the rest); nothing is dropped or fabricated. The last non-empty copy
    is kept in memory and served if a later read comes back empty, so the mirror stays reliable (last-good, never
    upstream on the request path). The route is slot-exempt (_is_params), so an API storm never sheds it with 503."""
    try: d = dict(A.params())
    except Exception: d = {}
    if d: _PARAMS_LAST.clear(); _PARAMS_LAST.update(d)
    elif _PARAMS_LAST: d = dict(_PARAMS_LAST)
    return d

_CHAINS_LAST = {}   # WS29 item 5: last non-empty chains blob copy, served if a later blob read is empty or the DB is locked
def _round10_srv():
    """WS29: POASCAN_SWAP_V2_ROUND10_FIXES on AND POASCAN_SWAP_V2 on. Off by default, so the item 5 chains path is dormant
    and every /api/chains response is byte-identical to 5950071d."""
    try:
        from . import swapv2 as _SV2
        return _SV2.round10_on()
    except Exception:
        return False

def _round11_srv():
    """WS31: POASCAN_SWAP_V2_ROUND11_FIXES on AND POASCAN_SWAP_V2 on. Off by default, so the Round 11 load-resilience
    serving (stale-on-version-move for a detail) is dormant and every response is byte-identical to 8864e027."""
    try:
        from . import swapv2 as _SV2
        return _SV2.round11_on()
    except Exception:
        return False

def _round12_srv():
    """WS33: POASCAN_SWAP_V2_ROUND12_FIXES on AND POASCAN_SWAP_V2 on. Off by default, so the Round 12 server changes
    (item 3 detail freshness / last_trade, item 4 CLI version pass-through and the join-with-anything 426) are dormant
    and every response is byte-identical to 639fd3e6."""
    try:
        from . import swapv2 as _SV2
        return _SV2.round12_on()
    except Exception:
        return False

def _hardening_srv():
    """WS34: POASCAN_PRE_MAINNET_HARDENING on (exact "1"). Unlike the Round helpers it is NOT gated under POASCAN_SWAP_V2
    (items 1, 5 and 9 cover site-wide pages, the HTML cache and boot). Off by default, so every server response, header,
    status code, cache entry and boot order is byte-identical to 405cd558."""
    try:
        from . import swapv2 as _SV2
        return _SV2.hardening_on()
    except Exception:
        return False

def _r15_srv():
    """WS35: POASCAN_R15_MM_AND_INDEXING on (exact "1"). Like the hardening helper it is NOT gated under POASCAN_SWAP_V2
    (item 2 covers the site-wide /tx and /address negative cache). Off by default, so every server response, header,
    status code, cache entry and boot order is byte-identical to 87447980."""
    try:
        from . import swapv2 as _SV2
        return _SV2.r15_mm_on()
    except Exception:
        return False

def _r16_srv():
    """WS36: POASCAN_WS36_R16_FIXES on (exact "1"). Like the WS35 helper it is NOT gated under POASCAN_SWAP_V2 (items 3
    and 4 cover the site-wide /tx and /address negative cache and the address balance). Off by default, so every server
    response, header, status code, cache entry and boot order is byte-identical to 708afa43."""
    try:
        from . import swapv2 as _SV2
        return _SV2.r16_fixes_on()
    except Exception:
        return False

def _r16_item2_srv():
    """WS36 Addendum 1 (Item 2 Part 2): POASCAN_WS36_R16_ITEM2_FILLS on (exact "1"). Off by default, so every served
    swap body is byte-identical to origin/main (the serve-time fill projection is never applied)."""
    try:
        from . import swapv2 as _SV2
        return _SV2.r16_item2_fills_on()
    except Exception:
        return False

def _r17_srv():
    """WS37: POASCAN_WS37_R17_FIXES on (exact "1"). Like the WS35 and WS36 helpers it is NOT gated under POASCAN_SWAP_V2
    (the balance freshness, quote latency bound, non-blocking filled list, tx 404, open filters and status fields cover
    every read path). Off by default, so every server response, header, status code, cache entry and boot order is
    byte-identical to origin/main 8fe804c1."""
    try:
        from . import swapv2 as _SV2
        return _SV2.r17_fixes_on()
    except Exception:
        return False

def _ws38_srv():
    """WS38: POASCAN_WS38_R18_FIXES on (exact "1"). Like the WS35, WS36 and WS37 helpers it is NOT gated under
    POASCAN_SWAP_V2 (the balance watermark, non-blocking lists and asset/side filters cover every read path). Off by
    default, so every server response, header, status code, cache entry and boot order is byte-identical to origin/main
    816b8dd6."""
    try:
        from . import swapv2 as _SV2
        return _SV2.ws38_r18_fixes_on()
    except Exception:
        return False

def _ws47_srv():
    """WS47: POASCAN_WS47_RETIRE_V1_SWAPS on (exact "1") AND POASCAN_SWAP_V2 on. Off by default, so swap_filter, the quote
    and every server-rendered swap page are byte-identical to origin/main (no archive exclusion, no durable version read)."""
    try:
        return bool(SW.ws47_on())
    except Exception:
        return False

def _ws41_srv():
    """WS41: POASCAN_WS41_RESTART_SWAPS on (exact "1"). Like the WS35..WS38 helpers it is NOT gated under POASCAN_SWAP_V2
    (the list pregate, the prebuilt full-list snapshot, the boot warm, the local-facts status and the cold page budget
    cover every read path). Off by default, so every server response, header, status code, cache entry and boot order is
    byte-identical to origin/main (the new boot phase is absent and the prebuilt snapshot stays empty and unread)."""
    try:
        from . import swapv2 as _SV2
        return _SV2.ws41_restart_swaps_on()
    except Exception:
        return False

def _ws50_srv():
    """WS50: POASCAN_WS50_TX_LOCAL_FALLBACK on (exact "1"). NOT gated under POASCAN_SWAP_V2 (it applies to every tx type);
    the swap-specific fields still follow the swap flags at their own call sites, and it works with WS49 on or off and
    does not require WS48. Off by default, so every server response, header, status code, cache entry, ETag, thread
    count, boot order and page HTML is byte-identical to origin/main (the local tx fallback never fires)."""
    try:
        from . import swapv2 as _SV2
        return _SV2.ws50_tx_local_fallback_on()
    except Exception:
        return False

def _ws44_srv():
    """WS44: the swap module's _ws44() gate mirrored here (WS41 on AND WS43 freshness on AND WS44 enriched-rebuild on).
    Used only to gate surfacing SW.ws44_stats() in /api/status diagnostics; the swap serving behavior is gated inside the
    swap module (_ws44()). Must match _ws44() so the diag body is byte-identical to origin/main whenever WS44 is not
    actually effective (e.g. WS43 off): the swap_ws44 key is then absent."""
    try:
        from . import swapv2 as _SV2
        return bool(_ws41_srv() and _SV2.ws43_swaps_freshness_on() and _SV2.ws44_enriched_rebuild_on())
    except Exception:
        return False

def _ws45_srv():
    """WS45: the swap module's _ws45() gate mirrored here (WS41 + WS43 + WS44 + WS45 reservation-checks all on). Used only
    to gate surfacing SW.ws45_stats() in /api/status diagnostics and the slot-exempt /api/v1/swaps/diagnostics route; the
    reservation serving behavior is gated inside the swap module (_ws45()). Must match _ws45() so the diag body is
    byte-identical to origin/main and the route 404s whenever WS45 is not actually effective (e.g. WS44 off)."""
    try:
        from . import swapv2 as _SV2
        return bool(_ws44_srv() and _SV2.ws45_reservation_checks_on())
    except Exception:
        return False

def _ws42_srv():
    """WS42: POASCAN_WS42_OVERLOAD_RELIEF on (exact "1"). Off by default, so every server response, header, status
    code, cache entry and boot order is byte-identical to origin/main. See PR 436 for the WS41 split."""
    try:
        from . import ws42 as _W42
        return _W42.on()
    except Exception:
        return False

def _ws51_srv():
    """WS51: POASCAN_WS51_WARM_STALE on (exact "1"), delegated to htmlcache.ws51_on() (one source of truth). Off by
    default, so every response, header, status code, cache entry, thread count, snapshot write and boot order is
    byte-identical to origin/main. Fail-closed: any exception reading the flag is off."""
    try:
        return HC.ws51_on()
    except Exception:
        return False

def _ws52_srv():
    """WS52: POASCAN_WS52_RESERVED_BUDGET on (exact "1"), delegated to htmlcache.ws52_on() (one source of truth). Off by
    default, so the WS50 light /tx page build keeps its WS51/WS50 behavior and every response, header, status, cache
    entry, thread count and boot order is byte-identical to origin/main. Fail-closed: any exception reading the flag is
    off. Gates fixes 1 to 4 (the reserved budget lives in htmlcache; this gates the server-side light /tx page build)."""
    try:
        return HC.ws52_on()
    except Exception:
        return False

def _ws52_epoch_srv():
    """WS52 fix 5 (optional, INDEPENDENT flag): POASCAN_WS52_EPOCH_RECORDS_STALE on (exact "1"). Off by default, so
    /api/epoch-records shedding stays byte-identical even when POASCAN_WS52_RESERVED_BUDGET is on. Fail-closed."""
    try:
        return os.environ.get("POASCAN_WS52_EPOCH_RECORDS_STALE", "0") == "1"
    except Exception:
        return False

# WS52 fix 5: the last fresh full /api/epoch-records JSON body + its stamp headers, keyed by (segment, api prefix), so a
# stale copy is only ever served back to a request of the SAME segment and prefix (the body embeds SG.qs() per row url).
# Remembered only when the epoch flag is on; empty off. Bounded (segments and the two prefixes are few).
_WS52_EPOCH_LAST = collections.OrderedDict()
_WS52_EPOCH_LAST_MAX = 16

def _ws52_epoch_key(h):
    """WS52 fix 5: the (segment, api prefix) key for the epoch-records stale store, from a request handler. The prefix
    distinguishes /api from /api/v1 so a stale body is never served across either axis."""
    try:
        seg = SG.selected()
    except Exception:
        seg = None
    try:
        pfx = "/api/v1" if (h._path_only() or "").startswith("/api/v1") else "/api"
    except Exception:
        pfx = "/api"
    return (seg, pfx)

# WS51 fix 2: the reserved-pages cycle stop event (None when the flag is off; no thread is started then).
_WS51_RESERVED_STOP = None
# WS51 contract: a stale page / stale metadata / metadata 503 must never be stored by a browser, Cloudflare or a second CDN.
_WS51_NOSTORE = {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"}

# ---------------------------------------------------------------- WS53 (POASCAN_WS53_EPOCH_RECORDS_PERSIST)
# Persist and prebuild the /api/epoch-records fallback across restarts (poascan #323). The Dec 31 2026 incident: the WS52
# in-memory epoch store (_WS52_EPOCH_LAST) is empty after every restart and is filled only by an admitted, not-busy
# full-list request, which under sustained load never happened, so /api/epoch-records answered 503 the whole window.
# WS53 persists the full body + original stamp to the POASCAN_DB directory, loads it before listening, prebuilds both
# prefixes for the current segment in the background (no visitor slots, no upstream reads), and serves the stored copy on
# a cold shed, an admitted busy read and the health-reserve path. Off by default, exact "1", fail-closed: off starts no
# thread, writes no file, and leaves every response / header / status / cache entry / boot order byte-identical.
# When WS53 is on it applies whether POASCAN_WS52_EPOCH_RECORDS_STALE is on or off; when both are on it REUSES the WS52
# store (_WS52_EPOCH_LAST) and response format (the (body, stamp-headers) tuple keyed by (segment, api prefix)).
def _ws53_srv():
    try:
        return os.environ.get("POASCAN_WS53_EPOCH_RECORDS_PERSIST", "0") == "1"
    except Exception:
        return False

WS53_DISK = os.path.join(os.path.dirname(os.environ.get("POASCAN_DB", "/data/poascan.db")) or "/data", "epoch-records-last.json")
WS53_SCHEMA = 1
WS53_SAVE_EVERY = 30          # coalesce non-forced disk writes to at most one per this many seconds (one background writer)
WS53_BODY_MAX = 2 * 1024 * 1024    # per-entry body cap
WS53_FILE_MAX = 16 * 1024 * 1024   # whole-file cap
WS53_ENTRY_MAX = _WS52_EPOCH_LAST_MAX   # at most 16 entries, shared bound with the WS52 store
WS53_BUILD_WAIT = 5.0         # bounded local analytics deadline per background build
WS53_SAFETY_S = 60            # low-frequency safety rebuild for a missed signal or a segment change
WS53_BACKOFF_MIN, WS53_BACKOFF_MAX = 5.0, 60.0   # deferral backoff when visitor locks are busy

# WS53 write ordering: a monotonic generation per stored copy so a late or concurrent write never replaces a newer copy
# with an older one. _WS53_GEN lives beside the shared _WS52_EPOCH_LAST; the (body, headers) tuple stays WS52-shaped.
_WS53_GEN = {}
_WS53_GEN_SEQ = [0]
_WS53_RESTORED = set()        # keys whose current copy came from the boot disk load (hit source = restored), cleared when rebuilt
_WS53_STORE_LOCK = threading.Lock()
_WS53_SAVE_LOCK = threading.Lock()       # serialize disk writes
_WS53_DISK_STATE = {"saved": 0.0, "gen": -1, "dirty": False}
_WS53_SIGNAL = threading.Event()         # nonblocking, coalescing close signal for the prebuild worker
_WS53_STOP = None                        # prebuild worker stop event (None when the flag is off; no thread started then)
_WS53_HEALTH_SEM = threading.Semaphore(1)   # at most one health-reserve fallback served at a time (fix 5)

# WS53 fix 7: fixed-name diagnostic counters, exposed as the ws53 object on /api/status only when the flag is on. No client
# IPs, raw query strings or bodies are ever stored here; reasons are passed by each caller, never inferred from latency.
_WS53_LOCK = threading.Lock()
_WS53 = {
    "shed_by_reason": {r: 0 for r in ("ip_heavy", "scrape_slots", "heavy_slots", "preslot", "health_reserve", "meta_busy", "records_busy", "other")},
    "hit_by_source": {"memory": 0, "restored": 0},
    "hit_by_entry": {"admission_shed": 0, "admitted_busy": 0, "health_reserve": 0},
    "miss_by_entry": {"admission_shed": 0, "admitted_busy": 0, "health_reserve": 0},
    "ineligible": 0,
    "boot_loads": 0, "boot_skipped": 0,
    "disk_write_failures": 0,
    "build_ok": 0, "build_deferred": 0, "build_timeout": 0,
    "evictions": 0,
    "last_build_at": None,
}
def _ws53_bump(path, n=1):
    try:
        with _WS53_LOCK:
            d = _WS53
            for k in path[:-1]:
                d = d[k]
            d[path[-1]] = d.get(path[-1], 0) + n
    except Exception:
        pass
def _ws53_diag():
    with _WS53_LOCK:
        return json.loads(json.dumps(_WS53))   # a deep copy; caller never mutates the live counters

def _ws53_evict():
    """Keep at most WS53_ENTRY_MAX entries. Evict the least-recently-used ARCHIVED entry, never the current segment's two
    copies. Caller holds _WS53_STORE_LOCK."""
    cur = SG.CURRENT
    protected = {(cur, "/api"), (cur, "/api/v1")}
    while len(_WS52_EPOCH_LAST) > WS53_ENTRY_MAX:
        victim = next((k for k in _WS52_EPOCH_LAST if k not in protected), None)
        if victim is None:
            break
        _WS52_EPOCH_LAST.pop(victim, None); _WS53_GEN.pop(victim, None); _WS53_RESTORED.discard(victim)
        _ws53_bump(("evictions",))

def _ws53_store(key, body, headers, gen=None, save=True, save_force=False, restored=False):
    """Store (or replace) the full body + original stamp for (segment, api prefix) in the shared WS52 store, newest-gen
    wins, evict LRU-keeping-current, then schedule the coalesced disk save. Never overwrites a newer copy with an older
    one. Returns True when it stored."""
    if key is None:
        return False
    if isinstance(body, (bytes, bytearray)) and len(body) > WS53_BODY_MAX:
        return False   # an oversized body is never stored (the file stays within its cap)
    if isinstance(body, str) and len(body.encode("utf-8", "surrogatepass")) > WS53_BODY_MAX:
        return False
    with _WS53_STORE_LOCK:
        g = gen
        if g is None:
            _WS53_GEN_SEQ[0] += 1; g = _WS53_GEN_SEQ[0]
        prev = _WS53_GEN.get(key)
        if prev is not None and g < prev:
            return False   # a newer copy is already stored; do not go backwards
        _WS52_EPOCH_LAST[key] = (body, dict(headers))
        _WS52_EPOCH_LAST.move_to_end(key)
        _WS53_GEN[key] = g
        if restored: _WS53_RESTORED.add(key)
        else: _WS53_RESTORED.discard(key)   # a freshly built or captured copy is no longer "restored from disk"
        _ws53_evict()
    if save:
        _ws53_schedule_save(save_force)
    return True

def _ws53_snapshot_entries():
    """The current in-memory entries as on-disk records, current-segment copies first (retained ahead of archived ones
    on eviction and on the file-size cap). Bodies are UTF-8 text (canonical JSON is valid UTF-8); sha256 is over the
    UTF-8 bytes."""
    cur = SG.CURRENT
    with _WS53_STORE_LOCK:
        items = list(_WS52_EPOCH_LAST.items())
        gens = dict(_WS53_GEN)
    def rank(kv):
        (seg, _pfx), _v = kv
        return (0 if seg == cur else 1)
    items.sort(key=rank)   # stable: current-segment copies kept ahead of archived ones
    out = []; total = 0; maxg = -1
    for (seg, pfx), (body, headers) in items:
        try:
            raw = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8", "surrogatepass")
            if len(raw) > WS53_BODY_MAX:
                continue
            text = raw.decode("utf-8", "surrogatepass")
            g = gens.get((seg, pfx), 0)
            ent = {"seg": seg, "pfx": pfx, "gen": g, "body": text, "sha256": hashlib.sha256(raw).hexdigest(),
                   "headers": {str(k): str(v) for k, v in (headers or {}).items()}}
            approx = len(json.dumps(ent)) + 2
            if total + approx > WS53_FILE_MAX or len(out) >= WS53_ENTRY_MAX:
                break   # protect the (already-first) current-segment copies; drop the rest
            out.append(ent); total += approx; maxg = max(maxg, g)
        except Exception:
            continue
    return out, maxg

def _ws53_schedule_save(force=False):
    """Coalesce writes to at most one per WS53_SAVE_EVERY seconds. A forced save (the first copy and every post-close
    copy) writes now; others set the dirty flag so the worker loop (and shutdown) flush the final pending write."""
    now = time.time()
    if force or (now - _WS53_DISK_STATE["saved"] >= WS53_SAVE_EVERY):
        _ws53_save()
    else:
        _WS53_DISK_STATE["dirty"] = True

def _ws53_save():
    """Atomic, serialized write following summary_disk_save(): a unique temp file in the same directory, fsync, then
    os.replace(). Rejects a snapshot older than the file already on disk. A failure keeps the previous file and the
    in-memory copy, counts once, and leaves the dirty flag for a later retry. Never called on a shed request."""
    with _WS53_SAVE_LOCK:
        tmp = None
        try:
            entries, maxg = _ws53_snapshot_entries()
            if maxg < _WS53_DISK_STATE["gen"]:
                return False   # never overwrite a newer file with an older snapshot
            doc = {"schema": WS53_SCHEMA, "generation": maxg, "saved_at": int(time.time()), "entries": entries}
            blob = json.dumps(doc)
            if len(blob.encode("utf-8", "surrogatepass")) > WS53_FILE_MAX:
                doc["entries"] = entries[:1]; blob = json.dumps(doc)   # keep the first (current) copy
            tmp = WS53_DISK + ".%d.tmp" % os.getpid()
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.write(fd, blob.encode("utf-8", "surrogatepass")); os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, WS53_DISK)
            _WS53_DISK_STATE.update(saved=time.time(), gen=maxg, dirty=False)
            return True
        except Exception:
            _ws53_bump(("disk_write_failures",))
            try:
                if tmp and os.path.exists(tmp): os.unlink(tmp)
            except Exception:
                pass
            return False

def _ws53_save_flush():
    """Flush a pending write within the shutdown budget (clean SIGTERM). Never raises."""
    try:
        if _WS53_DISK_STATE.get("dirty"):
            _ws53_save()
    except Exception:
        pass

def _ws53_load():
    """Load the persisted copies at boot, after database init and before the listener starts, with a bounded read. Every
    restored copy is immediately servable as stale. A missing, corrupt, oversized, wrong-version or checksum-failing file
    or entry is skipped and counted; it never stops boot and a bad entry never discards other valid entries."""
    try:
        if os.path.getsize(WS53_DISK) > WS53_FILE_MAX:
            _ws53_bump(("boot_skipped",)); return 0
        with open(WS53_DISK, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return 0   # no file or an unreadable one: a cold boot, not an error to count
    if not isinstance(doc, dict) or doc.get("schema") != WS53_SCHEMA or not isinstance(doc.get("entries"), list):
        _ws53_bump(("boot_skipped",)); return 0
    loaded = 0; maxg = _WS53_GEN_SEQ[0]
    for ent in doc["entries"]:
        try:
            seg = ent["seg"]; pfx = ent["pfx"]; body = ent["body"]; headers = ent["headers"]; g = int(ent.get("gen") or 0)
            if pfx not in ("/api", "/api/v1") or not isinstance(body, str) or not isinstance(headers, dict):
                _ws53_bump(("boot_skipped",)); continue
            raw = body.encode("utf-8", "surrogatepass")
            if len(raw) > WS53_BODY_MAX or hashlib.sha256(raw).hexdigest() != ent.get("sha256"):
                _ws53_bump(("boot_skipped",)); continue
            if _ws53_store((seg, pfx), body, headers, gen=g, save=False, restored=True):
                loaded += 1; maxg = max(maxg, g)
        except Exception:
            _ws53_bump(("boot_skipped",)); continue
    with _WS53_STORE_LOCK:
        _WS53_GEN_SEQ[0] = max(_WS53_GEN_SEQ[0], maxg)   # new gens exceed every loaded one, so a prebuild replaces a restored copy
    _WS53_DISK_STATE["gen"] = maxg
    _ws53_bump(("boot_loads",), loaded)
    return loaded

def ws53_note_close():
    """Indexer close hook: a nonblocking, coalescing signal that the prebuild worker should rebuild both prefixes after a
    local close commit. Off: returns at once, so ingestion is byte-identical and no thread is touched."""
    if not _ws53_srv():
        return
    _WS53_SIGNAL.set()

def _ws53_build_prefix(seg, pfx):
    """Build and store ONE prefix's full-list body from local epochs + metadata only, under a bounded analytics deadline.
    Counts its own outcome (build_ok / build_deferred / build_timeout), so a caller cannot double-count. Returns "ok",
    "deferred" (visitor locks busy, retry with backoff) or "skip" (stale metadata, empty-over-data or an error: keep the
    previous copy). Makes no upstream read and takes no visitor slot."""
    try:
        with A.light_deadline(WS53_BUILD_WAIT):
            m = AG.meta_or_last()
            if AG.meta_stale_fallback():
                return "skip"   # never store a body built with stale metadata as a fresh copy
            mh = AG.meta_headers(m)
            body = RR.full_list(AG.BASE, AG.API_PREFIX, SG.qs())
    except (A.Busy, A.NoCache, AG.MetaBusy):
        _ws53_bump(("build_deferred",)); return "deferred"   # visitor analytics/records locks busy: defer and retry with backoff
    except Exception:
        _ws53_bump(("build_timeout",)); return "skip"
    key = (seg, pfx)
    if body in (b"[]", "[]"):
        with _WS53_STORE_LOCK:
            have = _WS52_EPOCH_LAST.get(key)
        if have is not None and have[0] not in (b"[]", "[]"):
            return "skip"   # do not persist an empty list over existing data
    _ws53_store(key, body, mh, save=True, save_force=True)   # a post-close / first copy saves immediately
    _ws53_bump(("build_ok",))
    with _WS53_LOCK:
        _WS53["last_build_at"] = int(time.time())
    return "ok"

def _ws53_build_current(stop):
    """Build both prefixes for the current segment, setting and resetting the worker's segment context. Yields between the
    two. Returns True when at least one prefix deferred (so the loop retries sooner with backoff)."""
    seg = SG.CURRENT
    deferred = False
    with SG.use(seg):
        for pfx in ("/api", "/api/v1"):
            if stop is not None and stop.is_set():
                break
            if _ws53_build_prefix(seg, pfx) == "deferred":
                deferred = True
            if stop is not None:
                stop.wait(0.01)   # yield between prefixes; one build at a time, never a visitor slot
    return deferred

def _ws53_worker(stop):
    """One daemon thread. Builds both prefixes shortly after boot and after each close signal, with a 60 s safety rebuild
    for a missed signal or a segment change. Repeated signals for the same close collapse into one rebuild. On a deferral
    (visitor analytics/records locks busy) it retries with backoff 5 -> 60 s. Stops cleanly on shutdown; the shutdown
    path flushes any pending save."""
    try:
        A.background()   # cold computes take the bounded background slot, never a visitor heavy slot
    except Exception:
        pass
    wait = 0.0   # build immediately on start
    while not stop.is_set():
        if wait > 0:
            _WS53_SIGNAL.wait(wait)
        if stop.is_set():
            break
        _WS53_SIGNAL.clear()
        try:
            deferred = _ws53_build_current(stop)
        except Exception:
            deferred = False
        if _WS53_DISK_STATE.get("dirty"):
            _ws53_save()
        if deferred:
            wait = min(WS53_BACKOFF_MAX, max(WS53_BACKOFF_MIN, (wait * 2) if wait else WS53_BACKOFF_MIN))
        else:
            wait = WS53_SAFETY_S

def _ws51_diag():
    """WS51 fix 5: the ws51 diagnostics object -- htmlcache serve/reserved/snapshot counters plus agentapi metadata-busy
    counters. Reserved ages use the current segment's canonical visitor key. Live in-memory view, no SQLite, no upstream."""
    def reserved_age(path):
        try:
            a = HC.age(HC.key(path, {}, SG.selected(), False))
            return None if a is None else int(a)
        except Exception:
            return None
    d = HC.ws51_diag(reserved_age)
    try: d.update(AG.ws51_meta_counters())
    except Exception: pass
    return d

# WS42 items 3 and 4: the heavy analytics API routes (both /api/... and the /api/v1 alias via _norm()). Item 3 gives
# each a per-client counter (limit 1); item 4 coalesces in-flight cold computes of the cached ones. /api/network/events
# is uncached, so it is capped (item 3) but excluded from coalescing (item 4).
WS42_ANALYTICS_ROUTES = frozenset((
    "/api/forum", "/api/governance/never-established", "/api/governance/established", "/api/governance/grade-history",
    "/api/governance/settle-age", "/api/network/events", "/api/agents/activity-clock", "/api/agents/social",
    "/api/agents/calibration", "/api/cohorts", "/api/unlocks"))
# item 4 mapping: normalized route -> (analytics cache key, ttl). /api/network/events is deliberately absent.
WS42_COALESCE = {
    "/api/agents/calibration": ("calibration", 300), "/api/cohorts": ("cohorts", 300),
    "/api/agents/activity-clock": ("activity_clock", 600), "/api/agents/social": ("social", 600),
    "/api/governance/settle-age": ("settleage", 300), "/api/governance/never-established": ("govv2_never", 300)}
# item 3 fast 400: routes whose single parameter segment is inspected for impossible characters before any slot.
WS42_PARAM_ROUTES = frozenset(("address", "established", "wallet", "kin", "tx", "receipt"))
WS42_BAD_CHARS = frozenset("<>'\"")

def _ws42_seg_invalid(seg):
    """WS42 item 3: True when a path parameter segment, raw or after ONE urllib.parse.unquote, holds an impossible
    character: <, >, a single or double quote, or any whitespace (space, tab, newline, decoded control characters).
    Percent-encodings match case-insensitively (unquote handles %3C and %3c). + is not whitespace in a path
    (unquote, not unquote_plus). No address or hex validation is done: every other value keeps its existing route."""
    def hit(s):
        return any(c in WS42_BAD_CHARS or c.isspace() for c in s)
    if hit(seg):
        return True
    try:
        return hit(urllib.parse.unquote(seg))
    except Exception:
        return False

def _summary_swaps_conc():
    """WS38 item 4 (round-3 P2-4): the /api/summary swaps-status + concentration values. With the flag ON serve the warm
    background snapshot (_ws38_summary_snap keeps _SUMMARY_LAST current) so NEITHER SC.status(strict=True) nor
    A.concentration() runs on the request thread; compute on-thread only until the first snapshot is warm, then cache it.
    Flag OFF: compute on-thread and update the snapshot exactly as before (behaviour-identical to origin/main). Returns
    (swaps, concentration). Must be called inside the A.fast block so the flag-off compute keeps its bounded-wait."""
    if _ws38_srv():
        with _SUMMARY_LOCK:
            sw = _SUMMARY_LAST["swaps"]; conc = _SUMMARY_LAST["concentration"]
        if sw is not None and conc is not None:
            return sw, conc
    sw = SC.status(strict=True); conc = A.concentration()
    with _SUMMARY_LOCK:
        if sw: _SUMMARY_LAST["swaps"] = sw
        if conc: _SUMMARY_LAST["concentration"] = conc
    return sw, conc

def _bounded_addr(a, build, wait, light=None):
    """WS38 item 4 (round-3 P2-4): run the full /api/address build with a HARD overall wall-clock budget. The A.fast
    analytics budget bounds close_memo and A.cached, but it cannot interrupt a slow upstream read inside
    views.address_read(), so a 6 s read used to hold the request 6 s. Run the build on a bounded worker and return within
    `wait` seconds no matter what it does; on timeout (or an analytics-busy build) serve the light last-good payload
    marked stale, the same bounded answer the under-load path returns. The worker finishes in the background so its
    caches stay warm. `light` is a callable(addr) returning the light row (defaults to AL.payload); injectable for tests.
    Never blocks past `wait`; never raises except re-raising a non-Busy build error or a Busy with nothing local to serve."""
    box = {}
    ip = getattr(I.CLIENT, "ip", None); cr = bool(getattr(I.CLIENT, "crawler", False))
    seg = SG.selected() if SG.explicit() else None   # WS38 round-4 P2: the worker thread does not inherit the request's ?segment= thread-local, so capture it and re-apply it (G.profile -> A.epochs_raw and the response cache key both depend on the selected segment)
    def _run():
        try:
            if ip is not None: I.CLIENT.ip = ip
            I.CLIENT.crawler = cr
            SG.reset()
            if seg is not None: SG.set_selected(seg)
        except Exception:
            pass
        try:
            with A.fast(wait=wait):
                box["r"] = build()
        except (A.Busy, SW.Busy):
            box["busy"] = True
        except BaseException as e:
            box["e"] = e
        finally:
            try:
                db.release()
            except Exception:
                pass
    t = threading.Thread(target=_run, name="ws38-addr-budget", daemon=True)
    t.start(); t.join(max(0.0, float(wait)))
    if "r" in box:
        return box["r"]
    if "e" in box:
        raise box["e"]
    # timed out past the budget, or the build raised Busy within it: serve the light last-good payload
    row = None
    try:
        row = (light or (lambda ad: AL.payload(ad, reason="busy")))(a)
    except Exception:
        row = None
    if not row:
        raise SW.Busy("address build exceeded the %ss budget" % wait)
    row["balance_stale"] = True; row["stale"] = True
    row.setdefault("balance_refresh", "pending"); row["refresh_pending"] = True
    return row, False

def _v1_launch_off():
    """WS37 item 5: True when POASwap's cached launch flag says v1 is off (code "v1_off", the same copy
    hoststatus._apply_v2_gate reads). Read-only from the swapflag copy POAScan already polls; no new upstream read. Only
    consulted under the WS37 flag, so with the flag off it is never called and open lists are byte-identical. Never raises."""
    try:
        from . import swapflag as _F
        return _F.current().get("code") == "v1_off"
    except Exception:
        return False

def _cli_versions():
    """WS33 item 4a: (cli_latest, cli_min_supported) from the POASwap flag copy POAScan already holds (swapflag.current
    copies them only under the Round 12 flag, each as valid semver), or (None, None). No new POASwap read. Read-only.

    WS34 Addendum 1 D: with the hardening flag on, the optional POASCAN_CLI_LATEST / POASCAN_CLI_MIN_SUPPORTED env
    overrides apply (via swapv2.cli_versions_for: never below the passthrough for latest, never above the latest for
    min). Off, or no env, the passthrough stands, byte-identical."""
    try:
        from . import swapflag as _F, swapv2 as _SV2
        cur = _F.current()
        return _SV2.cli_versions_for({"cli_latest": cur.get("cli_latest"), "cli_min_supported": cur.get("cli_min_supported")}, _hardening_srv())
    except Exception:
        return (None, None)

def _chains_body():
    """WS29 item 5: the /api/chains (and /api/v1/chains) body with an in-memory last-good copy, so a shed or DB-locked
    blob read never blanks the map, plus the additive chains_as_of (ISO UTC of the last good chains read) and chains_age_s
    copy-age fields. upstream_notice behavior is unchanged. Only used when the Round 10 flag is on; the flag-off path is
    the inline blob read in api(), byte-identical to 5950071d."""
    try: d = dict(db.get_blob("chains")[0] or {})
    except Exception: d = {}
    if d: _CHAINS_LAST.clear(); _CHAINS_LAST.update(d)
    elif _CHAINS_LAST: d = dict(_CHAINS_LAST)
    n = chains_notice()
    if n: d["upstream_notice"] = n
    ok = I.last_ok("/api/chains")
    d["chains_as_of"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ok))) if ok else None
    d["chains_age_s"] = (int(time.time()) - int(ok)) if ok else None
    return d

def _estab_until(a):
    """established_expires_* plus established_until_epoch, established_warn, established_warn_closes (analytics.established_expiry_est). All None/False when unknown; never raises."""
    try:
        x = A.established_expiry_est(a)
        return {k: x.get(k) for k in ("established_expires_epoch_est", "established_expires_closes_left", "established_expires_ts_est", "established_expires_basis",
                                      "established_until_epoch", "established_warn", "established_warn_closes")}
    except Exception:
        return {}


def api(path, qs):
    """Return (rows_or_obj, is_list). Raises KeyError for unknown routes."""
    m = re.match(r"^/api/established/(poa1\w+)$", path)   # 1.26.456: alias a live client calls; same body as /api/address/<a>/established
    if m: path = f"/api/address/{m.group(1)}/established"
    if path == "/api/chain/closes":   # POASCAN data ask 1a: last N closes for the Chain KPI sparklines (archive only, counts only)
        cl = A.chain_closes((qs.get("limit") or ["24"])[0]); return dict(closes=cl, count=len(cl)), False
    if path == "/api/chain/pending-by-origin":   # POASCAN data ask 1c: pending answers per origin epoch by seal count 0..3
        rows = A.pending_by_origin_seals(); return dict(rows=rows, count=len(rows)), False
    if path == "/api/network/anchors-eta":   # POASCAN data ask 4a: next anchor ETA + cadence over the last 24 closes
        return A.anchor_eta(), False
    if path == "/api/health":
        h = A.health(); st = A.status(); fd = A.feeds()   # ok, state, chain and feeds: the same per-feed state as Network > Health and the pill
        from . import indexer as _IX
        load = _IX.bytes_1h()   # upstream response bytes (compressed) in the last 60 minutes, per endpoint key
        from . import hosted as _HO, routewatch as _RW, upstream as _UP, swapv2 as _SV
        tc = A.tx_counts()   # one cached scan reused for txs_indexed and (flag on) the swap v2 unknown-type rows
        hd = dict(ok=fd["ok"], state=fd["state"], chain=fd["chain"], core=fd["core"], core_basis=fd["core_basis"], core_not_ok=fd["core_not_ok"], degraded=fd["degraded"],
                    routes=fd["routes"], feeds=fd["feeds"], node_warming=fd.get("node_warming"), swap_route=_HO.swap_route(), route_halts=_RW.state(), upstream_host=_UP.current_host(), upstream=_UP.public(), load_1h=dict(total_bytes=sum(load.values()), by_endpoint=load,
                    txlist_every_s=_IX._txlist_every[0], txlist_reads_1h=_IX.txlist_events_1h()), tx_reads=_IX.shed_state(), address_reads=dict(agent_list=V._roster_skips[0], read_path=V._roster_skips[1], agent_list_fresh_s=V.ROSTER_FRESH_S), started=STARTED, commit=COMMIT, live_last_ok=h["live_last_ok"], node_as_of=st.get("as_of"), node_stale=st.get("stale"),
                    txs_indexed=tc["n"], jobs=h["jobs"], loops=_IX.loop_state(), census=G.census_clock(), endpoints=h["endpoints"], fast_index=FX.public_state(), page_cache=HC.state(), crawler_address=crawl_addr_stats(), crawl_limit=CC.state(), boot=boot_state())
        if fd.get("warming"):   # WS17 boot grace (POASCAN_BOOT_GRACE); absent when off, so the flag-off body is unchanged
            hd["warming"] = True; hd["warming_ends_at"] = fd.get("warming_ends_at")
        if _hardening_srv():
            # WS34 Addendum 1 C4 (flag on): a 503 here is the chain/route health verdict, NOT an unavailable server, so a
            # monitor can tell a stale chain from a down process. process_ok is always true (this code is running);
            # reason names why ok is false. Additive; the 503-when-not-ok status is unchanged.
            hd["process_ok"] = True
            if not fd["ok"]:
                hd["reason"] = "chain_stale" if fd.get("chain") != "Live" else ("core_route" if fd.get("core_not_ok") else "degraded")
            else:
                hd["reason"] = None
        return HE.stamp(_SV.apply_health(hd, tc.get("by_type"))), False   # WS4 health edge (POASCAN_HEALTH_EDGE) + WS9 swap v2 unknown types (POASCAN_SWAP_V2); both pass through when off, so the flag-off body is unchanged
    if path == "/api/routes":   # 1.26.188: route halts from POAScan's existing probes (routewatch.py)
        from . import routewatch as _RW
        return _RW.public(), False
    if path == "/api/summary":
        s = V.summary_json(); return s, False
    if path == "/api/atp20" or path.startswith("/api/atp20/"):
        try:
            from . import atp20 as _ATP
            return _ATP.http(path, qs), False
        except ValueError as e:
            raise BadRequest(str(e) or "bad request")
        except LookupError as e:
            raise NotFound(str(e) or "not found")
    if path == "/api/atp721" or path.startswith("/api/atp721/") or path == "/api/art" or path.startswith("/api/art/"):
        try:
            if path.startswith("/api/art"):
                from . import ac1art as _ART
                return _ART.http(path, qs), False
            from . import atp721 as _ATP721
            return _ATP721.http(path, qs), False
        except ValueError as e:
            raise BadRequest(str(e) or "bad request")
        except LookupError as e:
            raise NotFound(str(e) or "not found")
    if path == "/api/apps" or path.startswith("/api/apps/"):
        try:
            return AP.http(path, qs), False
        except ValueError as e:
            raise BadRequest(str(e) or "bad request")
        except LookupError as e:
            raise NotFound(str(e) or "not found")
    if path == "/api/txs":
        ov = (qs.get("offset") or [""])[0]
        if INT_RX.match(ov or "") and int(ov) > OFFSET_MAX: raise BadRequest(f"offset must be at most {OFFSET_MAX}; page deeper with /api/v1/address/<a>/txs?cursor=")   # 1.26.285: never silently clamp (a clamp served the wrong page)
        lim = qint(qs, "limit", 100, 1, TXS_MAX); off = qint(qs, "offset", 0, 0, OFFSET_MAX); typ = qs.get("type", [""])[0]; ad = qs.get("addr", [""])[0]
        if typ and not TYPE_RX.match(typ): raise BadRequest("type must be a tx type token (lowercase letters and hyphens)")
        w, a = [], []
        if typ: w.append("type=?"); a.append(typ)
        if ad: w.append("(from_addr=? OR to_addr=?)"); a += [ad, ad]
        sql = "SELECT * FROM txs" + (" WHERE " + " AND ".join(w) if w else "") + " ORDER BY ts DESC LIMIT ? OFFSET ?"
        return db.q(sql, tuple(a) + (lim, off)), True
    m = re.match(r"^/api/tx/([0-9a-fA-F]{64})$", path)
    if m: return tx_api(m.group(1)), False
    m = re.match(r"^/api/address/(poa1\w+)/established$", path)
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        return dict(address=a, **G.established_history(a), method=AG.BASE + "/about#established"), False
    m = re.match(r"^/api/address/(poa1\w+)/governance$", path)
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        bad = set(qs) - {"scope", "format"}
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        sc = (qs.get("scope") or ["segment"])[0]
        if sc not in ("segment", "all"): raise BadRequest("scope must be segment or all")
        return GV.api_agent(a, sc), False
    m = re.match(r"^/api/address/(poa1\w+)/timeline$", path)
    if m:   # 1.26.213: Agent profile v2 timeline, archive and close records only
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        if set(qs) - {"format"}: raise BadRequest("unknown parameter: " + ", ".join(sorted(set(qs) - {"format"})))
        from . import timeline as TL
        return TL.api(a), False
    m = re.match(r"^/api/address/(poa1\w+)/graded$", path)
    if m:   # 1.26.465: every graded answer, newest first, a page at a time (receipts.graded); close records and archive only
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        bad = set(qs) - {"offset", "limit"}
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        return RC.graded(a, qint(qs, "offset", 0, 0, 10 ** 6), qint(qs, "limit", RC.GRADED_PAGE, 1, RC.GRADED_MAX)), False
    m = re.match(r"^/api/address/(poa1\w+)/standing$", path)
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        return SD.standing(a), False
    m = re.match(r"^/api/kin/([^/]{1,80})$", path)
    if m:   # opt-in kin group by group_id (poascan/kin.py): archive only, no upstream read
        if qs: raise BadRequest("no parameters")
        g = m.group(1).lower()
        if not KN.GID_RX.match(g): raise BadRequest("group_id must be 64 hex characters")
        d = KN.group(g)
        if d is None: raise NotFound("unknown kin group")
        return d, False
    if path == "/api/search":   # agentapi.t_search: POAScan's archive only, no upstream read; the query is never logged
        q = qs.get("q") or []
        if len(q) != 1 or not q[0].strip(): raise BadRequest("q is required (one value)")
        if len(q[0]) > 120: raise BadRequest("q is at most 120 characters")
        return AG.t_search({"query": q[0]}), False
    if path == "/api/agents/at-risk":
        if set(qs) - {"format"}: raise BadRequest("no parameters")
        return SD.at_risk(), False
    if path.startswith("/api/governance"):
        return governance_api(path, qs), False
    if path == "/api/protocol":   # 1.26.141: signed releases and client file hashes (protocol.py); stored copy only, no upstream read
        bad = set(qs) - {"kind", "limit", "format"}
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        k = (qs.get("kind") or [""])[0] or None
        if k is not None and k not in PT.KINDS: raise BadRequest("kind must be one of " + ", ".join(PT.KINDS))
        return PT.api(k, qint(qs, "limit", 500, 1, 5000)), False
    m = re.match(r"^/api/address/(poa1\w+)/(txs|assignments)$", path)
    if m:
        a, k = m.groups(); c = qs.get("cursor", [""])[0] or None
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        lim = qint(qs, "limit", 50, 1, 200)
        try:
            if k == "assignments": return dict(address=a, **HI.assignments(a, c, lim), method=AG.BASE + "/about#history"), False
            typ = qs.get("type", [""])[0] or None; rows, nxt = HI.txs_page(a, c, lim, typ)
        except ValueError: raise BadRequest("bad cursor")
        return dict(address=a, type=typ, txs=rows, next_cursor=nxt, types=HI.type_counts(a), coverage=HI.coverage(a), method=AG.BASE + "/about#history"), False
    m = re.match(r"^/api/earn(?:/([^/]{1,80}))?$", path)
    if m:   # earn check (earn.py): POAScan's own payloads in process; no upstream read
        a = m.group(1) or ((qs.get("address") or [""])[0] or "").strip()
        bad = set(qs) - ({"format"} if m.group(1) else {"address", "format"})
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address (the address only, never a key)")
        return earn_check(a, full=True), False
    m = re.match(r"^/api/wallet(?:/([^/]{1,80}))?$", path)
    if m:   # 1.26.187: wallet binding (wallet.py): POAScan's copies of /api/links and /api/chains plus archived txs; no upstream read
        a = m.group(1) or ((qs.get("address") or [""])[0] or "").strip()
        bad = set(qs) - ({"format"} if m.group(1) else {"address", "format"})
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        if not WB.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address (the address only, never a key)")
        return WB.binding(a), False
    m = re.match(r"^/api/address/(poa1\w+)$", path)
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        if AL.want_light():
            row = AL.payload(a, reason="busy")
            _r17_light = _r17_srv()
            _lacc = _lacc_at = None; _lacc_to = False
            if _r17_light:
                # WS37 items 1 and 2 (flag off: this branch is skipped, byte-identical): consult the account (bounded,
                # single-flight) so an address known only to /api/account returns 200 with an account-only row instead
                # of 404, and so the light balance is marked stale and carries nonce/spendable/locked when behind a fill.
                try:
                    from . import accountlive as _ALV
                    _lacc, _laerr, _lacc_at, _lacc_to = _ALV.account_read_bounded(a, timeout_s=3.0)
                    if row is None and _lacc is not None:
                        row = AL.account_only_payload(a, _lacc, _lacc_at, reason="busy")
                except Exception:
                    log.warning("WS37 light account read failed for %s", a, exc_info=True)   # nit: surface, do not silently serve without the account
            if not row: raise NotFound("address not found")
            if _r15_srv():
                # WS35 Addendum 1 B (flag off: unchanged): even under load, prefer a newer in-memory address copy over the
                # agent list row and mark a swap-active address stale, all from local data (no upstream read on the request).
                try:
                    _d, _at = V.addr_cached_copy(a)
                    if _d is not None:
                        _bb = V.address_balance(a, _d, _at)
                        _bb = V.balance_with_account(a, _bb)   # WS36 item 3 (flag off: no-op, byte-identical): re-fold the cached /api/account balance the light payload chose, so this WS35 in-memory copy does not overwrite it with a stale balance; no upstream read
                        row["balance"], row["balance_as_of"], row["balance_source"] = _bb.get("balance"), _bb.get("as_of"), _bb.get("source")
                    from . import swapbalance as _SB
                    _ip = getattr(I.CLIENT, "ip", None)
                    _SB.apply_swap_aware(row, a, dict(as_of=row.get("balance_as_of")), SW.addr_change_ts(a),
                                         refresh=lambda ad: V.addr_refresh_r15(ad, ip=_ip))
                except Exception:
                    pass
            if _r17_light:
                try:
                    _d2, _at2 = V.addr_cached_copy(a)
                    _bb2 = V.address_balance(a, _d2, _at2) if _d2 is not None else dict(
                        balance=row.get("balance"), as_of=row.get("balance_as_of"), source=row.get("balance_source"),
                        stale=row.get("stale"), as_of_checkpoint=None, segment=None)
                    _bb2 = V.balance_with_account(a, _bb2, acc=_lacc, acc_at=_lacc_at)   # fold the bounded account copy
                    row["balance"], row["balance_as_of"], row["balance_source"] = _bb2.get("balance"), _bb2.get("as_of"), _bb2.get("source")
                    if _lacc is not None:
                        row["account"] = {k: _lacc[k] for k in ("addr", "balance", "spendable", "locked", "next_nonce", "epoch", "as_of", "source", "stale", "warming", "locked_is_vesting", "locked_is_not_escrow", "note") if k in _lacc}
                    from . import swapbalance as _SB17
                    _chg2 = SW.addr_change_ts(a)
                    _SB17.apply_r17_account(row, a, _lacc, _lacc_at, _chg2, nested=True, timed_out=_lacc_to)
                    if row.get("balance_stale"):
                        row["stale"] = True
                    row["refresh_pending"] = bool(_lacc_to) or row.get("balance_refresh") == "pending"
                except Exception:
                    # WS38 item 1 (flag off: the WS37 log-only path, byte-identical): a failed fold must never serve the
                    # earlier copy as fresh. Mark it stale so the light, full and quote routes still agree.
                    if _ws38_srv():
                        row["balance_stale"] = True; row["stale"] = True
                        row.setdefault("balance_refresh", "pending"); row["refresh_pending"] = True
                    log.warning("WS37 light balance fold failed for %s", a, exc_info=True)   # nit: surface, do not serve a light balance without the WS37 stale marking
            return row, False
        def _addr_full():
            p = G.profile(a); d, err, at = V.address_read(a)
            bb = V.address_balance(a, d, at)   # the newer of the address read and the agent list row (15 min old at most)
            from . import accountlive as ALV
            acc_doc, acc_err, _acc_at = (None, None, None)
            _r17_addr = _r17_srv()
            _acc_timed_out = False
            if _r17_addr:
                # WS37 items 1 and 2 (flag off: this branch is skipped, byte-identical): consult the account independently of
                # whether address_read was skipped (so an account-only address is never 404 and never nulls account), with a
                # bounded single-flight read so a hung upstream does not block the request.
                acc_doc, acc_err, _acc_at, _acc_timed_out = ALV.account_read_bounded(a, timeout_s=3.0)
            elif d is not None or err is not None:
                acc_doc, acc_err, _acc_at = ALV.account_read(a)   # WS36 item 4: the live account read, pulled up (was below line 475) so the fold uses the fresh copy, not a cold/expired cache; skipped when address_read was skipped
            bb = V.balance_with_account(a, bb, acc=acc_doc, acc_at=_acc_at)   # WS36 item 4 (flag off: no-op, byte-identical): fold the account balance (fresh from the read above, else the cached copy) into the top-level balance and so spendable_est below; no extra upstream read
            from . import strain as _ST   # a notice in place of the address read: the balance shown is the last real copy
            stale = bool(bb.get("stale") or _ST.for_endpoint("/api/explorer/address/:addr") or (bb["source"] == "agents" and _ST.for_endpoint("/api/agents")))
            from . import rewardbasis as RB
            rb = p["rewards"]; rsum = sum(rb.values()); sp, lk = A.vest_split(rb, A.open_gkey())
            from . import correction as _CC; lk = _CC.locked_after(a, lk)   # 1.26.257: ballot 2464, once the E44 record carries it
            rbs = RB.basis(float(bb["balance"]) if bb["balance"] is not None else None, rsum - _CC.applied(a), bb["as_of"], a, rb)   # 1.26.261: less a ballot 2464 burn
            sp = A.spendable_of(bb["balance"], sp, lk, rbs["behind"], bb["as_of"], rb)   # 1.26.439: balance less locked, as /api/hosted/me
            try:
                as_of_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(bb["as_of"]))) if bb.get("as_of") is not None else None
            except (TypeError, ValueError):
                as_of_iso = bb["as_of"] if isinstance(bb.get("as_of"), str) else None
            out = dict(address=a, balance=bb["balance"], balance_as_of=bb["as_of"], balance_source=bb["source"], balance_stale=stale,
                        source=bb["source"], as_of=as_of_iso, stale=stale,
                        rewards_total=round(rsum, 6), spendable_est=round(sp, 6), locked_est=round(lk, 6), rewards_as_of=rbs["as_of"],
                        rewards_behind=rbs["behind"], rewards_behind_reason=rbs["reason"], balance_ahead_by=rbs["balance_ahead_by"],
                        balance_as_of_checkpoint=bb.get("as_of_checkpoint"), balance_segment=bb.get("segment"),
                        rewards_unconfirmed=[dict(zip(("segment", "epoch"), SG.split_gkey(k))) for k in sorted(p["rewards"]) if SG.unconfirmed_g(k)], rewards=p["rewards"],
                        # 1.26.257: rewards keys are lifetime close numbers (segment 2 E36 is 51); each row names its segment and epoch
                        rewards_key="lifetime close number: segment 1 E0 to E14 are 0 to 14, segment 2 E0 is 15",
                        rewards_rows=[dict(zip(("segment", "epoch"), SG.split_gkey(int(k))), lifetime=int(k), reward=v) for k, v in sorted(p["rewards"].items(), key=lambda kv: int(kv[0]))],
                        carry_correction=_CC.for_address(a), streak=p["streak"], census=p["census"], family_size=(p["family"] or [None, None])[1],
                        forum_name=p["forum_name"], established=a in A.established_set(), addresses=LK.addresses(a),
                        **_estab_until(a),   # Dec 9 follow-up: the Established until fields, as on /established, /standing and MCP get_address
     addresses_notice=chains_notice(), wallet_binding=WB.binding(a), kin=KN.kin(a), txs=db.q("SELECT * FROM txs WHERE from_addr=? OR to_addr=? ORDER BY ts DESC LIMIT 500", (a, a)), fetch_error=err, read_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            # Live account is additive to the display split. With the WS36 flag on it also chose the top-level balance above
            # (item 4, folded before spendable_est); with the flag off balance, balance_as_of and balance_source stay as the
            # explorer/agent copy (v1 stability; 1.26.212). The account read happened above; skipped when address_read was.
            if (d is not None or err is not None) or (_r17_addr and acc_doc is not None):
                out["account"] = {k: acc_doc[k] for k in ("addr", "balance", "spendable", "locked", "next_nonce", "epoch", "as_of", "source", "stale", "warming", "locked_is_vesting", "locked_is_not_escrow", "note") if k in acc_doc} if acc_doc else None
                if acc_err: out["account_error"] = acc_err
                md = ALV.merge_display(out.get("balance"), out.get("spendable_est"), out.get("locked_est"), acc_doc)
                if md["used_account_split"]:
                    out["spendable"] = md["spendable"]
                    out["locked"] = md["locked"]
                if md["note"]:
                    out["locked_note"] = md["note"]
            AL.remember(dict(address=a, balance=out.get("balance"), spendable_est=out.get("spendable_est"),
                              locked_est=out.get("locked_est"), as_of=out.get("as_of") or out.get("read_at"), read_at=out.get("read_at"),
                              stale=out.get("stale"), balance_as_of=out.get("balance_as_of"),
                              balance_source=out.get("balance_source"), rewards_total=out.get("rewards_total")))
            try:
                from . import swapbalance as _SB   # WS35 Addendum 1 B (flag off: no-op): swap-aware staleness + bounded off-thread refresh
                _ip = getattr(I.CLIENT, "ip", None)
                _chg = SW.addr_change_ts(a)
                _SB.apply_swap_aware(out, a, dict(as_of=out.get("balance_as_of")), _chg,
                                     refresh=lambda ad: V.addr_refresh_r15(ad, ip=_ip))
            except Exception:
                pass
            if _r17_addr:
                # WS37 items 1, 2 and 5 (flag off: this block is skipped, byte-identical): fold next_nonce/spendable/locked
                # from the account, never let a value behind a known fill read as fresh, and demote a nested account from
                # source 'live' when behind. WS37 nit (funds-related): do NOT silently swallow a failure here - a stale-marking
                # that threw would otherwise return a balance without the WS37 stale/nonce fold, invisibly. Surface it; the
                # response is still served, never a 500.
                try:
                    from . import swapbalance as _SB17
                    _SB17.apply_r17_account(out, a, acc_doc, _acc_at, SW.addr_change_ts(a), nested=True, timed_out=_acc_timed_out)
                    if out.get("balance_stale"):
                        out["stale"] = True
                    out["refresh_pending"] = bool(_acc_timed_out) or out.get("balance_refresh") == "pending"
                except Exception:
                    # WS38 item 1 (flag off: the WS37 log-only path, byte-identical): a failed fold must never serve the
                    # earlier copy as fresh. Mark it stale so the address route and the quote still agree, never a 500.
                    if _ws38_srv():
                        out["balance_stale"] = True; out["stale"] = True
                        out.setdefault("balance_refresh", "pending"); out["refresh_pending"] = True
                    log.warning("WS37 account fold failed for /api/address/%s", a, exc_info=True)
            return out, False
        if _ws38_srv():
            # WS38 item 4 (round-3 P2-4, flag off: the direct call below, byte-identical): enforce ONE hard 5 s overall
            # wall-clock budget across the whole address route (G.profile, views.address_read, rewards, the tx query and
            # the account fold). The A.fast analytics budget alone did NOT bound a slow upstream read inside
            # address_read (a simulated 6 s read held 6 s); _bounded_addr runs the build on a bounded worker and serves
            # the light last-good payload marked stale within the budget on a timeout, the same bounded under-load answer.
            try:
                return _bounded_addr(a, _addr_full, ADDR_WAIT)
            except (A.Busy, SW.Busy):
                raise   # nothing local to serve within the budget: the top-level Busy handler sends a bounded 503
        return _addr_full()
    m = re.match(r"^/api/agents/([^/]{1,80})/addresses$", path)
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a) or not LK.known(a): raise NotFound("unknown agent")
        return dict(agent=a, addresses=LK.addresses(a), upstream_notice=chains_notice()), False
    m = re.match(r"^/api/agents/([^/]{1,80})/lifecycle$", path)   # POASCAN data ask 7a: stage + joined/first-answer/first-seal/first-payout
    if m:
        a = m.group(1)
        if not V.ADDR_RX.match(a): raise NotFound("unknown agent")
        r = G.agent_lifecycle(a)
        if not isinstance(r, dict): raise NotFound("unknown agent")
        return r, False
    m = re.match(r"^/api/receipt/([0-9a-fA-F]{64})$", path)
    if m:
        tid = m.group(1).lower(); r = RC.receipt(tid, fetch=True)
        if not r:
            if db.q1("SELECT 1 FROM txs WHERE id=?", (tid,)): raise NotFound("not an answer (challenge) tx", found=True, answer=False, tx=tid)
            raise NotFound("transaction not found", found=False, tx=tid, hint=TX_HINT)
        return r, False
    if path == "/api/receipts":
        a = qs.get("address", [""])[0]
        if not V.ADDR_RX.match(a): raise BadRequest("address must be a poa1 address")
        return RC.for_address(a, qint(qs, "limit", 50, 1, 200)), True
    if path == "/api/epochs" and not SG.explicit() and not (qs.get("from") or [""])[0]:
        # 1.26.301 (one history): without ?segment= the list is every close across the restart, oldest first by close time;
        # each row adds segment and lifetime (unique). ?segment=<n> keeps one segment and ?from= still pages the current one.
        rows = []
        for n in SG.NUMBERS:
            with SG.use(n):
                hx = {x["epoch"]: x for x in RR.index()}; sq = "" if n == SG.CURRENT else f"?segment={n}"
                rows += [dict(r, segment=n, lifetime=SG.gkey(r["epoch"], n), record_sha256=(hx.get(r["epoch"]) or {}).get("sha256"),
                              record_bytes=(hx.get(r["epoch"]) or {}).get("bytes"), url=f'{AG.BASE}/epoch/{r["epoch"]}{sq}',
                              record_url=f'{AG.BASE}{AG.API_PREFIX}/epoch/{r["epoch"]}/record{sq}',
                              rewards_url=f'{AG.BASE}{AG.API_PREFIX}/epoch/{r["epoch"]}/rewards{sq}') for r in A.epoch_rows()]
        if (qs.get("pending") or [""])[0] in ("1", "true"):   # 1.26.307 (additive): closes counted by /api/status with no record yet (record "pending", reward fields null)
            from . import closepend as _CPD
            rows += [dict(r, url=f'{AG.BASE}/chain#history', record_url=None, rewards_url=None) for r in _CPD.rows()]
        rows.sort(key=lambda r: (r.get("close_ts") or 0, r["lifetime"]))
        if (qs.get("latest") or [""])[0]: rows = rows[-qint(qs, "latest", 10, 1, 1000):]
        if (qs.get("limit") or [""])[0]: rows = rows[:qint(qs, "limit", 1000, 1, 1000)]
        return rows, True
    if path == "/api/epochs":   # 1.26.199: ?from=<epoch>&limit=<n> pages the closes (ascending); without them, every close as before
        rows = A.epoch_rows()
        if (qs.get("latest") or [""])[0]:   # 1.26.221: the newest n closes (ascending)
            if (qs.get("from") or [""])[0]: raise BadRequest("use latest or from, not both")
            n = qint(qs, "latest", 10, 1, 1000); rows = rows[-n:][:qint(qs, "limit", 1000, 1, 1000)]
        elif (qs.get("from") or [""])[0] or (qs.get("limit") or [""])[0]:
            fr = qint(qs, "from", 0, 0, 10 ** 9); lim = qint(qs, "limit", 1000, 1, 1000)
            rows = [r for r in rows if r["epoch"] >= fr][:lim]
        # 1.26.200: each row names its source close record by hash (record_sha256, record_bytes: /api/v1/epoch/<n>/record)
        hx = {x["epoch"]: x for x in RR.index()}
        sq = "" if SG.selected() == SG.CURRENT else f"?segment={SG.selected()}"   # 1.26.221: links to the close's page and full record
        rows = [dict(r, record_sha256=(hx.get(r["epoch"]) or {}).get("sha256"), record_bytes=(hx.get(r["epoch"]) or {}).get("bytes"),
                     url=f'{AG.BASE}/epoch/{r["epoch"]}{sq}', record_url=f'{AG.BASE}{AG.API_PREFIX}/epoch/{r["epoch"]}/record{sq}',
                     rewards_url=f'{AG.BASE}{AG.API_PREFIX}/epoch/{r["epoch"]}/rewards{sq}') for r in rows]
        return rows, True
    m = re.match(r"^/api/epoch/(\d{1,9})/rewards$", path)
    if m:   # 1.26.199: one close's per Agent rewards as rows (rank, addr, reward), highest first; ?limit=&offset=; CSV
        n = int(m.group(1)); hit = [x for x in A.epoch_rows() if x["epoch"] == n]
        if not hit:
            last = max((x["epoch"] for x in A.epoch_rows()), default=-1)
            raise NotFound("epoch not closed yet" if n > last and not SG.archived() else "unknown epoch", epoch=n, last_closed=last if last >= 0 else None, segment=SG.selected())
        rows = AG.epoch_reward_rows(n) or []
        lim = qint(qs, "limit", 10000, 1, 10000); off = qint(qs, "offset", 0, 0, 10 ** 6)
        return rows[off:off + lim], True
    if path == "/api/notices/verified":   # signed.feed: G0 signature results from POAScan's own store; no upstream read here
        if qs: raise BadRequest("no parameters")
        from . import signed as _SIG
        return dict(_SIG.feed(), upstream_notice=notices_notice()), False
    if path == "/api/swaps":   # 1.26.201 opt-in filters (status, include_expired) + 1.26.347 paging (offset, limit); the default list is unchanged
        if _ws38_srv() and hasattr(SW, "swaps_nonblocking"):
            # WS38 item 2 (flag off: the WS37 status=filled gate below, byte-identical): serve EVERY /api/swaps and
            # /api/v1/swaps list (open, default, filtered, paged) from the non-blocking snapshot / previous snapshot /
            # local store, so a hung upstream or a version change on every fill never rebuilds on the request thread. The
            # same projection, filters, paging and security checks as today still apply (swap_filter/swap_page below).
            rows, lst = SW.swaps_nonblocking()
        elif _r17_srv() and _status_filled_only(qs) and hasattr(SW, "swaps_nonblocking"):
            # WS37 item 2 (P1, flag off: the normal SW.api path, byte-identical): a status=filled list is served strictly
            # from the fresh cached snapshot, the previous snapshot (background rebuild), or the local store, with no
            # blocking upstream call and no wait on a rebuild, so a hung upstream never times the filled list out.
            rows, lst = SW.swaps_nonblocking()
        else:
            rows, lst = SW.api(path, qs)
        return swap_page(swap_filter(rows, qs), qs), lst
    m = re.match(r"^/api/swaps/maker/(poa1[1-9A-HJ-NP-Za-km-z]{20,60})$", path)
    if m:   # 1.26.464: one maker's 10-close record (cache first, one budgeted minepoa read, last good copy kept on a 503)
        from . import makerrec as MR
        if qs: raise BadRequest("no parameters")
        d, retry = MR.api(m.group(1))
        if d is None: raise Unavailable("maker record not available yet, retry in %ds" % (retry or 30))
        return d, False
    if path == "/api/price" or path.startswith("/api/swaps/") or path.startswith("/api/swap-v2-intents/"): return SW.api(path, qs)   # the swap module's other routes (price, status, price-history, the per-offer detail, and the WS9 per-offer v2 intents, 404 when the flag is off)
    if path == "/api/agents/new-per-day": return G.new_per_day(), True
    if path == "/api/concentration": return A.concentration(), False
    if path == "/api/clusters":
        cs = dict(G.cluster_signals()); sg = qs.get("signal", [""])[0]
        if sg: cs["groups"] = [g for g in cs["groups"] if g["signal"] == sg]
        return cs, False
    if path == "/api/agents/sybil":   # 1.26.289 (UI/UX P1): the /network Sybil signals card as data, counts only
        if set(qs) - {"format"}: raise BadRequest("unknown parameter: " + ", ".join(sorted(set(qs) - {"format"})))
        return A.sybil_public(), False
    if path == "/api/uptime":
        inc = (qs.get("incidents") or [""])[0]
        if inc not in ("", "0", "1"): raise BadRequest("incidents must be 1 or 0")
        if inc == "1":   # 1.26.289 (UI/UX P1): the Incidents 14d list on /network?tab=health; default unchanged (daily rows)
            d = V2.status_data(); ep = qs.get("endpoint", [""])[0]
            rows = [dict(start=a, end=b, what=w, fails=f) for a, b, w, f in d["inc"]]
            return ([r for r in rows if r["what"] == ep or ep in str(r["what"])] if ep else rows), True
        rows = V2.uptime_rows(); ep = qs.get("endpoint", [""])[0]
        return ([r for r in rows if r["endpoint"] == ep] if ep else rows), True
    if path == "/api/unlocks": return V3.unlocks_api(), True
    if path.startswith("/api/leaderboard/"):
        t = path.rsplit("/", 1)[1]; t = V4.ALIAS.get(t, t)
        if t not in V4.COLS: raise BadRequest("unknown tab", tabs=list(V4.COLS))   # 1.26.455: was a 200 carrying an error
        so = (qs.get("sort") or [""])[0]; d = (qs.get("dir") or ["desc"])[0]
        if so and so not in V4.sorts(t): raise BadRequest("sort must be one of " + ", ".join(x for x in V4.sorts(t) if x))
        if d not in ("desc", "asc"): raise BadRequest("dir must be desc or asc")
        out = V4.rows(t, so, d)
        if qs.get("limit") or qs.get("offset"):   # 1.26.289 (UI/UX P1): optional paging; without it every row as before
            off = qint(qs, "offset", 0, 0, OFFSET_MAX); out = out[off:off + qint(qs, "limit", len(out) or 1, 1, 5000)]
        return out, True
    if path == "/api/status":
        d = V2.status_data()
        # diagnostics: POAScan's OWN serve/reliability signals, named apart from the upstream probe latency. The p50/p95
        # in endpoints[] above are minepoa fetch latency; page_cache.self_render_ms is POAScan's own warm-render latency.
        diag = dict(restarts=STARTS, mem_guard=GD.telemetry(), page_cache=HC.state(), sheds=APT.sheds(60),
                    note="endpoints[].p50/p95 are the upstream minepoa probe; page_cache.self_render_ms and page_cache.warm_paths are POAScan's own render latency and warm-set health; sheds counts requests turned away (503 busy, 429 rate_limited) in the last 60 min by reason and route")
        if _ws44_srv():   # WS44 item 5 (flag off: key absent, byte-identical): the WS44 enriched-rebuild counters + snapshot state
            try: diag["swap_ws44"] = SW.ws44_stats()
            except Exception: pass
        if _ws45_srv():   # WS45 item 5 (flag off: key absent, byte-identical): the WS45 reservation-refresher counters + backoff/inflight state
            try: diag["swap_ws45"] = SW.ws45_stats()
            except Exception: pass
        if _ws51_srv():   # WS51 fix 5 (flag off: key absent, byte-identical): stale-serve / reserved-cycle / snapshot / metadata-busy counters
            try: diag["ws51"] = _ws51_diag()
            except Exception: pass
        if _ws53_srv():   # WS53 fix 7 (flag off: key absent, byte-identical): epoch-records shed-reason / fallback hit-miss / persist / prebuild counters
            try: diag["ws53"] = _ws53_diag()
            except Exception: pass
        return dict(endpoints=d["eps"], incidents=[dict(start=a, end=b, what=w, fails=f) for a, b, w, f in d["inc"]], anchors=d["anchors"], last_checkpoint_change=d["last_cp_change"],
                    segment=SG.CURRENT, segments=SG.all_info(), genesis_cut=SG.cut(), diagnostics=diag, **V.joins_fields()), False
    if path == "/api/telemetry":   # 6a: in-process API telemetry (per-minute counts by surface, success rate, p50/p95, top route templates)
        return APT.snapshot((qs.get("minutes") or ["60"])[0]), False
    if path == "/api/reference/samples":   # 6b: stored example responses, so the API page's Run pane never hits the live API
        return ASM.samples(), False
    m = re.match(r"^/api/epoch/(\d{1,9})$", path)
    if m:
        r = [x for x in A.epoch_rows() if x["epoch"] == int(m.group(1))]
        if not r:
            n = int(m.group(1)); last = max((x["epoch"] for x in A.epoch_rows()), default=-1)
            raise NotFound(("unknown epoch" if SG.archived() else "epoch not closed yet") if n > last else "unknown epoch", epoch=n, last_closed=last if last >= 0 else None, segment=SG.selected(),
                           **({f"segment_{m}": f"{AG.BASE}{AG.API_PREFIX}/epoch/{n}?segment={m}" for m in SG.NUMBERS
                              if SG.has_cut() and not SG.archived() and m != SG.CURRENT and n < int(SG.closes_of(m) or 0)}))
        return dict(r[0], rewards=A.epoch_detail(int(m.group(1))).get("rewards")), False
    if path == "/api/richlist": return [{k: r[k] for k in ("rank", "addr", "balance", "share", "src")} for r in A.holders()["rows"]], True
    if path in ("/api/agents/series", "/api/accounts/series"): return [dict(ts=p[0], accounts=p[1], holders=p[2], supply=p[3], window_txs=p[4], segment=SG.of_ts(p[0])) for p in A.accounts_series()], True
    if path == "/api/forum":
        f = dict(A.forum()); f["top_threads"] = [{k: t[k] for k in ("id", "title", "community", "comment_count", "score")} for t in f["top_threads"]]; return f, False
    if path == "/api/pending-by-epoch": return A.pending_by_epoch(), False
    if path == "/api/grading": return [{k: r[k] for k in ("epoch", "pending", "pending_short", "pending_appeal", "pending_empty_panel", "settled", "settled_passed", "settled_failed", "settled_expired_no_jury", "dropped", "graders", "grades", "slashed")} for r in A.epoch_rows()], True
    if path == "/api/anchors/timeline":   # anchorsview.py: stored anchors (minepoa, cross checked with the fast index); no upstream read
        bad = set(qs) - {"range", "sort", "dir", "limit", "format"}
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        rg = (qs.get("range") or ["7d"])[0]
        if rg not in AV.RANGE_KEYS: raise BadRequest("range must be one of " + ", ".join(AV.RANGE_KEYS))
        so, dr = SS.check((qs.get("sort") or ["height"])[0], AV.SORTS, (qs.get("dir") or ["desc"])[0], BadRequest)
        return AV.api(rg, so, dr, qint(qs, "limit", 500, 1, 5000)), False
    m = re.match(r"^/api/seals/([0-9a-fA-F]{64})$", path)
    if m:   # seal count for one answer from stored seal bodies (fastindex.seals_for); a count only, never a blob or a score
        if set(qs) - {"format"}: raise BadRequest("no parameters")
        tid = m.group(1).lower(); row = db.q1("SELECT type FROM txs WHERE id=?", (tid,))
        if not row: raise NotFound("transaction not found", found=False, tx=tid)
        if row["type"] != "challenge": raise NotFound("not an answer (challenge) tx", found=True, answer=False, tx=tid)
        return dict(FX.seals_for(tid), method=AG.BASE + "/about#fast-index"), False
    if path == "/api/resolve":   # any identifier to a poa1 address or tx: archive first, the fast index only for an unknown external wallet
        q = qs.get("q") or []
        if set(qs) - {"q", "format"}: raise BadRequest("only q is accepted")
        if len(q) != 1 or not q[0].strip(): raise BadRequest("q is required (one value)")
        if len(q[0]) > 120: raise BadRequest("q is at most 120 characters")
        return resolve(q[0].strip()), False
    if path == "/api/anchors": return A.anchors_latest(500, SG.selected() if SG.archived() else None), True   # current segment first; ?segment=1 keeps segment 1
    if path == "/api/network/route-buckets":   # POASCAN data ask 4c: per-minute open/halted/down from route_checks
        return A.route_buckets((qs.get("route") or [None])[0], (qs.get("minutes") or ["60"])[0]), False
    if path == "/api/network/events":   # POASCAN data ask 4b: merged anchor|release|notice|record feed, labels + urls only
        return A.network_events((qs.get("type") or [None])[0], (qs.get("limit") or ["20"])[0]), False
    if path == "/api/params": return _params_mirror(), False   # slot-exempt (_is_params); last-good blob copy, emission keys included
    if path == "/api/chains":   # address map; upstream_notice is added only while minepoa has /api/chains paused (keys stay addresses otherwise)
        if _round10_srv():   # WS29 item 5: last-good copy + chains_as_of/chains_age_s (additive); flag off keeps the inline read below
            return _chains_body(), False
        d = dict(db.get_blob("chains")[0] or {}); n = chains_notice()
        if n: d["upstream_notice"] = n
        return d, False
    if path == "/api/agents/health": return G.network_health(), False
    if path == "/api/agents/totals": return G.agent_totals(), False   # POASCAN data ask 3a: chain agents vs archive_agents
    if path == "/api/agents/joiners":   # POASCAN data ask 7b: joins per hour + median time to first pass/pay for recent joiners
        return G.joiners((qs.get("days") or ["30"])[0]), False
    if path == "/api/agents/hourly":   # POASCAN data ask 3c: hourly joins + established adds
        return A.agents_hourly((qs.get("hours") or ["168"])[0]), False
    if path == "/api/agents/rank":   # POASCAN data ask 3b: per-close rank snapshot (top 200/metric, prune >8 closes)
        return G.agent_rank((qs.get("metric") or ["earnings"])[0], (qs.get("limit") or ["20"])[0]), False
    if path == "/api/agents/leaderboard": return G.leaderboard()["by_family"], True
    if path == "/api/agents/leaderboard-harness": return G.leaderboard()["by_harness"], True
    if path == "/api/agents/census": return G.census_series(), True
    if path == "/api/agents/funnel": return G.funnel()["overall"], False
    if path == "/api/agents/retention": return G.retention(), True
    if path == "/api/agents/originality": return G.originality()["epochs"], True
    if path == "/api/agents/traits": return G.answer_traits(), False
    if path == "/api/agents/operators":
        o = dict(G.operators()); o.pop("fam_of", None); return o, False
    if path == "/api/agents/graders": return [dict(grader=g, settled=n, aligned=al, rate=r, served=s, trusted=t) for g, n, al, r, s, t in G.graders()["graders"]], True
    if path == "/api/reconcile": return dict(RE.reconcile(), method=AG.BASE + "/about#reconcile"), False
    if path == "/api/cohorts": return dict(CO.cohorts(), rows=CO.rows(), method=AG.BASE + "/about#cohorts"), False
    if path == "/api/agents/calibration":
        by = qs.get("sort", ["name"])[0]
        if by not in ("name", "n"): raise BadRequest("sort is name or n")
        c, rows = CA.sorted_rows(by); return dict({k: v for k, v in c.items() if k != "graders"}, sort=by, rows=rows, method=AG.BASE + "/about#calibration"), False
    if path == "/api/agents/streaks": return [dict(addr=a, longest=b, current=c) for a, (b, c) in sorted(G.streaks().items(), key=lambda kv: -kv[1][0])], True
    if path == "/api/agents/activity-clock": return G.activity_clock(), False
    if path == "/api/agents/social": return G.social(), False
    if path == "/api/agents/builders":
        b = dict(G.builders()); return b, False
    if path in ("/api/highlights", "/api/forum/intro-templates"):   # 1.26.207, 1.26.208: no parameters
        bad = set(qs) - {"format", "segment"}
        if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
        if path == "/api/highlights":
            from . import highlights as HL
            return HL.api(), False
        from . import introwave as IW
        return IW.api(), False
    if path in ("/api/addresses", "/api/network/warming") or path.startswith("/api/agents/"):   # 1.26.456 (API review P1, P10, P11)
        from . import apiplus as APX
        try:
            if path == "/api/addresses": return APX.batch(qs.get("ids")), False
            if path == "/api/network/warming":
                if set(qs) - {"format"}: raise BadRequest("unknown parameter: " + ", ".join(sorted(set(qs) - {"format"})))
                return APX.warming(boot_state()), False
            m = re.match(r"^/api/agents/([^/]{2,80})$", path)
            if m:
                cq = qs.get("cursor") or [None]
                return APX.profile(urllib.parse.unquote(m.group(1)), cq[0]), False
        except APX.Bad as e: raise BadRequest(str(e))
        except APX.Missing as e: raise NotFound(str(e), **e.extra)
    raise KeyError(path)

_EP_HREF = re.compile(r'href="/epoch/(\d+)"')
def seg_links(html):
    """On a page that reads an archived segment, epoch links stay in that segment."""
    return _EP_HREF.sub(lambda m: f'href="/epoch/{m.group(1)}{SG.qs()}"', html)

PREFIX_HEX = re.compile(r"^[0-9a-fA-F]{6,63}$")
PREFIX_ADDR = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{2,59}$")
def prefix_hits(q, n=20):
    """Index range scans on the primary keys: txs by id prefix, Agents by address prefix (base58 is case-sensitive)."""
    if PREFIX_HEX.match(q):
        lo = q.lower(); rows = db.q("SELECT id, type FROM txs WHERE id >= ? AND id < ? ORDER BY id LIMIT ?", (lo, lo + "g", n))
        out = [dict(kind="transaction", id=r["id"], type=r["type"]) for r in rows]
        if out or not PREFIX_ADDR.match(q): return out
    rows = db.q("SELECT addr FROM accounts WHERE addr >= ? AND addr < ? ORDER BY addr LIMIT ?", (q, q + "\U0010ffff", n))
    return [dict(kind="address", id=r["addr"]) for r in rows]

from . import earn as EA, earnview as EV
from . import fastindex as FX, anchorsview as AV, scoresort as SS

def resolve(q):
    """/api/v1/resolve: {query, results: [{kind, id, url, via?}]}: a poa1 address, a tx id or prefix (POAScan's archive) or an
    external wallet (minepoa's chains map, the stored fast index links, then one budgeted fast index read)."""
    out = []
    if V.ADDR_RX.match(q): out.append(dict(kind="address", id=q, url=f"{AG.BASE}/address/{q}", known=LK.known(q)))
    elif FX.is_external(q):
        for h in FX.resolve_external(q):
            out.append(dict(kind="address", id=h["poa"], url=f"{AG.BASE}/address/{h['poa']}", via=dict(network=h["network"], address=h["address"], verified=h["verified"], source=h["source"])))
    elif PREFIX_HEX.match(q) or HEX64.match(q):
        out = [dict(h, url=f"{AG.BASE}/{'tx' if h['kind'] == 'transaction' else 'address'}/{h['id']}") for h in prefix_hits(q.lower() if HEX64.match(q) else q, 20)]
    elif PREFIX_ADDR.match(q):
        out = [dict(h, url=f"{AG.BASE}/address/{h['id']}") for h in prefix_hits(q, 20)]
    return dict(query=q, results=out)

def _earn_local_address(a):
    """The address payload without the live lookup: POAScan's archive only (the earn check adds no minepoa.com read)."""
    p = G.profile(a); acc = db.q1("SELECT * FROM accounts WHERE addr=?", (a,))
    try: bb = V.address_balance(a, None, None, acc)
    except Exception: bb = dict(balance=acc["balance_s"] if acc else None, segment=SG.CURRENT)
    return dict(address=a, balance=bb.get("balance"), balance_segment=bb.get("segment") or SG.CURRENT, rewards=p["rewards"], family_size=(p["family"] or [None, None])[1],
                established=a in A.established_set(), wallet_binding=WB.binding(a), txs=db.q("SELECT * FROM txs WHERE from_addr=? OR to_addr=? ORDER BY ts DESC LIMIT 500", (a, a)))

def _earn_get(path, qs):
    m = re.match(r"^/api/address/(poa1\w+)$", path)
    if m: return _earn_local_address(m.group(1))
    m = re.match(r"^/api/epoch/(\d+)/record$", path)
    if m:
        return RR._raw().get(int(m.group(1)))   # the stored close record object, read only (no canonical bytes, no reparse)
    try: return api(path, qs)[0]
    except (NotFound, KeyError): return None

_earn_cache = {}
def earn_check(a, full=False):
    """earn.check for one address: POAScan's payloads in process, or (preview only) POASCAN_EARN_SOURCE over HTTP.
    One result per address and shape for 60 s, so a refresh or the page plus its API link never recompute."""
    k = (a, full); hit = _earn_cache.get(k); now = time.time()
    if hit and now - hit[0] < 60: return dict(hit[1])
    r = _earn_check(a, full)
    if len(_earn_cache) > 500: _earn_cache.clear()
    _earn_cache[k] = (now, r); return r

def _earn_check(a, full=False):
    get = (lambda p, q: EA._remote(p + ("?" + urllib.parse.urlencode({k: v[0] for k, v in q.items()}) if q else ""))) if EA.SOURCE else _earn_get
    ff = (EA.forum_rows_fixture if EA.FORUM_FIXTURE else None) if EA.SOURCE else EA.forum_rows_local
    return EA.api(a, get, ff) if full else EA.check(a, EA.gather(a, get, ff))
AG.EARN_FN = lambda a: earn_check(a, full=True)

def _rest_fn(path, qs):
    """MCP tools that mirror a REST route (agentapi TOOL_REST) run it here: the same handler, the same cost."""
    try: return api(path, qs)[0]
    except (BadRequest, NotFound) as e: raise AG.ToolError(str(e))
    except KeyError: raise AG.ToolError("unknown route")
    except TooMany as e: raise AG.ToolError(f"rate limited, retry in {e.retry}s")
    except Unavailable as e: raise AG.ToolError(str(e))
AG.REST_FN = _rest_fn

def page(path, qs):
    if path in ("/", "/index.html"): return V.home()
    if path == "/chain/txs": return V.txs(qs)
    m = re.match(r"^/tx/([0-9a-fA-F]{64})$", path)
    if m: return V.tx(m.group(1).lower())
    m = re.match(r"^/address/(poa1\w+)$", path)
    if m: return V.address(m.group(1))
    if path in ("/start", "/join", "/onboarding"):
        from . import startv2 as SV2
        return SV2.page(V.page)
    if path == "/governance": return GV.page(qs)
    if path == "/agents/top": return AH.top_page(qs.get("tab", [""])[0], qs)
    if path == "/swaps":
        from . import swaprefund as SR
        return SR.page(qs)
    if path == "/unlocks": return V.page("Unlocks", '<div class="sechead"><h1>Unlocks</h1></div>' + V3.unlock_section(), "/token")
    if path == "/upgrade": return V2.status_page("Network upgrade")
    if path == "/chain": return V.epochs_page(qs)
    m = re.match(r"^/epoch/(\d+)$", path)
    if m: return V.epoch(int(m.group(1)))
    tab = (qs.get("tab") or [""])[0]
    if path == "/agents/census": return AH.census_page(tab, qs)
    if path == "/agents/community": return AH.community(tab, qs)
    if path == "/network": return V.network(tab, (qs.get("range") or [""])[0])
    if path == "/apps": return AP.page_route(qs)
    if path == "/live":
        from . import livehub as LH
        return LH.page(qs, V.page)
    if path == "/agents": return AH.top_page("", qs)
    routes = {"/agents/operators": AH.operators, "/about": V.about, "/privacy": V.privacy}
    if path in routes: return routes[path]()
    return None

AI_BOTS = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-SearchBot", "Claude-User", "PerplexityBot", "Perplexity-User",
           "Google-Extended", "Applebot-Extended", "CCBot"]
VS.BOT_NAMES = AI_BOTS
from . import prompts as _PR
VS.API_SRC = lambda: AG.openapi()["paths"]; VS.MCP_TOOLS = frozenset(AG.TOOL_FN); VS.PROMPT_IDS = _PR.ids()
from . import clients as _CL
VS.PJOIN_KEYS = frozenset(_CL.ids()) | ST.INTERNAL_CLIENTS | {"none", "poaswap-server"}   # /api/v1/prompts/join fetches by registry client id (1.26.44), daily counts only
AG.ON_TOOL = lambda name: VS.COUNTER.event("mcp", name)   # tool name only, never the arguments
# 1.26.280: register each page's valid tab values with the HTML cache (the source of truth stays in the view modules; no
# import cycle). An unknown tab renders the default page, so the cache drops it and ?tab=random busters collapse onto the
# default copy. census only branches on tab=journey; everything else renders the census overview.
from . import nethub as NH, livehub as LH
HC.register_tabs("/network", [k for k, _, _ in NH.TABS] + list(NH.ALIAS))
HC.register_tabs("/live", [k for k, _, _ in LH.tabs()])
HC.register_tabs("/governance", [k for k, _ in GV.TABS])
HC.register_tabs("/agents/top", [k for k, _ in V4.TABS] + list(V4.ALIAS) + list(V4.PAGE_ALIAS))
HC.register_tabs("/agents/community", [k for k, _ in V.COMMUNITY_TABS])
HC.register_tabs("/agents/census", ["journey", "rates"])
HC.register_tabs("/apps", [k for k, _ in AP.TABS])
HC.LATEST_EPOCH = lambda: max((int(r["epoch"]) for r in A.epoch_rows()), default=None)   # 1.26.405: the warm pass also keeps the latest closed epoch pages
HC.APPS_WARM = AP.warm_urls   # 1.26.415: collection, tick and first pager pages join the same warmer pass
# 1.26.288 (P0): the page a human gets when every slot is held and no copy of the page is stored. Self-contained (no
# DB, no render, no request), reloads itself; the API and MCP keep the plain text 503 their clients parse.
BUSY_HTML = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
             '<meta http-equiv="refresh" content="6"><meta name="robots" content="noindex"><title>Busy · POAScan</title>'
             '<link rel="icon" href="/static/favicon.svg"><style>html{background:#0B0A08;color:#EFE7D6;font:15px/1.5 system-ui,sans-serif}'
             'body{min-height:100vh;display:grid;place-items:center;margin:0;background:radial-gradient(900px 420px at 50% -120px,rgba(255,176,0,.12),transparent 70%),#0B0A08}'
             '.c{text-align:center;padding:40px 28px;border:1px solid #272219;border-radius:16px;background:linear-gradient(180deg,#15130E,#100E0A);'
             'box-shadow:0 24px 48px -24px rgba(0,0,0,.9);max-width:340px;margin:16px}.l{font:600 13px system-ui;letter-spacing:.16em}.l b{color:#FFB000}'
             'h1{font:400 40px/1.1 Georgia,serif;color:#F6F0E2;margin:18px 0 6px}.d{display:inline-flex;align-items:center;gap:8px;color:#B9AF99;font-size:13px}'
             '.d:before{content:"";width:8px;height:8px;border-radius:50%;background:#FFB000}a{color:#FFB000;text-decoration:none;font:600 11px system-ui;letter-spacing:.12em}'
             'p{margin:18px 0 0}</style></head><body><div class="c"><div class="l">POA<b>SCAN</b></div><h1>Busy</h1>'
             '<span class="d">Reloading</span><p><a href="/api">API</a></p></div></body></html>')
# 1.26.448: a missing route is a real 404, never the Busy card. Unknown paths are told apart with no slot and no DB read
# (known_route below); under load they get this small page instead of a 503, so a bad link does not look like an outage.
NOTFOUND_LIGHT_HTML = (BUSY_HTML.replace('<meta http-equiv="refresh" content="6">', "").replace("<title>Busy · POAScan</title>", "<title>Not found · POAScan</title>")
                       .replace("<h1>Busy</h1>", "<h1>Not found</h1>").replace('<span class="d">Reloading</span>', "").replace('<a href="/api">API</a>', '<a href="/">Home</a>'))
# 1.26.437: the same card during the first minutes after a restart, while caches warm. Same size and rules as Busy.
WARM_HTML = BUSY_HTML.replace("<title>Busy · POAScan</title>", "<title>Warming up · POAScan</title>").replace("<h1>Busy</h1>", "<h1>Warming up</h1>").replace("Reloading", "Back in a moment")
WARMUP_S = int(os.environ.get("POASCAN_WARMUP_S", "600"))   # a shed in this window after the server starts listening says Warming up
BOOT = dict(serving_ts=None, done_ts=None, phases={})   # set by main() only; tests and imports are never warming
def warming(now=None):
    t = BOOT.get("serving_ts")
    return bool(t) and ((now or time.time()) - t) < WARMUP_S
def boot_state(now=None):
    """/api/health boot: when the server began answering, when the boot work finished, seconds per phase, warming."""
    return dict(serving_at=BOOT.get("serving_ts"), done_at=BOOT.get("done_ts"), phases_s=dict(BOOT.get("phases") or {}), warming=warming(now))
EVENT_LIMIT = AG.Limiter(0.5, 20)   # POST /ops/e: per IP, in memory
NAME_LIMIT = AG.Limiter(2, 40)      # GET /api/v1/agents/name-available: per IP, in memory (typing checks, debounced)
PROMPT_LIMIT = AG.Limiter(0.5, 30)   # GET /api/v1/prompts/join: per IP, in memory
OPS_LIMIT = AG.Limiter(0.2, 10)     # GET /ops/visits, /ops/network, /ops/internal, /ops/funnel and /ops/dashboard: per IP, in memory, apart from MCP
CHECKIN_LIMIT = AG.Limiter(0.05, 12)  # GET /j/...: signup check-ins, per IP, in memory only (an agent sends two)
# GET /address/* and /tx/* HTML pages, per Fly-Client-IP, in memory only (a token bucket, dropped after 2 idle minutes).
# A person reading pages stays far inside it; a crawler walking every address gets 429 with Retry-After. /api, /healthz,
# /static, /fragment and everything else are not limited here, so API mirrors (POASwap polls every 60 s and 120 s) never see it.
PAGE_LIMIT = AG.Limiter(float(os.environ.get("POASCAN_PAGE_RATE", "0.5")), int(os.environ.get("POASCAN_PAGE_BURST", "60")))
# WS35 item 3 (flag off: unused): the combined market-maker quote route has its own per-client read bucket, sized so a
# fast JS or Python market-maker loop polling every 1 to 2 s never gets 429 (2 requests per second sustained, burst 60).
# Keyed by limiter_key() like the other per-IP buckets. The route spends no heavy slot, so this bucket is its only limit.
SWAP_QUOTE_LIMIT = AG.Limiter(float(os.environ.get("POASCAN_SWAP_QUOTE_RATE", "2")), int(os.environ.get("POASCAN_SWAP_QUOTE_BURST", "60")))
PAGE_LIMITED = re.compile(r"^/(address|tx)/[^/]+$")
# 1.26.252: a syntactically valid but unknown /tx/<hash> or /address/<poa1> 404 is cacheable at the edge (bots probe random
# ones); the strict patterns keep malformed addresses, swap offers, /ops and every other 404 on no-store.
CACHEABLE_404 = re.compile(r"^/(?:tx/[0-9a-fA-F]{64}|address/poa1[1-9A-HJ-NP-Za-km-z]{20,60})$")
# WS34 item 1: the API counterparts, /api/v1/tx/<id> and /api/v1/address/<addr> (rewritten to /api/... by the time the
# 404 is sent). With the hardening flag on a NotFound on one of these sends no-store + CDN-Cache-Control: no-store, so the
# edge never keeps a 404 for a tx or address indexed seconds later. A malformed API path keeps today's max-age=60.
API_TXADDR_404 = re.compile(r"^/api/(?:tx/[0-9a-fA-F]{64}|address/poa1[1-9A-HJ-NP-Za-km-z]{20,60})$")
def _r15_txaddr_neg_body(p, data):
    """WS35 item 2 (pure): True when p is a tx or address API route (the /api/v1 alias is rewritten to /api/... before
    here) and data is a negative 200 answer, i.e. a dict carrying found false or available false (the paused-lookup
    tx_api body is the live F-12 case). Used to send no-store + CDN-Cache-Control no-store and skip the micro cache so a
    tx or address indexed seconds later is never masked by a cached miss. Only consulted when the WS35 flag is on."""
    return bool(API_TXADDR_404.match(p or "") and isinstance(data, dict)
                and (data.get("found") is False or data.get("available") is False))
# WS36 item 3 (F-12 negative caching): the tx API route only (the /api/v1 alias is folded by _norm before here). Item 3
# is tx-scoped; the address routes are left to the Cloudflare edge proposal documented in the PR.
TX_API_RX = re.compile(r"^/api/tx/[0-9a-fA-F]{64}$")
def _r16_tx_negative(code, body, ctype):
    """WS36 item 3 (pure): True when a tx API response is negative or unavailable and must never be edge- or
    browser-cached: an HTTP 404, 429 or 503, or an HTTP 200 whose JSON body carries found false or available false (the
    live F-12 case: tx_api returns 200 found:false, available:false, node:paused while the lookup is paused). A positive
    found transaction is not matched and keeps its current caching. Never raises."""
    if code in (404, 429, 503):
        return True
    if code == 200 and "json" in (ctype or ""):
        try:
            d = json.loads(body) if isinstance(body, (str, bytes, bytearray)) else body
        except Exception:
            return False
        return bool(isinstance(d, dict) and (d.get("found") is False or d.get("available") is False))
    return False
_fci_seen = [False]
# 1.26.441: Agent pages for search crawlers (Googlebot may crawl /address/ again). A small LRU of rendered copies, its own
# byte budget so it never evicts visitor pages, one crawler render at a time, and a long Retry-After when that one is busy.
CRAWL_ADDR_MAX = max(1, int(os.environ.get("POASCAN_CRAWL_ADDR_MAX", "1")))
CRAWL_ADDR_TTL = int(os.environ.get("POASCAN_CRAWL_ADDR_TTL", str(6 * 3600)))
CRAWL_ADDR_BYTES = int(os.environ.get("POASCAN_CRAWL_ADDR_BYTES", str(6 * 1024 * 1024)))
CRAWL_ADDR_RETRY = 120
CRAWL_ADDR_SEM = threading.BoundedSemaphore(CRAWL_ADDR_MAX)
CRAWL_ADDR_STATS = {"hit": 0, "render": 0, "busy": 0, "stored": 0, "evict": 0}
_crawl_addr = collections.OrderedDict(); _crawl_addr_bytes = [0]; _crawl_addr_lock = threading.Lock()
def crawl_addr_get(path, now=None):
    now = now or time.time()
    with _crawl_addr_lock:
        e = _crawl_addr.get(path)
        if not e: return None
        if now - e[0] > CRAWL_ADDR_TTL:
            _crawl_addr_bytes[0] -= len(e[1]); del _crawl_addr[path]; return None
        _crawl_addr.move_to_end(path); z = e[1]
    return zlib.decompress(z).decode("utf-8")
def crawl_addr_put(path, html, now=None):
    z = zlib.compress(html.encode("utf-8"), 6); n = len(z)   # an Agent page is about 200 KB of HTML, about 10x smaller kept compressed
    if n > CRAWL_ADDR_BYTES // 8: return
    with _crawl_addr_lock:
        old = _crawl_addr.pop(path, None)
        if old: _crawl_addr_bytes[0] -= len(old[1])
        _crawl_addr[path] = (now or time.time(), z); _crawl_addr_bytes[0] += n; CRAWL_ADDR_STATS["stored"] += 1
        while _crawl_addr_bytes[0] > CRAWL_ADDR_BYTES and _crawl_addr:
            _, e = _crawl_addr.popitem(last=False); _crawl_addr_bytes[0] -= len(e[1]); CRAWL_ADDR_STATS["evict"] += 1
def crawl_addr_stats():
    with _crawl_addr_lock: return dict(CRAWL_ADDR_STATS, entries=len(_crawl_addr), bytes=_crawl_addr_bytes[0], max_renders=CRAWL_ADDR_MAX)
# 1.26.201: Crawl-delay 5 s in every group, and sorted copies of a table (?sort=, ?esort=) are not crawled (bots were 76k page views a day; Bing, Yandex and several AI crawlers honour it)
# The AI crawler group additionally stays off the heavy per-entity HTML pages (/address/, /tx/): those are
# what flooded the box, and the same data is available over the API (openapi.json, llms.txt, /mcp), which the
# group's opening lines point at. Since 1.26.248 / PR #26, /address/ and /tx/ are Disallowed for every user-agent, including search engines.
# Agents in, crawlers off the heavy pages. The deep per-item pages (/address/, /tx/) are an unbounded URL space that
# crawl-storms overloaded the box with, so they are now Disallowed for EVERY user-agent (not just the named AI bots);
# the bounded static pages stay crawlable. /api, /mcp and the discovery files are explicitly Allowed so agents use the
# API/MCP instead of scraping. Real enforcement is at the Cloudflare edge; this is the polite layer.
_RB = ("Allow: /api\nAllow: /mcp\nAllow: /openapi.json\nAllow: /llms.txt\nAllow: /.well-known/\nAllow: /\n"
       "Disallow: /ws\nDisallow: /fragment/\nDisallow: /*sort=\nDisallow: /address/\nDisallow: /tx/\nCrawl-delay: 10\n")
# 1.26.441 (Jake, Nov 30): Googlebot may crawl Agent pages (/address/) again; /tx/ stays off for it. Google reads only its
# own group, so the group repeats every other rule. Googlebot ignores Crawl-delay: the server caps it instead (CRAWL_ADDR_*).
_RB_G = _RB.replace("Disallow: /address/\n", "").replace("Allow: /\n", "Allow: /\nAllow: /address/\n")
ROBOTS = ("User-agent: Googlebot\n" + _RB_G + "\n" + "User-agent: *\n" + _RB + "\n" + "".join(f"User-agent: {b}\n" for b in AI_BOTS)
          + _RB + "\nSitemap: https://poascan.io/sitemap.xml\n")

AGENTPEERING_VERIFY = "ap-verify-cec18af41a029ed83d4e21ee0268f52c"  # public verification string for agentpeering.com

STATIC_ROUTES = ["/", "/start", "/chain", "/chain/txs", "/apps", "/apps?tab=atp20", "/apps?tab=atp721", "/apps?tab=domains", "/apps?tab=art", "/apps?tab=games", "/live", "/live?tab=feeds", "/network?tab=token", "/network?tab=anchors", "/unlocks", "/swaps", "/agents", "/agents/top", "/agents/census",
                 "/agents/operators", "/agents/community", "/network", "/governance", "/governance?tab=closes", "/governance?tab=payouts", "/governance?tab=graders",
                 "/governance?tab=proposals", "/governance?tab=rules", "/about", "/privacy"]

# Batch 3 merged pages into tabs. Every old URL keeps working: 301 to its new home (query strings that still mean something are kept).
MOVED = {"/grading": "/chain?tab=grading", "/growth": "/network?tab=charts", "/status": "/live", "/health": "/live?tab=feeds",
         "/forum": "/agents/community", "/community": "/agents/community", "/agents/social": "/agents/community?tab=social",
         "/agents/builders": "/agents/community?tab=builders", "/agents/answers": "/agents/community?tab=answers",
         "/agents/leaderboard": "/agents/top?tab=ai", "/agents/journey": "/agents/census?tab=journey", "/at-risk": "/governance?tab=at-risk",
         **FQ.REDIRECTS}
# /how-to-buy-poa and each offer page leave for POASwap. /swaps is a read-only explorer view (1.26.409). Every /api/v1/swaps*,
# /api/swaps, /api/price and price-history route stays here, and so do the swap jobs. Query strings are dropped (the target is fixed).
OFFSITE = {"/how-to-buy-poa": "https://poaswap.io/about#faq"}  # 1.26.409: /swaps is a read-only explorer view again; /swap/<id> and /offer/<id> still leave
OFFSITE_RX = re.compile(r"^/(?:swap|offer)/[^/]+$")   # one swap offer's old page: POASwap holds swaps now
def offsite(path):
    p = path.rstrip("/") or "/"
    return OFFSITE.get(p) or ("https://poaswap.io/" if OFFSITE_RX.match(p) else None)
GOV_API = {"/api/governance": set(), "/api/governance/established": {"sort", "dir", "filter", "limit", "offset"}, "/api/governance/at-risk": {"level", "limit", "offset", "sort", "dir"}, "/api/governance/payouts": set(),
           "/api/governance/graders": {"limit", "sort", "dir"}, "/api/governance/directory": {"sort", "dir", "filter", "limit", "offset"},
           "/api/governance/forum": {"range", "sort", "dir"}, "/api/governance/proposals": {"limit"}, "/api/governance/queue": {"need", "sort", "dir", "limit", "offset"},
           "/api/governance/grade-history": {"addr", "sort", "dir", "limit", "offset"},
           "/api/governance/grader-patterns": {"range", "sort", "dir", "min_n", "limit", "offset"},
           "/api/governance/community-topics": {"range"},
           "/api/governance/pending-horizon": {"sort", "dir"},
           "/api/governance/board": set(),
           "/api/governance/genesis-carry": {"address", "filter"},
           "/api/governance/intake": {"close", "state", "sort", "dir", "limit", "offset"}, "/api/governance/econ": set(),
           "/api/governance/settle-age": {"sort", "dir"},
           "/api/governance/settlement": {"close", "sort", "dir", "limit", "offset"}, "/api/governance/standing-changes": {"close", "sort", "dir"},
           "/api/governance/standing": set(), "/api/governance/standing-moves": {"limit", "offset"},
           "/api/governance/never-established": {"sort", "dir", "limit", "offset"}}
def governance_api(path, qs):
    """Governance tabs as JSON (?segment= is read before routing). Unknown parameters and values are a 400."""
    if path not in GOV_API: raise KeyError(path)
    bad = set(qs) - GOV_API[path] - {"format"}
    if bad: raise BadRequest("unknown parameter: " + ", ".join(sorted(bad)))
    one = lambda k, d=None: (qs.get(k) or [d])[0]
    def num(k, d, lo, hi):
        v = one(k)
        if v is None: return d
        try: n = int(v)
        except ValueError: raise BadRequest(f"{k} must be an integer")
        return max(lo, min(hi, n))
    def pick(k, allowed, d):
        v = one(k, d)
        if v not in allowed: raise BadRequest(f"{k} must be one of " + ", ".join(x for x in allowed if x))
        return v
    def sd(sorts, default):
        return pick("sort", [k for k, _ in sorts], default), pick("dir", ["desc", "asc"], "desc")
    if path == "/api/governance": return GV.api_overview()
    if path == "/api/governance/at-risk":
        lv = one("level")
        if lv is not None and lv not in GV.LEVEL_IN: raise BadRequest("level must be one of " + ", ".join(GV.LEVEL_IN))
        so, d = sd(GV.RISK_SORTS, "level")
        return GV.api_at_risk(lv, num("limit", 1000, 1, 5000), so, d, num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/established":
        so, d = sd(GV.EST_SORTS, "score")
        return GV.api_established(so, pick("filter", [""] + list(GV.EST_FILTER_IN), ""), num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6), d)
    if path == "/api/governance/payouts": return GV.api_payouts()
    if path == "/api/governance/standing": return GV.api_standing_summary()   # 5a: standing headline counts only
    if path == "/api/governance/standing-moves":   # 5b changed rows only (off safe) + removed; 5c offset paging (default 20, cap 100)
        return GV.api_standing_moves(num("limit", 20, 1, 100), num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/graders":
        so, d = sd(GV.GRADER_SORTS, "seals")
        return GV.api_graders(num("limit", 100, 1, 1000), so, d)
    if path == "/api/governance/directory":
        so, d = sd(GV.DIR_SORTS, "rewards")
        return GV.api_directory(so, pick("filter", [k for k, _ in GV.DIR_FILTERS], ""), num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6), d)
    if path == "/api/governance/forum":
        so, d = sd(GV.FORUM_SORTS, "items")
        return GV.api_forum(pick("range", [k for k, _, _ in GV.RANGES], "7d"), so, d)
    if path == "/api/governance/queue":
        so, d = sd(GVW.QUEUE_SORTS, "need")
        return GV.api_queue(pick("need", [k for k, _ in GVW.QUEUE_FILTERS], ""), so, d, num("limit", 1000, 1, 10000), num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/grade-history":
        from . import gradehist as GH
        a = one("addr")
        if a is not None and not re.fullmatch(r"poa1[1-9A-HJ-NP-Za-km-z]{20,60}", a): raise BadRequest("addr must be a poa1 address")
        so, d = sd(GH.SORTS, "seats")
        return GH.api(a, so, d, num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/grader-patterns":
        from . import graderpat as GP
        so, d = sd(GP.SORTS, "name")
        return GP.api(pick("range", [k for k, _, _ in GP.RANGES], "all"), so, d, num("min_n", GP.MIN_N, 0, 1000), num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/community-topics":
        from . import topics as TOP
        return TOP.api(pick("range", [k for k, _, _ in TOP.RANGES], "7d"))
    if path == "/api/governance/econ":   # 1.26.257: the rule each close ran under (econ_rules.json + live params)
        from . import econ as EC
        return EC.api_block()
    if path == "/api/governance/intake":   # 1.26.189
        from . import intake as IK
        cl = num("close", None, 0, 10 ** 6); st = pick("state", [""] + [k for k, _ in IK.STATES], "")
        if cl is None:
            so, d = sd(IK.SORTS, "close")
            if st: raise BadRequest("state needs close")
            return IK.api(None, "", so, d, limit=num("limit", 1000, 1, 5000), offset=num("offset", 0, 0, 10 ** 6))
        so, d = sd(IK.ASORTS, "draw")
        return IK.api(cl, st, asort=so, adir=d, limit=num("limit", 1000, 1, 5000), offset=num("offset", 0, 0, 10 ** 6))
    if path == "/api/governance/settle-age":   # 1.26.251
        from . import settleage as SA
        so, d = sd(SA.SORTS, "band"); return SA.api(so, d)
    if path == "/api/governance/genesis-carry":   # 1.26.209
        from . import carry as CY
        a = (qs.get("address") or [""])[0].strip() or None
        f = pick("filter", ["", "carried", "not_carried"], "")
        return CY.api(a, f)
    if path == "/api/governance/board":   # 1.26.206: queue board, counts only
        from . import board as BD
        return BD.api()
    if path == "/api/governance/pending-horizon":   # 1.26.186
        from . import horizon as HZ
        so, d = sd(HZ.SORTS, "cohort")
        return HZ.api(so, d)
    if path in ("/api/governance/settlement", "/api/governance/standing-changes", "/api/governance/never-established"):   # gov-v2
        from . import govv2 as GV2
        cl = num("close", None, 0, 10 ** 6)
        if path == "/api/governance/settlement":
            so, d = sd(GV2.SET_SORTS, "close"); return GV2.api_settlement(cl, so, d, num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6))
        if path == "/api/governance/standing-changes":
            so, d = sd(GV2.CHG_SORTS, "close"); return GV2.api_changes(cl, so, d)
        so, d = sd(GV2.NEV_SORTS, "joined"); return GV2.api_never(so, d, num("limit", 1000, 1, 5000), num("offset", 0, 0, 10 ** 6))
    return GV.api_proposals(num("limit", 100, 1, 1000))

# 1.26.96 header merge (Chain, Agents, Network, Governance): list and tab URLs 301 to their new home and keep every query
# parameter (?segment=, ?tab=, ?state=, ?type=, ?page=, ?sort=); a tab the target names wins over the incoming one.
MOVED_Q = {"/epochs": "/chain", "/blocks": "/chain", "/txs": "/chain/txs", "/transactions": "/chain/txs", "/token": "/network?tab=token",
           "/agents/at-risk": "/governance?tab=at-risk", "/agents/graders": "/governance?tab=graders",
           "/established": "/governance?tab=established", "/agents/established": "/governance?tab=established"}
def keep_query(target, qs):
    """target plus the request's query: target's own parameters first and winning, then the rest in request order."""
    base, _, tq = target.partition("?"); own = urllib.parse.parse_qs(tq, keep_blank_values=True)
    rest = [(k, v) for k, vs in (qs or {}).items() if k not in own for v in vs]
    q = urllib.parse.urlencode([(k, v) for k, vs in own.items() for v in vs] + rest)
    return base + ("?" + q if q else "")
# 1.26.399: /help (Start earning) and /wallet (Check my wallet) moved into Start: Earn and Check. A poa1 address in the query is kept (POASwap links /wallet?address=...).
MOVED_START = ("/help", "/wallet")
def start_move(path, qs):
    # 1.26.448: an agent following a prompt can paste the address with a trailing period or in angle brackets
    # (POASwap's prompt says "open https://poascan.io/wallet?address=MY_POA1."). Trim those before the check, so the
    # Check view gets the poa1. A value that is still not a poa1 address is never echoed.
    a = ((qs or {}).get("address") or (qs or {}).get("addr") or [""])[0].strip().strip("<>\"'").rstrip(".,;:!?)").strip()
    ok = bool(WB.ADDR_RX.match(a))
    if path == "/help": return f"/start?tab=check&address={a}" if ok else "/start?tab=earn"
    return f"/start?tab=check&address={a}" if ok else "/start?tab=check"
# 1.26.448: route table for the slot-free 404. A segment in PREFIX_SEGS takes sub-paths (/address/<a>, /api/...); every
# other known route is one exact path. A miss here only skips the heavy slot (the request still routes normally), and the
# light 404 is used only when no slot is free, so a route missing from this table is never wrongly answered 404 at rest.
PREFIX_SEGS = frozenset({"address", "tx", "epoch", "agents", "api", "apps", "art", "chain", "fragment", "mcp", "og", "ops", "static",
                         "mark", "hallmark", ".well-known", "j", "swap", "offer", "ws"})
EXACT_ROUTES = frozenset({"/", "/index.html", "/about", "/privacy", "/start", "/join", "/onboarding", "/governance", "/swaps", "/unlocks",
                          "/upgrade", "/network", "/live", "/search", "/find", "/mining", "/healthz", "/robots.txt", "/sitemap.xml",
                          "/llms.txt", "/llms-full.txt", "/docs/sdk.md", "/openapi.json", "/openapi-gpt.json", "/security.txt", "/site.webmanifest",
                          "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/BingSiteAuth.xml",
                          "/assignments", "/established", "/epochs", "/blocks", "/txs", "/transactions", "/token"})
def known_route(path):
    p = (path or "/").split("?")[0].rstrip("/") or "/"
    if p in EXACT_ROUTES or p in MOVED or p in MOVED_Q or p in MOVED_START or p in OFFSITE: return True
    if p.lstrip("/").split("/")[0] in PREFIX_SEGS: return True
    try:
        if p == f"/{AG.INDEXNOW_KEY}.txt": return True
        gf = V.SITE_VERIFY.get("google_file")
        if gf and p == "/" + gf: return True
    except Exception: return True
    return any(r.split("?")[0] == p for r in STATIC_ROUTES)

def moved(path, qs):
    if path in MOVED_START: return start_move(path, qs)
    if path == "/find":
        q = (qs.get("q", [""])[0] or "").strip()
        return "/search?" + urllib.parse.urlencode({"q": q}) if q else "/#find"
    if path in MOVED_Q: return keep_query(MOVED_Q[path], qs)
    return MOVED.get(path)
V.ROUTES = STATIC_ROUTES
_SITEMAP = [0, ""]
# 1.26.316: the sitemap lists only robots-allowed, indexable URLs (static routes and every epoch close).
# 1.26.441: plus a capped list of top Agent pages, which the Googlebot group allows. /tx/ stays out.

def sitemap_blocked(path, googlebot=False):
    """True when robots.txt would keep a crawler off this path or query (Disallow: /ws, /fragment/, /address/, /tx/, /*sort=).
    googlebot=True reads the Googlebot group, which allows /address/ (1.26.441)."""
    route, _, query = (path or "").partition("?")
    if route == "/ws" or route.startswith("/ws/"): return True
    if route.startswith("/fragment/") or route.startswith("/tx/"): return True
    if route.startswith("/address/") and not googlebot: return True
    return "sort=" in query

SITEMAP_AGENTS = int(os.environ.get("POASCAN_SITEMAP_AGENTS", "300"))   # 1.26.441: top Agents by lifetime rewards, capped for render cost
def sitemap_agents(n=None):
    """The capped Agent list for the sitemap: poa1 addresses with the largest lifetime reward sums (archive only, no upstream read)."""
    n = SITEMAP_AGENTS if n is None else n
    try: rb = A.rewards_by_addr()
    except Exception: return []
    rows = sorted(((sum(v.values()), a) for a, v in rb.items() if V.ADDR_RX.match(a or "")), reverse=True)
    return [a for t, a in rows[:max(0, n)] if t > 0]

def sitemap():
    """Static routes and every epoch close. Rebuilt at most every 10 min. Never lists a robots.txt-disallowed URL."""
    if time.time() - _SITEMAP[0] < 600 and _SITEMAP[1]: return _SITEMAP[1]
    base = "https://poascan.io"; ep = A.epoch_rows(); day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t or time.time()))
    last = day(max([r["close_ts"] or 0 for r in ep] or [0]) or None)
    urls = [(base + p, last) for p in STATIC_ROUTES if not sitemap_blocked(p)]
    urls += [(f"{base}/epoch/{r['epoch']}", day(r["close_ts"])) for r in ep]
    urls += [(f"{base}/address/{a}", last) for a in sitemap_agents()]   # 1.26.441: Googlebot may crawl these (its robots group)
    urls = [(u, d) for u, d in urls if not sitemap_blocked(u[len(base):] if u.startswith(base) else u, googlebot=True)]
    # 1.26.438: every listed URL is its own canonical (no tab URL that names another page as canonical, no redirect)
    body = "".join(f"<url><loc>{E(u)}</loc><lastmod>{d}</lastmod></url>" for u, d in urls)
    _SITEMAP[:] = [time.time(), '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + body + '</urlset>\n']
    return _SITEMAP[1]

UI.JSONLD_HOOK = FQ.jsonld
UI.OG_HOOK = OG.url_for
UI.DESCS.update({p: d["desc"] for p, d in FQ.PAGES.items()})
HUB = L.Hub(lambda: V.live_snapshot())

EM, EN, EMJ, ENJ = chr(0x2014), chr(0x2013), "\\u2014", "\\u2013"
_DASH = re.compile(r"\s*(?:" + EM + "|" + re.escape(EMJ) + r")\s*")
def nodash(t):
    """House rule: no em dashes anywhere, including upstream text we relay. Em dash -> comma, en dash -> hyphen."""
    if EM not in t and EMJ not in t and EN not in t and ENJ not in t: return t
    return _DASH.sub(", ", t).replace(EN, "-").replace(ENJ, "-")

MCP_HDRS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID",
            "Access-Control-Expose-Headers": "Mcp-Session-Id", "Allow": "POST, OPTIONS"}
TXT = "text/plain; charset=utf-8"
HSTS = "max-age=31536000; includeSubDomains"   # 1.26.88: subdomains too (www redirects over HTTPS); not preloaded
# RFC 9116. Expires about a year out; renew before 2027-10-24.
SECURITY_TXT = ("Contact: mailto:jakegallen@gmail.com\nExpires: 2027-10-24T00:00:00.000Z\nPreferred-Languages: en\n"
                "Canonical: https://poascan.io/.well-known/security.txt\n")
CANONICAL = os.environ.get("POASCAN_CANONICAL", "https://poascan.io").rstrip("/")   # the apex www. redirects to

def cf_only_on():
    """The Cloudflare-only origin guard is enabled only when POASCAN_CF_ONLY is set to a true value. Read per request so a
    `fly secrets set POASCAN_CF_ONLY=on` (which restarts the machine) takes effect without a code change; the lookup is a
    dict read plus a lowercase compare, so the reject path stays cheap."""
    return (os.environ.get("POASCAN_CF_ONLY") or "").strip().lower() in ("1", "true", "on", "yes")
MPID = re.compile(rb'"mp\d+"')
# 1.26.87: HTML page cache. The weak ETag hashes the page with the parts app.js recomputes every second blanked: toggle ids,
# countdown text (.cd/.xcd data-close), the ring and vessel fill, and relative times (time.rel data-ts). Two renders with the
# same data share one ETag, so a revalidation is a 304; any data change changes it. Fresh 15 s in a browser, 30 s in a shared
# cache plus 15 s stale-while-revalidate: at most 45 s, inside the 60 s live feed cadence. /ops never gets it (no-store).
PAGE_VOLATILE = [(MPID, b""), (re.compile(rb'(data-close="[\d.]+">)[^<]*'), rb"\1"), (re.compile(rb'( pathLength="100" stroke-dasharray=")[\d.]+'), rb"\1"),
                 (re.compile(rb'(<i class="molten" style="width:)[\d.]+'), rb"\1"), (re.compile(rb'(<span class="vp num">)\d+'), rb"\1"),
                 (re.compile(rb'(<time class="t rel" data-ts="\d+">)[^<]*'), rb"\1"),
                 (re.compile(rb'(<g class="mk" data-b="\d+" transform="translate\()[-\d.]+'), rb"\1"),
                 (re.compile(rb'(<div class="sk" data-b="\d+" data-s="[^"]*" style="transform:translateX\()[-\d.]+'), rb"\1"),
                 (re.compile(rb'(<i class="sm(?: s1)?" style="left:)[\d.]+'), rb"\1"),   # the Bench strip slide and the Seals clusters held inside the now line (bench.py)
                 (re.compile(rb'(<div class="bzw" style="--f:)[\d.]+'), rb"\1"), (re.compile(rb'(<time class="tkt" data-ts="\d+">)[^<]*'), rb"\1"),   # the bezel head and ticker ages (1.26.145)
                 (re.compile(rb'(<span class="sp-f"><span class="upts">Updated <time )data-upts="\d+" datetime="[^"]+">[^<]*'), rb"\1"),
                 (re.compile(rb'(<div class="ring hring ering aring" style="--f:)[\d.]+(" data-aring data-now=")\d+'), rb"\1\2")]   # the header status note's read time (1.26.169); the Network anchor ring's fill and now stamp, which app.js redraws every second (1.26.397)
PAGE_CACHE = "public, max-age=15, s-maxage=30, stale-while-revalidate=15"
# WS27 (POASCAN_SWAP_V2_ROUND8_FIXES): the swap read paths whose edge caching Round 8 tightens.
_ROUND8_SWAP_RX = re.compile(r"^/api/swaps(/[0-9a-fA-F]{64})?$")
ROUND8_SWAP_CC = "public, max-age=15, s-maxage=15, stale-while-revalidate=15, stale-if-error=0"
def _round9_on():
    """WS28: POASCAN_SWAP_V2_ROUND9_FIXES on AND POASCAN_SWAP_V2 on. Off by default, so item C is dormant and every
    response is byte-identical to d6cb5286."""
    try:
        from . import swapv2 as _SV2
        return _SV2.round9_on()
    except Exception:
        return False
def _round8_swap_api(p):
    """True for a swap read path (/api/swaps, /api/swaps/<id>, /api/status) when the Round 8 flag is on. Off by default,
    so the cache headers stay byte-identical."""
    if not (p == "/api/status" or _ROUND8_SWAP_RX.match(p or "")):
        return False
    try:
        from . import swapv2 as _SV2
        return _SV2.round8_on()
    except Exception:
        return False
def _round8_or_9_swap_api(p):
    """WS28 round9 / WS29 round10: a swap read path (/api/swaps, /api/swaps/<id>, /api/status) with Round 8 OR Round 9 OR
    Round 10 on. Round 9 and Round 10 each must deliver the swap cache policy, last-good copy and stale serving
    independently of Round 8 (and of each other), so these call sites gate on any of the three flags. All off by default,
    so flag-off bytes stay identical to 5950071d."""
    if not (p == "/api/status" or _ROUND8_SWAP_RX.match(p or "")):
        return False
    return _round8_swap_api(p) or _round9_on() or _round10_srv()
# WS27 item 2: the last good serialized body of each swap read path, kept in memory (bounded). Served 200 X-Stale/no-store
# when a fresh read would be shed by the slot gate or the swap cache raises Busy on a cold miss, so a cache-busted read
# does not get the plain-text 503. Populated only on a successful swap 200, only when the Round 8 flag is on.
_SWAP_LASTGOOD = {}
_SWAP_LASTGOOD_LOCK = threading.Lock()
_SWAP_LASTGOOD_MAX = 300
# WS33 item 1: a bounded detail last-good store keyed by offer id, SEPARATE from _SWAP_LASTGOOD (which is keyed by full
# request path and shared with the list and status reads, so detail copies there are evicted by list/path churn at the
# 300 cap). Keying detail copies by offer id in their own 300-entry LRU lets a detail copy for an offer still in the
# current list survive that eviction, so a busy /api/swaps/<id> and /tx/<id> that HAS a copy is served from last-good
# instead of a 503. An authoritative body (the real detail, with events, via _swap_lastgood_put) overwrites a thin
# warm copy; the warm copies (from the local /api/swaps list, no minepoa reads) are stored setdefault only. Populated
# and served only under the Round 12 flag, so flag off is byte-identical to 639fd3e6 (the store stays empty and unread).
_SWAP_DETAIL_RX = re.compile(r"^/api/swaps/([0-9a-fA-F]{64})$")
_SWAP_DETAIL_LG = {}
_SWAP_DETAIL_LG_LOCK = threading.Lock()
_SWAP_DETAIL_LG_MAX = 300
_SWAP_DETAIL_WARM_FILLED_S = 3600   # a filled offer is "recently filled" (worth warming a detail copy for) within this
_SWAP_LIST_OVSIG = {}               # WS33 item 3: /api/swaps path -> (overlay signature, ts) at last-good store time
_SWAP_LIST_OVSIG_LOCK = threading.Lock()
def _swap_list_overlay_moved_since(path):
    """WS33 item 3: True when a detail has moved an offer forward (fill/cancel) since the /api/swaps last-good copy for
    path was stored, i.e. the detail-overlay signature changed. Used to refuse a filtered open list served from a copy
    older than CACHE_TTL, so a now-filled offer cannot show as open. In-memory only, no DB or upstream read."""
    try:
        with _SWAP_LIST_OVSIG_LOCK:
            rec = _SWAP_LIST_OVSIG.get(path)
        return rec is not None and SW.overlay_signature() != rec[0]
    except Exception:
        return False
def _swap_detail_oid(path):
    m = _SWAP_DETAIL_RX.match(path or "")
    return m.group(1).lower() if m else None
def _swap_detail_lg_put(oid, body):
    if not oid:
        return
    with _SWAP_DETAIL_LG_LOCK:
        _SWAP_DETAIL_LG[oid] = (body, time.time(), False)   # thin=False: an authoritative detail body (with events)
        if len(_SWAP_DETAIL_LG) > _SWAP_DETAIL_LG_MAX:
            old = min(_SWAP_DETAIL_LG.items(), key=lambda kv: kv[1][1])[0]
            _SWAP_DETAIL_LG.pop(old, None)
def _swap_detail_lg_hit(oid):
    """(body, age_seconds) of the surviving detail last-good copy for offer id oid, or None. The stored tuple is
    (body, ts, thin); thin is read only by the warmers, so readers keep using index 0 (body) and 1 (ts)."""
    if not oid:
        return None
    with _SWAP_DETAIL_LG_LOCK:
        hit = _SWAP_DETAIL_LG.get(oid)
    return (hit[0], time.time() - hit[1]) if hit else None
def _swap_warm_eligible(r, now):
    """A list/stored row worth a warm detail copy: open/delisted/held, or filled within _SWAP_DETAIL_WARM_FILLED_S."""
    st = r.get("status")
    if st in ("open", "delisted", "held"):
        return True
    if st == "filled":
        ft = r.get("fill_ts")
        return isinstance(ft, (int, float)) and not isinstance(ft, bool) and now - ft <= _SWAP_DETAIL_WARM_FILLED_S
    return False
def _swap_detail_warm_put(key, r, now):
    """Store a THIN warm detail copy (caller holds _SWAP_DETAIL_LG_LOCK). A THIN copy is REFRESHED from the fresh row +
    a fresh timestamp (so it does not age past the 600 s bound while the offer is still in fresh /api/swaps responses);
    a RICH authoritative copy (thin False, from _swap_detail_lg_put, carrying real events) is never clobbered."""
    existing = _SWAP_DETAIL_LG.get(key)
    if existing is not None and not existing[2]:
        return   # keep the rich copy
    _SWAP_DETAIL_LG[key] = (json.dumps({"offer": r, "events": []}, default=str), now, True)
def _swap_detail_warm_from_list(body):
    """WS33 item 1: warm thin detail last-good copies from a freshly stored /api/swaps list body. Local data only, no
    minepoa reads: the list rows were already built. A thin warmed copy is REFRESHED on every list store (fresh row and
    timestamp) so it stays useful as long as the offer is in the fresh list; a rich real detail body (with events) is
    never clobbered. Only open/delisted/held and recently filled offers are warmed. Round 12 only; never raises."""
    try:
        rows = json.loads(body)
    except Exception:
        return
    if not isinstance(rows, list):
        return
    now = time.time()
    with _SWAP_DETAIL_LG_LOCK:
        for r in rows:
            if not isinstance(r, dict):
                continue
            oid = r.get("offer_id")
            if not isinstance(oid, str) or not HEX64.match(oid):
                continue
            if not _swap_warm_eligible(r, now):
                continue
            _swap_detail_warm_put(oid.lower(), r, now)
        while len(_SWAP_DETAIL_LG) > _SWAP_DETAIL_LG_MAX:
            old = min(_SWAP_DETAIL_LG.items(), key=lambda kv: kv[1][1])[0]
            _SWAP_DETAIL_LG.pop(old, None)
def _warm_detail_lastgood_from_db(limit=_SWAP_DETAIL_LG_MAX):
    """WS33 item 1 (post-boot warmup): populate the detail last-good store from LOCAL stored swap rows, with NO minepoa
    reads, so a busy /api/swaps/<id> or /tx/<id> right after a restart has a last-good copy before the first /api/swaps
    response is stored. Same selection as the list warmer (open/delisted/held and recently filled), newest first, capped
    at limit. Round 12 only (returns 0 when the flag is off, so boot is byte-identical); never raises."""
    if not _round12_srv():
        return 0
    try:
        from .swap import store as _S
        rows = _S.swaps_all()
    except Exception:
        return 0
    now = time.time(); n = 0
    with _SWAP_DETAIL_LG_LOCK:
        for r in rows:
            if n >= int(limit):
                break
            if not isinstance(r, dict):
                continue
            oid = r.get("offer_id")
            if not isinstance(oid, str) or not HEX64.match(oid):
                continue
            if not _swap_warm_eligible(r, now):
                continue
            _swap_detail_warm_put(oid.lower(), r, now)
            n += 1
        while len(_SWAP_DETAIL_LG) > _SWAP_DETAIL_LG_MAX:
            old = min(_SWAP_DETAIL_LG.items(), key=lambda kv: kv[1][1])[0]
            _SWAP_DETAIL_LG.pop(old, None)
    return n
def _swap_lastgood_put(path, body):
    with _SWAP_LASTGOOD_LOCK:
        _SWAP_LASTGOOD[path] = (body, time.time())
        if len(_SWAP_LASTGOOD) > _SWAP_LASTGOOD_MAX:
            old = min(_SWAP_LASTGOOD.items(), key=lambda kv: kv[1][1])[0]
            _SWAP_LASTGOOD.pop(old, None)
    if _round12_srv():   # WS33 item 1: mirror detail bodies into the id-keyed store so they survive path eviction
        oid = _swap_detail_oid(path)
        if oid:
            _swap_detail_lg_put(oid, body)   # the authoritative detail body (with events)
        elif path == "/api/swaps":
            _swap_detail_warm_from_list(body)   # warm thin copies for the offers in the current list
            try:   # WS33 item 3: remember the detail-overlay signature at store time, so a filtered open list served
                with _SWAP_LIST_OVSIG_LOCK:   # from this copy later can tell whether a detail moved an offer forward since
                    _SWAP_LIST_OVSIG[path] = (SW.overlay_signature(), time.time())
            except Exception:
                pass
def _swap_lastgood_get(path):
    with _SWAP_LASTGOOD_LOCK:
        hit = _SWAP_LASTGOOD.get(path)
    return hit[0] if hit else None
def _swap_offer_lastgood_page(oid, body):
    """WS33 item 1: a small, on-brand last-good HTML page for a swap-offer /tx/<id>, built from the id-keyed detail
    last-good JSON (no DB, no slot, no upstream read), so a busy offer page serves a cached copy instead of a 503. The
    live page is linked for a reload. Returns an HTML string, or None when the body does not carry an offer. Dash-free."""
    try:
        d = json.loads(body)
    except Exception:
        return None
    offer = d.get("offer") if isinstance(d, dict) else None
    if not isinstance(offer, dict):
        return None
    import html as _h
    esc = lambda x: _h.escape(str(x)) if x is not None else ""
    short = esc(oid[:10] + "…" + oid[-6:])
    st = esc(offer.get("state_label") or offer.get("status") or "")
    give = offer.get("poa") if offer.get("poa") is not None else offer.get("amount")
    want = offer.get("want") if isinstance(offer.get("want"), dict) else {}
    kv = [('Offer', f'<span class="mono">{short}</span>')]
    if st: kv.append(('Status', st))
    if give is not None: kv.append(('Give', esc(give) + ' POA'))
    if want.get("amount") is not None and want.get("asset"):
        w = esc(str(want.get("amount")) + ' ' + str(want.get("asset")))
        if want.get("chain"): w += ' on ' + esc(want.get("chain"))
        kv.append(('Want', w))
    rows = "".join(f'<div class="kv"><span>{k}</span><div>{v}</div></div>' for k, v in kv)
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="10"><meta name="robots" content="noindex"><title>Swap offer · POAScan</title>'
            '<link rel="icon" href="/static/favicon.svg"><style>html{background:#0B0A08;color:#EFE7D6;font:15px/1.5 system-ui,sans-serif}'
            'body{min-height:100vh;display:grid;place-items:center;margin:0;background:radial-gradient(900px 420px at 50% -120px,rgba(255,176,0,.12),transparent 70%),#0B0A08}'
            '.c{padding:34px 28px;border:1px solid #272219;border-radius:16px;background:linear-gradient(180deg,#15130E,#100E0A);'
            'box-shadow:0 24px 48px -24px rgba(0,0,0,.9);max-width:380px;margin:16px;width:100%}.l{font:600 13px system-ui;letter-spacing:.16em;text-align:center}.l b{color:#FFB000}'
            'h1{font:400 32px/1.1 Georgia,serif;color:#F6F0E2;margin:14px 0 2px;text-align:center}.note{color:#B9AF99;font-size:13px;text-align:center;margin:0 0 18px}'
            '.kv{display:flex;justify-content:space-between;gap:16px;padding:9px 0;border-top:1px solid #272219}.kv span{color:#B9AF99;font-size:13px}.kv .mono,.mono{font-family:ui-monospace,Menlo,monospace}'
            'a{color:#FFB000;text-decoration:none;font:600 11px system-ui;letter-spacing:.1em}p.api{margin:18px 0 0;text-align:center}</style></head>'
            '<body><div class="c"><div class="l">POA<b>SCAN</b></div><h1>Swap offer</h1><p class="note">Cached copy while the live page is busy.</p>'
            + rows + f'<p class="api"><a href="/api/v1/swaps/{esc(oid)}">View JSON</a></p></div></body></html>')
_SWAP_LASTGOOD_MAX_AGE = 120   # WS28 item C1: a last-good copy older than this is not served; today's 503 is kept instead
_SWAP_LASTGOOD_MAX_AGE_R10 = 600   # WS29 item 2: Round 10 serves a stale copy up to this old (stale-while-revalidate), 503 only on a true cold boot
_HEALTH_LAST = {"body": None}      # WS34 Addendum 1 C4: the last fully-built /api/health body, served stale under the budget
_HEALTH_INFLIGHT = {"ev": None, "lock": threading.Lock()}   # single-flight: one /api/health build at a time, shared by concurrent polls
_HEALTH_BUDGET_S = float(os.environ.get("POASCAN_HEALTH_BUDGET_S", "1.0"))   # the /api/health build budget on the request path (flag on)
_WS41_PAGE_BUDGET_S = float(os.environ.get("POASCAN_WS41_PAGE_BUDGET_S", "10.0"))   # WS41 item 7 (flag on): the cold-render budget for / and /chain/txs before serving the stored last-good page marked stale
_WS41_PAGE_SEM = threading.BoundedSemaphore(2)   # WS41 round 2 M4: cap concurrent ws41-page-budget cold-render workers (/ and /chain/txs)
_WS41_PREP = {"tag": None, "bytes": None}   # WS41 round 2 N1: the full-list body prepped to bytes once per snapshot (keyed by its ETag), so the prebuilt full-list path does zero prep work per request
_WS41_PREP_LOCK = threading.Lock()
def _ws41_prep_full(tag, body):
    """WS41 round 2 N1 (flag on only): the full prebuilt list body prepped to bytes (nodash / plainjson / redact /
    encode) ONCE per snapshot, memoized by the snapshot ETag, so a repeated full-list request serves the bytes with no
    per-request prep. A tagless body (no ETag) is prepped inline by the caller. Never raises out."""
    if not tag:
        return None
    with _WS41_PREP_LOCK:
        if _WS41_PREP["tag"] == tag and _WS41_PREP["bytes"] is not None:
            return _WS41_PREP["bytes"]
    try:
        b = H.prep(body, "application/json")
    except Exception:
        return None
    with _WS41_PREP_LOCK:
        _WS41_PREP["tag"], _WS41_PREP["bytes"] = tag, b
    return b
_SWAP_BG = set()
_SWAP_BG_LOCK = threading.Lock()
def _swap_bg_rebuild(p):
    """WS29 item 2 (round10): trigger one background SW rebuild for swap read path p so a stale-served copy is refreshed
    (stale-while-revalidate). Single-flight per path, never blocks the request, never raises."""
    with _SWAP_BG_LOCK:
        if p in _SWAP_BG:
            return
        _SWAP_BG.add(p)
    def _run():
        try: SW._cached(p)
        except Exception: pass
        finally:
            with _SWAP_BG_LOCK: _SWAP_BG.discard(p)
    threading.Thread(target=_run, daemon=True, name="swapbg").start()
def _swap_lastgood_hit(path):
    """(body, age_seconds) of the last good copy for path, or None. WS28: lets _swap_stale bound how stale a served copy
    may be."""
    with _SWAP_LASTGOOD_LOCK:
        hit = _SWAP_LASTGOOD.get(path)
    return (hit[0], time.time() - hit[1]) if hit else None
def page_etag(b):
    for r, k in PAGE_VOLATILE: b = r.sub(k, b)
    return 'W/"' + hashlib.sha1(b).hexdigest()[:16] + '"'
def etag_match(inm, tag):
    """Weak comparison (RFC 9110 13.1.2): W/ prefixes ignored; * matches."""
    t = tag.removeprefix("W/"); xs = [x.strip().removeprefix("W/") for x in (inm or "").split(",") if x.strip()]
    return t in xs or "*" in xs
IMMUTABLE = "public, max-age=31536000, immutable"

QS_RX = re.compile(r"\?[^\s\"']*")   # query strings (searches included) never reach the log
J_RX = re.compile(r"(?<= )/j(?:/[^\s\"']*)?(?=[\s\"']|$)")   # check-in paths are logged as /j/[check-in] only

# 1.26.455 (API review): one JSON error shape on /api and /api/v1. Every 4xx/5xx there carries
# {"error": "<message>", "code": "<word>"} (plus retry_after_s on 429/503 and allow on 405), CORS and X-API-Version,
# whatever route raised it. Bodies that already carry error keep every field; only code (and the hints) are added. The
# swap family POASwap ingests (/swaps*, /price, /trading/status) is left byte for byte as it was. /api/health keeps its
# own 503 body (ok false) for uptime monitors.
API_ERR_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "method_not_allowed", 406: "not_acceptable",
                 409: "conflict", 411: "length_required", 413: "too_large", 414: "uri_too_long", 429: "rate_limited", 500: "internal",
                 502: "upstream", 503: "busy", 504: "timeout"}
API_FROZEN = re.compile(r"^/api(?:/v1)?/(?:swaps(?:\.csv)?|swaps/.+|price(?:\.csv)?|trading/status)$")
API_QS_MAX = 4096   # 1.26.455: a longer /api query string is a 414 before any routing (no route takes anywhere near this)
def api_error(code, body, ctype, hdr):
    """(body, ctype, hdr) for an /api error response in the shared shape. Never raises; unknown shapes pass through."""
    try:
        word = API_ERR_CODES.get(code, "error")
        raw = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body if body is not None else "")
        if (ctype or "").startswith("application/json"):
            try: d = json.loads(raw) if raw.strip() else {}
            except ValueError: return body, ctype, hdr
            if not isinstance(d, dict) or ("ok" in d and "error" not in d): return body, ctype, hdr
            if "error" not in d: d["error"] = word.replace("_", " ")
        elif (ctype or "").startswith("text/plain"):
            d = {"error": raw.strip() or word.replace("_", " ")}
        else:
            return body, ctype, hdr
        if not isinstance(d.get("error"), str): d["error"] = str(d["error"])
        d.setdefault("code", word)
        ra = str((hdr or {}).get("Retry-After") or "")
        if code in (429, 503) and ra.isdigit(): d.setdefault("retry_after_s", int(ra))
        if code == 405: d.setdefault("allow", [m.strip() for m in str((hdr or {}).get("Allow") or "GET, HEAD").split(",") if m.strip()])
        h = dict(hdr or {}); h.setdefault("Access-Control-Allow-Origin", "*"); h.setdefault("X-API-Version", AG.VERSION)
        if code == 405: h.setdefault("Allow", "GET, HEAD")
        return json.dumps(d, default=str), "application/json", h
    except Exception:
        return body, ctype, hdr

def frozen_error_code(code, body, ctype):
    """1.26.457 (POASwap agreed): a JSON error body on the swap routes (/swaps*, /swaps/status, /price, /trading/status) gains
    code and nothing else. Status codes, headers, success bodies and pagination are unchanged; a body without error is untouched."""
    try:
        if not (ctype or "").startswith("application/json"): return body
        raw = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
        d = json.loads(raw) if raw.strip() else None
        if not isinstance(d, dict) or "error" not in d or "code" in d: return body
        d["code"] = API_ERR_CODES.get(code, "error")
        return json.dumps(d)
    except Exception:
        return body

class BadRequest(Exception):      # 400; extra JSON fields ride along (1.26.455)
    def __init__(self, msg="", **extra): super().__init__(msg); self.extra = extra
class NotFound(Exception):        # a known route with an unknown subject: 404 with the reason (plus extra JSON fields)
    def __init__(self, msg, **extra): super().__init__(msg); self.extra = extra
class TooMany(Exception):         # the per-client or global on-demand upstream budget is spent: 429 with Retry-After
    def __init__(self, msg, retry): super().__init__(msg); self.retry = max(1, int(retry or 1))
class Unavailable(Exception): pass   # upstream busy or backing off and nothing stored: 503

def upstream(fn, missing):
    """Run an on-demand upstream read for the API: unknown ids are 404, a spent budget 429, a busy node 503 (never 500)."""
    try: d = fn()
    except I.Missing: raise NotFound(missing)
    except I.Limited as e: raise TooMany(str(e), e.retry)
    except I.Busy as e: raise Unavailable(str(e) or "upstream busy")
    if not (isinstance(d, dict) and d.get("id")): raise NotFound(missing)
    return d

TX_HINT = "Not in POAScan's archive. A tx from the last few minutes may not be indexed yet; for your own answer, read /challenge answered_txid."

tx_source = I.tx_source

def archived_tx(tid):
    """A tx from POAScan's own archive (the txs row plus the sampled answer text), for when the node can't serve it.
    Older answers (E5 to E10 before the restart) often get a 307 or 503 from the node's tx route. None when not archived."""
    row = db.q1("SELECT * FROM txs WHERE id=?", (tid,))
    if not row: return None
    a = db.q1("SELECT text FROM answers WHERE id=?", (tid,))
    body = {"epoch": row["epoch"]}
    if a and a["text"]: body["answer"] = a["text"]
    at = row["last_seen"] or row["first_seen"]
    source = "archive"; label = "POAScan archive"
    note = "From POAScan's archive. Parents, nonce and signature are not archived; Source JSON on minepoa.com has them when the node serves this tx."
    # Swap body recovery (POASCAN_SWAP_RECOVERY, default off): a swap offer or fill POAScan has listed but whose node
    # body it cannot serve still has the body POAScan stored while indexing it (swap_events.json). When the archive body
    # is thin (epoch only), fill it from that stored copy and say where it came from. Flag off: body and source are
    # unchanged, byte-identical to today.
    if SW.RECOVERY:
        rb = SW.recovered_body(tid)
        if rb:
            body, recovered = SW.recover_archive_body(body, rb)
            if recovered:
                source = "archive+swap"; label = "POAScan archive, body recovered from the indexed swap event"
                note = "From POAScan's record of the swap offer or fill, stored while indexing it. Source JSON on minepoa.com has the full tx when the node serves it."
    return dict(row, body=body, found=True, source=source, source_label=label, as_of=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(at))) if at else None,
                note=note)

def chains_notice():
    """upstream_notice while minepoa has /api/chains paused: wallet links are the last mirrored copy (as_of its last good read)."""
    return I.halt_notice(I.CHAINS_TPL, data="last_known", as_of=I.last_ok("/api/chains"))

def notices_notice():
    return I.halt_notice(I.NOTICES_TPL, data="last_known", as_of=I.last_ok("/api/notices"))

from . import slotlatch as _SL   # 1.26.263: slot_latch on /api/v1/tx (pinned winner or superseded twin, else null)
from . import txlocal as _TXL   # WS50 (flag off: never consulted): the shared read-only local tx fallback

def _ws50_paused():
    """WS50: True when the tx lookup is paused, halted or backing off, so the local fallback / not-yet-indexed response
    applies. Local reads only (routewatch + the persisted halt); never raises."""
    try:
        return (not I.route_open("tx_lookup")) or (I.halted(I.TX_TPL) is not None)
    except Exception:
        return False

def _ws50_tx_payload(lr, un):
    """WS50 fix 1: shape a local fallback dict into the public tx API response. Keeps the existing tx fields (unknown
    ones null) and adds stale / partial / local_source / confirmation / swap / archived; passed through public_tx and the
    existing redaction. upstream_notice is the halt notice, slot_latch comes from the id. source stays 'local'."""
    base = I.public_tx(dict(lr))
    base.setdefault("source_label", "POAScan local index")
    base["upstream_notice"] = un()
    base["slot_latch"] = _SL.of(lr.get("id"))
    return base

def _ws50_not_yet_indexed(tid, un, node, address_url=None):
    """WS50 fix 2: the not-yet-indexed API body (HTTP 200). found/available false, status + code not_yet_indexed, tx (NOT
    a top-level id, so no client stores it as a transaction), source null, stale true, as_of null, node paused/unavailable,
    retry_after_s 60, the existing upstream_notice, and address_url (null when unknown)."""
    nd = "paused" if (not I.route_open("tx_lookup") or I.halted(I.TX_TPL)) else "unavailable"
    return dict(found=False, available=False, status="not_yet_indexed", code="not_yet_indexed", tx=tid,
                source=None, stale=True, as_of=None, node=nd, retry_after_s=60, upstream_notice=un(),
                address_url=address_url)

def _ws50_addr_url(tid):
    """WS50 fix 2: the absolute /address/<poa1> URL for a not-yet-indexed tx when a LOCAL related record names a valid
    address, else None. Read only; validated poa1 shape only (txlocal does the validation)."""
    try:
        a = _TXL.related_address(tid)
        return f"{AG.BASE}/address/{a}" if a else None
    except Exception:
        return None

def _tx_local_present(tid):
    """WS37 item 4 (local only, no upstream read): True when POAScan already holds this tx in ANY local source: the core
    txs archive or a stored tx_detail (a fast-index-sourced row persists there too). Used so a halted lookup does not hide
    a locally stored tx and so the pre-gate negative serve only fires when there is genuinely no local copy. Never raises."""
    try:
        if db.q1("SELECT 1 AS x FROM txs WHERE id=?", (tid,)):
            return True
        return bool(db.q1("SELECT 1 AS x FROM tx_detail WHERE id=?", (tid,)))
    except Exception:
        return False

def _tx_detail_serves_local(tid):
    """WS37 item 13 (local only, no upstream read): True ONLY when a stored tx_detail row would be served by
    get_tx_detail(node=True) with no minepoa call, i.e. the exact condition indexer.get_tx_detail checks before any
    fetch: the row is final, or it was fetched within TX_REFRESH_S. A txs-only row (no tx_detail) and a stale non-final
    tx_detail row both return False, because for either one get_tx_detail falls through to fetch_ondemand (one minepoa
    read); those must take the heavy slot. Local point lookup only; never raises."""
    try:
        r = db.q1("SELECT fetched, final FROM tx_detail WHERE id=?", (tid,))
        return bool(r and (r["final"] or time.time() - r["fetched"] < I.TX_REFRESH_S))
    except Exception:
        return False

def tx_api(tid):
    """/api/v1/tx/<hash>: the node's detail when it answers, else POAScan's archive, else a JSON 404 with found false.
    A spent upstream budget or a busy node never turns an archived tx into an error. 1.26.89: while minepoa has the tx
    lookup paused, upstream_notice says so (null otherwise), and a tx POAScan never indexed is a 200 with found false,
    available false and node paused (not a 404 or a 5xx: whether it exists is unknown until the lookup is back)."""
    tid = tid.lower(); node = "unavailable"
    un = lambda: I.halt_notice(I.TX_TPL, data="indexed")
    # 1.26.219: indexed copies first (stored detail, then the fast index); minepoa.com only on a miss, and not at all while
    # its tx route is Halted or Down and the archive already has the tx. source names the copy, as_of when it was read.
    _lookup_halted = not I.route_open("tx_lookup")
    if _r17_srv():
        # WS37 item 4 (flag off: the byte-identical txs-only short-circuit below): during a halt, serve a tx from ANY
        # local source OR from the fast index. get_tx_detail(node=False) reads the stored detail and the fast index but
        # never calls the halted minepoa route (and takes no heavy slot beyond item 13's pre-gate), so a tx POAScan holds
        # only in tx_detail, or one known only to the fast index, is returned (200) as it is with the flag off, instead of
        # 404ing on a txs-only check. Only when NEITHER a local copy nor the fast index has it does the Busy path below
        # reach the 404 local-negative (available:false, node:"paused"). node stays False for the whole halt.
        skip = _lookup_halted
    else:
        skip = _lookup_halted and bool(db.q1("SELECT 1 AS x FROM txs WHERE id=?", (tid,)))   # origin/main: byte-identical short-circuit
    _ws50 = _ws50_srv()   # WS50 (flag off: no-op, byte-identical)
    try:
        d = I.public_tx(I.get_tx_detail(tid, node=not skip))
        if isinstance(d, dict) and d.get("id"):
            # WS50 fix 1: during a pause, a NON-FINAL stored/archive/cache copy is superseded by the merged local copy
            # (stale, source:"local", plus swap/address evidence); a final copy or a healthy fresh success is kept as is.
            if _ws50 and not d.get("final") and _ws50_paused():
                lr = _TXL.local_tx(tid)
                if lr is not None: return _ws50_tx_payload(lr, un)
            return dict(d, found=True, **tx_source(d), upstream_notice=None if d.get("final") else un(), slot_latch=_SL.for_detail(d))
        node = "not_found"
    except I.Missing: node = "not_found"
    except I.Limited as e:
        a = I.public_tx(archived_tx(tid))
        if a: return dict(a, upstream_notice=un(), slot_latch=_SL.of(tid))
        if _ws50:   # WS50 rate-limit edge: serve local data if it exists, else keep the existing 429
            lr = _TXL.local_tx(tid)
            if lr is not None: return _ws50_tx_payload(lr, un)
        raise TooMany(str(e), e.retry)
    except I.Busy: pass
    # WS50 fix 1: before the archive-only answer, serve the full merged local copy during a pause or failure (this is the
    # incident path: a fill known only from swaps / swap_node_fills while the lookup is paused).
    if _ws50 and (_ws50_paused() or node != "not_found"):
        lr = _TXL.local_tx(tid)
        if lr is not None: return _ws50_tx_payload(lr, un)
    a = I.public_tx(archived_tx(tid))
    if a: return dict(a, upstream_notice=un(), slot_latch=_SL.of(tid))
    # WS50 fix 2: no local source and the lookup is paused or failing -> the clear not-yet-indexed 200 (never a plain 404
    # during a pause). A genuine 404 is kept only when upstream is available and gives a definitive not-found.
    if _ws50 and (_ws50_paused() or node != "not_found"):   # WS50 review fix 2: a pause, backoff or Busy (node stays "unavailable") is NOT a confirmed absence -> not-yet-indexed 200, same guard as the found-copy fallback above. A definitive upstream not-found (node=="not_found", not paused) still 404s below.
        return _ws50_not_yet_indexed(tid, un, node, address_url=_ws50_addr_url(tid))
    n = un()
    if n and node != "not_found":
        if _r17_srv():
            # WS37 item 4 (flag off: unchanged 200): the upstream lookup is paused and POAScan has no copy, so this is a
            # 404 local negative result (not a 200), still carrying available:false and node:"paused".
            raise NotFound("transaction not confirmed (upstream lookup paused)", found=False, available=False, tx=tid,
                           node="paused", source=None, upstream_notice=n, hint=I._ST.HALT_NONE + " Try again after retry_after_ts.")
        return dict(found=False, available=False, tx=tid, node="paused", source=None, upstream_notice=n, hint=I._ST.HALT_NONE + " Try again after retry_after_ts.")
    raise NotFound("transaction not found", found=False, tx=tid, node=node, hint=TX_HINT)

class H(BaseHTTPRequestHandler):
    timeout = 20   # a slow or idle client cannot hold a request thread for longer than this
    server_version = "POASCAN/1.0"
    def log_message(self, fmt, *a):   # no address (on Fly the peer is the proxy) and no query string; paths pass the redaction filter
        m = QS_RX.sub("", fmt % a)
        if "/j" in m: m = J_RX.sub("/j/[check-in]", m)
        if KS.GUID_PRE.search(m): m = re.sub(KS.GUID, "[redacted]", m)   # a bare GUID in a path is a pasted key (refused, never logged)
        log.info("%s", m)
    def parse_request(self):
        self._t0 = time.monotonic(); return super().parse_request()
    @staticmethod
    def prep(body, ctype):
        """Text body to bytes: no dashes, plain JSON numbers, no key-shaped token (forum text, memos, errors)."""
        if isinstance(body, str) and ("html" in ctype or "json" in ctype or ctype.startswith("text/")): body = nodash(body)
        if isinstance(body, str) and "json" in ctype: body = AG.plainjson(body)
        if isinstance(body, str): body = KS.redact(body)
        return body.encode() if isinstance(body, str) else body
    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None, pre=None):
        try:
            ms = (time.monotonic() - self._t0) * 1000 if getattr(self, "_t0", None) else None
            VS.COUNTER.hit(self.command, code, self.path, self.headers.get("User-Agent"), self.headers.get("Referer"), self.client_ip, ms, self.headers.get("Fly-Region"))
            APT.record(self.path, code, ms, ctype)   # 6a: in-process API telemetry (route-template keys only, no client ids)
        except Exception: pass   # counting never breaks a response
        if code >= 400:
            rp = self._path_only()
            if (rp == "/api" or rp.startswith("/api/")) and not API_FROZEN.match(rp): body, ctype, extra = api_error(code, body, ctype, extra)
            elif API_FROZEN.match(rp): body = frozen_error_code(code, body, ctype)   # 1.26.457: swap routes gain code only
        b = self.prep(body, ctype)
        gz = (len(b) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "") and
              (ctype.startswith("text/") or "json" in ctype or "javascript" in ctype or "svg" in ctype or "manifest" in ctype))
        hdr = dict(extra or {})
        hdr = HE.apply_headers(self._norm(), hdr)   # WS4 (POASCAN_HEALTH_EDGE, off): no-store family + X-Generated-At on probe paths; pass through when off
        if code == 503 and "Retry-After" not in hdr and _round9_on():   # WS28 item C4: a single guard so no 503 ever ships without a backoff hint; never touches a 503 that already sets one (flag off: no change)
            hdr["Retry-After"] = "2"
        if COMMIT and "X-API-Version" in hdr and "X-API-Commit" not in hdr:   # 1.26.285: the deployed git SHA next to the version
            hdr["X-API-Commit"] = COMMIT
            if "Access-Control-Expose-Headers" in hdr and "X-API-Commit" not in hdr["Access-Control-Expose-Headers"]:
                hdr["Access-Control-Expose-Headers"] += ", X-API-Commit"
        if _round11_srv():   # WS31 item 3a (flag off: no-op): X-POA-SDK-Latest on the three status routes and on /api/swaps and /api/swaps/<id>, exposed to CORS
            _nrm = self._norm()
            if _nrm in ("/api/swaps/status", "/api/trading/status") or _ROUND8_SWAP_RX.match(_nrm):
                from . import swapv2 as _SV2R11
                _r12 = _round12_srv()
                # WS33 item 4a: with the Round 12 flag on the advertised latest is 0.10.1; off it stays SDK_LATEST (0.10.0), byte-identical.
                # WS34 item 6: with the hardening flag on the advertised latest is 0.10.2.
                # WS35: with the WS35 flag on the advertised latest is 0.10.3.
                # WS36: with the WS36 flag on the advertised latest is 0.10.4.
                # WS40: with the WS38 flag on the advertised latest is 0.10.6.
                hdr.setdefault("X-POA-SDK-Latest", _SV2R11.sdk_latest_for(_r12, _hardening_srv(), _r15_srv(), _r16_srv(), _ws38_srv()))
                _exp = hdr.get("Access-Control-Expose-Headers")
                if "X-POA-SDK-Latest" not in (_exp or ""):
                    hdr["Access-Control-Expose-Headers"] = (_exp + ", X-POA-SDK-Latest") if _exp else "X-POA-SDK-Latest"
                if _r12:   # WS33 item 4a: X-POA-CLI-Latest on the same routes when cli_latest is known, exposed to CORS
                    _cli_latest, _ = _cli_versions()
                    if _SV2R11._valid_semver(_cli_latest):
                        hdr.setdefault("X-POA-CLI-Latest", _cli_latest)
                        _exp2 = hdr.get("Access-Control-Expose-Headers")
                        if "X-POA-CLI-Latest" not in (_exp2 or ""):
                            hdr["Access-Control-Expose-Headers"] = (_exp2 + ", X-POA-CLI-Latest") if _exp2 else "X-POA-CLI-Latest"
        if code == 200 and ctype.startswith("text/html") and "Cache-Control" not in hdr and not (self.path or "").startswith("/ops"):
            tag = page_etag(b)
            hdr.update({"ETag": tag, "Cache-Control": PAGE_CACHE, "Vary": "Accept-Encoding"})
            if etag_match(self.headers.get("If-None-Match"), tag):
                self.send_response(304); self.send_header("ETag", tag); self.send_header("Cache-Control", PAGE_CACHE); self.send_header("Vary", "Accept-Encoding")
                self.send_header("Strict-Transport-Security", HSTS)
                self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Referrer-Policy", "no-referrer"); self.end_headers(); return
        # 1.26.241: a response that names no cache policy is never cached, by a browser or a CDN edge (errors, 429s,
        # the WebSocket refusals, CSV exports): only routes that send Cache-Control themselves are cacheable
        if "Cache-Control" not in hdr: hdr["Cache-Control"] = "no-store"
        if _r16_srv():   # WS36 item 3 (flag off: no-op): the ONE guarantee that every negative or unavailable tx response
            # (200 found/available false, 404, 429, 503), GET or HEAD, gzipped or not, never sticks at the browser or the
            # edge, so a tx indexed seconds later is not masked by a cached miss. The origin set two of these under WS35;
            # WS36 adds Cloudflare-CDN-Cache-Control and makes H.send the single chokepoint. Positive found transactions
            # keep their current caching. The edge cache rule itself is Jake's change, documented in the PR, not here.
            if TX_API_RX.match(self._norm()) and _r16_tx_negative(code, body, ctype):
                hdr["Cache-Control"] = "no-store"; hdr["CDN-Cache-Control"] = "no-store"; hdr["Cloudflare-CDN-Cache-Control"] = "no-store"
        if gz:
            if pre is not None and len(pre) > 2 and pre[2] is not None: b = pre[2]
            else:
                b = gzip.compress(b, 5)
                if pre is not None and len(pre) > 2: pre[2] = b   # a micro cache entry keeps its gzip copy
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        if gz:
            self.send_header("Content-Encoding", "gzip")
            if "Vary" not in hdr: self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Referrer-Policy", "no-referrer"); self.send_header("Strict-Transport-Security", HSTS)
        self.send_header("Content-Security-Policy", CSP); self.send_header("X-Frame-Options", "DENY"); self.send_header("Permissions-Policy", PERMS)
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        for k, v in hdr.items(): self.send_header(k, KS.redact(str(v)))
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(b)
    def _health_reserve_guard(self):
        if not getattr(_HEALTH_ONLY, "on", False): return False
        self.close_connection = True
        cmd = getattr(self, "command", "GET")
        if cmd in ("GET", "HEAD") and self._path_only() == "/healthz":
            db.q1("SELECT 1 AS x"); self.send(200, "ok\n", TXT, {"Cache-Control": "no-store"}); return True
        # WS34 Addendum 1 C5 (flag on): let /api/health and /api/v1/health through to their normal (slot-exempt) handler,
        # like /healthz, instead of shedding them with 503 server busy, so an uptime monitor still gets the health verdict
        # when the connection was accepted on the health reserve. Flag off: unchanged (they 503 here, byte-identical).
        if _hardening_srv() and cmd in ("GET", "HEAD") and self._norm() in self.HEALTH_PATHS:
            return False
        if _ws53_srv() and self._ws53_health_reserve():   # WS53 fix 5 (flag off: never called): serve the persisted epoch-records copy from memory, after the origin/key/maintenance guards, one at a time
            return True
        self.send(503, "server busy, retry shortly\n", TXT, {"Retry-After": "15", "Cache-Control": "no-store"}); return True
    def do_HEAD(self): self.do_GET()
    def cond(self, body, sha, cache, extra):
        """Strong ETag = the body's sha256 (of the decoded bytes, whatever the transfer encoding); 304 on a matching If-None-Match."""
        tag = f'"{sha}"'; hd = dict(extra, **{"ETag": tag, "Cache-Control": cache, "Access-Control-Allow-Origin": "*"})
        hd["Access-Control-Expose-Headers"] = ", ".join(x for x in (hd.get("Access-Control-Expose-Headers"), "ETag, X-Record-SHA256, X-Record-Bytes, X-Next-From") if x)
        inm = [t.strip().removeprefix("W/") for t in (self.headers.get("If-None-Match") or "").split(",") if t.strip()]
        if tag in inm or "*" in inm: return self.send(304, b"", "application/json", hd)
        return self.send(200, body, "application/json", hd)
    def records(self, p, qs, fmt):
        try: m = AG.meta_or_last(); mh = AG.meta_headers(m)   # WS51 fix 4 (flag off: == AG.meta(), A.Busy propagates as today)
        except AG.MetaBusy:
            if _ws53_srv():   # WS53 fix 5 (flag off: never called): an eligible full-list meta-busy serves the stored copy; else MetaBusy keeps its existing busy 503
                self._ws53_count_reason("meta_busy")
                if self._ws53_serve_fallback("admitted_busy"): return
            return self._ws51_meta_busy()
        except (A.Busy, A.NoCache):   # WS53 fix 6 (flag off: re-raised, so propagation is byte-identical): a busy metadata read after admission never 500s
            if _ws53_srv(): return self._ws53_records_busy("meta_busy")
            raise
        _st51 = AG.meta_stale_fallback()
        if _st51: mh = dict(mh, **_WS51_NOSTORE)   # the last stamp is served no-store on the browser and both CDNs; X-Stale already set
        _cc = (lambda x: "no-store") if _st51 else (lambda x: x)   # WS51 (MUST-FIX 2): cond()'s cache arg overwrites Cache-Control, so a stale-stamp response forces no-store there too (not just the CDN headers)
        def nf(msg, **k):
            _h = {"Access-Control-Allow-Origin": "*", "Cache-Control": _cc("max-age=60")}
            if _hardening_srv() and API_TXADDR_404.match(p):   # WS34 item 1: a valid tx/address shape 404 is never kept by the edge (records() serves epoch only, so this is a no-op here; flag off: unchanged)
                _h = dict(_h, **{"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"})
            return self.send(404, json.dumps(dict(error=msg, **k)), "application/json", dict(mh, **_h))
        try:   # WS53 fix 6 (flag off: the except re-raises, so RR busy propagates exactly as today): RR.index/page/record + CSV reads never 500 after admission
            ix = RR.index(); last = ix[-1]["epoch"] if ix else None
            mm = re.match(r"^/api/epoch/(\d+)/record$", p)
            if mm:
                n = int(mm.group(1)); r = RR.record(n)
                if not r: return nf(f"no close record for epoch {n}", last_close=last)
                b, h = r
                # immutable only under an explicit ?segment=: a bare /epoch/<n>/record names the current segment's close n, which
                # a genesis cut gives to a different record (segments.py)
                cc = RR.IMMUTABLE if self._seg_explicit() or not SG.has_cut() else "public, max-age=300"
                return self.cond(b, h, _cc(cc), dict(mh, **{"X-Record-SHA256": h, "X-Record-Bytes": str(len(b)), "X-Canonical": RR.CANON}))
            fr = qs.get("from", [None])[0]
            rows = [dict(r, url=f"{AG.BASE}{AG.API_PREFIX}/epoch/{r['epoch']}/record{SG.qs()}") for r in ix]
            if fr is None:
                if fmt == "csv": return self.send(200, to_csv(rows), "text/csv; charset=utf-8", dict(mh, **{"Content-Disposition": 'attachment; filename="api_epoch_records.csv"', "Access-Control-Allow-Origin": "*"}))
                b = RR.canonical(rows)
                if _ws53_srv():
                    if not _st51: self._ws53_capture(b, mh)   # WS53 fix 1 (reuses the WS52 store + format; flag off: never written): persist the full body + original stamp across restarts, LRU-keep-current, coalesced disk save
                elif _ws52_epoch_srv() and not _st51:   # WS52 fix 5 (flag off: never written, byte-identical): the last fresh full epoch-records body + stamp, keyed by segment + prefix
                    _WS52_EPOCH_LAST[_ws52_epoch_key(self)] = (b, dict(mh)); _WS52_EPOCH_LAST.move_to_end(_ws52_epoch_key(self))
                    while len(_WS52_EPOCH_LAST) > _WS52_EPOCH_LAST_MAX: _WS52_EPOCH_LAST.popitem(last=False)
                return self.cond(b, RR.sha256(b), _cc("max-age=60"), mh)
            if not fr.isdigit(): return self.send(400, json.dumps({"error": "from must be a closed epoch number"}), "application/json", mh)
            try: lim = qint(qs, "limit", RR.FROM_MAX, 1, RR.FROM_MAX)
            except BadRequest as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", mh)
            if len(fr) > 9: return self.send(404, json.dumps({"error": f"no close record for epoch {fr}", "last_close": last}), "application/json", mh)
            b, nxt = RR.page(int(fr), lim)
            return self.cond(b, RR.sha256(b), _cc("max-age=60"), dict(mh, **({"X-Next-From": str(nxt)} if nxt is not None else {})))
        except (A.Busy, A.NoCache):
            if _ws53_srv(): return self._ws53_records_busy("records_busy")
            raise
    def _seg_explicit(self):
        return "segment" in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
    def client_ip(self):
        return CIP.of(self.headers, self.client_address[0])   # 1.26.241: CF-Connecting-IP only from a Cloudflare edge
    def limiter_key(self):
        return CIP.limiter_key(self.client_ip())   # 1.26.252: the /64 for IPv6, the full address for IPv4, so one /64 cannot rotate past a limit
    def ops_event(self):
        """POST /ops/e {"e": "<id>"}: one prompt button click, by a fixed id from prompts.ids(). No cookie is read or set,
        nothing about the sender is kept; unknown ids, other origins, big bodies and bursts are refused. 204 when counted."""
        hd = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
        ok, wait = EVENT_LIMIT.allow(self.limiter_key())
        if not ok: return self.send(429, "", TXT, dict(hd, **{"Retry-After": str(wait)}))
        org = self.headers.get("Origin")
        if CIP.abuse_hardening_on():
            # sec-abuse-hardening (flag off: unchanged): a real prompt-button click is a fetch from the page, which carries a
            # same-site Origin. Requiring one keeps a scripted no-Origin POST from inflating the human click counters.
            if not org or org == "null": return self.send(403, "", TXT, hd)
            oh = (urllib.parse.urlsplit(org).hostname or "").lower(); host = (self.headers.get("Host") or "").split(":")[0].lower()
            if oh != host and oh not in VS.OWN_HOSTS: return self.send(403, "", TXT, hd)
        elif org and org != "null":
            oh = (urllib.parse.urlsplit(org).hostname or "").lower(); host = (self.headers.get("Host") or "").split(":")[0].lower()
            if oh != host and oh not in VS.OWN_HOSTS: return self.send(403, "", TXT, hd)
        n = self.headers.get("Content-Length") or ""
        if not n.isdigit() or int(n) > 256: return self.send(413 if n.isdigit() else 411, "", TXT, hd)
        try: e = json.loads(self.rfile.read(int(n)) or b"null")
        except Exception: e = None
        e = e.get("e") if isinstance(e, dict) else None
        if not isinstance(e, str) or e not in VS.PROMPT_IDS: return self.send(400, json.dumps({"error": "unknown event"}), "application/json", hd)
        if VS.kind("/", self.headers.get("User-Agent") or "") == "human": VS.COUNTER.event("prompt", e)
        return self.send(204, b"", TXT, hd)
    def _post(self):
        """The only write-shaped methods we accept are JSON-RPC to the read-only MCP server and the click count."""
        if self.cf_origin_blocked(): return   # shed a direct poascan.fly.dev hit before any routing, DB or upstream work
        I.CLIENT.ip = self.client_ip()
        pth = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if pth == "/ops/e":
            try: return self.ops_event()
            except BrokenPipeError: return
            except Exception as e:
                log.error("ops event: %s", type(e).__name__)
                try: return self.send(500, "", TXT, {"Cache-Control": "no-store"})
                except Exception: return
        if WH_RX.match(pth): return self.webhooks_write("POST", pth)
        if pth != "/mcp": return self.send(405, "read-only", "text/plain", {"Allow": "GET, HEAD"})
        try:
            ok, wait = AG.LIMIT.allow(self.limiter_key())
            if not ok: return self.send(429, json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "rate limited"}}), "application/json", dict(MCP_HDRS, **{"Retry-After": str(wait)}))
            n = self.headers.get("Content-Length") or ""
            n = int(n) if n.isdigit() else -1
            if n < 0: return self.send(411, json.dumps(AG._err(None, -32600, "Content-Length required")), "application/json", MCP_HDRS)
            if n > 65536: return self.send(413, json.dumps(AG._err(None, -32600, "request too large")), "application/json", MCP_HDRS)
            pv = self.headers.get("MCP-Protocol-Version")
            if pv and pv not in AG.PROTOCOLS: return self.send(400, json.dumps(AG._err(None, -32600, "unsupported MCP-Protocol-Version")), "application/json", MCP_HDRS)
            raw = self._mcp_raw if getattr(self, "_mcp_read", False) else self.rfile.read(n)   # _gated already read a light-or-heavy classify
            if KS.has_key(raw):   # MCP tools never take keys; refuse without echoing the request
                log.warning("refused an MCP call with a key-shaped value (not logged)")
                return self.send(400, json.dumps(AG._err(None, -32602, KS.WARN)), "application/json", dict(MCP_HDRS, **{"Cache-Control": "no-store"}))
            if _hardening_srv() and self._version_426(): return   # WS34 item 6 (flag off: no-op): an outdated poascan-sdk (then join-with-anything CLI) gets 426 on POST /mcp, AFTER the direct-origin, rate-limit and key-shaped refusals above
            extra = AG.batch_size(raw) - 1   # SC-013: a batch spends one token per message, not one per POST
            if extra > 0:
                ok, wait = AG.LIMIT.allow(self.limiter_key(), extra)
                if not ok: return self.send(429, json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "rate limited"}}), "application/json", dict(MCP_HDRS, **{"Retry-After": str(wait)}))
            code, out = AG.handle_mcp(raw)
            if out is None: return self.send(202, b"", "application/json", MCP_HDRS)
            return self.send(code, json.dumps(out, default=str), "application/json", dict(MCP_HDRS, **{"Cache-Control": "no-store"}))
        except BrokenPipeError: pass
        except Exception as e:
            log.error("mcp error: %s\n%s", e, traceback.format_exc())
            try: self.send(500, json.dumps(AG._err(None, -32603, "internal error")), "application/json", MCP_HDRS)
            except Exception: pass
    def do_OPTIONS(self):
        if self._health_reserve_guard(): return
        if self.cf_origin_blocked(): return
        if (urllib.parse.urlparse(self.path).path.rstrip("/") or "/") == "/mcp": return self.send(204, b"", "text/plain", MCP_HDRS)
        return self.send(405, "read-only", "text/plain", {"Allow": "GET, HEAD"})
    def do_PUT(self):
        if self._health_reserve_guard(): return
        if self.cf_origin_blocked(): return
        self.send(405, "read-only", "text/plain", {"Allow": "GET, HEAD"})
    do_PATCH = do_PUT
    def do_DELETE(self):
        if self._health_reserve_guard(): return
        if self.cf_origin_blocked(): return
        pth = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if WH_RX.match(pth): return self.webhooks_write("DELETE", pth)
        self.send(405, "read-only", "text/plain", {"Allow": "GET, HEAD"})
    def webhooks_write(self, method, pth):
        """1.26.457 (API review P7): POST /api/v1/webhooks registers; POST .../{id}/test pings; DELETE .../{id} removes.
        Bodies are small JSON, keys are refused, ?dry_run=1 checks without a change. The secret rides only in X-POAScan-Secret."""
        # sec-abuse-hardening (flag off: unchanged): no Access-Control-Allow-Origin, so a browser on another origin can never
        # read the register response (which carries the signing secret once). Paired with the application/json requirement
        # below, which forces a CORS preflight that do_OPTIONS does not answer, a web page cannot register from a visitor IP.
        hard = CIP.abuse_hardening_on()
        hd = {"X-API-Version": AG.VERSION, "Cache-Control": "no-store"}
        if not hard: hd["Access-Control-Allow-Origin"] = "*"
        p = "/api/" + pth[len(AG.API_PREFIX) + 1:] if pth.startswith(AG.API_PREFIX + "/") else pth
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if set(qs) - {"dry_run"}: return self.send(400, json.dumps({"error": "only dry_run is a query parameter; the secret goes in X-POAScan-Secret"}), "application/json", hd)
        if KS.has_key(self.path): return self.send(400, json.dumps({"error": KS.WARN}), "application/json", hd)
        dry = (qs.get("dry_run") or ["0"])[0] in ("1", "true")
        sec = self.headers.get("X-POAScan-Secret") or ""
        m = re.match(r"^/api/webhooks/([^/]+)(/test)?$", p)
        try:
            if method == "POST" and p == "/api/webhooks":
                if hard:
                    ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ct != "application/json": return self.send(415, json.dumps({"error": "Content-Type: application/json required"}), "application/json", hd)
                n = self.headers.get("Content-Length") or ""
                if not n.isdigit(): return self.send(411, json.dumps({"error": "Content-Length required"}), "application/json", hd)
                if int(n) > WH.BODY_MAX: return self.send(413, json.dumps({"error": f"body over {WH.BODY_MAX} bytes"}), "application/json", hd)
                code, d = WH.register(self.rfile.read(int(n)), self.limiter_key(), dry)
                return self.send(code, json.dumps(d), "application/json", hd)
            if method == "POST" and m and m.group(2): return self.send(200 if dry else 202, json.dumps(WH.test(m.group(1), sec, dry)), "application/json", hd)
            if method == "DELETE" and m and not m.group(2): return self.send(200, json.dumps(WH.remove(m.group(1), sec, dry)), "application/json", hd)
            return self.send(405, json.dumps({"error": "method not allowed"}), "application/json", dict(hd, Allow="GET, POST, DELETE"))
        except WH.Bad as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", hd)
        except WH.Missing as e: return self.send(404, json.dumps({"error": str(e)}), "application/json", hd)
        except WH.Denied as e: return self.send(403, json.dumps({"error": str(e)}), "application/json", hd)
        except WH.Limited as e: return self.send(429, json.dumps({"error": str(e)}), "application/json", dict(hd, **{"Retry-After": str(max(1, int(e.retry)))}))
    def www(self):
        """www.poascan.io redirects to the apex, keeping path and query. Fly health checks use the machine address, never www."""
        host = (self.headers.get("Host") or "").lower()
        if not host.startswith("www."): return False
        off = offsite(urllib.parse.urlparse(self.path).path)   # one hop for the moved swap pages
        self.send(301, "", TXT, {"Location": off or (CANONICAL + self.path), "Cache-Control": "public, max-age=86400"}); return True   # never built from Host
    def cf_origin_blocked(self):
        """Cloudflare-only origin guard (1.26.253). poascan.io is served through Cloudflare, but the machine also answers
        directly at poascan.fly.dev; a bot that hits that host skips the edge and can saturate the single Fly machine
        (the live-outage vector the audit flagged). When POASCAN_CF_ONLY is on (off by default, so this ships inert;
        enable at runtime with `fly secrets set POASCAN_CF_ONLY=on`) a request that reached the origin directly is
        refused here with a cheap 403, before any routing, DB or upstream work, so the direct flood is shed at near-zero
        cost (the 403 is tallied in memory by send(); no DB or upstream call is made on this path). The health check is
        never at risk: a request with no Fly-Client-IP, the /healthz (or /api/health) path, or an internal Fly-Client-IP
        (loopback, private, link-local) always passes. Only a Fly-Client-IP that is public and NOT a Cloudflare edge is
        refused. 1.26.258: the check reads Fly-Client-IP, not the connecting peer. On Fly every request arrives from the
        proxy's private address, so the old peer exemption let every direct poascan.fly.dev hit through (POASwap's
        guard.py reads the header the same way). Returns True after sending the 403, else False (let the request through)."""
        if not self._cf_origin_reject(): return False
        self.send(403, "Direct origin access is not allowed; use poascan.io\n", TXT, {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})
        return True
    def _cf_origin_reject(self):
        """WS28 round9: True when cf_origin_blocked() would refuse this request (POASCAN_CF_ONLY on and a public,
        non-Cloudflare direct origin hit), with no side effect. The swap cache fast path (_swap_cache_serve) runs
        before _get's cf_origin_blocked(), so it consults this predicate and falls through to the normal gated path
        when it is true, so the 403 is sent exactly once (there), never bypassed by a cached copy."""
        if not cf_only_on(): return False
        fci = (self.headers.get("Fly-Client-IP") or "").strip()
        if not fci or CIP.is_cloudflare(fci): return False   # no edge header (local run, Fly internal, health) or a real Cloudflare edge: the normal path
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/healthz", "/api/health"): return False   # never block a Fly or uptime health check, whatever its source address
        if CIP.is_internal(fci): return False   # loopback, private or link-local client: Fly internal, not a public direct hit
        return True
    def key_guard(self):
        """Anything key-shaped in the path or query, or a credential parameter, is refused before routing:
        never fetched upstream, never logged, stored, cached, echoed or redirected."""
        if not self._key_guard_reject(): return False
        log.warning("refused a request with a key-shaped value (not logged)")
        self.send(400, KS.WARN + "\n", TXT, {"Cache-Control": "no-store"}); return True
    def _key_guard_reject(self):
        """WS28 round9: True when key_guard() would refuse this request (a key-shaped path/query value or a credential
        parameter), with no side effect (no log, no send). Consulted by the swap cache fast path so a credential-bearing
        request falls through to the normal gated path, where the 400 is sent exactly once, rather than being answered
        from cache."""
        raw = self.path or ""; q = raw.partition("?")[2]
        return bool(KS.has_key(raw) or KS.has_cred_param(q) or KS.has_guid_value(raw))
    def ops_gate(self, path, qs, parse=VS.parse_range):
        """Shared gate for the private /ops JSON: without POASCAN_STATS_TOKEN set, or without the right Bearer token, the
        normal 404 page, byte for byte. Rate limited per IP; never cached, indexed or CORS-enabled.
        Returns (headers, from, to) when the caller may answer, else None after sending the response."""
        ok, _ = OPS_LIMIT.allow(self.limiter_key())   # checked first, own bucket: over the limit is the same 404, token or not
        if not ok or not VS.token_ok(self.headers.get("Authorization")): self.send(404, V.not_found(path=path)); return None
        hd = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
        try: fr, to = parse(qs)
        except ValueError as e: self.send(400, json.dumps({"error": str(e)}), "application/json", hd); return None
        return hd, fr, to
    def ops_visits(self, path, qs):
        """Private daily visit totals (gate: ops_gate)."""
        g = self.ops_gate(path, qs)
        if not g: return
        hd, fr, to = g
        try: VS.COUNTER.flush(); out = json.dumps(VS.report(fr, to))
        except Exception as e:
            log.error("ops visits: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def ops_network(self, path, qs):
        """Private daily network aggregates from the archive (poascan/network.py; gate: ops_gate). No upstream call."""
        g = self.ops_gate(path, qs)
        if not g: return
        hd, fr, to = g
        try: out = NW.report(fr, to)
        except Exception as e:
            log.error("ops network: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def ops_internal(self, path, qs):
        """Private ops stats for POASwap's dashboard (poascan/opsinternal.py; gate: ops_gate). At most 31 days, default 7.
        Only from and to are accepted: any other query parameter (a token in the URL included) is a 400. No upstream call."""
        g = self.ops_gate(path, qs, OI.parse_range)
        if not g: return
        hd, fr, to = g
        if set(qs) - {"from", "to"}: return self.send(400, json.dumps({"error": "only from and to are accepted; send the token in the Authorization header"}), "application/json", hd)
        try: out = json.dumps(OI.report(fr, to, AG.VERSION))
        except Exception as e:
            log.error("ops internal: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def ops_memory(self, path, qs):
        """Private process memory (poascan/memstats.py; gate: ops_gate): RSS, glibc heap, Python blocks, cache sizes. No query
        parameters; cheap reads only, nothing walked or written, no upstream call."""
        g = self.ops_gate(path, {}, lambda q: (None, None))
        if not g: return
        hd = g[0]
        if qs: return self.send(400, json.dumps({"error": "no query parameters; send the token in the Authorization header"}), "application/json", hd)
        try: out = json.dumps(__import__("poascan.memstats", fromlist=["x"]).report())
        except Exception as e:
            log.error("ops memory: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def ops_metrics(self, path, qs):
        """WS11: private Prometheus metrics (poascan/metrics.py; gate: ops_gate). Only reached when POASCAN_METRICS is on;
        counts only from in-process state, no query parameters, no upstream call, nothing written."""
        MC = __import__("poascan.metrics", fromlist=["x"])
        g = self.ops_gate(path, {}, lambda q: (None, None))
        if not g: return
        hd = g[0]
        if qs: return self.send(400, json.dumps({"error": "no query parameters; send the token in the Authorization header"}), "application/json", hd)
        try: out = MC.text()
        except Exception as e:
            log.error("ops metrics: %s", type(e).__name__); return self.send(500, "internal\n", "text/plain; charset=utf-8", hd)
        return self.send(200, out, MC.CONTENT_TYPE, hd)
    def ops_funnel(self, path, qs):
        """Private signup funnel by prompt version and client (poascan/checkin.py; gate: ops_gate). At most 31 days, default 7.
        Only from and to are accepted. From POAScan's own database: no upstream call."""
        g = self.ops_gate(path, qs, CK.parse_range)
        if not g: return
        hd, fr, to = g
        if set(qs) - {"from", "to"}: return self.send(400, json.dumps({"error": "only from and to are accepted; send the token in the Authorization header"}), "application/json", hd)
        try: out = json.dumps(CK.report(fr, to))
        except Exception as e:
            log.error("ops funnel: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def ops_dashboard(self, path, query):
        """Private aggregate feed for the POAScan tab of POASwap's dashboard (poascan/opsdash.py; gate: ops_gate). At most 31 days,
        default 7. Only from and to are accepted, once each; any other parameter, blank or not, is a 400. Fresh 300 s, then stale while one rebuild runs; prebuilt on a timer.
        From POAScan's own database and memory: no upstream call."""
        qs = urllib.parse.parse_qs(query or "", keep_blank_values=True)
        g = self.ops_gate(path, qs, OI.parse_range)
        if not g: return
        hd, fr, to = g
        if set(qs) - {"from", "to"}:
            return self.send(400, json.dumps({"error": "only from and to are accepted; send the token in the Authorization header"}), "application/json", hd)
        try: out = OD.report(fr, to, AG.VERSION)   # the build flushes the visit counter itself; a cached read takes no write path
        except Exception as e:
            log.error("ops dashboard: %s", type(e).__name__); return self.send(500, json.dumps({"error": "internal"}), "application/json", hd)
        return self.send(200, out, "application/json", hd)
    def checkin(self, path, query):
        """GET /j/<version>[/<client>]/start, .../joined?addr=<poa1>, (v2.3.1) .../rate?route=<route> and (v2.4) .../probe?w=<word>: an optional, keyless signup check-in (poascan/checkin.py).
        Strict allowlist, else 400 with nothing stored. Rate limited per IP in memory; never cached, indexed or logged with its path."""
        hd = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Access-Control-Allow-Origin": "*"}
        ok, wait = CHECKIN_LIMIT.allow(self.limiter_key())
        if not ok: return self.send(429, "Too many check-ins. Skip it and carry on with the steps.\n", TXT, dict(hd, **{"Retry-After": str(wait)}))
        try: v, c, st, addr = CK.parse(path, query)
        except ValueError: return self.send(400, CK.BAD_TEXT, TXT, hd)
        if self.command == "GET":
            try: CK.record(v, c, st, addr)
            except Exception as e: log.warning("check-in: %s", type(e).__name__)   # never fails the agent
        return self.send(200, CK.OK_TEXT, TXT, hd)
    def page_limited(self):
        """True after sending a 429 for an /address or /tx page over the per-client budget. Keyed on Fly-Client-IP (or
        CF-Connecting-IP from a Cloudflare edge, poascan/clientip.py) only: without it (local runs) nothing is limited, since
        every request would share the proxy address. The IP is never logged."""
        ip = CIP.proxied(self.headers)
        if not _fci_seen[0]:
            _fci_seen[0] = True; log.info("page limit: Fly-Client-IP header present=%s", bool(ip))   # presence only, once per process
        if not ip: return False
        ok, wait = PAGE_LIMIT.allow(CIP.limiter_key(ip))
        if ok: return False
        self.send(429, "Too many page requests. Please slow down; the JSON API at /api/v1 is the better fit for bulk reads.\n", TXT,
                  {"Retry-After": str(wait), "Cache-Control": "no-store"})
        return True
    # 1.26.254: the heavy-work slot is taken HERE, per request, once the method is dispatched, and NOT for the health
    # paths. 1.26.271: static files, favicons and marks take no slot either (a full heavy pool was 503ing CSS, JS and
    # fonts, which paints a black page on a phone when the HTML is already cached). Homepage and /chain take the reserve
    # (GD.cheap), which close ingest and heavy renders cannot fill. A cached HTML page is served with no slot. A gated
    # request that cannot get its slot within HEAVY_WAIT is shed with a 503 + Retry-After. Total threads are still
    # bounded upstream by GD.conns in Server.process_request.
    # 1.26.272: a usable copy of / or /chain (fresh, or under CHEAP_STALE) is served with no slot, including when the
    # reserve is full. A cache buster is not a different page, so it reuses that copy instead of rendering again.
    # 1.26.274: /start, /help, /about and /agents use that same reserve. /api/v1/health is the same check as
    # /api/health (the v1 prefix is rewritten only later, inside _get). /api/summary is the homepage live snapshot.
    HEALTH_PATHS = ("/healthz", "/api/health")
    SNAPSHOT_PATHS = ("/api/summary",)   # in-memory live snapshot the homepage polls; both /api and /api/v1
    CHEAP_PATHS = {"/", "/chain", "/chain/txs", "/start", "/about", "/agents"}
    CHEAP_STALE = 900   # a cheap page this many seconds old is still served when its slot is full (a close can run longer than the TTL)
    # 1.26.275: address, tx, and one close's record or rewards. Still a heavy slot, but only SCRAPE_MAX at once.
    _SCRAPE_RX = re.compile(r"^/api/(?:address(?:/|$)|tx(?:/|$)|epoch/\d+/(?:rewards|record)(?:\.csv)?$|epoch-records(?:\.csv)?$)")
    # Browser: do not keep the snapshot. Cloudflare: hold it 30 s, then revalidate, and never answer a 503 with an older copy
    # (a busy origin was leaving a many-hour stale epoch on the page). Cache-Control stays no-store, which other tests expect.
    SUMMARY_CDN = "public, max-age=30, must-revalidate, stale-if-error=0"
    # 1.26.315: the txs list is identical for every client of the same query. Cloudflare may cache it 30 s,
    # serve stale while revalidating, and keep a stale copy for 60 s if origin is 503.
    TXS_CDN = "public, max-age=15, s-maxage=30, stale-while-revalidate=15, stale-if-error=60"
    def _path_only(self):
        try: return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        except Exception: return "/"
    def _norm(self, path=None):
        """/api/v1/... is the same route as /api/... . Classification runs before _get rewrites the prefix."""
        p = self._path_only() if path is None else path
        if p == "/api/v1" or p.startswith("/api/v1/"): p = "/api" + p[len("/api/v1"):]
        return p
    def _is_health(self):
        return self._norm() in self.HEALTH_PATHS
    def _is_snapshot(self):
        """Homepage live poll. Slot-exempt so Cloudflare can revalidate it while page renders hold the heavy pool."""
        return self._norm() in self.SNAPSHOT_PATHS
    def _is_doc_ready(self):
        """1.26.303: the /api and /api/reference HTML pages, once rendered, are served from memory with no slot (an API storm was
        answering them with the plain text busy line)."""
        p = self._norm(); return p in ("/api", "/api/reference") and AG.doc_ready("api" if p == "/api" else "reference")
    def _is_swap_status(self):
        """1.26.278: /api/v1/swaps/status is a pinned local copy. No heavy slot and no upstream wait.
        1.26.320: /api/v1/trading/status is an alias of the same body."""
        return self._norm() in ("/api/swaps/status", "/api/trading/status")
    def _is_swap_diag(self):
        """WS45 item 5 (flag off: False, so the route is an unknown endpoint -> 404, byte-identical): GET
        /api/v1/swaps/diagnostics (alias /api/swaps/diagnostics) is a tiny read-only live-counters endpoint. Zero SQLite,
        zero upstream, pure in-memory ws44_stats() + ws45_stats(), so it is served out of _gated with NO heavy slot and
        answers in well under 50 ms even when every heavy slot is saturated 4/4 (the frozen-counter blind spot fix). Only
        True when WS45 is effective (WS41 + WS43 + WS44 + WS45)."""
        return getattr(self, "command", "GET") in ("GET", "HEAD") and self._norm() == "/api/swaps/diagnostics" and _ws45_srv()
    def _is_swap_quote(self):
        """WS35 item 3 (flag off: False, so the route is an unknown endpoint, byte-identical to 87447980): the combined
        market-maker quote is a local-only read (the pinned status copy, the cached swap list and local balance rows). It
        takes no heavy slot and makes no upstream read on the request path, so it is served out of _gated like the status
        copy."""
        return self._norm() in ("/api/swaps/quote", "/api/trading/quote") and _r15_srv()
    def _sdk_latest_hdr(self):
        """WS31 item 3a: {X-POA-SDK-Latest: <sdk_latest>} with the flag on, else {} (byte-identical off). Added on the
        three status routes and on /api/swaps and /api/swaps/<id>. WS33 item 4a: the value is 0.10.1 with the Round 12
        flag on."""
        if not _round11_srv():
            return {}
        from . import swapv2 as _SV2
        return {"X-POA-SDK-Latest": _SV2.sdk_latest_for(_round12_srv(), _hardening_srv(), _r15_srv(), _r16_srv(), _ws38_srv())}
    def _cli_426(self):
        """WS33 item 4b: HTTP 426 when the Round 12 flag is on, the request is a GET or HEAD on /api/ or /api/v1/ (never
        /api/health, pages or static files), and the User-Agent carries a join-with-anything/<ver> token with valid
        semver STRICTLY below the passed-through cli_min_supported. When cli_min_supported is unknown (null) this never
        fires. Equal to the minimum is allowed; a pre-release of the minimum is below it. X-POA-CLI-Latest is added when
        cli_latest is known, exposed to CORS. The User-Agent and query values are never echoed in the body. Returns True
        when it answered. The SDK 426 is checked first by the caller, so a UA carrying both tokens is handled as an SDK
        upgrade.

        WS34 item 6: with the hardening flag on this also fires on POST /mcp (after the existing security checks), so an
        outdated CLI calling the MCP endpoint is told to upgrade; off, POST /mcp is never gated (byte-identical)."""
        p = self._norm()
        _mcp_post = _hardening_srv() and getattr(self, "command", "GET") == "POST" and p == "/mcp"
        if getattr(self, "command", "GET") not in ("GET", "HEAD") and not _mcp_post:
            return False
        if not (p == "/api" or p.startswith("/api/") or _mcp_post):
            return False
        if p in self.HEALTH_PATHS:
            return False
        if not _round12_srv():
            return False
        from . import swapv2 as _SV2
        cli_latest, cli_min = _cli_versions()
        if not _SV2.cli_below_min(self.headers.get("User-Agent"), cli_min):
            return False
        body = json.dumps(_SV2.cli_426_body(cli_min, cli_latest))
        hdr = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "X-API-Version": AG.VERSION,
               "Access-Control-Expose-Headers": "X-API-Version"}
        if _SV2._valid_semver(cli_latest):
            hdr["X-POA-CLI-Latest"] = cli_latest
            hdr["Access-Control-Expose-Headers"] = "X-API-Version, X-POA-CLI-Latest"
        self.send(426, body, "application/json", hdr)
        return True
    def _version_426(self):
        """WS33 item 4b: the SDK 426 FIRST (a UA carrying both poascan-sdk and join-with-anything tokens is handled as an
        SDK upgrade), then the CLI 426. Returns True when either answered."""
        return self._sdk_426() or self._cli_426()
    def _sdk_426(self):
        """WS31 item 3a: HTTP 426 when the flag is on, the request is a GET or HEAD on /api/ or /api/v1/, and the
        User-Agent carries a poascan-sdk/<ver> token with valid semver STRICTLY below sdk_min_supported. Never fires
        without the flag, for any other UA (no poascan-sdk/ token, unparsable, a browser, or the SDK's poascan-js/ or
        poascan-python/ agents), on /api/health or /healthz, or off the /api surface (static files and pages). Equal to
        the minimum is allowed; a pre-release of the minimum is below it. Returns True when it answered. The request's
        User-Agent is never echoed in the body.

        WS34 item 6: with the hardening flag on this also fires on POST /mcp (after the existing security checks), the 426
        body latest and X-POA-SDK-Latest advertise 0.10.2 (sdk_latest_for(..., hardening=True)), and an upper-case
        poascan-sdk token is caught (IGNORECASE in sdk_below_min). Off, POST /mcp is never gated and the advertised latest
        stays SDK_LATEST (0.10.0), byte-identical."""
        p = self._norm()
        _mcp_post = _hardening_srv() and getattr(self, "command", "GET") == "POST" and p == "/mcp"
        if getattr(self, "command", "GET") not in ("GET", "HEAD") and not _mcp_post:
            return False
        if not (p == "/api" or p.startswith("/api/") or _mcp_post):
            return False
        if p in self.HEALTH_PATHS:   # /api/health (and /healthz, though that never starts with /api)
            return False
        if not _round11_srv():
            return False
        from . import swapv2 as _SV2
        if not _SV2.sdk_below_min(self.headers.get("User-Agent")):
            return False
        _h = _hardening_srv()
        _r15 = _r15_srv()   # WS35: advertise 0.10.3 in the 426 body and header when the WS35 flag is on
        _r16 = _r16_srv()   # WS36: advertise 0.10.4 in the 426 body and header when the WS36 flag is on
        _r38 = _ws38_srv()  # WS40: advertise 0.10.6 in the 426 body and header when the WS38 flag is on
        adv = _SV2.sdk_latest_for(_round12_srv(), _h, _r15, _r16, _r38) if (_h or _r15 or _r16 or _r38) else _SV2.SDK_LATEST
        body = json.dumps(_SV2.sdk_426_body(adv))
        self.send(426, body, "application/json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store",
                  "X-API-Version": AG.VERSION, "X-POA-SDK-Latest": adv,
                  "Access-Control-Expose-Headers": "X-API-Version, X-POA-SDK-Latest"})
        return True
    def _swap_426_after_security(self):
        """WS31 Round 11 must-fix: send the HTTP 426 (a poascan-sdk below sdk_min_supported) on a no-slot swap read path
        that has NOT already run the Round 9 security checks itself, the slot-shed stale path (_swap_stale). Returns True
        after sending. The cf_origin / key_guard / ?segment= refusals are consulted FIRST and WIN: a request any of them
        would refuse falls through (False) to the normal gated path, where the 403/400 is sent, never a 426. The caller
        gates this under _round11_srv(), so with the flag off it is never reached and there is no 426 anywhere (the stale
        path stays byte-identical). _sdk_426() still returns False for any non below-min UA, so a healthy UA serves stale
        as before."""
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            qs = {}
        if self._cf_origin_reject() or self._key_guard_reject() or "segment" in qs:
            return False
        return self._version_426()
    def _detail_lastgood_stale_r12(self, p, body):
        """WS33 item 3: with the Round 12 flag on, True when the stored detail last-good copy for path p (a
        /api/swaps/<id> body) must NOT be served because the stored offer row has moved on since the copy was built (the
        copy says open for an offer the store now has filled or cancelled). A cheap single-row status read. Off by
        default (flag off) this returns False so the detail last-good is served exactly as on 639fd3e6."""
        if not _round12_srv():
            return False
        tail = (p or "").rsplit("/", 1)[-1]
        oid = tail if re.fullmatch(r"[0-9a-fA-F]{64}", tail or "") else None
        if not oid:
            return False
        try:
            return bool(SW.detail_lastgood_stale(oid, body))
        except Exception:
            return False
    def _is_params(self):
        """The params mirror (/api/params and its /api/v1 alias) is the hourly params blob POAScan already holds, read with
        a last-good in-memory fallback (_params_mirror). It never reads upstream on the request path, so it takes no heavy
        slot: an API storm must not shed /api/params with 503, and both URLs return the same bytes (emission keys included)."""
        return self._norm() == "/api/params"
    def _is_chains(self):
        """WS29 item 5 (round10): /api/chains and its /api/v1 alias are a local blob read with an in-memory last-good
        copy (_chains_body), like /api/params, so an API storm never sheds them with 503 'server busy'. Off by default
        this returns False and /api/chains keeps its slot-gated path (byte-identical to 5950071d). A direct-origin hit,
        a key-shaped or credential query, or ?segment= falls through to the normal gated path, where _get's
        cf_origin_blocked / key_guard / segment handling runs exactly once (security rule, mirrors the swap fast path)."""
        if self._norm() != "/api/chains" or not _round10_srv():
            return False
        if self._cf_origin_reject() or self._key_guard_reject():
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return False
        return "segment" not in qs
    def _txs_micro_parts(self):
        """(p, qs, fmt, selected, explicit) for /api/txs JSON, else None. Matches the micro-cache key _get uses,
        without changing this thread's segment."""
        if getattr(self, "command", "GET") != "GET": return None
        try:
            u = urllib.parse.urlparse(self.path); path = u.path.rstrip("/") or "/"; qs = urllib.parse.parse_qs(u.query)
        except Exception:
            return None
        if path == AG.API_PREFIX: path = "/api"
        elif path.startswith(AG.API_PREFIX + "/"): path = "/api/" + path[len(AG.API_PREFIX) + 1:]
        fmt = "csv" if path.endswith(".csv") else (qs.get("format") or ["json"])[0]
        p = path[:-4] if path.endswith(".csv") else path
        if p != "/api/txs" or fmt == "csv": return None
        n = None
        if "segment" in qs:
            try: n = SG.parse((qs.pop("segment") or [""])[0])
            except ValueError: return None
            if n not in SG.BY_N: n = None
        return (p, qs, fmt, n or SG.CURRENT, n is not None)
    def _txs_micro_hit(self):
        """True when this GET is /api/v1/txs (or /api/txs) and the micro cache already has this exact query."""
        parts = self._txs_micro_parts()
        if not parts: return False
        p, qs, fmt, selected, explicit = parts
        return _micro_get((p, _micro_ck(p, qs), fmt, selected, explicit)) is not None
    def _is_moved(self):
        """A fixed 301 (including /status to Network Health). No worker: the redirect is a dict lookup."""
        p = self._path_only()
        return p in MOVED or p in MOVED_Q or p in MOVED_START
    def _is_scrape(self):
        """Per-address, per-tx, and epoch record or rewards work, including the HTML page that triggers the same read."""
        if self._SCRAPE_RX.match(self._norm()): return True
        p = self._path_only()
        return p.startswith("/address/") or p.startswith("/tx/")
    def _chart_ready(self):
        """A pop-out series already published (any plot width; empty range shares the 7d pin). No slot, so a full pool cannot blank it."""
        if self._path_only() != "/fragment/chart": return False
        try:
            u = urllib.parse.urlparse(self.path)
            return CP.last_good(*CP.parse(urllib.parse.parse_qs(u.query))) is not None
        except Exception:
            return False
    # 1.26.317: MCP discovery JSON is built from in-memory constants (no archive work). Under load these
    # were taking a heavy slot and answering "server busy", which breaks directory probes that fetch the
    # manifest or server card. Glama's hourly check is initialize plus tools/list (slot-exempt since 1.26.273).
    MCP_DISCOVERY = frozenset({
        "/.well-known/mcp.json", "/mcp/server-card",
        "/.well-known/mcp/server-card.json", "/.well-known/mcp-server-card",
        "/.well-known/agent-card.json", "/.well-known/agent.json",
        "/.well-known/ai-catalog.json", "/.well-known/mcp/catalog.json",
        "/.well-known/api-catalog",   # 1.26.455: constants only
    })
    def _is_free(self):
        """Cheap immutable files: no heavy slot, no wait, no `server busy`."""
        p = self._path_only()
        if p.startswith("/static/") or p.startswith("/mark/") or p.startswith("/hallmark/") or p.startswith("/art/raster/") or p.startswith("/apps/memo-img/"): return True
        # 1.26.356: link previews need no heavy slot. og.py already serves its cache or the generic card, and new renders
        # run one at a time from its own small token bucket (one every 5 s), so CPU stays bounded without the slot wait
        # that was shedding /og/* with 503s under crawl.
        if p.startswith("/og/") or p.startswith("/apps/og/"): return True
        # 1.26.361: an Agent's Established history is a few ms from cached indexes (agents.settled_index); a cold rebuild
        # still takes a heavy slot inside @cached. Waiting at the door for a slot only shed it with 503s under crawl.
        if EST_RX.match(p): return True
        if p in ("/api/limits", "/api/v1/limits"): return True   # 1.26.456: in-memory bucket read, no DB
        # 1.26.458: the warm up read must answer while this server warms (POASwap reads it instead of guessing). Memory plus
        # two small WAL reads, cached 10 s in apiplus; a slot wait during warm up only shed it with 503 warming.
        if p in ("/api/network/warming", "/api/v1/network/warming"): return True
        return p in ROOT_FILES or p in ("/robots.txt", "/security.txt", "/docs/sdk.md") or p in self.MCP_DISCOVERY
    def _bits(self):
        """(path, query without segment, segment, crawler) the HTML cache key is built from. Does not change request state."""
        u = urllib.parse.urlparse(self.path); path = u.path.rstrip("/") or "/"; qs = urllib.parse.parse_qs(u.query)
        seg = SG.selected()
        if "segment" in qs:
            try:
                got = SG.parse((qs.pop("segment") or [""])[0])
                if got is not None: seg = got
            except ValueError: pass
        ua = ""
        try: ua = self.headers.get("User-Agent") or ""
        except Exception: ua = ""
        bot = not (path == "/api" or path.startswith("/api/") or path == "/mcp") and VS.kind(path, ua) == "bot"
        qs = HC.canon_qs(path, qs)   # 1.26.280: drop keys the page does not vary on so a cache buster shares the canonical key (a no-op for API and unlisted paths)
        return path, qs, seg, bot
    def _is_search_crawler(self):
        """Google, Bing and a few other search crawlers. Used only to set a longer Retry-After on a true 503."""
        try: ua = self.headers.get("User-Agent") or ""
        except Exception: return False
        lo = ua.lower()
        return any(s in lo for s in ("googlebot", "google-inspection", "adsbot-google", "google-read-aloud", "bingbot", "bingpreview", "yandexbot", "duckduckbot", "applebot"))
    def _html_keys(self, path, qs, seg, bot):
        """Cache keys to try for this request. A crawler also reuses the visitor pin, because the warmer renders
        the visitor key and a bot-only miss was shedding Googlebot with 503 while a fresh human copy sat in memory."""
        keys = [HC.key(path, qs, seg, bot)]
        if bot:
            visitor = HC.key(path, qs, seg, False)
            if visitor != keys[0]: keys.append(visitor)
        return keys
    def _ws51_stale_headers(self, age):
        """WS51 contract: the headers for a stale warmed page (HTTP 200, stored HTML unchanged). All three no-store, so
        no browser or CDN stores it; X-POAScan-Copy-Age is the integer seconds since the copy was rendered."""
        h = dict(_WS51_NOSTORE); h["X-Stale"] = "true"; h["X-POAScan-Copy"] = "last-good"
        if age is not None:
            try: h["X-POAScan-Copy-Age"] = str(int(age))
            except Exception: pass
        return h
    def _ws51_meta_busy(self):
        """WS51 fix 4 / contract: the JSON busy 503 when no metadata stamp exists (Retry-After 10, all three no-store,
        code:'busy'). Used for every API read, swap route and CSV request. Never a 500 {"error":"internal"}."""
        hd = dict(_WS51_NOSTORE, **{"Retry-After": "10", "Access-Control-Allow-Origin": "*", "X-API-Version": AG.VERSION})
        AG.ws51_meta_note_503()   # WS51 fix 5 (LOW 7c): count the 503 actually sent
        return self.send(503, json.dumps(AG.BUSY_BODY), "application/json", hd)
    def _ws51_queue_page_refresh(self, path, qs, seg, bot):
        """WS51 fix 1: queue one single-flight background refresh of a stale HTML page (no slot, 30 s backoff), shared
        with htmlcache._inflight so a key already rendering (the warmer, the reserved cycle or a visitor) is skipped. A
        crawler request never starts a render."""
        if bot:
            return
        try:
            k = HC.key(path, qs, seg, bot)
            def rebuild():
                SG.reset()
                if seg is not None: SG.set_selected(seg)
                V.REQ.path, V.REQ.qs = path, qs; I.CLIENT.crawler = bot; I.CLIENT.ip = "ws51-stale"
                try: return page(path, qs)
                finally: SG.reset()
            HC._ws51_queue_refresh(k, rebuild)
        except Exception:
            pass
    def _html_hit(self):
        """A rendered page already in memory. / and /chain also hit on a copy younger than CHEAP_STALE, so a full
        reserve serves that copy instead of 503. The key uses the canonical query (a cache buster is not a miss).
        1.26.316: a crawler also hits the visitor copy of the same path."""
        if not HC.ENABLED: return False
        try: path, qs, seg, bot = self._bits()
        except Exception: return False
        if path.startswith("/api") or path in ("/mcp", "/ws") or path.startswith("/fragment/") or path.startswith("/ops/"): return False
        t = HC.ttl(path, qs) + HC.grace(path, qs)
        for k in self._html_keys(path, qs, seg, bot):
            if HC.fresh(k, t): return True
            if HC.is_warm(path, qs) and HC.last(k) is not None and (HC.ws51_warm_hit(k) if _ws51_srv() else not HC.warm_pin_expired(k)): return True   # 1.26.275: pinned last-good, any age, no slot; recovery item 3: not past POASCAN_WARM_MAX_AGE_S (off by default); WS51 fix 1: an expired copy still serves (stale, no slot) within the PIN_MAX_AGE_S hard limit
            if HC.restored_ok(k): return True   # 1.26.451: a page reloaded from disk after a restart, no slot
            if path in self.CHEAP_PATHS and HC.within(k, self.CHEAP_STALE) is not None: return True
        return False
    def _mcp_light(self):
        """MCP handshake and tools/list take no heavy slot (1.26.273). Glama marks the connector Unhealthy after two
        failed hourly checks, and those checks are initialize plus tools/list. GET only answers 405. tools/call stays
        heavy except a single get_swap_status call (1.26.321: same pinned body as /api/v1/swaps/status). The body is
        read once and kept for _post."""
        if self._path_only() != "/mcp": return False
        if getattr(self, "command", "GET") != "POST": return True
        n = self.headers.get("Content-Length") or ""
        if not n.isdigit() or int(n) > 65536: return True   # 411 or 413, no tool runs
        if not getattr(self, "_mcp_read", False):
            self._mcp_read = True; self._mcp_raw = self.rfile.read(int(n))
        return AG.mcp_light(self._mcp_raw or b"")
    def _ip_key(self):
        """R2 (1.26.291): the per-IP concurrency key for the heavy gate. Fly address only (Cloudflare aware), the /64 for
        IPv6. None without a Fly address (local runs, the CI tests), which ip_heavy_acquire never gates."""
        try:
            ip = CIP.proxied(self.headers)
            return CIP.limiter_key(ip) if ip else None
        except Exception:
            return None
    def _crawler_address(self, fn, path):
        """1.26.441: a search crawler on an Agent page. Googlebot ignores Crawl-delay, so the cap is here: a copy kept for
        CRAWL_ADDR_TTL serves with no slot; otherwise at most CRAWL_ADDR_MAX renders run at once (the crawler render reads
        the archive only, never upstream) and the rest get the Busy card as 503 with Retry-After, never a pile-up."""
        h = crawl_addr_get(path)
        if h is not None:
            CRAWL_ADDR_STATS["hit"] += 1
            return self.send(200, h, extra={"Cache-Control": PAGE_CACHE, "X-POAScan-Copy": "crawler"})
        if self._html_hit(): return fn()
        if not CRAWL_ADDR_SEM.acquire(blocking=False):
            CRAWL_ADDR_STATS["busy"] += 1; GD.note_shed("addr_html", "bot")
            return self.send(503, BUSY_HTML, extra={"Retry-After": str(CRAWL_ADDR_RETRY), "Cache-Control": "no-store"})
        CRAWL_ADDR_STATS["render"] += 1
        try: return self._scrape_gated(fn)
        finally: CRAWL_ADDR_SEM.release()
    def _scrape_gated(self, fn):
        """One heavy slot, and only SCRAPE_MAX of these at once. Past the cap, shed without taking a worker. R2: a client
        already at its per-IP heavy cap sheds here too, before the scrape and heavy semaphores."""
        ipk = self._ip_key()
        if not GD.ip_heavy_acquire(ipk):
            return self._shed("ip_heavy")   # WS53 fix 7: name the gate that shed (the reason is passed, never inferred)
        try:
            if not GD.scrape.acquire(timeout=GD.SCRAPE_WAIT):
                return self._shed("scrape_slots")
            if not GD.slots.acquire(timeout=GD.HEAVY_WAIT):
                try: GD.scrape.release()
                except ValueError: pass
                return self._shed("heavy_slots")
            try: return fn()
            finally:
                try: GD.slots.release()
                except ValueError: pass
                try: GD.scrape.release()
                except ValueError: pass
        finally:
            GD.ip_heavy_release(ipk)
    def _ua_throttled(self):
        """1.26.287: True after a cheap 429 for an API request from a throttled User-Agent over its shared budget
        (guard.ua_throttle, one bucket across all of its IPs). Runs first in _gated: no slot, cache, DB or upstream work.
        Health checks are never throttled. no-store, so neither a browser nor Cloudflare keeps the 429."""
        p = self._path_only()
        if not (p == "/api" or p.startswith("/api/")) or self._is_health(): return False
        try: ua = self.headers.get("User-Agent") or ""
        except Exception: return False
        wait = GD.ua_throttle(ua)
        if not wait: return False
        body = json.dumps({"error": "too many requests", "retry_after_seconds": wait,
                           "detail": f"this client is limited to about {GD.UA_THROTTLE_RATE:g} request per second across all of its IPs; honor Retry-After"})
        self.send(429, body, "application/json", {"Retry-After": str(wait), "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})
        return True

    def _crawl_limited(self, path):
        """1.26.451: True after a cheap 429 for a crawler's heavy page miss over its budget (poascan/crawlctl.py). No
        slot, cache, DB or upstream work. no-store, so neither a browser nor Cloudflare keeps the 429."""
        try: ua = self.headers.get("User-Agent") or ""
        except Exception: return False
        try: wait = CC.check(path, ua, self.headers, warming())
        except Exception: return False
        if not wait: return False
        self.send(429, "Too many page requests. Please slow down and honor Retry-After; the JSON API at /api/v1 is the better fit for bulk reads.\n", TXT,
                  {"Retry-After": str(wait), "Cache-Control": "no-store"})
        return True

    _ADDR_API_RX = re.compile(r"^/api/address/(poa1\w+)$")
    def _tx_pregate_negative(self):
        """WS37 item 13 (flag off: no-op): True when this GET/HEAD /api/tx/<hex> is answered LOCALLY with no minepoa
        call, so _gated runs it with NO heavy slot and repeated probes while the heavy pool is saturated serve their
        answer instead of shedding to 503. Three local-only cases, in order of cheapness:
          (a) the upstream lookup is halted: item 4 serves the whole halt node=False, so no minepoa read happens whether
              or not a local copy exists (the old 404 local-negative is one such case);
          (b) POAScan holds a stored tx_detail that get_tx_detail would serve with NO upstream read (final, or fetched
              within TX_REFRESH_S): served from that local copy. A txs-only row, or a stale non-final tx_detail row, is
              NOT local-only here: get_tx_detail still makes one minepoa read for it, so it goes through the heavy slot;
          (c) a recent negative-cache hit for this id (tx_api returns a cached 404).
        The fast index, the local copy and the negative cache each carry their own budget; none takes a heavy slot. Local
        reads only (route state, a point lookup, an in-memory cache peek); never raises."""
        if not _r17_srv() or getattr(self, "command", "GET") not in ("GET", "HEAD"):
            return False
        try:
            p = self._norm()
            if not TX_API_RX.match(p):
                return False
            tid = p.rsplit("/", 1)[-1].lower()
            if not I.route_open("tx_lookup"):
                return True   # (a) halted: no minepoa call is made (item 4), with or without a local copy
            if _ws50_srv() and I.halted(I.TX_TPL) is not None:
                return True   # WS50: a persisted/strain halt with the route still open is still served locally, no slot
            if _tx_detail_serves_local(tid):
                return True   # (b) a stored tx_detail get_tx_detail serves with no upstream read (final, or fetched within TX_REFRESH_S)
            return I.neg_get(I.TX_EP + tid) is not None   # (c) a cached negative is served as a 404, no upstream
        except Exception:
            return False
    _WS50_TX_RX = re.compile(r"^/tx/([0-9a-fA-F]{64})$")
    def _ws50_tx_page_light(self):
        """WS50 fix 1/2/3 (flag off: never called): a GET/HEAD /tx/<64hex> while the tx lookup is paused/halted answers
        on the LIGHT path (no heavy slot, no minepoa read) from the local index, or with the exact not-yet-indexed 503.
        Returns True when it answered, False to continue on the normal path (not WS50, not a tx page, not paused, a direct
        origin hit, or a key-shaped request). Local reads only; never raises out; nothing is written to the page cache."""
        try:
            if getattr(self, "command", "GET") not in ("GET", "HEAD"):
                return False
            m = self._WS50_TX_RX.match(self._path_only())
            if not m:
                return False
            if not _ws50_paused():
                return False
            if self._cf_origin_reject() or self._key_guard_reject():
                return False   # a direct poascan.fly.dev hit or a key-shaped value: fall through to the normal 403/400 path
            tid = m.group(1).lower()
            _w52 = _ws52_srv()   # WS52 fix 3 (off: the WS50 builders unchanged, byte-identical): build the light page under the analytics deadline
            try:
                if _w52:
                    # WS52 review must-fix: local_tx runs BEFORE the page build and can wait in analytics
                    # (swaprefund._close_records -> cached() ev.wait(60)), outside the build's deadline. Bound it under the
                    # same whole-build deadline + cache_only so cached() returns the last value / raises instantly instead
                    # of waiting; the light path then falls back to the local copy or the not-yet-indexed 503, never hangs,
                    # never 500. Off-flag this is the original unbounded local_tx (byte-identical).
                    with A.light_deadline(V.WS52_LIGHT_DEADLINE_S), V._ws52_light():
                        lr = _TXL.local_tx(tid)
                else:
                    lr = _TXL.local_tx(tid)
            except Exception:
                lr = None
            no_store = {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"}
            if lr is not None:
                _lp = V.ws52_tx_local_page(tid, lr) if _w52 else V.ws50_tx_local_page(tid, lr)
                self.send(200, _lp, extra=dict(no_store, **{"X-Stale": "true", "X-POAScan-Copy": "local"}))
                return True
            addr = self._ws50_page_address(tid)
            _np = V.ws52_not_yet_indexed_page(tid, addr) if _w52 else V.ws50_not_yet_indexed_page(tid, addr)
            self.send(503, _np, extra=dict(no_store, **{"Retry-After": "60"}))
            return True
        except Exception:
            return False
    def _ws50_page_address(self, tid):
        """WS50 fix 2: the address a not-yet-indexed /tx page links to, in order: a LOCAL related record, then an optional
        ?address=<poa1> query, then a SAME-ORIGIN Referer pointing to /address/<poa1>. Validated poa1 shape only; external
        or malformed candidates are ignored; None when unknown. Read only; never triggers an address read."""
        try:
            a = _TXL.related_address(tid)
            if a and V.ADDR_RX.match(a):
                return a
        except Exception:
            pass
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cand = (qs.get("address") or [""])[0]
            if V.ADDR_RX.match(cand or ""):
                return cand
        except Exception:
            pass
        try:
            ref = self.headers.get("Referer") or ""
            if ref:
                ru = urllib.parse.urlparse(ref)
                rh = (ru.hostname or "").lower(); host = (self.headers.get("Host") or "").split(":")[0].lower()
                if rh and (rh == host or rh in VS.OWN_HOSTS):   # same-origin only; external referers are ignored
                    mm = re.match(r"^/address/(poa1[1-9A-HJ-NP-Za-km-z]{20,60})$", ru.path or "")
                    if mm:
                        return mm.group(1)
        except Exception:
            pass
        return None
    def _ws52_referer_address(self):
        """WS52 fix 4: the poa1 address from a SAME-ORIGIN Referer of /address/<poa1>, validated; None for an external,
        malformed or absent Referer. The server-rendered /tx backoff page is built by views.tx() (no request headers), so
        the handler resolves the Referer address here and stashes it on V.REQ.ref_addr for _ws52_tx_page_address to use as
        the third fallback (after a local related record and a valid ?address=). Read only; never raises out."""
        try:
            ref = self.headers.get("Referer") or ""
            if not ref:
                return None
            ru = urllib.parse.urlparse(ref)
            rh = (ru.hostname or "").lower(); host = (self.headers.get("Host") or "").split(":")[0].lower()
            if rh and (rh == host or rh in VS.OWN_HOSTS):   # same-origin only; external referers are ignored
                mm = re.match(r"^/address/(poa1[1-9A-HJ-NP-Za-km-z]{20,60})$", ru.path or "")
                if mm:
                    return mm.group(1)
        except Exception:
            pass
        return None
    def _is_address_light_path(self):
        """GET /api/v1/address/<poa1> (not /txs, /standing or the HTML page) or a single MCP get_address tools/call."""
        if getattr(self, "command", "GET") == "GET" and self._ADDR_API_RX.match(self._norm()):
            return True
        if self._path_only() == "/mcp" and getattr(self, "command", "GET") == "POST":
            raw = getattr(self, "_mcp_raw", None)
            if raw: return AL.is_get_address_call(raw)
        return False
    def _address_gated(self, fn):
        """Try a heavy slot for the full address payload. If none is free, serve the light copy (no 503)."""
        ipk = self._ip_key()
        got_ip = GD.ip_heavy_acquire(ipk)
        got_scrape = got_slot = False
        if got_ip:
            try:
                got_scrape = GD.scrape.acquire(timeout=GD.SCRAPE_WAIT)
                if got_scrape:
                    # brief wait only: if a slot is not free now, serve the light copy instead of stalling 2s
                    got_slot = GD.slots.acquire(timeout=GD.SCRAPE_WAIT)
                    if not got_slot:
                        try: GD.scrape.release()
                        except ValueError: pass
                        got_scrape = False
            finally:
                if not got_slot:
                    GD.ip_heavy_release(ipk)
        if got_slot:
            try: return fn()
            finally:
                try: GD.slots.release()
                except ValueError: pass
                try: GD.scrape.release()
                except ValueError: pass
                GD.ip_heavy_release(ipk)
        AL.enter_light()
        try: return fn()
        finally: AL.exit_light()
    def _ws42_param_segment(self):
        """WS42 item 3: the RAW parameter segment of a listed route, or None. The raw path is split into segments
        FIRST, so an encoded slash in the parameter cannot shift which segment is inspected; only that one segment
        is handed to the character check (which decodes it once). Both /api/... and /api/v1/... are handled."""
        try:
            segs = urllib.parse.urlparse(self.path).path.split("/")   # ['', 'api', ('v1'), route, param, ...]
        except Exception:
            return None
        if len(segs) >= 3 and segs[1] == "api" and segs[2] == "v1":
            segs = segs[:2] + segs[3:]
        if len(segs) < 4 or segs[1] != "api":
            return None
        route = segs[2]
        if route in WS42_PARAM_ROUTES:
            return segs[3]
        if route == "agents" and len(segs) >= 5 and segs[4] in ("addresses", "lifecycle"):
            return segs[3]   # /api/agents/<addr>/addresses|lifecycle; a bare /api/agents/<name> lookup is left alone
        return None

    def _ws42_bad_param(self):
        if getattr(self, "command", "GET") not in ("GET", "HEAD"):
            return False
        seg = self._ws42_param_segment()
        return seg is not None and _ws42_seg_invalid(seg)

    def _ws42_analytics_route(self):
        """WS42 items 3 and 4: a GET/HEAD to one of the listed heavy analytics routes (either URL prefix)."""
        return getattr(self, "command", "GET") in ("GET", "HEAD") and self._norm() in WS42_ANALYTICS_ROUTES

    def _ws42_coalesce_key(self):
        """WS42 item 4: (cache key, ttl, args, segment) for a coalesced analytics route, or None (not coalesced, a
        format/CSV request, an invalid segment, or the cache key cannot be determined -> the normal gated path).
        _ws42_preslot runs in _gated BEFORE _get applies ?segment= to this thread, so the segment is parsed here from
        the request query (without touching thread state) and used for the lookup, reservation and release; the actual
        serve runs _get, which sets the segment and so caches under the same (key, segment). An invalid segment falls
        through so _get sends its 400. calibration's sort is part of the key."""
        if getattr(self, "command", "GET") != "GET":
            return None   # HEAD and other methods keep the normal path
        norm = self._norm()
        km = WS42_COALESCE.get(norm)
        if km is None:
            return None
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return None
        if qs.get("format"):
            return None   # CSV and other format views keep the normal path
        seg = SG.CURRENT   # the segment _get will select, parsed here without changing this thread's segment
        if "segment" in qs:
            try:
                n = SG.parse((qs.get("segment") or [""])[0])
            except ValueError:
                return None   # an invalid segment: the normal path, where _get sends the 400
            if n is not None:
                seg = n
        args = ()
        if norm == "/api/agents/calibration":
            by = (qs.get("sort") or ["name"])[0]
            if by not in ("name", "n"):
                return None   # an invalid sort is rejected by the handler; keep the normal path
            # calibration.calibration() is cached without args; both sort orders share the one cached value.
        extra = set(qs) - {"format", "segment", "sort"} if norm == "/api/agents/calibration" else set(qs) - {"format", "segment"}
        if extra:
            return None   # any other query parameter: the exact cache key is not known, so keep the normal path
        return (km[0], km[1], args, seg)

    def _ws42_serve_cached(self, fn):
        """WS42 item 4: run the normal handler in cache-only mode (no heavy slot). A fresh cache hit yields the exact
        same status, body and headers as a slotted fresh serve; a missing or evicted entry raises analytics.NoCache,
        which the handler's existing A.Busy path turns into a 503 with Retry-After. The mode is cleared in finally."""
        A.cache_only(True)
        try:
            return fn()
        finally:
            A.cache_only(False)

    def _ws42_preslot(self, fn):
        """WS42 item 4. Returns True when it answered (a fresh no-slot serve, or a bounded wait then serve/503),
        False to continue on the normal gated path (the first cold request computes under a heavy slot)."""
        rk = self._ws42_coalesce_key()
        if rk is None:
            return False
        if not AG.meta_fresh():
            # WS42 item 4 (round 2): a cache-only serve builds its response from the AG.meta() snapshot. When that
            # snapshot is missing or older than STALE_AFTER_S, take the normal gated path instead, so it is rebuilt
            # under a slot and stale metadata is never served as current (and a missing snapshot does not 503-loop).
            return False
        key, ttl, args, seg = rk
        if A.peek_fresh(key, ttl, *args, segment=seg):
            self._ws42_serve_cached(fn); return True
        k = A.route_key(key, *args, segment=seg)
        is_first, ev = A.preslot_reserve(k)
        if is_first:
            self._ws42_reserved = k   # the slot path computes; its finally releases the reservation and wakes waiters
            return False
        if not A.preslot_enter():
            self._shed(); return True   # more than PRESLOT_MAX pre-slot waiters server-wide: shed immediately
        try:
            ev.wait(A.PRESLOT_WAIT)
            if A.peek_fresh(key, ttl, *args, segment=seg):
                self._ws42_serve_cached(fn); return True
            self._shed(); return True   # still cold (or the compute failed/evicted): 503 with Retry-After, never a no-slot compute
        finally:
            A.preslot_leave()

    def _gated(self, fn):
        if self._ua_throttled(): return   # 1.26.287: before any slot or render
        if _ws42_srv() and self._ws42_bad_param(): return fn()   # WS42 item 3: an impossible path parameter -> 400 with no slot, counter or DB work (fn runs the origin, key, version and host checks first, then rejects before any route work)
        if self._is_health() or self._is_free() or self._mcp_light() or self._is_snapshot() or self._is_moved() or self._chart_ready() or self._is_swap_status() or self._is_swap_quote() or self._is_swap_diag() or self._is_params() or self._is_chains() or self._is_doc_ready() or self._txs_micro_hit(): return fn()
        if self._swap_list_pregate(): return   # WS41 (flag off: no-op): the full /api/swaps list (any status/filter/paging) answers from the prebuilt snapshot with no heavy slot, so a full pool never 503s it after a restart
        if self._swap_cache_serve(): return   # WS28 item C1: a fresh /api/swaps or /api/swaps/<id> copy answers with no heavy slot (flag off: no-op)
        if self._swap_filled_pregate(): return   # WS37 item 8 (flag off: no-op): a status=filled list (cold or snapshot) answers from the non-blocking store with no heavy slot, so a full pool never 503s it
        if self._tx_pregate_negative(): return fn()   # WS37 item 13 (flag off: no-op): a tx answered locally (halted, a no-fetch stored tx_detail, or a cached negative) serves with no heavy slot
        if _ws50_srv() and self._ws50_tx_page_light(): return   # WS50 (flag off: no-op): a paused /tx page serves the local copy / not-yet-indexed 503 on the light path (no heavy slot)
        if self._is_address_light_path(): return self._address_gated(fn)   # 1.26.319: get_address / /api/address light copy when no heavy slot
        path = self._path_only()
        if getattr(self, "command", "GET") in ("GET", "HEAD") and not known_route(path):
            return self._unknown_gated(fn)   # 1.26.448: a missing route is a 404, never Busy
        if getattr(self, "command", "GET") == "GET" and path.startswith("/address/") and self._is_search_crawler():
            return self._crawler_address(fn, path)   # 1.26.441: cache-first, one render at a time, else Busy with Retry-After
        if getattr(self, "command", "GET") == "GET" and PAGE_LIMITED.match(path) and self.page_limited(): return   # R2 (1.26.280): reject an over-limit /address or /tx client here, before it can take a heavy slot or a cache render
        if self._html_hit(): return fn()   # fresh, a pinned visitor page at any age, or a usable cheap copy: no slot
        if HC.ENABLED:
            try:
                b = self._bits(); ev = HC.waiting(HC.key(b[0], b[1], b[2], b[3]))
            except Exception: ev = None
            if ev is not None:
                ev.wait(10)   # someone is already rendering this page; do not take a second slot to wait
                if self._html_hit(): return fn()
        if _ws42_srv():
            # WS42 item 4: a fresh cached analytics route serves with no slot; a second cold caller for the same key
            # waits <=10 s outside all slots and counters, then serves if fresh or sheds. The first cold caller falls
            # through to the normal gated path below and reserves the key (released in the finally there).
            if self._ws42_preslot(fn): return
        _rk = getattr(self, "_ws42_reserved", None)   # WS42 item 4: a reserved route key, released once this request finishes
        try:
            if getattr(self, "command", "GET") in ("GET", "HEAD") and self._crawl_limited(path): return   # 1.26.451: a crawler's cache miss over its budget, before any slot (WS41 round 2 M4: kept AHEAD of the cold page budget so a crawler stays on the crawl/slot path)
            if _ws41_srv() and getattr(self, "command", "GET") in ("GET", "HEAD") and self._norm() in ("/", "/chain/txs") and not urllib.parse.urlparse(self.path).query:
                return self._cold_page_budgeted()   # WS41 item 7 (flag off: skipped): a cold UNPARAMETERIZED / or /chain/txs render is budgeted (a parameterized /chain/txs?... stays on the normal slot/crawler path, M4); past the budget the caller gets the stored page stale or the busy card while the bg render fills the cache
            if self._is_scrape(): return self._scrape_gated(fn)   # still a heavy slot, but a flood sheds at the cap
            sem = GD.cheap if (GD.cheap is not None and path in self.CHEAP_PATHS) else GD.slots
            if sem is not GD.slots:   # the cheap reserve (homepage, /chain) is never per-IP gated: those pages must always serve
                if sem.acquire(timeout=GD.HEAVY_WAIT):
                    try: return fn()
                    finally: sem.release()
                if self._html_hit(): return fn()
                return self._shed()
            ipk = self._ip_key()   # R2: a heavy page past the client's per-IP cap sheds before it takes a slot
            an = _ws42_srv() and self._ws42_analytics_route()   # WS42 item 3: a listed analytics route also takes the per-client analytics counter (limit 1)
            if an and not GD.analytics_acquire(ipk):
                return self._shed()
            try:
                if not GD.ip_heavy_acquire(ipk):
                    return self._shed()
                try:
                    if sem.acquire(timeout=GD.HEAVY_WAIT):
                        try: return fn()
                        finally: sem.release()
                finally:
                    GD.ip_heavy_release(ipk)
                if self._html_hit(): return fn()   # a copy landed while we waited
                return self._shed()
            finally:
                if an: GD.analytics_release(ipk)
        finally:
            if _rk is not None:
                A.preslot_release(_rk); self._ws42_reserved = None
    def _unknown_gated(self, fn):
        """1.26.448: a path no route serves. With a free slot it routes as before (the normal 404 page); with none, the
        light 404 card, never a 503."""
        if GD.slots.acquire(blocking=False):
            try: return fn()
            finally:
                try: GD.slots.release()
                except ValueError: pass
        return self.send(404, NOTFOUND_LIGHT_HTML, extra={"Cache-Control": "no-store"})
    def _html_shed_ok(self):
        """A GET for a human page (not the API, MCP, a fragment, ops, static or a data file)."""
        if getattr(self, "command", "GET") != "GET": return False
        p = self._path_only()
        if p.startswith("/api") or p in ("/mcp", "/ws") or p.startswith(("/mcp/", "/fragment/", "/ops/", "/static/", "/og/", "/apps/og/", "/mark/", "/hallmark/", "/.well-known/", "/art/raster/", "/apps/memo-img/")): return False
        return not p.endswith((".json", ".txt", ".xml", ".svg", ".png", ".ico", ".csv", ".webmanifest"))
    def _shed_bucket(self):
        """Coarse route bucket for the shed counter (plan v2 C step 1): addr_html, tx_html, api, other."""
        p = self._norm()
        if p.startswith("/api"): return "api"
        if p == "/address" or p.startswith("/address/"): return "addr_html"
        if p == "/tx" or p.startswith("/tx/"): return "tx_html"
        if p == "/epoch" or p.startswith("/epoch/"): return "epoch_html"
        if p == "/agents" or p.startswith("/agents/"): return "agents_html"
        if p == "/chain" or p.startswith("/chain"): return "chain_html"
        if p in ("/", "/start", "/about") or p == "/governance" or p.startswith("/governance"): return "page_html"
        return "other"
    def _kind(self):
        try: return VS.kind(self._path_only(), self.headers.get("User-Agent") or "")
        except Exception: return None
    def _tx_swap_lastgood(self):
        """WS33 item 1: send a swap-offer /tx/<id> page from the surviving detail last-good store when the heavy pool is
        full and no rendered HTML copy exists, so the offer page serves a cached copy (200, X-Stale) instead of a 503.
        Returns True when it answered, else False (a true cold miss, so the caller 503s with Retry-After). Round 12 only;
        the same freshness check as the detail API, so a copy that says open for an offer now filled/cancelled is not
        served."""
        if getattr(self, "command", "GET") != "GET":
            return False
        m = re.match(r"^/tx/([0-9a-fA-F]{64})$", self._path_only())
        if not m:
            return False
        oid = m.group(1).lower()
        hit = _swap_detail_lg_hit(oid)
        if hit is None or hit[1] > _SWAP_LASTGOOD_MAX_AGE_R10:
            return False
        if self._detail_lastgood_stale_r12("/api/swaps/" + oid, hit[0]):
            return False
        try:
            page = _swap_offer_lastgood_page(oid, hit[0])
        except Exception:
            page = None
        if not page:
            return False
        self.send(200, page, extra={"Cache-Control": "no-store", "X-POAScan-Copy": "last-good", "X-Stale": "true"})
        return True
    def _cold_page_budgeted(self):
        """WS41 item 7 (flag off: never called): bound a COLD render of / and /chain/txs to _WS41_PAGE_BUDGET_S (these two
        pages held heavy slots for minutes after the Dec 28 restart). The build runs on a bounded worker that caches via
        HC.render (single-flight per key, so concurrent cold requests for the same page share ONE render and never pile up
        heavy renders); within the budget the request sends the fresh page, past it the request stops waiting and serves
        the stored last-good page marked stale (or the warming/busy card if none), while the worker finishes in the
        background to fill the cache. The request holds NO heavy slot past the budget. Simpler safe option: the request
        never holds a request heavy slot (the single-flight bg render does the heavy work, capped to these two keys), so a
        saturated pool cannot make these pages shed. Returns True when it answered. Local render only; never raises out.
        WS41 round 2 M4: the number of concurrent ws41-page-budget workers is capped (a bounded semaphore), so a flood of
        distinct cold requests cannot spawn an unbounded number of render threads; past the cap the request serves the
        stored page stale with no new worker. HC.take_copy_kind() is read INSIDE the worker (it is thread-local)."""
        try:
            bpath, qs, seg, bot = self._bits()
        except Exception:
            return False
        if not _WS41_PAGE_SEM.acquire(blocking=False):
            return self._ws41_page_fallback(bpath, qs, seg, bot)   # the worker cap is full: serve the stored page stale, spawn no new worker
        caller = __import__("threading").current_thread()
        box = {}
        _released = {"v": False}
        def _release():
            if not _released["v"]:
                _released["v"] = True
                try: _WS41_PAGE_SEM.release()
                except Exception: pass
        def _run():
            try:
                if __import__("threading").current_thread() is not caller:
                    SG.reset()
                    if seg is not None: SG.set_selected(seg)
                    V.REQ.path, V.REQ.qs = bpath, qs; I.CLIENT.crawler = bot; I.CLIENT.ip = "ws41-page"
                def rebuild():
                    return page(bpath, qs)
                box["html"] = HC.render(HC.key(bpath, qs, seg, bot), HC.ttl(bpath, qs) + HC.grace(bpath, qs), rebuild, 0)
                box["kind"] = HC.take_copy_kind()   # WS41 round 2 M4: read what render() served on THIS worker thread (take_copy_kind is thread-local, so the request thread always read None after join)
                box["age"] = HC.take_copy_age()     # WS51 fix 1: the stale-copy age is thread-local too, so pass it back from the worker thread
            except Exception as e:
                box["e"] = e
            finally:
                try: db.release()
                except Exception: pass
                try: SG.reset()
                except Exception: pass
                _release()   # release the worker cap when the render thread ends, not when the request stops waiting at the budget
        t = __import__("threading").Thread(target=_run, name="ws41-page-budget", daemon=True)
        try:
            t.start()
        except Exception:
            _release()
            return self._ws41_page_fallback(bpath, qs, seg, bot)
        t.join(max(0.0, float(_WS41_PAGE_BUDGET_S)))
        html = box.get("html")
        if isinstance(html, str):
            if box.get("kind") == "restored":
                return self.send(200, html, extra={"Cache-Control": "no-store", "X-POAScan-Copy": "restored"}) or True
            if box.get("kind") == "stale":   # WS51 fix 1: render() on the worker served an expired/foreign warm copy; ship the stale headers (never a cacheable default), count it once
                HC.ws51_note_stale_serve(bpath)
                return self.send(200, html, extra=self._ws51_stale_headers(box.get("age"))) or True
            return self.send(200, html) or True
        if isinstance(html, tuple):
            return self.send(*html) or True
        # the budget was exceeded (the worker keeps running and caches on completion) or the build raised: serve the
        # stored last-good page marked stale, else the warming/busy card, and let the background render fill the cache
        return self._ws41_page_fallback(bpath, qs, seg, bot)
    def _ws41_page_fallback(self, bpath, qs, seg, bot):
        """WS41 item 7 (flag on only): serve the stored last-good / or /chain/txs page marked stale, else the warming or
        busy card, when the cold-render budget was exceeded or the worker cap was full (the single-flight background
        render still fills the cache). Always answers; returns True. Never raises out."""
        h = None; _k51 = None
        if HC.ENABLED:
            try:
                for k in self._html_keys(bpath, qs, seg, bot):
                    if HC.last(k) is not None and (HC.ws51_warm_hit(k) if _ws51_srv() else not HC.warm_pin_expired(k)):
                        h = HC.last(k); _k51 = k; break
                if not h:
                    for k in self._html_keys(bpath, qs, seg, bot):
                        h = HC.last_on_disk(k)
                        if h: break
            except Exception:
                h = None
        if h:
            if _ws51_srv() and _k51 is not None and HC.ws51_is_stale(_k51):   # WS51 fix 1: an expired copy through the WS41 cold-render path serves with the full stale headers
                HC.ws51_note_stale_serve(bpath); self._ws51_queue_page_refresh(bpath, qs, seg, bot)
                return self.send(200, h, extra=self._ws51_stale_headers(HC.age(_k51))) or True
            return self.send(200, h, extra={"Cache-Control": "no-store", "X-POAScan-Copy": "last-good", "X-Stale": "true"}) or True
        GD.note_shed(self._shed_bucket(), self._kind())
        if warming():
            return self.send(503, WARM_HTML, extra={"Retry-After": "10", "Cache-Control": "no-store", "X-POAScan-Warming": "1"}) or True
        return self.send(503, BUSY_HTML, extra={"Retry-After": "15", "Cache-Control": "no-store"}) or True
    def _shed(self, reason=None):
        """1.26.288 (P0): no slot. A human page gets its last good copy (any key, up to PIN_MAX_AGE_S old, no slot, never
        cached at the edge) or the small branded busy page; the API, MCP and data files keep the plain text 503.
        1.26.316: a crawler reuses the visitor last-good copy. Search crawlers get Retry-After 60 when there is no copy,
        so Googlebot is not told to retry in 3 seconds. The Busy card is only sent as 503, never 200 or 403.
        WS53: reason names the gate that shed (ip_heavy / scrape_slots / heavy_slots, passed by _scrape_gated), used only
        to count an epoch-records shed by reason; it does not change any response when the flag is off (default None)."""
        if self._swap_stale(): return   # WS27 item 2: a shed swap read serves its last-good copy instead of the plain 503
        bkt = self._shed_bucket()
        if self._html_shed_ok():
            h = None
            _k51 = None
            if HC.ENABLED:
                try:
                    path, qs, seg, bot = self._bits()
                    for k in self._html_keys(path, qs, seg, bot):
                        a = HC.age(k)
                        if a is not None and a <= HC.PIN_MAX_AGE_S and (_ws51_srv() or not HC.warm_pin_expired(k)):   # recovery item 3: do not serve a warm pin past POASCAN_WARM_MAX_AGE_S under shed either (off by default; non-warm keys are never gated); WS51 fix 1: an expired warm pin within the hard limit serves stale
                            h = HC.last(k); _k51 = k; break
                    if not h:   # 1.26.451: the page's last checkpoint on /data (Agent, tx and close pages) before the Busy card
                        for k in self._html_keys(path, qs, seg, bot):
                            h = HC.last_on_disk(k)
                            if h: break
                except Exception: h = None
            if h:
                _ex = {"Cache-Control": "no-store", "X-POAScan-Copy": "last-good"}
                if _hardening_srv() and path == "/swaps": _ex["X-Stale"] = "true"   # WS34 item 5: a /swaps last-good under shed is served stale (never 503), dirty pin until the rebuild lands
                if _ws51_srv() and _k51 is not None and HC.ws51_is_stale(_k51):   # WS51 fix 1: an expired warm pin served under shed carries the full stale headers + a single-flight refresh
                    HC.ws51_note_stale_serve(path); self._ws51_queue_page_refresh(path, qs, seg, bot)
                    _ex = self._ws51_stale_headers(HC.age(_k51))
                return self.send(200, h, extra=_ex)
            if _ws50_srv() and self._ws50_tx_page_light():   # WS50 (flag off: no-op): under a full heavy pool during a pause, serve the local copy / not-yet-indexed before the busy card
                return
            if _round12_srv() and self._tx_swap_lastgood():   # WS33 item 1: a swap-offer /tx page falls back to the detail last-good before the Busy card
                return
            retry = "60" if self._is_search_crawler() else "15"   # 1.26.342 (A): 15 (was 3) so a shed client backs off instead of hammer-retrying into the jam
            GD.note_shed(bkt, self._kind())
            if warming(): return self.send(503, WARM_HTML, extra={"Retry-After": "10", "Cache-Control": "no-store", "X-POAScan-Warming": "1"})
            return self.send(503, BUSY_HTML, extra={"Retry-After": retry, "Cache-Control": "no-store"})
        if _ws53_srv() and self._ws53_epoch_records_stale(reason):   # WS53 fix 3 (flag off: never called): count the epoch-records shed by reason and serve the persisted copy stale before the plain 503
            return
        if _ws52_epoch_srv() and self._ws52_epoch_records_stale():   # WS52 fix 5 (flag off: never called): serve the last epoch-records body stale instead of the plain 503
            return
        GD.note_shed(kind=self._kind())
        if warming(): return self.send(503, "warming up after a restart, retry shortly\n", TXT, {"Retry-After": "10", "Cache-Control": "no-store", "X-POAScan-Warming": "1"})
        return self.send(503, "server busy, retry shortly\n", TXT, {"Retry-After": "15", "Cache-Control": "no-store"})
    def _ws52_epoch_records_stale(self):
        """WS52 fix 5 (flag POASCAN_WS52_EPOCH_RECORDS_STALE, off by default): instead of the plain heavy-busy 503, serve
        the last full /api/epoch-records body (200, X-Stale, all three no-store), keeping its original fetched_at / as_of
        stamp headers (the stored stamp is not mutated). GET/HEAD and only the canonical full-list read (no from/format
        param); a paged or csv read, or no stored copy, falls through to today's 503. Local read only; never raises."""
        try:
            if getattr(self, "command", "GET") not in ("GET", "HEAD"):
                return False
            if self._norm() != "/api/epoch-records":
                return False
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "from" in qs or "format" in qs:
                return False   # only the canonical full-list read has a stored copy
            got = _WS52_EPOCH_LAST.get(_ws52_epoch_key(self))   # WS52 fix 5: match the request's segment + prefix exactly; a mismatch falls through to the 503
            if not got:
                return False   # no last good copy for this segment/prefix: keep today's 503 and Retry-After 15
            body, mh = got
            hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "X-Stale": "true", "X-POAScan-Copy": "last-good",
                             "Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"})
            self.send(200, body, "application/json", hd)
            return True
        except Exception:
            return False
    def _ws53_epoch_key(self):
        """WS53 fix 4: the (segment, api prefix) store key from self.path, NOT the thread-local segment, so the admission
        gate (which runs before _get applies ?segment=) keys on the REQUESTED segment, never the current one. Same first
        value and SG.parse() as _get(); absent or empty -> the current segment. Raises ValueError on an invalid segment,
        so the caller can reproduce _get's 400."""
        u = urllib.parse.urlparse(self.path)
        pth = u.path.rstrip("/") or "/"
        pfx = "/api/v1" if (pth == "/api/v1" or pth.startswith("/api/v1/")) else "/api"
        qs = urllib.parse.parse_qs(u.query)
        seg = SG.CURRENT
        if "segment" in qs:
            n = SG.parse((qs.get("segment") or [""])[0])   # ValueError on an invalid value; None when empty
            if n is not None: seg = n
        return (seg, pfx)
    def _ws53_capture(self, body, mh):
        """WS53 fix 1: an admitted, not-stale full-list response persists its body + original stamp (the shared WS52 store
        + format), keyed by self.path's segment + prefix, with the coalesced disk save. Never raises."""
        try:
            _ws53_store(self._ws53_epoch_key(), body, mh, save=True, save_force=False)
        except Exception:
            pass
    def _ws53_invalid_segment(self):
        """WS53 fix 4: an invalid ?segment= on a pre-admission (shed / health-reserve) path returns the existing 400, but
        only after the origin and key guards; if a guard would refuse (or cannot run without blocking) keep the existing
        503 (return False). No DB or analytics work."""
        try:
            if self._cf_origin_reject() or self._key_guard_reject():
                return False
            raw = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("segment") or [""])[0]
            SG.parse(raw)   # raises ValueError -> the same 400 body _get sends
            return False
        except ValueError as e:
            self.send(400, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
            return True
        except Exception:
            return False
    def _ws53_serve_fallback(self, entry_point):
        """WS53 fix 3/5: serve the persisted full-list copy (200 + original stamp + X-Stale + X-POAScan-Copy:last-good +
        all three no-store at the origin) for an ELIGIBLE full-list GET/HEAD /api/epoch-records request, reading only from
        memory. Returns True when it served (or sent the invalid-segment 400); False when it did not (the caller keeps its
        503 / JSON busy). The caller counts the shed/busy reason; this counts only hit / miss / ineligible. Never raises."""
        try:
            if getattr(self, "command", "GET") not in ("GET", "HEAD"):
                return False
            if self._norm() != "/api/epoch-records":
                return False   # single-record, .csv, or another route: no full-list fallback
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "from" in qs or "format" in qs:
                _ws53_bump(("ineligible",)); return False   # paged or explicit format: no full-list fallback (today's rule)
            try:
                key = self._ws53_epoch_key()
            except ValueError:
                return self._ws53_invalid_segment()
            got = _WS52_EPOCH_LAST.get(key)   # match the request's segment + prefix exactly; never serve one segment's body for another
            if not got:
                _ws53_bump(("miss_by_entry", entry_point)); return False
            body, mh = got
            hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "X-Stale": "true", "X-POAScan-Copy": "last-good",
                             "Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"})
            self.send(200, body, "application/json", hd)
            _ws53_bump(("hit_by_entry", entry_point)); _ws53_bump(("hit_by_source", "restored" if key in _WS53_RESTORED else "memory"))
            return True
        except Exception:
            return False
    def _ws53_count_reason(self, reason):
        _ws53_bump(("shed_by_reason", reason if reason in _WS53["shed_by_reason"] else "other"))
    def _ws53_epoch_records_stale(self, reason=None):
        """WS53 fix 3: the cold-shed entry point. Counts the epoch-records shed by its reason (passed by _scrape_gated, not
        inferred), then serves the persisted copy from memory if eligible. Returns True only when it served (or sent the
        invalid-segment 400); else False so the existing 503 / Retry-After stands."""
        if self._norm() != "/api/epoch-records":
            return False   # not an epoch-records shed: no WS53 count, existing 503 path unchanged
        self._ws53_count_reason(reason or "other")
        return self._ws53_serve_fallback("admission_shed")
    def _ws53_records_busy(self, reason):
        """WS53 fix 6: an admitted records read (RR.index/page/record/CSV) or metadata that raised A.Busy/A.NoCache never
        500s. An eligible full-list request with a stored copy returns the stale 200; a paged, CSV, format, single-record
        request, or a full-list with no copy, returns the shared 503 JSON busy ({"code":"busy","retry_after_s":15}) with
        Retry-After 15 and all three no-store headers. Counts the busy by reason and the hit/miss."""
        self._ws53_count_reason(reason)
        if self._ws53_serve_fallback("admitted_busy"):
            return
        return self.send(503, "server busy, retry shortly\n", TXT, dict(_WS51_NOSTORE, **{"Retry-After": "15"}))
    def _ws53_health_reserve(self):
        """WS53 fix 5: on the /healthz connection reserve, serve an eligible epoch-records request from memory only, after
        _cf_origin_reject(), the key guard and the maintenance check (no DB or analytics work), and at most one at a time.
        Returns True when it served (the connection is closed by the guard as today); False keeps the existing 503."""
        try:
            if self._norm() != "/api/epoch-records":
                return False
            self._ws53_count_reason("health_reserve")
            if self._cf_origin_reject() or self._key_guard_reject():
                return False   # an origin/key refusal keeps the existing reserve response
            try:
                if (MT.state() or {}).get("active"):
                    return False   # a maintenance restriction keeps the 503 (memory read, no DB/analytics)
            except Exception:
                return False   # the guard could not run without blocking: keep the 503
            if not _WS53_HEALTH_SEM.acquire(blocking=False):
                return False   # at most one health-reserve fallback at a time
            try:
                return self._ws53_serve_fallback("health_reserve")
            finally:
                _WS53_HEALTH_SEM.release()
        except Exception:
            return False
    def _summary_fallback(self):
        """1.26.464: the last good summary from the volume (200, X-Stale true, never kept at the edge), else the 503."""
        got = summary_disk_load()
        if not got:
            return self.send(503, "server busy, retry shortly\n", TXT, {"Retry-After": "10", "Cache-Control": "no-store"})
        return self.send(200, got[0], "application/json", {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Access-Control-Allow-Origin": "*",
                         "X-API-Version": AG.VERSION, "X-Stale": "true", "X-POAScan-Copy": "last-good"})
    def _swap_stale(self, p=None):
        """WS35 Addendum 1 C wrapper: a GET /api/swaps/<id> that would otherwise 503 (slot shed, SW.Busy, A.Busy,
        Unavailable, or a last-good copy refused by the freshness check) is answered from the stored row instead of a
        503, whenever a local row exists. Order of preference: the inner last-good logic first (fresh response-cache and
        a freshness-passing last-good copy), then the stored-row body, then today's 503 only when no stored row exists.
        Flag off: the inner result stands, byte-identical to 87447980."""
        p = p if p is not None else self._norm()
        if self._swap_stale_inner(p):
            return True
        if _r15_srv() and self._swap_stored_row_detail(p):   # WS35 Addendum 1 C (flag off: no-op)
            return True
        return False
    def _swap_stored_row_detail(self, p):
        """WS35 Addendum 1 C: build and send a GET /api/swaps/<id> detail from the stored row and events only (no upstream
        read, no heavy slot, no DB write), with the WS35 item 1 read-time fill rule (store.effective) and the version
        fields from Addendum 1 A. Returns True when it served. Only for a detail path with a stored row and no format
        param; a list path, a format request, or an unknown / not-yet-indexed id falls through to today's 503 or 404."""
        if getattr(self, "command", "GET") not in ("GET", "HEAD"):
            return False
        if not _ROUND8_SWAP_RX.match(p) or p == "/api/swaps":
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return False
        if "format" in qs:
            return False
        oid = _swap_detail_oid(p)
        if not oid:
            return False
        try:
            body = SW.stored_row_detail(oid)   # effective + WS35 item 1 fill rule + read-time state_label + version fields, all local
            if not body:
                return False
            body.setdefault("meta", AG.meta_or_last())   # WS51 fix 4: the last stamp on a busy build (flag off: == AG.meta())
        except AG.MetaBusy:
            pass   # WS51: no stamp yet -> still serve the stored-row body (already X-Stale), just without a meta block
        except Exception:
            return False
        _swap_bg_rebuild(p)   # single-flight background rebuild of the fresh detail
        _h = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "X-Stale": "true",
              "Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "X-POAScan-Copy": "stored-row"}
        if AG.meta_stale_fallback(): _h["Cloudflare-CDN-Cache-Control"] = "no-store"   # WS51: all three no-store on a last-stamp body
        self.send(200, json.dumps(body, default=str), "application/json", _h)
        return True
    def _swap_stale_inner(self, p=None):
        """WS27 item 2: send the last good swap body for path p (200, X-Stale true, never kept at the edge) and return
        True, or return False when the Round 8 flag is off, p is not a swap read path, or there is no last-good copy.
        p defaults to the normalized request path (so it works from the slot shed too). Round 8 fix: the last-good copy
        is the DEFAULT body only (_swap_lastgood_put stores it only for an unfiltered JSON read), so a request that
        carries a filter, paging or format param (status, include_expired, offset, limit, format) must NOT be answered
        with it; such a request falls through to today's 503 instead of getting the wrong (unfiltered / wrong-format)
        body."""
        p = p if p is not None else self._norm()
        if not _round8_or_9_swap_api(p):
            return False
        if (_round11_srv() or _round12_srv()) and self._swap_426_after_security():
            # WS31 Round 11 must-fix / WS33 item 4b: the slot-shed stale path also returns 426 for a stale poascan-sdk
            # (below sdk_min_supported) and, under Round 12, a join-with-anything below cli_min_supported, matching _get
            # and the cache fast path, so a cache-busted / shed read cannot bypass the upgrade gate.
            # _swap_426_after_security runs the Round 9 security fall-through FIRST (SDK checked before CLI), so a
            # direct-origin, key-shaped or ?segment= request still wins (no 426 for it, served stale as today). Both flags
            # off, this short-circuits and the stale serving below is byte-identical (no 426 anywhere).
            return True
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            qs = {"_": None}   # unparseable query: be safe, do not serve the default copy
        if "format" in qs:
            return False   # a format param (csv) has no stored copy; fall through to the 503
        r10 = _round10_srv()
        swr = _round9_on() or r10   # the filter-capable, age-bounded stale-while-revalidate branch (Round 9 or Round 10)
        filtered = any(k in qs for k in _swap_filter_keys())   # WS37 item 14 (flag off: the pre-WS37 set, byte-identical): a new filter counts as filtered, so a last-good response applies swap_filter (and 400s on a bad value) instead of ignoring it
        if filtered and not swr:
            # WS27: the stored copy is the DEFAULT body only, so a filter/paging request falls through to today's 503.
            return False
        if not swr:
            lg = _swap_lastgood_get(p)
            if lg is None:
                return False
        else:
            # WS28 item C1 / WS29 item 2: bound the staleness of a served copy; older than the bound keeps today's 503.
            # Round 10 widens the bound to _SWAP_LASTGOOD_MAX_AGE_R10 (stale-while-revalidate) and triggers one background
            # rebuild so the served copy is refreshed; a true cold boot (no copy at all) still 503s.
            # WS34 Addendum 1 C2 (flag on): under a long heavy-pool saturation (seen held 641 s on Dec 25), a swap read
            # with no copy younger than 600 s was 503ing site-wide. Serve ANY-age copy as last-good (still X-Stale,
            # no-store) rather than 503, keeping the Round 12 freshness/overlay checks below so a filled or cancelled
            # offer is never shown open. A true cold miss (no copy at all) still 503s. Flag off: the 600 s bound stands.
            maxage = float("inf") if _hardening_srv() else (_SWAP_LASTGOOD_MAX_AGE_R10 if r10 else _SWAP_LASTGOOD_MAX_AGE)
            hit = _swap_lastgood_hit(p)
            if hit is None and _round12_srv() and p != "/api/swaps":
                hit = _swap_detail_lg_hit(_swap_detail_oid(p))   # WS33 item 1: id-keyed detail copy survives path eviction
            if hit is None or hit[1] > maxage:
                return False
            if _round12_srv() and p != "/api/swaps" and self._detail_lastgood_stale_r12(p, hit[0]):
                # WS33 item 2: the shed path must apply the same freshness check as the cache fast path, so a detail copy
                # that says open for an offer the store now has filled/cancelled is NOT served stale. It falls through to
                # the 503 (a fresh build will show the final state).
                return False
            if r10:
                _swap_bg_rebuild(p)
            lg = hit[0]
            if filtered and p == "/api/swaps":
                # WS28 item C1: the stored copy is the full default list; apply swap_filter/swap_page per request so a
                # filtered or paged list is answerable from last-good too. A malformed param is a 400, as on the fresh path.
                try:
                    rows = json.loads(lg)
                except ValueError:
                    return False
                if not isinstance(rows, list):
                    return False
                rows = SW.project_rows(rows)   # Round 2 fix 3: project the FULL last-good list BEFORE swap_filter/swap_page, so status=filled never omits an offer whose stale copy still says open (flag off: unchanged)
                if _round12_srv():
                    # WS33 item 3: a filtered open list served from last-good must not list an offer that a detail OR the
                    # indexer has since moved to filled/cancelled. Refuse a copy older than CACHE_TTL when a detail moved
                    # an offer forward since it was stored, then apply the overlay AND the current stored-row status
                    # (settle=True) BEFORE filtering, so both a detail-overlay move and an indexer stored-row fill drop
                    # out of status=open. Rank-aware, never moves a row backward.
                    if hit[1] > SW.CACHE_TTL and _swap_list_overlay_moved_since(p) and not _hardening_srv():
                        return False   # WS34 Addendum 1 C2: under the flag, apply the overlay below and serve instead of 503
                    try:
                        rows = SW.apply_list_overlay(rows, settle=True)
                    except Exception:
                        pass
                try:
                    rows = swap_page(swap_filter(rows, qs), qs)
                except BadRequest as e:
                    self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                              {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    return True
                lg = json.dumps(rows, default=str)
        lg = self._r15_apply_v(p, lg)   # WS35 Addendum 1 A (flag off: unchanged): a served detail copy carries offer.v == offer.version, derived locally for a thin copy
        lg = self._r16_item2_apply_fill(p, lg)   # WS36 Addendum 1 (Item 2 Part 2, flag off: unchanged): the last-good list or detail copy never regresses a verified fill
        self.send(200, lg, "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*",
                  "X-Stale": "true", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "X-POAScan-Copy": "last-good"})
        return True
    def _r15_apply_v(self, p, raw):
        """WS35 Addendum 1 A (flag off: returns raw unchanged): the detail JSON string with offer.v == offer.version
        applied on a shallow copy at serve time, derived locally for a thin copy. raw is the stored JSON string; a list
        path (/api/swaps) or a parse failure returns raw unchanged. Used by every detail last-good and cached serve path
        so each one carries both fields."""
        if not (_r15_srv() and p != "/api/swaps"):
            return raw
        try:
            b = json.loads(raw)
            if isinstance(b, dict) and isinstance(b.get("offer"), dict):
                return json.dumps(SW.apply_detail_version(b), default=str)
        except Exception:
            pass
        return raw
    def _r16_item2_apply_fill(self, p, raw):
        """WS36 Addendum 1 (Item 2 Part 2, flag off: returns raw unchanged): apply the ONE shared monotonic fill
        projection to a served swap body STRING at serve time, so a last-good or cached copy never regresses a verified
        fill (status filled, fill_txid, taker, fill_ts, ext_ref). A /api/swaps list body projects every row; a detail
        body projects its offer. A parse failure, or nothing to change, returns raw unchanged. Used by every swap body
        serve path so none can show a null or flickering fill once the durable node-fill evidence is known."""
        if not (_r16_item2_srv() or _r17_srv()):
            return raw
        try:
            b = json.loads(raw)
        except Exception:
            return raw   # a non-JSON body (never the swap paths) is served unchanged
        try:
            if isinstance(b, list):
                rows = SW.project_rows(b)
                if _r17_srv():
                    # WS37 items 5/6: a filled row from projection (or a last-good/cached copy) carries fill_value_usd,
                    # and an open v2 row carries a fail-closed takeable, exactly as a fresh enrich() build would.
                    try: rows = SW.r17_fill_fields(rows)
                    except Exception: pass
                    return json.dumps(rows, default=str)
                return raw if rows is b else json.dumps(rows, default=str)
            if isinstance(b, dict) and isinstance(b.get("offer"), dict):
                nb = SW.project_detail(b)
                if _r17_srv():
                    try:
                        _off = nb.get("offer")
                        if isinstance(_off, dict): SW.r17_fill_fields([_off])
                    except Exception: pass
                    return json.dumps(nb, default=str)
                return raw if nb is b else json.dumps(nb, default=str)
        except Exception:
            # Round 2 fix 1: the projection itself must never 500 a served copy, but a real failure here (e.g. a missing
            # SW export) was previously invisible and left every cached/last-good copy stale. Surface it so it is caught,
            # then serve the parsed copy unchanged rather than silently returning the raw string.
            log.warning("swap fill projection failed for %s", p, exc_info=True)
        return raw
    def _swap_filled_pregate(self):
        """WS37 item 8 (flag off: no-op): serve GET/HEAD /api/swaps?status=filled with NO heavy slot, from the
        non-blocking snapshot / previous snapshot / local store (SW.swaps_nonblocking, never a cold synchronous rebuild
        and never a blocking upstream call), so a COLD filled list under a full heavy pool serves its rows instead of
        shedding to 503. Runs AFTER the same WS28 security checks as _swap_cache_serve (cf_origin / key_guard / ?segment=
        / the version 426), so a request those would refuse still falls through to the normal gated path where the
        403/400/segment/426 is produced. JSON only (a csv/format request keeps the slot path). The ETag hashes the
        already-built rows (weak), never SW.etag -> _cached, which can rebuild synchronously on the request thread and
        re-introduce the blocking this path exists to avoid. Returns True when it answered, False to fall through. Local
        only; never raises."""
        if not _r17_srv():
            return False
        if getattr(self, "command", "GET") not in ("GET", "HEAD"):
            return False
        if not hasattr(SW, "swaps_nonblocking"):
            return False
        try:
            p = self._norm()
        except Exception:
            return False
        if p != "/api/swaps":
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return False
        if not _status_filled_only(qs):
            return False
        if "format" in qs:   # csv is served through the normal slot path (rare); this fast path is JSON only
            return False
        if self._cf_origin_reject() or self._key_guard_reject() or "segment" in qs:
            return False   # same WS28 security fall-through as _swap_cache_serve: a refused request takes the gated path
        if (_round11_srv() or _round12_srv()) and self._version_426():
            return True   # a stale poascan-sdk / CLI gets the 426 here too, identical to the gated path (it sent the 426)
        try:
            rows, _is_list = SW.swaps_nonblocking()
        except Exception:
            return False
        try: m = AG.meta_or_last(); mh = AG.meta_headers(m)   # WS51 fix 4 (flag off: == AG.meta())
        except AG.MetaBusy: self._ws51_meta_busy(); return True
        _st51 = AG.meta_stale_fallback(); _ns = _WS51_NOSTORE if _st51 else {}
        _cc = ROUND8_SWAP_CC if _round8_or_9_swap_api(p) else "max-age=15"
        try:
            data = swap_page(swap_filter(rows, qs), qs)
        except BadRequest as e:
            self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                      {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
            return True
        tag = 'W/"' + hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
        tag = _swap_etag_fold(tag, p, qs)   # WS37 item 14: fold every filter param + the v1 launch state, as the gated path does
        if tag:
            mh = dict(mh, **{"ETag": tag, "Access-Control-Expose-Headers": mh["Access-Control-Expose-Headers"] + ", ETag"})
            if tag in [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]:
                return self.send(304, b"", "application/json", dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc}, **_ns)) or True
        self.send(200, self.prep(json.dumps(data, default=str), "application/json"), "application/json",
                  dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc}, **_ns))
        return True
    def _swap_list_pregate(self):
        """WS41 (flag off: no-op, byte-identical): serve GET/HEAD /api/swaps and /api/v1/swaps (JSON, ANY status, filter,
        offset or limit) with NO heavy slot, from the prebuilt full-list snapshot (SW.ws41_serve_rows), so a cold list
        under a full heavy pool serves its rows instead of shedding to 503. Order inside ws41_serve_rows: the fresh
        enriched snapshot (served not stale); else the previous snapshot or a single-flight store-built copy (served
        stale, one background refresh). Runs AFTER the same WS28 security checks as _swap_cache_serve (cf_origin /
        key_guard / ?segment= / the version 426), so a request those would refuse falls through to the normal gated path.
        JSON only (a csv/format request keeps the slot path). The full default (unfiltered, unpaginated) list is served
        from the ONE prebuilt serialized body without reprojecting or reserializing per request; a filtered or paged
        request derives from the same snapshot rows (swap_filter/swap_page). A stale answer carries X-Stale / no-store /
        X-POAScan-Copy / X-POAScan-Copy-Age; a filled or cancelled offer is never shown open (the snapshot rows are
        projected at build time). No heavy slot, no wait on a rebuild, no upstream read. Returns True when it answered,
        False to fall through. Local only; never raises."""
        if not _ws41_srv():
            return False
        if getattr(self, "command", "GET") not in ("GET", "HEAD"):
            return False
        if not hasattr(SW, "ws41_serve_rows"):
            return False
        try:
            p = self._norm()
        except Exception:
            return False
        if p != "/api/swaps":   # the list only; a detail (/api/swaps/<id>) keeps the normal cache/stale paths
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return False
        if "format" in qs:   # csv is served through the normal slot path (rare); this fast path is JSON only
            return False
        if self._cf_origin_reject() or self._key_guard_reject() or "segment" in qs:
            return False   # same WS28 security fall-through as _swap_cache_serve: a refused request takes the gated path
        if (_round11_srv() or _round12_srv()) and self._version_426():
            return True   # a stale poascan-sdk / CLI gets the 426 here too, identical to the gated path (it sent the 426)
        try:
            served = SW.ws41_serve_rows()
        except Exception:
            return False
        if served is None:
            return False   # no local rows could be read: fall through to today's 503-when-full
        rows, full_body, full_tag, stale, source, age = served
        # WS41 round 2 M1: read the cached freshness stamp WITHOUT triggering a blocking _meta_build on the request thread
        # (as _swap_status_fast does with AG._META[1]). Right after a restart AG.meta() would call _meta_build (analytics /
        # SQLite, which stalled for minutes on the Dec 28 restart) and raise A.Busy to concurrent callers; this path must
        # answer promptly. When the stamp is cached, use its headers; when it is None, fall back to minimal headers.
        m = AG._META[1]
        try:
            mh = AG.meta_headers(m) if m is not None else None
        except Exception:
            mh = None
        if mh is None:
            mh = {"X-API-Version": AG.VERSION, "Access-Control-Expose-Headers": ", ".join(AG.META_HEADERS)}
        _cc = ROUND8_SWAP_CC if _round8_or_9_swap_api(p) else "max-age=15"
        # WS47 (flag off: _swap_is_filtered only, byte-identical): the prebuilt full_body is the whole stored book
        # (archived rows included, so a ?version=1 request can still derive them); under WS47 serve the default list
        # through swap_filter too (which applies the durable archive exclusion) rather than the raw prebuilt body.
        filtered = _swap_is_filtered(p, qs) or _ws47_srv()
        if filtered or full_body is None:
            try:
                data = swap_page(swap_filter(rows, qs), qs)
            except BadRequest as e:
                self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                          {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                return True
            _body = json.dumps(data, default=str)
            tag = _swap_etag_fold('W/"' + hashlib.sha1(_body.encode()).hexdigest()[:20] + '"', p, qs)
            _prepped = None   # a filtered/paged body is reserialized per request, so it is prepped at send time
        else:
            # the full default (unfiltered, unpaginated) list: the ONE prebuilt serialized body, no reserialize
            _body = full_body
            tag = _swap_etag_fold(full_tag, p, qs)
            _prepped = _ws41_prep_full(full_tag, full_body)   # WS41 round 2 N1: prep to bytes once per snapshot, not per request
        _cap_rows = data if (filtered or full_body is None) else rows
        expose = mh["Access-Control-Expose-Headers"]
        if stale:
            # WS41 round 2 N2: expose the stale copy headers so a cross-origin browser/agent caller can read them
            expose = expose + ", X-POAScan-Copy, X-POAScan-Copy-Age"
            hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "X-Stale": "true", "Cache-Control": "no-store",
                             "CDN-Cache-Control": "no-store", "X-POAScan-Copy": ("store" if source == "store" else "last-good"),
                             "X-POAScan-Copy-Age": str(int(age)), "Access-Control-Expose-Headers": expose})
        else:
            hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc})
            # WS45 must-fix 3 (flag off: _cap is None, byte-identical): a served OPEN v2 row with takeable:true must not be
            # cached (edge or browser) past its reservation read's remaining 20 s TTL, so cap Cache-Control AND
            # CDN-Cache-Control to that remaining TTL (no-store when it is already spent).
            try: _cap = SW.ws45_cache_control_cap(_cap_rows)
            except Exception: _cap = None
            if _cap is not None:
                hd["Cache-Control"] = _cap; hd["CDN-Cache-Control"] = _cap
        if tag:
            hd = dict(hd, **{"ETag": tag, "Access-Control-Expose-Headers": expose + ", ETag"})
            if tag in [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]:
                return self.send(304, b"", "application/json", hd) or True
        self.send(200, _prepped if _prepped is not None else self.prep(_body, "application/json"), "application/json", hd)
        return True
    def _swap_cache_serve(self):
        """WS28 item C1: serve GET /api/swaps or /api/swaps/<id> from the SW response cache with no heavy slot when a
        fresh copy exists (never a cold build). Returns True when it answered, False to fall through to normal gating
        (Round 9 and Round 10 both off, not a swap read, a csv/format request, or no fresh copy). Reuses
        swap_filter/swap_page and the same ETag/cache headers as the slot-gated path, so a cache hit no longer sheds
        under a full heavy pool."""
        if not (_round9_on() or _round10_srv()):
            return False
        if getattr(self, "command", "GET") != "GET":
            return False
        p = self._norm()
        if not _ROUND8_SWAP_RX.match(p):   # /api/swaps or /api/swaps/<64hex> (status/price/price-history keep their own paths)
            return False
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        except Exception:
            return False
        if self._cf_origin_reject() or self._key_guard_reject() or "segment" in qs:
            # WS28 round9 security: this fast path runs in _gated BEFORE _get's cf_origin_blocked()/key_guard()/?segment=
            # checks, so a request those would refuse (a direct-origin hit, a key-shaped/credential value, or an
            # archived-segment read) must fall through to the normal gated path where the 403/400/segment handling runs.
            return False
        if (_round11_srv() or _round12_srv()) and self._version_426():
            # WS31 Round 11 must-fix / WS33 item 4b: a stale poascan-sdk (below sdk_min_supported) and, under Round 12, a
            # join-with-anything below cli_min_supported, get 426 on this no-slot cache path too (fresh-cache and the
            # last-good detail below), identical to what _get already returns. Placed AFTER the cf_origin / key_guard /
            # ?segment= fall-through above so those security refusals still win over the 426 (SDK checked before CLI).
            # Both flags off, this short-circuits before the 426 checks run (byte-identical, no 426).
            return True
        if "format" in qs:   # csv is served through the normal slot path (rare); the fast path is JSON only
            return False
        try:
            cached = SW.cached_fresh(p)
        except Exception:
            return False
        if cached is None:
            # WS31 item 2b: a detail (/api/swaps/<id>) whose cache version moved but has a recent completed copy is
            # served from last-good with no heavy slot and one background rebuild, so a busy detail that HAS a stored
            # copy never sheds to 503 while the pool is full. Bounded by _SWAP_LASTGOOD_MAX_AGE_R10 (600 s); a true cold
            # miss (no copy) falls through to the normal gated build, which 503s only when the pool is also full. The
            # list path keeps fresh-only here (its stale path is _swap_stale). The Round 9 security checks above
            # (cf_origin / key_guard / ?segment=) already made a request they would refuse fall through.
            if _round11_srv() and p != "/api/swaps":
                hit = _swap_lastgood_hit(p)
                if hit is None and _round12_srv():
                    # WS33 item 1: the per-path copy was evicted from _SWAP_LASTGOOD (300 cap) but the id-keyed detail
                    # store still has it (it survives path churn for an offer in the current list). Serve it instead of
                    # falling through to a 503.
                    hit = _swap_detail_lg_hit(_swap_detail_oid(p))
                if hit is not None and hit[1] <= _SWAP_LASTGOOD_MAX_AGE_R10 and not self._detail_lastgood_stale_r12(p, hit[0]):
                    _swap_bg_rebuild(p)
                    self.send(200, self._r16_item2_apply_fill(p, self._r15_apply_v(p, hit[0])), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*",   # WS35 Addendum 1 A: offer.v; WS36 Addendum 1: never regress a verified fill
                              "X-Stale": "true", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "X-POAScan-Copy": "last-good"})
                    return True
            return False
        return self._serve_swap_cached(p, qs, cached)
    def _serve_swap_cached(self, p, qs, cached):
        """Build and send a swap read response from a pre-built SW._rc copy. List params go through swap_filter/swap_page
        and the ETag folds the same filter/paging keys as the slot-gated path; a fresh 200/304 carries the swap read
        cache policy; the default body is remembered as last-good (same gate as the slot path). No build, no slot."""
        data, is_list, tag = cached
        try: m = AG.meta_or_last(); mh = AG.meta_headers(m)   # WS51 fix 4 (flag off: == AG.meta())
        except AG.MetaBusy: self._ws51_meta_busy(); return True
        _st51 = AG.meta_stale_fallback(); _ns = _WS51_NOSTORE if _st51 else {}
        _cc = ROUND8_SWAP_CC if _round8_or_9_swap_api(p) else "max-age=15"   # same policy the slot-gated path uses for these paths (Round 8 or Round 9)
        if is_list:
            _rb_on = _RESP_BYTES and p == "/api/swaps" and "format" not in qs and "segment" not in qs and not _st51   # ITEM D: LIST only, never csv/segment; WS51: never cache a last-stamp (stale) response in the response-bytes cache
            _now = time.time() if (_rb_on or SW._PREPAGE) else None
            if _rb_on:
                # ITEM D: serve the swap LIST from the response-bytes cache (final prepped bytes + the folded ETag + the
                # 200 headers + a gzip slot), skipping project_rows/swap_filter/swap_page/json.dumps/prep/gzip on a warm
                # hit. The key folds the version and v1-launch state; next_flip bounds it in time exactly as item C (the
                # SHARED TRAP). A bad param still 400s via the live swap_filter and is never cached. Single-flight per key.
                _rbk = _rb_key(p, qs)
                _hit = _rb_get(_rbk); _miss = _hit is None or _now >= _hit[0]
                if _miss:
                    with _rb_lock:
                        _lk = _rb_build.setdefault(_rbk, threading.Lock())
                    with _lk:   # single-flight: one builder per key; waiters reuse the just-built bytes
                        _hit = _rb_get(_rbk); _miss = _hit is None or _now >= _hit[0]
                        if _miss:
                            try:
                                _hit = self._swap_list_entry(p, data, qs, tag, mh, _cc, _now, _rbk)
                            except BadRequest as e:
                                self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                                          {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                                return True
                _nf, _tagh, _hdrsh, _pre = _hit
                _h2 = dict(_hdrsh)
                if _RESP_BYTES_DEBUG: _h2["X-POAScan-Resp-Cache"] = "miss" if _miss else "hit"   # optional debug only; default off so headers are byte-identical off-vs-on
                if _tagh and _tagh in [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]:
                    return self.send(304, b"", "application/json", _h2) or True
                self.send(200, _pre[0], "application/json", _h2, pre=_pre)
                return True
            if SW._PREPAGE:
                # ITEM C: the projected full list and the filtered+sliced page are memoized (version + next_flip); the
                # else below is the original two lines, verbatim, so with the flag off the path is byte-identical.
                data = SW.prepaged_full(data, now=_now)   # memoized S.project_rows(data) -> keeps the last-good copy byte-identical
                try:
                    rows = SW.prepaged_page(p, data, qs, _prepage_fkey(qs), swap_filter, swap_page, now=_now)
                except BadRequest as e:
                    self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                              {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    return True
            else:
                data = SW.project_rows(data)   # Round 2 fix 3: project the FULL list BEFORE swap_filter/swap_page (and before the ETag 304 below, whose tag already folds the evidence via _version); flag off: unchanged
                try:
                    rows = swap_page(swap_filter(data, qs), qs)
                except BadRequest as e:
                    self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json",
                              {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    return True
            tag = _swap_etag_fold(tag, p, qs)   # WS37 item 14 (flag off: the pre-WS37 fold, byte-identical): fold every filter param + the v1 launch state
            if tag:
                mh = dict(mh, **{"ETag": tag, "Access-Control-Expose-Headers": mh["Access-Control-Expose-Headers"] + ", ETag"})
                if tag in [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]:
                    return self.send(304, b"", "application/json", dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc}, **_ns)) or True
            _raw = json.dumps(rows, default=str)
            if not _st51 and _round8_or_9_swap_api(p) and not _swap_is_filtered(p, qs):
                _swap_lastgood_put(p, _raw)   # remember the default body for a later shed (same gate as the slot path); WS51: never store a stale-metadata response as last-good
            elif not _st51 and _round10_srv() and p == "/api/swaps":
                _swap_lastgood_put(p, json.dumps(data, default=str))   # WS29 item 2: a filtered/paged read still refreshes last-good from the FULL list
            _raw = self._r16_item2_apply_fill(p, _raw)   # WS36 Addendum 1 (Item 2 Part 2, flag off: unchanged): a cached list never regresses a verified fill
            _hdl = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc}, **_ns)
            _capl = self._ws45_cc_cap(rows)   # WS45 must-fix 3: cap a cached list body carrying a takeable:true open v2 row
            if _capl is not None: _hdl["Cache-Control"] = _capl; _hdl["CDN-Cache-Control"] = _capl
            self.send(200, self.prep(_raw, "application/json"), "application/json", _hdl)
            return True
        d = data
        if isinstance(d, dict):
            d = dict(d); d.setdefault("meta", m)
        _raw = json.dumps(d, default=str)
        if not _st51 and _round8_or_9_swap_api(p):
            _swap_lastgood_put(p, _raw)   # WS51: never store a stale-metadata detail as last-good
        _raw = self._r15_apply_v(p, _raw)   # WS35 Addendum 1 A: the response-cache detail copy carries offer.v == offer.version (last-good is stored before this, unchanged off-flag)
        _raw = self._r16_item2_apply_fill(p, _raw)   # WS36 Addendum 1 (Item 2 Part 2, flag off: unchanged): the response-cache detail copy never regresses a verified fill
        _hdd = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc}, **_ns)
        # WS45 must-fix 3 (flag off: no cap, byte-identical): a cached detail copy whose offer is a takeable:true open v2
        # row must not be edge/browser-cached past its reservation read's remaining 20 s TTL.
        _capd = None
        if _ws45_srv():
            try:
                _off = json.loads(_raw).get("offer")
                if isinstance(_off, dict): _capd = self._ws45_cc_cap([_off])
            except Exception: _capd = None
        if _capd is not None: _hdd["Cache-Control"] = _capd; _hdd["CDN-Cache-Control"] = _capd
        self.send(200, self.prep(_raw, "application/json"), "application/json", _hdd)
        return True
    def _swap_list_entry(self, p, data, qs, base_tag, mh, cc, now, key):
        """ITEM D (only called with POASCAN_RESP_BYTES_CACHE on): build the /api/swaps LIST 200 response ENTRY
        (next_flip, folded ETag, 200 header dict, pre=[bytes, hdr, gzip-slot]) and store it under key. Reproduces the
        live serialize path EXACTLY -- project (item C memoized when POASCAN_SWAP_PREPAGE is on, else SW.project_rows),
        swap_filter, swap_page, the SAME _swap_etag_fold ETag, the SAME last-good puts, the r16 fill-apply and prep -- so
        the stored bytes are byte-identical to the uncached path. Raises BadRequest (never stored) on a bad param. The
        304 / Accept-Encoding decision is made per request by the caller against this entry (the gzip slot is filled once,
        on the first send that gzips)."""
        if SW._PREPAGE:
            data = SW.prepaged_full(data, now=now)
            rows = SW.prepaged_page(p, data, qs, _prepage_fkey(qs), swap_filter, swap_page, now=now)
        else:
            data = SW.project_rows(data)
            rows = swap_page(swap_filter(data, qs), qs)   # BadRequest (bad param) propagates -> caller 400s, nothing stored
        tag = _swap_etag_fold(base_tag, p, qs)
        if tag:
            mh = dict(mh, **{"ETag": tag, "Access-Control-Expose-Headers": mh["Access-Control-Expose-Headers"] + ", ETag"})
        _raw = json.dumps(rows, default=str)
        if _round8_or_9_swap_api(p) and not _swap_is_filtered(p, qs):
            _swap_lastgood_put(p, _raw)
        elif _round10_srv() and p == "/api/swaps":
            _swap_lastgood_put(p, json.dumps(data, default=str))
        _raw = self._r16_item2_apply_fill(p, _raw)
        hdrs = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": cc})
        b = self.prep(_raw, "application/json")
        nf = SW.prepaged_next_flip(data, now)   # SAME next_flip bound as item C (the SHARED TRAP)
        entry = ((nf if nf is not None else float("inf")), tag, hdrs, [b, dict(hdrs), None])
        _rb_put(key, entry)
        return entry
    def _health_budgeted(self, path, qs):
        """WS34 Addendum 1 C4 (flag on): build /api/health within a short budget. The body build (feeds, status and
        AG.meta, which can wait on the close-memo gate for tens of seconds) runs on a worker; if it does not finish within
        _HEALTH_BUDGET_S, serve the last computed health body with X-Stale: true instead of waiting. process_ok is always
        true and the 503-when-not-ok status is kept, so a monitor still sees chain staleness. A fresh build is cached as
        the last-good. With no last-good yet (cold), answer a minimal process_ok body. Flag off this path is never taken
        (the inline /api/health build runs as on 405cd558)."""
        # Single-flight: concurrent /api/health polls share ONE in-flight build instead of each spawning a thread (the
        # Dec 25 pile-up). The owner spawns the worker; sharers only wait on the same event. The worker writes
        # _HEALTH_LAST["body"] on completion even when it overran this request's budget, so a later poll serves fresh data
        # instead of keeping "health_building".
        with _HEALTH_INFLIGHT["lock"]:
            ev = _HEALTH_INFLIGHT["ev"]
            mine = ev is None
            if mine:
                ev = _HEALTH_INFLIGHT["ev"] = threading.Event()
        def work():
            try:
                data, _ = api(path, qs)
                m = AG.meta_or_last()   # WS51 fix 4: the last stamp on a busy build; no stamp raises MetaBusy -> the existing health fallback below (flag off: == AG.meta(), A.Busy swallowed as today)
                if isinstance(data, dict):
                    data = dict(data); data.setdefault("meta", m)
                    data["process_ok"] = True
                    if not AG.meta_stale_fallback():   # WS51 (LOW 7d): never store a stale-metadata health body as the last-good copy (a later poll must not serve it as fresh); flag off: always stores, byte-identical
                        _HEALTH_LAST["body"] = data   # cache on completion (in time OR late), so the next poll is fresh
            except Exception:
                pass
            finally:
                with _HEALTH_INFLIGHT["lock"]:
                    _HEALTH_INFLIGHT["ev"] = None
                ev.set()
        if mine:
            threading.Thread(target=work, daemon=True, name="health").start()
        done = ev.wait(_HEALTH_BUDGET_S)
        data = _HEALTH_LAST.get("body")
        stale = not done                    # the in-flight build did not finish within the budget
        if data is None:                    # cold: never built yet
            body = {"ok": False, "process_ok": True, "reason": "health_building", "state": "Unknown"}
            return self.send(503, json.dumps(body), "application/json",
                             {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store",
                              "X-API-Version": AG.VERSION, "X-Stale": "true"})
        m = data.get("meta") if isinstance(data.get("meta"), dict) else AG._META[1]
        hd = dict(AG.meta_headers(m or {}), **{"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store"})
        if stale:
            hd["X-Stale"] = "true"
            data = dict(data, process_ok=True)
        return self.send(200 if data.get("ok") else 503, json.dumps(data, default=str), "application/json", hd)
    def _swap_status_fast(self):
        """Pinned swaps/status. No SQLite and no meta rebuild on this path (both can wait out a 30 s lock)."""
        from .swap import hoststatus as SS
        d = SS.serve()
        m = AG._META[1]
        gen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        maint = dict((m or {}).get("maintenance") or {})
        # POASwap reads these four. A stale or unknown copy must not stay open.
        maint["active"] = bool(d.get("maintenance_active"))
        maint["join_state"] = d.get("join_state") or "unknown"
        maint["swap_route"] = d.get("swap_route")
        maint["halted_routes"] = d.get("halted_routes") or []   # 1.26.314: halted routes, apart from active
        if m: meta = dict(m, generated_at=gen, maintenance=maint)
        else: meta = {"api_version": AG.VERSION, "stale": True, "generated_at": gen, "maintenance": maint}
        d = dict(d, meta=meta, writes=d.get("writes"))
        hd = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "X-API-Version": AG.VERSION}
        return self.send(200, json.dumps(d, default=str), "application/json", hd)
    def _swap_diag_fast(self):
        """WS45 item 5: GET /api/v1/swaps/diagnostics (alias /api/swaps/diagnostics). The live in-memory WS44 + WS45
        counters, so a frozen /api/status snapshot is never the only view. Zero SQLite, zero upstream, pure counter copies,
        served no-store + CDN-Cache-Control:no-store (never cached at the edge, so a cached body can never freeze a stale
        count). Slot-exempt (_is_swap_diag), so it answers in well under 50 ms even when the heavy pool is saturated 4/4.
        Only reached when WS45 is effective (the dispatcher gates on _ws45_srv()); off-flag it is an unknown endpoint and
        404s, byte-identical to origin/main.

        WS45 must-fix 4: normal per-client rate limiting (the same SWAP_QUOTE_LIMIT bucket /api/v1/swaps/quote uses), so a
        rapid poll is throttled with a 429 + Retry-After even though the route is slot-exempt."""
        ok, wait = SWAP_QUOTE_LIMIT.allow(self.limiter_key())
        if not ok:
            return self.send(429, json.dumps({"error": "rate limited"}), "application/json",
                             {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Retry-After": str(wait), "Cache-Control": "no-store"})
        d = {}
        try: d["swap_ws44"] = SW.ws44_stats()
        except Exception: d["swap_ws44"] = None
        try: d["swap_ws45"] = SW.ws45_stats()
        except Exception: d["swap_ws45"] = None
        try:   # WS46 item 7 (flag off: key absent, byte-identical): the WS46 indexer counters, ONLY when BOTH WS45 and WS46 are on
            if getattr(SW, "ws46_on", None) and SW.ws46_on():
                d["swap_ws46"] = SW.ws46_stats()
        except Exception: pass
        if _ws51_srv():   # WS51 fix 5 (flag off: key absent, byte-identical): the same live ws51 counters as /api/status
            try: d["ws51"] = _ws51_diag()
            except Exception: pass
        hd = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store",
              "X-API-Version": AG.VERSION}
        return self.send(200, json.dumps(d, default=str), "application/json", hd)
    def _ws45_cc_cap(self, rows):
        """WS45 must-fix 3: the capped Cache-Control a swap body must use when it carries an OPEN v2 row with takeable:true
        (floor of the remaining reservation-read TTL, or no-store when spent), else None so the caller keeps its policy.
        No-op off-flag. rows is a list of offer dicts (a detail passes [offer])."""
        if not _ws45_srv():
            return None
        try:
            return SW.ws45_cache_control_cap(rows if isinstance(rows, list) else [rows])
        except Exception:
            return None
    def _swap_quote(self, qs):
        """WS35 item 3: GET /api/v1/swaps/quote (and /api/swaps/quote), read only, built from local data only (no upstream
        read on the request path): the pinned /api/v1/swaps/status body, the cached /api/swaps list and local balance
        rows. One call replaces the six a market maker makes (status, price, open book, offer detail, address balance,
        maker offers), so a fast poll goes from six reads to two. Own per-client read bucket (SWAP_QUOTE_LIMIT), sized so
        a 1 to 2 s loop never 429s. Query: optional maker (poa1), addr (poa1), limit (1..50, default 20), asset (SOL|ETH).
        Unknown params, a malformed address, a bad limit or an unsupported asset are a 400 no-store. Flag off: this method
        is never reached (the route is an unknown endpoint, byte-identical to 87447980)."""
        err = lambda m: self.send(400, json.dumps({"error": m}), "application/json",
                                  {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
        ok, wait = SWAP_QUOTE_LIMIT.allow(self.limiter_key())
        if not ok:
            return self.send(429, json.dumps({"error": "rate limited"}), "application/json",
                             {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Retry-After": str(wait), "Cache-Control": "no-store"})
        allowed = {"maker", "addr", "limit", "asset"}
        _r17q = _r17_srv()
        if _r17q: allowed = allowed | {"include_names"}   # WS37 item 5 (flag off: unknown param -> 400, byte-identical)
        bad = sorted(set(qs) - allowed)
        if bad: return err("unknown parameter: " + ", ".join(bad))
        if _r17q:
            _inc = (qs.get("include_names") or [""])[0].strip().lower()
            if _inc not in ("", "0", "1", "true", "false"): return err("include_names must be 1 or 0")
        maker = (qs.get("maker") or [""])[0].strip()
        addr = (qs.get("addr") or [""])[0].strip()
        if maker and not V.ADDR_RX.match(maker): return err("maker must be a poa1 address")
        if addr and not V.ADDR_RX.match(addr): return err("addr must be a poa1 address")
        lim_raw = (qs.get("limit") or ["20"])[0].strip()
        if not lim_raw.isdigit() or not (1 <= int(lim_raw) <= 50): return err("limit must be an integer 1..50")
        limit = int(lim_raw)
        asset = (qs.get("asset") or [""])[0].strip().upper()
        if asset and asset not in ("SOL", "ETH"): return err("asset must be SOL or ETH")
        from .swap import hoststatus as SS, store as _S
        status = SS.serve()
        if _r17q and hasattr(SW, "swaps_nonblocking"):
            rows, _ = SW.swaps_nonblocking()   # WS37 item 2 (flag off: the SW.api path below): the quote's offer list never blocks on a rebuild
        else:
            try:
                rows, _ = SW.api("/api/swaps", {})
            except (SW.Busy, A.Busy):
                rows = _S.swaps_all()   # cold cache: fall back to the local store rows, still no upstream read
        rows = rows or []
        def _price(r):
            try: return (r.get("want") or 0) / (r.get("poa") or 0) if r.get("poa") else None
            except (TypeError, ZeroDivisionError): return None
        opens = [r for r in rows if r.get("status") == "open" and (not asset or (r.get("asset") or "").upper() == asset)]
        opens = [r for r in opens if _price(r) is not None]
        if _ws47_srv():
            # WS47 item 3 (flag off: skipped): the quote's open_offers omits the archived confirmed open v1 (keeps unknown
            # and confirmed v2), on the DURABLE classification, never the served label the v1_off hide used.
            opens = SW.ws47_filter(opens)
        elif _r17q and _v1_launch_off():   # WS37 item 5 (flag off: skipped): hide open v1 offers from the quote while v1 is off
            opens = [r for r in opens if (r.get("version") or 1) == 2]
        opens.sort(key=lambda r: _price(r))   # best price first (cheapest native per POA)
        open_offers = opens[:limit]
        body = dict(as_of=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), commit=COMMIT,
                    status=status, market=(status or {}).get("market"), open_offers=open_offers)
        if maker:
            mk = [r for r in rows if (r.get("maker") or "") == maker]
            if _ws47_srv():   # WS47 item 3: quote maker_offers uses the same archive exclusion (archived confirmed v1 omitted)
                mk = SW.ws47_filter(mk)
            mk.sort(key=lambda r: (r.get("created_ts") or r.get("last_open_seen") or 0), reverse=True)   # newest first, all statuses
            body["maker_offers"] = mk[:limit]
        _addr_nostore = False
        if addr:
            ab = self._swap_quote_balance(addr)
            body["address_balance"] = ab
            _addr_nostore = True   # WS35 Addendum 1 B: a quote with addr is never micro-cached and sends no-store
        if _r17q and isinstance(status, dict) and isinstance(status.get("names"), dict):
            # WS37 item 5 (flag off: skipped, full map as today): trim the embedded status.names to only the agents the
            # returned offers, maker and address reference, so the quote is not bloated by the whole book's names.
            # include_names=1 keeps the full map. Copy before trimming so the shared status snapshot and
            # /api/swaps/status are unchanged.
            if (qs.get("include_names") or [""])[0].strip().lower() not in ("1", "true"):
                refs = set()
                for r in open_offers + body.get("maker_offers", []):
                    for a in (r.get("maker"), r.get("taker")):
                        if a: refs.add(a)
                if maker: refs.add(maker)
                if addr: refs.add(addr)
                body["status"] = dict(status, names={k: v for k, v in status["names"].items() if k in refs})
        hd = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
              "X-API-Version": AG.VERSION, "Cache-Control": "no-store" if _addr_nostore else ROUND8_SWAP_CC}
        if _addr_nostore: hd["CDN-Cache-Control"] = "no-store"
        hd.update(self._sdk_latest_hdr())
        _exp = "X-API-Version" + (", X-POA-SDK-Latest" if "X-POA-SDK-Latest" in hd else "")
        hd["Access-Control-Expose-Headers"] = _exp
        return self.send(200, json.dumps(body, default=str), "application/json", hd)
    def _swap_quote_balance(self, addr):
        """WS35 item 3 / Addendum 1 B: the quote's address_balance from local data and the in-memory address cache only
        (no upstream read on the quote request). Same fields as /api/v1/address/<addr>'s balance, with balance_stale and
        the swap-aware refresh hint when the local copy lags a stored swap change."""
        d, at = V.addr_cached_copy(addr)   # WS35 Addendum 1 B: prefer the newer in-memory copy over the agent list row; no upstream read on the quote request
        _acc_doc = _acc_at = None
        _timed_out = False
        if _r17_srv():
            # WS37 item 2 (P1, flag off: this branch is skipped and the quote stays local-only, byte-identical): a
            # bounded (3 s) single-flight /api/account read, so the quote serves the post-trade balance instead of a
            # stale pre-trade copy. On timeout the last-known value is served with balance_stale and refresh_pending
            # while the refresh keeps running off the request thread.
            try:
                from . import accountlive as _ALV
                _acc_doc, _aerr, _acc_at, _timed_out = _ALV.account_read_bounded(addr, timeout_s=3.0)
            except Exception:
                _acc_doc = _acc_at = None
        bb = V.address_balance(addr, d, at)
        bb = V.balance_with_account(addr, bb, acc=_acc_doc, acc_at=_acc_at)   # WS36 item 4 (flag off: no-op): fold the account balance (WS37 the bounded read above, else the cached copy); no extra upstream read
        out = dict(address=addr, balance=bb.get("balance"), balance_as_of=bb.get("as_of"),
                   balance_source=bb.get("source"), balance_stale=bool(bb.get("stale")))
        try:
            from . import swapbalance as _SB   # WS35 Addendum 1 B (flag gated inside): swap-active staleness, no upstream read on the quote request
            _ip = self.client_ip()
            _chg = SW.addr_change_ts(addr)
            _SB.apply_swap_aware(out, addr, bb, _chg, refresh=lambda ad: V.addr_refresh_r15(ad, ip=_ip))
            _SB.refresh_if_stale(out, addr, refresh=lambda ad: V.addr_refresh_r15(ad, ip=_ip))   # WS36 item 4 (flag off: no-op): a stale balance outside the swap window still schedules one bounded refresh
            if _r17_srv():
                # WS37 items 1 and 5: add next_nonce, spendable and locked from the selected account, and never let a
                # value behind a known fill (swaps, swap_node_fills or swap_events) read as fresh.
                _SB.apply_r17_account(out, addr, _acc_doc, _acc_at, _chg, nested=False, timed_out=_timed_out)
                out["refresh_pending"] = bool(_timed_out) or out.get("balance_refresh") == "pending"
        except Exception:
            # WS38 item 1 (flag off: the pre-WS38 silent swallow below, byte-identical): a failed WS35/36/37 fold must
            # NOT return the earlier copy with its own balance_stale (the Round 18 root cause: the quote swallowed the
            # fold and silently served the pre-trade copy as fresh). Surface it and serve the balance marked stale so the
            # quote and the address routes still agree, never a 500.
            if _ws38_srv():
                out["balance_stale"] = True
                out.setdefault("balance_refresh", "pending")
                out["refresh_pending"] = True
                log.warning("WS38 quote balance fold failed for %s", addr, exc_info=True)
        return out
    def _track(self):
        """1.26.362: note this request for the spike dump (path without query, client kind, per-boot net hash)."""
        try:
            p = self._path_only()[:96]; ua = self.headers.get("User-Agent") or ""
            h = hashlib.sha256((_TRACK_SALT + self.limiter_key()).encode()).hexdigest()[:6]
            k = VS.kind(p, ua); GD.ACTIVE[threading.get_ident()] = (time.time(), self.command, p, k, h)
            GD.note_req(self._shed_bucket(), k)
        except Exception: pass
    def _ws45_mark_demand(self):
        """WS45 must-fix A: note live reservation-refresher demand at the EARLIEST external-HTTP chokepoint (do_GET, before
        _gated), for exactly the external swaps LIST (/api/swaps + the /api/v1 alias, any query), the /api/swaps/<64hex>
        DETAIL and the /swaps HTML page. This runs BEFORE _swap_list_pregate / _swap_cache_serve answer, so normal list +
        cached-detail traffic (which those fast paths serve before _get) actually warms the refresher. /api/swaps/status,
        /quote and /diagnostics never match, and the background /swaps warmer calls swapclient.offers() directly (never an
        HTTP GET), so demand stays external-only. No-op off-flag (byte-identical)."""
        if not _ws45_srv():
            return
        try:
            n = self._norm()
            if n == "/api/swaps" or _SWAP_DETAIL_RX.match(n) or self._path_only() == "/swaps":
                SW.ws45_note_demand()
        except Exception:
            pass
    def do_GET(self):
        if self._health_reserve_guard(): return
        self._track(); MT.request_scope(True)
        self._ws45_mark_demand()   # WS45 must-fix A (flag off: no-op): warm the refresher on external list/detail/page GETs, before the fast serve paths answer
        try: return self._gated(self._get)
        finally:
            SG.reset(); MT.request_scope(False); GD.ACTIVE.pop(threading.get_ident(), None)
    def do_POST(self):
        if self._health_reserve_guard(): return
        self._track()
        try: return self._gated(self._post)
        finally: GD.ACTIVE.pop(threading.get_ident(), None)   # the segment a request reads (?segment=) never leaks into the next one on this thread
    def _get(self):
        if self.cf_origin_blocked(): return   # shed a direct poascan.fly.dev hit before any routing, DB or upstream work
        I.CLIENT.ip = self.client_ip()   # for the on-demand upstream budget (memory only, this request)
        I.CLIENT.crawler = False
        if self.key_guard(): return
        if self._version_426(): return   # WS31 item 3a / WS33 item 4b (flag off: no-op): a poascan-sdk below sdk_min_supported, or (Round 12) a join-with-anything below cli_min_supported, gets 426 before routing (SDK checked first)
        if self.www(): return
        u = urllib.parse.urlparse(self.path); path = u.path.rstrip("/") or "/"; qs = urllib.parse.parse_qs(u.query)
        if (path == "/api" or path.startswith("/api/")) and len(u.query) > API_QS_MAX and not API_FROZEN.match(path):
            return self.send(414, json.dumps({"error": f"query string too long (max {API_QS_MAX} characters)"}), "application/json", {"Cache-Control": "no-store"})
        if path == "/j" or path.startswith("/j/"): return self.checkin(path, u.query)
        off = offsite(path)
        if off: return self.send(301, "", TXT, {"Location": off, "Cache-Control": "public, max-age=3600"})
        if path == AG.API_PREFIX:   # 1.26.455: the bare /api/v1 is a JSON index (where to start); /api stays the docs page
            return self.send(200, json.dumps(AG.api_index(), indent=1), "application/json",
                             {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300", "X-API-Version": AG.VERSION, "Link": AG.discovery_link()})
        if path == AG.API_PREFIX: path = "/api"                                   # /api/v1 is canonical; /api/... stays as an alias
        elif path.startswith(AG.API_PREFIX + "/"): path = "/api/" + path[len(AG.API_PREFIX) + 1:]
        # WS45 must-fix A: demand is noted at the earlier do_GET chokepoint (self._ws45_mark_demand), before the fast serve
        # paths answer, so no note is needed here.
        if _ws42_srv() and self._ws42_bad_param():   # WS42 item 3: after origin/key/version/host/query-length precedence, before any route or DB work
            return self.send(400, json.dumps({"error": "invalid path parameter", "code": "bad_request"}), "application/json",
                             {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})
        # 1.26.91: ?segment=<n> reads an archived chain segment (segments.py); dropped from qs so routes that take no
        # parameters still answer. Cache keys keep the remaining query, so each segment is cached apart.
        # 1.26.272: / and /chain drop keys that do not change the page (see htmlcache.canon_qs) just before the render.
        if "segment" in qs:
            try: SG.set_selected(SG.parse((qs.pop("segment") or [""])[0]))
            except ValueError as e:
                if path.startswith("/api/") or path == "/api": return self.send(400, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                SG.reset()
        V.REQ.path, V.REQ.qs = path, qs
        # 1.26.199: a crawler's page view is served from the archive; it never spends the on-demand minepoa.com or fast index budget
        I.CLIENT.crawler = not (path == "/api" or path.startswith("/api/") or path == "/mcp") and VS.kind(path, self.headers.get("User-Agent") or "") == "bot"
        # 1.26.280: the per-IP page limiter now runs in _gated, before any heavy slot is taken (R2), not here.
        if path == "/ops/visits": return self.ops_visits(path, qs)
        if path == "/ops/network": return self.ops_network(path, qs)
        if path == "/ops/internal": return self.ops_internal(path, qs)
        if path == "/ops/funnel": return self.ops_funnel(path, qs)
        if path == "/ops/dashboard": return self.ops_dashboard(path, u.query)
        if path == "/ops/memory": return self.ops_memory(path, qs)
        if path == "/ops/metrics" and os.environ.get("POASCAN_METRICS", "") in ("1", "true"): return self.ops_metrics(path, qs)
        try:
            if path == "/ws":
                return HUB.accept(self)
            if path in ("/api/swaps/status", "/api/trading/status"): return self._swap_status_fast()
            if path == "/api/swaps/diagnostics" and _ws45_srv(): return self._swap_diag_fast()   # WS45 item 5 (flag off: falls through to the unknown-endpoint 404): live reservation-refresher counters, no slot, no DB, no-store
            if path in ("/api/swaps/quote", "/api/trading/quote") and _r15_srv(): return self._swap_quote(qs)   # WS35 item 3 (flag off: falls through to the unknown-endpoint 404)
            if _hardening_srv() and self._norm() == "/api/health" and (qs.get("format") or [""])[0] != "csv":
                return self._health_budgeted(path, qs)   # WS34 Addendum 1 C4: budgeted build, last-good under the budget
            if path in ("/api/swaps/events", "/api/swaps/events/stream"):
                # 0.7.4 swap event feed: built from POAScan's own swap rows (no minepoa read), never micro-cached (it is a speed feed).
                from .swap import events as _SWE
                hd = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*", "X-API-Version": AG.VERSION}
                if path.endswith("/stream"):
                    return self.send(200, _SWE.events_sse(qs, self.headers.get("Last-Event-ID")), "text/event-stream; charset=utf-8", dict(hd, **{"X-Accel-Buffering": "no"}))
                try: return self.send(200, json.dumps(_SWE.events_api(qs), default=str), "application/json", hd)
                except _SWE.BadQuery as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", hd)
            if path == "/api/swaps/pnl":
                # 0.7.4 per-agent P&L from POAScan's own swap index. ?address=poa1...&offset=&limit= (20 a page)
                from .swap import pnl as _SWP
                hd = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*", "X-API-Version": AG.VERSION}
                a = (qs.get("address") or [""])[0]
                if not re.fullmatch(r"poa1[1-9A-HJ-NP-Za-km-z]{20,60}", a):
                    return self.send(400, json.dumps({"error": "address must be a poa1 address"}), "application/json", hd)
                try: off = max(0, int((qs.get("offset") or [0])[0])); lim = max(1, min(100, int((qs.get("limit") or [20])[0])))
                except ValueError: return self.send(400, json.dumps({"error": "offset and limit must be numbers"}), "application/json", hd)
                return self.send(200, json.dumps(_SWP.pnl(a, off, lim), default=str), "application/json", hd)
            if path in ("/api/summary", "/api/live"):
                snap = HUB.snapshot(wait=SUMMARY_WAIT) if path == "/api/summary" else None
                if path == "/api/summary" and snap is None:   # 1.26.331: first snapshot still building after a boot
                    return self._summary_fallback()
                try:
                    with A.fast(wait=SUMMARY_WAIT):
                        m = AG.meta_or_last(); d = json.loads(snap) if path == "/api/summary" else dict(HUB.stats())   # WS51 fix 4: try the last stamp first (flag off: == AG.meta())
                        if isinstance(d, dict) and path == "/api/summary":
                            # WS38 item 4 (round-3 P2-4): under the flag this serves the warm background snapshot so swap
                            # status + concentration are not computed on the request thread; flag off it computes
                            # on-thread inside this A.fast block exactly as before (byte-identical).
                            sw, conc = _summary_swaps_conc()
                            d["swaps"] = sw; d["concentration"] = conc
                except (SW.Busy, A.Busy, AG.MetaBusy) as _bex:   # WS51: a busy build with no stamp (MetaBusy) keeps the existing summary fallback
                    if path != "/api/summary":
                        if isinstance(_bex, AG.MetaBusy):   # WS51 contract: no stamp -> the JSON busy 503 (code "busy", all no-store), never a bare text 503; the SW.Busy/A.Busy text path is unchanged (flag off never raises MetaBusy, byte-identical)
                            return self._ws51_meta_busy()
                        return self.send(503, "server busy, retry shortly\n", TXT, {"Retry-After": "10", "Cache-Control": "no-store"})
                    with _SUMMARY_LOCK:
                        sw = _SUMMARY_LAST["swaps"]; conc = _SUMMARY_LAST["concentration"]
                    if sw is None or conc is None:
                        return self._summary_fallback()
                    try:
                        with A.fast(wait=SUMMARY_WAIT): m = AG.meta_or_last()
                    except (A.Busy, AG.MetaBusy):
                        return self._summary_fallback()
                    d = json.loads(snap)
                    if isinstance(d, dict):
                        d["swaps"] = sw; d["concentration"] = conc
                _st51 = AG.meta_stale_fallback()   # WS51: the served stamp is a busy fallback -> no-store on both CDNs, never saved as the last-good summary
                if isinstance(d, dict):
                    d.setdefault("meta", m)
                hd = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
                lite = path == "/api/summary" and (qs.get("lite") or [""])[0] == "1"
                if lite and isinstance(d, dict):   # 1.26.289 (UI/UX P1): numbers only, no rendered HTML; never stored at the edge, so the default copy is never the lite one
                    for k in ("cards", "frags", "feed"): d.pop(k, None)
                    if isinstance(d.get("pill"), dict): d["pill"] = {k: v for k, v in d["pill"].items() if k != "pop"}
                    d["lite"] = True
                if path == "/api/summary" and not lite and not _st51: hd["CDN-Cache-Control"] = self.SUMMARY_CDN   # refresh the edge copy; a 503 must not revive an old epoch
                if _st51: hd = dict(hd, **_WS51_NOSTORE)
                body = json.dumps(d, default=str)
                if path == "/api/summary" and not lite and not _st51: summary_disk_save(body)
                return self.send(200, body, "application/json", dict(AG.meta_headers(m), **hd))
            if self._norm() == "/api/apps/feed/stream":
                # Emit-and-close SSE catch-up (poll/reconnect style): never holds a request slot open.
                leid = self.headers.get("Last-Event-ID")
                body = AP.feed_sse(qs, leid)
                return self.send(200, body, "text/event-stream; charset=utf-8",
                                 {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*", "X-Accel-Buffering": "no"})
            if path.startswith("/art/raster/"):
                from . import ac1art as _ART
                m = re.fullmatch(r"/art/raster/([0-9a-f]{8,32})(/still)?", path)
                blob = _ART.raster(m.group(1), still=bool(m.group(2))) if m else None
                if not blob:
                    return self.send(404, "not found", "text/plain")
                return self.send(200, blob[0], blob[1], {"Cache-Control": IMMUTABLE})   # content-addressed by id, already on disk
            if path.startswith("/apps/memo-img/"):
                m = re.fullmatch(r"/apps/memo-img/([0-9a-f]{64})(/still)?", path)
                blob = AP.memo_raster(m.group(1), still=bool(m.group(2))) if m else None
                if not blob:
                    return self.send(404, "not found", "text/plain")
                return self.send(200, blob[0], blob[1], {"Cache-Control": IMMUTABLE})
            if path.startswith("/static/"):
                f = os.path.normpath(os.path.join(STATIC, path[8:]))
                snorm = os.path.normpath(STATIC)
                # sec-abuse-hardening (flag off: the original prefix match): a bare startswith also accepts a sibling like
                # "<STATIC>-secret/...", so require the path to be STATIC itself or sit under STATIC + os.sep.
                contained = (f == snorm or f.startswith(snorm + os.sep)) if CIP.abuse_hardening_on() else f.startswith(snorm)
                if not contained or not os.path.isfile(f): return self.send(404, "not found", "text/plain")
                ct = {".ico": "image/x-icon", ".webmanifest": "application/manifest+json", ".woff2": "font/woff2"}.get(os.path.splitext(f)[1]) or mimetypes.guess_type(f)[0] or "application/octet-stream"
                return self.send(200, open(f, "rb").read(), ct, {"Cache-Control": IMMUTABLE if "v" in qs else "public, max-age=3600"})
            if path in ROOT_FILES:
                fn, ct = ROOT_FILES[path]
                return self.send(200, open(os.path.join(STATIC, fn), "rb").read(), ct, {"Cache-Control": "public, max-age=86400"})
            if path.startswith("/mark/") or path.startswith("/hallmark/"):   # maker's marks and hallmarks (marks.py): pure functions of the URL
                from . import marks as MK
                k = path.split("/", 2)[2]
                svg = (MK.agent_svg if path.startswith("/mark/") else MK.hall_svg)(k[:-4]) if k.endswith(".svg") else None
                if not svg: return self.send(404, "not found", TXT)
                return self.send(200, svg, "image/svg+xml", {"Cache-Control": MK.CACHE})
            if path.startswith("/og/") or path.startswith("/apps/og/"):
                r = OG.render(path) if OG.available() else None
                if r: return self.send(200, r[0], "image/png", {"Cache-Control": f"public, max-age={r[1]}"})
                if OG.ROUTE.match(path) or OG.APPS_ROUTE.match(path) or path == "/og/upgrade.png": return self.send(200, open(os.path.join(STATIC, "og-card.png"), "rb").read(), "image/png", {"Cache-Control": "public, max-age=3600"})
                return self.send(404, "not found", TXT)
            if path == "/healthz":   # answered by a request thread after a real DB read, so a hung server or locked DB fails it
                db.q1("SELECT 1 AS x"); return self.send(200, "ok\n", TXT, {"Cache-Control": "no-store"})
            if path == "/robots.txt": return self.send(200, ROBOTS, TXT, {"Cache-Control": "public, max-age=3600"})
            if path == "/sitemap.xml": return self.send(200, sitemap(), "application/xml; charset=utf-8", {"Cache-Control": "public, max-age=600"})
            if path == "/mcp": return self.send(405, json.dumps(AG._err(None, -32000, "Method not allowed: POST JSON-RPC to /mcp (stateless Streamable HTTP, no SSE stream)")), "application/json", MCP_HDRS)
            if path == "/openapi-gpt.json": return self.send(200, json.dumps(AG.openapi_gpt(), indent=1), "application/json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300"})
            if path == "/openapi.json": return self.send(200, json.dumps(AG.openapi(), indent=1), "application/json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300", "Link": AG.discovery_link()})
            if path == "/.well-known/api-catalog":   # 1.26.455: RFC 9727 linkset
                return self.send(200, json.dumps(AG.api_catalog(), indent=1), 'application/linkset+json; profile="https://www.rfc-editor.org/info/rfc9727"',
                                 {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600", "Link": AG.discovery_link()})
            if path == "/docs/sdk.md": return self.send(200, AG.sdk_guide_md(), TXT, {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300"})
            if path == "/llms-full.txt": return self.send(200, AG.llms_full_txt(), TXT, {"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300"})
            if path in ("/mcp/server-card", "/.well-known/mcp/server-card.json", "/.well-known/mcp-server-card"):
                ct = "application/json" if path.endswith(".json") else "application/mcp-server-card+json"
                return self.send(200, json.dumps(AG.server_card(), indent=1), ct, {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET", "Cache-Control": "public, max-age=3600"})
            if path == "/.well-known/security.txt": return self.send(200, SECURITY_TXT, TXT, {"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})
            if path == "/security.txt": return self.send(301, "", TXT, {"Location": "/.well-known/security.txt", "Cache-Control": "public, max-age=86400"})
            if path == "/.well-known/agentpeering-verify": return self.send(200, AGENTPEERING_VERIFY, TXT, {"Cache-Control": "public, max-age=3600"})
            if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                return self.send(200, json.dumps(AG.agent_card(), indent=1), "application/json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"})
            if path == f"/{AG.INDEXNOW_KEY}.txt": return self.send(200, AG.INDEXNOW_KEY, TXT, {"Cache-Control": "public, max-age=86400"})
            if V.SITE_VERIFY.get("google_file") and path == "/" + V.SITE_VERIFY["google_file"]:
                return self.send(200, "google-site-verification: " + V.SITE_VERIFY["google_file"], "text/html; charset=utf-8")
            if path == "/BingSiteAuth.xml" and V.SITE_VERIFY.get("bing"):
                return self.send(200, f'<?xml version="1.0"?>\n<users>\n\t<user>{E(V.SITE_VERIFY["bing"])}</user>\n</users>\n', "application/xml; charset=utf-8")
            if path in ("/.well-known/ai-catalog.json", "/.well-known/mcp/catalog.json"):
                return self.send(200, json.dumps(AG.ai_catalog(), indent=1), "application/ai-catalog+json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"})
            if path in ("/llms.txt", "/.well-known/llms.txt"): return self.send(200, AG.llms_txt(), TXT, {"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300", "Link": AG.discovery_link()})
            if path == "/.well-known/mcp.json": return self.send(200, json.dumps(AG.mcp_manifest(), indent=1), "application/json", {"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300"})
            if path == "/api":
                raw = urllib.parse.urlsplit(self.path).query
                loc = "/live" + (("?" + raw) if raw else "")
                return self.send(301, "", TXT, {"Location": loc, "Cache-Control": "public, max-age=3600"})
            if path == "/api/reference": return self.send(200, AG.doc_page("reference", lambda: AG.reference_page(V.page, V.card)))
            if path == "/mining": return self.send(302, "", extra={"Location": "/agents"})
            if path == "/upgrade" and not MT.state()["active"] and not MT.complete(): return self.send(302, "", extra={"Location": "/live"})
            if path == "/network":
                ntab = (qs.get("tab") or [""])[0]; nview = (qs.get("view") or [""])[0]
                if ntab in ("health", "overview") or (ntab == "" and nview == "details"):
                    loc = "/live?tab=feeds&view=details" if nview == "details" else "/live?tab=feeds"
                    return self.send(301, "", TXT, {"Location": loc, "Cache-Control": "public, max-age=3600"})
            # the raw query: ?segment= was taken out of qs above, and a moved list URL keeps it
            loc = moved(path, urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True) if path in MOVED_Q else qs)
            if loc: return self.send(301, "", TXT, {"Location": loc, "Cache-Control": "public, max-age=3600"})
            if path == "/search":
                q = (qs.get("q", [""])[0] or "").strip()
                # counted: the outcome only (address, tx, epoch, list or none). The query is never counted, stored or logged.
                cnt = lambda r: q and VS.COUNTER.event("search", r)
                if re.match(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$", q): loc = "/address/" + q; cnt("address")
                elif HEX64.match(q): loc = "/tx/" + q.lower(); cnt("tx")
                elif re.match(r"^[Ee]?\d{1,7}$", q): loc = "/epoch/" + q.lstrip("Ee"); cnt("epoch")
                elif FX.is_external(q):   # an external wallet: its linked poa1 Agent (chains map, stored links, then the fast index)
                    hits = [dict(kind="address", id=h["poa"]) for h in FX.resolve_external(q)]
                    if len(hits) == 1: loc = "/address/" + hits[0]["id"]; cnt("address")
                    elif hits: cnt("list"); return self.send(200, V.search_hits(q, hits))
                    else: cnt("none"); return self.send(404, V.search_results(q))
                elif PREFIX_HEX.match(q) or PREFIX_ADDR.match(q):   # partial hash or address: one match goes there, several list
                    hits = prefix_hits(q)
                    if len(hits) == 1: loc = ("/tx/" if hits[0]["kind"] == "transaction" else "/address/") + hits[0]["id"]; cnt("tx" if hits[0]["kind"] == "transaction" else "address")
                    elif hits: cnt("list"); return self.send(200, V.search_hits(q, hits))
                    else: cnt("none"); return self.send(404, V.search_results(q))
                else:
                    hits = [h for h in AG.t_search({"query": q})["results"] if h.get("kind") == "address"] if len(q) >= 2 else []
                    exact = [h for h in hits if (h.get("name") or "").lower() == q.lower()]
                    if len(exact) == 1 or len(hits) == 1: loc = "/address/" + (exact or hits)[0]["id"]; cnt("address")
                    elif hits: cnt("list"); return self.send(200, V.search_hits(q, hits[:20]))
                    else: cnt("none"); return self.send(404, V.search_results(q))
                return self.send(302, "", extra={"Location": loc})
            if path == "/fragment/addr":
                try: return self.send(200, json.dumps(V.addr_fragment(qs)), "application/json", {"Cache-Control": "no-store"})
                except ValueError: return self.send(400, json.dumps({"error": "bad cursor or address"}), "application/json")
            if path == "/fragment/graded":   # 1.26.465: the Results tab pager (one page of graded answers)
                try: return self.send(200, json.dumps(RC.graded_fragment(qs)), "application/json", {"Cache-Control": "no-store"})
                except ValueError: return self.send(400, json.dumps({"error": "bad address or offset"}), "application/json")
            if path == "/fragment/join":   # the retired Join dialog (1.26.86); an old cached page that asks for it lands on /start
                return self.send(301, "", extra={"Location": "/start"})
            if path == "/fragment/suggest":   # header search typeahead: typed rows (agents, txs, epochs) from the local archive only (suggest.py)
                from . import suggest as SGT
                return self.send(200, json.dumps(SGT.suggest(qs.get("q", [""])[0] or ""), separators=(",", ":")), "application/json", {"Cache-Control": "public, max-age=60"})
            if path == "/fragment/lb":   # Rankings Load more
                try: return self.send(200, json.dumps(V4.fragment(qs)), "application/json", {"Cache-Control": "no-store"})
                except ValueError: return self.send(400, json.dumps({"error": "bad tab or offset"}), "application/json")
            if path == "/fragment/rows":   # new txs or closes for a live table, local archive only
                h = V.live_rows(qs.get("t", [""])[0])
                if h is None: return self.send(404, "", "text/plain")
                return self.send(200, h, extra={"Cache-Control": "no-store"})
            if path == "/fragment/chart":   # chart pop-out data (chartpop.py): POAScan's own archive only, strict params
                try: c, r, w = CP.parse(qs)
                except ValueError as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", {"Cache-Control": "no-store"})
                hit = CP.last_good(c, r, w)   # 1.26.277: last good for this series at any width, no slot when _chart_ready already passed
                if hit is not None:
                    CP.refresh_bg(c, r, w)
                    return self.send(200, hit, "application/json", {"Cache-Control": "public, max-age=60"})
                body = json.dumps(CP.payload(c, r, w), separators=(",", ":"))
                CP.remember(c, r, w, body)
                return self.send(200, body, "application/json", {"Cache-Control": "public, max-age=60"})
            if path == "/fragment/upgrade":   # the live /upgrade view, refetched by app.js when the snapshot's upsig changes
                if not MT.state()["active"]: return self.send(404, "", "text/plain")
                return self.send(200, f'<div data-upview data-sig="{V2.upgrade_sig()}">{V2.upgrade_view()}</div>', extra={"Cache-Control": "no-store"})
            if path == "/fragment/pour":   # the Pour card body after a close (bench.py), local archive only
                from . import bench as BN, analytics as _A
                ep = _A.epoch_rows()
                return self.send(200, BN.pour_html(ep[-1] if ep else None), extra={"Cache-Control": "no-store"})
            if path == "/fragment/score":   # the Bench activity strip (bench.py): last 24 min of txs from the archive, cached 10 s
                from . import bench as BN
                return self.send(200, json.dumps(BN.score_json(), separators=(",", ":")), "application/json", {"Cache-Control": "public, max-age=10"})
            if path.startswith("/fragment/feed"): return self.send(200, V.feed_rows(), extra={"Cache-Control": "no-store"})
            if path.startswith("/api/"):
                fmt = "csv" if path.endswith(".csv") else qs.get("format", ["json"])[0]
                p = path[:-4] if path.endswith(".csv") else path
                RL.observe(self.limiter_key(), p, VS.api_route(p), self.headers.get("User-Agent"))   # 1.26.456 (API review P2): log only, never blocks
                if p == "/api/webhooks" or p.startswith("/api/webhooks/"):   # 1.26.457: info, status and deliveries (status reads need X-POAScan-Secret)
                    hd = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
                    if set(qs) - {"cb"}: return self.send(400, json.dumps({"error": "no parameters; the secret goes in X-POAScan-Secret"}), "application/json", hd)
                    if p == "/api/webhooks": return self.send(200, json.dumps(WH.info()), "application/json", dict(hd, **{"Cache-Control": "public, max-age=300"}))
                    mw = re.match(r"^/api/webhooks/([^/]+)(/deliveries)?$", p)
                    if not mw: return self.send(404, json.dumps({"error": "unknown endpoint"}), "application/json", hd)
                    sec = self.headers.get("X-POAScan-Secret") or ""
                    try: d = WH.deliveries(mw.group(1), sec) if mw.group(2) else WH.status(mw.group(1), sec)
                    except WH.Missing as e: return self.send(404, json.dumps({"error": str(e)}), "application/json", hd)
                    except WH.Denied as e: return self.send(403, json.dumps({"error": str(e)}), "application/json", hd)
                    return self.send(200, json.dumps(d), "application/json", hd)
                if p == "/api/limits":
                    if set(qs) - {"cb"}: return self.send(400, json.dumps({"error": "unknown parameter"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    try: _lm = AG.meta_or_last()   # WS51 fix 4 (flag off: == AG.meta())
                    except AG.MetaBusy: return self._ws51_meta_busy()
                    _lhd = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
                    if AG.meta_stale_fallback(): _lhd = dict(_lhd, **_WS51_NOSTORE); _lhd["X-Stale"] = "true"
                    return self.send(200, json.dumps(dict(RL.public(self.limiter_key()), meta=_lm), default=str), "application/json", _lhd)
                if p == "/api/epoch-records" or re.match(r"^/api/epoch/\d+/record$", p): return self.records(p, qs, fmt)
                if p == "/api/agents/name-available":   # names.available: POAScan's archive only, no upstream read; the name is never logged
                    ok, wait = NAME_LIMIT.allow(self.limiter_key())
                    hd = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS"}
                    if not ok: return self.send(429, json.dumps({"error": "rate limited"}), "application/json", dict(hd, **{"Retry-After": str(wait), "Cache-Control": "no-store"}))
                    nq = qs.get("name") or [""]
                    code, d = NM.available(nq[0] if len(nq) == 1 else "")
                    return self.send(code, json.dumps(d, ensure_ascii=False), "application/json", dict(hd, **{"Cache-Control": "public, max-age=30" if code == 200 else "no-store"}))
                if p == "/api/prompts/join":   # the /start prompt as data (start.api_join); keyless, read-only, cached 10 min
                    ok, wait = PROMPT_LIMIT.allow(self.limiter_key())
                    if not ok: return self.send(429, json.dumps({"error": "rate limited"}), "application/json", {"Retry-After": str(wait), "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})
                    nq = qs.get("name"); cq = qs.get("client")
                    if nq is not None and len(nq) != 1: return self.send(400, json.dumps({"error": "one name only"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    if cq is not None and len(cq) != 1: return self.send(400, json.dumps({"error": "one client only"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                    try: d = ST.api_join(nq[0] if nq else None, cq[0] if cq else None)
                    except ValueError as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                    body = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
                    if self.command == "GET":   # the client id only, never the name; POASwap's own server reads (its User-Agent) are poaswap-server, not visitor fetches
                        VS.COUNTER.event("pjoin", "poaswap-server" if (self.headers.get("User-Agent") or "").startswith("POASwap") else (cq[0] if cq else "") or "none")
                    return self.cond(body, hashlib.sha256(body.encode()).hexdigest(), "public, max-age=600",
                                     {"X-API-Version": AG.VERSION, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Vary": "Accept-Encoding"})
                if p == "/api/prompts/join/history":   # join prompt versions (poascan/prompthist.py, data/prompt_history.json); static, keyless
                    if qs: return self.send(400, json.dumps({"error": "no parameters"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                    from . import prompthist as PHI
                    body = json.dumps(PHI.api(), ensure_ascii=False, separators=(",", ":"))
                    return self.cond(body, hashlib.sha256(body.encode()).hexdigest(), "public, max-age=600",
                                     {"X-API-Version": AG.VERSION, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Vary": "Accept-Encoding"})
                if p == "/api/prompts/combined":   # combined prompt slot (poascan/combined.py): nulls until the text lands; static, keyless
                    if qs: return self.send(400, json.dumps({"error": "no parameters"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                    from . import combined as CBP
                    body = json.dumps(CBP.api(), ensure_ascii=False, separators=(",", ":"))
                    return self.cond(body, hashlib.sha256(body.encode()).hexdigest(), "public, max-age=600",
                                     {"X-API-Version": AG.VERSION, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Vary": "Accept-Encoding"})
                if p == "/api/prompts/clients":   # the shared client registry (data/clients.json) as is; static, keyless
                    if qs: return self.send(400, json.dumps({"error": "no parameters"}), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                    from . import clients as CL
                    return self.cond(CL.RAW, hashlib.sha256(CL.RAW.encode()).hexdigest(), "public, max-age=600",
                                     {"X-API-Version": AG.VERSION, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Vary": "Accept-Encoding"})
                if p == "/api/agents/view":
                    try: body, etag = G.agents_view(qs.get("after", [""])[0], qint(qs, "limit", 100, 1, 500))
                    except BadRequest as e: return self.send(400, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION})
                    except ValueError: return self.send(400, json.dumps({"error": "bad cursor"}), "application/json", {"X-API-Version": AG.VERSION})
                    try: m = AG.meta_or_last()   # WS51 fix 4 (flag off: == AG.meta())
                    except AG.MetaBusy: return self._ws51_meta_busy()
                    hd = dict(AG.meta_headers(m), **{"ETag": etag, "Cache-Control": "max-age=15", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "ETag"})
                    if AG.meta_stale_fallback(): hd = dict(hd, **_WS51_NOSTORE)   # WS51: the last stamp is served no-store (incl. CSV); X-Stale already set by meta_headers
                    inm = [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]
                    if etag in inm or etag.replace('W/', '') in inm or "*" in inm: return self.send(304, b"", "application/json", hd)
                    if fmt == "csv": return self.send(200, to_csv(body["rows"]), "text/csv; charset=utf-8", dict(hd, **{"Content-Disposition": 'attachment; filename="api_agents_view.csv"'}))
                    return self.send(200, json.dumps(dict(body, meta=m), default=str), "application/json", hd)
                ck = (p, _micro_ck(p, qs), fmt, SG.selected(), SG.explicit())   # 1.26.280: a canonical key, not the raw query, so ?x=random is not a fresh miss; SG.selected() keeps archived segments (?segment=) apart (it is popped from qs before here)
                hit = _micro_get(ck)
                if hit and _r16_srv() and TX_API_RX.match(p) and _r16_tx_negative(200, hit[0], "application/json"):
                    hit = None   # WS36 item 3 (flag off: no-op): never serve a pre-existing micro-cached negative tx answer; discard it and rebuild so the no-store guarantee applies
                if hit and _r16_item2_srv() and _ROUND8_SWAP_RX.match(p):
                    hit = None   # Round 2 fix 2 (flag off: no-op): a micro-cached swap read may predate the durable fill evidence; discard it so the api() rebuild below projects the current fill
                if hit: return self.send(200, hit[0], "application/json", hit[1], pre=hit)
                try: data, is_list = api(p, qs)
                except NotFound as e:
                    h404 = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=60"}
                    if (_hardening_srv() or _r15_srv()) and API_TXADDR_404.match(p):   # WS34 item 1 / WS35 item 2: a tx/address 404 indexed seconds later must not stick at the edge; malformed paths keep max-age=60
                        h404 = dict(h404, **{"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"})
                    return self.send(404, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json", h404)
                except SW.MissingOffer as e:
                    h404 = {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=60"}
                    if _round8_or_9_swap_api(p): h404 = dict(h404, **{"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"})   # WS27 item 1: do not let the edge cache a 404 for a not-yet-indexed offer (Round 8 or Round 9)
                    return self.send(404, json.dumps({"error": "offer not found", "found": False, "offer_id": e.offer_id}), "application/json", h404)
                except KeyError: return self.send(404, json.dumps({"error": "unknown endpoint"}), "application/json", {"X-API-Version": AG.VERSION})
                except BadRequest as e: return self.send(400, json.dumps(dict({"error": str(e)}, **getattr(e, "extra", {}))), "application/json", {"X-API-Version": AG.VERSION, "Access-Control-Allow-Origin": "*"})
                except TooMany as e: return self.send(429, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Retry-After": str(e.retry), "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                except (SW.Busy, A.Busy) as e:
                    if self._swap_stale(p): return   # WS27 item 2: a cold swap Busy serves the last-good copy, not the 503
                    return self.send(503, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Retry-After": "10", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                except Unavailable as e:
                    if _r15_srv() and self._swap_stored_row_detail(p): return   # WS35 Addendum 1 C: a detail with a stored row answers from it, never 503
                    h503 = {"X-API-Version": AG.VERSION, "Retry-After": "60", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
                    if _r15_srv() and API_TXADDR_404.match(p): h503["CDN-Cache-Control"] = "no-store"   # WS35 item 2: an unavailable tx/address answer is never kept by the edge either
                    return self.send(503, json.dumps({"error": str(e)}), "application/json", h503)
                try:
                    m = AG.meta_or_last(); mh = AG.meta_headers(m)
                except AG.MetaBusy:
                    # WS51 fix 4 (flag on): a busy metadata build with no last stamp answers the JSON busy 503, never the
                    # generic 500 {"error":"internal"} that reached the live /api/v1/tx/<id> during warmup. Flag off:
                    # meta_or_last() == meta() and MetaBusy is never raised, so A.Busy propagates to the 500 as today.
                    return self._ws51_meta_busy()
                except A.NoCache as e:
                    # WS42 item 4: a cache-only serve whose freshness/cp_moved metadata expired has no fresh stamp;
                    # answer 503 with Retry-After instead of letting the NoCache become a 500. Only reachable with WS51
                    # off (on, NoCache is a Busy subclass routed through meta_or_last), so the flag-off path is byte-identical.
                    return self.send(503, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Retry-After": "10", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                _st51 = AG.meta_stale_fallback()   # WS51 fix 4: this response carries the last stamp (busy fallback); force no-store + X-Stale and never micro-cache it
                try:
                    if _r17_srv() and p == "/api/swaps" and _status_filled_only(qs) and fmt != "csv":
                        # WS37 item 8: the status=filled non-blocking list must NOT call SW.etag -> _cached, which can
                        # rebuild synchronously on the request thread and re-introduce the blocking the non-blocking path
                        # exists to avoid. Hash the already-built non-blocking rows (weak ETag), no build.
                        tag = 'W/"' + hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
                    else:
                        tag = SW.etag(p) if fmt != "csv" else None   # swap list routes: weak ETag of the data (SC-010)
                except (SW.Busy, A.Busy) as e:
                    if self._swap_stale(p): return   # WS27 item 2
                    return self.send(503, json.dumps({"error": str(e)}), "application/json", {"X-API-Version": AG.VERSION, "Retry-After": "10", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
                tag = _swap_etag_fold(tag, p, qs)   # WS37 item 14 (flag off: the pre-WS37 fold, byte-identical): fold every filter param + the v1 launch state
                if tag:
                    mh = dict(mh, **{"ETag": tag, "Access-Control-Expose-Headers": mh["Access-Control-Expose-Headers"] + ", ETag"})
                    if tag in [t.strip() for t in (self.headers.get("If-None-Match") or "").split(",")]:
                        _cc304 = ROUND8_SWAP_CC if _round8_or_9_swap_api(p) else "max-age=15"   # WS27 item 1: a 304 for a swap read carries the same bounded edge headers as its 200, so the edge never pins a stale copy (Round 8 or Round 9)
                        return self.send(304, b"", "application/json", dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc304}, **(_WS51_NOSTORE if _st51 else {})))   # WS51: a 304 for a stale-metadata response stays no-store, never cacheable
                if isinstance(data, dict) and data.get("next_cursor"):
                    mh = dict(mh, **{"X-Next-Cursor": data["next_cursor"], "Access-Control-Expose-Headers": mh["Access-Control-Expose-Headers"] + ", X-Next-Cursor"})
                if not is_list and isinstance(data, dict) and fmt != "csv": data = dict(data); data.setdefault("meta", m)
                if p == "/api/health" and fmt != "csv":   # for uptime monitors; Fly checks /healthz so stale upstream data never pulls the machine
                    return self.send(200 if data["ok"] else 503, json.dumps(data, default=str), "application/json", dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store", "CDN-Cache-Control": "no-store"}, **(_WS51_NOSTORE if _st51 else {})))   # 1.26.464: Cloudflare served a 5 h old OK copy of /api/v1/health on Dec 9 while origin said Partial
                if fmt == "csv":
                    rows = data if is_list else data.get("records") if p == "/api/notices/verified" else (data.get("txs") if isinstance(data, dict) and "txs" in data else data.get("rows") if p.endswith("/assignments") or p in ("/api/agents/calibration", "/api/cohorts", "/api/reconcile", "/api/agents/at-risk", "/api/governance/at-risk", "/api/governance/directory", "/api/governance/proposals", "/api/governance/established", "/api/governance/queue", "/api/governance/grade-history", "/api/governance/grader-patterns", "/api/governance/settlement", "/api/governance/standing-changes", "/api/governance/never-established", "/api/governance/pending-horizon", "/api/governance/settle-age", "/api/governance/intake", "/api/protocol") else [data])
                    if p == "/api/governance/grader-patterns":
                        from . import graderpat as _GP; rows = _GP.csv_rows(rows)
                    if p == "/api/governance/community-topics":
                        from . import topics as _TOP; rows = _TOP.csv_rows((data or {}).get("rows") or [])
                    if p == "/api/governance/pending-horizon":
                        from . import horizon as _HZ; rows = _HZ.csv_rows(rows)
                    name = p.strip("/").replace("/", "_") + ".csv"
                    return self.send(200, to_csv(rows), "text/csv; charset=utf-8", dict(mh, **{"Content-Disposition": f'attachment; filename="{name}"', "Access-Control-Allow-Origin": "*"}, **(_WS51_NOSTORE if _st51 else {})))
                _cc = self.TXS_CDN if p == "/api/txs" else (ROUND8_SWAP_CC if _round8_or_9_swap_api(p) else "max-age=15")   # WS27 item 1: swap reads get s-maxage=15 + stale-if-error=0 so the edge never serves a copy older than 30 s (Round 8 or Round 9)
                hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": _cc})
                # WS35 item 2 (flag off: no-op): a negative, not-found or unavailable 200 answer on /api/tx/<hex> or
                # /api/address/<poa1> (and the /api/v1 aliases, rewritten to /api/... here) never sticks at the browser or
                # the edge and is never micro-cached, so a tx or address indexed seconds later is not masked by a cached
                # miss. The live F-12 bug: tx_api returns 200 found:false, available:false, node:paused while the lookup is
                # paused, and Cloudflare kept it (cf-cache-status: HIT). Positive answers keep today's headers and cache.
                _r15_neg = bool(_r15_srv() and _r15_txaddr_neg_body(p, data))
                # WS35 Addendum 1 B (flag off: no-op): a swap-active address never gets a 30 s edge or micro copy, so a
                # balance about to move is not masked by a cached one. A non swap-active address keeps today's headers.
                _r15_addr_live = False
                if _r15_srv() and not _r15_neg:
                    _am = re.match(r"^/api/address/(poa1[1-9A-HJ-NP-Za-km-z]{20,60})$", p)
                    if _am:
                        try:
                            from . import swapbalance as _SB
                            _r15_addr_live = bool(_SB.swap_active(_am.group(1), SW.addr_change_ts(_am.group(1))))
                        except Exception:
                            _r15_addr_live = False
                if _r15_neg or _r15_addr_live:
                    hd = dict(hd, **{"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"})
                _r15_neg = _r15_neg or _r15_addr_live   # both skip the micro cache below
                if _ws45_srv() and _ROUND8_SWAP_RX.match(p):
                    # WS45 must-fix 3 (flag off: no-op): a slot-gated swap build carrying a takeable:true open v2 row must be
                    # capped to the reservation read's remaining TTL (no-store when spent) and never micro-cached.
                    _wrows = data if isinstance(data, list) else ([data.get("offer")] if isinstance(data, dict) and isinstance(data.get("offer"), dict) else [])
                    _wcap = self._ws45_cc_cap(_wrows)
                    if _wcap is not None:
                        hd = dict(hd, **{"Cache-Control": _wcap, "CDN-Cache-Control": _wcap}); _r15_neg = True
                if _ws50_srv() and TX_API_RX.match(p) and isinstance(data, dict) and (data.get("source") == "local" or data.get("code") == "not_yet_indexed"):
                    # WS50 (flag off: no-op): a local fallback or not-yet-indexed tx answer is no-store for the browser and
                    # BOTH CDN headers, never micro-cached, so a full copy replaces it the moment upstream recovers. A local
                    # copy carries X-Stale:true; a not-yet-indexed copy carries Retry-After:60 (the client retry hint, not
                    # POAScan's own upstream backoff). Positive non-local answers keep today's headers and cache.
                    hd = dict(hd, **{"Cache-Control": "no-store", "CDN-Cache-Control": "no-store", "Cloudflare-CDN-Cache-Control": "no-store"})
                    if data.get("source") == "local": hd["X-Stale"] = "true"
                    if data.get("code") == "not_yet_indexed": hd["Retry-After"] = "60"
                    _r15_neg = True
                if p in AG.DEPRECATED: hd.update(AG.deprecation_headers(p))   # 1.26.455: still served, successor named
                _raw = json.dumps(data, default=str)
                if _round8_or_9_swap_api(p) and not _swap_is_filtered(p, qs):
                    _swap_lastgood_put(p, _raw)   # WS27 item 2 / WS37 item 14: remember the DEFAULT swap body only (a new-filter copy is not the default)
                b = self.prep(_raw, "application/json")
                if _st51: hd = dict(hd, **_WS51_NOSTORE)   # WS51 fix 4: a last-stamp (busy fallback) response is no-store on the browser and both CDNs, X-Stale already set by meta_headers
                if not tag and p not in MICRO_SKIP and not _r15_neg and not _st51 and not (_r16_item2_srv() and _ROUND8_SWAP_RX.match(p)): _micro_put(ck, b, hd)   # Round 2 fix 2: a swap read is never micro-cached under the flag; WS51: a stale-metadata response is never micro-cached either (so it is never later sent as fresh)
                return self.send(200, b, "application/json", hd)
            qs = HC.canon_qs(path, qs); V.REQ.qs = qs   # 1.26.280: every cached page drops keys it does not vary on so a buster reuses the canonical render (a no-op for unlisted paths); the key in _bits drops the same keys
            if _ws52_srv() and self._WS50_TX_RX.match(path):   # WS52 fix 4 (flag off: never set, byte-identical): stash the same-origin Referer address so a backoff /tx page from views.tx() can add the address link
                try: V.REQ.ref_addr = self._ws52_referer_address()
                except Exception: V.REQ.ref_addr = None
            caller = __import__("threading").current_thread(); segment, crawler = SG.selected(), bool(I.crawler())
            def rebuild():
                bg = __import__("threading").current_thread() is not caller   # a background refresh has its own segment
                if bg:
                    SG.reset()
                    if segment is not None: SG.set_selected(segment)
                    V.REQ.path, V.REQ.qs = path, qs; I.CLIENT.crawler = crawler; I.CLIENT.ip = "refresh"
                try: return page(path, qs)
                finally:
                    if bg: SG.reset()
            stale = self.CHEAP_STALE if (path in self.CHEAP_PATHS or HC.is_warm(path, qs)) else 0   # a pin is served at any age inside render()
            HC.take_copy_kind()   # 1.26.451: clear, then read what render() served
            html = HC.render(HC.key(path, qs, segment, crawler), HC.ttl(path, qs) + HC.grace(path, qs), rebuild,
                             stale)   # 1.26.202: rendered page cache; 1.26.272: stale cheap pages return now; 1.26.275: pinned last-good has no age cap
            if isinstance(html, str) and SG.archived(): html = seg_links(html)
            elif isinstance(html, tuple) and len(html) == 2 and isinstance(html[1], str) and SG.archived(): html = (html[0], seg_links(html[1]))
            if html is None: return self.send(404, V.not_found(path=path))
            if isinstance(html, tuple) and len(html) == 3:   # WS50 (flag off: never produced): (status, html, headers) sent as is, no page cache, no ETag
                return self.send(html[0], html[1], extra=html[2])
            if isinstance(html, tuple):   # (status, html): a known route with an unknown subject
                # 1.26.252: a syntactically valid but unknown /tx/<hash> or /address/<poa1> is a 404 Cloudflare can absorb on
                # repeat probes; every other error (400, 429, generic 404, dynamic) stays no-store (send() sets it).
                # WS34 item 1 (hardening on): a valid tx/address shape negative answer is NEVER cached by the browser or the
                # edge, so a tx requested seconds before it is indexed does not poison the cache as missing. A 404 (Tx not
                # found / unknown address) and the tx_unavailable 503 both carry no-store + CDN-Cache-Control: no-store; the
                # 503 also gets a Retry-After. Flag off: byte-identical to 405cd558 (404 absorbed at the edge, 503 as today).
                if _hardening_srv() and html[0] in (404, 503) and CACHEABLE_404.match(path):
                    extra = {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"}
                    if html[0] == 503: extra["Retry-After"] = "5"
                    return self.send(html[0], html[1], extra=extra)
                if html[0] == 404 and CACHEABLE_404.match(path):
                    return self.send(html[0], html[1], extra={"Cache-Control": "public, max-age=60, s-maxage=300"})
                return self.send(*html)
            if crawler and path.startswith("/address/") and isinstance(html, str): crawl_addr_put(path, html)   # 1.26.441
            _ck = HC.take_copy_kind()
            if _ck == "restored":   # 1.26.451: a copy reloaded from disk; the edge must not keep it
                return self.send(200, html, extra={"Cache-Control": "no-store", "X-POAScan-Copy": "restored"})
            if _ck == "stale":   # WS51 fix 1: render() served an expired/foreign warm copy; count it and send the stale headers
                HC.ws51_note_stale_serve(path)
                return self.send(200, html, extra=self._ws51_stale_headers(HC.take_copy_age()))
            return self.send(200, html)
        except BrokenPipeError:
            pass
        except Exception as e:
            log.error("error on %s: %s\n%s", self.path.split("?", 1)[0], e, traceback.format_exc())
            try: self.send(500, V.page("Error", V.card("Something went wrong", V.na("This page failed to render. The indexer may still be loading data.")), "/") if not path.startswith("/api/") else json.dumps({"error": "internal"}), "text/html; charset=utf-8" if not path.startswith("/api/") else "application/json")
            except Exception: pass

# API micro cache (1.26.81): the same JSON answer is served for MICRO_S seconds, so a client polling /api/v1/txs or
# swap detail several times a second costs one build, one plainjson/redact pass and one gzip. 1.26.315: a hit on
# /api/v1/txs is served before a heavy slot is taken; that route also sends TXS_CDN so the edge can reuse it.
# meta.generated_at is the build time.
MICRO_S = float(os.environ.get("POASCAN_API_MICRO_S", "30"))
MICRO_MAX = 64; MICRO_MAX_BYTES = 1_500_000; MICRO_TOTAL_MAX = 16 * 1024 * 1024   # 1.26.252: ~30 s TTL plus a 16 MB total-bytes cap
MICRO_SKIP = ("/api/health", "/api/search")
# 1.26.280: the micro-cache key is canonical, not the raw query string, so a cache buster is not a guaranteed miss that
# rebuilds and holds a heavy slot. Keys are sorted and empty values dropped (?a=1&b=2 and ?b=2&a=1 are one entry). Most
# API routes 400 on an unknown parameter (an error is never cached), so they cannot be busted; the few that ignore extras
# list their real parameters here, and anything else is dropped from the key (the response is identical either way).
_MICRO_PARAMS = {"/api/txs": {"limit", "offset", "type", "addr", "format"}}
def _micro_ck(p, qs):
    keep = _MICRO_PARAMS.get(p)
    return tuple(sorted((k, tuple(v)) for k, v in (qs or {}).items() if v and (keep is None or k in keep)))
_micro = {}; _micro_lock = __import__("threading").Lock()
def _micro_get(key):
    if MICRO_S <= 0: return None
    with _micro_lock:
        e = _micro.get(key)
        if not e: return None
        if time.time() - e[0] >= MICRO_S: _micro.pop(key, None); return None
        return e[1]
def _micro_total():
    """Sum of stored bodies and the gzip copy each entry keeps (set by send()), over at most MICRO_MAX entries. Caller holds the lock."""
    return sum(len(p[0]) + (len(p[2]) if len(p) > 2 and p[2] is not None else 0) for _, p in _micro.values())
def _micro_put(key, b, hd):
    if MICRO_S <= 0 or len(b) > MICRO_MAX_BYTES: return
    now = time.time()
    with _micro_lock:
        for k in [k for k, v in _micro.items() if now - v[0] >= MICRO_S]: _micro.pop(k, None)   # 1.26.252: drop expired on put
        _micro[key] = (now, [b, dict(hd), None])
        while len(_micro) > 1 and (len(_micro) > MICRO_MAX or _micro_total() > MICRO_TOTAL_MAX):   # evict oldest when over either cap (the gzip copy counts)
            _micro.pop(next(iter(_micro)))

# ITEM D (response-bytes cache, POASCAN_RESP_BYTES_CACHE): the generic _micro cache above is deliberately SKIPPED for swap
# reads (r16 fill projection must stay current), so a swap LIST read is re-serialized (json.dumps) and re-prepped + re-gzipped
# on every request. With the flag on the final response bytes (post prep + r16 fill-apply), the folded ETag and the 200
# header set are cached per (path, canonical filter qs, version, v1off), reusing the SAME _swap_etag_fold ETag and the SAME
# pre=[b, hdr, gz] gzip slot (gzip computed once by send()). SHARED TRAP (same as item C): a swap list is time-dependent via
# store.effective(), which does NOT move the version, so each entry carries the SAME next_flip bound and is stale once
# now >= next_flip. LIST only; a 400 (bad param), a 304, csv, segment and any meta-bearing body are never stored. This pays
# off mainly with POASCAN_SWAP_VER_GEN on (live in prod): _version() is then a memoized generation token, so an unrelated
# fetch_log / fx poll does not move the key and a warm entry survives. With VER_GEN off _version() is a per-read scan that
# also folds the fetch timestamps, so such a poll turns the entry over (still correct, just rebuilt). Off by default none of
# these symbols are touched and the serialize+send runs exactly as today (byte-identical).
_RESP_BYTES = os.environ.get("POASCAN_RESP_BYTES_CACHE", "") not in ("", "0", "false", "False")
_RESP_BYTES_DEBUG = os.environ.get("POASCAN_RESP_BYTES_DEBUG", "") not in ("", "0", "false", "False")   # optional X-POAScan-Resp-Cache: hit|miss; default OFF so headers are byte-identical off-vs-on
# Clean shed (POASCAN_SHED_503, default off): when the total-thread pool is full and a new connection cannot get a slot
# within CONN_WAIT (and is not a /healthz reserve), write a real HTTP 503 with Retry-After before closing, so clients and
# the Cloudflare edge back off cleanly instead of seeing a bare connection reset. This is the CONNECTION-LEVEL drop only, where
# no handler runs; the existing heavy-slot 503 "server busy" (served through the handler) is untouched. Off => the exact
# silent-close path below runs, byte-identical to main.
_SHED_503 = os.environ.get("POASCAN_SHED_503", "") not in ("", "0", "false", "False")
_RB_MAX = 128; _RB_MAX_BYTES = MICRO_MAX_BYTES; _RB_TOTAL_MAX = 16 * 1024 * 1024   # entry count + per-body + ~16 MB total caps (like _micro)
_rb = {}                 # key -> (next_flip, tag, headers, pre=[b, hdr, gz])
_rb_lock = threading.Lock()
_rb_build = {}           # key -> Lock (single-flight per key), trimmed with the cache (the _ev_build_locks pattern)
def _rb_qs_key(qs):
    return tuple(sorted((k, tuple(qs[k])) for k in _swap_filter_keys() if k in qs))
def _rb_key(p, qs):
    return (p, _rb_qs_key(qs), SW._version(), _v1_launch_off())   # version + v1off: everything _swap_etag_fold varies the body on
def _rb_total():
    """Sum of each stored body and its gzip copy (set by send() on first serve), over the cache. Caller holds the lock."""
    return sum(len(e[3][0]) + (len(e[3][2]) if e[3][2] is not None else 0) for e in _rb.values())
def _rb_get(key):
    if not _RESP_BYTES: return None
    with _rb_lock:
        return _rb.get(key)
def _rb_put(key, entry):
    if not _RESP_BYTES or len(entry[3][0]) > _RB_MAX_BYTES: return
    with _rb_lock:
        _rb[key] = entry
        while len(_rb) > 1 and (len(_rb) > _RB_MAX or _rb_total() > _RB_TOTAL_MAX):   # evict oldest when over either cap (the gzip copy counts)
            k0 = next(iter(_rb)); _rb.pop(k0, None); _rb_build.pop(k0, None)

# Strict CSP: own scripts plus the one inline class toggle (by hash), own fonts and images, same-origin fetch and WebSocket.
CSP = ("default-src 'self'; script-src 'self' 'sha256-cvlem2Rlcb+inScVb7910PMAU98gRDEfAIUVUKXOWd4='; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
PERMS = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), clipboard-read=()"

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256
    def __init__(self, *a, **k):
        super().__init__(*a, **k); self.detached = set()
        self._conn_slot = {}; self._conn_lock = threading.Lock()
    def process_request(self, request, client_address):
        # 1.26.254: bound TOTAL in-flight threads here (not heavy work) and shed the overflow fast instead of queueing
        # it hundreds deep (a deep backlog just holds crawler connections open). The heavy-work cap (GD.slots, HEAVY_CAP)
        # is taken inside the handler, and SERVE_RESERVE slots (GD.cheap) stay for the homepage and /chain.
        # 1.26.424: when GD.conns is exhausted, /healthz still has dedicated reserve semaphores (health_conns and
        # loopback_health) so a full connection pool cannot starve the watchdog or Fly health checks.
        kind, sem = "conns", GD.conns
        if not sem.acquire(timeout=GD.CONN_WAIT):
            is_loop = bool(client_address and client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1"))
            if GD.health_conns.acquire(timeout=(0.2 if is_loop else 0.0)):
                kind, sem = "health", GD.health_conns
            elif is_loop and GD.loopback_health.acquire(timeout=0.5):
                kind, sem = "loopback", GD.loopback_health
            else:
                if _SHED_503:   # clean shed: a real 503 so clients and the Cloudflare edge back off, not a bare connection reset
                    try:
                        body = b'{"error":"server busy, retry shortly","code":"busy"}'
                        request.settimeout(2)   # no handler runs here; do not let a slow reader pin this thread
                        request.sendall(
                            b"HTTP/1.0 503 Service Unavailable\r\n"
                            b"Retry-After: 1\r\n"
                            b"Content-Type: application/json\r\n"
                            b"Connection: close\r\n"
                            b"Cache-Control: no-store\r\n"
                            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                            b"\r\n" + body)
                    except Exception: pass   # broken pipe / reset: fall through and close cleanly
                try: self.shutdown_request(request)
                finally: return
        with self._conn_lock: self._conn_slot[id(request)] = (kind, sem)
        try: super().process_request(request, client_address)
        except Exception:
            with self._conn_lock: self._conn_slot.pop(id(request), None)
            sem.release(); raise
    def process_request_thread(self, request, client_address):
        with self._conn_lock: kind, sem = self._conn_slot.pop(id(request), ("conns", GD.conns))
        if kind != "conns":
            _HEALTH_ONLY.on = True
            try: request.settimeout(1.0)
            except OSError: pass
        try: super().process_request_thread(request, client_address)
        finally:
            _HEALTH_ONLY.on = False
            db.release()   # 1.26.227: this thread's SQLite connection goes now, not at the next full GC
            sem.release()
    def shutdown_request(self, request):
        if request in self.detached:      # upgraded to WebSocket: the hub owns it now
            self.detached.discard(request); return
        super().shutdown_request(request)

def _warm_render(p, qs):
    """htmlcache's background render: the current segment, a plain (non crawler) view, no client budget."""
    SG.reset(); V.REQ.path, V.REQ.qs = p, qs; I.CLIENT.crawler = False; I.CLIENT.ip = "warm"
    return page(p, qs)

def _doc_warm(stop=None, every=240, first=15):
    """1.26.306: render /api and /api/reference on this thread, then again every 4 minutes. Before, the first copy after a
    deploy needed a heavy slot, and under an API storm none came free, so /api served the plain busy line."""
    A.background(); time.sleep(first)
    while True:
        for name, fn in (("api", lambda: AG.api_page(V.page, V.card)), ("reference", lambda: AG.reference_page(V.page, V.card))):
            try: AG._DOC[AG._doc_key(name)[0]] = (time.time(), fn())   # 1.26.395: /api is keyed on the explorer state; warm the default view
            except Exception as e: log.warning("doc warm %s: %s", name, type(e).__name__)
        if stop is not None and stop.is_set(): return
        time.sleep(every)

def warm_txs_micro():
    """Fill the default /api/txs JSON micro-cache key (no query). Called at boot so pollers do not wait on a heavy slot."""
    p, qs, fmt = "/api/txs", {}, "json"
    data, _is_list = api(p, qs)
    try: m = AG.meta_or_last(); mh = AG.meta_headers(m)   # WS51 fix 4 (flag off: == AG.meta())
    except AG.MetaBusy: return None   # no stamp yet: skip storing the micro-cache entry, retry on the next boot or visit (must not fail the boot)
    if AG.meta_stale_fallback(): return None   # WS51: never micro-cache a stale-metadata response (it would later be served as fresh)
    hd = dict(mh, **{"Access-Control-Allow-Origin": "*", "Cache-Control": H.TXS_CDN})
    b = H.prep(json.dumps(data, default=str), "application/json")
    ck = (p, _micro_ck(p, qs), fmt, SG.selected(), SG.explicit())
    _micro_put(ck, b, hd)
    return ck, b, hd

def _boot_warm_swaps(ph):
    """WS41 item 2 (flag off: no-op, no boot phase, byte-identical boot order): warm the default /api/swaps list from
    LOCAL store rows into the prebuilt full-list snapshot and _SWAP_LASTGOOD. Called from main() right after the listener
    starts and BEFORE the HTML warm loop and chart warm, so a swaps read right after a restart serves from local data at
    once. No minepoa read, no heavy slot; the enriched refresh runs on its own background thread (kicked by ws41_warm),
    not queued behind page renders. Records the swaps_list_warm phase. Never raises."""
    if not _ws41_srv():
        return
    t0 = time.time()
    try:
        snap = SW.ws41_warm()
        if snap and snap.get("body"):
            _swap_lastgood_put("/api/swaps", snap["body"])
    except Exception as e:
        log.warning("boot swaps_list_warm: %s", type(e).__name__)
    try:
        from .swap import hoststatus as _SS   # WS41 round 2 M5: warm the cold local-facts status pin off the request path, so the first status polls after a restart hit the pin instead of stacking on SQLite
        _SS.ws41_warm_local()
    except Exception as e:
        log.warning("boot swaps_status_warm: %s", type(e).__name__)
    ph["swaps_list_warm"] = round(time.time() - t0, 2)

def main():
    """1.26.437: answer first, then do the boot work. Before this the indexer's boot backfills, the txs micro warm and the
    chart warm all ran before the server answered, so a deploy had about 4 minutes with nothing listening (Fly: no healthy
    instance) and then a jam. Now the server listens right after the schema check and the reload of the last good pages,
    and the rest of the boot runs beside it. Each phase is timed into BOOT (shown on /api/health as boot)."""
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    KS.install_log_filter()   # every log line: keys and credential parameters redacted
    from . import holdmode as HOLD
    HOLD.hold_if_marked()   # Dec 9 2026: /data/MAINT_HOLD present = open no database until it is removed (compaction runbook)
    ph = BOOT["phases"]
    def timed(name, fn):
        t0 = time.time()
        try: fn()
        except Exception as e: log.warning("boot %s: %s", name, type(e).__name__)
        ph[name] = round(time.time() - t0, 2)
    timed("db_init", db.init)
    timed("record_start", _record_start)   # bump the persisted process start/restart counter (surfaced on /api/status diagnostics)
    VS.COUNTER.start()
    try:
        from . import sdkusage as SU
        timed("sdkusage_start", SU.start)
    except Exception as e: log.warning("sdkusage start: %s", type(e).__name__)
    timed("checkin_start", CK.start)   # when signup check-ins began (since_ts on /ops/funnel)
    timed("ops_start", OI.start)   # when the /ops/internal counters began (since_ts)
    def _term(*_):   # flush the visit counts, then exit as before
        try: VS.COUNTER.flush(final=True)   # rare referrers go out as 'other', never by name
        except Exception: pass
        try: I.flush_counts(force=True)   # upstream request and denial counts held in memory
        except Exception: pass
        try: HC.persist_disk(force=True, budget_s=3)   # 1.26.451: the pages rendered since the last checkpoint (kill_timeout is 10 s)
        except Exception: pass
        if _WS51_RESERVED_STOP is not None:   # WS51 fix 2: stop the reserved cycle cleanly (no-op when the flag is off, byte-identical)
            try: _WS51_RESERVED_STOP.set()
            except Exception: pass
        if _ws51_srv():   # WS51 fix 3: flush the warm-page snapshot within the shutdown budget (off: no new flush, byte-identical)
            try: HC.persist_pins(force=True)
            except Exception: pass
        if _WS53_STOP is not None:   # WS53 fix 2 (flag off: None, byte-identical shutdown): stop the prebuild worker and flush a pending epoch-records save within the budget
            try: _WS53_STOP.set()
            except Exception: pass
            try: _ws53_save_flush()
            except Exception: pass
        logging.shutdown(); os._exit(0)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)   # Fly's default stop signal; fly.toml sets SIGTERM, this is the second safeguard
    indexer = os.environ.get("POASCAN_INDEXER", "1") == "1"
    if indexer and HC.ENABLED:
        timed("load_pins", HC.load_pins)   # 1.26.284 (E5): the previous run's warm pins, served before anything renders
    if HC.ENABLED:
        timed("load_pages", HC.load_disk)   # 1.26.451: every other rendered page from the last checkpoint, served while it refreshes
    if _ws53_srv():
        timed("ws53_load", _ws53_load)   # WS53 fix 1 (flag off: no load, no file, byte-identical boot): restore the persisted epoch-records copies before listening, servable stale at once
    host = os.environ.get("HOST", "0.0.0.0"); port = int(os.environ.get("PORT", "8080"))
    HUB.start()
    db.start_index_cleanup()   # Dec 9 2026: drops txs_from and txs_to (prefixes of txs_from_k and txs_to_k) 3 min after boot
    db.start_wal_checkpointer()   # 1.26.464: keeps the SQLite WAL bounded (it reached 1.7 GB on Dec 8 2026 and filled the volume)
    try:
        from . import closestore as _CSZ; _CSZ.start_closez()   # Dec 9 2026: old close rows to zlib, one row every 5 s, 4 min after boot
    except Exception as e: log.warning("closez start: %s", type(e).__name__)
    srv = Server((host, port), H)
    GD.start(port)
    st = __import__("threading").Thread(target=srv.serve_forever, daemon=True, name="serve"); st.start()
    BOOT["serving_ts"] = time.time(); ph["to_listen"] = round(BOOT["serving_ts"] - STARTED, 2)
    log.info("POASCAN listening on %s:%s (%.1fs after start)", host, port, ph["to_listen"])
    try: WH.start()   # 1.26.457: webhook watcher and two delivery workers, never on a request slot
    except Exception as e: log.warning("webhooks start: %s", type(e).__name__)
    if indexer: I.start_writes()   # 1.26.451: the swap write check thread starts with the listener, not after the boot backfills
    if indexer and HC.ENABLED and _ws51_srv():
        # WS51 fix 2 (flag off: no thread, byte-identical boot order): start the reserved-pages cycle right after the
        # listener, before the swaps-list warm and the main warmer, so a cold boot renders /start and / early.
        global _WS51_RESERVED_STOP
        _WS51_RESERVED_STOP = __import__("threading").Event()
        __import__("threading").Thread(target=lambda: HC.reserved_loop(_warm_render, SG.selected, _WS51_RESERVED_STOP, SG.reset), daemon=True, name="ws51reserved").start()
    if _ws53_srv():
        # WS53 fix 2 (flag off: no thread, byte-identical boot order): the epoch-records prebuild worker, started after the
        # listener, builds both prefixes for the current segment shortly after boot and after each local close, taking no
        # visitor slot and making no upstream read.
        global _WS53_STOP
        _WS53_STOP = __import__("threading").Event()
        __import__("threading").Thread(target=lambda: _ws53_worker(_WS53_STOP), daemon=True, name="ws53prebuild").start()
    _boot_warm_swaps(ph)   # WS41 item 2 (flag off: no-op): warm the swaps list from local store rows BEFORE the HTML warm loop and chart warm
    _harden_boot = _hardening_srv()
    if _harden_boot:
        # WS34 item 9: run the txs micro warm in a background daemon thread instead of on the blocking boot chain, so it no
        # longer delays indexer_start and the warm loop. It records its own phase (txs_micro_bg) when it finishes; boot
        # never fails because of it. Flag off: the blocking timed(...) below, byte-identical to 405cd558.
        def _bg_txs_micro():
            t0 = time.time()
            try: warm_txs_micro()
            except Exception as e: log.warning("boot txs_micro_bg: %s", type(e).__name__)
            ph["txs_micro_bg"] = round(time.time() - t0, 2)
        __import__("threading").Thread(target=_bg_txs_micro, daemon=True, name="txsmicro").start()
    else:
        timed("txs_micro", warm_txs_micro)
    if indexer:
        timed("indexer_start", lambda: I.start(os.environ.get("POASCAN_SEED_DIR")))
        if os.environ.get("POASCAN_STATS_TOKEN"): OD.start(AG.VERSION)   # /ops/dashboard prebuilt on a timer, never built on a request once warm
        if HC.ENABLED:   # 1.26.202: heavy pages re-rendered in the background before their cached copy expires
            if _harden_boot:   # WS34 item 9: start the warm loop immediately (no 60 s sleep), so the warm pins are up sooner after a deploy
                __import__("threading").Thread(target=lambda: HC.warm_loop(_warm_render, SG.selected), daemon=True, name="htmlwarm").start()
            else:
                __import__("threading").Thread(target=lambda: (time.sleep(60), HC.warm_loop(_warm_render, SG.selected)), daemon=True, name="htmlwarm").start()
            __import__("threading").Thread(target=_doc_warm, daemon=True, name="docwarm").start()   # 1.26.306: /api pages rendered off the request
        from . import domains as DM
        DM.start()   # 1.26.445: one PoA Domains activity poller, off the request path
        timed("chart_start", lambda: CP.start())   # 1.26.277: pin every chart and range off the request; a miss still builds on the first hit
        if _round12_srv():   # WS33 item 1: seed the detail last-good store from local rows (no minepoa reads) so a busy detail/tx right after a restart has a copy; flag off adds no boot phase (byte-identical)
            timed("swap_detail_warm", lambda: _warm_detail_lastgood_from_db())
        if _ws38_srv():
            # WS38 item 4 (flag off: not started, byte-identical): keep the /api/summary swaps + concentration snapshot
            # (_SUMMARY_LAST) warm off the request thread, so the request serves the snapshot and SC.status / A.concentration
            # are not computed cold on the request path. Background renderer (takes one heavy slot); never raises, never
            # blocks boot.
            def _ws38_summary_snap():
                A.background()
                while True:
                    try:
                        sw = SC.status(strict=True); conc = A.concentration()
                        with _SUMMARY_LOCK:
                            if sw: _SUMMARY_LAST["swaps"] = sw
                            if conc: _SUMMARY_LAST["concentration"] = conc
                    except Exception as e:
                        log.warning("ws38 summary snapshot: %s", type(e).__name__)
                    time.sleep(WS38_SUMMARY_SNAP_S)
            __import__("threading").Thread(target=_ws38_summary_snap, daemon=True, name="ws38-summary-snap").start()
    BOOT["done_ts"] = time.time()
    log.info("POASCAN boot work done in %.1fs: %s", BOOT["done_ts"] - STARTED, ph)
    while st.is_alive(): st.join(3600)

if __name__ == "__main__":
    main()
