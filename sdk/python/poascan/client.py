"""POAScan API client: stdlib only. Retries honor Retry-After; errors are typed; lists page with paginate()."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors as E
from ._generated import OPS, GeneratedOps

DEFAULT_BASE = "https://poascan.io"
VERSION = "0.1.0"
LIST_KEYS = ("rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records")


class Client(GeneratedOps):
    """Client(base_url="https://poascan.io").agent_profile("poa1...")

    max_retries: tries after the first on 429, 503 and network errors. Waits Retry-After (capped by max_wait),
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
        method, path = OPS[op_id]
        for k, v in path_params.items():
            if v is None or v == "":
                raise ValueError(f"{k} is required")
            path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=""))
        q = dict(query)
        q.update(extra or {})
        return self.request(method, path, q, body, headers)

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
