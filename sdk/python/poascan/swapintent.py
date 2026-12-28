"""S9 part 2: pure, offline helpers for the swap v2 (attested release) INTENT PATH, the only way a v2 offer is taken.

The SDK holds no keys and signs nothing here either: the caller hands in an already-signed, NOT-broadcast fill (self-custody) or
signed payment bytes (hosted bring-your-own), and these helpers only shape the request the node reserves and read the intent status
the node returns. No network and no broadcast in this module: every function is a pure transform a client layer sends. Never submit a
v2 fill directly and never broadcast a v2 payment yourself: a payment made outside the intent path cannot release any v2 escrow and
PoA cannot reverse it. Mirrors sdk/js/src/swapintent.js. See go.md "Taking a v2 offer (the intent path)"."""
import math
import re
from urllib.parse import quote, urlencode

from .errors import SwapValidationError
from .swapguard import validate_swap_ask, validate_swap_offer
from .swapv2errors import v2_error_of, is_v2_error_code

__all__ = ["V2_INTENT", "V2_RESERVE_CODES", "is_v2_paused", "v2_min_want", "v2_min_give", "validate_v2_offer",
           "v2_cancel_guard", "validate_v2_fill", "validate_v2_signed_fill", "build_v2_intent_reserve", "build_hosted_v2_intent_reserve",
           "v2_intent_status_path", "hosted_v2_intent_status_path", "read_v2_intent", "read_v2_intent_list",
           "classify_v2_fill_error", "V2_LATE_PAYMENT_WINDOW_S", "v2_reservation_ttl", "v2_cutoff_guard",
           "v2_reservation_life", "v2_pre_sign_guard", "v2_ref_spent_guard",
           "HOSTED_V2", "HOSTED_V2_ROUTES", "HOSTED_V2_CODES", "hosted_v2_decision", "classify_hosted_v2_reply",
           "build_hosted_v2_swap_take", "read_hosted_v2_swap_take", "v2_outcome",
           "V2_MAX_TX_AGE_S", "V2_MAX_TX_AGE_PARAM", "V2_PAUSED_PARAM", "v2_max_tx_age_s", "v2_reserve_pause_guard", "v2_pause_held_decision"]

#: Constants for the v2 intent path. Paths are relative to BASE. min_want are the DOCUMENTED defaults in WHOLE asset units; the node
#: value in force is operator-tunable and read from GET /api/params (see v2_min_want). intent_cutoff_s is the minimum lifetime that
#: must remain for a reservation; reservation_ttl_s is how long a reservation holds. max_signed_tx_chars is the hosted signed_tx limit.
#: settle_grace_param is the /api/params key for the cancel grace; there is NO documented numeric default, so when it is absent the
#: cancel guard reports the grace as unknown rather than guessing. Per-chain values are UNVERIFIED against a live node (go.md text only).
V2_INTENT = {
    "self_custody_path": "/api/swap-v2-intent",
    "hosted_reserve_path": "/api/hosted/swap-v2-intent",
    "public_status_base": "/api/swap-v2-intents",
    "min_want": {"solana": "0.001", "ethereum": "0.0001", "base": "0.00001"},
    "native_asset": {"solana": "SOL", "ethereum": "ETH", "base": "ETH"},
    "chains": ("solana", "ethereum", "base"),
    "intent_cutoff_s": {"solana": 900, "ethereum": 3600, "base": 3600},
    "reservation_ttl_s": {"solana": 900, "ethereum": 3600, "base": 3600},
    "max_signed_tx_chars": 12000,
    "min_want_param_keys": ("swap_v2_min_want", "v2_min_want", "min_want"),
    "settle_grace_param": "swap_v2_settle_grace_s",
    # the v2 minimum POA GIVE a new offer must lock. min_give is the DOCUMENTED default in WHOLE POA; the node value in force is
    # operator-tunable and read from GET /api/params (see v2_min_give). The refusal names the value as min_give.
    "min_give": "1",
    "min_give_param_keys": ("swap_v2_min_give", "v2_min_give", "min_give"),
}

#: Reservation refusal codes from go.md (reference only, no logic): the intent is NOT registered on these, so nothing is broadcast.
V2_RESERVE_CODES = {
    "not_v2_offer": "not an open v2 offer (take v1 offers through the v1 flow)",
    "taker_no_verified_link": "you have no verified link for the want chain: LINK first",
    "payment_mismatch": "the signed payment does not pay want exactly, or is not from your verified address",
    "chain_unsupported": "v2 intents support solana, ethereum and base only",
    "v2_offer_reserved": "another taker holds the offer (one payment per v2 offer): read the intent list, do not resend",
    "v2_intent_yours": "you already hold the active intent on this offer: poll it, do not reserve again",
    "v2_offer_has_fill": "the offer already has a fill awaiting attestation",
    "v2_ref_known": "this payment ref was already used on this offer",
    "v2_ref_spent": "the payment ref is single-use across ALL offers: it was spent by a fill, or is held by a live reservation on another offer. Nothing was reserved or broadcast: sign a NEW payment (a fresh ref) and retry, never reuse this ref.",
    "v2_cutoff": "the offer expires within the intent cutoff (900 s solana, 3600 s ethereum/base): cannot be taken",
    "v2_no_intent": "(status call) no such intent of yours",
    "v2_paused": "swaps v2 are paused: no new reservation is taken",
}

_INT_RE = re.compile(r"^-?\d+$")
_UINT_RE = re.compile(r"^\d+$")
# POA is a 6-decimal money string; this parses a plain decimal POA string to base units for the v2 minimum-give check.
_POA_DECIMALS = 6
_POA_DEC_RE = re.compile(r"^[0-9]+(\.[0-9]{1,6})?$")


def _poa_units(s):
    """Parse a plain decimal POA string to base units (int) at 6 decimals, or None when it is not a plain decimal. No float."""
    if not isinstance(s, str) or not _POA_DEC_RE.match(s):
        return None
    int_part, _, frac_part = s.partition(".")
    return int(int_part + (frac_part + "000000")[:_POA_DECIMALS])


def _chain_of(c):
    return str(c if c is not None else "").lower()


def _str(v):
    return v if isinstance(v, str) else None


# A poa1 address (the fill's from) and a base58 ed25519 signature (the fill's sig). Used by the signed-fill envelope check only.
# The sig is checked for the base58 alphabet and a plausible length for a 64-byte ed25519 signature; the node verifies the bytes.
_POA1_ADDR_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_B58_SIG_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{64,120}$")


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _code_of(x):
    """Read a code from a reply, an error, or a string. Never raises."""
    if x is None:
        return None
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        if isinstance(x.get("code"), str):
            return x["code"]
        b = x.get("body")
        if isinstance(b, dict) and isinstance(b.get("code"), str):
            return b["code"]
        err = x.get("error")
        if isinstance(err, str) and re.match(r"^[a-z0-9_]{3,40}$", err):
            return err
        return None
    code = getattr(x, "code", None)
    if isinstance(code, str):
        return code
    body = getattr(x, "body", None)
    if isinstance(body, dict) and isinstance(body.get("code"), str):
        return body["code"]
    return None


def is_v2_paused(x):
    """True when a reply or error says swaps v2 are paused (code v2_paused). Pure, never raises."""
    return _code_of(x) == "v2_paused"


def v2_min_want(chain, params=None):
    """The v2 minimum want for a chain. Reads the value in force from a GET /api/params dict when present (operator-tunable), else the
    documented default. Returns {"chain", "asset", "amount", "units", "source"} where amount is a Decimal STRING (never a float), units
    is the base-unit int, and source is "params", "default" or None for an unsupported chain. Pure: no network."""
    c = _chain_of(chain)
    asset = V2_INTENT["native_asset"].get(c)
    if not asset:
        return {"chain": c, "asset": None, "amount": None, "units": None, "source": None}
    amount = None
    units = None
    source = None
    if isinstance(params, dict):
        for key in V2_INTENT["min_want_param_keys"]:
            v = params.get(key)
            raw = v.get(c) if isinstance(v, dict) else v
            if isinstance(raw, str):
                s = raw
            elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
                s = str(raw)
            else:
                continue
            # only accept a params value that parses to valid units; a present but unparseable value must NOT disable the floor
            parsed = validate_swap_ask(chain=c, asset=asset, amount=s)
            if parsed["ok"] and parsed["units"] is not None:
                amount, units, source = s, parsed["units"], "params"
                break
    if amount is None:
        amount, source = V2_INTENT["min_want"][c], "default"
        parsed = validate_swap_ask(chain=c, asset=asset, amount=amount)
        units = parsed["units"] if parsed["ok"] else None
    return {"chain": c, "asset": asset, "amount": amount, "units": units, "source": source}


def v2_min_give(params=None):
    """The v2 minimum POA GIVE a new offer must lock. Reads the value in force from a GET /api/params dict when present
    (operator-tunable), else the documented default (1 POA). Returns {"asset": "POA", "amount", "units", "source"} where amount is a
    Decimal STRING (never a float), units is the base-unit int at 6 decimals, and source is "params" or "default". A present but
    unparseable params value falls back to the default so the floor is never silently disabled. Pure: no network."""
    amount = None
    units = None
    source = None
    if isinstance(params, dict):
        for key in V2_INTENT["min_give_param_keys"]:
            v = params.get(key)
            if isinstance(v, str):
                s = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                s = str(v)
            else:
                continue
            u = _poa_units(s)
            if u is not None and u > 0:
                amount, units, source = s, u, "params"
                break
    if amount is None:
        amount, units, source = V2_INTENT["min_give"], _poa_units(V2_INTENT["min_give"]), "default"
    return {"asset": "POA", "amount": amount, "units": units, "source": source}


def validate_v2_offer(amount=None, want=None, expires_ts=None, ts=None, params=None):
    """Guard a v2 offer a maker is about to post (the "offer" guard). On top of validate_swap_offer it enforces the v2 rules: the want
    chain must be a supported v2 chain, the want asset must be the chain's native asset (SOL, or ETH on ethereum/base), and
    want.amount must be at least the v2 minimum (from params, else the documented default). Returns {"ok", "issues", "min_want"}.
    Pure: no network, no keys, nothing signed."""
    base = validate_swap_offer(amount=amount, want=want, expires_ts=expires_ts, ts=ts)
    issues = list(base["issues"])

    def push(code, msg):
        issues.append({"code": code, "msg": msg})
    w = want or {}
    c = _chain_of(w.get("chain"))
    minw = v2_min_want(c, params)
    ming = v2_min_give(params)
    if c not in V2_INTENT["chains"]:
        push("chain_unsupported", "v2 offers support solana, ethereum and base only")
    else:
        # the native asset must be PRESENT and the chain's native asset; a missing asset must not pass the rule
        want_asset = str(w.get("asset") or "").upper()
        if want_asset != minw["asset"]:
            push("v2_non_native_want", f"a v2 offer must want native {minw['asset']} on {c}")
        ask_now = validate_swap_ask(chain=c, asset=w.get("asset"), amount=w.get("amount"))
        if ask_now["ok"] and minw["units"] is not None and ask_now["units"] < minw["units"]:
            push("v2_want_below_min", f"want is below the v2 minimum of {minw['amount']} {minw['asset']} on {c} ({minw['source']})")
    # the POA give must lock at least the v2 minimum (only checked when the POA amount itself parsed; a bad amount is already flagged)
    give_units = _poa_units(amount) if isinstance(amount, str) else None
    if give_units is not None and ming["units"] is not None and give_units < ming["units"]:
        push("v2_give_below_min", f"POA give is below the v2 minimum of {ming['amount']} POA ({ming['source']})")
    return {"ok": len(issues) == 0, "issues": issues, "min_want": minw, "min_give": ming}


def v2_cancel_guard(expires_ts=None, now_ts=None, params=None):
    """Guard a maker cancel of an unfilled v2 offer (the "cancel" guard). A v2 offer can be cancelled only AFTER
    expires_ts + swap_v2_settle_grace_s; an earlier cancel is refused with v2_cancel_in_grace. Reads the grace from a GET /api/params
    dict; there is no documented numeric default, so when the grace is absent this returns ok=None with reason "grace_unknown" rather
    than guessing. Returns {"ok", "code", "cancel_after_ts", "grace_s", "reason"}. ok=True past the grace, False in grace, None
    unknown. Pure: no network."""
    if not isinstance(expires_ts, int) or isinstance(expires_ts, bool):
        return {"ok": None, "code": None, "cancel_after_ts": None, "grace_s": None, "reason": "bad_expires_ts"}
    g = params.get(V2_INTENT["settle_grace_param"]) if isinstance(params, dict) else None
    grace_s = None
    if isinstance(g, int) and not isinstance(g, bool) and g >= 0:
        grace_s = g
    elif isinstance(g, str) and _UINT_RE.match(g):
        grace_s = int(g)
    if grace_s is None:
        return {"ok": None, "code": None, "cancel_after_ts": None, "grace_s": None,
                "reason": "grace_unknown: read swap_v2_settle_grace_s from /api/params"}
    cancel_after_ts = expires_ts + grace_s
    if not isinstance(now_ts, int) or isinstance(now_ts, bool):
        return {"ok": None, "code": None, "cancel_after_ts": cancel_after_ts, "grace_s": grace_s, "reason": "bad_now_ts"}
    if now_ts < cancel_after_ts:
        return {"ok": False, "code": "v2_cancel_in_grace", "cancel_after_ts": cancel_after_ts, "grace_s": grace_s,
                "reason": "still in the settle grace: cancel is refused until cancel_after_ts"}
    return {"ok": True, "code": None, "cancel_after_ts": cancel_after_ts, "grace_s": grace_s, "reason": "past the settle grace"}


def validate_v2_fill(signed_fill):
    """Validate a signed swap-fill v2 the caller built and signed themselves (NOT broadcast). Shape per go.md:
    {"type": "swap-fill", "offer", "v": 2, "proof": {"chain", "ref", "raw"}}. This never signs and never inspects key material; it only
    checks the envelope so the reserve builder fails closed instead of sending a misshaped body. Returns {"ok", "issues"}. Pure."""
    issues = []

    def push(code, msg):
        issues.append({"code": code, "msg": msg})
    if not isinstance(signed_fill, dict):
        push("v2_bad_request", "the signed fill must be an object")
        return {"ok": False, "issues": issues}
    if signed_fill.get("type") != "swap-fill":
        push("v2_bad_request", 'the signed fill type must be "swap-fill"')
    if signed_fill.get("v") != 2 or isinstance(signed_fill.get("v"), bool):
        push("v2_unknown_version", "a v2 fill must carry v: 2 (number)")
    if not _str(signed_fill.get("offer")):
        push("v2_bad_request", "the signed fill must carry the offer id as a string")
    proof = signed_fill.get("proof")
    if not isinstance(proof, dict):
        push("v2_bad_request", "the signed fill must carry proof {chain, ref, raw}")
    else:
        if _chain_of(proof.get("chain")) not in V2_INTENT["chains"]:
            push("chain_unsupported", "proof.chain must be solana, ethereum or base")
        if not _str(proof.get("ref")):
            push("v2_bad_request", "proof.ref (the payment signature / tx hash) must be a string")
        if not _str(proof.get("raw")):
            push("v2_bad_request", "proof.raw (the base64 payment bytes) must be a string")
    return {"ok": len(issues) == 0, "issues": issues}


_FILL_KEYLIKE_RE = re.compile(r"(key|seed|priv|secret|mnemonic|password)", re.I)
_PUBLIC_KEY_RE = re.compile(r"pub(?:lic)?[_-]?key", re.I)


def scan_fill_for_keylike(value):
    """WS39 Round 19 round-2 (addendum 1 item 2, spec test 2): reject key-like field NAMES anywhere in the fill the SDK
    builds, so a nested proof.seed (or any key / seed / priv / secret / mnemonic / password field) can never ride along.
    Public-key field names are allowed. Reads only KEYS, never values, so nothing secret is inspected, logged or echoed.
    Returns the first offending key name, or None. Pure, recursive."""
    if isinstance(value, (list, tuple)):
        for v in value:
            hit = scan_fill_for_keylike(v)
            if hit:
                return hit
        return None
    if isinstance(value, dict):
        for k in value:
            if isinstance(k, str) and _FILL_KEYLIKE_RE.search(k) and not _PUBLIC_KEY_RE.search(k):
                return k
            hit = scan_fill_for_keylike(value[k])
            if hit:
                return hit
    return None


def validate_v2_signed_fill(signed_fill):
    """Validate a FULLY SIGNED swap-fill v2 self-custody envelope, the shape the minepoa node actually verifies (go.md "Taking a v2
    offer", Round 10 cs_take): the validate_v2_fill shape plus the signed PoA tx envelope {"from", "nonce", "parents", "ts", "cid",
    "sig"}. from is a poa1 address, nonce an integer >= 1, parents a list (normally []), ts an integer (unix seconds), cid a non-empty
    chain id string ("poa-mainnet-1" on mainnet) and sig a base58 ed25519 signature. Build and sign the envelope with
    build_v2_fill_envelope + sign_tx; a bare {"type", "offer", "v", "proof"} fill (what the old README and examples built) fails here,
    because the node rejects it. This never signs and never inspects key material or the values of proof.raw / sig; it only checks the
    envelope so a take builder fails closed instead of sending a body the node cannot verify. Returns {"ok", "issues"}. Pure."""
    base = validate_v2_fill(signed_fill)
    issues = list(base["issues"])

    def push(code, msg):
        issues.append({"code": code, "msg": msg})
    # only inspect envelope fields when the fill is a dict (validate_v2_fill already flagged a non-dict fill)
    if isinstance(signed_fill, dict):
        if not _POA1_ADDR_RE.match(str(signed_fill.get("from") if signed_fill.get("from") is not None else "")):
            push("v2_unsigned_fill", "the signed fill must carry from (your poa1 address)")
        if not _is_int(signed_fill.get("nonce")) or signed_fill.get("nonce") < 1:
            push("v2_unsigned_fill", "the signed fill must carry an integer nonce >= 1")
        if not isinstance(signed_fill.get("parents"), list):
            push("v2_unsigned_fill", "the signed fill must carry parents (an array, normally [])")
        if not _is_int(signed_fill.get("ts")):
            push("v2_unsigned_fill", "the signed fill must carry an integer ts (unix seconds)")
        cid = signed_fill.get("cid")
        if not isinstance(cid, str) or len(cid) == 0:
            push("v2_unsigned_fill", "the signed fill must carry cid (a non-empty chain id string, poa-mainnet-1 on mainnet)")
        if not _B58_SIG_RE.match(str(signed_fill.get("sig") if signed_fill.get("sig") is not None else "")):
            push("v2_unsigned_fill", "the signed fill must carry sig (a base58 ed25519 signature)")
        # addendum 1 item 2: a key-like field name ANYWHERE in the fill (for example a nested proof.seed) is rejected; names only, no values.
        keylike = scan_fill_for_keylike(signed_fill)
        if keylike:
            push("v2_keylike_field", f'a key-like field name "{keylike}" is not allowed anywhere in the fill (the SDK never carries a key, seed or secret)')
    return {"ok": len(issues) == 0, "issues": issues}


def build_v2_intent_reserve(signed_fill):
    """Build the self-custody reservation request: POST /api/swap-v2-intent with body {"fill": <your signed swap-fill v2>}. The signed
    fill is your authentication; the node broadcasts the payment once and writes YOUR signed fill as-is on landed. This helper neither
    signs nor broadcasts: it only wraps an already-signed, not-broadcast fill. Raises SwapValidationError on a misshaped fill (nothing
    is sent). Returns {"method", "path", "body"}. Pure: no network, no keys."""
    v = validate_v2_fill(signed_fill)
    if not v["ok"]:
        raise SwapValidationError("will not reserve a v2 intent with a misshaped signed fill", issues=v["issues"])
    return {"method": "POST", "path": V2_INTENT["self_custody_path"], "body": {"fill": signed_fill}}


def build_hosted_v2_intent_reserve(offer=None, signed_tx=None):
    """Build the hosted bring-your-own-bytes reservation request: POST /api/hosted/swap-v2-intent with body {"offer", "signed_tx"}.
    The caller signs the payment from their verified address and does NOT broadcast it. This helper does not sign. Raises
    SwapValidationError on a missing offer or a missing/oversized signed_tx (over max_signed_tx_chars). Returns {"method", "path",
    "body"}. Pure: no network, no keys."""
    issues = []
    if not _str(offer):
        issues.append({"code": "v2_bad_request", "msg": "offer id must be a string"})
    if not _str(signed_tx) or len(signed_tx) == 0:
        issues.append({"code": "v2_bad_request", "msg": "signed_tx must be a non-empty string"})
    elif len(signed_tx) > V2_INTENT["max_signed_tx_chars"]:
        issues.append({"code": "v2_bad_request", "msg": f"signed_tx must be at most {V2_INTENT['max_signed_tx_chars']} characters"})
    if issues:
        raise SwapValidationError("will not reserve a hosted v2 intent with a misshaped request", issues=issues)
    return {"method": "POST", "path": V2_INTENT["hosted_reserve_path"], "body": {"offer": offer, "signed_tx": signed_tx}}


def v2_intent_status_path(offer_id):
    """The PUBLIC status path for an offer: GET /api/swap-v2-intents/<offer_id>. Returns the relative path string. Pure."""
    return f"{V2_INTENT['public_status_base']}/{quote(str(offer_id if offer_id is not None else ''), safe='')}"


def hosted_v2_intent_status_path(offer=None, ref=None):
    """The HOSTED status path for your own intent: GET /api/hosted/swap-v2-intent with the offer id and payment reference as query parameters. Returns the relative path with query. Pure."""
    q = [(k, str(v)) for k, v in (("offer", offer), ("ref", ref)) if v is not None]
    return f"{V2_INTENT['hosted_reserve_path']}?{urlencode(q)}" if q else V2_INTENT["hosted_reserve_path"]


_ACTIVE_STATES = frozenset(("reserved", "broadcast", "landed"))
_KNOWN_STATES = frozenset(("reserved", "broadcast", "landed", "dead"))


def _as_str(v, max_len=200):
    return v[:max_len] if isinstance(v, str) else None


def _as_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and _INT_RE.match(v):
        return int(v)
    return None


def _read_attestations(a):
    if not isinstance(a, dict):
        return None
    return {
        "external_final_signers": _as_int(a.get("external_final_signers")),
        "k": _as_int(a.get("k")),
        "deadline_ts": _as_int(a.get("deadline_ts")),
        "escrow_open": a.get("escrow_open") if isinstance(a.get("escrow_open"), bool) else None,
    }


def read_v2_intent(reply):
    """Normalize a single v2 intent status reply (self-custody POST answer or hosted GET answer). Returns a dict with ok, offer, ref,
    state, active, release, fill, fill_txid, next, why, ttl_s, idempotent_replay, fill_error, fill_error_kind, attestations, paused.
    The raw fill is passed through UNTOUCHED (never shown or logged by this SDK). active is True while the state holds the offer. Pure."""
    r = reply if isinstance(reply, dict) else {}
    state = _as_str(r.get("state"), 20)
    fe_kind = _as_str(r.get("fill_error_kind"), 20)
    ok = r.get("ok") is True or (r.get("ok") is None and state in _KNOWN_STATES)
    return {
        "ok": ok,
        "offer": _as_str(r.get("offer")),
        "ref": _as_str(r.get("ref")),
        "state": state,
        "active": state in _ACTIVE_STATES,
        "release": _as_str(r.get("release"), 20),
        "fill": r.get("fill") if r.get("fill") is not None else None,  # untouched; never render or log
        "fill_txid": _as_str(r.get("fill_txid")),
        "next": r.get("next") if r.get("next") is not None else None,
        "why": _as_str(r.get("why")),
        "ttl_s": _as_int(r.get("ttl_s")),
        "idempotent_replay": r.get("idempotent_replay") is True,
        "fill_error": _as_str(r.get("fill_error")),
        "fill_error_kind": fe_kind if fe_kind in ("temporary", "permanent") else None,
        "attestations": _read_attestations(r.get("attestations")),
        "paused": is_v2_paused(r),
    }


def read_v2_intent_list(reply):
    """Normalize the PUBLIC intent list reply for an offer (GET /api/swap-v2-intents/<offer_id>): a list of
    [{"ref", "taker", "state", "created", "why"?, "fill"?}]. Returns {"ok", "rows", "active_count", "spoken_for"}. spoken_for is True
    when any row holds the offer. The raw fill is never exposed. Pure, never raises."""
    if isinstance(reply, list):
        arr = reply
        ok = True
    elif isinstance(reply, dict) and isinstance(reply.get("intents"), list):
        arr = reply["intents"]
        ok = True
    else:
        arr, ok = [], False
    rows = []
    dropped_count = 0  # non-object rows the SDK could not classify
    for x in arr:
        if not isinstance(x, dict):
            dropped_count += 1
            continue
        state = _as_str(x.get("state"), 20)
        created = _as_int(x.get("created"))
        if created is None:
            created = _as_str(x.get("created"), 40)
        rows.append({
            "ref": _as_str(x.get("ref")),
            "taker": _as_str(x.get("taker")),
            "state": state,
            "active": state in _ACTIVE_STATES,
            "created": created,
            "why": _as_str(x.get("why")),
            "has_fill": x.get("fill") is not None,
        })
    active_count = sum(1 for r in rows if r["active"])
    return {"ok": ok, "rows": rows, "active_count": active_count, "spoken_for": active_count > 0, "dropped_count": dropped_count}


def _has_unclassifiable_rows(norm):
    """True when a normalized intent list has a row the SDK cannot classify: a non-object row that was dropped, or a row whose state is
    not in _KNOWN_STATES (reserved, broadcast, landed, dead) including a missing or wrong-case state. The pre-sign guards fail closed
    (ok None) on such a list: one unreadable row means the "is this offer/ref free" question cannot be answered, and a false pass signs a
    wasted v2 payment. On a normalized result that predates dropped_count the field is absent and treated as 0 (no non-object evidence)."""
    dropped = norm.get("dropped_count")
    if isinstance(dropped, int) and not isinstance(dropped, bool) and dropped > 0:
        return True
    return any(r["state"] not in _KNOWN_STATES for r in norm["rows"])


def classify_v2_fill_error(x):
    """Sort a v2 fill error (from a status reply's fill_error_kind, or an error) into what to do next, per go.md:
      "temporary"  a halt, a busy or frozen node, a rate limit, or an operator pause: the node retries by itself (backing off up to
                   10 min). Keep polling; do NOT re-sign.
      "permanent"  the nonce is used, the fill is too old (past max_tx_age_s) or past the latest checkpoint cutoff: re-SIGN the fill
                   (same proof, your next nonce, a fresh ts) and POST it to the same route.
      None         no fill error on this reply.
    Returns {"kind", "retry", "resign", "paused", "reason"}. retry = keep polling, resign = sign a new fill. Pure."""
    paused = is_v2_paused(x)
    kind = None
    if isinstance(x, dict):
        k = x.get("fill_error_kind")
        if not isinstance(k, str):
            b = x.get("body")
            k = b.get("fill_error_kind") if isinstance(b, dict) else None
        if k in ("temporary", "permanent"):
            kind = k
    if kind == "permanent":
        return {"kind": kind, "retry": False, "resign": True, "paused": paused,
                "reason": "permanent: re-sign the fill (same proof, next nonce, fresh ts) and POST it again"}
    if kind == "temporary":
        return {"kind": kind, "retry": True, "resign": False, "paused": paused,
                "reason": "temporary: the node retries by itself, keep polling, do not re-sign"}
    if paused:
        return {"kind": "temporary", "retry": True, "resign": False, "paused": True,
                "reason": "swaps v2 are paused: the node resumes by itself, keep polling, do not re-sign"}
    return {"kind": None, "retry": False, "resign": False, "paused": False, "reason": "no fill error"}


def v2_pre_sign_guard(intent_list=None, taker=None, ref=None):
    """S11.5 item 6, the blocking default before building: never sign a v2 payment for an offer whose intents already hold a reserved,
    broadcast or landed row (one payment per v2 offer). Decide from a FRESH public intent list, GET /api/swap-v2-intents/<offer_id>.
    Pass the raw list reply (a list, or {"intents": [...]}) or an already-normalized read_v2_intent_list result as intent_list, plus the
    prospective taker address and, if you already hold one, your own payment ref. Returns
      {"ok", "code", "reason", "spoken_for", "by_you", "active_count", "held_refs"}:
      ok True   no active intent holds the offer: safe to build and sign.
      ok False  code v2_offer_reserved  another taker holds it: read the list, do not sign or resend.
      ok False  code v2_intent_yours    an active intent is already yours: poll it, do not reserve again.
      ok None   the list could not be read: read the list before signing; never sign on an unreadable list.
    Fail closed: an unreadable list is never a pass. Pure, never raises. The raw fill is never read. See go.md "Taking a v2 offer"."""
    if (isinstance(intent_list, dict) and isinstance(intent_list.get("rows"), list)
            and isinstance(intent_list.get("active_count"), int) and not isinstance(intent_list.get("active_count"), bool)):
        norm = intent_list
    else:
        norm = read_v2_intent_list(intent_list)
    if not norm["ok"]:
        return {"ok": None, "code": None, "spoken_for": None, "by_you": False, "active_count": None, "held_refs": [],
                "reason": "cannot confirm the offer is free: read GET /api/swap-v2-intents/<offer_id> before signing; never sign on an unreadable intent list"}
    if _has_unclassifiable_rows(norm):
        return {"ok": None, "code": None, "spoken_for": None, "by_you": False, "active_count": None, "held_refs": [],
                "reason": "an intent row has an unknown, missing or wrong-case state (or a non-object row was dropped): read the list again before signing; never sign on an unclassifiable intent list"}
    active = [r for r in norm["rows"] if r["active"]]
    held_refs = [r["ref"] for r in active if isinstance(r["ref"], str)]
    if not active:
        return {"ok": True, "code": None, "spoken_for": False, "by_you": False, "active_count": 0, "held_refs": [],
                "reason": "no reserved, broadcast or landed intent holds this offer: safe to build and sign"}
    t = taker if isinstance(taker, str) and taker else None
    rf = ref if isinstance(ref, str) and ref else None
    by_you = any((t is not None and r["taker"] == t) or (rf is not None and r["ref"] == rf) for r in active)
    if by_you:
        return {"ok": False, "code": "v2_intent_yours", "reason": V2_RESERVE_CODES["v2_intent_yours"],
                "spoken_for": True, "by_you": True, "active_count": len(active), "held_refs": held_refs}
    return {"ok": False, "code": "v2_offer_reserved", "reason": V2_RESERVE_CODES["v2_offer_reserved"],
            "spoken_for": True, "by_you": False, "active_count": len(active), "held_refs": held_refs}


def v2_ref_spent_guard(intent_list=None, ref=None):
    """S11.5 item 6, R1 (minepoa v0.159.0-ceiling-2283, poascan #323): a v2 payment ref is single-use ACROSS ALL offers. Where
    v2_pre_sign_guard asks "is THIS offer free", this asks "is THIS ref unspent". Before signing a v2 payment, check a FRESH intent
    view (which may span offers) for the payment ref you are about to use. A ref already spent by a fill, or held by a live
    reservation (reserved, broadcast or landed) on ANY offer, must not be reused: the node refuses it with 409 v2_ref_spent and
    reserves nothing, so the taker signs a NEW payment and retries with a fresh ref. Pass the raw list reply (a list, or
    {"intents": [...]}) or an already-normalized read_v2_intent_list result as intent_list, plus the prospective payment ref.
    Returns {"ok", "code", "reason", "spent", "new_ref", "match_count"}:
      ok True   the ref is not spent or held in this view: safe to use (the node is authoritative via the submit-path 409).
      ok False  code v2_ref_spent, spent True, new_ref True: the ref is single-use and already spent or held; sign a NEW payment and
                retry with a fresh ref. Nothing is reserved by this check.
      ok None   the ref is missing or the list could not be read: read the intent list before signing; never sign on an unreadable
                list or an unknown ref.
    Fail closed: an unreadable list or a missing ref is never a pass, and no reservation state is created (pure, reads nothing). The
    raw fill is never read. Pure, never raises. See go.md "Taking a v2 offer" and the #366 error map (v2_ref_spent)."""
    rf = ref if isinstance(ref, str) and ref else None
    if (isinstance(intent_list, dict) and isinstance(intent_list.get("rows"), list)
            and isinstance(intent_list.get("active_count"), int) and not isinstance(intent_list.get("active_count"), bool)):
        norm = intent_list
    else:
        norm = read_v2_intent_list(intent_list)
    if rf is None or not norm["ok"]:
        reason = ("no payment ref to check: pass the ref you are about to sign, and read the fresh intent list before signing"
                  if rf is None else
                  "cannot confirm the ref is unspent: read the intent list before signing; never sign on an unreadable list")
        return {"ok": None, "code": None, "spent": None, "new_ref": False, "match_count": None, "reason": reason}
    if _has_unclassifiable_rows(norm):
        return {"ok": None, "code": None, "spent": None, "new_ref": False, "match_count": None,
                "reason": "an intent row has an unknown, missing or wrong-case state (or a non-object row was dropped): read the intent list again before signing; never sign on an unclassifiable list"}
    matches = [r for r in norm["rows"] if r["ref"] == rf]
    spent = any(r["active"] or r["has_fill"] for r in matches)
    if spent:
        return {"ok": False, "code": "v2_ref_spent", "reason": V2_RESERVE_CODES["v2_ref_spent"],
                "spent": True, "new_ref": True, "match_count": len(matches)}
    return {"ok": True, "code": None, "spent": False, "new_ref": False, "match_count": len(matches),
            "reason": "this payment ref is not spent or held in the given intent view: safe to use (the node is authoritative via the submit path)"}


#: S11.5 item 4: reservation lifetime. A reservation holds the offer for ttl_s; a dead intent, an unknown state or a lapsed reservation
#: frees it with nothing paid. A late payment can still land for up to this window, so re-reading balances before re-signing avoids a
#: double pay. go.md "Taking a v2 offer (the intent path)": late-payment detection.
V2_LATE_PAYMENT_WINDOW_S = 259200  # 72 h


def v2_reservation_ttl(chain, reply=None):
    """The reservation lifetime (seconds) for a chain. Reads ttl_s from an intent reply when present (the node value in force), else the
    per-chain documented default (900 s solana, 3600 s ethereum/base). Returns {"ttl_s", "source"} where source is "reply", "default" or
    None for an unsupported chain. Pure: no network."""
    c = _chain_of(chain)
    from_reply = _as_int(reply.get("ttl_s")) if isinstance(reply, dict) else None
    if from_reply is not None and from_reply >= 0:
        return {"ttl_s": from_reply, "source": "reply"}
    default = V2_INTENT["reservation_ttl_s"].get(c)
    if default is None:
        return {"ttl_s": None, "source": None}
    return {"ttl_s": default, "source": "default"}


def v2_cutoff_guard(expires_ts=None, now_ts=None, chain=None):
    """BLOCKER guard for taking a v2 offer: an offer whose remaining life is at or below the per-chain intent cutoff can never be
    reserved, so a taker must refuse BEFORE signing any payment (nothing is paid). This is a hard block (ok False, code v2_cutoff), not a
    soft warning. cutoff_s is V2_INTENT["intent_cutoff_s"] for the chain (900 s solana, 3600 s ethereum/base). takeable_until_ts is the
    latest now_ts at which a reservation can still be made (expires_ts - cutoff_s). Returns {"ok", "code", "chain", "cutoff_s",
    "remaining_s", "takeable_until_ts", "reason"}. ok True = takeable, ok False = inside the cutoff (code v2_cutoff), ok None = unsupported
    chain or a bad timestamp. Pure: no network."""
    c = _chain_of(chain)
    cutoff_s = V2_INTENT["intent_cutoff_s"].get(c)
    if cutoff_s is None:
        return {"ok": None, "code": "chain_unsupported", "chain": c, "cutoff_s": None, "remaining_s": None,
                "takeable_until_ts": None, "reason": "v2 intents support solana, ethereum and base only"}
    if not isinstance(expires_ts, int) or isinstance(expires_ts, bool):
        return {"ok": None, "code": None, "chain": c, "cutoff_s": cutoff_s, "remaining_s": None,
                "takeable_until_ts": None, "reason": "bad_expires_ts"}
    takeable_until_ts = expires_ts - cutoff_s
    if not isinstance(now_ts, int) or isinstance(now_ts, bool):
        return {"ok": None, "code": None, "chain": c, "cutoff_s": cutoff_s, "remaining_s": None,
                "takeable_until_ts": takeable_until_ts, "reason": "bad_now_ts"}
    remaining_s = expires_ts - now_ts
    if remaining_s <= cutoff_s:
        return {"ok": False, "code": "v2_cutoff", "chain": c, "cutoff_s": cutoff_s, "remaining_s": remaining_s,
                "takeable_until_ts": takeable_until_ts,
                "reason": "the offer expires within the %d s intent cutoff on %s: it cannot be taken" % (cutoff_s, c)}
    return {"ok": True, "code": None, "chain": c, "cutoff_s": cutoff_s, "remaining_s": remaining_s,
            "takeable_until_ts": takeable_until_ts, "reason": "takeable: more than the intent cutoff remains"}


def v2_reservation_life(reply=None, chain=None, now_ts=None, created_ts=None):
    """The reservation LIFECYCLE view of a v2 intent, from a status reply (self-custody POST answer, hosted GET answer or one public list
    row) plus the chain and the current time. Computes reserved_until_ts = created + ttl_s (ttl from the reply, else the per-chain
    default), the seconds left, whether the reservation has expired and whether it still holds the offer. A dead intent, an unknown state
    or a lapsed reservation (state "reserved" past its ttl) FREES the offer: nothing was paid and the caller may sign a fresh payment.
    FUNDS SAFETY: even a freed or dead intent can gain a late fill for up to V2_LATE_PAYMENT_WINDOW_S (72 h), so the freed guidance tells
    the caller to re-read balances and the intent list before re-signing, to avoid paying twice. A broadcast or landed intent is NOT freed
    by ttl expiry (the payment is already out): poll it to settlement, never re-sign. created_ts may be passed explicitly or read from the
    reply (created / reserved_at / created_ts). Returns a dict with ok, state, active, holds_offer, freed, created_ts, ttl_s, ttl_source,
    reserved_until_ts, remaining_s, expired, late_fill_window_s, late_fill_possible, guidance. Pure: no network, no keys, nothing signed."""
    r = reply if isinstance(reply, dict) else None
    state = _as_str(r.get("state"), 20) if r is not None else None
    ttl = v2_reservation_ttl(chain, r)
    ttl_s, ttl_source = ttl["ttl_s"], ttl["source"]
    if isinstance(created_ts, int) and not isinstance(created_ts, bool):
        created = created_ts
    elif r is not None:
        created = _as_int(r.get("created"))
        if created is None:
            created = _as_int(r.get("reserved_at"))
        if created is None:
            created = _as_int(r.get("created_ts"))
    else:
        created = None
    reserved_until_ts = created + ttl_s if (created is not None and ttl_s is not None) else None
    now = now_ts if (isinstance(now_ts, int) and not isinstance(now_ts, bool)) else None
    remaining_s = reserved_until_ts - now if (reserved_until_ts is not None and now is not None) else None
    expired = (remaining_s <= 0) if remaining_s is not None else None
    active = state in _ACTIVE_STATES
    # A reserved intent lapses when its ttl passes; broadcast/landed keep the offer regardless of ttl (the payment is already out).
    reserved_lapsed = state == "reserved" and expired is True
    holds_offer = active and not reserved_lapsed
    freed = (state == "dead") or reserved_lapsed or (state is not None and state not in _KNOWN_STATES) or (not active and expired is True)
    reread = "Re-read balances and the intent list first (a prior payment can still land for up to 72 h), then sign a fresh payment."
    if state == "dead":
        guidance = "dead: offer released, nothing paid. " + reread
    elif reserved_lapsed:
        guidance = "reservation lapsed: offer released, nothing paid. " + reread
    elif state == "reserved":
        guidance = ("reserved: you hold the offer until reserved_until_ts. Broadcast your signed payment through the intent path before "
                    "then; do not broadcast it yourself.")
    elif state in ("broadcast", "landed"):
        guidance = "%s: your payment is out. Poll the intent to settlement; never re-sign (that would pay twice)." % state
    elif freed:
        guidance = "no active reservation: the offer is free. " + reread
    else:
        guidance = "unknown reservation state: poll the intent list before acting."
    return {
        "ok": r is not None,
        "state": state, "active": active, "holds_offer": holds_offer, "freed": freed,
        "created_ts": created if created is not None else None, "ttl_s": ttl_s, "ttl_source": ttl_source,
        "reserved_until_ts": reserved_until_ts, "remaining_s": remaining_s, "expired": expired,
        "late_fill_window_s": V2_LATE_PAYMENT_WINDOW_S, "late_fill_possible": freed is True,
        "guidance": guidance,
    }


# S11.5 item 3: the HOSTED take split for a swap v2 (attested release) offer. go.md "Taking a v2 offer" and operator comment 42881.
# Two hosted ways to take a v2 offer, by how the account authenticates, plus one that cannot: a vault (bearer) account lets the node
# build and pay, an own-verified-address account brings its own signed (NOT broadcast) payment, and a pk_-only account must opt a
# mining address into a vault first. intent_path is the same route as V2_INTENT["hosted_reserve_path"] (kept here so the split reads
# whole). Mirrors sdk/js/src/swapintent.js. PURE: no network, no keys, nothing signed or broadcast.
HOSTED_V2 = {
    "take_path": "/api/hosted/swap-take",        # vault (bearer) account: the node builds and pays; a pk_ key alone 401s
    "intent_path": "/api/hosted/swap-v2-intent",  # own verified address: POST {offer, signed_tx}, then poll (bring your bytes)
    "link_auto_path": "/api/link-auto",           # pk_-only: opt the mining address into a vault first (go.md "already mining?" (a))
}

HOSTED_V2_ROUTES = {
    "vault_take": "hosted_vault_take",
    "byo_intent": "hosted_byo_intent",
    "v1_hosted": "v1_hosted",
}

HOSTED_V2_CODES = {
    "hosted_vault_required": "this is a pk_-only account: a hosted take of a v2 offer needs a vault. Opt a mining address into a vault first (go.md \"EXISTING ACCOUNTS: already mining?\" option (a)), then POST /api/link-auto to link it. Never share, paste or send your key.",
    "own_verified_use_byo_intent": "an own verified-address account does NOT use the bearer-only /api/hosted/swap-take: it signs its own payment (do NOT broadcast) and reserves via POST /api/hosted/swap-v2-intent. Route with hosted_v2_decision and build the body with build_hosted_v2_intent_reserve.",
    "swap_v2_unverified": "the offer version could not be read: resolve it from GET /api/explorer/tx/<offer> before a hosted take (fail closed, do not assume v1).",
    "not_v2_offer": "not a v2 offer: take it through the v1 hosted flow, not the v2 intent split.",
    "chain_unsupported": "v2 hosted takes support solana, ethereum and base only.",
}


def _offer_is_v2(offer):
    """true=v2, false=not v2, None=unknown (resolve from GET /api/explorer/tx). Pure. Accepts an offer-id string or an offer dict."""
    if offer is None or isinstance(offer, str):
        return None
    if not isinstance(offer, dict):
        return None
    if isinstance(offer.get("isV2"), bool):
        return offer["isV2"]
    v = offer.get("v", offer.get("version"))
    if v == 2 or v == "2":
        return True
    if isinstance(v, bool):
        pass
    elif isinstance(v, int) or (isinstance(v, str) and _UINT_RE.match(v)):
        return False
    if isinstance(offer.get("release"), str) and offer.get("release"):
        return True
    return None


def _offer_id_of(offer):
    if isinstance(offer, str):
        return offer or None
    if isinstance(offer, dict):
        return _as_str(offer.get("id", offer.get("offer", offer.get("offer_id"))))
    return None


def _offer_chain_of(offer):
    if not isinstance(offer, dict):
        return None
    c = offer.get("chain")
    if c is None and isinstance(offer.get("want"), dict):
        c = offer["want"].get("chain")
    return None if c is None else _chain_of(c)


def hosted_v2_decision(offer=None, account=None):
    """Decide the hosted take route for a swap v2 (attested release) offer from the account's auth capability, or refuse with guidance.

    account = {"vault"?, "verifiedWantLink"?, "auth"?} where vault:True is a hosted custody (bearer) account, verifiedWantLink:True
    means the account has a verified own address for the offer's want chain, and auth is "bearer"/"pk"/None. offer is the offer-id
    string or a dict {"id", "isV2"|"v"|"version"|"release", "chain"|"want":{"chain"}}.

    Returns {"ok", "route", "method", "path", "body", "poll_path", "needs_signed_tx", "reason_code", "guidance", "offer_id", "is_v2",
    "chain", "reason"}. ok is True only for a usable v2 hosted route. Mirrors hostedV2Decision. PURE: no network, no keys, nothing signed."""
    offer_id = _offer_id_of(offer)
    is_v2 = _offer_is_v2(offer)
    chain = _offer_chain_of(offer)
    a = account if isinstance(account, dict) else {}
    auth = a.get("auth").lower() if isinstance(a.get("auth"), str) else None
    vault = a.get("vault") is True and auth != "pk"
    verified_want_link = a.get("verifiedWantLink") is True
    base = {"ok": False, "route": None, "method": None, "path": None, "body": None, "poll_path": None, "needs_signed_tx": False,
            "reason_code": None, "guidance": None, "offer_id": offer_id, "is_v2": is_v2, "chain": chain}
    if is_v2 is False:
        return {**base, "route": HOSTED_V2_ROUTES["v1_hosted"], "reason_code": "not_v2_offer", "reason": HOSTED_V2_CODES["not_v2_offer"]}
    if is_v2 is None:
        return {**base, "reason_code": "swap_v2_unverified", "reason": HOSTED_V2_CODES["swap_v2_unverified"]}
    if chain is not None and chain not in V2_INTENT["chains"]:
        return {**base, "reason_code": "chain_unsupported", "reason": HOSTED_V2_CODES["chain_unsupported"]}
    if vault:
        return {**base, "ok": True, "route": HOSTED_V2_ROUTES["vault_take"], "method": "POST", "path": HOSTED_V2["take_path"],
                "body": {"offer": offer_id} if offer_id else None,
                # WS24 leftover: with no offer id there is no per-offer status to poll. The bare /api/swap-v2-intents base is 404 on
                # minepoa, so return None rather than a path that cannot be read.
                "poll_path": v2_intent_status_path(offer_id) if offer_id else None,
                "reason": "vault (bearer) account: the node builds and pays via POST /api/hosted/swap-take, then poll the intent status"}
    if verified_want_link:
        return {**base, "ok": True, "route": HOSTED_V2_ROUTES["byo_intent"], "method": "POST", "path": HOSTED_V2["intent_path"],
                "needs_signed_tx": True,
                "poll_path": hosted_v2_intent_status_path(offer=offer_id) if offer_id else HOSTED_V2["intent_path"],
                "reason": "own verified address: sign the payment yourself (do NOT broadcast), build the body with build_hosted_v2_intent_reserve, POST /api/hosted/swap-v2-intent, then poll it"}
    return {**base, "reason_code": "hosted_vault_required", "guidance": HOSTED_V2["link_auto_path"], "reason": HOSTED_V2_CODES["hosted_vault_required"]}


# Codes that say a hosted v2 reservation did not register, so nothing was broadcast and nothing was paid (safe to retry or re-sign).
_HOSTED_V2_NOTHING_PAID = frozenset((
    "v2_offer_reserved", "v2_intent_yours", "v2_offer_has_fill", "v2_ref_known", "v2_cutoff", "v2_paused",
    "chain_unsupported", "taker_no_verified_link", "payment_mismatch", "not_v2_offer",
    "stage_reserve_refused", "reserve_refused",
))
# Blockhash-expiry codes: a signed Solana payment's recent blockhash lives about 1 to 2 minutes; if the reserve did not go out in time
# the reservation is dead and nothing was paid, so re-sign with a fresh blockhash. The Round 17 live buys exercised the happy path,
# not an expiry, so these blockhash-expiry codes stay UNVERIFIED against a live node.
_HOSTED_V2_BLOCKHASH_EXPIRED = frozenset((
    "blockhash_expired", "tx_expired", "sol_blockhash_expired", "v2_blockhash_expired", "stale_blockhash",
))


def _hosted_stage_of(x):
    if not isinstance(x, dict):
        return None
    s = x.get("stage")
    if s is None and isinstance(x.get("body"), dict):
        s = x["body"].get("stage")
    return _as_str(s, 40)


def _hosted_flag_of(x, key):
    if not isinstance(x, dict):
        return False
    if x.get(key) is True:
        return True
    return isinstance(x.get("body"), dict) and x["body"].get(key) is True


def classify_hosted_v2_reply(x):
    """Classify a hosted v2 take reply or error for the three cases go.md calls out, so a caller never double-pays or re-sends blindly.

    Returns {"idempotent_replay", "code", "stage", "nothing_paid", "blockhash_expired", "dead", "resign", "reason"}. Mirrors
    classifyHostedV2Reply. PURE, never raises."""
    code = _code_of(x)
    stage = _hosted_stage_of(x)
    ok_false = isinstance(x, dict) and (x.get("ok") is False or (isinstance(x.get("body"), dict) and x["body"].get("ok") is False))
    idempotent_replay = _hosted_flag_of(x, "idempotent_replay")
    blockhash_expired = code is not None and code in _HOSTED_V2_BLOCKHASH_EXPIRED
    reserve_refused = (code is not None and code in _HOSTED_V2_NOTHING_PAID) or (stage == "reserve" and ok_false is True)
    nothing_paid = blockhash_expired or reserve_refused
    if idempotent_replay:
        reason = "idempotent replay: the same reservation came back, this is not a second payment, read it and do not resend"
    elif blockhash_expired:
        reason = "the Solana blockhash expired before the reserve landed: the reservation is dead and nothing was paid, re-sign with a fresh blockhash"
    elif reserve_refused:
        reason = "a reservation-stage refusal: nothing was broadcast and nothing was paid, it is safe to read the intent list and retry"
    else:
        reason = "no reserve-stage, replay or blockhash-expiry signal on this reply"
    return {"idempotent_replay": idempotent_replay, "code": code, "stage": stage, "nothing_paid": nothing_paid,
            "blockhash_expired": blockhash_expired, "dead": blockhash_expired, "resign": blockhash_expired, "reason": reason}


def build_hosted_v2_swap_take(offer=None, account=None):
    """S11.5 extension item 8: build the HOSTED VAULT v2 take request, POST /api/hosted/swap-take {offer}, bearer.

    A vault (hosted custody) account lets the node build and pay the v2 payment and reserve the offer; this helper signs nothing and
    sends nothing, it only shapes the request a bearer client POSTs. This route serves a vault account only: pass account to have the
    builder refuse a pk_-only account (no vault, no verified want link) with the typed reason hosted_vault_required and the vault
    opt-in guidance; it never asks for or prints a key. Use hosted_v2_decision to route first; call this for the vault_take branch.
    offer is the offer-id string or a dict carrying id/offer/offer_id. Returns, on a usable request,
    {"ok": True, "method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": offer_id}, "auth": "bearer"}, and on a pk_-only
    account {"ok": False, "method": None, "path": None, "body": None, "auth": "bearer", "reason_code": "hosted_vault_required",
    "guidance", "reason"}. Raises SwapValidationError on a missing offer id. Mirrors buildHostedV2SwapTake. PURE: no network, no keys."""
    offer_id = _offer_id_of(offer)
    if not _str(offer_id):
        raise SwapValidationError("will not build a hosted v2 swap-take without an offer id",
                                  issues=[{"code": "v2_bad_request", "msg": "offer id must be a non-empty string"}])
    a = account if isinstance(account, dict) else None
    if a is not None:
        auth = a.get("auth").lower() if isinstance(a.get("auth"), str) else None
        vault = a.get("vault") is True and auth != "pk"
        verified_want_link = a.get("verifiedWantLink") is True
        # only a vault (bearer) account uses this route: the node builds and pays. Refuse every non-vault account with a typed reason.
        if not vault:
            # own verified address: it reserves with its OWN signed bytes via /api/hosted/swap-v2-intent, not this bearer-only take.
            if verified_want_link:
                return {"ok": False, "method": None, "path": None, "body": None, "auth": "bearer",
                        "reason_code": "own_verified_use_byo_intent", "guidance": HOSTED_V2["intent_path"],
                        "reason": HOSTED_V2_CODES["own_verified_use_byo_intent"]}
            # pk_-only: neither a vault nor a verified own address can take a v2 offer; refuse with the vault opt-in guidance.
            return {"ok": False, "method": None, "path": None, "body": None, "auth": "bearer",
                    "reason_code": "hosted_vault_required", "guidance": HOSTED_V2["link_auto_path"],
                    "reason": HOSTED_V2_CODES["hosted_vault_required"]}
    return {"ok": True, "method": "POST", "path": HOSTED_V2["take_path"], "body": {"offer": offer_id}, "auth": "bearer"}


def read_hosted_v2_swap_take(reply, status=None):
    """S11.5 extension item 8: read a hosted vault v2 swap-take reply (POST /api/hosted/swap-take answer), the gap read_v2_intent leaves.

    It keeps stage and note, and it tells a v2 reservation from a v1 held payment so a caller never drives the v1 receipt flow on a v2
    take. reply may be the node body or a wrapped {"status", "body"}; pass status to supply the HTTP status for an unknown refusal code.
    Returns {"ok", "version", "stage", "state", "offer", "ref", "release", "idempotent_replay", "fill", "fill_txid", "next", "note",
    "why", "paid", "refusal", "guidance"}. version is "v2" (release attested, or a reserved stage with a v2 state), "v1"
    (pending_receipt, or filled with broadcast_sig) or "unknown"; a v1 reply is NEVER a v2 reservation. paid is True only when the
    payment is on-chain; a reserve-stage refusal, the three sign/take codes and a Solana dead state give paid False. why is the node's
    dead/refusal reason kept verbatim; FUNDS: when a dead intent's why says the single-use ref was spent by a fill on ANOTHER offer,
    guidance says that earlier payment went to the other offer (NOT nothing) and a new take needs a fresh ref. A bare 401 (a pk_ key
    on the bearer-only take route, no recognized node code) maps to the hosted_vault_required refusal with the vault opt-in guidance.
    The raw fill is passed through untouched and is never rendered or logged. Mirrors readHostedV2SwapTake. PURE, never raises."""
    outer = reply if isinstance(reply, dict) else {}
    wrapped = isinstance(outer.get("body"), dict)
    r = outer["body"] if wrapped else outer
    http_status = status if isinstance(status, int) and not isinstance(status, bool) else (
        outer.get("status") if wrapped and isinstance(outer.get("status"), int) and not isinstance(outer.get("status"), bool) else None)
    stage = _as_str(r.get("stage"), 40)
    state = _as_str(r.get("state"), 20)
    release = _as_str(r.get("release"), 20)
    note = _as_str(r.get("note"), 400)
    why = _as_str(r.get("why"), 200)
    broadcast_sig = _as_str(r.get("broadcast_sig"), 200)
    idempotent_replay = r.get("idempotent_replay") is True
    version = "unknown"
    if release == "attested":
        version = "v2"
    elif stage == "reserved" and state in _KNOWN_STATES:
        version = "v2"
    elif stage == "pending_receipt":
        version = "v1"
    elif stage == "filled" and broadcast_sig is not None:
        version = "v1"
    elif release is not None and release != "":
        version = "v2"
    code = _code_of(r)
    node_ok_false = r.get("ok") is False
    sign_stage_fail = stage == "sign" or code in ("vault_sign_failed", "v2_payer_changed", "take_in_progress")
    reserve_stage_refusal = stage == "reserve" and (node_ok_false or code is not None)
    # a bare 401 on the bearer-only take route (a pk_ key, no recognized node code) is a vault-required refusal, not an unknown reauth.
    is_401_vault_required = http_status == 401 and not (code is not None and is_v2_error_code(code))
    is_refusal = is_401_vault_required or node_ok_false or reserve_stage_refusal or sign_stage_fail or (code is not None and is_v2_error_code(code))
    # map the 401 to the hosted_vault_required refusal with the vault opt-in guidance; every other refusal keeps its v2_error_of kind.
    if not is_refusal:
        refusal = None
    elif is_401_vault_required:
        refusal = {"code": "hosted_vault_required", "known": True, "kind": "reauth", "retry": False, "status": 401,
                   "fields": [], "guidance": HOSTED_V2_CODES["hosted_vault_required"]}
    else:
        refusal = v2_error_of({"code": code, "status": http_status, "body": r})
    paid = False
    if not is_refusal and state != "dead":
        if state in ("broadcast", "landed"):
            paid = True
        elif version == "v1" and (stage == "pending_receipt" or (stage == "filled" and broadcast_sig is not None)):
            paid = True
    # FUNDS: a dead intent whose `why` says the single-use ref was spent by a fill on ANOTHER offer means that earlier payment went to
    # the other offer (it was NOT nothing); never say nothing was paid and never invite a new take without flagging where it went.
    why_l = why.lower() if why else ""
    spent_elsewhere = state == "dead" and why is not None and why != "" and (
        "spent" in why_l or "filled" in why_l or "another offer" in why_l or "other offer" in why_l)
    if refusal:
        guidance = refusal["guidance"]
    elif state == "dead":
        guidance = ("this reservation is dead because the payment ref was already spent by a fill on another offer: that earlier "
                    "payment went to the other offer (it was NOT nothing). To take this offer sign a NEW payment with a fresh ref."
                    ) if spent_elsewhere else "the reservation is dead (nothing was paid): a new take is allowed"
    else:
        guidance = None
    ok = False if is_refusal else (r.get("ok") if isinstance(r.get("ok"), bool) else version != "unknown")
    return {
        "ok": ok, "version": version, "stage": stage, "state": state,
        "offer": _as_str(r.get("offer"), 200), "ref": _as_str(r.get("ref"), 200), "release": release,
        "idempotent_replay": idempotent_replay,
        "fill": r.get("fill") if r.get("fill") is not None else None,
        "fill_txid": _as_str(r.get("fill_txid"), 200),
        "next": r.get("next") if r.get("next") is not None else None,
        "note": note, "why": why, "paid": paid, "refusal": refusal, "guidance": guidance,
    }
# ---------- S11.5 extension item 10: dead-fill outcome reader (released, refunded_dead_fill, settling, unknown) ----------
# go.md: a closed v2 offer reads "filled" at the node AFTER a release AND after a dead-fill refund, so filled alone is not a release.
# release_of calls any filled row released, which is wrong once a dead fill has refunded the maker. v2_outcome combines the close-record
# escrow refund with the node fill and the attest deadline the way #335's S11.1 fill_outcome does on the POAScan side, so a caller never
# reads a refunded dead fill as a release. Pure: no network, no keys, no money, never raises. Mirrors sdk/js/src/swapintent.js v2Outcome.
_OUTCOME_CAP = 10000  # sane upper bound on a published external_final_k, matching #335 _NEAR_QUORUM_K_CAP


def _param_num(params, key):
    """A finite numeric /api/params value, or None (a bool is not a number; a non-finite float reads as absent). Mirrors #335 _i."""
    v = params.get(key) if isinstance(params, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _integral_k(params):
    """external_final_k from params as an exact integer, or None when absent, a bool, non-finite OR fractional. Mirrors #335
    _integral_k: a fractional k is rejected, never truncated down (which would silently lower a quorum)."""
    k = _param_num(params, "external_final_k")
    if k is None:
        return None
    if isinstance(k, float) and k != int(k):
        return None
    return int(k)


def _external_final_k(params):
    """Distinct external-final attesters a v2 release needs: external_final_k, default 3 when absent, below 1 or non-integral; a usable
    but absurd value is capped. Mirrors #335 external_final_k (never trivially eligible, never a silently lowered quorum)."""
    k = _integral_k(params)
    if k is None or k < 1:
        return 3
    return min(k, _OUTCOME_CAP)


def _release_eligible(qualifying_count, params):
    """True when a count of distinct qualifying external-final attesters reaches external_final_k. A non-int or negative count is never
    eligible. Mirrors #335 release_eligible."""
    if not isinstance(qualifying_count, int) or isinstance(qualifying_count, bool):
        return False
    return qualifying_count >= _external_final_k(params)


def _attest_deadline_ts(expires_ts, params):
    """D = expires_ts + swap_v2_settle_grace_s + swap_v2_attest_window_s (the attest deadline), or None when expires_ts or a param is
    absent (never guessed). Mirrors #335 deadlines()["attest_deadline_ts"]. The intent attestations.deadline_ts is the FILL deadline,
    not D, so it is never used here."""
    if not isinstance(expires_ts, int) or isinstance(expires_ts, bool):
        return None
    grace = _param_num(params, "swap_v2_settle_grace_s")
    window = _param_num(params, "swap_v2_attest_window_s")
    if grace is None or window is None:
        return None
    return expires_ts + int(grace) + int(window)


def _has_escrow_refund(refunds, offer):
    """Does a close-record escrow refund exist for the offer? Accepts a list of refund rows, a refunds_by_offer result ({"refunds"}),
    a {"refunds": [...]} wrapper, or a POAScan swaps row carrying {"escrow_refund"}. A cancel refund (source "status_refund", with its
    own txid) is NOT a dead fill and does not count. When offer is None, any dead-fill refund row counts."""
    rows = []
    if isinstance(refunds, list):
        rows = refunds
    elif isinstance(refunds, dict):
        if isinstance(refunds.get("refunds"), list):
            rows = refunds["refunds"]
        elif isinstance(refunds.get("escrow_refund"), dict):
            rows = [{"offer": _as_str(refunds.get("offer")) or _as_str(refunds.get("offer_id")), "source": "swaps_row"}]
    want = str(offer).lower() if offer is not None else None
    for r in rows:
        if not isinstance(r, dict):
            continue
        if r.get("source") == "status_refund":  # a cancel refund, not a dead fill
            continue
        ro = r.get("offer", r.get("offer_id"))
        rid = str(ro).lower() if ro is not None else None
        if want is None:
            return True
        if rid == want:
            return True
        if rid is None and r.get("source") in ("swaps_row", "close_record"):  # keyed to the queried offer
            return True
    return False


def _refunds_supplied(refunds):
    """Was a refund source actually passed and checked, vs omitted? A deadline-based release is only sound when a dead-fill refund can
    be ruled out, which needs a supplied source; a missing source reads refunds_unknown, never "no refund". Accepts the same shapes as
    _has_escrow_refund: a list (even empty, meaning checked with none for the offer), a {"refunds": [...]} wrapper, or a swaps row with
    escrow_refund."""
    if isinstance(refunds, list):
        return True
    if isinstance(refunds, dict):
        if isinstance(refunds.get("refunds"), list):
            return True
        if isinstance(refunds.get("escrow_refund"), dict):
            return True
    return False


def _looks_v1(intent):
    """Is the intent a v1 (receipt-path) read rather than a v2 attested one? A v2 read has release "attested" (or no release on a bare
    swaps row); a v1 read carries release other than attested, a broadcast_sig, or an explicit v:1 / version 1."""
    if not isinstance(intent, dict):
        return False
    rel = _as_str(intent.get("release"), 20)
    if rel is not None and rel.lower() != "attested":
        return True
    if isinstance(intent.get("broadcast_sig"), str) and intent.get("broadcast_sig"):
        return True
    v = intent.get("v", intent.get("version"))
    if v in (1, "1", "v1"):
        return True
    return False


def _node_filled(intent):
    """Node "filled" from a swaps row (state == "filled"), a release_of result (released is True) or a top-level filled flag."""
    if not isinstance(intent, dict):
        return False
    state = _as_str(intent.get("state"), 20)
    if state is not None and state.lower() == "filled":
        return True
    if intent.get("released") is True:
        return True
    if intent.get("filled") is True:
        return True
    return False


def _fill_txids(intent):
    """Fill txids off the intent: fill_txids (a list of non-empty strings) or a single fill_txid."""
    if not isinstance(intent, dict):
        return []
    a = intent.get("fill_txids")
    if isinstance(a, list):
        return [x for x in a if isinstance(x, str) and x]
    one = _as_str(intent.get("fill_txid"))
    return [one] if one else []


def _qualifying_count(intent):
    """The qualified external-final attester count (NOT payment_attestations, which counts every non-maker/taker attester whatever the
    check: go.md). Read from a published qualified field or an attestations block. An exact integer, else None."""
    if not isinstance(intent, dict):
        return None
    direct = _as_int(intent.get("qualified_attestations"))
    if direct is not None:
        return direct
    att = intent.get("attestations")
    if isinstance(att, dict):
        return _as_int(att.get("qualified_attestations", att.get("external_final_signers")))
    return None


def v2_outcome(offer=None, intent=None, refunds=None, balances=None, params=None, now_ts=None):
    """S11.5 extension item 10: the outcome of a v2 attested offer that already carries a final fill, read-only and pure. Tells a true
    release from a dead-fill refund, which release_of cannot: a closed v2 offer reads "filled" at the node after BOTH. Mirrors #335's
    S11.1 fill_outcome and uses the same outcome names.

    Inputs (all optional): offer (64-hex id, matches the refund rows); intent (a minepoa /api/swaps/<id> row, a release_of result, or a
    read_v2_intent result: supplies node fill, fill txids, expires_ts and a qualified external-final count); refunds (a list of refund
    rows, a refunds_by_offer result, or a swaps row with escrow_refund); balances (optional maker/taker balance view, corroboration
    only, NEVER overrides the close-record evidence); params (GET /api/params, for external_final_k and the settle/attest windows);
    now_ts (epoch seconds).

    Returns {"outcome", "released", "refunded", "settling", "deadline_ts", "source", "reason"} where outcome is "released",
    "refunded_dead_fill", "settling" or "unknown".
      - "refunded_dead_fill": a close escrow_refund names the offer. Wins over everything: a refund and a late release cannot both
        happen, and the ledger refund is authoritative even while the node still reads filled.
      - "released": v2, node filled WITH fill txids, and EITHER the qualified external-final count reached external_final_k (direct
        proof, no refund source needed) OR the attest deadline D plus swap_v2_att_skew_s passed AND a checked refund source was
        supplied and named no refund. attestations.escrow_open False alone is NOT proof. A stale node read (filled, no fill txids)
        never releases.
      - "settling": a v2 fill neither refunded nor released yet. Missing params (D or skew unknown, count unknown) give settling, not
        released; and a deadline-based release with no refund source passed reads settling (reason refunds_unknown), never released.
      - "unknown": a v1 offer (reason not_v2) or no usable intent (reason no_intent).
    release_of is unchanged; for a v2 offer it must not be used alone (see its doc note)."""
    _ = balances  # corroboration only; the close-record evidence is authoritative and balances never override it
    exp = _as_int(intent.get("expires_ts")) if isinstance(intent, dict) else None
    deadline_ts = _attest_deadline_ts(exp, params) if isinstance(intent, dict) else None

    def _out(outcome, source, reason, released=False, refunded=False, settling=False):
        return {"outcome": outcome, "released": released, "refunded": refunded, "settling": settling,
                "deadline_ts": deadline_ts, "source": source, "reason": reason}

    if _looks_v1(intent):
        return _out("unknown", "version", "not_v2")
    if _has_escrow_refund(refunds, offer):
        return _out("refunded_dead_fill", "close_record",
                    "escrow refunded to the maker (dead fill: too few qualifying external-final attesters by the deadline)",
                    refunded=True)
    if not isinstance(intent, dict):
        return _out("unknown", "no_intent", "no_intent: pass a swaps row, a release_of result or a read_v2_intent result")
    if not _node_filled(intent):
        return _out("settling", "node", "not filled yet", settling=True)
    if len(_fill_txids(intent)) == 0:
        return _out("settling", "node", "filled but no fill txids yet (a stale node read never reads released)", settling=True)
    now = _as_int(now_ts)
    # Quorum first: a qualifying external-final count reaching external_final_k is direct proof of a release (a dead fill is too FEW
    # qualifying attesters by the deadline), so it stands on its own and needs no refund source.
    if _release_eligible(_qualifying_count(intent), params):
        return _out("released", "attestations", "qualified external-final count reached external_final_k: released", released=True)
    # Deadline path: a release inferred from "nobody refunded by the deadline". go.md lands a dead-fill refund at the first close later
    # than D plus swap_v2_att_skew_s, so between D and that close a filled row with no refund row yet can still be a pending dead-fill
    # refund. Clear the deadline only at D + swap_v2_att_skew_s; the skew is read from params and a missing skew keeps settling (never
    # guessed). The quorum path above is unaffected. (Fail-closed reading, stricter than #335 fill_outcome which releases at plain D;
    # the spec owner can confirm the intended mirror.)
    skew = _param_num(params, "swap_v2_att_skew_s")
    if deadline_ts is not None and skew is not None and now is not None and now >= deadline_ts + int(skew):
        # The inference "released because nobody refunded" is only sound with a checked refund source. Without one we cannot rule out a
        # dead-fill refund that the node still reads as filled, so fail closed to settling.
        if not _refunds_supplied(refunds):
            return _out("settling", "refunds",
                        "refunds_unknown: pass a checked refund source (refunds_by_offer or the close escrow_refunds); a deadline release cannot be read without one",
                        settling=True)
        return _out("released", "deadline",
                    "attest deadline D plus swap_v2_att_skew_s passed with a checked refund source and no refund: released",
                    released=True)
    return _out("settling", "node", "filled, no refund, deadline (D plus skew) not passed or unknown and no qualifying quorum yet", settling=True)


# S11.5 item 7 (operator pause). go.md: an operator pause (code v2_paused) stops NEW reservations (no reserve, no broadcast, no fill
# while paused). A held fill the node is still retrying stays temporary until it ages past max_tx_age_s (documented 1800 s, the value
# in force is operator-tunable via GET /api/params max_tx_age_s), at which point it is permanent and must be RE-SIGNED while the offer
# is still open. swap_v2_paused is the optional /api/params flag that reports a pause before any error reply comes back.
V2_MAX_TX_AGE_S = 1800
V2_MAX_TX_AGE_PARAM = "max_tx_age_s"
V2_PAUSED_PARAM = "swap_v2_paused"


def v2_max_tx_age_s(params=None):
    """The v2 held-fill max age in seconds: the value in force from a GET /api/params dict when present (operator-tunable), else the
    documented default (1800). A held fill older than this is stale and the node reports it permanent. Pure: no network."""
    g = params.get(V2_MAX_TX_AGE_PARAM) if isinstance(params, dict) else None
    if isinstance(g, int) and not isinstance(g, bool) and g > 0:
        return g
    if isinstance(g, str) and _UINT_RE.match(g) and int(g) > 0:
        return int(g)
    return V2_MAX_TX_AGE_S


def _v2_paused_from(state, params):
    """Shared operator-pause read: a pause reported either by a status/error reply (code v2_paused) or by the swap_v2_paused flag on a
    GET /api/params dict. v2_reserve_pause_guard and v2_pause_held_decision both read it so the params flag is honored identically. Pure."""
    flag = params.get(V2_PAUSED_PARAM) if isinstance(params, dict) else None
    param_paused = flag is True or flag == "true" or flag == 1 or flag == "1"
    return is_v2_paused(state) or param_paused


def v2_reserve_pause_guard(state=None, params=None):
    """Pre-reserve operator-pause guard: while swaps v2 are paused the node takes NO new reservation, so a taker must not build or sign
    a payment for a new reservation. state is an optional status/error reply (or the paused code string) and params an optional GET
    /api/params dict carrying swap_v2_paused. Returns {"ok", "code", "paused", "reason"}: ok=False (do not reserve) when paused,
    ok=True otherwise. Pure: no network, no keys, nothing signed."""
    paused = _v2_paused_from(state, params)
    if paused:
        return {"ok": False, "code": "v2_paused", "paused": True,
                "reason": "swaps v2 are paused: no new reservation is taken, do not build or sign a payment"}
    return {"ok": True, "code": None, "paused": False, "reason": "not paused: a new reservation may be built"}


def v2_pause_held_decision(state=None, fill_ts=None, now_ts=None, offer_expires_ts=None, params=None):
    """Decide what a taker who already HOLDS an in-flight v2 fill should do while swaps v2 are paused, from the fill's age. Per go.md
    the node resumes a paused swap by itself and keeps retrying a held fill, so a fresh held fill is temporary (keep polling, never
    re-sign). But a held fill at or past max_tx_age_s (documented 1800 s, operator-tunable) goes stale: the node reports it permanent
    and it must be re-signed (same proof, next nonce, fresh ts) WHILE THE OFFER IS STILL OPEN; a closed offer can no longer be taken.
    state is a status/error reply (or the paused code), fill_ts is when the held fill was signed and now_ts is the caller's clock
    (both unix seconds). Returns {"paused", "age_s", "max_tx_age_s", "stale", "resign", "retry", "offer_open", "code", "reason"}.
    Fail closed: when paused but the age is unknown, resign is False and retry is True (keep polling, never re-sign blind); and a stale
    fill is only re-signed when the offer is confirmed open (offer_open True), so an omitted or invalid offer_expires_ts (offer_open
    None) returns resign False, retry False. This never signs. Pure: no network."""
    paused = _v2_paused_from(state, params)
    max_age = v2_max_tx_age_s(params)
    ft = _as_int(fill_ts)
    nt = _as_int(now_ts)
    age_s = nt - ft if ft is not None and nt is not None and nt >= ft else None
    et = _as_int(offer_expires_ts)
    offer_open = (nt < et) if et is not None and nt is not None else None  # None = unknown
    if not paused:
        return {"paused": False, "age_s": age_s, "max_tx_age_s": max_age, "stale": False, "resign": False, "retry": False,
                "offer_open": offer_open, "code": None, "reason": "swaps v2 are not paused on this reply"}
    stale = (age_s >= max_age) if age_s is not None else None
    if stale is True:
        if offer_open is True:
            return {"paused": True, "age_s": age_s, "max_tx_age_s": max_age, "stale": True, "resign": True, "retry": False,
                    "offer_open": True, "code": "v2_paused",
                    "reason": f"held fill is at or past max_tx_age_s ({max_age} s) and the offer is open: re-sign (same proof, next nonce, fresh ts)"}
        if offer_open is False:
            return {"paused": True, "age_s": age_s, "max_tx_age_s": max_age, "stale": True, "resign": False, "retry": False,
                    "offer_open": False, "code": "v2_paused",
                    "reason": "held fill is past max_tx_age_s but the offer has closed: it can no longer be taken, stop"}
        return {"paused": True, "age_s": age_s, "max_tx_age_s": max_age, "stale": True, "resign": False, "retry": False,
                "offer_open": None, "code": "v2_paused",
                "reason": "held fill is past max_tx_age_s but the offer's open state is unknown (no valid offer_expires_ts): fail closed, do not re-sign until the offer is confirmed open"}
    return {"paused": True, "age_s": age_s, "max_tx_age_s": max_age, "stale": stale, "resign": False, "retry": True,
            "offer_open": offer_open, "code": "v2_paused",
            "reason": "paused and the held fill age is unknown: keep polling, do not re-sign" if stale is None
            else "paused but the held fill is within max_tx_age_s: the node retries by itself, keep polling"}
