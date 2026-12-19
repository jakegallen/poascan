"""POASwap market mirror (proposal workstream 10, POASCAN_POASWAP_MARKET, off by default): pure assembly of POASwap's
read-only market numbers for POAScan's /swaps page, so an Agent sees the same floor-first cost, recent trades, FX and
price on both sites. Read-only, no trade buttons, no reshaping of POASwap's money fields.

This module is the pure half: given already-fetched POASwap bodies and the time each was fetched, it assembles the one
combined object a later route (/api/v1/swaps/market) and MCP tool (get_swap_market) will serve. It reads nothing itself:
no network, no database, no clock except the now passed in (defaulting to time.time). Because nothing here is wired into
a route, the MCP tool list or the OpenAPI paths yet, the pinned counts (146 OpenAPI paths, 63 MCP tools) are unchanged
whether POASCAN_POASWAP_MARKET is off or on. The shared reader thread, the route, the MCP tool and the deploy fixtures
against the live bodies land in a follow-up on this branch, once this core is reviewed.

Money safety: every money field POASwap sends (fx rate string, trade poa 6-decimal strings and want_lamports ints, ask
px / cost_sol / cost_lamports / fee_lamports / cost_usd strings, price fields) passes through exactly as sent. This
module never parses a money field into a binary float, never recomputes one and never adds a second fee: it only slices
the book to its cheapest BOOK_TOP_N asks, computes integer ages, and marks staleness. A deploy test greps this file to
keep it free of float coercion.

Freshness: each part carries the age of our copy. A part older than STALE_S is marked stale (still shown, but the site
can warn); a part older than NULL_S, or one never fetched, is null (dropped, never shown as current). The caller keeps the
last good copy until the NULL_S cutoff, so a brief POASwap outage does not blank the page."""
import time

SOURCE = "poaswap.io"
STALE_S = 300          # a part older than this is stale: still returned, flagged so the page can warn
NULL_S = 1800          # a part older than this (or never fetched) is null: dropped, never shown as current
BOOK_TOP_N = 20        # cheapest asks carried from the book (floor-first as POASwap sent them)

# The four POASwap routes this mirror follows, as (copy_key, output_key). The copy_key is how a caller hands us its
# cached (body, fetched_at) copy; the output_key is the field name in the combined object. 'book' becomes 'book_top'
# because only the cheapest BOOK_TOP_N asks are carried, not the whole book.
PARTS = (("fx", "fx"), ("trades", "recent_trades"), ("book", "book_top"), ("price", "price"))


def _age_s(fetched_at, now):
    """Integer age in seconds of a copy fetched at fetched_at (a unix time), or None when it was never fetched or the
    stamp is not a finite number. A future stamp (clock skew) clamps to 0 rather than reading negative."""
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return None
    try:
        age = int(now - fetched_at)
    except (TypeError, ValueError, OverflowError):
        return None
    return age if age > 0 else 0


def _canon_pair(key):
    """Normalize a pair key so 'SOL|solana' and 'SOL-solana' compare equal; non-strings pass through unchanged."""
    return key.replace("-", "|") if isinstance(key, str) else key


def book_top(body, n=BOOK_TOP_N, pair="SOL|solana"):
    """The cheapest n asks for one pair from a POASwap book body, passed through exactly as sent (no money field
    touched), or None.

    Live POASwap /api/v1/book nests asks under pairs[]: a top-level {v, synced_at, ..., pairs:[{key, asks:[...]}, ...]}
    where each pair's asks are floor-first (cheapest px first). We pick the pair whose key matches pair (either
    separator, 'SOL|solana' or 'SOL-solana') and carry its asks[:n] as a new list so the caller cannot mutate POASwap's
    copy, each ask dict the same object POASwap sent. Asks are never merged across pairs: px is in each pair's own asset,
    so mixing SOL, ETH and USDC prices would be meaningless.

    For backward compatibility a legacy body with a top-level asks list (and no pairs key) keeps the old behavior. A body
    that is not a dict, whose pairs is not a list, whose matching pair is absent, or whose asks is not a list reads None
    (the part is then absent, never a guessed empty book). A matched pair with an empty asks list carries [] (an empty
    book is a real answer, not absence)."""
    if not isinstance(body, dict):
        return None
    pairs = body.get("pairs")
    if isinstance(pairs, list):
        want = _canon_pair(pair)
        match = None
        for p in pairs:
            if isinstance(p, dict) and _canon_pair(p.get("key")) == want:
                match = p
                break
        if match is None:
            return None
        asks = match.get("asks")
    elif "pairs" in body:
        return None   # pairs present but not a list: no usable book
    else:
        asks = body.get("asks")   # legacy top-level asks shape
    if not isinstance(asks, list):
        return None
    return list(asks[:n]) if n >= 0 else []


def _value(output_key, body):
    """The carried value for a part from its POASwap body: the book is sliced to its cheapest asks (book_top), every
    other part is the body passed through as sent. Returns None when there is nothing usable to carry."""
    if output_key == "book_top":
        return book_top(body)
    return body if isinstance(body, (dict, list)) else None


def _book_version(body):
    """POASwap's own book version for change detection, passed through, or None when the book is absent or unversioned.
    Used so the caller can skip re-rendering an unchanged book; it is never computed here.

    Live /api/v1/book names the version `v` at the top level; older bodies used `book_version`. Prefer `v` when that key
    is present (even when its value is 0 or a string), else `book_version`, else None."""
    if not isinstance(body, dict):
        return None
    if "v" in body:
        return body["v"]
    if "book_version" in body:
        return body["book_version"]
    return None


def market(copies, now=None):
    """Assemble the one combined market object POAScan serves read-only, from a map of POASwap copies. copies maps a
    part copy_key ('fx', 'trades', 'book', 'price') to either (body, fetched_at) or None when that part was never
    fetched; a missing key reads the same as None. now defaults to time.time().

    Shape:
      source        'poaswap.io'
      fx / recent_trades / book_top / price
                    each part's value as POASwap sent it (book_top is the cheapest BOOK_TOP_N asks), or null when the
                    part is absent or older than NULL_S. Money fields are never reshaped.
      age_s         {part: seconds since our copy was fetched, or null}
      stale         {part: true when that part is present and older than STALE_S, else false}
      book_version  POASwap's book_version passed through (change detection), or null
      as_of         ISO-8601 Z of the oldest present part's fetch time (the conservative 'current as of'), or null when
                    no part is present

    Pure: no network, no database, no reshaping. A part that is null is never counted stale (absence is not staleness).
    When every part is null the object still answers, with null parts and a null as_of, so the route never 500s on a
    cold or fully stale cache."""
    now = time.time() if now is None else now
    copies = copies if isinstance(copies, dict) else {}
    out = dict(source=SOURCE)
    age_s = {}
    stale = {}
    present_fetched = []   # fetch times of parts actually carried, for as_of
    book_body = None
    for copy_key, output_key in PARTS:
        c = copies.get(copy_key)
        body, fetched_at = (c if isinstance(c, (list, tuple)) and len(c) == 2 else (None, None))
        age = _age_s(fetched_at, now)
        # Null a part that was never fetched (age None) or is older than the hard cutoff; otherwise carry it.
        carried = None if age is None or age > NULL_S else _value(output_key, body)
        if copy_key == "book" and carried is not None:
            book_body = body
        out[output_key] = carried
        age_s[output_key] = age if carried is not None else None
        stale[output_key] = bool(carried is not None and age is not None and age > STALE_S)
        if carried is not None and isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool):
            present_fetched.append(fetched_at)
    out["age_s"] = age_s
    out["stale"] = stale
    out["book_version"] = _book_version(book_body)
    oldest = min(present_fetched) if present_fetched else None
    out["as_of"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(oldest))) if oldest is not None else None
    return out


def any_stale(mkt):
    """True when any present part of an assembled market object is stale (older than STALE_S). Convenience for a caller
    that wants one banner flag; the per-part detail stays in mkt['stale']."""
    s = mkt.get("stale") if isinstance(mkt, dict) else None
    return bool(s) and any(bool(v) for v in s.values())
