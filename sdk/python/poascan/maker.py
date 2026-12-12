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
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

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


def _dec(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _price_micros(d):
    """The one rounding rule for a rung price, shared with the JS SDK: the price per 1,000,000 POA to six decimals, round half to
    even, as integer micros, so nothing downstream touches a float."""
    return int((d * POA_MICROS).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def _fixed_str(num, decimals):
    """A fixed-point integer over 10**decimals as a decimal string, trailing zeros trimmed. No float."""
    neg = num < 0
    n = -num if neg else num
    base = 10 ** decimals
    frac = str(n % base).rjust(decimals, "0").rstrip("0")
    return ("-" if neg else "") + str(n // base) + ("." + frac if frac else "")


def _price_str(d):
    return _fixed_str(_price_micros(d), 6)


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
    """steps prices per 1,000,000 POA from low to high as Decimals. linear steps evenly; geometric steps by a constant ratio
    (both ends positive). One step is [low]. Returns None on a bad band or curve."""
    lo, hi = _dec(low), _dec(high)
    if lo is None or hi is None or lo <= 0 or hi <= 0 or hi < lo:
        return None
    if curve not in LADDER_CURVES:
        return None
    if steps == 1:
        return [lo]
    out = []
    n = steps - 1
    if curve == "linear":
        gap = (hi - lo) / n
        out = [lo + gap * i for i in range(steps)]
    else:
        ratio = (hi / lo) ** (Decimal(1) / Decimal(n))
        out = [lo * (ratio ** i) for i in range(steps)]
    out[0], out[-1] = lo, hi   # pin the ends exactly
    return out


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
        for i, (part, price) in enumerate(zip(parts, prices)):
            key = f"{idempotency_key}-{i}" if idempotency_key else None
            rung = maker_offer_plan(pair, _poa(part), price_per_1m=str(price), ttl_seconds=ttl_seconds,
                                    verified_address=verified_address, idempotency_key=key)
            rung["rung"] = i
            rung["poa"] = _poa(part)   # the exact six-decimal size string, so rungs add back to the total without a float
            pm = _price_micros(price)  # the rung price rounded to micros, the same rule as JS
            rung["price_per_1m"] = _fixed_str(pm, 6)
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
        "price_low": _price_str(prices[0]) if prices else None,
        "price_high": _price_str(prices[-1]) if prices else None,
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
