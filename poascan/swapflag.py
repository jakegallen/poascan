"""POASwap's shared swap flag, read only: GET https://poaswap.io/api/v1/swaps/status, the single source for whether swaps
are live, paused or coming soon. POAScan never writes to POASwap and never feeds its own data into that flag.

One background thread (started with the indexer) reads it at most once every POLL_S, with If-None-Match, and a short
timeout so no page ever waits on it. The last good copy (a 200 or a 304) is kept for KEEP_S; after that the status is
unknown. Until POASwap has answered once since boot, the fallback is swap/config.SWAPS_LIVE (the host passes it in).
Only plain GETs with User-Agent, Accept and If-None-Match: no visitor data, nothing written, no other poaswap.io route."""
import json, os, re, threading, time, urllib.error, urllib.request

URL = os.environ.get("SWAP_FLAG_URL", "https://poaswap.io/api/v1/swaps/status").strip()   # empty: never read (fallback only)
POLL_S, KEEP_S, TIMEOUT = 60, 900, 3
STATUSES = ("live", "paused", "coming_soon")
DEFAULT_URL = "https://poaswap.io/start"
UA = "POAScan/1 (+https://poascan.io/about)"

# POAScan's own terse labels, used when POASwap sends no message or one that isn't clean.
LABEL = {"live": "Swaps are live on minepoa.com.", "paused": "Swaps are paused. Check back soon.",
         "coming_soon": "Swaps are coming soon.", "unknown": "Swap status is unknown right now."}

_lock = threading.Lock()
_state = dict(body=None, etag=None, ok_ts=None, attempt_ts=None, err=None)   # ok_ts: last 200 or 304

def clean(msg):
    """A POASwap message is shown only when it is short, plain text, with no em or en dash."""
    if not isinstance(msg, str): return None
    m = msg.strip()
    if not m or len(m) > 160 or re.search(r"[\u2013\u2014<>\x00-\x1f\x7f]", m): return None
    return m

def _https(u):
    return u if isinstance(u, str) and re.fullmatch(r"https://[A-Za-z0-9.-]+(/[^\s\"'<>]*)?", u) else None

def _valid(d):
    return isinstance(d, dict) and d.get("status") in STATUSES and isinstance(d.get("available"), bool)

def refresh(now=None, opener=None):
    """One read (the poll thread calls this; tests call it directly). Never raises."""
    if not URL: return "off"
    now = time.time() if now is None else now
    with _lock: etag = _state["etag"]; _state["attempt_ts"] = now
    h = {"User-Agent": UA, "Accept": "application/json"}
    if etag: h["If-None-Match"] = etag
    try:
        r = (opener or urllib.request.urlopen)(urllib.request.Request(URL, headers=h), timeout=TIMEOUT)
        with r:
            d = json.loads(r.read(200_000)); tag = r.headers.get("ETag")
        if not _valid(d): raise ValueError("unexpected shape")
        with _lock: _state.update(body=d, etag=tag, ok_ts=now, err=None)
        return "ok"
    except urllib.error.HTTPError as e:
        if e.code == 304 and _state["body"] is not None:
            with _lock: _state.update(ok_ts=now, err=None)
            return "not_modified"
        err = f"HTTP {e.code}"
    except (ValueError, json.JSONDecodeError): err = "bad JSON"
    except Exception as e: err = type(e).__name__   # timeout, DNS, refused
    with _lock: _state["err"] = err
    return err

def _loop():
    while True:
        refresh(); time.sleep(POLL_S)

def start():
    if URL: threading.Thread(target=_loop, daemon=True, name="swapflag").start()

def version():
    """Moves on every read of POASwap's status (a new copy, a 304 or an error), so cached swap responses rebuild."""
    with _lock: return (_state["ok_ts"], _state["err"], id(_state["body"]))

def content_version():
    """WS31 item 2a: a stable signature of the flag that moves ONLY when the fields that affect swap rows change (status,
    swaps_live, v2_write_ok, v2_take_ok), not on every poll like version(). Round 11 folds this into the swap cache
    version so a /api/swaps or /api/swaps/<id> copy is not evicted on every 60 s POASwap poll (CACHE_TTL is still the
    time bound). Read-only, no network: it reads the last good copy in memory. None when nothing has been read yet."""
    with _lock:
        d = _state["body"]
    if not isinstance(d, dict):
        return None
    return (d.get("status"), d.get("swaps_live"), d.get("v2_write_ok"), d.get("v2_take_ok"))

def _iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None

def current(now=None, live=True):
    """The flag as POAScan shows it. status: live, paused, coming_soon or unknown. basis: poaswap (a copy at most KEEP_S
    old), expired (older: status unknown) or fallback (POASwap not reached since boot: live is swap/config.SWAPS_LIVE)."""
    now = time.time() if now is None else now
    with _lock: s = dict(_state)
    d, ok = s["body"], s["ok_ts"]
    base = dict(source="poaswap", fetched_at=_iso(ok), age_s=int(now - ok) if ok else None, last_error=s["err"])
    if d is None:
        st = "live" if live else "coming_soon"
        return dict(base, status=st, available=None, swaps_live=bool(live), reason="poaswap_not_reached", message=LABEL[st],
                    open_offer_count=None, updated_at=None, url=DEFAULT_URL, version=None, basis="fallback")
    url = _https(d.get("url")) or DEFAULT_URL
    if now - ok > KEEP_S:
        return dict(base, status="unknown", available=False, swaps_live=None, reason="poaswap_stale", message=LABEL["unknown"],
                    open_offer_count=None, updated_at=d.get("updated_at"), url=url, version=d.get("version"), basis="expired")
    st = d["status"]; n = d.get("open_offer_count")
    out = dict(base, status=st, available=d["available"], swaps_live=d.get("swaps_live") if isinstance(d.get("swaps_live"), bool) else None,
               reason=d.get("reason") if isinstance(d.get("reason"), str) else None, message=clean(d.get("message")) or LABEL[st],
               open_offer_count=n if isinstance(n, int) and not isinstance(n, bool) else None, updated_at=d.get("updated_at"),
               url=url, version=d.get("version"), basis="poaswap")
    _r10_fields(out, d)   # WS29 item 1 (POASCAN_SWAP_V2_ROUND10_FIXES, off by default): additive code / v2_write_ok / v2_take_ok / take_paused
    _r12_cli_fields(out, d)   # WS33 item 4a (POASCAN_SWAP_V2_ROUND12_FIXES, off by default): additive cli_latest / cli_min_supported passthrough
    return out


def _r12_cli_fields(out, d):
    """WS33 (POASCAN_SWAP_V2_ROUND12_FIXES) item 4a: copy POASwap's cli_latest and cli_min_supported from the validated
    flag body onto POAScan's read, ONLY when the Round 12 flag is on and each is a VALID semver string (POASwap ships a
    real CLI, join-with-anything, and publishes its versions; POAScan does not mirror its SDK versions onto the CLI). Off
    by default this adds nothing, so a flag-off copy is byte-identical to 639fd3e6. An absent or non-semver value is
    omitted here, so sdk_version_fields emits the key as null. No new POASwap read: this runs on the existing 60 s poll."""
    try:
        from . import swapv2 as _V2
        if not _V2.round12_on():
            return
        if _V2._valid_semver(d.get("cli_latest")):
            out["cli_latest"] = d.get("cli_latest")
        if _V2._valid_semver(d.get("cli_min_supported")):
            out["cli_min_supported"] = d.get("cli_min_supported")
    except Exception:
        return

def _r10_fields(out, d):
    """WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 1: keep POASwap's code, v2_write_ok, v2_take_ok and take_paused.paused
    from the validated flag body onto POAScan's read (only when the flag is on; off by default this adds nothing, so a
    flag-off copy is byte-identical to 5950071d). Only real booleans are kept for the two v2 flags and take_paused.paused;
    a string, int or null is ignored (the status gate then falls back). code is kept only as a string. No new POASwap read:
    this runs on the existing 60 s swapflag poll copy."""
    try:
        from . import swapv2 as _V2
        if not _V2.round10_on():
            return
    except Exception:
        return
    code = d.get("code")
    out["code"] = code if isinstance(code, str) else None
    out["v2_write_ok"] = _V2.real_bool(d.get("v2_write_ok"))
    out["v2_take_ok"] = _V2.real_bool(d.get("v2_take_ok"))
    tp = d.get("take_paused")
    out["take_paused"] = _V2.real_bool(tp.get("paused")) if isinstance(tp, dict) else None

def _reset():
    """Tests only: back to never reached."""
    with _lock: _state.update(body=None, etag=None, ok_ts=None, attempt_ts=None, err=None)
