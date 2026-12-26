"""S11.5 extension item 12 (spec jakegallen/poascan#323, section 12): a pure, fee-aware shape check for a signed Solana v2 swap
payment, so a taker (or a relayer) can verify the bytes BEFORE handing them to minepoa. The v2 payment is a native SOL transfer of
exactly want.amount to want.to; since Jake confirmed (Dec 17) the 1% POASwap fee may ride in the SAME Solana tx, this also allows AT
MOST one extra System transfer to the server-reported fee address. Everything else fails closed.

Noncustodial and keyless: this decodes the caller's OWN already-signed bytes to check their shape. It never signs, holds a key,
creates a payment, verifies a signature (the node does that) or opens a socket.

    v = check_v2_payment_shape(payment_b64=p, want={"chain": "solana", "asset": "SOL", "to": to, "lamports": n}, fee_leg=fl, taker=t)
    if not v["ok"]:
        raise ValueError(v["detail"])   # v["reason"] is "payment_mismatch" (shape) or a scope reason

Scope: Solana only. EVM (ethereum, base) is out of scope (the fee there is a separate tx after the payment). A hosted vault take is
out of scope too (the node builds the payment and there is no fee leg). Both are refused, not silently passed.

UNVERIFIED (per the spec caveat): whether minepoa actually ACCEPTS a payment tx that carries a second transfer. go.md says the
payment pays want exactly (see payment_mismatch). Keep this check off any default path until a supervised test take confirms it.
"""

from .selfcustody import base58_decode, base58_encode

# The Solana System Program id (base58). A v2 payment is one, or at most two, System transfers and nothing else.
SYSTEM_PROGRAM_ID = base58_encode(bytes(32))
# The System instruction index of a Transfer (little-endian u32 == 2), with an 8-byte u64 lamports after it (12 data bytes total).
_SYSTEM_TRANSFER_IX = 2
_SYSTEM_TRANSFER_DATA_LEN = 12
_PUBKEY_LEN = 32
_SIG_LEN = 64
_EVM_CHAINS = frozenset({"ethereum", "base"})

# The reasons check_v2_payment_shape returns. "payment_mismatch" is the single go.md door code for every shape failure (it matches
# the node's payment_mismatch); the scope reasons mark an input this Solana-only check does not cover.
V2_PAYMENT_REASONS = ("payment_mismatch", "chain_unsupported", "hosted_out_of_scope")

_B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_B64_INDEX = {c: i for i, c in enumerate(_B64_ALPHABET)}


def _u64_str(v):
    """A non-negative integer as a decimal string, from an int, or a digit-only string. Floats, bools, negatives and junk are None,
    because lamports are an exact u64 count and must never pass through a float."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v) if v >= 0 else None
    if isinstance(v, str):
        s = v.strip()
        return str(int(s)) if s.isdigit() else None
    return None


def _b64_to_bytes(s):
    """base64 -> bytes, fail closed to None on any bad input (no padding tolerance beyond trailing '=')."""
    if not isinstance(s, str) or not s:
        return None
    clean = "".join(s.split())
    body = clean.rstrip("=")
    acc = 0
    bits = 0
    out = bytearray()
    for ch in body:
        val = _B64_INDEX.get(ch)
        if val is None:
            return None
        acc = (acc << 6) | val
        bits += 6
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    return bytes(out)


class _Cursor:
    """A byte cursor that fails closed: every read checks the remaining length and raises past the end."""

    def __init__(self, b):
        self.b = b
        self.i = 0

    def _need(self, n):
        if n < 0 or self.i + n > len(self.b):
            raise ValueError("payment bytes truncated")

    def u8(self):
        self._need(1)
        v = self.b[self.i]
        self.i += 1
        return v

    def take(self, n):
        self._need(n)
        s = self.b[self.i:self.i + n]
        self.i += n
        return s

    def short_u16(self):
        """shortvec (compact-u16): up to 3 bytes, 7 data bits each, little endian, with a continuation high bit."""
        val = 0
        shift = 0
        for _ in range(3):
            byte = self.u8()
            val |= (byte & 0x7F) << shift
            if (byte & 0x80) == 0:
                return val
            shift += 7
        raise ValueError("shortvec too long")


def expected_v2_fee_lamports(want_lamports):
    """The POASwap 1% fee in lamports for a want of want_lamports: ceil(want_lamports * 100 / 10000), with a floor of 1. PURE and
    exact (int math, never a float). This is the documented formula ONLY; the shape check always reads the real minimum from
    fee_leg["lamports"] and never hardcodes it. Use this to sanity-check that a server-sent fee_leg matches the formula."""
    w = _u64_str(want_lamports)
    if w is None:
        return None
    n = (int(w) * 100 + 9999) // 10000
    return str(n if n >= 1 else 1)


def decode_solana_payment(payment_b64):
    """Decode a signed Solana transaction (legacy or v0) into its System transfers, without a key or a network read. PURE.
    Returns {"ok": True, "version", "num_signatures", "static_keys": [base58], "lookups", "transfers": [{from, to, lamports}],
    "instructions", "all_system"} where every transfer field is a base58 string (from, to) or a decimal lamports string. all_system
    is False when ANY instruction is not a System transfer. On any parse failure or a present address-table lookup (v0), returns
    {"ok": False, "error"}. Never raises for a malformed input; it fails closed."""
    data = _b64_to_bytes(payment_b64)
    if data is None or len(data) < _SIG_LEN + 3:
        return {"ok": False, "error": "payment is not valid base64 or is too short"}
    try:
        c = _Cursor(data)
        num_signatures = c.short_u16()
        if num_signatures < 1:
            return {"ok": False, "error": "no signature on the payment"}
        c.take(num_signatures * _SIG_LEN)
        version = "legacy"
        first = c.u8()
        if first & 0x80:
            v = first & 0x7F
            if v != 0:
                return {"ok": False, "error": "unsupported message version %d" % v}
            version = 0
            c.u8()  # numRequiredSignatures (versioned header byte 1)
        c.u8()
        c.u8()  # readonly counts
        key_count = c.short_u16()
        if key_count < 1 or key_count > 256:
            return {"ok": False, "error": "account key count out of range"}
        static_keys = [base58_encode(c.take(_PUBKEY_LEN)) for _ in range(key_count)]
        c.take(_PUBKEY_LEN)  # recent blockhash
        ix_count = c.short_u16()
        transfers = []
        all_system = True
        for _ in range(ix_count):
            program_id_index = c.u8()
            acc_len = c.short_u16()
            accounts = [c.u8() for _ in range(acc_len)]
            data_len = c.short_u16()
            ix_data = c.take(data_len)
            if program_id_index >= len(static_keys) or static_keys[program_id_index] != SYSTEM_PROGRAM_ID:
                all_system = False
                continue
            is_transfer = (
                len(ix_data) == _SYSTEM_TRANSFER_DATA_LEN
                and int.from_bytes(ix_data[0:4], "little") == _SYSTEM_TRANSFER_IX
            )
            if not is_transfer or len(accounts) < 2:
                all_system = False
                continue
            from_idx, to_idx = accounts[0], accounts[1]
            if from_idx >= len(static_keys) or to_idx >= len(static_keys):
                all_system = False
                continue
            transfers.append({
                "from": static_keys[from_idx],
                "to": static_keys[to_idx],
                "lamports": str(int.from_bytes(ix_data[4:12], "little")),
            })
        lookups = 0
        if version == 0:
            lookups = c.short_u16()
            if lookups > 0:
                return {"ok": False, "error": "address table lookups are not allowed (static keys only)"}
        return {"ok": True, "version": version, "num_signatures": num_signatures, "static_keys": static_keys,
                "lookups": lookups, "transfers": transfers, "instructions": ix_count, "all_system": all_system}
    except ValueError:
        return {"ok": False, "error": "payment bytes truncated or malformed"}
    except Exception:
        return {"ok": False, "error": "payment could not be parsed"}


def _fail(detail, reason="payment_mismatch"):
    return {"ok": False, "reason": reason, "detail": detail, "want": None, "fee": None}


def check_v2_payment_shape(payment_b64=None, want=None, fee_leg=None, taker=None, allow_bundled_fee=False):
    """Fee-aware v2 Solana payment shape check (spec section 12). PURE: no key, no network, no signature verification (the node does
    that).
    want    - {"chain": "solana", "asset": "SOL", "to": <base58>, "lamports": <u64>} (lamports may be given as want["lamports"] or
              want["amount"], an integer count of lamports; never a float). NOTE (WS36 R16): here want["amount"] is LAMPORTS, which
              differs from the bundled-fee reader read_v2_bundled_fee where offer.want.amount is a SOL amount. A caller that holds a
              SOL want must convert it to lamports first and pass that as want["lamports"] to this low-level checker.
    fee_leg - the server's fee leg {"to": <base58>, "lamports": <u64 minimum>} or None when the server sent no fee leg. The fee
              address is NEVER hardcoded; it is read from fee_leg["to"], and fee_leg["lamports"] is the minimum accepted fee.
    taker   - the verified taker's paying Solana pubkey (base58). Every transfer must come from it.
    Returns {"ok", "reason", "detail", "want": {"to", "lamports"} | None, "fee": {"to", "lamports"} | None}.
    allow_bundled_fee - WS30 item 4: False by default. For Swap v2 agent.json sets separate_tx:true, so a fee transfer bundled into the
    payment FAILS by default; the payment must be exactly want.lamports to want.to and nothing else. Pass True only to accept the
    retired same-tx shape (at most one extra transfer to fee_leg["to"] of at least fee_leg["lamports"])."""
    if not isinstance(want, dict):
        return _fail("want {chain, asset, to, lamports} is required")
    chain = want["chain"].lower() if isinstance(want.get("chain"), str) else None
    asset = want["asset"].upper() if isinstance(want.get("asset"), str) else None
    if chain and chain in _EVM_CHAINS:
        return _fail("want.chain %s is EVM; the v2 fee there is a separate tx, not a leg in this payment" % chain, "chain_unsupported")
    if (chain and chain != "solana") or (asset and asset != "SOL"):
        return _fail("this check is Solana SOL only", "chain_unsupported")
    if want.get("custody") == "hosted":
        return _fail("a hosted vault take has no fee leg and is built by the node; out of scope here", "hosted_out_of_scope")

    want_to = want["to"].strip() if isinstance(want.get("to"), str) and want["to"].strip() else None
    raw_lamports = want.get("lamports") if want.get("lamports") is not None else want.get("amount")
    want_lamports = _u64_str(raw_lamports)
    if not want_to:
        return _fail("want.to (the maker's Solana address) is required")
    if want_lamports is None:
        return _fail("want.lamports (an integer lamports count) is required")
    taker_addr = taker.strip() if isinstance(taker, str) and taker.strip() else None
    if not taker_addr:
        return _fail("taker (the paying Solana pubkey) is required")
    for label, v in (("want.to", want_to), ("taker", taker_addr)):
        try:
            if len(base58_decode(v)) != _PUBKEY_LEN:
                return _fail("%s is not a 32-byte Solana pubkey" % label)
        except ValueError:
            return _fail("%s is not valid base58" % label)

    fee_to = None
    fee_min = None
    if fee_leg is not None:
        if not isinstance(fee_leg, dict):
            return _fail("fee_leg must be {to, lamports} with an integer lamports minimum, or None")
        fee_to = fee_leg["to"].strip() if isinstance(fee_leg.get("to"), str) and fee_leg["to"].strip() else None
        fee_min = _u64_str(fee_leg.get("lamports"))
        if not fee_to or fee_min is None:
            return _fail("fee_leg must be {to, lamports} with an integer lamports minimum, or None")
        try:
            if len(base58_decode(fee_to)) != _PUBKEY_LEN:
                return _fail("fee_leg.to is not a 32-byte Solana pubkey")
        except ValueError:
            return _fail("fee_leg.to is not valid base58")

    dec = decode_solana_payment(payment_b64)
    if not dec["ok"]:
        return _fail(dec["error"])
    if not dec["all_system"]:
        return _fail("the payment has an extra or non-System instruction; it must be only System transfers")
    transfers = dec["transfers"]
    if len(transfers) < 1:
        return _fail("the payment carries no System transfer")
    if len(transfers) > 2:
        return _fail("the payment has more than two transfers")

    for x in transfers:
        if x["from"] != taker_addr:
            return _fail("a transfer does not come from the verified taker")

    want_legs = [x for x in transfers if x["to"] == want_to]
    if len(want_legs) != 1:
        return _fail("no transfer pays want.to" if not want_legs else "more than one transfer pays want.to")
    if int(want_legs[0]["lamports"]) != int(want_lamports):
        return _fail("the want transfer pays %s lamports, not %s" % (want_legs[0]["lamports"], want_lamports))

    others = [x for x in transfers if x is not want_legs[0]]
    fee_found = None
    if others:
        # WS30 item 4: for Swap v2 the payment is exactly want.amount to want.to. agent.json says the 1% fee is its own transaction
        # (separate_tx: True), so a bundled fee transfer FAILS by default. Opt in with allow_bundled_fee=True for the old same-tx shape.
        if not allow_bundled_fee:
            return _fail("the v2 fee must be a separate transaction (agent.json separate_tx:true); a fee transfer bundled into the payment is refused. Pass allow_bundled_fee=True only for the retired same-tx shape")
        if not fee_to:
            return _fail("the payment has a second transfer but no fee leg was expected")
        other = others[0]
        if other["to"] != fee_to:
            return _fail("the second transfer goes to an address that is not the fee address")
        if int(other["lamports"]) < int(fee_min):
            return _fail("the fee transfer pays %s lamports, below the minimum %s" % (other["lamports"], fee_min))
        fee_found = {"to": other["to"], "lamports": other["lamports"]}

    return {"ok": True, "reason": None, "detail": None,
            "want": {"to": want_to, "lamports": want_lamports}, "fee": fee_found}


# ----- WS35 Addendum 2 F2: the bundled v2 fill shape check (Round 15 atomic Solana fee) -----
MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"   # the SPL Memo program id (base58), from the POASwap #56 contract
V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:"


def _decode_full_message(payment_b64):
    """Decode a signed Solana tx into its ORDERED instructions with program ids, account indexes and raw data, plus a
    trailing-bytes flag. PURE, fails closed to {"ok": False, "error"}. Unlike decode_solana_payment this keeps every
    instruction (including the SPL Memo) so the bundled 3-instruction layout can be verified in order."""
    data = _b64_to_bytes(payment_b64)
    if data is None or len(data) < _SIG_LEN + 3:
        return {"ok": False, "error": "payment is not valid base64 or is too short"}
    try:
        c = _Cursor(data)
        num_signatures = c.short_u16()
        if num_signatures < 1:
            return {"ok": False, "error": "no signature on the payment"}
        c.take(num_signatures * _SIG_LEN)
        version = "legacy"
        first = c.u8()
        if first & 0x80:
            v = first & 0x7F
            if v != 0:
                return {"ok": False, "error": "unsupported message version %d" % v}
            version = 0
            c.u8()
        c.u8()
        c.u8()
        key_count = c.short_u16()
        if key_count < 1 or key_count > 256:
            return {"ok": False, "error": "account key count out of range"}
        static_keys = [base58_encode(c.take(_PUBKEY_LEN)) for _ in range(key_count)]
        c.take(_PUBKEY_LEN)
        ix_count = c.short_u16()
        ixs = []
        for _ in range(ix_count):
            pidx = c.u8()
            acc_len = c.short_u16()
            accounts = [c.u8() for _ in range(acc_len)]
            data_len = c.short_u16()
            ix_data = c.take(data_len)
            program_id = static_keys[pidx] if pidx < len(static_keys) else None
            ixs.append({"program_id": program_id, "accounts": accounts, "data": ix_data})
        lookups = 0
        if version == 0:
            lookups = c.short_u16()
            if lookups > 0:
                return {"ok": False, "error": "address table lookups are not allowed (static keys only)"}
        trailing = c.i != len(data)
        return {"ok": True, "version": version, "num_signatures": num_signatures, "static_keys": static_keys,
                "lookups": lookups, "instructions": ixs, "trailing": trailing}
    except ValueError:
        return {"ok": False, "error": "payment bytes truncated or malformed"}
    except Exception:
        return {"ok": False, "error": "payment could not be parsed"}


def _system_transfer_of(ix, static_keys):
    """(from, to, lamports_str) when ix is a System transfer with two static-key accounts, else None."""
    if ix.get("program_id") != SYSTEM_PROGRAM_ID:
        return None
    d = ix.get("data") or b""
    if len(d) != _SYSTEM_TRANSFER_DATA_LEN or int.from_bytes(d[0:4], "little") != _SYSTEM_TRANSFER_IX:
        return None
    acc = ix.get("accounts") or []
    if len(acc) < 2 or acc[0] >= len(static_keys) or acc[1] >= len(static_keys):
        return None
    return static_keys[acc[0]], static_keys[acc[1]], str(int.from_bytes(d[4:12], "little"))


def check_v2_bundled_fee_shape(payment_b64=None, want=None, fee_leg=None, taker=None, offer=None):
    """WS35 Addendum 2 F2: verify the bytes of a Round 15 bundled v2 fill BEFORE handing them to the node. PURE: no key,
    no network, no signature verification. Accepts ONLY the exact layout: a legacy tx, exactly one signature from taker,
    static keys only (no address-table lookups), no trailing bytes, and exactly 3 instructions in order: (1) a System
    transfer taker -> want.to of exactly the want lamports; (2) a System transfer taker -> fee_leg.to of exactly
    fee_leg.lamports; (3) an SPL Memo with the exact text poaswap-fee:v2:<offer>. A fee-only tx (memo plus the vault
    transfer, no valid want transfer) fails. Anything else fails closed. Returns the same verdict shape as
    check_v2_payment_shape ({ok, reason, detail, want, fee})."""
    if not isinstance(want, dict):
        return _fail("want {to, lamports} is required")
    want_to = want["to"].strip() if isinstance(want.get("to"), str) and want["to"].strip() else None
    want_lamports = _u64_str(want.get("lamports") if want.get("lamports") is not None else want.get("amount"))
    if not want_to:
        return _fail("want.to (the maker's Solana address) is required")
    if want_lamports is None:
        return _fail("want.lamports (an integer lamports count) is required")
    if not isinstance(fee_leg, dict):
        return _fail("fee_leg {to, lamports} is required for a bundled fill")
    fee_to = fee_leg["to"].strip() if isinstance(fee_leg.get("to"), str) and fee_leg["to"].strip() else None
    fee_lamports = _u64_str(fee_leg.get("lamports"))
    if not fee_to or fee_lamports is None:
        return _fail("fee_leg must be {to, lamports} with an integer lamports count")
    taker_addr = taker.strip() if isinstance(taker, str) and taker.strip() else None
    if not taker_addr:
        return _fail("taker (the paying Solana pubkey) is required")
    off = offer.strip() if isinstance(offer, str) and offer.strip() else None
    if not off:
        return _fail("offer (the 64 hex offer id) is required")
    for label, v in (("want.to", want_to), ("fee_leg.to", fee_to), ("taker", taker_addr)):
        try:
            if len(base58_decode(v)) != _PUBKEY_LEN:
                return _fail("%s is not a 32-byte Solana pubkey" % label)
        except ValueError:
            return _fail("%s is not valid base58" % label)

    dec = _decode_full_message(payment_b64)
    if not dec["ok"]:
        return _fail(dec["error"])
    if dec["version"] != "legacy":
        return _fail("a bundled fill must be a legacy transaction")
    if dec["num_signatures"] != 1:
        return _fail("a bundled fill must carry exactly one signature")
    if dec["trailing"]:
        return _fail("the payment has trailing bytes after the message")
    keys = dec["static_keys"]
    if not keys or keys[0] != taker_addr:
        return _fail("the single signer is not the verified taker")
    ixs = dec["instructions"]
    if len(ixs) != 3:
        return _fail("a bundled fill must have exactly 3 instructions")
    t0 = _system_transfer_of(ixs[0], keys)
    if not t0 or t0[0] != taker_addr or t0[1] != want_to:
        return _fail("instruction 1 must be a System transfer from the taker to want.to")
    if int(t0[2]) != int(want_lamports):
        return _fail("instruction 1 pays %s lamports, not the want %s" % (t0[2], want_lamports))
    t1 = _system_transfer_of(ixs[1], keys)
    if not t1 or t1[0] != taker_addr or t1[1] != fee_to:
        return _fail("instruction 2 must be a System transfer from the taker to fee_leg.to")
    if int(t1[2]) != int(fee_lamports):
        return _fail("instruction 2 pays %s lamports, not the fee %s" % (t1[2], fee_lamports))
    if ixs[2].get("program_id") != MEMO_PROGRAM_ID:
        return _fail("instruction 3 must be the SPL Memo program")
    try:
        memo = bytes(ixs[2].get("data") or b"").decode("utf-8")
    except Exception:
        return _fail("the memo is not valid UTF-8")
    if memo != V2_FEE_MEMO_PREFIX + off:
        return _fail("the memo must be exactly %s%s" % (V2_FEE_MEMO_PREFIX, off))
    return {"ok": True, "reason": None, "detail": None,
            "want": {"to": want_to, "lamports": want_lamports}, "fee": {"to": fee_to, "lamports": fee_lamports}}
