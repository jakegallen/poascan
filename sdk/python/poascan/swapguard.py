"""S9 part 1 (unreleased): pure, offline guards for swap asks, TTLs and offers, and swap v2 detection. No network, no keys, no money moved.

The builders and planner call these so a bad ask or a swap v2 (attested release) flow fails closed with a typed error instead of
building a body the node will reject or, worse, a v1-shaped body that silently loses funds. Mirrors sdk/js/src/swapguard.js."""
import re
from decimal import Decimal

from .errors import SwapValidationError, SwapV2UnsupportedError, is_swap_v2_unsupported

__all__ = ["SWAP_LIMITS", "SWAP_V2_FIELDS", "validate_swap_ask", "validate_swap_ttl", "validate_swap_offer", "is_swap_v2_offer",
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
    """True when an offer row is a swap v2 (attested release) offer: v is 2 or "2", release is "attested", or a nested offer says so."""
    if not isinstance(row, dict):
        return False

    def look(o):
        return isinstance(o, dict) and (o.get("v") == 2 or o.get("v") == "2" or o.get("release") == "attested")
    return look(row) or look(row.get("offer"))
