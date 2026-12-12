"""S5 (spec jakegallen/poascan#323): wallet-take stash helpers so a buyer who signed a payment and then closed the tab can finish the
swap from any device with the same wallet, read My Swaps / pending-take status, and cancel a pending take.

Unsigned only and noncustodial: nothing here signs, holds a key, or creates a payment. build_take_stash packages the buyer's OWN
already-signed payment bytes (payment_b64) into an unsigned request; the SwapClient methods only read status and post/delete. The
stash routes live behind POASwap's POASWAP_TAKE_FINISH flag, so a NotFound means they are off on that host. These wrap POASwap
/api/v1/take/stash (the SwapClient base already carries /api/v1).

    req = build_take_stash(offer=offer, taker=taker, ref=ref, payment_b64=payment_b64, intent=intent)  # pure, no network
    r = c.swap.stash_take(offer=offer, taker=taker, ref=ref, payment_b64=payment_b64, intent=intent)   # r["status"] == "waiting_seller"
    s = c.swap.take_stash_status(ref)   # My Swaps / pending status for one take
    c.swap.cancel_take_stash(ref)       # item 25"""
import re

#: The POASwap path of the wallet-take stash, relative to the /api/v1 base: /take/stash.
TAKE_STASH_PATH = "/take/stash"
#: The states a stashed take moves through: waiting_seller, receipt_ready, broadcast, claim_ready, filled, expired, revoked.
TAKE_STASH_STATES = ("waiting_seller", "receipt_ready", "broadcast", "claim_ready", "filled", "expired", "revoked")
#: The stash states that end a take: filled (done), expired and revoked (ended without a fill).
TAKE_STASH_TERMINAL = ("filled", "expired", "revoked")

_OFFER_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_TERMINAL = frozenset(TAKE_STASH_TERMINAL)


def _str(v, name):
    if not isinstance(v, str) or not v.strip():
        raise TypeError(f"{name} is required")
    return v.strip()


def _count(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float) and v == int(v) and v >= 0:
        return int(v)
    return None


def is_stash_terminal(status):
    """True when a stash status is terminal (filled, expired or revoked); False for any live or unknown state."""
    return status in _TERMINAL


def build_take_stash(offer=None, taker=None, ref=None, payment_b64=None, intent=None):
    """Build the unsigned POST for stashing a wallet take (item 19a). Pure: no network, nothing signed, no key held.
    payment_b64 is the buyer's OWN already-signed Solana SOL payment; this only packages it. offer is the 64-hex offer id, taker the
    buyer's poa1 account, ref the take reference that must match the signed bytes, intent the intent the payment settles.
    Returns {"method", "path", "body"} to hand to your transport or to SwapClient.stash_take."""
    o = _str(offer, "offer")
    if not _OFFER_RE.match(o):
        raise TypeError("offer must be a 64 hex offer id")
    t = _str(taker, "taker")
    r = _str(ref, "ref")
    p = _str(payment_b64, "payment_b64")
    if not _B64_RE.match(p):
        raise TypeError("payment_b64 must be base64; this helper never signs, pass the wallet's own signed bytes")
    body = {"offer": o, "taker": t, "ref": r, "payment_b64": p}
    if intent is not None:
        body["intent"] = _str(intent, "intent") if isinstance(intent, str) else intent
    return {"method": "POST", "path": TAKE_STASH_PATH, "body": body}


def parse_take_stash(body):
    """Normalize a stash reply (from POST /take/stash or GET /take/stash/<ref>): {"ref", "status", "hold_until", "expires_ts",
    "terminal", "raw"}. status is one of TAKE_STASH_STATES or None when the body carries one this SDK does not know; hold_until and
    expires_ts are unix seconds or None. Status only: a stash reply never carries a payment, receipt body or key."""
    d = body if isinstance(body, dict) else {}
    status = d.get("status") if d.get("status") in TAKE_STASH_STATES else None
    return {
        "ref": d["ref"] if isinstance(d.get("ref"), str) and d["ref"] else None,
        "status": status,
        "hold_until": _count(d.get("hold_until")),
        "expires_ts": _count(d.get("expires_ts")),
        "terminal": status is not None and is_stash_terminal(status),
        "raw": d,
    }


def unsupported_stash(ref=None):
    """S5: the normalized reply for a stash call on a POASwap where POASWAP_TAKE_FINISH is off (the /take/stash route is absent from
    the live spec): the stash reply shape with "unsupported" True, so callers branch on reply["unsupported"] without a raised NotFound."""
    return {"ref": ref if isinstance(ref, str) and ref else None, "status": None, "hold_until": None,
            "expires_ts": None, "terminal": False, "unsupported": True, "raw": {}}
