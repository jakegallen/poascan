"""0.7.4 ETH leg: pure Python keccak-256, secp256k1 public key recovery and EIP-191 (personal_sign) verification.
Stdlib only (hashlib has no keccak). Verify only: never signs, never holds a key."""
import re

_RC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
       0x8000000080008081, 0x8000000000008009, 0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
       0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
       0x000000000000800A, 0x800000008000000A, 0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43, 25, 39, 41, 45, 15, 21, 8, 18, 2, 61, 56, 14]
_M64 = (1 << 64) - 1


def _rotl(x, n):
    return ((x << n) | (x >> (64 - n))) & _M64 if n else x


def _keccak_f(A):
    for rnd in range(24):
        C = [A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20] for x in range(5)]
        for x in range(5):
            D = C[(x + 4) % 5] ^ _rotl(C[(x + 1) % 5], 1)
            for y in range(0, 25, 5):
                A[y + x] ^= D
        B = [0] * 25
        for x in range(5):
            for y in range(5):
                B[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl(A[x + 5 * y], _ROT[x + 5 * y])
        for x in range(5):
            for y in range(5):
                A[x + 5 * y] = B[x + 5 * y] ^ ((~B[(x + 1) % 5 + 5 * y] & _M64) & B[(x + 2) % 5 + 5 * y])
        A[0] ^= _RC[rnd]


def keccak256(data):
    """keccak-256 (Ethereum, pre-NIST padding) of bytes or a str (UTF-8). Returns 32 bytes."""
    msg = data.encode() if isinstance(data, str) else bytes(data)
    rate = 136
    pad = rate - (len(msg) % rate)
    buf = bytearray(msg) + bytearray(pad)
    buf[len(msg)] ^= 0x01
    buf[-1] ^= 0x80
    A = [0] * 25
    for off in range(0, len(buf), rate):
        for i in range(rate // 8):
            A[i] ^= int.from_bytes(buf[off + i * 8: off + i * 8 + 8], "little")
        _keccak_f(A)
    return b"".join(A[i].to_bytes(8, "little") for i in range(4))


def keccak256_hex(data):
    return keccak256(data).hex()


_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798, 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _dbl(p):
    X, Y, Z = p
    if Y == 0:
        return (0, 1, 0)
    S = 4 * X * Y * Y % _P
    M = 3 * X * X % _P
    X3 = (M * M - 2 * S) % _P
    return (X3, (M * (S - X3) - 8 * Y ** 4) % _P, 2 * Y * Z % _P)


def _add(p, q):
    if p[2] == 0:
        return q
    if q[2] == 0:
        return p
    X1, Y1, Z1 = p
    X2, Y2, Z2 = q
    U1, U2 = X1 * Z2 * Z2 % _P, X2 * Z1 * Z1 % _P
    S1, S2 = Y1 * Z2 ** 3 % _P, Y2 * Z1 ** 3 % _P
    if U1 == U2:
        return _dbl(p) if S1 == S2 else (0, 1, 0)
    H, R = (U2 - U1) % _P, (S2 - S1) % _P
    X3 = (R * R - H ** 3 - 2 * U1 * H * H) % _P
    return (X3, (R * (U1 * H * H - X3) - S1 * H ** 3) % _P, H * Z1 * Z2 % _P)


def _mul(pt, k):
    r, a = (0, 1, 0), (pt[0], pt[1], 1)
    while k:
        if k & 1:
            r = _add(r, a)
        a = _dbl(a)
        k >>= 1
    return r


def _affine(p):
    if p[2] == 0:
        return None
    zi = pow(p[2], _P - 2, _P)
    return (p[0] * zi * zi % _P, p[1] * zi ** 3 % _P)


def secp256k1_recover(h, r, s, recid):
    """Recover the public key point (x, y) from a 32-byte hash, r, s and recid (0..3). None when invalid."""
    if not (0 < r < _N and 0 < s < _N and 0 <= recid <= 3):
        return None
    x = r + (_N if recid >= 2 else 0)
    if x >= _P:
        return None
    y2 = (x ** 3 + 7) % _P
    y = pow(y2, (_P + 1) // 4, _P)
    if y * y % _P != y2:
        return None
    if (y & 1) != (recid & 1):
        y = _P - y
    e = int.from_bytes(h, "big") % _N
    ri = pow(r, _N - 2, _N)
    sum_ = _affine(_add(_mul((x, y), s), _mul(_G, (-e) % _N)))
    if sum_ is None:
        return None
    return _affine(_mul(sum_, ri))


def address_of_point(pt):
    return "0x" + keccak256(pt[0].to_bytes(32, "big") + pt[1].to_bytes(32, "big")).hex()[-40:]


def eip191_hash(message):
    m = message.encode() if isinstance(message, str) else bytes(message)
    return keccak256(b"\x19Ethereum Signed Message:\n" + str(len(m)).encode() + m)


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _sig_bytes(sig):
    if isinstance(sig, (bytes, bytearray)):
        return bytes(sig)
    s = str(sig or "").strip()
    if re.fullmatch(r"(0x)?[0-9a-fA-F]{130}", s):
        return bytes.fromhex(s[2:] if s.startswith("0x") else s)
    if s and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]+", s):
        n = 0
        for c in s:
            n = n * 58 + _B58.index(c)
        out = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
        return b"\x00" * (len(s) - len(s.lstrip("1"))) + out
    return None


def eip191_recover(message, signature):
    """Signer address of an EIP-191 signature (65 bytes r||s||v; hex with or without 0x, or base58). v 0/1 or 27/28. Low-s only."""
    b = _sig_bytes(signature)
    if not b or len(b) != 65:
        return None
    r, s, v = int.from_bytes(b[:32], "big"), int.from_bytes(b[32:64], "big"), b[64]
    if v >= 27:
        v -= 27
    if v > 1 or s > _N // 2:
        return None
    q = secp256k1_recover(eip191_hash(message), r, s, v)
    return address_of_point(q) if q else None


EVM_ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")
EVM_CHAINS = ("ethereum", "base")


def is_evm_chain(chain):
    return str(chain or "").lower() in EVM_CHAINS


def verify_eip191(message, signature, address):
    if not EVM_ADDR.match(str(address or "")):
        return False
    got = eip191_recover(message, signature)
    return bool(got) and got.lower() == str(address).lower()


def eth_to_wei(amount):
    s = str(amount).strip()
    if not re.fullmatch(r"\d+(\.\d{1,18})?", s):
        raise ValueError("amount must be a decimal with up to 18 places")
    i, _, f = s.partition(".")
    return int(i) * 10 ** 18 + int((f + "0" * 18)[:18])


def evm_payment_landed(rpc, tx_hash=None, pay_to=None, amount_wei=0):
    """Check that an EVM native payment landed through a caller-supplied JSON-RPC rpc(method, params). Read only.
    landed is True only when the tx succeeded, went to pay_to and carried at least amount_wei."""
    if not callable(rpc):
        raise TypeError("rpc(method, params) is required")
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(tx_hash or "")):
        return {"landed": False, "reason": "tx_hash must be 0x + 64 hex"}
    if not EVM_ADDR.match(str(pay_to or "")):
        return {"landed": False, "reason": "pay_to must be a 0x address"}
    try:
        tx = rpc("eth_getTransactionByHash", [tx_hash])
        rc = rpc("eth_getTransactionReceipt", [tx_hash])
    except Exception as e:
        return {"landed": False, "reason": f"rpc_error: {str(e)[:120]}"}
    if not tx:
        return {"landed": False, "reason": "tx_not_found"}
    if not rc:
        return {"landed": False, "reason": "tx_pending"}
    value = int(str(tx.get("value") or "0x0"), 16)
    to = str(tx.get("to") or "").lower()
    base = {"to": to, "value_wei": str(value), "block_number": int(str(rc["blockNumber"]), 16) if rc.get("blockNumber") is not None else None}
    if str(rc.get("status")) not in ("0x1", "1"):
        return dict(base, landed=False, reason="tx_failed")
    if to != str(pay_to).lower():
        return dict(base, landed=False, reason="wrong_pay_to")
    if value < int(amount_wei or 0):
        return dict(base, landed=False, reason="amount_short")
    return dict(base, landed=True, reason=None)
