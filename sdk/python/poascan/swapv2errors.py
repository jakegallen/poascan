"""Swap v2 node error map (S11.5 item 1). Pure and read-only: no network, no key, no money, no broadcast. Takes a node
error (a PoascanError, a parsed error body, or a bare code string) and sorts a known swap v2 refusal code into a typed
descriptor the caller routes on, carrying only the code's own safe fields (min_want and chain, min_give, cancel_after_ts,
next_nonce). An unknown code passes through with a kind derived from the HTTP status, never from the node's untrusted
message. This maps codes to intent; it never decides to send, retry or sign anything on its own."""
import math
import re

from .errors import clean_text

# The largest integer both SDKs represent exactly (2**53 - 1). A count field (ts, nonce) beyond this is dropped on both
# sides so JS (which cannot hold it in a Number without loss) and Python never disagree on the carried value.
_MAX_SAFE_INT = 9007199254740991

# The SDK's own routing vocabulary for a v2 error, independent of the HTTP status:
#   hard      the request is wrong as sent; fix it, do not resend as is.
#   resign    the signed envelope is stale or wrong (ts, nonce or signature); re-sign with the same proof and resend.
#   conflict  a write for this offer is already in flight or the state forbids it now; read state, do not resend.
#   reserved  another taker holds the offer; wait for the reservation to end, nothing was paid.
#   mine      the caller's own intent already holds the offer; read it, do not open a second.
#   paused    the operator paused v2; new reservations are refused; wait, do not loop.
#   retryable safe to try again as sent (the node reports a transient internal failure).
#   reauth    the credential was refused; get a fresh one from the owner.
V2_ERROR_KINDS = ("hard", "resign", "conflict", "reserved", "mine", "paused", "retryable", "reauth")

# code -> {kind, retry, fields, guidance}. retry is True only when the node itself reports a transient, safe-to-resend
# failure. fields is the tuple of the code's own extra fields this map surfaces. guidance is a fixed, link-free sentence
# (never the node's message). Codes and their carried fields are from minepoa go.md "SWAPS v2" and the S11 audit; the exact
# field names the node sends are UNVERIFIED and read by presence (a missing field is simply absent).
V2_ERROR_CODES = {
    "v2_fill_node_only":      {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the node writes the v2 fill: take through the intent path and never build or broadcast a fill yourself"},
    "v2_offer_needs_v2_fill": {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this offer needs a v2 fill, which this SDK version does not build; take through the node intent path"},
    "v2_want_below_min":      {"kind": "hard",      "retry": False, "fields": ("min_want", "chain"),    "guidance": "the want is below the chain minimum; raise it to at least min_want"},
    "v2_cancel_in_grace":     {"kind": "conflict",  "retry": False, "fields": ("cancel_after_ts",),     "guidance": "a v2 offer cannot be cancelled during the settle grace; wait until cancel_after_ts"},
    "v2_paused":              {"kind": "paused",    "retry": False, "fields": (),                       "guidance": "v2 is paused: new reservations are refused; wait for the operator, do not loop"},
    "v2_release_without_v":   {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "a release was sent without v=2; rebuild the offer as v2"},
    "v2_bad_request":         {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the v2 request was rejected; fix the request, do not resend as is"},
    "stale_ts":               {"kind": "resign",    "retry": False, "fields": (),                       "guidance": "the signed timestamp is stale; re-sign with a fresh ts and the same proof"},
    "bad_nonce":              {"kind": "resign",    "retry": False, "fields": ("next_nonce",),          "guidance": "the nonce was rejected; re-sign with next_nonce"},
    "bad_sig":                {"kind": "resign",    "retry": False, "fields": (),                       "guidance": "the signature was rejected; re-sign the envelope"},
    "v2_pending_payment":     {"kind": "conflict",  "retry": False, "fields": (),                       "guidance": "a payment is already pending for this offer; read state before acting"},
    "v2_payer_changed":       {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the payer address changed; re-sign from the same address that reserved the offer"},
    "take_in_progress":       {"kind": "conflict",  "retry": False, "fields": (),                       "guidance": "a take is already in progress for this offer; read state, do not resend"},
    "vault_sign_failed":      {"kind": "retryable", "retry": True,  "fields": (),                       "guidance": "the vault signer failed; safe to retry as sent"},
    "v2_offer_reserved":      {"kind": "reserved",  "retry": False, "fields": (),                       "guidance": "another taker holds this offer; wait for the reservation to end, nothing was paid"},
    "v2_intent_yours":        {"kind": "mine",      "retry": False, "fields": (),                       "guidance": "your own intent already holds this offer; read it, do not open a second"},
    "v2_ref_spent":           {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this payment ref is single-use and is already spent by a fill or held by a live reservation on another offer; nothing was reserved or broadcast, sign a new payment and retry with the new ref"},
    "v2_give_below_min":      {"kind": "hard",      "retry": False, "fields": ("min_give",),            "guidance": "a new v2 offer must give at least min_give; raise the give before signing (existing offers are not re-checked)"},
    # S11.5 item 11: the go.md "SWAPS v2" door codes 0.9.1 still passed through as unknown. All carry no field and never retry.
    # Reservation table doors:
    "not_v2_offer":           {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this is not an open v2 offer; take v1 offers through the v1 flow"},
    "taker_no_verified_link": {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "you have no verified link for the want chain; link first, then reserve"},
    "payment_mismatch":       {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the signed payment does not pay want exactly or is not from your verified address; nothing was reserved, re-sign a correct payment"},
    "chain_unsupported":      {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "v2 intents support solana, ethereum and base only; this chain is unsupported"},
    "v2_offer_has_fill":      {"kind": "conflict",  "retry": False, "fields": (),                       "guidance": "this offer already has a fill awaiting attestation; never pay again, read the intent state"},
    "v2_ref_known":           {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this payment ref was already used on this offer; sign a new payment with a fresh ref"},
    "v2_cutoff":              {"kind": "conflict",  "retry": False, "fields": (),                       "guidance": "the offer expires within the intent cutoff and cannot be taken; pick another offer"},
    "v2_no_intent":           {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "no such intent of yours on this offer; nothing is reserved"},
    # Offer door:
    "v2_unknown_version":     {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the offer version is not recognized; rebuild the offer as v2"},
    "v2_inactive":            {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this v2 offer is not active; it cannot be taken"},
    # Fill doors (the node writes the fill; keep polling the intent):
    "v2_unregistered_ref":    {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the node has not registered this ref yet; the node writes the fill, keep polling the intent"},
    "v2_ref_other_taker":     {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "this ref belongs to another taker's intent; sign your own payment with a fresh ref"},
    "v2_not_landed":          {"kind": "hard",      "retry": False, "fields": (),                       "guidance": "the payment has not landed yet; the node writes the fill, keep polling the intent"},
}

# fullmatch (not match) everywhere below: Python's "$" also matches just before a trailing newline, so match() would
# accept "v2_offer_reserved\n" as a code where JS (whose "$" anchors only at end of input) returns null. fullmatch anchors
# both ends and rejects the trailing newline, keeping the two SDKs in parity.
_CODE_RE = re.compile(r"[a-z0-9_]{3,40}")
# [0-9] not \d, and a fixed ASCII trim set (space, tab, CR, LF), so a resign field parses identically in both SDKs:
# Python \d would accept Unicode digits (٣) and str.strip() strips Unicode/C0 whitespace (\x1c) that JS's ASCII \d and
# String.trim() do not, while JS trim() strips the BOM (﻿) that Python str.strip() keeps. Pinning both to ASCII
# removes every such divergence (a next_nonce or cancel_after_ts must never differ between SDKs).
_INT_RE = re.compile(r"^-?[0-9]{1,19}$")
_INT_WS = " \t\r\n"


def _kind_for_status(status):
    """kind for an unrecognized code, from the HTTP status alone (never the node message). Mirrors classify_error."""
    if status == 401:
        return "reauth"
    if status == 409:
        return "conflict"
    if status in (429, 503):
        return "retryable"
    if isinstance(status, int) and status >= 500:
        return "retryable"
    return "hard"


def _as_int(v):
    """A whole integer from an int or an all-digit string, within the range both SDKs represent exactly, else None. No
    float: a ts or nonce is a count. A value beyond +/-(2**53 - 1) is dropped so JS and Python agree (JS Number cannot
    hold it without loss, so a resign must never carry a silently rounded next_nonce)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and _INT_RE.match(v.strip(_INT_WS)):
        n = int(v.strip(_INT_WS))
    else:
        return None
    return n if -_MAX_SAFE_INT <= n <= _MAX_SAFE_INT else None


def _as_amount(v):
    """min_want/min_give is money and must arrive as a string. A string is cleaned and kept. An integer-valued number
    within the safe integer range is accepted and written as plain integer digits (so 1e16 is "10000000000000000",
    matching JS, never "1e+16"). Any other number (fractional, nan, inf, or an integer outside +/-(2**53 - 1)) is dropped:
    above the safe range a JSON number is already rounded at parse in JS, so only a string can carry a large amount
    without loss and the two SDKs agree. A money field is thus never lossy, exponential or non-finite."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        return clean_text(v, 40)
    if isinstance(v, int):
        return str(v) if abs(v) <= _MAX_SAFE_INT else None
    if isinstance(v, float):
        if math.isfinite(v) and v.is_integer() and abs(v) <= _MAX_SAFE_INT:
            return str(int(v))
        return None
    return None


def _read_field(name, body):
    raw = body.get(name) if isinstance(body, dict) else None
    if raw is None:
        return (False, None)
    if name in ("min_want", "min_give"):
        v = _as_amount(raw)
    elif name in ("cancel_after_ts", "next_nonce"):
        v = _as_int(raw)
    elif name == "chain":
        v = clean_text(raw, 20) if isinstance(raw, str) else None
    else:
        v = None
    return (v is not None, v)


def _as_status(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _unpack(e):
    """Pull (code, status, body) from a PoascanError, a parsed error body dict, or a bare code string."""
    if isinstance(e, str):
        return (e if _CODE_RE.fullmatch(e) else None, None, {})
    if isinstance(e, dict):
        status = _as_status(e.get("status"))
        # A parsed error may carry its fields under a nested "body" (as JS reads e.body); prefer it when present.
        body = e["body"] if isinstance(e.get("body"), dict) else e
        code = e.get("code") if isinstance(e.get("code"), str) and e.get("code") else None
    elif hasattr(e, "code") or hasattr(e, "status") or hasattr(e, "body"):
        body = e.body if isinstance(getattr(e, "body", None), dict) else {}
        status = _as_status(getattr(e, "status", None))
        code = getattr(e, "code", None)
        if not (isinstance(code, str) and code):
            code = None
    else:
        return (None, None, {})
    if not code and isinstance(body.get("code"), str) and body.get("code"):
        code = body["code"]
    if not code and isinstance(body.get("error"), str) and _CODE_RE.fullmatch(body["error"]):
        code = body["error"]
    # Never carry an unbounded or mis-shaped code from the untrusted body; an unrecognized one routes by status instead.
    if code is not None and not _CODE_RE.fullmatch(code):
        code = None
    return (code, status, body)


def v2_error_of(e):
    """Sort a node error into a typed swap v2 descriptor:
        {"code", "known", "kind", "retry", "status", "fields", "guidance"}
    known is True for a recognized v2 code (kind, retry and guidance come from V2_ERROR_CODES, fields carries only that
    code's own fields when present). For an unknown code known is False, kind comes from the HTTP status, retry is True
    only when that kind is "retryable", fields is empty and guidance is a fixed sentence. Pure: it reads, it never acts."""
    code, status, body = _unpack(e)
    spec = V2_ERROR_CODES.get(code) if code else None
    if spec:
        fields = {}
        for name in spec["fields"]:
            present, v = _read_field(name, body)
            if present:
                fields[name] = v
        return {"code": code, "known": True, "kind": spec["kind"], "retry": spec["retry"],
                "status": status, "fields": fields, "guidance": spec["guidance"]}
    kind = _kind_for_status(status)
    return {"code": code, "known": False, "kind": kind, "retry": kind == "retryable", "status": status,
            "fields": {}, "guidance": "unrecognized swap v2 error code: route by status and read state before any resend"}


def is_v2_error_code(code):
    """True when a code is a recognized swap v2 error code."""
    return isinstance(code, str) and code in V2_ERROR_CODES
