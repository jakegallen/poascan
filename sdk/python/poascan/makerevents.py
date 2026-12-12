"""Maker fill and expiry events (SDK S6, part 2): read a maker's own listing events, as data. Pure and read-only: nothing here
signs, holds a key, reads or pays. The parser normalizes a body the caller already fetched; the request helper only names the
method, path and query so the caller runs it with their OWN authenticated orders session.

POASwap serves these behind POASWAP_MAKER_EVENTS (off by default: the routes 404 and stay out of openapi.json), so a NotFound
means the feature is off on that host. The maker signs in with the existing orders session (poaswap-orders-auth-v1) and then
polls GET /api/v1/maker/events?since=<cursor> or opens the SSE stream GET /api/v1/maker/events/stream (frames snapshot, event,
ping). This module never opens either; it shapes the request and reads the reply.

    req = maker_events_request(since=0)                 # {"method","path","query"} for the caller's authed transport
    parsed = parse_maker_events(body)                   # {"events":[...], "cursor", "lead_s", "event_types", "raw"}
    [e["event"] for e in parsed["events"]]              # listing_partial, listing_filled, listing_expiring, ...
    since = next_cursor(parsed, since)                  # pass this back next time so each event is read once

Each event carries only the public offer id and terms, never a key or token. Money (the listing poa and want amount) stays a
string; ids, timestamps and the cursor are ints. The server shape is verified against POASwap WS6 (poaswap#207); the parser is
still defensive so a field rename never raises. The orders sign-in envelope (POASwap 12) and the maker management writes (POASwap
4) are the remaining S6 pieces, not in this file."""

#: The maker event names POASwap emits, in the order a listing moves through them.
MAKER_EVENT_TYPES = ("listing_partial", "listing_filled", "listing_expiring", "listing_expired", "relist_ready")
#: The events that mean the listing itself is done (no more fills possible). relist_ready is a draft hint, not a terminal state.
MAKER_EVENT_TERMINAL = ("listing_filled", "listing_expired")
#: The poll path (after the /api/v1 base). Behind POASWAP_MAKER_EVENTS: a NotFound from the host means the feature is off.
MAKER_EVENTS_PATH = "/maker/events"
#: The SSE stream path (frames snapshot, event, ping). Same flag and session as the poll path.
MAKER_EVENTS_STREAM_PATH = "/maker/events/stream"


def _int(v, default=None):
    if isinstance(v, bool) or v is None:
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _str(v):
    """A string field kept as a string (money, addresses, ids), or None. Numbers pass through as their string form, never a float
    cast: a poa or amount the server sent as a number is still exact as text."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, int):
        return str(v)
    return None


def is_maker_event(name):
    """True when name is one of the POASwap maker event types."""
    return name in MAKER_EVENT_TYPES


def is_listing_terminal(name):
    """True when the event means the listing is done (listing_filled or listing_expired). relist_ready is a draft hint, not terminal."""
    return name in MAKER_EVENT_TERMINAL


def maker_events_request(since=0, stream=False):
    """The request for a maker to read their own events: method, path (after the /api/v1 base) and query. Pure: it opens nothing.
    Run it with YOUR authenticated orders session (the SDK holds no key and no session). The route is behind POASWAP_MAKER_EVENTS,
    so a NotFound means the feature is off on that host. stream=True names the SSE path instead (frames snapshot, event, ping)."""
    if stream:
        return {"method": "GET", "path": MAKER_EVENTS_STREAM_PATH, "query": {}}
    return {"method": "GET", "path": MAKER_EVENTS_PATH, "query": {"since": _int(since, 0) or 0}}


def _want(w):
    """The public want terms of a listing: chain, asset, amount (string), to. Defensive: amount is read from amount or want. No key
    or token is ever in here."""
    d = w if isinstance(w, dict) else {}
    return {
        "chain": d.get("chain"),
        "asset": d.get("asset"),
        "amount": _str(d.get("amount") if d.get("amount") is not None else d.get("want")),
        "to": d.get("to") if d.get("to") is not None else d.get("pay_to"),
    }


def parse_maker_event(e):
    """Normalize one event into {id, event, offer, ts, at, listing:{poa, want:{chain,asset,amount,to}, expires_ts}, relist?}.
    Defensive: unknown fields are dropped and a missing field is None, so a field rename never raises. poa and want.amount stay
    strings; id, ts and expires_ts are ints. relist is present only on relist_ready."""
    d = e if isinstance(e, dict) else {}
    lst = d.get("listing") if isinstance(d.get("listing"), dict) else {}
    out = {
        "id": _int(d.get("id")),
        "event": d.get("event"),
        "offer": d.get("offer") if d.get("offer") is not None else d.get("offer_id"),
        "ts": _int(d.get("ts")),
        "at": d.get("at"),
        "listing": {
            "poa": _str(lst.get("poa")),
            "want": _want(lst.get("want")),
            "expires_ts": _int(lst.get("expires_ts")),
        },
    }
    if d.get("event") == "relist_ready" and isinstance(d.get("relist"), dict):
        r = d["relist"]
        out["relist"] = {"poa": _str(r.get("poa")), "want": _want(r.get("want")), "note": r.get("note")}
    return out


def parse_maker_events(body):
    """Normalize a maker events body into {"events": [...], "cursor", "lead_s", "event_types", "raw"}. Reads the same shape from a
    poll reply and from an SSE snapshot or event frame's data (both carry events + cursor); a ping frame (no events) yields an empty
    list and keeps the cursor. Defensive: the event list is read from the first of events, items or data, each event is normalized,
    and a bad body gives an empty, safe result rather than raising."""
    d = body if isinstance(body, dict) else {}
    rows = None
    if isinstance(body, list):
        rows = body
    else:
        for k in ("events", "items", "data"):
            if isinstance(d.get(k), list):
                rows = d[k]
                break
    events = [parse_maker_event(r) for r in (rows or []) if isinstance(r, dict)]
    cursor = _int(d.get("cursor"))
    if cursor is None:
        ids = [e["id"] for e in events if e["id"] is not None]
        cursor = max(ids) if ids else 0
    types = d.get("event_types")
    types = [t for t in types if isinstance(t, str)] if isinstance(types, list) else list(MAKER_EVENT_TYPES)
    return {"events": events, "cursor": cursor, "lead_s": _int(d.get("lead_s")), "event_types": types, "raw": d}


def next_cursor(parsed, fallback=0):
    """The cursor to pass back as since on the next read, so each event is read exactly once. Falls back to the given value (the
    last since) when a body carried no cursor and no events."""
    if isinstance(parsed, dict):
        c = _int(parsed.get("cursor"))
        if c is not None:
            return c
    return _int(fallback, 0) or 0
