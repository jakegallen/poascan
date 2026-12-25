"""One client for POAScan and POASwap: Client().scan and Client().swap. Stdlib only.

Read only: the SDK never signs, never holds keys and never sends payment. Secrets and tokens travel in headers, never in a URL.
Safe by default: requests stay on the configured host, redirects are refused, answers are size capped, a long Retry-After fails fast,
writes are never retried on their own, and server messages lose their links before they reach an exception."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors as E
from . import _scan, _swap
from . import stream as _stream
from . import update as _update
from . import plan as _plan
from . import flow as _flow
from . import alerts as _alerts
from . import takes as _takes
from . import taker as _taker
from . import takeprep as _takeprep
from . import market as _market
from . import maker as _maker
from . import scan_sync as _scan_sync

DEFAULT_BASE = "https://poascan.io"
SWAP_BASE = "https://poaswap.io/api/v1"
NO_QUERY = {"token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization"}
VERSION = "0.10.3"


def sdk_user_agent(user_agent, version=VERSION):
    """WS31 item 3b: the SDK User-Agent. The default prepends poascan-sdk/<version> before the poascan-python/<version>
    token, so server logs that key off either keep working. When a caller supplies a User-Agent, keep it and append
    " poascan-sdk/<version>" only when it carries no poascan-sdk/ token already (never duplicated). Pure."""
    tok = f"poascan-sdk/{version}"
    if not user_agent:
        return f"{tok} poascan-python/{version} (+https://github.com/jakegallen/poascan/tree/main/sdk)"
    return user_agent if "poascan-sdk/" in user_agent else f"{user_agent} {tok}"
MINEPOA_BASE = "https://minepoa.com"
MINEPOA_ALT_BASE = "https://minepoa.org"
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
LIST_KEYS = ("rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")   # the only ones retried on their own
_PORTS = {"http": 80, "https": 443}
_ORDERS_REVOKE_RE = re.compile(r"^/orders/[^/]+/revoke$")   # S10: the openapi path template for a stash cancel (POASWAP_ORDERS)


def _orders_login_error(e):
    """S10 item 3: turn a 401 from an orders route into an Unauthorized that names the sign-in (no token in the message or body)."""
    return E.Unauthorized(
        "orders session required: sign in with poaswap-orders-auth-v1 (POST /api/v1/orders/session) and pass it as session=",
        getattr(e, "status", 401) or 401, getattr(e, "code", None) or "login_required", getattr(e, "retry_after", None), getattr(e, "body", None))


_ALREADY_REVOKED_CODES = ("already_revoked", "order_revoked", "already_done")


def _orders_already_revoked(e):
    """S10 item 2: a 409 that means the order was already revoked (idempotent: treat as success), not too_late. Matches a pinned
    code exactly, then falls back to the shape regex for a host that spells the same meaning differently. The fallback covers, case
    insensitively: already_revoked / already-revoked / alreadyrevoked / already_revoke (the revok stem), order_revoked / order-revoked
    / orderrevoked, and already_done / already-done / alreadydone. too_late and any other 409 code are not matched and still raise."""
    code = str(getattr(e, "code", "") or "")
    if code.lower() in _ALREADY_REVOKED_CODES:
        return True
    return bool(re.search(r"already[_-]?revok|order[_-]?revoked|already[_-]?done", code, re.I))


def _origin(url):
    """(scheme, host, port) of a URL as the client will use it, or None when it does not parse."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname
        if p.scheme not in _PORTS or not host:
            return None
        return (p.scheme, host.lower(), p.port or _PORTS[p.scheme])
    except ValueError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow up to 3 redirects, GET and HEAD only, to the same origin."""
    max_redirections = 3

    def __init__(self, check):
        self._check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() not in ("GET", "HEAD"):
            return None
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        self._check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Base:
    """Shared transport.

    timeout: seconds per request (30). max_retries: tries after the first on 429, 503 and network errors (3), for GET and HEAD only.
    max_wait: the longest Retry-After to wait for (60); a longer ask raises RetryAfterTooLong at once. Without a Retry-After the wait is 1, 2, 4 seconds.
    max_response_bytes: largest answer to read (8 MiB); None turns the cap off. pin_host: refuse requests to any host but the base URL (True).
    follow_redirects: False refuses them; True follows up to 3 on GET and HEAD, on the same host only.
    retry_writes: retry POST and other writes too (False). Off, a 429 or 503 on a POST is raised straight away."""

    def __init__(self, base_url=DEFAULT_BASE, timeout=30, max_retries=3, max_wait=60, user_agent=None, sleep=time.sleep,
                 max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES, pin_host=True, follow_redirects=False, retry_writes=False,
                 update_check=True):
        if _origin(base_url) is None:
            raise ValueError("base_url must be an absolute http or https URL")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.max_response_bytes = max_response_bytes
        self.pin_host = pin_host
        self.follow_redirects = follow_redirects
        self.retry_writes = retry_writes
        self.user_agent = sdk_user_agent(user_agent, VERSION)
        self._sleep = sleep
        self._custom_sleep = sleep is not time.sleep
        self._opts = dict(timeout=timeout, max_retries=max_retries, max_wait=max_wait, user_agent=self.user_agent, sleep=sleep, max_response_bytes=max_response_bytes,
                          pin_host=pin_host, follow_redirects=follow_redirects, update_check=False)
        self._origin = _origin(self.base_url)
        handler = _SameHostRedirect(self._pin) if follow_redirects else _NoRedirect()
        self._opener = urllib.request.build_opener(handler)
        self.upgrade_notice = None   # WS31 item 3b: one-line upgrade_available notice (set by the quiet check), as data for agents
        def _on_notice(n):
            self.upgrade_notice = n.get("notice") if isinstance(n, dict) else None
        _update.schedule_update_check(VERSION, update_check=update_check, user_agent=self.user_agent,
                                      base=self.base_url, on_notice=_on_notice)

    def _pin(self, url):
        if self.pin_host and _origin(url) != self._origin:
            raise E.HostNotAllowed("request would go to a host other than the configured one; refused")

    def _read(self, r, status=None):
        cap = self.max_response_bytes
        if cap is not None:
            try:
                n = int(r.headers.get("Content-Length"))
            except (TypeError, ValueError):
                n = None
            if n is not None and n > cap:
                raise E.ResponseTooLarge(f"answer is larger than max_response_bytes ({cap})", status)
            raw = r.read(cap + 1)
            if len(raw) > cap:
                raise E.ResponseTooLarge(f"answer is larger than max_response_bytes ({cap})", status)
            return raw
        return r.read()

    # transport
    def request(self, method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
        max_r = max_retries if isinstance(max_retries, int) and max_retries >= 0 else self.max_retries   # a write passes 0: never retried on its own
        req_timeout = self.timeout if timeout is None else timeout
        q = {k: v for k, v in (query or {}).items() if v is not None}
        bad = sorted(k for k in q if str(k).lower() in NO_QUERY)
        if bad:
            raise ValueError(f"{', '.join(bad)} never goes in a URL; pass secret= or token= so it travels in a header")
        url = self.base_url + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        self._pin(url)
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        hd = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if body is not None or method == "POST":
            hd["Content-Type"] = "application/json"
        hd.update({k: v for k, v in (headers or {}).items() if v is not None})
        # A per-request User-Agent override (in any capitalization) gets the same append rule (idempotent for the default,
        # which already carries a poascan-sdk/ token). Collapse every case variant of "user-agent" onto the canonical
        # "User-Agent" key and drop the others, so urllib's title-casing cannot send the header twice or let an override
        # ride in without the token (JS/Python parity with core.js). An explicit "User-Agent" wins over another casing.
        _h = headers or {}
        per_req = _h.get("User-Agent")
        if per_req is None:
            for _k, _v in _h.items():
                if isinstance(_k, str) and _k.lower() == "user-agent" and _v is not None:
                    per_req = _v
                    break
        for _k in [k for k in hd if isinstance(k, str) and k.lower() == "user-agent"]:
            hd.pop(_k, None)
        hd["User-Agent"] = sdk_user_agent(per_req, VERSION) if per_req is not None else self.user_agent
        may_retry = method in SAFE_METHODS or self.retry_writes
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, method=method, headers=hd)
            try:
                with self._opener.open(req, timeout=req_timeout) as r:
                    raw = self._read(r)
                    ctype = r.headers.get("Content-Type", "")
                    return json.loads(raw) if "json" in ctype and raw else raw.decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if 300 <= e.code < 400:
                    raise E.RedirectRefused("the server answered with a redirect; redirects are refused", e.code) from None
                raw = self._read(e, e.code)
                try:
                    d = json.loads(raw)
                except Exception:
                    d = {"error": raw.decode("utf-8", "replace")[:300]}
                if not isinstance(d, dict):
                    d = {"error": str(d)}
                ra = _retry_after(e.headers.get("Retry-After"), d.get("retry_after_s"))
                warming = _warming(e.code, e.headers, d)
                if e.code in (429, 503) and may_retry and attempt < max_r:
                    if ra is not None and ra > self.max_wait:
                        raise E.RetryAfterTooLong(f"the server asked to wait {ra:g}s, more than max_wait ({self.max_wait}s)", e.code, d.get("code"), ra, d, warming) from None
                    attempt += 1
                    self._sleep(min(self.max_wait, ra if ra is not None else 2 ** (attempt - 1)))
                    continue
                cls = E.SlotLatched if E.is_latched(d) else E.BY_STATUS.get(e.code, E.PoascanError)
                msg = d.get("error") if isinstance(d.get("error"), str) and d.get("error") else f"HTTP {e.code}"
                raise cls(msg, e.code, d.get("code"), ra, d, warming) from None
            except E.PoascanError:
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if isinstance(getattr(e, "reason", None), E.PoascanError):
                    raise e.reason from None
                if may_retry and attempt < max_r:
                    attempt += 1
                    self._sleep(min(self.max_wait, 2 ** (attempt - 1)))
                    continue
                raise E.PoascanError(f"network error: {getattr(e, 'reason', e)}") from None

    def _op(self, op_id, path_params, query, extra, body=None, headers=None):
        method, path = self.OPS[op_id]
        for k, v in path_params.items():
            if v is None or v == "":
                raise ValueError(f"{k} is required")
            path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=""))
        q = dict(query)
        q.update(extra or {})
        return self.request(method, path, q, body, self._auth(op_id, dict(headers or {})))

    def _auth(self, op_id, headers):
        return headers

    def stability(self, op_id):
        """stable, beta (new, may change) or unstable (shape may change)."""
        return self.STABILITY.get(op_id, "stable")

    # pagination
    def paginate(self, method, *args, max_items=None, **params):
        """Yield items across pages. method: a client method (client.atp20_tokens) or its name.
        Follows next_cursor (cursor=) or, for offset lists, offset += page size until a short page."""
        fn = getattr(self, method) if isinstance(method, str) else method
        by_offset = "offset" in _query_of(fn) and "cursor" not in _query_of(fn)
        n = 0
        while True:
            page = fn(*args, **params)
            items, nxt = _items(page)
            for it in items:
                yield it
                n += 1
                if max_items is not None and n >= max_items:
                    return
            if nxt:
                params["cursor"] = nxt
            elif by_offset and items and len(items) >= int(params.get("limit") or 1 << 30):
                params["offset"] = int(params.get("offset") or 0) + len(items)
            else:
                return

class ScanClient(_Base, _scan.ScanOps):
    """POAScan: the read-only explorer for Proof of Agent. ScanClient().agent_profile("poa1...")"""
    OPS, STABILITY, SPEC_VERSION = _scan.OPS, _scan.STABILITY, _scan.SPEC_VERSION

    def __init__(self, base_url=DEFAULT_BASE, **kw):
        super().__init__(base_url, **kw)
        self._makers = _takes.MakerRecords()

    def list_swaps(self, status=None, offset=None, limit=None, **opts):
        """0.8.0: the swap offer rows from GET /api/v1/swaps, each with takes (and take_path on held and filled rows). Read only.
        See poascan.takes.list_swaps and poascan.swap_takes."""
        return _takes.list_swaps(self, status, offset, limit, **opts)

    def swaps_quote(self, maker=None, addr=None, limit=None, asset=None, **opts):
        """WS35 item 3 (SDK 0.10.3): one combined market-maker read, GET /api/v1/swaps/quote. Returns {as_of, commit,
        status, market, open_offers, maker_offers?, address_balance?} so a maker polling loop drops from six reads to
        two. Read only. maker/addr are poa1 addresses, limit is 1..50 (default 20 server-side), asset is SOL or ETH; a
        bad value raises ValueError before any request. See poascan.build_swaps_quote for the pure request builder."""
        from . import swapwallet as _SW
        req = _SW.build_swaps_quote(maker=maker, addr=addr, limit=limit, asset=asset)
        return self.request("GET", "/api/v1/swaps/quote", query=req["query"], **opts)

    def get_maker_record(self, addr, max_age_s=None, force=False, **opts):
        """0.8.0: one maker's release record over the last 10 closes (GET /api/v1/swaps/maker/<poa1>), cached. Honors Retry-After and
        returns the last good copy with stale=True when the read keeps failing. See poascan.takes."""
        return self._makers.get(self, addr, max_age_s=max_age_s, force=force, **opts)

    def fresh_health(self, **opts):
        """S2: service and indexer freshness (GET /api/v1/health) as a compact view (state, node freshness, feeds, fast_index). See poascan.scan_sync.fresh_health."""
        return _scan_sync.fresh_health(self.health(**opts))

    def fast_index(self, **opts):
        """S2: fast-index lag and backfill progress from GET /api/v1/health, normalized; None when the body has no fast_index. See poascan.scan_sync.fast_index."""
        return _scan_sync.fast_index(self.health(**opts))

    def price_fields(self, **opts):
        """S2: POA USD reference fields (GET /api/v1/price); every money field carried as a string. See poascan.scan_sync.price_fields."""
        return _scan_sync.price_fields(self.price(**opts))


class SwapClient(_Base, _swap.SwapOps):
    """POASwap: the swap book, quotes and the dry run compose, from POASwap's public spec. SwapClient().quote(pair="SOL-solana", side="buy", amount=0.1)

    Reads plus compose and the Relay quote only. It never signs, posts offers or sends payment. A webhook or alert
    token goes in X-POASwap-Token (when the route names it) or Authorization: Bearer, never the URL."""
    OPS, STABILITY, SPEC_VERSION = _swap.OPS, _swap.STABILITY, _swap.SPEC_VERSION

    def __init__(self, base_url=SWAP_BASE, **kw):
        super().__init__(base_url, **kw)

    def stream(self, name, pair=None, offer=None, token=None, page=None, **opts):
        """Follow a public POASwap stream, read only: "book" (/stream), "fills" (/fills/stream), "track" (/track/stream, pass offer)
        or "agent" (/agent/stream, pass token=; it travels in Authorization, never the URL).

        for ev in client.swap.stream("fills", pair="SOL-solana"): ...   (ev is {"event", "id", "data"})
        Options: stop (a threading.Event), last_event_id, base_backoff (1.0), max_backoff (30.0), max_reconnects, idle_timeout (60.0),
        max_message_bytes (1 MiB), include_heartbeats, on_reconnect. Reconnects with exponential backoff and jitter."""
        path = _stream.STREAMS.get(name)
        if path is None:
            raise ValueError("stream must be one of " + ", ".join(_stream.STREAMS))
        if page is not None:
            raise ValueError("page never goes in a URL; pass token so it travels in a header")
        if name == "track" and not offer:
            raise ValueError("offer is required for the track stream")
        query = {"pair": pair, "offer": offer}
        headers = dict(opts.pop("headers", None) or {})
        if name == "agent":
            if not token:
                raise ValueError("token is required for the agent stream and travels in Authorization, never the URL")
            headers["Authorization"] = token if str(token).startswith("Bearer ") else "Bearer " + str(token)
        if name == "track":
            opts.setdefault("stop_when", lambda e: isinstance(e["data"], dict) and e["data"].get("terminal") is True)
        return _stream.sse_stream(self, path, query, headers=headers, **opts)

    def watch_fill(self, offer_id, **opts):
        """Follow one offer to verified, failed or a timeout. Done only when it is filled and payout.state is "verified"; unknown is not done.
        Returns a FillResult. See poascan.stream.watch_fill for the options."""
        return _stream.watch_fill(self, offer_id, **opts)

    def market_fx(self, **opts):
        """S1: reliable SOL/USD rate (GET /fx), normalized. rate is a Decimal string or None when stale. See poascan.market.fx_rate."""
        return _market.fx_rate(self.fx(**_market.no_fee_override(opts)))

    def market_trades(self, **opts):
        """S1: latest real trades (GET /trades/recent), normalized; money stays Decimal strings. See poascan.market.recent_trades."""
        return _market.recent_trades(self.trades_recent(**_market.no_fee_override(opts)))

    def best_quote(self, **opts):
        """S1: best-execution buy quote (GET /quote2) with the 1% fee surfaced once; every money field a Decimal string. See poascan.market.best_quote."""
        return _market.best_quote(self.quote2(**_market.no_fee_override(opts)))

    def book_cost(self, pair=None, **opts):
        """S1: per-offer cost of taking (GET /book), the 1% fee already in cost_lamports / cost_sol / cost_usd. See poascan.market.book_cost."""
        return _market.book_cost(self.book(**_market.no_fee_override(opts)), pair=pair)

    def usd_price(self, **opts):
        """S1: POA in USD from filled swaps only (GET /price). usd_per_poa may be None when the window is thin."""
        return self.price(**_market.no_fee_override(opts))

    def best_offer(self, **opts):
        """S4 WS16: the single cheapest whole offer that covers the amount (GET /quote2?pick=best_offer), 1% fee surfaced once. See poascan.market.best_offer.
        Returns {"unsupported": True} when the host answers 400 or 404 for pick (an older POASwap without it)."""
        opts = _market.no_fee_override(opts)
        try:
            reply = self.quote2(pick="best_offer", **opts)
        except (E.BadRequest, E.NotFound) as e:
            if e.status in (400, 404):
                return {"unsupported": True}
            raise
        return _market.best_offer(reply)

    def best_offers(self, **opts):
        """S4 WS23: the n cheapest whole offers that each fully cover the amount (GET /quote2?pick=best_offers); USD sizing (amount_usd) echoed in conversion. See poascan.market.best_offers.
        Returns {"unsupported": True} when the host answers 400 or 404 for pick (an older POASwap without it)."""
        opts = _market.no_fee_override(opts)
        try:
            reply = self.quote2(pick="best_offers", **opts)
        except (E.BadRequest, E.NotFound) as e:
            if e.status in (400, 404):
                return {"unsupported": True}
            raise
        return _market.best_offers(reply)

    def book_deltas(self, since=None, pair=None, **opts):
        """S3 WS14 (POASwap #219): live book and trade deltas, the polling fallback (GET /book/deltas?since=<v>&pair=), normalized. See poascan.market.book_deltas.
        Pass the last v you saw as since to get only what changed. Returns {"unsupported": True} when the host answers 400 or 404 (no POASWAP_BOOK_DELTAS)."""
        _market.no_fee_override(opts)
        query = {}
        if since is not None:
            query["since"] = since
        if pair is not None:
            query["pair"] = pair
        try:
            reply = self.request("GET", "/book/deltas", query, headers=opts.get("headers"), timeout=opts.get("timeout"), max_retries=opts.get("max_retries"))
        except (E.BadRequest, E.NotFound) as e:
            if e.status in (400, 404):
                return {"unsupported": True}
            raise
        return _market.book_deltas(reply)

    def book_deltas_stream(self, pair=None, last=None, on_event=None, on_resync=None, stop=None, include_heartbeats=False,
                           idle_timeout=45.0, max_reconnects=6, fallback_to_polling=True, poll_interval=2.0, polls_before_retry=None, **opts):
        """S10 item 4 (POASwap #219): follow the live book and trade deltas over GET /book/deltas/stream (SSE), read only and keyless.

        A generator of normalized frames (dicts): "snapshot" / "resync" carry the whole compact book under "snapshot"; offer_added /
        offer_removed / offer_changed / trade carry the S3 delta fields; "hb" is a heartbeat (hidden unless include_heartbeats). The
        stream reader reconnects on its own with jittered backoff and resumes with Last-Event-ID (the "v" or "v.<seq>" frame id). A
        missing heartbeat for idle_timeout (45 s) counts as dead and forces a reconnect. When the host does not serve the route (404,
        POASWAP_BOOK_DELTAS off) it yields one {"event": "unsupported", "unsupported": True} and ends. After max_reconnects (6) failed
        connects in a row it falls back to polling GET /book/deltas every poll_interval (clamped to >= 1 s, default 2 s) from the last v
        seen, unless fallback_to_polling is False (then the stream error is raised). The polling fallback is not permanent: it runs for
        polls_before_retry reads (default about 60 s worth) and then retries the SSE stream from the last id, so a transient outage does
        not pin a caller to polling forever; a transient GET /book/deltas error backs off (capped) and keeps polling instead of raising.
        on_event(frame) fires for each delta, on_resync(snapshot) for a snapshot or resync. Pass a threading.Event as stop= to end it.
        The 1% fee is anchored server-side; no fee-override is accepted."""
        _market.no_fee_override(opts)
        query = {"pair": pair}
        poll_s = max(1.0, poll_interval if isinstance(poll_interval, (int, float)) and poll_interval > 0 else 2.0)
        max_polls = (int(polls_before_retry) if isinstance(polls_before_retry, (int, float)) and polls_before_retry > 0
                     else max(1, round(60.0 / poll_s)))

        def emit(out):
            try:
                if out["event"] in ("snapshot", "resync"):
                    if on_resync:
                        on_resync(out.get("snapshot"))
                elif out["event"] != "hb" and on_event:
                    on_event(out)
            except Exception:
                pass

        last_v = None
        if isinstance(last, str) and last.split(".")[0].isdigit():
            last_v = int(last.split(".")[0])
        elif isinstance(last, int):
            last_v = last
        resume_id = str(last) if last is not None else None   # full "v.<seq>" id to resume from when the SSE stream is retried

        def run():
            nonlocal last_v, resume_id
            while True:   # SSE, then a bounded polling window, then retry the SSE stream (periodic retry, not permanent polling)
                if stop is not None and stop.is_set():
                    return
                try:
                    for frame in _stream.sse_stream(self, _market.BOOK_DELTAS_STREAM_PATH, query, stop=stop, last_event_id=resume_id,
                                                    resume=True, idle_timeout=idle_timeout, max_reconnects=max_reconnects, include_heartbeats=True,
                                                    headers=opts.get("headers")):
                        out = _market.delta_stream_event(frame)
                        if isinstance(frame, dict) and frame.get("id") is not None:
                            resume_id = str(frame["id"])
                        if isinstance(out.get("v"), int):
                            last_v = out["v"]
                        if out["event"] == "hb" and not include_heartbeats:
                            continue
                        emit(out)
                        yield out
                    return
                except E.NotFound:
                    yield {"event": "unsupported", "unsupported": True}
                    return
                except E.PoascanError:
                    if not fallback_to_polling:
                        raise
                # Polling fallback: the SSE stream was lost past max_reconnects. Keep the local book in step with GET /book/deltas
                # for up to max_polls reads, then break out to retry the SSE stream from resume_id.
                polls = 0
                backoff = poll_s
                while polls < max_polls:
                    if stop is not None and stop.is_set():
                        return
                    try:
                        reply = self.book_deltas(since=last_v, pair=pair, headers=opts.get("headers"))
                        backoff = poll_s
                        polls += 1
                    except E.PoascanError as e:
                        status = getattr(e, "status", None)
                        if status is not None and status < 500:
                            raise
                        self._sleep(backoff)
                        backoff = min(backoff * 2, 30.0)
                        continue
                    except OSError:
                        # _request wraps URLError, TimeoutError and ConnectionError as PoascanError, but a read-time OSError it
                        # does not name (eg ssl.SSLError) reaches here unwrapped. Treat it like a transient 5xx: back off (capped)
                        # and keep polling, so a non-PoascanError network error does not propagate out of the fallback.
                        self._sleep(backoff)
                        backoff = min(backoff * 2, 30.0)
                        continue
                    if isinstance(reply, dict) and reply.get("unsupported"):
                        yield {"event": "unsupported", "unsupported": True}
                        return
                    if reply.get("resync") and reply.get("snapshot"):
                        snap = reply["snapshot"]
                        out = {"event": "resync", "v": snap.get("v", reply.get("v")), "seq": None, "snapshot": snap}
                        if isinstance(reply.get("v"), int):
                            last_v = reply["v"]
                        emit(out)
                        yield out
                    else:
                        for ev in reply.get("events", []):
                            out = {"event": ev.get("type"), "seq": None, **ev}
                            if out.get("v") is None:
                                out["v"] = reply.get("v")
                            emit(out)
                            yield out
                        if isinstance(reply.get("v"), int):
                            last_v = reply["v"]
                    self._sleep(poll_s)
                # The polling window advanced last_v past the id of the last SSE frame. Resume the retried SSE stream from last_v,
                # not the stale frame id, or a real host replays every delta the poll already emitted (duplicate on_event calls).
                if last_v is not None:
                    try:
                        resume_v = int(str(resume_id).split(".")[0]) if resume_id is not None else None
                    except (TypeError, ValueError):
                        resume_v = None
                    if resume_v is None or last_v > resume_v:
                        resume_id = str(last_v)

        return run()

    def my_swaps_pending(self, takes, **opts):
        """S10 item 5: the pending state of up to 20 of your takes in one read (POST /my/swaps/pending with {"takes": [{"offer", "ref"?}]}).
        See poascan.market.pending_swaps. Each offer is a 64-hex id and each ref (when given) a base58 Solana signature; more than 20,
        a bad shape or a key-shaped field raise before the request leaves. Read only and keyless: no session, no key, nothing in a URL.
        Returns {"rows": [...]} in input order (poa a Decimal string) or {"unsupported": True} when the host answers 404 (no
        POASWAP_MY_SWAPS_PENDING)."""
        clean = _market.clean_pending_takes(takes)
        _market.no_fee_override(opts)
        try:
            reply = self.request("POST", _market.MY_SWAPS_PENDING_PATH, body={"takes": clean},
                                 headers=opts.get("headers"), timeout=opts.get("timeout"), max_retries=opts.get("max_retries"))
        except E.NotFound:
            return {"unsupported": True}
        return _market.pending_swaps(reply)

    def maker_overview(self, agent=None, **opts):
        """S6: one Agent's record as a maker (GET /makers), normalized; the counts stay integers and fill_rate stays a Decimal
        string. See poascan.maker.parse_maker_overview. Read only, keyless.
        Returns {"unsupported": True} when the host answers 400 or 404 (an older POASwap without the route)."""
        opts = _market.no_fee_override(opts)
        try:
            reply = self.makers(agent=agent, **opts)
        except (E.BadRequest, E.NotFound) as e:
            if e.status in (400, 404):
                return {"unsupported": True}
            raise
        return _maker.parse_maker_overview(reply)

    def maker_toolkit(self, agent=None, rl=None, **opts):
        """S6: one Agent's maker desk (GET /maker/tools): per-pair fill stats, relist suggestions (pass relist_next back as rl)
        and composer ladder entries, with the 1% fee surfaced once. See poascan.maker.parse_maker_tools. Prompts only, never posts.
        agent is optional here, matching the JS makerToolkit option. Returns {"unsupported": True} on a 400 or 404 (older POASwap)."""
        opts = _market.no_fee_override(opts)
        try:
            reply = self.maker_tools(agent=agent, rl=rl, **opts)
        except (E.BadRequest, E.NotFound) as e:
            if e.status in (400, 404):
                return {"unsupported": True}
            raise
        return _maker.parse_maker_tools(reply)

    def quote_to_take(self, offer_id, **opts):
        """Plan for taking one open offer, as data; fails closed. See poascan.plan.quote_to_take. Nothing is taken."""
        return _plan.quote_to_take(self, offer_id, **opts)

    def preflight(self, **opts):
        """One read only pre-flight before you sign. See poascan.plan.preflight. Accepts a SwapClient or a Client."""
        return _plan.preflight(self, **opts)

    def quote_checked(self, **opts):
        """0.8.2: GET /quote plus one POASwap /status read per distinct routed offer; ok is False when a routed offer is Stuck or contested.
        See poascan.plan.quote_checked. Read only."""
        return _plan.quote_checked(self, **opts)

    def compose_checked(self, **opts):
        """0.8.2: GET /compose plus one POASwap /status read per distinct offer in summary.offers; ok is False when a routed offer is Stuck or contested.
        See poascan.plan.compose_checked. Read only."""
        return _plan.compose_checked(self, **opts)

    def spendable_poa(self, address, **opts):
        """Spendable POA from the documented public /api/v1/address endpoint. Never invents a balance."""
        return _plan.spendable_poa(self, address, **opts)

    def maker_offer_plan(self, **opts):
        """Plan for posting one sell offer, as data; fails closed with no verified payout address. See poascan.plan.maker_offer_plan."""
        return _plan.maker_offer_plan(**opts)

    def watch_ask(self, offer_id, **opts):
        """Follow one ask without false drop-outs. See poascan.plan.watch_ask."""
        return _plan.watch_ask(self, offer_id, **opts)

    def wait_for_offer(self, **opts):
        """Wait for a new ask, with a diagnosis when none appears. See poascan.plan.wait_for_offer."""
        return _plan.wait_for_offer(self, **opts)

    def _orders_auth(self, opts):
        """S10 item 3: pull the poaswap-orders-auth-v1 session (and any caller headers) out of opts and return the request headers. The
        session travels in Authorization: Bearer only, never in a URL, and is never logged. The SDK keeps no key and never signs."""
        session = opts.pop("session", None)
        headers = dict(opts.pop("headers", None) or {})
        if session is not None:
            s = str(session).strip()
            if not s:
                raise TypeError("session must be a non-empty poaswap-orders-auth-v1 token")
            headers["Authorization"] = s if s.startswith("Bearer ") else "Bearer " + s
        return headers

    def stash_take(self, offer=None, taker=None, ref=None, payment_b64=None, intent=None, **opts):
        """S5: stash a wallet take so you can finish the swap later from any device with the same wallet (item 19a). Unsigned only:
        pass the wallet's OWN already-signed payment in payment_b64; this never signs or holds a key. Returns the normalized stash
        reply {"ref", "status", "hold_until", "expires_ts", "terminal", "raw"} (status waiting_seller on success). NotFound when
        POASWAP_TAKE_FINISH is off on this POASwap; BadRequest (422) when the payment or ref does not match; Conflict (409) when the
        offer is gone or not open; Unavailable (503) when the orders store is off. Pass session= for the poaswap-orders-auth-v1 token;
        without it POASwap answers 401 and this raises Unauthorized naming the sign-in. When POASWAP_TAKE_FINISH is off the live spec has
        no stash route, so instead of a misleading NotFound this returns a reply with "unsupported" True (NotFound stays for an
        unknown ref on a host that has the route). See poascan.taker."""
        req = _taker.build_take_stash(offer=offer, taker=taker, ref=ref, payment_b64=payment_b64, intent=intent)
        headers = self._orders_auth(opts)
        try:
            return _taker.parse_take_stash(self.request(req["method"], req["path"], body=req["body"], headers=headers, **opts))
        except E.Unauthorized as e:
            raise _orders_login_error(e) from None
        except E.NotFound:
            if self._has_stash_route(**opts) is False:
                return _taker.unsupported_stash(ref)
            raise

    def take_stash_status(self, ref, **opts):
        """S5: read the status of one stashed take (items 18 and 24, My Swaps and pending-take). Status only, never a payment,
        receipt or key. Pass session= for the poaswap-orders-auth-v1 token. Returns the normalized reply, or a reply with
        "unsupported" True when POASWAP_TAKE_FINISH is off (no stash route in the live spec); NotFound stays for an unknown ref on a
        host that has the route. See poascan.taker."""
        r = ref.strip() if isinstance(ref, str) and ref.strip() else None
        if not r:
            raise TypeError("ref is required")
        from urllib.parse import quote as _q
        headers = self._orders_auth(opts)
        try:
            return _taker.parse_take_stash(self.request("GET", _taker.TAKE_STASH_PATH + "/" + _q(r, safe=""), headers=headers, **opts))
        except E.Unauthorized as e:
            raise _orders_login_error(e) from None
        except E.NotFound:
            if self._has_stash_route(**opts) is False:
                return _taker.unsupported_stash(r)
            raise

    def cancel_take_stash(self, ref, **opts):
        """S10 item 2 (spec #323): cancel a pending stashed take. A stash is an orders row, so its cancel is the orders revoke, NOT a
        DELETE: this sends POST /orders/<ref>/revoke with the caller's session and returns {"ref", "order", "nonce_advance", "raw"},
        where nonce_advance is the UNSIGNED transaction your wallet signs and then sends with submit_take_stash_cancel. The SDK never
        signs and never retries this write. The method name is unchanged from S5 so callers do not break; the return shape changed (see
        CHANGELOG). Pass session= (a poaswap-orders-auth-v1 token); without it POASwap answers 401 and this raises Unauthorized naming
        the sign-in. A revoke of an order already revoked is idempotent and returns as success; 409 too_late (paying or later) raises
        Conflict and must not be retried. When POASWAP_ORDERS is off the live spec has no /orders/<ref>/revoke route, so this returns a
        reply with "unsupported" True. See poascan.taker."""
        r = ref.strip() if isinstance(ref, str) and ref.strip() else None
        if not r:
            raise TypeError("ref is required")
        from urllib.parse import quote as _q
        headers = self._orders_auth(opts)
        opts.pop("max_retries", None)   # a write forces 0, like JS; drop any caller value so **opts does not collide with max_retries=0
        path = _taker.ORDERS_PATH + "/" + _q(r, safe="") + "/revoke"
        try:
            return _taker.parse_orders_revoke(self.request("POST", path, headers=headers, max_retries=0, **opts))
        except E.Conflict as e:
            if _orders_already_revoked(e):
                rev = _taker.parse_orders_revoke(getattr(e, "body", None))
                if not rev.get("ref"):
                    rev["ref"] = r
                return rev
            raise
        except E.Unauthorized as e:
            raise _orders_login_error(e) from None
        except E.NotFound:
            if self._has_orders_revoke_route(**opts) is False:
                return _taker.unsupported_revoke(r)
            raise

    def submit_take_stash_cancel(self, ref, signed_tx, **opts):
        """S10 item 2: finish a stash cancel by sending the wallet's already-signed nonce advance (from cancel_take_stash) to
        POST /orders/<ref>/revoke/submit. UNSIGNED-in only: pass the signed_tx the wallet produced; the SDK never signs and never
        retries. Returns {"ref", "order", "raw"}. session=, 401, idempotent-already-revoked and unsupported (POASWAP_ORDERS off) behave
        as in cancel_take_stash. See poascan.taker."""
        r = ref.strip() if isinstance(ref, str) and ref.strip() else None
        if not r:
            raise TypeError("ref is required")
        tx = signed_tx.strip() if isinstance(signed_tx, str) and signed_tx.strip() else (signed_tx if isinstance(signed_tx, (dict, list)) else None)
        if not tx:
            raise TypeError("signed_tx is required: the wallet's already-signed nonce advance from cancel_take_stash")
        from urllib.parse import quote as _q
        headers = self._orders_auth(opts)
        opts.pop("max_retries", None)   # a write forces 0, like JS; drop any caller value so **opts does not collide with max_retries=0
        path = _taker.ORDERS_PATH + "/" + _q(r, safe="") + "/revoke/submit"
        try:
            rep = _taker.parse_orders_revoke_submit(self.request("POST", path, body={"signed_tx": tx}, headers=headers, max_retries=0, **opts))
            if not rep.get("ref"):
                rep["ref"] = r
            return rep
        except E.Conflict as e:
            if _orders_already_revoked(e):
                rep = _taker.parse_orders_revoke_submit(getattr(e, "body", None))
                if not rep.get("ref"):
                    rep["ref"] = r
                return rep
            raise
        except E.Unauthorized as e:
            raise _orders_login_error(e) from None
        except E.NotFound:
            if self._has_orders_revoke_route(**opts) is False:
                return _taker.unsupported_revoke_submit(r)
            raise

    def _spec_path_list(self, **opts):
        """S5/S10: read the live POASwap openapi path list once (cached on the client). None when the spec could not be read (then a 404
        stays a NotFound, never a fabricated unsupported). Read only; no key, token or payment."""
        if not hasattr(self, "_spec_paths"):
            try:
                spec = self.request("GET", "/openapi.json", timeout=opts.get("timeout"))
                self._spec_paths = list(spec.get("paths", {}).keys()) if isinstance(spec, dict) and isinstance(spec.get("paths"), dict) else []
            except Exception:
                self._spec_paths = None
        return self._spec_paths

    def _has_stash_route(self, **opts):
        """S5: feature detect the wallet-take stash routes. True when the host declares a /take/stash path (POASWAP_TAKE_FINISH on),
        False when it does not, None when the spec could not be read."""
        paths = self._spec_path_list(**opts)
        if paths is None:
            return None
        p = _taker.TAKE_STASH_PATH
        return any(x == p or x.startswith(p + "/") for x in paths)

    def _has_orders_revoke_route(self, **opts):
        """S10: feature detect the orders revoke routes. True when the host declares /orders/<ref>/revoke (POASWAP_ORDERS on), False when
        it does not, None when the spec could not be read."""
        paths = self._spec_path_list(**opts)
        if paths is None:
            return None
        return any(_ORDERS_REVOKE_RE.match(x) for x in paths)

    def prepare_buy(self, offer=None, taker=None, payer=None, idempotency_key=None, slot=None, **opts):
        """S5 (POASwap items 15 and 20): an idempotent Quick Buy prepare. UNSIGNED and keyless: pass only the offer id and the buyer's
        two public addresses (taker poa1 and payer pubkey); never an amount, key, seed, secret or signed payment. Returns the normalized
        prepare {"prepare_id", "offer", "lamports", "fee", "total_lamports", "txs", "nonce", "expires_at", "slot", "slots", "flow",
        "never", "raw"}; the txs are the unsigned transactions your wallet signs, and the 1% fee is the server's leg, charged once.
        idempotency_key (optional) travels in the Idempotency-Key header, so a retry returns the same transaction and takes no second
        nonce slot. slot (optional, item 20) asks for a specific payment slot. A prepare is a write and is not retried on its own; resend
        with the SAME idempotency_key. Refusals raise: Conflict (409) carries code slots_full with busy_until, or not_open / expiring /
        unsupported / paused; RateLimited (429) is rate_limited; read them with prepare_refused(err). When POASWAP_QUICK_BUY_PREP is off
        the live spec has no /buy/prepare route, so instead of a misleading NotFound this returns a reply with "unsupported" True. See
        poascan.takeprep."""
        req = _takeprep.build_buy_prepare(offer=offer, taker=taker, payer=payer, idempotency_key=idempotency_key, slot=slot)
        headers = dict(opts.pop("headers", None) or {})
        headers.update(req["headers"])
        try:
            return _takeprep.parse_buy_prepare(self.request(req["method"], req["path"], body=req["body"], headers=headers, **opts))
        except E.NotFound:
            if self._has_buy_prepare_route(**opts) is False:
                return _takeprep.unsupported_buy_prepare()
            raise

    def _has_buy_prepare_route(self, **opts):
        """S5: feature detect the Quick Buy prepare route by reading the live POASwap openapi once (cached on the client). True when the
        host declares /buy/prepare (POASWAP_QUICK_BUY_PREP on), False when it does not, None when the spec could not be read (then a 404
        stays a NotFound, never a fabricated unsupported). Read only; no key, token or payment."""
        if not hasattr(self, "_buy_prepare_route"):
            try:
                spec = self.request("GET", "/openapi.json", timeout=opts.get("timeout"))
                paths = list(spec.get("paths", {}).keys()) if isinstance(spec, dict) and isinstance(spec.get("paths"), dict) else []
                p = _takeprep.BUY_PREPARE_PATH
                self._buy_prepare_route = any(x == p or x.startswith(p + "/") for x in paths)
            except Exception:
                self._buy_prepare_route = None
        return self._buy_prepare_route

    def _auth(self, op_id, headers):
        tok = headers.get("Authorization")
        if tok and not str(tok).startswith("Bearer "):
            headers["Authorization"] = "Bearer " + str(tok)
        return headers

    # ---- 0.6.0: hands-off flow. READ minepoa's docs (https://minepoa.com/go.md, /skill.md) before every write; reread, do not skim. ----
    @property
    def minepoa(self):
        """The minepoa.com client the write helpers use (created on first use, pinned to its host)."""
        m = getattr(self, "_minepoa", None)
        if m is None:
            o = dict(self._opts)
            m = self._minepoa = MinepoaClient(**o)
        return m

    @property
    def scan_client(self):
        s = getattr(self, "_scan", None)
        if s is None:
            s = self._scan = ScanClient(**dict(self._opts))
        return s

    def window(self, **opts):
        """The trade window from /swaps/status: ready, epoch_closing, closing, warming or recovering, with times read from the API. See poascan.flow.window."""
        return _flow.window(self, **opts)

    def wait_until_ready(self, **opts):
        """Wait out a close (about 15 min), an upgrade (about 30 min today, 2 to 5 min later) or a warm-up. See poascan.flow.wait_until_ready."""
        return _flow.wait_until_ready(self, **opts)

    def wait_for(self, offer_id, stage, **opts):
        """Wait for an offer to reach a stage; alert driven with alerts={"id", "token"}, polling as fallback. See poascan.flow.wait_for."""
        return _flow.wait_for(self, offer_id, stage, **opts)

    def settlement(self, offer_id, **opts):
        """payment_landed (display only), attestations and refunds by offer. See poascan.flow.settlement."""
        return _flow.settlement(self, offer_id, **opts)

    def refunds_by_offer(self, offer_id, **opts):
        return _flow.refunds_by_offer(self, offer_id, **opts)

    def reclaim(self, offer_id, signer, approve, **opts):
        """Reclaim an expired offer (a write; your signer and approve decide). Reread minepoa's docs first. See poascan.flow.reclaim."""
        return _flow.reclaim(self, offer_id, signer, approve, **opts)

    def create_offer_safe(self, plan, agent, signer, approve, **opts):
        """Create an offer without a blind retry (a write). Reread minepoa's docs first. See poascan.flow.create_offer_safe."""
        return _flow.create_offer_safe(self, plan, agent, signer, approve, **opts)

    def receipt_guard(self, offer, intent, **opts):
        """Check-only maker receipt guard. See poascan.flow.receipt_guard. The SDK never signs or sends."""
        return _flow.receipt_guard(self, offer, intent, **opts)

    def broadcast_held(self, offer_id, **opts):
        """0.6.7: taker broadcast watchdog. See poascan.flow.broadcast_held. Read only unless auto_complete=True."""
        return _flow.broadcast_held(self, offer_id, **opts)

    def orphan_payment(self, offer, **opts):
        """0.6.8: orphan-payment detection (read only). See poascan.intents.orphan_payment. The SDK never moves funds."""
        return _flow.orphan_payment(self, offer, **opts)

    def sign_receipt(self, offer, **opts):
        """0.6.7: check-only scoped receipt request. See poascan.flow.sign_receipt. Never signs or sends."""
        return _flow.sign_receipt(self, offer, **opts)

    def release_one(self, offer_id, expected_ref, **opts):
        """CHECK ONLY: verify exactly the expected ref is pending. Never sends; sending waits on the owner's approval. See poascan.flow.release_one."""
        return _flow.release_one(self, offer_id, expected_ref, **opts)

    def take_flow(self, offer_id, signer, approve, **opts):
        """The resumable take flow (a write; your signer and approve decide). Reread minepoa's docs first. See poascan.flow.take_flow."""
        return _flow.take_flow(self, offer_id, signer, approve, **opts)

    def subscribe_alerts(self, agent, signer, **opts):
        return _alerts.subscribe_alerts(self, agent, signer, **opts)

    def alert_events(self, sub_id, token, **opts):
        return _alerts.alert_events(self, sub_id, token, **opts)

    def alerts_replay(self, sub_id, token, **opts):
        return _alerts.alerts_replay(self, sub_id, token, **opts)

    def alerts_pending(self, sub_id, token):
        return _alerts.alerts_pending(self, sub_id, token)

    def alerts_get(self, sub_id, token):
        return _alerts.alerts_get(self, sub_id, token)

    def alerts_test(self, sub_id, token):
        return _alerts.alerts_test(self, sub_id, token)

    def alerts_remove(self, sub_id, token):
        return _alerts.alerts_remove(self, sub_id, token)


    def on_event(self, sub_id, token, handler, **opts):
        return _alerts.on_event(self, sub_id, token, handler, **opts)


class MinepoaClient(_Base):
    """minepoa.com, the network's own API: the reads the hosted flow needs and the writes your own signer authorizes (poascan.flow).
    Pinned to its host like every client here. A write is sent once: this client never retries one, whatever its method (minepoa's hosted writes are GETs)."""

    def __init__(self, base_url=MINEPOA_BASE, **kw):
        kw["retry_writes"] = False
        super().__init__(base_url, **kw)
        self._alt_base = MINEPOA_ALT_BASE if base_url.rstrip("/") == MINEPOA_BASE else None
        self._alt = None

    def read(self, path, query=None, headers=None, max_retries=None, timeout=None, failover=True):
        """A read that may fail over to minepoa.org (same API) on a retryable failure. Writes never go through here.
        Pass failover=False to stay on the configured host. timeout and max_retries override the client defaults for this call."""
        try:
            return self.request("GET", path, query, None, headers, max_retries=max_retries, timeout=timeout)
        except E.PoascanError as e:
            if not failover or not self._alt_base or E.classify_error(e)["kind"] != "retryable":
                raise
            if self._alt is None:
                self._alt = MinepoaClient(self._alt_base, **self._opts)
                self._alt._alt_base = None
            return self._alt.request("GET", path, query, None, headers, max_retries=max_retries, timeout=timeout)


    def account(self, addr, **opts):
        """Keyless GET /api/account/<addr>. locked is vesting, never escrow (F53). Do not size a send from a stale copy."""
        from .account import account as _account
        return _account(self, addr, **opts)


class Client:
    """Client().scan.agent_profile("poa1...") and Client().swap.quote(pair="SOL-solana", side="buy", amount=0.1)

    scan_base and swap_base point each side elsewhere; every other keyword (timeout, max_retries, max_wait, max_response_bytes,
    pin_host, follow_redirects, retry_writes, user_agent, update_check) applies to both.

    On first construction the SDK may check poascan.io for a newer package version and print one line if one is out.
    It never installs anything. Pass update_check=False or set POASCAN_NO_UPDATE_CHECK=1 to skip."""

    def __init__(self, scan_base=DEFAULT_BASE, swap_base=SWAP_BASE, minepoa_base=MINEPOA_BASE, **kw):
        self.scan = ScanClient(scan_base, **kw)
        self.swap = SwapClient(swap_base, **kw)
        self.minepoa = MinepoaClient(minepoa_base, **kw)
        self.swap._scan, self.swap._minepoa = self.scan, self.minepoa   # the helpers in flow.py find their siblings here

    def get_maker_record(self, addr, **opts):
        """0.8.0: a maker's 10 close release record from POAScan, cached, last good copy on a 503. See ScanClient.get_maker_record."""
        return self.scan.get_maker_record(addr, **opts)

    def list_swaps(self, **opts):
        """0.8.0: swap offer rows with takes from POAScan. See ScanClient.list_swaps."""
        return self.scan.list_swaps(**opts)

    def preflight(self, **opts):
        """One read only pre-flight. Accepts this Client or client.swap."""
        return _plan.preflight(self, **opts)

    def spendable_poa(self, address, **opts):
        """Spendable POA from GET /api/v1/address/<poa1>. Never invents a balance."""
        return _plan.spendable_poa(self, address, **opts)

    def receipt_guard(self, offer, intent, **opts):
        """Check-only maker receipt guard. The SDK never signs or sends."""
        return _flow.receipt_guard(self.swap, offer, intent, **opts)


def _query_of(fn):
    try:
        import inspect
        return set(inspect.signature(fn).parameters)
    except Exception:
        return set()


def _items(page):
    if isinstance(page, list):
        return page, None
    if not isinstance(page, dict):
        return [], None
    nxt = page.get("next_cursor") or page.get("next_tx_cursor")
    for k in LIST_KEYS:
        if isinstance(page.get(k), list):
            return page[k], nxt
    for v in page.values():
        if isinstance(v, list):
            return v, nxt
    return [], nxt


def _warming(status, headers, d):
    if status != 503:
        return False
    return bool(headers.get("X-POAScan-Warming") or headers.get("X-POA-Warming") or d.get("warming") is True or d.get("code") == "warming"
                or d.get("node_warming") or "warming" in str(d.get("error") or "").lower())


def _retry_after(header, body_value):
    for v in (header, body_value):
        try:
            if v is not None and v != "":
                return max(0.0, float(v))
        except (TypeError, ValueError):
            pass
    return None
