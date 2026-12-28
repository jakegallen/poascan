"""WS30 items 3 and 4 (spec jakegallen/poascan#323): pure request builders and reply readers for the POASwap public Swap v2 take
routes and the 1% POASwap SOL fee flow. Noncustodial and keyless: every builder returns an UNSIGNED request for the caller's own
wallet to sign and send; this SDK never signs, never holds a key, never broadcasts and never opens a socket here.

Live contract (POASwap main f2deeb3, read Dec 24):
  POST /api/wallet/v2/check   {offer, taker}                -> {offer:{...}, chain, fee, method, fee_after_take, never}
  POST /api/wallet/v2/payment {offer, chain?, ref?}         -> {sent, chain, offer, never}
  POST /api/v1/v2/take        {offer, signed_tx, payer?, chain?} (Idempotency-Key) -> {ok, ref, state, idempotent_replay?}
  POST /api/v1/v2/self-custody {fill} (Idempotency-Key)     -> {ok, ref, state}  (feature-detected; 404 today -> use minepoa)
  POST /api/wallet/v2/fee      {offer, payer, chain?, ref?} -> solana {fee, lamports, tx, send, never} | evm {fee, tx, send}
  POST /api/wallet/v2/fee-check{offer, payer, txid, chain?} -> {state, chain, offer}
All /api/wallet/v2/* routes answer 404 not_found unless ?wallet=live is on the request while POASWAP_WALLET_LIVE is off."""
import base64
import math
import re
from urllib.parse import quote

from .swapintent import V2_INTENT, validate_v2_signed_fill, v2_intent_status_path, scan_fill_for_keylike
from .flow import payment_landed_mark
from .swappay import expected_v2_fee_lamports, check_v2_bundled_fee_shape
from .selfcustody import base58_decode, build_unsigned_tx
from .errors import SwapValidationError

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OFFER_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_POA1_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_KEYLIKE_RE = re.compile(r"(priv|secret|seed|mnemonic|passphrase|phrase|wif|keypair|signing_?key|private)", re.I)
_V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:"
_WALLET_V2 = {"check": "/api/wallet/v2/check", "payment": "/api/wallet/v2/payment", "fee": "/api/wallet/v2/fee", "fee_check": "/api/wallet/v2/fee-check"}
_PREPARE_TAKE_PATH = "/api/wallet/v2/prepare-take"   # WS35 Addendum 2: POASwap prepare-take (POASwap walletv2.prepare_take)
_MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"   # the SPL Memo program id named by the POASwap #56 bundled-fee contract
_SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"   # the Solana System Program id: the from/to transfer owner
_PUBKEY_LEN = 32
_SIG_LEN = 64   # one zeroed signature placeholder leads the wire tx; the wallet fills it after signing
_FEE_CHECK_ROUTE = "POST /api/wallet/v2/fee-check"
_TAKE_V2 = {"hosted_take": "/api/v1/v2/take", "self_custody": "/api/v1/v2/self-custody"}
_EVM_CHAINS = {"ethereum", "base"}


def _str(v):
    return v.strip() if isinstance(v, str) else ""


def _as_bool(v):
    return v if isinstance(v, bool) else None


def _with_wallet_live(path, wallet_live):
    return path if wallet_live is False else f"{path}?wallet=live"


def _no_keylike(rest, where):
    for k in (rest or {}):
        if _KEYLIKE_RE.search(k):
            raise TypeError(f"{k} is not allowed on a {where} request: it is keyless and the SDK never carries a key, seed or secret")


def _assert_no_keylike_fill(fill, where):
    """WS39 Round 19 round-2 (addendum 1 item 2): a key-like field name ANYWHERE in the fill (a nested proof.seed and the
    like) is refused before any request leaves, even under allow_unsigned_envelope. Names only: the value is never read,
    logged or echoed."""
    hit = scan_fill_for_keylike(fill)
    if hit:
        raise TypeError(f'{where}: a key-like field name "{hit}" is not allowed anywhere in the fill; the SDK never carries a key, seed or secret')


def _assert_signed_fill(fill, allow_unsigned, where):
    """WS39 Round 19: a self-custody take must carry a FULLY SIGNED fill envelope the node can verify, not the bare
    {type, offer, v, proof} shape the old README built. Validate with validate_v2_signed_fill and, by default, raise a
    clear error naming the missing envelope fields (NEVER the fill, proof.raw or sig values) and pointing at
    build_v2_fill_envelope. allow_unsigned opts out for a caller that knowingly sends a bare fill (documented as not
    accepted by the node)."""
    if allow_unsigned is True:
        return
    v = validate_v2_signed_fill(fill)
    if v["ok"]:
        return
    named = "; ".join(i["msg"] for i in v["issues"])
    raise SwapValidationError(
        f"{where}: the fill is not a signed self-custody envelope the node will accept. Build and sign it with "
        f"build_v2_fill_envelope (type swap-fill, v 2, from, nonce, parents, ts, cid, sig) then sign_tx, or pass "
        f"allow_unsigned_envelope to send a bare fill knowingly. Missing or invalid: {named}",
        issues=v["issues"],
    )


def _http_status(r, status):
    if isinstance(status, int):
        return status
    return r.get("status") if isinstance(r.get("status"), int) else None


# ----- WS35 item 3: the combined market-maker quote read -----

def build_swaps_quote(maker=None, addr=None, limit=None, asset=None):
    """WS35 item 3: build GET /api/v1/swaps/quote, the POAScan-hosted combined market-maker read. PURE: no network, no
    keys. Returns {method, path, headers, query}. query carries only the parameters supplied, in a stable order (maker,
    addr, limit, asset), so the URL both SDKs build is identical. Validation mirrors the server: maker and addr must be
    poa1 addresses, limit an integer 1..50, asset one of SOL or ETH; a bad value raises ValueError with the server's
    message. An omitted parameter is left off entirely. The quote body is {as_of, commit, status, market, open_offers,
    maker_offers?, address_balance?}; this helper only shapes the request, the caller reads the reply as data."""
    q = {}
    if maker is not None:
        m = maker.strip() if isinstance(maker, str) else ""
        if not _POA1_RE.match(m):
            raise ValueError("maker must be a poa1 address")
        q["maker"] = m
    if addr is not None:
        a = addr.strip() if isinstance(addr, str) else ""
        if not _POA1_RE.match(a):
            raise ValueError("addr must be a poa1 address")
        q["addr"] = a
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 50):
            raise ValueError("limit must be an integer 1..50")
        q["limit"] = str(limit)
    if asset is not None:
        s = asset.strip().upper() if isinstance(asset, str) else ""
        if s not in ("SOL", "ETH"):
            raise ValueError("asset must be SOL or ETH")
        q["asset"] = s
    order = [k for k in ("maker", "addr", "limit", "asset") if k in q]
    path = "/api/v1/swaps/quote"
    if order:
        path = path + "?" + "&".join(k + "=" + q[k] for k in order)
    return {"method": "GET", "path": path, "headers": {}, "query": {k: q[k] for k in order}}


# ----- item 3: take builders and readers -----

def build_v2_wallet_check(offer=None, taker=None, wallet_live=True):
    """Build POST /api/wallet/v2/check {offer, taker} (adds ?wallet=live by default). Reads the offer terms a taker needs before signing.
    PURE: no network, no keys. Returns {method, path, headers, body}. Raises on a bad offer id."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    t = _str(taker)
    if not t:
        raise TypeError("taker is required")
    return {"method": "POST", "path": _with_wallet_live(_WALLET_V2["check"], wallet_live), "headers": {}, "body": {"offer": o, "taker": t}}


def read_v2_wallet_check(reply, status=None):
    """Read a POST /api/wallet/v2/check reply. 200 returns the offer terms; a 404 not_found is the gated wallet route (pass ?wallet=live),
    not a missing offer. PURE, never raises. Returns {ok, gated, offer, chain, fee, method, fee_after_take, never, code}."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    if code in ("not_found", "unknown API route") or http == 404:
        return {"ok": False, "gated": True, "offer": None, "chain": None, "fee": None, "method": None, "fee_after_take": None, "never": r.get("never"), "code": code or "not_found"}
    offer = r.get("offer") if isinstance(r.get("offer"), dict) else None
    return {"ok": bool(offer), "gated": False, "offer": offer, "chain": _str(r.get("chain")) or None, "fee": r.get("fee"), "method": _str(r.get("method")) or None, "fee_after_take": _as_bool(r.get("fee_after_take")), "never": r.get("never"), "code": code}


def build_v2_payment(offer=None, chain=None, ref=None, wallet_live=True):
    """Build POST /api/wallet/v2/payment {offer, chain?, ref?} (adds ?wallet=live by default). The node broadcasts the self-custody
    payment; this only shapes the request. PURE. Returns {method, path, headers, body}."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    body = {"offer": o}
    if chain is not None:
        body["chain"] = _str(chain)
    if ref is not None:
        body["ref"] = _str(ref)
    return {"method": "POST", "path": _with_wallet_live(_WALLET_V2["payment"], wallet_live), "headers": {}, "body": body}


def read_v2_payment(reply, status=None):
    """Read a POST /api/wallet/v2/payment reply. Returns {ok, sent, chain, offer, gated, never}. sent:True is the server's own answer
    that the main payment went out (counts toward the fee unlock). A 404 not_found is the gated wallet route. PURE, never raises."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    if code in ("not_found", "unknown API route") or http == 404:
        return {"ok": False, "sent": None, "chain": None, "offer": None, "gated": True, "never": r.get("never")}
    return {"ok": True, "sent": _as_bool(r.get("sent")), "chain": _str(r.get("chain")) or None, "offer": _str(r.get("offer")) or None, "gated": False, "never": r.get("never")}


def build_v2_take(offer=None, signed_tx=None, fill=None, payer=None, chain=None, idempotency_key=None, allow_unsigned_envelope=False, **rest):
    """Build POST /api/v1/v2/take with an Idempotency-Key header (1 to 128 of letters, digits, . _ : -).

    WS39 Round 19: two modes.
      - No fill (the 0.10.5 hosted body, BYTE-IDENTICAL): {offer, signed_tx, payer?, chain?}. signed_tx is the caller's OWN
        already-signed payment and stays REQUIRED. A hosted caller that attaches its own bearer header keeps working unchanged.
      - With fill (self-custody on this route, Round 18 on): {offer, fill, signed_tx?, payer?, chain?}. The signed fill is the
        node's authentication; POASwap forwards {fill} to minepoa's public intent. The fill is validated with
        validate_v2_signed_fill (raises by default, naming the missing envelope fields; opt out with allow_unsigned_envelope),
        fill.offer must equal offer (case-insensitive hex), and when signed_tx is also given fill.proof.raw must equal signed_tx.

    The SDK neither signs nor inspects signed_tx / the fill for a key. PURE. Returns {method, path, headers, body}. Raises on a bad
    offer id or idempotency key, a key-shaped extra field, a missing signed_tx without a fill, an unsigned fill, or an offer / raw
    mismatch. The fill, proof.raw and signed_tx are never placed in an error message."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    _no_keylike(rest, "take")
    sx = signed_tx if isinstance(signed_tx, str) else ""
    has_fill = fill is not None
    if not has_fill and not sx:
        raise TypeError("signed_tx (your own signed payment bytes) is required")
    key = _str(idempotency_key)
    if not _IDEMPOTENCY_KEY_RE.match(key):
        raise TypeError("idempotency_key must be 1 to 128 of letters, digits and . _ : -")
    if has_fill:
        _assert_no_keylike_fill(fill, "build_v2_take")
        _assert_signed_fill(fill, allow_unsigned_envelope, "build_v2_take")
        fill_offer = _str(fill.get("offer")) if isinstance(fill, dict) else ""
        if fill_offer.lower() != o.lower():
            raise TypeError("fill.offer must equal offer")
        if sx:
            proof = fill.get("proof") if isinstance(fill, dict) else None
            raw = proof.get("raw") if isinstance(proof, dict) else None
            if raw != sx:
                raise TypeError("when signed_tx is given with a fill, fill.proof.raw must equal signed_tx")
        body = {"offer": o, "fill": fill}
        if sx:
            body["signed_tx"] = sx
    else:
        body = {"offer": o, "signed_tx": sx}
    if payer is not None:
        body["payer"] = _str(payer)
    if chain is not None:
        body["chain"] = _str(chain)
    return {"method": "POST", "path": _TAKE_V2["hosted_take"], "headers": {"Idempotency-Key": key}, "body": body}


def build_v2_fill_envelope(minepoa, offer=None, from_=None, proof=None, nonce=None, cid=None, ts=None):
    """WS39 Round 19: build the signed swap-fill v2 envelope for a self-custody take, a thin wrapper over build_unsigned_tx.
    The node verifies the fill against {from, nonce, parents, ts, cid, sig}, so the bare {type, offer, v, proof} shape the
    old README built is rejected. Pass the minepoa client plus offer, from_, proof {chain, ref, raw}, and optional nonce,
    cid, ts; the wrapper reads the next nonce (GET /api/nonce/<from>) and chain id (GET /api/params) unless they are passed,
    and returns the build_unsigned_tx result UNCHANGED ({ok, unsigned, signing_text, signing_bytes, from, nonce, cid, submit,
    ...}, or {ok: False, reason} when a read fails) for the caller's OWN signer hook (sign_tx, which returns {status, signed}).
    This NEVER signs and NEVER holds a key. The one difference from build_unsigned_tx: the submit.path hint points at the
    POASwap self-custody route (/api/v1/v2/self-custody) for this wrapper. proof.raw is never logged."""
    p = proof if isinstance(proof, dict) else {}
    built = build_unsigned_tx(minepoa, "swap-fill", from_=from_, offer=offer, v=2,
                              proof={"chain": p.get("chain"), "ref": p.get("ref"), "raw": p.get("raw")},
                              nonce=nonce, cid=cid, ts=ts)
    # build_unsigned_tx points submit.path at minepoa's own intent route; for this POASwap self-custody wrapper point it at
    # the POASwap self-custody route instead. Everything else in the result is returned unchanged for the signer hook.
    if isinstance(built, dict) and built.get("ok") is True and isinstance(built.get("submit"), dict):
        out = dict(built)
        out["submit"] = {**built["submit"], "path": _TAKE_V2["self_custody"]}
        return out
    return built


def read_v2_take(reply, status=None, retry_after_header=None):
    """Read a POST /api/v1/v2/take reply (WS39 Round 19). Returns {ok, ref, state, idempotent_replay, paid, gated, sent,
    self_custody_required, retry_after, code, guidance}. state is reserved, broadcast or landed; paid is True only on broadcast or
    landed. idempotent_replay marks a replay of the same take, never a second payment. sent is the reply's own sent flag (else None);
    self_custody_required is True on 401 self_custody_required (nothing was sent, attach the signed fill and submit once on this one route, never the other route or the minepoa fallback).
    guidance maps the live error codes: 401 self_custody_required, 400 bad_fill, node_auth_required, 503 precheck_unavailable /
    book_unconfirmed / v2_unconfirmed each say nothing was sent; 502, 504 and a timeout say the outcome is unknown, read the intent and
    offer state, never resend. The guidance NEVER advises an automatic resend. PURE. The raw fill and signed_tx are never read or echoed."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    sent = _as_bool(r.get("sent"))
    ra = r.get("retry_after") if isinstance(r.get("retry_after"), (int, float)) and not isinstance(r.get("retry_after"), bool) else (
        retry_after_header if isinstance(retry_after_header, (int, float)) and not isinstance(retry_after_header, bool) else None)
    base = {"ok": False, "ref": None, "state": None, "idempotent_replay": False, "paid": False, "gated": False,
            "sent": sent, "self_custody_required": False, "retry_after": ra, "code": code, "guidance": None}
    if code in ("not_found", "unknown API route") or http == 404:
        return {**base, "gated": True, "code": code or "not_found", "guidance": "the wallet route is gated: pass ?wallet=live (this is not a missing offer)"}
    state = _str(r.get("state")).lower() or None
    paid = state in ("broadcast", "landed")
    self_custody_required = code == "self_custody_required"
    unknown_outcome = http in (502, 504) or code in ("upstream", "node_timeout") or r.get("timeout") is True
    if self_custody_required:
        guidance = "self_custody_required: nothing was sent. Attach the signed fill (build_v2_fill_envelope + sign_tx) and submit once. Pick ONE route and never retry the same offer on the other route or the minepoa fallback."
    elif code == "bad_fill":
        guidance = "bad_fill: nothing was sent. Rebuild and re-sign the fill envelope (fill.offer must equal offer; with a signed_tx, fill.proof.raw must equal it), then submit once."
    elif code == "node_auth_required":
        guidance = "node_auth_required: nothing was sent. The node needs the caller's signed fill or hosted bearer; attach one and submit once."
    elif code in ("precheck_unavailable", "book_unconfirmed", "v2_unconfirmed"):
        guidance = f"{code}: nothing was sent. The node could not confirm yet; wait and submit once later, never resend blind."
    elif unknown_outcome:
        guidance = "outcome unknown: read the intent (GET /api/swap-v2-intents/<offer>) and the offer state before doing anything else, never resend."
    elif r.get("ok") is True:
        guidance = "the payment is out: poll the intent to settlement, never re-sign." if paid else "reserved: the payment broadcasts through the intent path, poll it."
    else:
        guidance = None
    return {**base, "ok": r.get("ok") is True, "ref": _str(r.get("ref")) or None, "state": state,
            "idempotent_replay": _as_bool(r.get("idempotent_replay")) is True, "paid": paid,
            "self_custody_required": self_custody_required, "guidance": guidance}


def build_v2_self_custody_take(fill=None, idempotency_key=None, allow_unsigned_envelope=False):
    """Build the POASwap self-custody proxy request, POST /api/v1/v2/self-custody {fill} with an Idempotency-Key. The fill must be a
    FULLY SIGNED envelope (build it with build_v2_fill_envelope + sign_tx): WS39 Round 19 validates it with validate_v2_signed_fill and
    raises by default, naming the missing envelope fields and pointing at build_v2_fill_envelope (the error never carries the fill,
    proof.raw or sig values). A caller that knowingly sends a bare fill opts out with allow_unsigned_envelope (documented as not accepted
    by the node). This route is feature detected: a 404 not_found / unknown API route means it is unsupported and the caller falls back
    to minepoa POST /api/swap-v2-intent with the SAME signed fill (never re-signed). Returns the proxy request AND the pre-built minepoa
    fallback, both carrying the same fill; the fallback is caller-decided, never sent automatically after an ambiguous reply. PURE.
    Returns {method, path, headers, body, fallback}."""
    if fill is None:
        raise TypeError("fill (your own signed swap-fill v2) is required")
    _assert_no_keylike_fill(fill, "build_v2_self_custody_take")
    _assert_signed_fill(fill, allow_unsigned_envelope, "build_v2_self_custody_take")
    key = _str(idempotency_key)
    if key and not _IDEMPOTENCY_KEY_RE.match(key):
        raise TypeError("idempotency_key must be 1 to 128 of letters, digits and . _ : -")
    headers = {"Idempotency-Key": key} if key else {}
    fallback = {"method": "POST", "path": V2_INTENT["self_custody_path"], "body": {"fill": fill}}
    return {"method": "POST", "path": _TAKE_V2["self_custody"], "headers": headers, "body": {"fill": fill}, "fallback": fallback}


# WS39 Round 19: the fill ts must be within 120 s of the node clock (go.md "Taking a v2 offer"). The planner checks it when a node time
# is supplied, and skips it with a named reason otherwise (never a guess).
_V2_FILL_TS_WINDOW_S = 120


def plan_v2_self_custody_take(offer=None, fill=None, signed_tx=None, payer=None, chain=None, idempotency_key=None,
                              maker=None, verified_payer=None, node_time=None, route="self-custody"):
    """WS39 Round 19: ONE pure, no-network planner for a self-custody take. Inputs offer, fill, optional signed_tx, payer, chain,
    idempotency_key, offer maker, verified chains-map payer, node_time, and route "self-custody" (default, matching agent.json
    self_custody_take) or "take". Output {ok, route, request, poll_paths: {intent, offer}, fee, checks: {maker_distinct,
    payer_verified, ts_fresh}, envelope, fallback, idempotency_key}:
      - request is the request for the chosen POASwap route (built with the same validators as the builders), or None when the envelope
        is unsigned / the route inputs are incomplete (ok False). It never auto-sends.
      - poll_paths.intent is GET /api/swap-v2-intents/<offer>; poll_paths.offer is GET /api/swaps/<offer>.
      - fee is the confirmed bundled-fee step: a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent
        fee on EITHER route, so /api/wallet/v2/fee is skipped after a bundled payment; confirm with build_v2_fee_check (chain solana,
        the bundled signature as txid) and poll gently, never paying a second fee while fee-check is pending. The bundled-vs-separate
        layout for a Solana prepare-take is built by plan_v2_take_payment / serialize_v2_bundled_tx and sequenced by v2_fee_next_step.
      - checks run only when the data is supplied: maker_distinct (taker fill.from is not the offer maker), payer_verified (payer is the
        taker's verified chains-map address), ts_fresh (fill ts within 120 s of node_time). A missing input is ok None with a named
        reason, never a guess.
      - fallback is ALWAYS None here: there is never an automatic minepoa fallback to send. build_v2_self_custody_take still carries its
        own caller-decided fallback field.
    Pure: no network, no keys, nothing signed or broadcast. Never echoes the fill, proof.raw or signed_tx."""
    o = _str(offer) or (_str(fill.get("offer")) if isinstance(fill, dict) else "")
    chosen = "take" if route == "take" else "self-custody"
    envelope = validate_v2_signed_fill(fill)
    key = _str(idempotency_key) or None

    def skip(reason):
        return {"ok": None, "reason": reason}

    from_addr = _str(fill.get("from")) if isinstance(fill, dict) else ""
    fill_ts = fill.get("ts") if isinstance(fill, dict) and isinstance(fill.get("ts"), int) and not isinstance(fill.get("ts"), bool) else None
    if not from_addr or not _str(maker):
        maker_distinct = skip("offer maker or fill.from not supplied: skipped")
    else:
        distinct = from_addr != _str(maker)
        maker_distinct = {"ok": distinct, "reason": "taker fill.from is not the offer maker" if distinct else "taker fill.from equals the offer maker: a maker cannot take their own offer"}
    if not _str(payer) or not _str(verified_payer):
        payer_verified = skip("payer or verified chains-map payer not supplied: skipped")
    else:
        matches = _str(payer) == _str(verified_payer)
        payer_verified = {"ok": matches, "reason": "payer is the taker's verified chains-map address" if matches else "payer is not the taker's verified chains-map address for the chain"}
    if fill_ts is None or not (isinstance(node_time, int) and not isinstance(node_time, bool)):
        ts_fresh = skip("fill ts or node time not supplied: skipped")
    else:
        fresh = abs(fill_ts - node_time) <= _V2_FILL_TS_WINDOW_S
        ts_fresh = {"ok": fresh, "reason": f"fill ts is within {_V2_FILL_TS_WINDOW_S} s of the node clock" if fresh else f"fill ts is more than {_V2_FILL_TS_WINDOW_S} s from the node clock: re-sign with a fresh ts and your next nonce, only after confirming the payment state"}

    # Nit: maker equals taker is a hard block (a maker cannot take their own offer), so no request is built. Addendum 1 item 1:
    # route "take" records the fee-due row from payer, so a "take" plan refuses a missing payer (build_v2_take keeps payer optional).
    maker_blocks = isinstance(maker_distinct, dict) and maker_distinct.get("ok") is False
    take_needs_payer = chosen == "take" and not _str(payer)
    request = None
    if not maker_blocks and not take_needs_payer:
        try:
            if chosen == "take":
                request = build_v2_take(offer=o, fill=fill, signed_tx=signed_tx, payer=payer, chain=chain, idempotency_key=idempotency_key)
            else:
                request = build_v2_self_custody_take(fill=fill, idempotency_key=idempotency_key)
        except Exception:
            request = None

    # Addendum 1 item 4 (confirmed): a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent fee on
    # EITHER route, so /api/wallet/v2/fee is skipped after a bundled payment. There is no open question any more.
    fee = {
        "next": "bundled_fee",
        "reason": "a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent fee on either route (take or self-custody); after a bundled payment skip /api/wallet/v2/fee entirely",
        "verify": 'confirm the bundled payment with build_v2_fee_check(offer=, payer=, chain="solana", txid=) using the bundled signature, then poll gently while pending; never pay a second fee while fee-check is pending, 503, timed out or unreadable',
    }

    return {
        "ok": envelope["ok"] and request is not None,
        "route": chosen,
        "request": request,
        "poll_paths": {"intent": v2_intent_status_path(o), "offer": f"/api/swaps/{quote(o, safe='')}"},
        "fee": fee,
        "checks": {"maker_distinct": maker_distinct, "payer_verified": payer_verified, "ts_fresh": ts_fresh},
        "envelope": envelope,
        "fallback": None,
        "idempotency_key": key,
    }


def read_v2_self_custody_take(reply, status=None, fallback=None, fill=None):
    """Read a POASwap self-custody proxy reply. A 404 not_found / unknown API route (or a GET that 404s today) means the proxy is
    unsupported: use_fallback is True and fallback is the minepoa POST /api/swap-v2-intent request with the same fill (no re-sign). A
    200 returns {ok, ref, state}. PURE, never raises. Returns {supported, use_fallback, ok, ref, state, fallback, code, guidance}.
    addendum 1 item 3: /self-custody surfaces a node 401/403 and a guard precheck failure alike as 502, so a 502 is OUTCOME
    UNKNOWN: guidance says read the intent and offer state before any further action and never retry the same offer on the
    other route or the minepoa fallback."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    fb = fallback or ({"method": "POST", "path": V2_INTENT["self_custody_path"], "body": {"fill": fill}} if fill is not None else None)
    if code in ("not_found", "unknown API route") or http == 404:
        return {"supported": False, "use_fallback": True, "ok": False, "ref": None, "state": None, "fallback": fb, "code": code or "not_found", "guidance": None}
    if http == 502:
        return {"supported": True, "use_fallback": False, "ok": False, "ref": None, "state": None, "fallback": None, "code": code,
                "guidance": "a /self-custody 502 is OUTCOME UNKNOWN (the node auth or a guard precheck): read the intent (GET /api/swap-v2-intents/<offer>) and the offer state before any further action, and never retry the same offer on the other route or the minepoa fallback."}
    state = _str(r.get("state")).lower() or None
    return {"supported": True, "use_fallback": False, "ok": r.get("ok") is True, "ref": _str(r.get("ref")) or None, "state": state, "fallback": None, "code": code, "guidance": None}


# ----- item 5: explorer and swap row fields -----

_V2_STATE_LABELS = ("Settling", "Released", "Refunded", "Filled", "Cancelled", "Expired")


def v2_swap_row_fields(row):
    """Read the WS30 item 5 v2 explorer / swap row fields. PURE. Surfaces fee_bp_basis ("offer" | "params"), taker_credit, state_label
    (Settling | Released | Refunded | Filled | Cancelled | Expired), release_mode, node_state and chains_as_of / chains_age_s. Reads
    Cancelled and Expired as distinct. A missing fee_bp_basis is unknown (fee_bp_basis_known False), NOT an error: it is absent on open
    rows and refunded dead fills, and WS29 (#408) adds it to Settling rows. Returns a normalized dict; never raises."""
    r = row if isinstance(row, dict) else {}
    raw_basis = r.get("fee_bp_basis")
    fee_bp_basis = raw_basis if raw_basis in ("offer", "params") else None
    fee_bp_basis_known = fee_bp_basis is not None
    state_label = r.get("state_label") if r.get("state_label") in _V2_STATE_LABELS else None
    offer_state = _str(r.get("offer_state")).lower()
    label_lc = state_label.lower() if state_label else ""
    cancelled = offer_state == "cancelled" or label_lc == "cancelled"
    expired = offer_state in ("expired_locked", "expired_unlisted") or label_lc == "expired"
    chains_age_s = r.get("chains_age_s") if isinstance(r.get("chains_age_s"), (int, float)) and not isinstance(r.get("chains_age_s"), bool) else None
    return {
        "fee_bp_basis": fee_bp_basis, "fee_bp_basis_known": fee_bp_basis_known,
        "taker_credit": r.get("taker_credit"),
        "state_label": state_label,
        "release_mode": _str(r.get("release_mode")) or None,
        "node_state": _str(r.get("node_state")) or None,
        "chains_as_of": r.get("chains_as_of") if "chains_as_of" in r else None,
        "chains_age_s": chains_age_s,
        "cancelled": cancelled, "expired": expired,
    }


# ----- item 4: the 1% POASwap SOL fee flow -----

def build_v2_fee(offer=None, payer=None, chain=None, ref=None, wallet_live=True, **rest):
    """Build POST /api/wallet/v2/fee {offer, payer, chain?, ref?} (adds ?wallet=live by default). The reply carries an UNSIGNED fee tx
    for the caller's own wallet; the SDK signs and sends nothing. Build a fee request ONLY after the main payment was actually sent:
    gate the call with v2_fee_unlock. PURE. Returns {method, path, headers, body}. Raises on a bad offer id or a key-shaped field."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    _no_keylike(rest, "fee")
    p = _str(payer)
    if not p:
        raise TypeError("payer (the paying wallet) is required")
    body = {"offer": o, "payer": p}
    if chain is not None:
        body["chain"] = _str(chain)
    if ref is not None:
        body["ref"] = _str(ref)
    return {"method": "POST", "path": _with_wallet_live(_WALLET_V2["fee"], wallet_live), "headers": {}, "body": body}


def read_v2_fee(reply, status=None, retry_after_header=None):
    """Read a POST /api/wallet/v2/fee reply. The SDK returns the UNSIGNED tx and never signs or sends. Cases: 200 solana / evm return
    the fee and unsigned tx; 409 fee_paid -> {feeDue:False, paid:True, recovered:True} (never build another fee tx); 409 not_taken ->
    no fee due now; 409 bad_chain -> stop; 503 warming -> retry later bounded; 404 not_found -> wallet route gated (NOT offer missing).
    The fee vault is read from the reply (tx.to on EVM), never hardcoded. PURE, never raises."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    base = {"ok": False, "fee_due": None, "paid": False, "recovered": False, "not_taken": False, "bad_chain": False, "warming": False, "gated": False, "stop": False,
            "retry_after_seconds": None, "chain": None, "offer": _str(r.get("offer")) or None, "fee": r.get("fee"), "lamports": None, "tx": None, "send": None, "vault": None, "never": r.get("never"), "code": code}
    if code in ("not_found", "unknown API route") or http == 404:
        return {**base, "gated": True}
    if code == "fee_paid":
        return {**base, "ok": True, "fee_due": False, "paid": True, "recovered": True}
    if code == "not_taken":
        return {**base, "fee_due": False, "not_taken": True}
    if code == "bad_chain":
        return {**base, "bad_chain": True, "stop": True}
    if r.get("warming") is True or code in ("busy", "offer_unreadable") or http == 503:
        ra = r.get("retry_after_seconds") if isinstance(r.get("retry_after_seconds"), (int, float)) and not isinstance(r.get("retry_after_seconds"), bool) else (retry_after_header if isinstance(retry_after_header, (int, float)) and not isinstance(retry_after_header, bool) else None)
        return {**base, "warming": True, "retry_after_seconds": ra}
    chain = _str(r.get("chain")).lower() or None
    lamports = r.get("lamports") if isinstance(r.get("lamports"), (int, str)) and not isinstance(r.get("lamports"), bool) else None
    vault = (_str(r["tx"].get("to")) or None) if chain in _EVM_CHAINS and isinstance(r.get("tx"), dict) else None
    return {**base, "ok": bool(r.get("tx")) or r.get("fee") is not None, "fee_due": True, "chain": chain, "fee": r.get("fee"), "lamports": lamports, "tx": r.get("tx"), "send": _str(r.get("send")) or None, "vault": vault}


def verify_v2_fee_memo(memo, offer):
    """Check that a decoded Solana fee-tx memo starts with poaswap-fee:v2: and names this offer. Pass the decoded memo STRING (the
    caller decodes the bytes; this never signs or decodes a tx) and the offer id. Returns {ok, reason}. Refuses a memo that names
    another offer, has no prefix, or is empty. PURE."""
    m = memo.strip() if isinstance(memo, str) else ""
    o = _str(offer)
    if not m:
        return {"ok": False, "reason": "no memo on the fee tx"}
    if not m.startswith(_V2_FEE_MEMO_PREFIX):
        return {"ok": False, "reason": f"fee memo must start with {_V2_FEE_MEMO_PREFIX}"}
    named = m[len(_V2_FEE_MEMO_PREFIX):].strip()
    if not o:
        return {"ok": False, "reason": "no offer id to check the memo against"}
    if named != o:
        return {"ok": False, "reason": f"fee memo names {named or 'no offer'}, not this offer {o}"}
    return {"ok": True, "reason": None}


def build_v2_fee_check(offer=None, payer=None, txid=None, chain=None, wallet_live=True):
    """Build POST /api/wallet/v2/fee-check {offer, payer, txid, chain?} (adds ?wallet=live by default). PURE. Returns {method, path,
    headers, body}. Raises on a bad offer id or a missing txid."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    p = _str(payer)
    if not p:
        raise TypeError("payer is required")
    t = _str(txid)
    if not t:
        raise TypeError("txid (the fee tx you sent) is required")
    body = {"offer": o, "payer": p, "txid": t}
    if chain is not None:
        body["chain"] = _str(chain)
    return {"method": "POST", "path": _with_wallet_live(_WALLET_V2["fee_check"], wallet_live), "headers": {}, "body": body}


def read_v2_fee_check(reply, status=None):
    """Read a POST /api/wallet/v2/fee-check reply. Returns {ok, state, paid, pending, unpaid, reused, bad_chain, stop, gated,
    unresolved, chain, offer, code}. paid is done; pending keeps polling gently; failed, short, missing report unpaid; 409 tx_reused
    and 409 bad_chain stop. addendum 1 item 4: a 5xx, or a reply with no KNOWN state (paid / pending / failed / short / missing), is
    UNRESOLVED (ok False, unresolved True): keep polling gently and NEVER pay a second fee while fee-check is pending, 503, timed out
    or unreadable. Known states keep their existing results. PURE."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    base = {"ok": False, "state": None, "paid": False, "pending": False, "unpaid": False, "reused": False, "bad_chain": False, "stop": False, "gated": False, "unresolved": False, "chain": _str(r.get("chain")) or None, "offer": _str(r.get("offer")) or None, "code": code}
    if code in ("not_found", "unknown API route") or http == 404:
        return {**base, "gated": True}
    if code == "tx_reused":
        return {**base, "reused": True, "stop": True}
    if code == "bad_chain":
        return {**base, "bad_chain": True, "stop": True}
    state = _str(r.get("state")).lower() or None
    known = state in ("paid", "pending", "failed", "short", "missing")
    # A 5xx (502/503/...), or any reply without a known state, is unresolved: ok False, unresolved True, keep polling, never pay again.
    if (isinstance(http, int) and 500 <= http <= 599) or not known:
        return {**base, "state": state, "unresolved": True}
    return {**base, "ok": True, "state": state, "paid": state == "paid", "pending": state == "pending", "unpaid": state in ("failed", "short", "missing")}


def v2_fee_unlock(evidence=None):
    """WS26 item 1 as revised by the #274 addendum: decide whether it is safe to build a fee request, i.e. whether the MAIN payment was
    actually sent. PURE: no network. It never reads a chain itself; pass the evidence you already read. Unlock only on a real
    payment-sent signal, and always refuse a dead offer. Returns {unlock, basis, reason}.

    evidence fields (all optional): offer_state, payment_landed (raw, read by the strict rule), intent_state (reserved alone does not
    unlock), payment_sent (the /payment sent flag), take_ref {readable, successful, paid_to, paid_amount, is_fee_tx}, want {to, amount}."""
    ev = evidence if isinstance(evidence, dict) else {}
    offer_state = _str(ev.get("offer_state")).lower()
    dead = ("expired", "cancelled", "canceled", "refunded", "void")
    if offer_state in dead:
        return {"unlock": False, "basis": "offer_dead", "reason": f"offer is {offer_state}: no fee is ever due, refuse"}

    landed = payment_landed_mark(ev.get("payment_landed")) is True
    intent_state = _str(ev.get("intent_state") or (ev.get("intent", {}).get("state") if isinstance(ev.get("intent"), dict) else "")).lower()
    intent_sent = intent_state in ("broadcast", "landed", "filled")
    offer_sent = offer_state in ("filled", "held", "payment_held")
    payment_sent = ev.get("payment_sent") is True

    take_ref_ok, take_ref_reason = False, None
    if ev.get("take_ref") is not None:
        tr = ev.get("take_ref")
        if not isinstance(tr, dict):
            take_ref_reason = "take ref is not a readable record"
        elif tr.get("readable") is False:
            take_ref_reason = "the take-ref tx cannot be read: fail closed, treat as not paid"
        elif tr.get("is_fee_tx") is True and tr.get("bundled_fee") is not True:
            # WS35 Addendum 2 G3: a bundled take's signature IS the main payment even though it also carries the fee memo.
            # With take_ref.bundled_fee True it unlocks on the want evidence below; without it, the fee-tx refusal stands.
            take_ref_reason = "the referenced signature is the fee tx itself, not the payment"
        elif tr.get("successful") is not True:
            take_ref_reason = "the take-ref tx is not a successful payment"
        else:
            want = ev.get("want") if isinstance(ev.get("want"), dict) else None
            if not want or not _str(want.get("to")) or want.get("amount") is None:
                take_ref_reason = "no want.to / want.amount to confirm the take-ref tx paid this offer"
            elif _str(tr.get("paid_to")) != _str(want.get("to")):
                take_ref_reason = "the take-ref tx paid a different address, not this offer's want.to"
            elif str(tr.get("paid_amount")) != str(want.get("amount")):
                take_ref_reason = "the take-ref tx paid a different amount than this offer's want"
            else:
                take_ref_ok = True

    if landed:
        return {"unlock": True, "basis": "payment_landed", "reason": "payment_landed is a real landed signal"}
    if intent_sent:
        return {"unlock": True, "basis": "intent", "reason": f"an intent for this offer is {intent_state}"}
    if offer_sent:
        return {"unlock": True, "basis": "offer_state", "reason": f"the offer is {offer_state}"}
    if payment_sent:
        return {"unlock": True, "basis": "payment_sent", "reason": "/api/wallet/v2/payment reported sent:true"}
    if take_ref_ok:
        return {"unlock": True, "basis": "take_ref", "reason": "a successful take-ref tx paid this offer's want.to the wanted amount"}

    reason = take_ref_reason or ("the offer is open: no payment has been sent" if offer_state == "open"
                                 else "the intent is only reserved: no payment has been sent" if intent_state == "reserved"
                                 else "no payment-sent signal: refuse until the main payment lands")
    return {"unlock": False, "basis": "no_payment_sent", "reason": reason}


# ----- WS35 Addendum 2: the atomic Solana bundled-fee alignment (POASwap #56 contract) -----

# WS36 Round 16 item 1 (spec jakegallen/poascan#323): offer.want.amount is ALWAYS a SOL amount, while the explicit
# lamport fields (offer.want.lamports, bundled_fee.instructions[].lamports and fee.lamports) are integer lamports.
# _u64_of parses those integer lamport fields; _sol_to_lamports converts the SOL want.amount exactly to integer lamports
# with no float drift. The low-level check_v2_payment_shape / check_v2_bundled_fee_shape keep their own documented
# contract where want.amount is lamports; a caller that has a SOL want must pass the parsed lamports as want.lamports.
_MAX_U64 = (1 << 64) - 1
_LAMPORTS_PER_SOL = 1000000000
# A caller-supplied SOL amount string: ASCII digits with an optional single fractional part, no sign, no exponent, no
# whitespace, bounded length. Exponent notation is accepted ONLY when produced by a JSON number's own str().
_SOL_DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_U64_RE = re.compile(r"[0-9]+")
_NUM_EXP_RE = re.compile(r"([0-9]+)(?:\.([0-9]+))?[eE]([+-]?[0-9]+)")


def _lamports_eq(a, b):
    """True when two lamports values (int or decimal string) are the same non-negative u64. Fail closed on junk."""
    sa, sb = _u64_of(a), _u64_of(b)
    return sa is not None and sa == sb


def _u64_of(v):
    """Generic integer u64 parser for the explicit lamport fields. Non-negative integers only, bounded by 2**64 - 1.
    A float, a decimal string, a boolean or junk is None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and _U64_RE.fullmatch(v.strip()):
        n = int(v.strip())
    else:
        return None
    return n if 0 <= n <= _MAX_U64 else None


def _number_to_decimal_string(n):
    """A finite non-negative int or float to its shortest plain decimal string, expanding any exponent form str()
    produced (for example '1e-07' from 0.0000001). Returns None for anything not a finite non-negative number."""
    if isinstance(n, bool):
        return None
    if isinstance(n, int):
        return str(n) if n >= 0 else None
    if isinstance(n, float):
        if not math.isfinite(n) or n < 0:
            return None
        s = str(n)
        if _SOL_DECIMAL_RE.fullmatch(s):
            return s
        m = _NUM_EXP_RE.fullmatch(s)
        if not m:
            return None
        int_part, frac_part, exp = m.group(1), m.group(2) or "", int(m.group(3))
        digits = int_part + frac_part
        point = len(int_part) + exp
        if point <= 0:
            return "0." + "0" * (-point) + digits
        if point >= len(digits):
            return digits + "0" * (point - len(digits))
        return digits[:point] + "." + digits[point:]
    return None


def _sol_to_lamports(v):
    """Convert a SOL amount (offer.want.amount) to an exact integer lamports value, or None (fail closed, never raises).
    SOL is always x 1,000,000,000 lamports, whole numbers included: '1' and 1 are 1000000000. Accepts a decimal string
    matching _SOL_DECIMAL_RE, and any finite non-negative number through its shortest decimal string. No rounding: any
    nonzero digit past the ninth fractional place is rejected, while extra trailing zeros are exact ('0.0120000000' is
    12000000). Rejects zero, negatives, signs, whitespace, exponent strings, empty, '.5', '1.', booleans, objects,
    arrays, NaN, Infinity, and any result above 2**64 - 1."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        s = _number_to_decimal_string(v)
        if s is None:
            return None
    elif isinstance(v, str):
        if not _SOL_DECIMAL_RE.fullmatch(v):
            return None
        s = v
    else:
        return None
    if len(s) > 64:
        return None
    if "." in s:
        whole, frac = s.split(".", 1)
    else:
        whole, frac = s, ""
    if len(frac) > 9:
        if any(ch != "0" for ch in frac[9:]):
            return None
        frac = frac[:9]
    frac = frac.ljust(9, "0")
    lamports = int(whole) * _LAMPORTS_PER_SOL + int(frac)
    if lamports <= 0 or lamports > _MAX_U64:
        return None
    return lamports


def _want_lamports_of(want):
    """Resolve offer.want to integer lamports. want.amount is SOL (_sol_to_lamports); want.lamports is explicit integer
    lamports (_u64_of). Use want.lamports only when want.amount is absent or None; an invalid present want.amount is NOT
    allowed to fall back to want.lamports. If both are present they must be valid and equal. Returns an int or None."""
    w = want if isinstance(want, dict) else {}
    has_amount = w.get("amount") is not None
    has_lamports = w.get("lamports") is not None
    from_amount = from_lamports = None
    if has_amount:
        from_amount = _sol_to_lamports(w.get("amount"))
        if from_amount is None:
            return None
    if has_lamports:
        from_lamports = _u64_of(w.get("lamports"))
        if from_lamports is None:
            return None
    if has_amount and has_lamports:
        return from_amount if from_amount == from_lamports else None
    if has_amount:
        return from_amount
    if has_lamports:
        return from_lamports
    return None


def _payer_from_reply(r):
    funds = r.get("funds") if isinstance(r.get("funds"), dict) else {}
    for k in ("payer", "from", "signer"):
        v = funds.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def build_v2_prepare_take(offer=None, taker=None, payer=None, wallet_live=True):
    """WS35 Addendum 2 D1: build POST /api/wallet/v2/prepare-take {offer, taker, payer?} (adds ?wallet=live by default).
    PURE: no network, no keys. Returns {method, path, headers, body}. body is {offer, taker} plus payer only when given.
    The contract defines NO bundled_fee request field, so one is never sent (older servers and POASwap flag off stay
    byte-identical on the wire); opt-in is the planner argument in plan_v2_take_payment. Raises TypeError on a bad offer
    id or a missing taker, with the same messages as build_v2_wallet_check."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    t = _str(taker)
    if not t:
        raise TypeError("taker is required")
    body = {"offer": o, "taker": t}
    p = _str(payer)
    if payer is not None and p:
        body["payer"] = p
    return {"method": "POST", "path": _with_wallet_live(_PREPARE_TAKE_PATH, wallet_live), "headers": {}, "body": body}


def read_v2_bundled_fee(prepare_reply):
    """WS35 Addendum 2 E: parse the additive bundled_fee descriptor on a prepare-take reply. PURE, never raises. Returns
    {supported, default, chain, tx_version, signer, want_to, want_lamports, fee_vault, fee_lamports, memo_program_id,
    memo, fee_check_route, reason}. Fail closed: any mismatch gives supported False with a reason, and the caller stays
    on the 2-tx flow. The want amount and the fee vault are read from the SAME reply (offer.want and fee), never
    hardcoded; the fee must also equal expected_v2_fee_lamports(want). default is surfaced as sent and is NEVER treated
    as an opt-in. WS36 Round 16 item 1: offer.want.amount is a SOL amount converted exactly to integer lamports (no
    float drift); offer.want.lamports is explicit integer lamports, used only when amount is absent, and if both are
    present they must convert to the same value. If offer.want.chain or offer.want.asset is present it must be solana
    and SOL."""
    r = prepare_reply if isinstance(prepare_reply, dict) else {}
    bf = r.get("bundled_fee")
    out = {"supported": False, "default": None, "chain": None, "tx_version": None, "signer": None, "want_to": None,
           "want_lamports": None, "fee_vault": None, "fee_lamports": None, "memo_program_id": None, "memo": None,
           "fee_check_route": None, "reason": None}
    if not isinstance(bf, dict):
        out["reason"] = "no bundled_fee descriptor"
        return out
    out["default"] = bf.get("default")
    out["chain"] = _str(bf.get("chain")) or None
    out["tx_version"] = _str(bf.get("tx_version")) or None
    out["signer"] = _str(bf.get("signer")) or None
    fc = bf.get("fee_check") if isinstance(bf.get("fee_check"), dict) else {}
    out["fee_check_route"] = _str(fc.get("route")) or None
    offer = r.get("offer") if isinstance(r.get("offer"), dict) else {}
    want = offer.get("want") if isinstance(offer.get("want"), dict) else {}
    fee = r.get("fee") if isinstance(r.get("fee"), dict) else {}
    offer_id = _str(offer.get("offer_id"))
    want_to = _str(want.get("to")) or None
    want_lamports = _want_lamports_of(want)
    fee_to = _str(fee.get("to")) or None
    fee_lamports = _u64_of(fee.get("lamports"))
    out["want_to"] = want_to
    out["want_lamports"] = str(want_lamports) if want_lamports is not None else None
    out["fee_vault"] = fee_to
    out["fee_lamports"] = str(fee_lamports) if fee_lamports is not None else None
    ins = bf.get("instructions")
    memo_text = None
    if isinstance(ins, list) and len(ins) == 3 and isinstance(ins[2], dict):
        memo_text = ins[2].get("memo")
    out["memo"] = memo_text if isinstance(memo_text, str) else None
    out["memo_program_id"] = _str(ins[2].get("program_id")) if isinstance(ins, list) and len(ins) == 3 and isinstance(ins[2], dict) else None

    def fail(reason):
        out["supported"] = False
        out["reason"] = reason
        return out

    if bf.get("supported") is not True:
        return fail("bundled_fee.supported is not true")
    if out["chain"] != "solana" or _str(r.get("chain")).lower() != "solana":
        return fail("bundled_fee is not for Solana")
    if out["tx_version"] != "legacy":
        return fail("bundled_fee tx_version must be legacy")
    if out["signer"] != "payer":
        return fail("bundled_fee signer must be payer")
    if out["fee_check_route"] != _FEE_CHECK_ROUTE:
        return fail("bundled_fee fee_check.route must be " + _FEE_CHECK_ROUTE)
    if want.get("chain") is not None and _str(want.get("chain")).lower() != "solana":
        return fail("offer.want.chain must be solana")
    if want.get("asset") is not None and (not isinstance(want.get("asset"), str) or want.get("asset").strip().upper() != "SOL"):
        return fail("offer.want.asset must be SOL")
    if not (isinstance(ins, list) and len(ins) == 3):
        return fail("bundled_fee must carry exactly 3 instructions")
    i0, i1, i2 = ins
    if not (isinstance(i0, dict) and _str(i0.get("program")) == "system" and _str(i0.get("type")) == "transfer"):
        return fail("instruction 1 must be a system transfer")
    if not (want_to and _str(i0.get("to")) == want_to and want_lamports is not None and _lamports_eq(i0.get("lamports"), want_lamports)):
        return fail("instruction 1 must pay offer.want.to the want amount")
    if not (isinstance(i1, dict) and _str(i1.get("program")) == "system" and _str(i1.get("type")) == "transfer"):
        return fail("instruction 2 must be a system transfer")
    exp_fee = expected_v2_fee_lamports(want_lamports) if want_lamports is not None else None
    if not (fee_to and _str(i1.get("to")) == fee_to and fee_lamports is not None and _lamports_eq(i1.get("lamports"), fee_lamports) and exp_fee is not None and _lamports_eq(fee_lamports, exp_fee)):
        return fail("instruction 2 must pay fee.to the expected 1% fee")
    if not (isinstance(i2, dict) and _str(i2.get("program")) == "spl-memo" and _str(i2.get("program_id")) == _MEMO_PROGRAM_ID):
        return fail("instruction 3 must be the SPL Memo program")
    memo_ok = verify_v2_fee_memo(out["memo"], offer_id)
    if not memo_ok["ok"]:
        return fail(memo_ok["reason"] or "bundled_fee memo does not name this offer")
    out["supported"] = True
    out["reason"] = None
    return out


def read_v2_prepare_take(reply, status=None):
    """WS35 Addendum 2 D3: read a POST /api/wallet/v2/prepare-take reply. PURE, never raises. Returns {ok, gated,
    unsupported, offer, chain, fee, method, fee_after_take, take_plan, funds, intent, never, code, bundled_fee,
    bundled_fee_supported}. A 404 not_found / unknown API route is the gated or absent route (gated True). A 409
    offer_cancelled / offer_filled / paused and a 503 are ok False with the code preserved and no bundling. bundled_fee
    is the raw additive object when present, else None; bundled_fee_supported is True only when the descriptor passes
    read_v2_bundled_fee and the reply chain is solana. A missing key (older server, POASwap flag off, ETH, Base) is
    False, never an error. Every existing key is passed through unchanged."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    bf_raw = r.get("bundled_fee") if isinstance(r.get("bundled_fee"), dict) else None
    out = {"ok": False, "gated": False, "unsupported": False, "offer": r.get("offer"), "chain": _str(r.get("chain")).lower() or None,
           "fee": r.get("fee"), "method": _str(r.get("method")) or None, "fee_after_take": _as_bool(r.get("fee_after_take")),
           "take_plan": r.get("take_plan"), "funds": r.get("funds"), "intent": r.get("intent"), "never": r.get("never"),
           "code": code, "bundled_fee": bf_raw, "bundled_fee_supported": False}
    if code in ("not_found", "unknown API route") or http == 404:
        return {**out, "gated": True}
    if code in ("offer_cancelled", "offer_filled", "paused") or http == 503:
        return out
    out["bundled_fee_supported"] = bool(read_v2_bundled_fee(r)["supported"])
    out["ok"] = r.get("offer") is not None or bool(r.get("take_plan"))
    return out


def plan_v2_take_payment(prepare_reply, bundled_fee=False, payer=None):
    """WS35 Addendum 2 F1: plan how to pay a v2 take. PURE: builds no bytes, signs nothing, sends nothing; it returns a
    description the caller's own wallet builds and signs.
      bundled_fee False (default): {mode: "separate_fee", instructions: None, fee_step: "v2/fee after the payment", ...},
        the 2-tx flow exactly as today.
      bundled_fee True and supported: {mode: "bundled_fee", tx_version, signer, instructions (the 3 validated), submit
        {ref, raw}, fee_check {offer, payer, chain, txid}, fee_step "none: do not call v2/fee", fallback "separate_fee"}.
      bundled_fee True but not supported: mode separate_fee, bundled_fee_requested True, bundled_fee_supported False,
        reason. Never guess a bundled layout the server did not describe.

    WS37 Round 17 item 7 (spec jakegallen/poascan#323): accept an explicit payer keyword. The payer sets
    fee_check.payer. If the reply names a payer in funds and the caller passes a different one, raise a clear TypeError
    (a conflict is never guessed away). If no payer exists anywhere, fee_check.payer stays None and a plain payer_hint
    tells the caller to pass payer, rather than an opaque None with no explanation."""
    r = prepare_reply if isinstance(prepare_reply, dict) else {}
    offer = r.get("offer") if isinstance(r.get("offer"), dict) else {}
    offer_id = _str(offer.get("offer_id")) or None
    separate = {"mode": "separate_fee", "instructions": None, "fee_step": "v2/fee after the payment",
                "submit": {"ref": "the main payment signature", "raw": "base64(signedTx)"}, "fallback": None}
    if not bundled_fee:
        return separate
    desc = read_v2_bundled_fee(r)
    if not desc["supported"]:
        return {**separate, "bundled_fee_requested": True, "bundled_fee_supported": False, "reason": desc["reason"]}
    ins = (r.get("bundled_fee") or {}).get("instructions")
    reply_payer = _payer_from_reply(r)
    if payer is not None and not _str(payer):
        raise TypeError("payer must be a non-empty string when supplied")
    ask_payer = _str(payer) or None
    if ask_payer and reply_payer and ask_payer != reply_payer:
        raise TypeError(f"payer conflict: the reply names {reply_payer} but you passed {ask_payer}. Pass the matching payer or omit it to use the reply's")
    resolved_payer = ask_payer or reply_payer
    plan = {"mode": "bundled_fee", "tx_version": "legacy", "signer": "payer", "instructions": ins,
            "submit": {"ref": "bundled payment signature", "raw": "base64(signedTx)"},
            "fee_check": {"offer": offer_id, "payer": resolved_payer, "chain": "solana", "txid": "bundled payment signature"},
            "fee_step": "none: do not call v2/fee", "fallback": "separate_fee",
            "bundled_fee_requested": True, "bundled_fee_supported": True, "reason": None}
    if not resolved_payer:
        plan["payer_hint"] = "no payer in the reply funds: pass payer to plan_v2_take_payment and serialize_v2_bundled_tx so fee_check can name the paying wallet"
    return plan


def v2_fee_next_step(plan=None, fee_check=None, payment_landed=None):
    """WS35 Addendum 2 G1: the next step after a take. PURE. Returns {next, reason} where next is one of "fee_check",
    "done", "wait", "separate_fee", "stop". For a separate-fee plan it returns separate_fee (today's v2/fee flow,
    unchanged). For a bundled plan: wait until the bundled payment has landed; then fee_check (call build_v2_fee_check
    with txid = the bundled signature and chain solana); paid -> done (never call v2/fee); pending -> wait (poll gently);
    failed/short/missing after the payment landed -> stop (re-read status, the vault may already be credited, the caller
    decides, never auto-send a separate fee); a 409 tx_reused / bad_chain -> stop."""
    p = plan if isinstance(plan, dict) else {}
    if p.get("mode") != "bundled_fee":
        return {"next": "separate_fee", "reason": "not a bundled plan: use the separate v2/fee flow (v2_fee_unlock, build_v2_fee, fee-check)"}
    landed = payment_landed_mark(payment_landed) is True
    if not landed:
        return {"next": "wait", "reason": "the bundled payment has not landed yet: never send a separate fee while it may still land"}
    fc = fee_check if isinstance(fee_check, dict) else None
    if fc is None:
        return {"next": "fee_check", "reason": "the bundled payment landed: verify it with fee-check (txid = the bundled signature, chain solana)"}
    if fc.get("stop") is True or fc.get("reused") is True or fc.get("bad_chain") is True:
        return {"next": "stop", "reason": "fee-check returned tx_reused / bad_chain: stop and re-read status"}
    if fc.get("paid") is True:
        return {"next": "done", "reason": "fee-check reports paid: done, do not call v2/fee"}
    if fc.get("pending") is True:
        return {"next": "wait", "reason": "fee-check reports pending: poll gently, bounded"}
    if fc.get("unresolved") is True:
        return {"next": "wait", "reason": "fee-check is unresolved (a 5xx or no known state): keep polling gently, never pay a second fee"}
    if fc.get("unpaid") is True or fc.get("paid") is False:
        return {"next": "stop", "reason": "fee-check is failed/short/missing after the bundled payment landed: re-read status, the vault may already be credited; the caller decides, never auto-send a separate fee"}
    return {"next": "wait", "reason": "fee-check state is not yet conclusive: wait and re-check"}


# ----- WS37 Round 17 item 7 (spec jakegallen/poascan#323): the unsigned bundled Solana serializer -----

def _pubkey32(s):
    """A base58 Solana pubkey to its 32 bytes, or None (fail closed). The serializer maps a None to a clear reject."""
    v = _str(s)
    if not v:
        return None
    try:
        b = base58_decode(v)
    except Exception:
        return None
    return b if len(b) == _PUBKEY_LEN else None


def _encode_short_u16(n):
    """A shortvec (compact-u16): 7 data bits per byte, little endian, high bit continues. Mirrors the JS decoder."""
    out = []
    v = n & 0xFFFFFFFF
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return out


def _u64le(n):
    """A non-negative int to 8 little-endian lamport bytes."""
    return [(n >> (8 * i)) & 0xFF for i in range(8)]


def _system_transfer_data(lamports):
    """A System Transfer instruction's 12 data bytes: u32 little-endian index 2, then u64 little-endian lamports."""
    return [2, 0, 0, 0] + _u64le(lamports)


def _assert_bundled_from(instructions, payer, where):
    """The serializer funds every transfer from the payer. If a transfer instruction carries an explicit `from`, it must
    be the "payer" signer sentinel or the resolved payer address, else the built tx would silently redirect the source;
    reject it (fail closed). Instructions without a `from` are the canonical shape and pass. Checks the two transfers."""
    ins = instructions if isinstance(instructions, list) else []
    for i in range(2):
        row = ins[i] if i < len(ins) else None
        f = _str(row.get("from")) if isinstance(row, dict) else ""
        if f and f != "payer" and not (payer and f == payer):
            raise TypeError(f"bundled {where} instruction {i + 1} from must be the payer")


def _normalize_bundled(input_):
    """Normalize the serializer input to a dict {offer, chain, want_to, want_lamports, fee_to, fee_lamports, memo,
    reply_payer}, or raise a clear TypeError. Two inputs are accepted: a prepare-take reply (validated by
    read_v2_bundled_fee) or a plan from plan_v2_take_payment (mode bundled_fee). Both carry the same 3 instructions;
    the reply is the richest source."""
    r = input_ if isinstance(input_, dict) else {}
    if isinstance(r.get("bundled_fee"), dict):
        desc = read_v2_bundled_fee(r)
        if not desc["supported"]:
            raise TypeError(f"not a supported bundled_fee prepare-take reply: {desc['reason']}")
        offer = r.get("offer") if isinstance(r.get("offer"), dict) else {}
        # The serializer always funds from the payer: reject a transfer `from` that names a different source.
        reply_payer = _payer_from_reply(r)
        _assert_bundled_from(r.get("bundled_fee").get("instructions"), reply_payer, "reply")
        return {"offer": _str(offer.get("offer_id")), "chain": desc["chain"], "want_to": desc["want_to"],
                "want_lamports": desc["want_lamports"], "fee_to": desc["fee_vault"], "fee_lamports": desc["fee_lamports"],
                "memo": desc["memo"], "reply_payer": reply_payer}
    ins = r.get("instructions")
    if _str(r.get("mode")) == "bundled_fee":
        # WS37 R17 item 7 round 2 (spec jakegallen/poascan#323): validate the plan path as rigorously as
        # read_v2_bundled_fee. The earlier version only checked the memo and hardcoded the chain to Solana, so an
        # altered plan (non-Solana fee_check.chain, a v0 tx_version, a non-payer signer, reordered or non-system /
        # non-memo instructions, a changed fee, a zero payment) still serialized because the final shape check compared
        # the bytes against those same unvalidated values. Reject such a plan with a clear error before building bytes.
        if _str(r.get("tx_version")) != "legacy":
            raise TypeError("bundled plan tx_version must be legacy")
        if _str(r.get("signer")) != "payer":
            raise TypeError("bundled plan signer must be payer")
        if r.get("chain") is not None and _str(r.get("chain")).lower() != "solana":
            raise TypeError("bundled plan chain conflict: a top-level chain must be solana")
        fc = r.get("fee_check") if isinstance(r.get("fee_check"), dict) else {}
        if _str(fc.get("chain")).lower() != "solana":
            raise TypeError("bundled plan is Solana only: fee_check.chain must be solana")
        if not (isinstance(ins, list) and len(ins) == 3):
            raise TypeError("bundled plan must carry exactly 3 instructions")
        # The serializer always funds from the payer: reject a transfer `from` that names a different source.
        _assert_bundled_from(ins, _str(fc.get("payer")) or None, "plan")
        a0, a1, a2 = ins
        if not (isinstance(a0, dict) and _str(a0.get("program")) == "system" and _str(a0.get("type")) == "transfer"):
            raise TypeError("bundled plan instruction 1 must be a system transfer")
        want_to = _str(a0.get("to"))
        want_lamports = _u64_of(a0.get("lamports"))
        if not want_to:
            raise TypeError("bundled plan instruction 1 must name the seller address")
        if want_lamports is None or want_lamports <= 0:
            raise TypeError("bundled plan instruction 1 payment must be a positive u64 lamports")
        if not (isinstance(a1, dict) and _str(a1.get("program")) == "system" and _str(a1.get("type")) == "transfer"):
            raise TypeError("bundled plan instruction 2 must be a system transfer")
        fee_to = _str(a1.get("to"))
        fee_lamports = _u64_of(a1.get("lamports"))
        exp_fee = expected_v2_fee_lamports(want_lamports)
        if not fee_to:
            raise TypeError("bundled plan instruction 2 must name the fee vault")
        if fee_lamports is None or exp_fee is None or not _lamports_eq(fee_lamports, exp_fee):
            raise TypeError("bundled plan instruction 2 must pay the exact 1% fee")
        if not (isinstance(a2, dict) and _str(a2.get("program")) == "spl-memo" and _str(a2.get("program_id")) == _MEMO_PROGRAM_ID):
            raise TypeError("bundled plan instruction 3 must be the SPL Memo program")
        offer = _str(fc.get("offer"))
        memo = a2.get("memo") if isinstance(a2.get("memo"), str) else None
        memo_ok = verify_v2_fee_memo(memo, offer)
        if not memo_ok["ok"]:
            raise TypeError(f"bundled plan memo does not name this offer: {memo_ok['reason']}")
        return {"offer": offer, "chain": "solana", "want_to": want_to,
                "want_lamports": str(want_lamports), "fee_to": fee_to,
                "fee_lamports": str(fee_lamports), "memo": memo, "reply_payer": _str(fc.get("payer")) or None}
    raise TypeError("serialize_v2_bundled_tx needs a supported prepare-take reply (with bundled_fee) or a bundled_fee plan from plan_v2_take_payment")


def serialize_v2_bundled_tx(input_, recent_blockhash=None, payer=None):
    """WS37 Round 17 item 7 (spec jakegallen/poascan#323): serialize an UNSIGNED legacy Solana bundled take transaction
    for the caller's own wallet to sign. PURE: no key, no network, no signing, no broadcast. The SDK never accepts,
    reads, stores or requests a private key.

    Input: a supported prepare-take reply (carrying bundled_fee, validated by read_v2_bundled_fee) or a bundled_fee plan
    from plan_v2_take_payment, plus recent_blockhash and payer. recent_blockhash is the caller's own freshly read
    32-byte base58 blockhash; payer is the paying (and sole signing) wallet. If the source names a payer and the caller
    passes a different one it is rejected.

    Output: {ok: True, chain: "solana", transaction, message, num_signatures: 1, payer, want: {to, lamports}, fee:
    {to, lamports}, memo, offer}. transaction is base64 of the ready-to-sign legacy wire bytes with one zeroed signature
    placeholder, and message is base64 of the message bytes the wallet signs. The three instructions stay in order: the
    seller payment (payer -> want.to of the exact want lamports), the fee vault transfer (payer -> fee vault of the exact
    1 percent fee) and the SPL Memo poaswap-fee:v2:<offer>. Lamports are exact integers (the 9-decimal SOL parsing from
    0.10.4). The payer is the first account and the only signer. The result is verified with check_v2_bundled_fee_shape
    before return.

    Rejects (raises TypeError) an unsupported input, an invalid or missing payer, an invalid or missing recent_blockhash,
    invalid want or fee public keys, a non-Solana chain, or any altered instruction."""
    norm = _normalize_bundled(input_)
    if norm["chain"] != "solana":
        raise TypeError("serialize_v2_bundled_tx is Solana only")
    if payer is not None and not _str(payer):
        raise TypeError("payer must be a non-empty string when supplied")
    ask_payer = _str(payer) or None
    if ask_payer and norm["reply_payer"] and ask_payer != norm["reply_payer"]:
        raise TypeError(f"payer conflict: the input names {norm['reply_payer']} but you passed {ask_payer}. Pass the matching payer or omit it to use the input's")
    payer_addr = ask_payer or norm["reply_payer"]
    if not payer_addr:
        raise TypeError("payer is required: pass the paying wallet's Solana address")
    payer_key = _pubkey32(payer_addr)
    if payer_key is None:
        raise TypeError("payer is not a 32-byte Solana pubkey")
    blockhash = _pubkey32(recent_blockhash)
    if blockhash is None:
        raise TypeError("recent_blockhash is required and must be a 32-byte base58 blockhash")
    want_key = _pubkey32(norm["want_to"])
    if want_key is None:
        raise TypeError("want.to is not a 32-byte Solana pubkey")
    fee_key = _pubkey32(norm["fee_to"])
    if fee_key is None:
        raise TypeError("fee vault is not a 32-byte Solana pubkey")
    want_lamports = _u64_of(norm["want_lamports"])
    fee_lamports = _u64_of(norm["fee_lamports"])
    if want_lamports is None:
        raise TypeError("want lamports is not an integer u64")
    if fee_lamports is None:
        raise TypeError("fee lamports is not an integer u64")
    memo_ok = verify_v2_fee_memo(norm["memo"], norm["offer"])
    if not memo_ok["ok"]:
        raise TypeError(f"memo does not name this offer: {memo_ok['reason']}")
    memo_bytes = list(norm["memo"].encode("utf-8"))

    # Canonical account ordering: writable signers, readonly signers, writable non-signers, readonly non-signers, with
    # the program ids (system, memo) readonly non-signers. The payer signs and pays, so it leads the account list.
    sys_key, memo_key = _SYSTEM_PROGRAM_ID, _MEMO_PROGRAM_ID
    metas = [
        {"key": payer_addr, "bytes": payer_key, "signer": True, "writable": True},
        {"key": norm["want_to"], "bytes": want_key, "signer": False, "writable": True},
        {"key": sys_key, "bytes": _pubkey32(sys_key), "signer": False, "writable": False},
        {"key": norm["fee_to"], "bytes": fee_key, "signer": False, "writable": True},
        {"key": memo_key, "bytes": _pubkey32(memo_key), "signer": False, "writable": False},
    ]
    seen, order = {}, []
    for m in metas:
        cur = seen.get(m["key"])
        if cur:
            cur["signer"] = cur["signer"] or m["signer"]
            cur["writable"] = cur["writable"] or m["writable"]
        else:
            e = {"key": m["key"], "bytes": m["bytes"], "signer": m["signer"], "writable": m["writable"]}
            seen[m["key"]] = e
            order.append(e)

    def grp(sg, wr):
        return [e for e in order if e["signer"] is sg and e["writable"] is wr]

    ordered = grp(True, True) + grp(True, False) + grp(False, True) + grp(False, False)
    num_required_signatures = sum(1 for e in ordered if e["signer"])
    num_readonly_signed = sum(1 for e in ordered if e["signer"] and not e["writable"])
    num_readonly_unsigned = sum(1 for e in ordered if not e["signer"] and not e["writable"])
    idx = {e["key"]: i for i, e in enumerate(ordered)}

    def ix(program_key, account_keys, data):
        return [idx[program_key]] + _encode_short_u16(len(account_keys)) + [idx[k] for k in account_keys] + _encode_short_u16(len(data)) + data

    instructions = [
        ix(sys_key, [payer_addr, norm["want_to"]], _system_transfer_data(want_lamports)),
        ix(sys_key, [payer_addr, norm["fee_to"]], _system_transfer_data(fee_lamports)),
        ix(memo_key, [], memo_bytes),
    ]
    message = [num_required_signatures, num_readonly_signed, num_readonly_unsigned]
    message += _encode_short_u16(len(ordered))
    for e in ordered:
        message += list(e["bytes"])
    message += list(blockhash)
    message += _encode_short_u16(len(instructions))
    for ins_bytes in instructions:
        message += ins_bytes
    tx = _encode_short_u16(1) + [0] * _SIG_LEN + message
    transaction = base64.b64encode(bytes(tx)).decode("ascii")
    message_b64 = base64.b64encode(bytes(message)).decode("ascii")

    # Defense in depth: the bytes we just built must pass the independent shape check before we hand them back.
    verdict = check_v2_bundled_fee_shape(payment_b64=transaction, want={"to": norm["want_to"], "lamports": norm["want_lamports"]},
                                         fee_leg={"to": norm["fee_to"], "lamports": norm["fee_lamports"]}, taker=payer_addr, offer=norm["offer"])
    if not verdict["ok"]:
        raise TypeError(f"the serialized bundled tx failed its own shape check: {verdict['detail'] or verdict['reason']}")

    return {"ok": True, "chain": "solana", "transaction": transaction, "message": message_b64, "num_signatures": 1,
            "payer": payer_addr, "want": {"to": norm["want_to"], "lamports": norm["want_lamports"]},
            "fee": {"to": norm["fee_to"], "lamports": norm["fee_lamports"]}, "memo": norm["memo"], "offer": norm["offer"]}
