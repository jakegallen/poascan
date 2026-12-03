"""Typed errors. Every API error body is {"error": "<message>", "code": "<word>"}, plus retry_after_s on 429 and 503.

The server's message is untrusted text: clean_text() strips links before it reaches str(error) and error.message.
error.body is the raw parsed answer, also untrusted; never render it as HTML or follow anything in it."""
import re

_URL_RES = [
    (re.compile(r"\[([^\]\n]{0,200})\]\((?:[^)\s]|\s)*\)"), r"\1"),                                    # [text](link) keeps the text
    (re.compile(r"\b[a-z][a-z0-9+.-]{1,15}://[^\s<>\"')\]]*", re.I), "[link removed]"),                # scheme://anything
    (re.compile(r"\b(?:mailto|javascript|data|file|tel|vbscript):[^\s<>\"']*", re.I), "[link removed]"),
    (re.compile(r"(?:^|(?<=[\s(]))//[a-z0-9][^\s<>\"')\]]*", re.I), "[link removed]"),                 # //host/path
    (re.compile(r"\bwww\.[^\s<>\"')\]]*", re.I), "[link removed]"),
    (re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,24}(?::\d+)?/[^\s<>\"')\]]*", re.I), "[link removed]"),   # host.tld/path
    (re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|xyz|ai|app|dev|co|me|info|link|click|top|site|online|cc|ly|gg|sh|to|tk|ru|cn|biz|club|live|pro|cloud|store|shop|wtf|fun|cfd|vip)\b(?::\d+)?", re.I), "[link removed]"),
]
_CTRL = re.compile("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")


def clean_text(s, max_len=300):
    """Remove links and URLs, control characters and runs of space; cut to max_len characters."""
    t = _CTRL.sub(" ", "" if s is None else str(s))
    for rx, sub in _URL_RES:
        t = rx.sub(sub, t)
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= max_len else t[: max_len - 1] + "…"


class PoascanError(Exception):
    """Any non 2xx answer, or a network failure after the retries (status None). The message has its links removed."""

    def __init__(self, message, status=None, code=None, retry_after=None, body=None, warming=False):
        message = clean_text(message)
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.body = body
        self.warming = warming

    def __repr__(self):
        return f"{type(self).__name__}(status={self.status!r}, code={self.code!r}, message={self.message!r})"


class BadRequest(PoascanError):
    """400, 413 or 414: fix the request."""


class Forbidden(PoascanError):
    """403: for webhooks, a wrong or missing secret."""


class Unauthorized(PoascanError):
    """401: a missing or refused token. Not retried."""


class NotFound(PoascanError):
    """404: unknown route or subject."""


class RateLimited(PoascanError):
    """429: wait retry_after seconds."""


class Unavailable(PoascanError):
    """503: busy or warming; wait retry_after seconds."""


class HostNotAllowed(PoascanError):
    """The request would have gone to a host other than the client's configured base URL. Nothing was sent."""


class ResponseTooLarge(PoascanError):
    """The answer was bigger than max_response_bytes. The rest was not read."""


class RetryAfterTooLong(PoascanError):
    """The server asked to wait longer than max_wait. Nothing was waited for; retry_after says how long it asked."""


class RedirectRefused(PoascanError):
    """The server answered with a redirect and redirects are refused (the default)."""


BY_STATUS = {400: BadRequest, 401: Unauthorized, 403: Forbidden, 404: NotFound, 413: BadRequest, 414: BadRequest, 429: RateLimited, 503: Unavailable}


# found:false and warming helpers

def is_missing(x):
    """True for a result or error that means "no such thing": an answer with found false, a 404, or an error whose body says found false."""
    if isinstance(x, NotFound):
        return True
    b = x.body if isinstance(x, PoascanError) else x
    return isinstance(b, dict) and b.get("found") is False


def _warm_of(o):
    if not isinstance(o, dict):
        return None
    meta = o.get("meta") if isinstance(o.get("meta"), dict) else {}
    n = meta.get("node_warming") or o.get("node_warming")
    if not n and isinstance(o.get("node"), dict) and o["node"].get("warming") is True:
        n = o["node"]
    if not n and o.get("warming") is True:
        n = o
    return n if isinstance(n, dict) else ({} if n else None)


def is_warming(x):
    """True while minepoa.com is warming up after a restart: a 503 warming error, or an answer whose meta.node_warming is set
    (POAScan is serving its archive). Wait for it; do not retry in a loop."""
    if isinstance(x, PoascanError):
        return bool(x.warming) or _warm_of(x.body) is not None
    return _warm_of(x) is not None


def warming_info(x):
    """{"phase", "ready_eta_seconds", "ready_at"} (each None when unknown) for a warming error or answer, else None."""
    if not is_warming(x):
        return None
    src = x.body if isinstance(x, PoascanError) else x
    w = _warm_of(src) or (src if isinstance(src, dict) else {})

    def pick(v):
        if isinstance(v, str):
            return clean_text(v, 60)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    return {"phase": pick(w.get("phase")), "ready_eta_seconds": pick(w.get("ready_eta_seconds")), "ready_at": pick(w.get("ready_at"))}


def or_none(fn, *args, **kwargs):
    """Call fn(*args, **kwargs); None when the thing is missing (is_missing), every other error is raised.
    or_none(client.scan.tx, "abc...")"""
    try:
        r = fn(*args, **kwargs)
    except PoascanError as e:
        if is_missing(e):
            return None
        raise
    return None if is_missing(r) else r
