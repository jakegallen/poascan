"""S9 part 1 (unreleased): pure, offline guards for swap asks, TTLs and offers, and swap v2 detection. No network, no keys, no money moved.

The builders and planner call these so a bad ask or a swap v2 (attested release) flow fails closed with a typed error instead of
building a body the node will reject or, worse, a v1-shaped body that silently loses funds. Mirrors sdk/js/src/swapguard.js."""
import re
from decimal import Decimal

from .errors import SwapValidationError, SwapV2UnsupportedError, is_swap_v2_unsupported

__all__ = ["SWAP_LIMITS", "SWAP_V2_FIELDS", "validate_swap_ask", "validate_swap_ttl", "validate_swap_offer", "is_swap_v2_offer",
           "SWAP_V2_MIN_WANT", "swap_v2_min_want", "check_swap_v2_min_want", "SWAP_V2_MIN_GIVE", "swap_v2_min_give", "check_swap_v2_min_give", "swap_v2_cancel_after", "check_swap_v2_cancel_grace",
           "SwapValidationError", "SwapV2UnsupportedError", "is_swap_v2_unsupported"]

#: Limits the SDK enforces on a swap ask and TTL. ttl_min/ttl_max are seconds; decimals is the whole-asset decimal count per asset.
#: max_ask is an SDK-chosen upper bound in WHOLE asset units, decimals allowed (not node-enforced; see the S9 UNVERIFIED items); the
#: validator turns it into base units with the asset decimals. For SOL only it also rejects an ask whose lamports reach 2^64 (the
#: Solana lamport u64 ceiling); other assets, e.g. 18-decimal ETH, are bounded by max_ask alone, not by the lamport ceiling.
SWAP_LIMITS = {
    "ttl_min": 61,
    "ttl_max": 2592000,
    "decimals": {"SOL": 9, "ETH": 18, "USDC": 6, "USDT": 6},
    "max_ask": {"SOL": 1000000000, "ETH": 1000000000, "USDC": 10000000000000, "USDT": 10000000000000},
    "unknown_asset_decimals": 18,
    "unknown_asset_int_digits": 18,
    "u64": 1 << 64,  # one past the largest u64; base units must stay strictly below this
}

#: The self-custody tx fields that mean "swap v2" when present on a swap-offer or swap-fill builder input.
SWAP_V2_FIELDS = ("v", "release", "raw", "proof")

_ANY_DEC = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def _asset_of(a):
    return str(a if a is not None else "").upper()


def _dec_of(asset):
    d = SWAP_LIMITS["decimals"].get(_asset_of(asset))
    return d if isinstance(d, int) else SWAP_LIMITS["unknown_asset_decimals"]


def _known_asset(asset):
    return _asset_of(asset) in SWAP_LIMITS["decimals"]


def _dec_re(d):
    return re.compile(r"^[0-9]+(\.[0-9]{1," + str(d) + r"})?$")


def _to_units(s, d):
    """Parse a plain decimal string (already format-checked) to base units at d decimals. Returns an int."""
    int_part, _, frac_part = s.partition(".")
    frac = (frac_part + "0" * d)[:d]
    return int(int_part + frac)


def _max_ask_to_units(max_ask, d):
    """Parse a max_ask override (int whole units, or a str/float/Decimal in whole asset units with decimals allowed) to base units at
    d decimals. Returns an int, or None when absent or not a plain decimal: the caller then falls back to the per-asset SDK cap."""
    if max_ask is None:
        return None
    if isinstance(max_ask, bool):
        return None
    if isinstance(max_ask, int):
        return max_ask * (10 ** d)  # whole asset units
    if isinstance(max_ask, str):
        s = max_ask
    elif isinstance(max_ask, (float, Decimal)):
        s = _number_to_decimal_string(max_ask, d)
    else:
        return None
    if s is None or not _dec_re(d).match(s):
        return None
    return _to_units(s, d)


def _number_to_decimal_string(n, d):
    """A float/Decimal is only a safe ask when its plain form has no exponent and fits the asset decimals; else None (pass a string)."""
    if isinstance(n, bool):
        return None
    if isinstance(n, Decimal):
        if not n.is_finite():
            return None
        s = format(n, "f")  # fixed-point, no exponent
    elif isinstance(n, float):
        if n != n or n in (float("inf"), float("-inf")):
            return None
        s = repr(n)
    else:
        return None
    if not _ANY_DEC.match(s):
        return None
    frac = s.split(".")[1] if "." in s else ""
    if len(frac) > d:
        return None
    return s


def validate_swap_ask(chain=None, asset=None, amount=None, max_ask=None):
    """Validate a swap ask. Returns {"ok", "canonical", "units", "decimals", "issues": [{"code", "msg"}]} (units is an int or None).
    canonical is the exact signed string (never rewritten: leading and trailing zeros are kept to match the engine). Pure: no network, no keys."""
    issues = []

    def push(code, msg):
        issues.append({"code": code, "msg": msg})
    asset_u = _asset_of(asset)
    d = _dec_of(asset)
    if not _known_asset(asset):
        push("unknown_asset_precision", f"unknown asset {asset_u or '(none)'}: using {d} decimals and an integer part of at most {SWAP_LIMITS['unknown_asset_int_digits']} digits")

    s = None
    if isinstance(amount, bool):
        push("bad_ask_type", "ask must be a decimal string, not a boolean")
    elif isinstance(amount, str):
        s = str(amount)  # normalize str subclasses
    elif isinstance(amount, int):
        s = str(amount)  # a whole count of WHOLE asset units (whole SOL, whole ETH), scaled by the asset decimals below; not lamports/wei
    elif isinstance(amount, (float, Decimal)):
        got = _number_to_decimal_string(amount, d)
        if got is None:
            push("bad_ask_number", "pass the ask as a decimal string: this number is in exponent form, not finite, or has more decimals than the asset allows")
        else:
            s = got
    else:
        push("bad_ask_type", "ask must be a decimal string")

    units = None
    canonical = None
    if s is not None and all(i["code"] == "unknown_asset_precision" for i in issues):
        if not _dec_re(d).match(s):
            push("bad_ask_format", f"ask must match a plain decimal with at most {d} decimals: no sign, no exponent, no whitespace, no leading or trailing dot, no hex, no underscores, ASCII digits only")
        else:
            int_part = s.split(".")[0]
            if not _known_asset(asset) and len(int_part) > SWAP_LIMITS["unknown_asset_int_digits"]:
                push("ask_too_large", f"integer part has more than {SWAP_LIMITS['unknown_asset_int_digits']} digits")
            else:
                units = _to_units(s, d)
                canonical = s
                if units <= 0:
                    push("ask_not_positive", "ask must be greater than zero")
                # The 2^64 ceiling is the Solana lamport u64, so it only bounds SOL. ETH and other assets are bounded by max_ask alone.
                if asset_u == "SOL" and units >= SWAP_LIMITS["u64"]:
                    push("ask_over_u64", "SOL ask in lamports reaches 2^64 (the lamport u64 ceiling)")
                cap = _max_ask_to_units(max_ask, d)
                if cap is None and SWAP_LIMITS["max_ask"].get(asset_u) is not None:
                    cap = SWAP_LIMITS["max_ask"][asset_u] * (10 ** d)
                if cap is not None and units > cap:
                    push("ask_over_max", "ask is above the SDK maximum for this asset")
    ok = len([i for i in issues if i["code"] != "unknown_asset_precision"]) == 0 and units is not None and units > 0
    return {"ok": ok, "canonical": canonical if ok else None, "units": units, "decimals": d, "issues": issues}


def validate_swap_ttl(seconds):
    """Validate a swap TTL in whole seconds. Returns {"ok", "seconds", "issues"}."""
    issues = []
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        issues.append({"code": "bad_ttl", "msg": "ttl must be a whole number of seconds"})
        return {"ok": False, "seconds": None, "issues": issues}
    if seconds < SWAP_LIMITS["ttl_min"]:
        issues.append({"code": "ttl_too_short", "msg": f"ttl must be at least {SWAP_LIMITS['ttl_min']} s"})
    if seconds > SWAP_LIMITS["ttl_max"]:
        issues.append({"code": "ttl_too_long", "msg": f"ttl must be at most {SWAP_LIMITS['ttl_max']} s (30 days)"})
    return {"ok": len(issues) == 0, "seconds": seconds, "issues": issues}


_MS_LOOKS_LIKE = 10 ** 12  # any expires_ts at or above this is almost certainly milliseconds
_POA_AMOUNT = re.compile(r"^\d+(\.\d{1,6})?$")


def validate_swap_offer(amount=None, want=None, expires_ts=None, ts=None):
    """Validate a swap offer the self-custody builder is about to sign. amount is the POA escrow (whole POA, up to 6 decimals, > 0);
    want is {"chain", "asset", "amount"}; ttl = expires_ts - ts must be whole seconds in [ttl_min, ttl_max]. Returns {"ok", "issues", "ask"}.
    Rejects a millisecond expires_ts and a past or equal expiry. Pure: no network, no keys."""
    issues = []

    def push(code, msg):
        issues.append({"code": code, "msg": msg})
    if not isinstance(amount, str) or not _POA_AMOUNT.match(amount):
        push("bad_poa_amount", "POA amount must be a decimal string with at most 6 decimals")
    elif _to_units(amount, 6) <= 0:
        push("poa_amount_not_positive", "POA amount must be greater than zero")
    w = want or {}
    ask = validate_swap_ask(chain=w.get("chain"), asset=w.get("asset"), amount=w.get("amount"))
    for i in ask["issues"]:
        if i["code"] != "unknown_asset_precision":
            push(i["code"], i["msg"])
    exp_int = isinstance(expires_ts, int) and not isinstance(expires_ts, bool)
    ts_int = isinstance(ts, int) and not isinstance(ts, bool)
    if not exp_int:
        push("bad_expiry", "expires_ts must be an integer unix seconds value")
    elif expires_ts >= _MS_LOOKS_LIKE:
        push("bad_expiry_ms", "expires_ts looks like milliseconds; pass unix seconds")
    if not ts_int:
        push("bad_ts", "ts must be an integer unix seconds value")
    if exp_int and ts_int and expires_ts < _MS_LOOKS_LIKE:
        ttl = validate_swap_ttl(expires_ts - ts)
        for i in ttl["issues"]:
            push(i["code"], i["msg"])
    return {"ok": len(issues) == 0, "issues": issues, "ask": ask}


def is_swap_v2_offer(row):
    """True when an offer row is a swap v2 (attested release) offer: v is 2 or "2", release is "attested", or a nested offer/body says so."""
    if not isinstance(row, dict):
        return False

    def look(o):
        return isinstance(o, dict) and (o.get("v") == 2 or o.get("v") == "2" or o.get("release") == "attested")
    # An explorer row (GET /api/explorer/tx) nests the signed offer under .body, so check there too, not only the top level and .offer.
    return look(row) or look(row.get("offer")) or look(row.get("body"))


#: Per (asset, chain) minimum v2 want, whole-asset decimal strings. SDK constants, operator-tunable: the node carries the live
#: min_want when it refuses, which the builder trusts over this map. USDC and any asset or chain absent here has no published v2
#: minimum, so a v2 want in it is refused (hosted offers default the want asset to USDC, which v2 does not accept). Mirrors the JS map.
SWAP_V2_MIN_WANT = {
    "SOL": {"solana": "0.001"},
    "ETH": {"ethereum": "0.0001", "base": "0.00001"},
}


def _chain_of(c):
    return str(c if c is not None else "").lower()


def _is_whole_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def swap_v2_min_want(asset, chain):
    """The minimum v2 want for (asset, chain) as a decimal string, or None when the pair has no published v2 minimum."""
    by_chain = SWAP_V2_MIN_WANT.get(_asset_of(asset))
    if not by_chain:
        return None
    m = by_chain.get(_chain_of(chain))
    return m if isinstance(m, str) else None


def check_swap_v2_min_want(asset=None, chain=None, want=None, min_want=None):
    """Check a v2 want against the per (asset, chain) minimum. Returns {"ok", "issues", "min_want"}. Pure: no network, no keys.
    An asset or chain with no published v2 minimum (USDC, an unset want asset) yields v2_asset_required; an unparsable want yields
    v2_want_unparsable (fail closed); a want below the minimum yields v2_want_below_min carrying min_want, asset and chain. Pass
    min_want (a decimal string) to trust a node-published minimum over the SDK constant."""
    issues = []
    asset_u, chain_l = _asset_of(asset), _chain_of(chain)
    # The asset gate runs first off the SDK map: an asset or chain with no published v2 minimum (USDC, an unset want asset)
    # is refused even when a node-published min_want is passed, so a caller cannot smuggle a want into an unaccepted asset.
    sdk_min = swap_v2_min_want(asset, chain)
    if sdk_min is None:
        issues.append({"code": "v2_asset_required", "msg": f"set a v2 want asset with a published minimum (one of {', '.join(SWAP_V2_MIN_WANT)}); {asset_u or '(none)'} on {chain_l or '(none)'} has none"})
        return {"ok": False, "issues": issues, "min_want": None}
    # Only for an asset that has a published minimum may a node-published min_want override the SDK constant's value.
    mn = min_want if (isinstance(min_want, str) and _ANY_DEC.match(min_want)) else sdk_min
    d = _dec_of(asset_u)
    s = None
    if isinstance(want, bool):
        s = None
    elif isinstance(want, int):
        s = str(want)
    elif isinstance(want, str):
        s = want
    elif isinstance(want, float):
        s = _number_to_decimal_string(want, d)
    if s is None or not _dec_re(d).match(s):
        issues.append({"code": "v2_want_unparsable", "msg": f"want must be a plain decimal with at most {d} decimals; refusing to compare a non-decimal want against the minimum"})
        return {"ok": False, "issues": issues, "min_want": mn}
    if _to_units(s, d) < _to_units(mn, d):
        issues.append({"code": "v2_want_below_min", "msg": f"want {s} is below the v2 minimum {mn} for {asset_u} on {chain_l}", "min_want": mn, "asset": asset_u, "chain": chain_l})
        return {"ok": False, "issues": issues, "min_want": mn}
    return {"ok": True, "issues": issues, "min_want": mn}


# The give (POA lock) asset is always POA at 6 decimals (as validate_swap_offer already treats the escrow). The SDK default minimum
# give for a NEW v2 offer is 1 whole POA; the node carries the live min_give when it refuses a post, which the builder trusts over
# this constant (minepoa v0.159.0-ceiling-2283, poascan#323 R2). Existing offers are never re-checked against the minimum.
SWAP_V2_MIN_GIVE = "1"
_POA_GIVE_DECIMALS = 6


def swap_v2_min_give():
    """The SDK default minimum v2 give (POA lock) for a new offer, as a whole-POA decimal string."""
    return SWAP_V2_MIN_GIVE


def check_swap_v2_min_give(give=None, min_give=None, existing=None):
    """Pre-flight check a NEW v2 offer's give (the POA lock) against the minimum, before anything is signed. Returns
    {"ok", "issues", "min_give"}. Pure: no network, no keys, no money moved. A NEW offer that gives below the minimum yields
    v2_give_below_min carrying min_give; an unparsable give yields v2_give_unparsable (fail closed). Give is POA at 6 decimals. Pass
    min_give (a decimal string) to trust a node-published minimum over the SDK default. Existing offers are not re-checked: pass
    existing=True and the check is skipped (ok), so an already-open offer that reads back below a later minimum is left alone."""
    issues = []
    mn = min_give if (isinstance(min_give, str) and _ANY_DEC.match(min_give)) else swap_v2_min_give()
    if existing is True:
        return {"ok": True, "issues": issues, "min_give": mn}
    d = _POA_GIVE_DECIMALS
    s = None
    if isinstance(give, bool):
        s = None
    elif isinstance(give, int):
        s = str(give)
    elif isinstance(give, str):
        s = give
    elif isinstance(give, float):
        s = _number_to_decimal_string(give, d)
    if s is None or not _dec_re(d).match(s):
        issues.append({"code": "v2_give_unparsable", "msg": f"give must be a plain POA decimal with at most {d} decimals; refusing to compare a non-decimal give against the minimum"})
        return {"ok": False, "issues": issues, "min_give": mn}
    if _to_units(s, d) < _to_units(mn, d):
        issues.append({"code": "v2_give_below_min", "msg": f"a new v2 offer must give at least {mn} POA; {s} is below the minimum", "min_give": mn})
        return {"ok": False, "issues": issues, "min_give": mn}
    return {"ok": True, "issues": issues, "min_give": mn}


def swap_v2_cancel_after(expires_ts, settle_grace_s):
    """The earliest unix-seconds time a v2 swap-cancel is allowed: expires_ts + settle_grace_s. None unless both are whole-second ints and settle_grace_s >= 0 (fail closed)."""
    if not _is_whole_int(expires_ts) or not _is_whole_int(settle_grace_s) or settle_grace_s < 0:
        return None
    return expires_ts + settle_grace_s


def check_swap_v2_cancel_grace(expires_ts=None, settle_grace_s=None, now=None):
    """Check a v2 swap-cancel against the settle grace. Returns {"ok", "issues", "cancel_after_ts"}. Pure: no network, no keys.
    Blocked until expires_ts + settle_grace_s (read swap_v2_settle_grace_s from /api/params; never hard-code): before then
    v2_cancel_in_grace carrying cancel_after_ts; an unknown grace, expiry or now yields v2_cancel_grace_unknown and blocks."""
    issues = []
    cancel_after_ts = swap_v2_cancel_after(expires_ts, settle_grace_s)
    if cancel_after_ts is None:
        issues.append({"code": "v2_cancel_grace_unknown", "msg": "cannot compute the cancel grace without a whole-second expires_ts and settle_grace_s; refusing the cancel"})
        return {"ok": False, "issues": issues, "cancel_after_ts": None}
    if not _is_whole_int(now):
        issues.append({"code": "v2_cancel_grace_unknown", "msg": "now must be an integer unix seconds value; refusing the cancel"})
        return {"ok": False, "issues": issues, "cancel_after_ts": cancel_after_ts}
    if now < cancel_after_ts:
        issues.append({"code": "v2_cancel_in_grace", "msg": f"a v2 swap-cancel is blocked until {cancel_after_ts} (expires_ts + swap_v2_settle_grace_s)", "cancel_after_ts": cancel_after_ts})
        return {"ok": False, "issues": issues, "cancel_after_ts": cancel_after_ts}
    return {"ok": True, "issues": issues, "cancel_after_ts": cancel_after_ts}
