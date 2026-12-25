"""Typed errors. Every API error body is {"error": "<message>", "code": "<word>"}, plus retry_after_s on 429 and 503.

The server's message is untrusted text: clean_text() strips links before it reaches str(error) and error.message.
error.body is the raw parsed answer, also untrusted; never render it as HTML or follow anything in it."""
import json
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


class Conflict(PoascanError):
    """409: a duplicate or a write already in flight. Never retried: read the offer first."""


class SlotLatched(PoascanError):
    """A "slot latched" or duplicate-slot answer. Hard stop: never resend into a used slot."""


class ReauthRequired(Unauthorized):
    """A credential was refused (401). Stop writes, get a fresh credential from the owner, then start again."""


class OutcomeUnknown(PoascanError):
    """A write may or may not have landed. Read state; at most one retry, with the SAME Idempotency-Key."""


class WaitTimeout(PoascanError):
    """A wait ran out before the thing it waited for happened. Nothing was written because of it."""


class FlowStopped(PoascanError):
    """A helper refused to go on (a safety check failed, a step would repeat, a check-only helper was asked to send). Nothing was sent."""


class SwapValidationError(PoascanError, ValueError):
    """A swap ask, TTL or offer the builders refuse to sign. Also a ValueError so existing catch blocks that expect a ValueError
    from the builders still catch it. code is "swap_validation"; issues is the list of {"code", "msg"} problems."""

    def __init__(self, message, issues=None):
        super().__init__(message, code="swap_validation")
        self.issues = issues or []


class SwapV2UnsupportedError(PoascanError):
    """A swap v2 (attested release) flow this SDK version does not build. code is "swap_v2_unsupported".
    Take a v2 offer through the node intent path (POST /api/swap-v2-intent); this SDK version does not build the v2 fill yet."""

    def __init__(self, message="swap v2 take goes through the node intent path (POST /api/swap-v2-intent); this SDK version does not build the v2 fill yet", reason=None):
        super().__init__(message, code="swap_v2_unsupported")
        if reason:
            self.reason = reason


def is_swap_v2_unsupported(e):
    """True for a SwapV2UnsupportedError or any error whose code is "swap_v2_unsupported"."""
    return isinstance(e, SwapV2UnsupportedError) or getattr(e, "code", None) == "swap_v2_unsupported"


class SdkUpgradeRequired(PoascanError):
    """HTTP 426: the server refuses this SDK version because it is below sdk_min_supported. Never retried. Read `latest`,
    `min_supported` and `upgrade` (the npm and pip commands) and install the update. Extends PoascanError so existing
    catch blocks still catch it."""

    def __init__(self, message, status=426, code=None, retry_after=None, body=None, warming=False):
        super().__init__(message, status=status, code=code, retry_after=retry_after, body=body, warming=warming)
        b = body if isinstance(body, dict) else {}
        self.latest = b.get("latest") if isinstance(b.get("latest"), str) else None
        self.min_supported = b.get("min_supported") if isinstance(b.get("min_supported"), str) else None
        self.upgrade = b.get("upgrade") if isinstance(b.get("upgrade"), dict) else None


BY_STATUS = {400: BadRequest, 401: Unauthorized, 403: Forbidden, 404: NotFound, 409: Conflict, 413: BadRequest, 414: BadRequest, 426: SdkUpgradeRequired, 429: RateLimited, 503: Unavailable}

_LATCH = re.compile(r"slot[\s_-]*latched|latched[\s_-]*slot|nonce[_ -]?slot[_ -]?used|duplicate[\s_-]*slot", re.I)


def is_latched(x):
    """True when an error body or message says a slot is latched or a duplicate slot."""
    if isinstance(x, str):
        t = x
    elif isinstance(x, dict):
        t = f"{x.get('error', '')} {x.get('code', '')} {x.get('message', '')}"
    else:
        return False
    return bool(_LATCH.search(t))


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


def _num(v, lo=0, hi=86400 * 7):
    if isinstance(v, str) and v.strip() != "":
        try:
            v = float(v)
        except ValueError:
            return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")) or v < lo:
        return None
    return min(v, hi)


def parse_warming(x):
    """Defensive reader for a warm-up answer (a 503 body as a dict, a JSON string or text, or an error). Never raises.
    Returns {"warming", "phase", "ready_eta_seconds", "retry_after_seconds", "started_at", "code"}. Numbers may be strings; negatives and
    non-finite values are dropped; a huge value is capped at 7 days."""
    out = {"warming": False, "phase": None, "ready_eta_seconds": None, "retry_after_seconds": None, "started_at": None, "code": None}
    try:
        b = x.body if isinstance(x, PoascanError) else x
        if isinstance(b, (bytes, bytearray)):
            b = bytes(b).decode("utf-8", "replace")
        if isinstance(b, str):
            try:
                b = json.loads(b)
            except ValueError:
                b = {"error": b}
        if not isinstance(b, dict):
            return dict(out, warming=True) if isinstance(x, PoascanError) and x.warming else out
        w = _warm_of(b) or b
        text = f"{b.get('error') or ''} {b.get('code') or ''} {b.get('phase') or ''} {w.get('phase') or ''}"
        meta = b.get("meta") if isinstance(b.get("meta"), dict) else {}
        flagged = (isinstance(x, PoascanError) and bool(x.warming)) or b.get("warming") is True or bool(b.get("node_warming")) or bool(meta.get("node_warming")) \
            or (isinstance(b.get("node"), dict) and b["node"].get("warming") is True) or bool(re.search(r"loading_ledger|warming|epoch_closing|replaying|syncing", text, re.I))
        out["warming"] = bool(flagged)
        ph = w.get("phase", b.get("phase"))
        out["phase"] = clean_text(ph, 60) if isinstance(ph, str) else None
        if isinstance(b.get("code"), str):
            out["code"] = clean_text(b["code"], 60)
        elif isinstance(b.get("error"), str) and re.fullmatch(r"[a-z_]{3,40}", b["error"]):
            out["code"] = b["error"]
        out["ready_eta_seconds"] = _num(w.get("ready_eta_seconds", b.get("ready_eta_seconds")))
        ra = w.get("retry_after_seconds", b.get("retry_after_seconds", w.get("retry_after_s", b.get("retry_after_s"))))
        if ra is None and isinstance(x, PoascanError):
            ra = x.retry_after
        out["retry_after_seconds"] = _num(ra)
        st = w.get("started_at", b.get("started_at"))
        out["started_at"] = clean_text(st, 40) if isinstance(st, str) else _num(st, 0, 1e12)
    except Exception:  # never raises
        pass
    return out


_NETWORK = re.compile(r"timeout|timed out|network|connection|ECONN|EAI_AGAIN", re.I)


def classify_error(e, write=False):
    """Sort an error into what to do next. Returns {"kind", "retry", "retry_after_s", "reason"}; kind is one of:
    "retryable" (503 warming, loading_ledger, epoch_closing, 429, a read timeout: wait retry_after_s, try again; nothing was accepted),
    "reauth" (401: stop, get a fresh credential), "latched" (slot latched: hard stop, never resend), "conflict" (409: read the offer),
    "unknown" (a write that may have landed: timeout, 5xx other than 503, 524, 408: read state first (a grade or answer: submission_landed), resend only if it did not land, at most once, with the SAME key),
    "hard" (any other 4xx or a local error: fix the request). write=True makes a timeout "unknown" instead of "retryable"."""
    def out(kind, reason, **extra):
        return dict({"kind": kind, "retry": kind == "retryable", "retry_after_s": None, "reason": reason}, **extra)
    body = e.body if isinstance(e, PoascanError) else None
    status = getattr(e, "status", None)
    if isinstance(e, SlotLatched) or is_latched(body) or is_latched(str(e)):
        return out("latched", "slot latched: stop, never resend into a used slot")
    if isinstance(e, Unauthorized) or status == 401:
        return out("reauth", "the credential was refused: stop writes and get a fresh one from the owner")
    w = parse_warming(e)
    if status == 503 or w["warming"]:
        ra = w["retry_after_seconds"] if w["retry_after_seconds"] is not None else (w["ready_eta_seconds"] if w["ready_eta_seconds"] is not None else _num(getattr(e, "retry_after", None)))
        return out("retryable", "minepoa is warming" + (f" ({w['phase']})" if w["phase"] else "") if w["warming"] else "service unavailable", retry_after_s=ra, warming=w)
    if status == 429:
        return out("retryable", "rate limited or queue full: not accepted", retry_after_s=_num(getattr(e, "retry_after", None)))
    if status == 408:
        return out("unknown", "job expired or timed out: the result is unknown, read state, do not resubmit")
    if status == 409:
        return out("conflict", "duplicate or in flight: do not retry, read the offer")
    net = status is None and (isinstance(e, (PoascanError, TimeoutError, ConnectionError, OSError)) or bool(_NETWORK.search(str(e))))
    if net:
        return out("unknown", "network error or timeout on a write: it may have landed") if write else out("retryable", "network error or timeout")
    if isinstance(status, int) and status >= 500:
        return out("unknown", f"HTTP {status} on a write: it may have landed") if write else out("retryable", f"HTTP {status}")
    return out("hard", clean_text(str(e) or "request refused", 120))


def _fnum(v):
    if isinstance(v, str) and v.strip() != "":
        try:
            v = float(v)
        except ValueError:
            return None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None


def normalize_fee(reply):
    """One fee object from a reply that may carry two (a top-level fee and fill.fee) or flat fee_bp, fee_pct, fee_poa fields.
    Returns {"bp", "pct", "poa", "usd", "paid_by", "basis", "sources", "mismatch"}; unknown parts are None; mismatch lists fields where two sources disagree."""
    r = reply if isinstance(reply, dict) else {}
    cands = []

    def add(src, f):
        if isinstance(f, dict):
            cands.append((src, f))
    add("fee", r.get("fee"))
    add("fill.fee", (r.get("fill") or {}).get("fee") if isinstance(r.get("fill"), dict) else None)
    add("summary.fee", (r.get("summary") or {}).get("fee") if isinstance(r.get("summary"), dict) else None)
    add("quote.fee", (r.get("quote") or {}).get("fee") if isinstance(r.get("quote"), dict) else None)
    if any(r.get(k) is not None for k in ("fee_bp", "fee_poa", "fee_pct")):
        add("flat", {"bp": r.get("fee_bp"), "pct": r.get("fee_pct"), "poa": r.get("fee_poa")})
    if isinstance(r.get("fee"), (int, float)) and not isinstance(r.get("fee"), bool):
        add("fee", {"poa": r["fee"]})
    out = {"bp": None, "pct": None, "poa": None, "usd": None, "paid_by": None, "basis": None, "sources": [c[0] for c in cands], "mismatch": []}
    for _, f in cands:
        got = {"bp": _fnum(f.get("bp", f.get("fee_bp"))), "pct": _fnum(f.get("pct", f.get("fee_pct"))), "poa": _fnum(f.get("poa", f.get("fee_poa", f.get("amount")))), "usd": _fnum(f.get("usd"))}
        for k, v in got.items():
            if v is None:
                continue
            if out[k] is None:
                out[k] = v
            elif out[k] != v and k not in out["mismatch"]:
                out["mismatch"].append(k)
        if not out["paid_by"] and isinstance(f.get("paid_by"), str):
            out["paid_by"] = clean_text(f["paid_by"], 20)
        if not out["basis"] and isinstance(f.get("basis"), str):
            out["basis"] = clean_text(f["basis"], 200)
    if out["bp"] is None and out["pct"] is not None:
        out["bp"] = round(out["pct"] * 100)
    if out["pct"] is None and out["bp"] is not None:
        out["pct"] = out["bp"] / 100
    return out
