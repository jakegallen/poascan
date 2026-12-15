"""S9 part 2 (unreleased): pure, offline helpers for the swap v2 (attested release) INTENT PATH, the only way a v2 offer is taken.

The SDK holds no keys and signs nothing here either: the caller hands in an already-signed, NOT-broadcast fill (self-custody) or
signed payment bytes (hosted bring-your-own), and these helpers only shape the request the node reserves and read the intent status
the node returns. No network and no broadcast in this module: every function is a pure transform a client layer sends. Never submit a
v2 fill directly and never broadcast a v2 payment yourself: a payment made outside the intent path cannot release any v2 escrow and
PoA cannot reverse it. Mirrors sdk/js/src/swapintent.js. See go.md "Taking a v2 offer (the intent path)"."""
import re
from urllib.parse import quote, urlencode

from .errors import SwapValidationError
from .swapguard import validate_swap_ask, validate_swap_offer

__all__ = ["V2_INTENT", "V2_RESERVE_CODES", "is_v2_paused", "v2_min_want", "validate_v2_offer", "v2_cancel_guard",
           "validate_v2_fill", "build_v2_intent_reserve", "build_hosted_v2_intent_reserve", "v2_intent_status_path",
           "hosted_v2_intent_status_path", "read_v2_intent", "read_v2_intent_list", "classify_v2_fill_error",
           "HOSTED_V2", "HOSTED_V2_ROUTES", "HOSTED_V2_CODES", "hosted_v2_decision", "classify_hosted_v2_reply"]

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
    "v2_cutoff": "the offer expires within the intent cutoff (900 s solana, 3600 s ethereum/base): cannot be taken",
    "v2_no_intent": "(status call) no such intent of yours",
    "v2_paused": "swaps v2 are paused: no new reservation is taken",
}

_INT_RE = re.compile(r"^-?\d+$")
_UINT_RE = re.compile(r"^\d+$")


def _chain_of(c):
    return str(c if c is not None else "").lower()


def _str(v):
    return v if isinstance(v, str) else None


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
    source = None
    if isinstance(params, dict):
        for key in V2_INTENT["min_want_param_keys"]:
            v = params.get(key)
            raw = v.get(c) if isinstance(v, dict) else v
            if isinstance(raw, str):
                amount, source = raw, "params"
                break
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                amount, source = str(raw), "params"
                break
    if amount is None:
        amount, source = V2_INTENT["min_want"][c], "default"
    parsed = validate_swap_ask(chain=c, asset=asset, amount=amount)
    return {"chain": c, "asset": asset, "amount": amount, "units": parsed["units"] if parsed["ok"] else None, "source": source}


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
    if c not in V2_INTENT["chains"]:
        push("chain_unsupported", "v2 offers support solana, ethereum and base only")
    else:
        want_asset = str(w.get("asset") or "").upper()
        if want_asset and want_asset != minw["asset"]:
            push("v2_non_native_want", f"a v2 offer must want native {minw['asset']} on {c}")
        ask_now = validate_swap_ask(chain=c, asset=w.get("asset"), amount=w.get("amount"))
        if ask_now["ok"] and minw["units"] is not None and ask_now["units"] < minw["units"]:
            push("v2_want_below_min", f"want is below the v2 minimum of {minw['amount']} {minw['asset']} on {c} ({minw['source']})")
    return {"ok": len(issues) == 0, "issues": issues, "min_want": minw}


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
    """The HOSTED status path for your own intent: GET /api/hosted/swap-v2-intent?offer=&ref=. Returns the relative path with query. Pure."""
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
    for x in arr:
        if not isinstance(x, dict):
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
    return {"ok": ok, "rows": rows, "active_count": active_count, "spoken_for": active_count > 0}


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
    "swap_v2_unverified": "the offer version could not be read: resolve it from GET /api/tx/<offer> before a hosted take (fail closed, do not assume v1).",
    "not_v2_offer": "not a v2 offer: take it through the v1 hosted flow, not the v2 intent split.",
    "chain_unsupported": "v2 hosted takes support solana, ethereum and base only.",
}


def _offer_is_v2(offer):
    """true=v2, false=not v2, None=unknown (resolve from GET /api/tx). Pure. Accepts an offer-id string or an offer dict."""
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
                "poll_path": v2_intent_status_path(offer_id) if offer_id else V2_INTENT["public_status_base"],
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
# the reservation is dead and nothing was paid, so re-sign with a fresh blockhash. Codes are UNVERIFIED against a live node.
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
