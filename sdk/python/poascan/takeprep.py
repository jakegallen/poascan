"""S5 (spec jakegallen/poascan#323, POASwap items 15 and 20): build an UNSIGNED, idempotent Quick Buy prepare request and normalize
its reply, including the concurrent-buy payment slots.

Keyless and noncustodial: nothing here signs, holds a key, creates a payment, or carries an amount. The offer's listed amount is the
only amount POASwap prices, so a prepare takes just the offer id and the buyer's two public addresses; the wallet signs the unsigned
transactions the prepare returns. Feature detected: the idempotent prepare lives behind POASwap's POASWAP_QUICK_BUY_PREP (item 15) and
the second payment slot behind POASWAP_TAKE_SLOTS (item 20), so a host without them answers 404 and the client reads unsupported.
Wraps POASwap POST /buy/prepare (the item 15 alias of /api/wallet/take/prep; the SwapClient base already carries /api/v1).

UNVERIFIED until the backend lands: that the deployed POASwap exposes the /buy/prepare alias (vs only /api/wallet/take/prep), and the
exact reply field names below. Confirm against minepoa and the live openapi before relying on it.

    req = build_buy_prepare(offer=offer, taker=taker, payer=payer, idempotency_key=key)   # pure, no network, nothing signed
    r = c.swap.prepare_buy(offer=offer, taker=taker, payer=payer, idempotency_key=key)     # r["txs"] are unsigned; your wallet signs them
    refused = prepare_refused(err)   # on a raise: {"code": "slots_full", "busy_until", "retry_after_s"} or None"""
import re

# The 1% swap fee, anchored server-side; mirrored here only to surface it in the prepare reply.
from .market import SWAP_FEE_BP

#: The POASwap path of the idempotent Quick Buy prepare, relative to the /api/v1 base: /buy/prepare (item 15 alias of /api/wallet/take/prep).
BUY_PREPARE_PATH = "/buy/prepare"
#: The unsigned transaction kinds a prepare returns, in sign order: setup (one-time nonce account, only when it does not exist) then payment.
PREPARE_TX_KINDS = ("setup", "payment")
#: The refusal codes a prepare reuses from /api/wallet/take/prep: not_open, expiring, unsupported, paused, slots_full, rate_limited.
PREPARE_REFUSAL_CODES = ("not_open", "expiring", "unsupported", "paused", "slots_full", "rate_limited")

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OFFER_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_TAKER_RE = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_PAYER_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_AMOUNT_RE = re.compile(r"amount|lamports|poa$|qty|quantity|size|total", re.I)
_KEYLIKE_RE = re.compile(r"key|seed|secret|mnemonic|passphrase|private|signature|signed|payment", re.I)


def _str(v, name):
    if not isinstance(v, str) or not v.strip():
        raise TypeError(f"{name} is required")
    return v.strip()


def _money(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float) and v == v:
        return str(int(v)) if v == int(v) else str(v)
    return None


def _flag(v):
    return v is True


def _int_or_none(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float) and v == int(v) and v >= 0:
        return int(v)
    return None


def build_buy_prepare(offer=None, taker=None, payer=None, idempotency_key=None, slot=None, **rest):
    """Build the unsigned POST for an idempotent Quick Buy prepare (items 15 and 20). Pure: no network, nothing signed, no key held, no
    amount carried. offer is the 64-hex offer id; taker is the buyer's poa1 account; payer is the buyer's base58 paying pubkey.
    idempotency_key (optional) travels in the Idempotency-Key header, never the URL or body, so a retry never builds a second payment.
    slot (optional, item 20) asks for a specific payment slot. Any amount, key, seed, secret or signed-payment field is refused.
    Returns {"method", "path", "headers", "body"} to hand to your transport or to SwapClient.prepare_buy."""
    o = _str(offer, "offer")
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    t = _str(taker, "taker")
    if not _TAKER_RE.match(t):
        raise TypeError("taker must be a poa1 account")
    p = _str(payer, "payer")
    if not _PAYER_RE.match(p):
        raise TypeError("payer must be a base58 Solana pubkey")
    for k in rest:
        if _AMOUNT_RE.search(k):
            raise TypeError(f"{k} is not allowed: a prepare never takes an amount, the offer's listed amount is the only amount")
        if _KEYLIKE_RE.search(k):
            raise TypeError(f"{k} is not allowed: a prepare is unsigned and keyless, never pass a key, seed, secret or signed payment")
        raise TypeError(f"{k} is not a prepare field: pass only offer, taker, payer, idempotency_key and slot")
    body = {"offer": o, "taker": t, "payer": p}
    if slot is not None:
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise TypeError("slot must be a non-negative integer")
        body["slot"] = slot
    headers = {}
    if idempotency_key is not None:
        key = _str(idempotency_key, "idempotency_key")
        if not _IDEMPOTENCY_KEY_RE.match(key):
            raise TypeError("idempotency_key must be 1 to 128 of letters, digits and . _ : -")
        headers["Idempotency-Key"] = key
    return {"method": "POST", "path": BUY_PREPARE_PATH, "headers": headers, "body": body}


def _parse_slot(s):
    d = s if isinstance(s, dict) else {}
    return {"slot": _int_or_none(d.get("slot")), "address": d["address"] if isinstance(d.get("address"), str) else None,
            "ready": _flag(d.get("ready")), "busy_ref": d["busy_ref"] if isinstance(d.get("busy_ref"), str) and d["busy_ref"] else None}


def _parse_tx(x):
    d = x if isinstance(x, dict) else {}
    return {"kind": d.get("kind") if d.get("kind") in PREPARE_TX_KINDS else None, "tx": d.get("tx")}


def parse_buy_prepare(reply):
    """Normalize a Quick Buy prepare reply (items 15 and 20). Every money field stays a Decimal/integer string, never a float. txs are
    the unsigned transactions to sign in order, [{"kind", "tx"}]; the 1% fee is the server's solfee.leg, charged once and surfaced here,
    never added again; slots carries the item 20 payment slots. A prepare reply holds no key and no signed payment."""
    d = reply if isinstance(reply, dict) else {}
    offer = d.get("offer") if isinstance(d.get("offer"), dict) else None
    fee = d.get("fee") if isinstance(d.get("fee"), dict) else {}
    txs = [_parse_tx(x) for x in d.get("txs", []) if isinstance(x, dict)] if isinstance(d.get("txs"), list) else []
    slots = [_parse_slot(x) for x in d.get("slots", []) if isinstance(x, dict)] if isinstance(d.get("slots"), list) else []
    return {
        "prepare_id": d.get("prepare_id"),
        "offer": {
            "offer_id": offer.get("offer_id") if offer.get("offer_id") is not None else offer.get("id"),
            "poa": _money(offer.get("poa")),
            "pay": _money(offer.get("pay")),
            "pay_atomic": _money(offer.get("pay_atomic")),
            "price_per_1m_poa": _money(offer.get("price_per_1m_poa")),
            "asset": offer.get("asset"),
            "chain": offer.get("chain"),
            "expires_ts": offer.get("expires_ts"),
        } if offer else None,
        "lamports": _money(d.get("lamports")),
        # The 1% swap fee leg POASwap set and applied once, server-side; the SDK only surfaces it. bp defaults to the anchored 100.
        "fee": {"bp": fee.get("bp") if fee.get("bp") is not None else SWAP_FEE_BP, "lamports": _money(fee.get("lamports")),
                "poa": _money(fee.get("poa")), "applied": fee.get("applied"), "paid_by": fee.get("paid_by")},
        "total_lamports": _money(d.get("total_lamports")),
        "txs": txs,
        "nonce": d.get("nonce"),
        "expires_at": d.get("expires_at"),
        "slot": _int_or_none(d.get("slot")),
        "slots": slots,
        "flow": d.get("flow"),
        "never": d.get("never"),
        "raw": d,
    }


def unsupported_buy_prepare():
    """The normalized reply for a prepare on a POASwap where POASWAP_QUICK_BUY_PREP is off (no /buy/prepare in the live spec): the same
    shape with "unsupported" True, so callers branch on reply["unsupported"] without a raised NotFound."""
    return {"prepare_id": None, "offer": None, "lamports": None,
            "fee": {"bp": SWAP_FEE_BP, "lamports": None, "poa": None, "applied": None, "paid_by": None},
            "total_lamports": None, "txs": [], "nonce": None, "expires_at": None, "slot": None, "slots": [],
            "flow": None, "never": None, "unsupported": True, "raw": {}}


def prepare_refused(error):
    """Read a prepare refusal off a raised PoascanError (or its body). Returns {"code", "busy_until", "retry_after_s", "raw"} when the
    raise is a known prepare refusal (PREPARE_REFUSAL_CODES), else None. busy_until is the earliest free time for slots_full (unix
    seconds); retry_after_s is the wait for rate_limited. Pure: reads only, no network. Use it to branch Quick Buy on slots_full."""
    body = error.body if hasattr(error, "body") and isinstance(getattr(error, "body"), dict) else (error if isinstance(error, dict) else {})
    code = getattr(error, "code", None)
    if not isinstance(code, str):
        code = body.get("code") if isinstance(body.get("code"), str) else None
    if not code or code not in PREPARE_REFUSAL_CODES:
        return None
    retry_after_s = getattr(error, "retry_after", None)
    if not isinstance(retry_after_s, (int, float)) or isinstance(retry_after_s, bool):
        retry_after_s = _int_or_none(body.get("retry_after_s"))
    return {"code": code, "busy_until": _int_or_none(body.get("busy_until")),
            "retry_after_s": retry_after_s if retry_after_s is not None else None, "raw": body}
