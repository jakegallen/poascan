"""Maker ladder (SDK S6, part 1): split one sell into stepped offers, as data. Pure: no reads, no writes, nothing here signs,
holds a key or pays. Your own Agent runs the wallet steps per rung.

POASwap serves a server ladder at GET /ladder (SwapClient().ladder(...)). ladder_plan is its client-side twin: it turns one
total into N maker_offer_plan rungs across a price band, so you can preview, edit or post rungs one at a time without a read.

    plan = ladder_plan("SOL-solana", "1000000", steps=4, low_price_per_1m="1.80", high_price_per_1m="2.40",
                       verified_address="5xMy...SolAddr")
    plan["ok"]                       # False with reasons when a size, price band or step count is bad
    [r["poa"] for r in plan["rungs"]]  # six-decimal POA strings that sum to the total exactly
    parse_ladder(c.swap.ladder(pair="SOL-solana", poa=1000000, steps=4))  # normalize a server /ladder body

Money stays whole-POA strings split on integer micros, never a float, so the rungs always add back to the total. Prices are
Decimal per 1,000,000 POA. UNVERIFIED: the server /ladder body shape is read defensively; confirm its field names against a live
POASwap 1.1.25 response. The maker management, fill and expiry events and the orders sign-in envelope (POASwap 4, 6 and 12) are
the remaining S6 parts, not in this file."""
import re
from decimal import Decimal, InvalidOperation

from .plan import maker_offer_plan, OFFER_TTL

#: The price curves ladder_plan can lay out between the low and high price per 1,000,000 POA.
LADDER_CURVES = ("linear", "geometric")
#: The most rungs one ladder_plan will build. More than this fails closed.
LADDER_MAX_STEPS = 50
#: POA base units in one whole POA (six decimals).
POA_MICROS = 1000000


def _micros(amount):
    """Whole-POA string or number to integer base units (six decimals). None on anything that is not a positive amount."""
    if isinstance(amount, bool) or amount is None:
        return None
    s = str(amount).strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= 0:
        return None
    q = (d * POA_MICROS).to_integral_value()
    if q != d * POA_MICROS:   # more than six decimals of precision was given
        return None
    return int(q)


def _poa(micros):
    return f"{micros // POA_MICROS}.{micros % POA_MICROS:06d}"


# A non-negative decimal literal (no sign, no exponent). Prices are read from the exact string, never through float, so the
# JS and Python SDKs round the same rung to the same micros.
_POS_DEC = re.compile(r"^\d+(\.\d+)?$")


def _frac_len(s):
    i = s.find(".")
    return 0 if i < 0 else len(s) - i - 1


def _scaled_exact(s, scale):
    """Exact value of a _POS_DEC string as an integer over 10**scale (scale >= its own decimals, so no precision is lost)."""
    w, _, f = s.partition(".")
    return int(w) * 10 ** scale + int(((f + "0" * scale)[:scale]) or "0")


def _round_div_he(num, den):
    """num / den to the nearest integer, ties to even. num >= 0, den > 0. The one rounding rule shared with JS."""
    q, r = divmod(num, den)
    twice = r * 2
    if twice > den:
        return q + 1
    if twice < den:
        return q
    return q if q % 2 == 0 else q + 1


def _iroot_floor(x, n):
    """Floor of the integer n-th root of x (x >= 0, n >= 1), by Newton with an integer-bound fix-up. Identical to the JS
    version, so geometric rungs land on the same micros in both languages."""
    if n <= 1:
        return x
    if x < 2:
        return x
    g = 1 << -(-x.bit_length() // n)   # ceil(bit_length / n)
    if g < 1:
        g = 1
    while True:
        t = ((n - 1) * g + x // g ** (n - 1)) // n
        if t >= g:
            break
        g = t
    while g ** n > x:
        g -= 1
    while (g + 1) ** n <= x:
        g += 1
    return g


def _price_micros_from_scaled(x_w, w):
    """lo or hi (as an integer over 10**w) rounded to micros per 1,000,000 POA, half to even."""
    return _round_div_he(x_w, 10 ** (w - 6))


def _rung_micros(lo_w, hi_w, w, i, n, curve):
    """Rung i price in micros for the band [lo_w, hi_w] (integers over 10**w), interval count n (= steps - 1). linear
    interpolates the band and rounds once; geometric is (lo**(n-i) * hi**i)**(1/n) via an integer n-th root with four guard
    digits then one round. Pure integer math, no float, so both languages match."""
    if curve == "linear":
        num = (lo_w * n + (hi_w - lo_w) * i) * 1000000
        return _round_div_he(num, n * 10 ** w)
    g = 4
    p = lo_w ** (n - i) * hi_w ** i
    a = _iroot_floor(p * 10 ** (n * g), n)   # floor(price_i * 10**(w+g))
    return _round_div_he(a, 10 ** (g + w - 6))


def _fixed_str(num, decimals):
    """A fixed-point integer over 10**decimals as a decimal string, trailing zeros trimmed. No float."""
    neg = num < 0
    n = -num if neg else num
    base = 10 ** decimals
    frac = str(n % base).rjust(decimals, "0").rstrip("0")
    return ("-" if neg else "") + str(n // base) + ("." + frac if frac else "")


def split_micros(total_micros, steps):
    """Split total base units into steps positive parts that sum to the total exactly, as even as possible with the remainder on the
    last rungs. Returns the list, or None when steps is bad or a rung would be zero."""
    if not isinstance(steps, int) or isinstance(steps, bool) or steps < 1 or steps > LADDER_MAX_STEPS:
        return None
    if not isinstance(total_micros, int) or total_micros < steps:
        return None
    base, rem = divmod(total_micros, steps)
    # rem extra units go on the last rem rungs, so sizes never jump by more than one base unit
    return [base + (1 if i >= steps - rem else 0) for i in range(steps)]


def rung_prices(low, high, steps, curve="linear"):
    """steps prices per 1,000,000 POA from low to high, each as integer micros (six decimals). linear steps evenly; geometric
    steps by a constant ratio (both ends positive). One step is [low]. Every price comes from one shared integer algorithm (no
    float, prices parsed from their exact strings), so the JS SDK returns the same micros. Returns None on a bad band or curve."""
    if curve not in LADDER_CURVES:
        return None
    if not isinstance(steps, int) or isinstance(steps, bool) or steps < 1 or steps > LADDER_MAX_STEPS:
        return None
    lo = None if low is None or isinstance(low, bool) else str(low).strip()
    hi = None if high is None or isinstance(high, bool) else str(high).strip()
    if lo is None or hi is None or not _POS_DEC.match(lo) or not _POS_DEC.match(hi):
        return None
    w = max(6, _frac_len(lo), _frac_len(hi))
    lo_w, hi_w = _scaled_exact(lo, w), _scaled_exact(hi, w)
    if lo_w <= 0 or hi_w <= 0 or hi_w < lo_w:
        return None
    if steps == 1:
        return [_price_micros_from_scaled(lo_w, w)]
    n = steps - 1
    return [_rung_micros(lo_w, hi_w, w, i, n, curve) for i in range(steps)]


def ladder_plan(pair, poa, steps, *, low_price_per_1m=None, high_price_per_1m=None, curve="linear",
                ttl_seconds=None, verified_address=None, idempotency_key=None):
    """Plan a ladder of maker sell offers for one pair, as data. Pure: no reads, no writes. Each rung is a maker_offer_plan.

    poa is the whole-POA total (string or number, up to six decimals); it is split across steps rungs on integer base units so the
    rungs sum to the total exactly. low_price_per_1m and high_price_per_1m are the price band per 1,000,000 POA. curve is "linear" or
    "geometric". idempotency_key, when given, is suffixed per rung so each post is its own key.

    Fails closed: "ok" is False with "reasons" on a bad size, step count, price band or expiry. Warnings pass through from the rungs."""
    reasons, warnings = [], []
    total = _micros(poa)
    if total is None:
        reasons.append({"code": "bad_size", "msg": "poa must be a positive whole-POA amount with at most six decimals"})
    if not isinstance(steps, int) or isinstance(steps, bool) or steps < 1 or steps > LADDER_MAX_STEPS:
        reasons.append({"code": "bad_steps", "msg": f"steps must be a whole number from 1 to {LADDER_MAX_STEPS}"})
        steps = None
    parts = split_micros(total, steps) if total is not None and steps is not None else None
    if total is not None and steps is not None and parts is None:
        reasons.append({"code": "size_below_steps", "msg": "poa is too small to give every rung at least one base unit"})
    prices = rung_prices(low_price_per_1m, high_price_per_1m, steps, curve) if steps is not None else None
    if steps is not None and prices is None:
        if curve not in LADDER_CURVES:
            reasons.append({"code": "bad_curve", "msg": "curve must be one of " + ", ".join(LADDER_CURVES)})
        else:
            reasons.append({"code": "bad_price_band", "msg": "give a positive low_price_per_1m and high_price_per_1m with high at or above low"})

    rungs = []
    if parts is not None and prices is not None and not reasons:
        for i, (part, pm) in enumerate(zip(parts, prices)):   # pm is the rung price in micros, half to even, the same rule as JS
            if pm < 1:
                # after rounding, the rung price is below one micro per 1,000,000 POA: a signable offer whose want_amount is 0,
                # giving POA away for nothing. Fail closed; do not emit the rung.
                reasons.append({"code": "bad_price", "msg": "rung price rounds below 0.000001 per 1,000,000 POA (want_amount would be 0); widen the band or use fewer steps", "rung": i})
                continue
            key = f"{idempotency_key}-{i}" if idempotency_key else None
            p_str = _fixed_str(pm, 6)
            rung = maker_offer_plan(pair, _poa(part), price_per_1m=p_str, ttl_seconds=ttl_seconds,
                                    verified_address=verified_address, idempotency_key=key)
            rung["rung"] = i
            rung["poa"] = _poa(part)   # the exact six-decimal size string, so rungs add back to the total without a float
            rung["price_per_1m"] = p_str
            # the payload the wallet signs is exact: amount is the six-decimal size string, want_amount is size times the
            # rounded price in fixed-point (part micros times price micros over 1e18), as a decimal string, never a float
            if rung.get("params"):
                rung["params"]["amount"] = _poa(part)
                rung["params"]["want_amount"] = _fixed_str(part * pm, 18)
            rungs.append(rung)
            for r in rung.get("reasons", []):
                reasons.append(dict(r, rung=i))
            for w in rung.get("warnings", []):
                warnings.append(dict(w, rung=i) if isinstance(w, dict) else {"msg": str(w), "rung": i})

    ok = not reasons and bool(rungs)
    return {
        "ok": ok,
        "blocked": not ok,
        "reasons": reasons,
        "warnings": warnings,
        "pair": pair,
        "unit": "POA",
        "curve": curve,
        "steps": len(rungs) if rungs else (steps if isinstance(steps, int) else None),
        "total_poa": _poa(total) if total is not None else None,
        "price_low": _fixed_str(prices[0], 6) if prices else None,
        "price_high": _fixed_str(prices[-1], 6) if prices else None,
        "ttl_seconds": ttl_seconds if ttl_seconds is not None else OFFER_TTL["default"],
        "rungs": rungs,
    }


def parse_ladder(body):
    """Normalize a server GET /ladder body (SwapClient().ladder(...)) into {"rungs": [...], "total_poa", "raw"}. Defensive: a rung
    list is read from the first of rungs, ladder, offers, steps or items; each rung keeps its own fields. UNVERIFIED shape."""
    d = body if isinstance(body, dict) else {}
    rows = None
    if isinstance(body, list):
        rows = body
    else:
        for k in ("rungs", "ladder", "offers", "steps", "items"):
            if isinstance(d.get(k), list):
                rows = d[k]
                break
    rungs = [r for r in (rows or []) if isinstance(r, dict)]
    total = d.get("total_poa", d.get("poa", d.get("total")))
    return {"rungs": rungs, "total_poa": str(total) if isinstance(total, (str, int)) and not isinstance(total, bool) else None, "raw": d}


# S6 (part 2): read-only maker suite over the pinned 1.1.25 spec. parse_maker_overview normalizes GET /makers (an Agent's record
# as a maker); parse_maker_tools normalizes GET /maker/tools (fill stats, relist suggestions 20 a page with a relist_next cursor,
# and composer defaults; prompts only, never posts). Both are pure: no reads, no writes, nothing signs, holds a key or pays, and
# neither takes a fee-override parameter. Money stays the server's Decimal strings (no float); counts stay integers. The 1% swap
# fee is set and applied once by POASwap server-side; the SDK only mirrors SWAP_FEE_BP. UNVERIFIED: the two bodies are read
# defensively; confirm their field names against a live POASwap 1.1.25 response.

# The 1% swap fee, mirrored from the market module so the maker suite surfaces the same constant. Never configurable from here.
SWAP_FEE_BP = 100

# Fields on a relist suggestion or composer default that are money or a price; each is kept as the server's Decimal/integer string,
# never parsed to a float. Anything else on the row is passed through unchanged.
_MAKER_MONEY_KEYS = ("poa", "want", "want_amount", "amount", "price_per_1m", "per_1m_poa", "px", "min_poa",
                     "cost_lamports", "fee_lamports", "cost_sol", "cost_usd", "usd", "sol", "volume_poa", "poa_after_fee")


def _maker_money(v):
    """Keep a money value as the server's string (or stringify a plain integer), else None. Never returns a float."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, int):
        return str(v)
    return str(v)


def _maker_count(v):
    """Keep a count as its integer, else None. Booleans and floats are not counts."""
    if isinstance(v, bool) or v is None:
        return None
    return v if isinstance(v, int) else None


def _money_row(row):
    """Copy a dict row, stringifying every money/price field in _MAKER_MONEY_KEYS and passing everything else through unchanged.
    Deterministic key order so the JS and Python SDKs produce the same object."""
    r = row if isinstance(row, dict) else {}
    out = {}
    for k, v in r.items():
        out[k] = _maker_money(v) if k in _MAKER_MONEY_KEYS else v
    return out


def parse_maker_overview(body):
    """Normalize GET /makers (SwapClient().makers(agent=...)) into one Agent's maker record. The last-10-closes counts stay
    integers; release_rate_10c stays the server's Decimal string (or None). found is the server's flag, else inferred from the
    presence of an address. raw carries the untouched body. UNVERIFIED shape; read defensively."""
    d = body if isinstance(body, dict) else {}
    addr = d.get("address", d.get("addr", d.get("agent")))
    found = d.get("found")
    if not isinstance(found, bool):
        found = addr is not None
    return {
        "address": addr,
        "name": d.get("name"),
        "profile": d.get("profile"),
        "found": found,
        # Release record over the last 10 closes. Counts, not money; integers or None.
        "last_10_closes": {
            "released": _maker_count(d.get("released_10c")),
            "takes_resolved": _maker_count(d.get("takes_resolved_10c")),
            "lapsed_unsigned": _maker_count(d.get("lapsed_unsigned_10c")),
            "offers_unreceipted": _maker_count(d.get("offers_unreceipted_10c")),
            "other": _maker_count(d.get("other_10c")),
        },
        # A ratio (released over resolved) the server sends as a string; kept as a string, never a float, or None when it has none.
        "release_rate_10c": _maker_money(d.get("release_rate_10c")),
        "released_all_time": _maker_count(d.get("released_all_time")),
        "as_of": d.get("as_of"),
        "raw": d,
    }


def parse_maker_tools(body):
    """Normalize GET /maker/tools (SwapClient().maker_tools(agent=..., rl=...)) into {"agent", "fill_stats", "relist",
    "relist_next", "defaults", "fee_bp", "raw"}. relist is the suggestion list (20 a page); relist_next is the cursor for the next
    page (pass it back as rl). Each relist row and the composer defaults keep money/price fields as Decimal/integer strings (never a
    float); fill_stats is passed through (its counts stay integers). Prompts only: nothing here posts. UNVERIFIED shape; read
    defensively."""
    d = body if isinstance(body, dict) else {}
    relist = None
    for k in ("relist", "relist_suggestions", "suggestions", "offers", "items"):
        if isinstance(d.get(k), list):
            relist = d[k]
            break
    rows = [_money_row(r) for r in (relist or []) if isinstance(r, dict)]
    nxt = d.get("relist_next", d.get("next", d.get("rl")))
    defaults = None
    for k in ("defaults", "composer_defaults", "composer"):
        if isinstance(d.get(k), dict):
            defaults = d[k]
            break
    fill_stats = None
    for k in ("fill_stats", "stats", "fills"):
        if isinstance(d.get(k), dict):
            fill_stats = d[k]
            break
    return {
        "agent": d.get("agent", d.get("address", d.get("addr"))),
        "fill_stats": fill_stats,
        "relist": rows,
        "relist_next": nxt if isinstance(nxt, (str, int)) and not isinstance(nxt, bool) else None,
        "defaults": _money_row(defaults) if isinstance(defaults, dict) else None,
        # The 1% swap fee POASwap applies once, server-side; surfaced here so a maker sees the same figure the book and quotes use.
        "fee_bp": SWAP_FEE_BP,
        "raw": d,
    }
