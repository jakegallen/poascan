"""API v2 header and pagination helpers (WS12 part 2, spec emblem-build-proposal.md section 12).

Pure and keyless. These build the pieces WS12 part 1 pinned as gaps: a bounded list limit (default 20, max 100),
the keyset X-Next-Cursor response header, the IETF RateLimit-Limit / RateLimit-Remaining / RateLimit-Reset family
and strong ETag / 304 for cacheable list reads. Nothing here reads the network, the DB or the environment per call,
holds state, or touches a client address; ratelimit_headers takes already-derived bucket numbers so the caller owns
the limiter key and this module never sees it.

Gated by POASCAN_API_V2_HEADERS (default off). This slice only defines the helpers; wiring them into server.py list
routes is a later slice, so the public surface is byte-identical whether the flag is on or off until then."""
import hashlib
import math
import os

ENABLED = os.environ.get("POASCAN_API_V2_HEADERS", "") in ("1", "true")

DEFAULT_LIMIT = 20
MAX_LIMIT = 100


def clamp_limit(raw, default=DEFAULT_LIMIT, maximum=MAX_LIMIT):
    """Parse a list limit query value and clamp it to [1, maximum]. None, blank or non-integer yields the default."""
    if raw is None:
        return default
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if n < 1:
        return default
    return n if n <= maximum else maximum


def next_cursor_header(next_cursor):
    """The X-Next-Cursor header, present only when there is a next page. Empty dict when the page is the last one."""
    if next_cursor is None or next_cursor == "":
        return {}
    return {"X-Next-Cursor": str(next_cursor)}


def ratelimit_headers(remaining, limit, rate_per_s):
    """The IETF RateLimit-* header family from the caller's own bucket numbers (keyless).

    RateLimit-Limit is the burst quota, RateLimit-Remaining is the tokens left (never below 0 or above the limit),
    RateLimit-Reset is whole seconds until the bucket refills to full (0 when already full, or when the rate is 0)."""
    try:
        limit = int(limit)
        remaining = int(remaining)
    except (TypeError, ValueError):
        return {}
    remaining = max(0, min(remaining, limit))
    deficit = limit - remaining
    if deficit <= 0 or not rate_per_s or rate_per_s <= 0:
        reset = 0
    else:
        reset = int(math.ceil(deficit / float(rate_per_s)))
    return {
        "RateLimit-Limit": str(limit),
        "RateLimit-Remaining": str(remaining),
        "RateLimit-Reset": str(reset),
    }


def etag_for(body):
    """A strong, quoted ETag for a response body (str or bytes). Deterministic: the same bytes give the same tag."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    elif not isinstance(body, (bytes, bytearray)):
        body = str(body).encode("utf-8")
    return '"' + hashlib.sha1(bytes(body)).hexdigest()[:32] + '"'


def _parse_inm(header):
    """Split an If-None-Match header into bare tag values, dropping any weak W/ prefix and surrounding quotes."""
    out = []
    for part in str(header or "").split(","):
        t = part.strip()
        if not t:
            continue
        if t == "*":
            out.append("*")
            continue
        if t.startswith("W/"):
            t = t[2:].strip()
        out.append(t.strip('"'))
    return out


def if_none_match(inm_header, etag):
    """True when a cacheable GET may answer 304 for this ETag given the request's If-None-Match header.

    A literal * matches any current representation; otherwise compare bare tag values (weak comparison, which is the
    correct match for 304 on a GET)."""
    if not etag:
        return False
    tags = _parse_inm(inm_header)
    if not tags:
        return False
    if "*" in tags:
        return True
    return etag.strip('"') in tags


def list_headers(remaining=None, limit=None, rate_per_s=None, next_cursor=None):
    """Convenience merge of the list-read headers: X-Next-Cursor (when present) plus the RateLimit-* family (when
    bucket numbers are supplied). Pure; the caller still decides ETag/304 per body."""
    h = {}
    h.update(next_cursor_header(next_cursor))
    if remaining is not None and limit is not None:
        h.update(ratelimit_headers(remaining, limit, rate_per_s))
    return h
