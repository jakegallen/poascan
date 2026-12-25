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
import re

from .swapintent import V2_INTENT
from .flow import payment_landed_mark

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OFFER_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_POA1_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_KEYLIKE_RE = re.compile(r"(priv|secret|seed|mnemonic|passphrase|phrase|wif|keypair|signing_?key|private)", re.I)
_V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:"
_WALLET_V2 = {"check": "/api/wallet/v2/check", "payment": "/api/wallet/v2/payment", "fee": "/api/wallet/v2/fee", "fee_check": "/api/wallet/v2/fee-check"}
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


def build_v2_take(offer=None, signed_tx=None, payer=None, chain=None, idempotency_key=None, **rest):
    """Build POST /api/v1/v2/take {offer, signed_tx, payer?, chain?} with an Idempotency-Key header (1 to 128 of letters, digits, . _ : -).
    signed_tx is the caller's OWN already-signed payment; the SDK neither signs nor inspects it for a key. PURE. Returns {method, path,
    headers, body}. Raises on a bad offer id or idempotency key, or a key-shaped extra field."""
    o = _str(offer)
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    _no_keylike(rest, "take")
    sx = signed_tx if isinstance(signed_tx, str) else ""
    if not sx:
        raise TypeError("signed_tx (your own signed payment bytes) is required")
    key = _str(idempotency_key)
    if not _IDEMPOTENCY_KEY_RE.match(key):
        raise TypeError("idempotency_key must be 1 to 128 of letters, digits and . _ : -")
    body = {"offer": o, "signed_tx": sx}
    if payer is not None:
        body["payer"] = _str(payer)
    if chain is not None:
        body["chain"] = _str(chain)
    return {"method": "POST", "path": _TAKE_V2["hosted_take"], "headers": {"Idempotency-Key": key}, "body": body}


def read_v2_take(reply, status=None):
    """Read a POST /api/v1/v2/take reply. Returns {ok, ref, state, idempotent_replay, paid, gated, code}. state is reserved, broadcast
    or landed; paid is True only on broadcast or landed. idempotent_replay marks a replay of the same take, never a second payment. PURE."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    if code in ("not_found", "unknown API route") or http == 404:
        return {"ok": False, "ref": None, "state": None, "idempotent_replay": False, "paid": False, "gated": True, "code": code or "not_found"}
    state = _str(r.get("state")).lower() or None
    return {"ok": r.get("ok") is True, "ref": _str(r.get("ref")) or None, "state": state, "idempotent_replay": _as_bool(r.get("idempotent_replay")) is True, "paid": state in ("broadcast", "landed"), "gated": False, "code": code}


def build_v2_self_custody_take(fill=None, idempotency_key=None):
    """Build the POASwap self-custody proxy request, POST /api/v1/v2/self-custody {fill} with an Idempotency-Key. This route is feature
    detected: a 404 not_found / unknown API route means it is unsupported and the caller falls back to minepoa POST /api/swap-v2-intent
    with the SAME signed fill (never re-signed). Returns the proxy request AND the pre-built minepoa fallback, both carrying the same
    fill, so the fallback needs no re-sign. PURE. Returns {method, path, headers, body, fallback}."""
    if fill is None:
        raise TypeError("fill (your own signed swap-fill v2) is required")
    key = _str(idempotency_key)
    if key and not _IDEMPOTENCY_KEY_RE.match(key):
        raise TypeError("idempotency_key must be 1 to 128 of letters, digits and . _ : -")
    headers = {"Idempotency-Key": key} if key else {}
    fallback = {"method": "POST", "path": V2_INTENT["self_custody_path"], "body": {"fill": fill}}
    return {"method": "POST", "path": _TAKE_V2["self_custody"], "headers": headers, "body": {"fill": fill}, "fallback": fallback}


def read_v2_self_custody_take(reply, status=None, fallback=None, fill=None):
    """Read a POASwap self-custody proxy reply. A 404 not_found / unknown API route (or a GET that 404s today) means the proxy is
    unsupported: use_fallback is True and fallback is the minepoa POST /api/swap-v2-intent request with the same fill (no re-sign). A
    200 returns {ok, ref, state}. PURE, never raises. Returns {supported, use_fallback, ok, ref, state, fallback, code}."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    fb = fallback or ({"method": "POST", "path": V2_INTENT["self_custody_path"], "body": {"fill": fill}} if fill is not None else None)
    if code in ("not_found", "unknown API route") or http == 404:
        return {"supported": False, "use_fallback": True, "ok": False, "ref": None, "state": None, "fallback": fb, "code": code or "not_found"}
    state = _str(r.get("state")).lower() or None
    return {"supported": True, "use_fallback": False, "ok": r.get("ok") is True, "ref": _str(r.get("ref")) or None, "state": state, "fallback": None, "code": code}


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
    """Read a POST /api/wallet/v2/fee-check reply. Returns {ok, state, paid, pending, unpaid, reused, bad_chain, stop, gated, chain,
    offer, code}. paid is done; pending keeps polling gently; failed, short, missing report unpaid; 409 tx_reused and 409 bad_chain stop. PURE."""
    r = reply if isinstance(reply, dict) else {}
    http = _http_status(r, status)
    code = _str(r.get("code")) or None
    base = {"ok": False, "state": None, "paid": False, "pending": False, "unpaid": False, "reused": False, "bad_chain": False, "stop": False, "gated": False, "chain": _str(r.get("chain")) or None, "offer": _str(r.get("offer")) or None, "code": code}
    if code in ("not_found", "unknown API route") or http == 404:
        return {**base, "gated": True}
    if code == "tx_reused":
        return {**base, "reused": True, "stop": True}
    if code == "bad_chain":
        return {**base, "bad_chain": True, "stop": True}
    state = _str(r.get("state")).lower() or None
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
        elif tr.get("is_fee_tx") is True:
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
