"""One client for POAScan and POASwap: Client().scan and Client().swap. Stdlib only.

Retries honor Retry-After; errors are typed; lists page with paginate(). Read only: the SDK never signs,
never holds keys and never sends payment. Secrets and tokens travel in headers, never in a URL."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors as E
from . import _scan, _swap

DEFAULT_BASE = "https://poascan.io"
SWAP_BASE = "https://poaswap.io/api/v1"
NO_QUERY = {"token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization"}
VERSION = "0.1.0"
LIST_KEYS = ("rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records")


class _Base:
    """Shared transport. max_retries: tries after the first on 429, 503 and network errors. Waits Retry-After (capped by max_wait),
    else 1, 2, 4 seconds. POST is retried only on 429 and 503, which mean nothing was done."""

    def __init__(self, base_url=DEFAULT_BASE, timeout=30, max_retries=3, max_wait=60, user_agent=None, sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.user_agent = user_agent or f"poascan-python/{VERSION}"
        self._sleep = sleep

    # transport
    def request(self, method, path, query=None, body=None, headers=None):
        q = {k: v for k, v in (query or {}).items() if v is not None}
        bad = sorted(k for k in q if str(k).lower() in NO_QUERY)
        if bad:
            raise ValueError(f"{', '.join(bad)} never goes in a URL; pass secret= or token= so it travels in a header")
        url = self.base_url + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        hd = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if body is not None or method == "POST":
            hd["Content-Type"] = "application/json"
        hd.update({k: v for k, v in (headers or {}).items() if v is not None})
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, method=method, headers=hd)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    ctype = r.headers.get("Content-Type", "")
                    return json.loads(raw) if "json" in ctype and raw else raw.decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                raw = e.read()
                try:
                    d = json.loads(raw)
                except Exception:
                    d = {"error": raw.decode("utf-8", "replace")[:300]}
                if not isinstance(d, dict):
                    d = {"error": str(d)}
                ra = _retry_after(e.headers.get("Retry-After"), d.get("retry_after_s"))
                if e.code in (429, 503) and attempt < self.max_retries:
                    attempt += 1
                    self._sleep(min(self.max_wait, ra if ra is not None else 2 ** (attempt - 1)))
                    continue
                cls = E.BY_STATUS.get(e.code, E.PoascanError)
                raise cls(d.get("error") or f"HTTP {e.code}", e.code, d.get("code"), ra, d) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if method in ("GET", "HEAD", "DELETE") and attempt < self.max_retries:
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


class SwapClient(_Base, _swap.SwapOps):
    """POASwap: the swap book, quotes and the dry run compose, from POASwap's public spec. SwapClient().quote(pair="SOL-solana", side="buy", amount=0.1)

    Reads plus compose and the Relay quote only. It never signs, posts offers or sends payment. A webhook or alert
    token goes in X-POASwap-Token (when the route names it) or Authorization: Bearer, never the URL."""
    OPS, STABILITY, SPEC_VERSION = _swap.OPS, _swap.STABILITY, _swap.SPEC_VERSION

    def __init__(self, base_url=SWAP_BASE, **kw):
        super().__init__(base_url, **kw)

    def _auth(self, op_id, headers):
        tok = headers.get("Authorization")
        if tok and not str(tok).startswith("Bearer "):
            headers["Authorization"] = "Bearer " + str(tok)
        return headers


class Client:
    """Client().scan.agent_profile("poa1...") and Client().swap.quote(pair="SOL-solana", side="buy", amount=0.1)

    scan_base and swap_base point each side elsewhere; every other keyword (timeout, max_retries, max_wait,
    user_agent) applies to both."""

    def __init__(self, scan_base=DEFAULT_BASE, swap_base=SWAP_BASE, **kw):
        self.scan = ScanClient(scan_base, **kw)
        self.swap = SwapClient(swap_base, **kw)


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


def _retry_after(header, body_value):
    for v in (header, body_value):
        try:
            if v is not None and v != "":
                return max(0.0, float(v))
        except (TypeError, ValueError):
            pass
    return None
