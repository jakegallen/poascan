"""0.7.0: additive self-custody option for the coordinated swap flow (minepoa self-custody path, Dec 4 2026).

The SDK builds canonical UNSIGNED payloads (PoA ledger txs and the maker release receipt message), hands the exact bytes to a
CALLER-SUPPLIED signer hook, attaches the returned signature and submits only when the caller says so and approve() allows it.
The SDK never receives, stores or logs a private key: a signer object that carries key material is refused.
The hosted bearer path (poascan.flow) is untouched. Stdlib only."""
import hashlib
import json
import math
import re
import time

from . import errors as E
from . import evm as _evm
from .errors import SwapValidationError, SwapV2UnsupportedError
from .swapguard import validate_swap_offer, is_swap_v2_offer
from .swappayv1 import receipt_pay_gate as _receipt_pay_gate, read_swap_refusal as _read_swap_refusal, V1_RECEIPT_CUTOFF_S
from .intents import (read_offer_intents, multi_intent_view, other_taker_intent_check, offer_state_of_row, checkin_outcome)
from .swapintent import (V2_INTENT, V2_RESERVE_CODES, validate_v2_fill, validate_v2_offer, build_v2_intent_reserve, read_v2_intent,
                         v2_intent_status_path, is_v2_paused)

POA_CHAIN_ID = "poa-mainnet-1"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_POA_ADDR = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")
_AMOUNT = re.compile(r"^\d+(\.\d{1,6})?$")
_SECRET_KEYS = ("privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk")


# ---------- canonical JSON, base58, sha256 (same bytes as the minepoa self-custody CLI) ----------
def _js_string(s):
    """JSON string escaping identical to JavaScript JSON.stringify (well-formed: lone surrogates escaped)."""
    out = json.dumps(s, ensure_ascii=False)
    if any(0xD800 <= ord(c) <= 0xDFFF for c in out):
        out = "".join("\\u%04x" % ord(c) if 0xD800 <= ord(c) <= 0xDFFF else c for c in out)
    return out


def _ecma_number(v):
    """WS34 item 7: format a finite float exactly as ECMAScript Number::toString (and JSON.stringify), so JS poaCanonical
    and Python poa_canonical produce the same signing text and the same v2 txid for small amounts. Decimal form for an
    exponent (n) in (-6, 21], exponent form otherwise, with no zero padding in the exponent, -0 as "0", and the shortest
    round-tripping digits (from Python repr). The integral and NaN/inf cases are handled by the caller."""
    if v == 0:
        return "0"                       # 0.0 and -0.0 both render as "0", as JSON.stringify does
    neg = v < 0
    r = repr(-v if neg else v)
    mant, _e, exps = r.partition("e")    # Python repr uses a lowercase 'e'; no match leaves exps empty
    exp = int(exps) if exps else 0
    intp, _dot, frac = mant.partition(".")
    raw = int(intp + frac)
    e10 = exp - len(frac)                # value = raw * 10 ** e10
    while raw and raw % 10 == 0:         # drop trailing zeros so raw is the significant-digit integer
        raw //= 10
        e10 += 1
    s = str(raw)
    k = len(s)
    n = e10 + k                          # value = s * 10 ** (n - k); n is the ECMAScript exponent
    if k <= n <= 21:
        out = s + "0" * (n - k)
    elif 0 < n <= 21:
        out = s[:n] + "." + s[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + s
    else:
        e = n - 1
        out = (s if k == 1 else s[0] + "." + s[1:]) + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return "-" + out if neg else out


def poa_canonical(v):
    """Canonical JSON: keys sorted at every level, no spaces. Identical to poa-cli.mjs canonical()."""
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(poa_canonical(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ",".join(_js_string(k) + ":" + poa_canonical(v[k]) for k in sorted(v.keys(), key=_utf16_key)) + "}"
    if isinstance(v, str):
        return _js_string(v)
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "null"
        if v.is_integer() and abs(v) < 1e21:
            return str(int(v))
        return _ecma_number(v)           # WS34 item 7: ECMAScript Number::toString, not repr (which wrote 1e-05 / 1e-07)
    return json.dumps(v)


def _utf16_key(k):
    return str(k).encode("utf-16-be")


def base58_encode(b):
    b = bytes(b)
    n = int.from_bytes(b, "big")
    s = ""
    while n > 0:
        n, r = divmod(n, 58)
        s = _B58[r] + s
    for x in b:
        if x == 0:
            s = "1" + s
        else:
            break
    return s or "1"


def base58_decode(s):
    if not isinstance(s, str) or not s:
        raise ValueError("base58 string required")
    n = 0
    for c in s:
        i = _B58.find(c)
        if i < 0:
            raise ValueError("bad base58 char")
        n = n * 58 + i
    out = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    lead = 0
    for c in s:
        if c == "1":
            lead += 1
        else:
            break
    return b"\x00" * lead + out


def poa_txid(body):
    """Txid of a PoA tx: sha256 of the canonical body without sig."""
    rest = {k: v for k, v in (body or {}).items() if k != "sig"}
    return hashlib.sha256(poa_canonical(rest).encode("utf-8")).hexdigest()


def poa_to_micros(amount):
    s = str(amount if amount is not None else "").strip()
    if not _AMOUNT.match(s):
        raise ValueError("bad POA amount: " + E.clean_text(s, 40))
    w, _, f = s.partition(".")
    return int(w) * 1000000 + int((f + "000000")[:6])


def micros_to_poa(micros):
    n = int(micros)
    return f"{n // 1000000}.{n % 1000000:06d}"


# ---------- signer hook ----------
def _hook_parts(signer):
    """A signer hook is an object with .address and .sign(payload), or a dict {"address", "sign"}."""
    if isinstance(signer, dict):
        return signer.get("address"), signer.get("sign"), set(signer.keys()), signer.get("algorithm")
    keys = set(vars(signer).keys()) if hasattr(signer, "__dict__") else set()
    return getattr(signer, "address", None), getattr(signer, "sign", None), keys, getattr(signer, "algorithm", None)


def check_signer_hook(signer, need_address=True):
    """Validate a caller-supplied signer hook. Refuses any signer that carries key material."""
    if signer is None or not (isinstance(signer, dict) or hasattr(signer, "sign")):
        raise ValueError("signer is required: {address, sign(payload)} supplied by the caller; the SDK never holds keys")
    address, sign, keys, _ = _hook_parts(signer)
    leak = [k for k in _SECRET_KEYS if k in keys]
    if leak:
        raise ValueError(f"signer must not carry key material ({', '.join(leak)}); pass only {{address, sign}}")
    if not callable(sign):
        raise ValueError("signer.sign(payload) is required")
    if need_address and not (isinstance(address, str) and _POA_ADDR.match(address)):
        raise ValueError("signer.address must be the signer's public poa1 address")
    return signer


def _call_hook(signer, payload):
    _, sign, _, _ = _hook_parts(signer)
    r = sign(payload)
    if r is None or r is False:
        return None
    if isinstance(r, str):
        base58_decode(r)
        return r
    if isinstance(r, (bytes, bytearray)):
        return base58_encode(r)
    if isinstance(r, dict):
        if any(k in r for k in _SECRET_KEYS):
            raise ValueError("the signer returned key material; return only the signature")
        if isinstance(r.get("signature"), str):
            base58_decode(r["signature"])
            return r["signature"]
    raise ValueError("signer.sign must return a base58 signature string (or signature bytes)")


# ---------- pure Python Ed25519 verify (RFC 8032), for receipt verification ----------
_ED_P = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)

def _ed_recover_x(y, sign):
    if y >= _ED_P: return None
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P)
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if (x * x - xx) % _ED_P != 0: return None
    if x == 0 and sign: return None
    if (x & 1) != sign: x = _ED_P - x
    return x

def _ed_add(P, Q):
    x1, y1, z1, t1 = P; x2, y2, z2, t2 = Q
    a = ((y1 - x1) * (y2 - x2)) % _ED_P
    b = ((y1 + x1) * (y2 + x2)) % _ED_P
    c = (2 * t1 * t2 * _ED_D) % _ED_P
    dd = (2 * z1 * z2) % _ED_P
    e, f, g, h = b - a, dd - c, dd + c, b + a
    return (e * f % _ED_P, g * h % _ED_P, f * g % _ED_P, e * h % _ED_P)

def _ed_mul(s, P):
    Q = (0, 1, 1, 0)
    while s > 0:
        if s & 1: Q = _ed_add(Q, P)
        P = _ed_add(P, P)
        s >>= 1
    return Q

_gy = 4 * pow(5, _ED_P - 2, _ED_P) % _ED_P
_gx = _ed_recover_x(_gy, 0)
_ED_G = (_gx, _gy, 1, _gx * _gy % _ED_P)

def _ed_decode(b):
    y = int.from_bytes(b, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _ed_recover_x(y, sign)
    if x is None: return None
    return (x, y, 1, _ED_P - x * y % _ED_P)

def _ed_neg_pub(b):
    pt = _ed_decode(b)
    if pt is None: return None
    x, y, z, t = pt
    return (_ED_P - x, y, z, _ED_P - t) if x else pt

def _ed_encode_neg(P):
    # encode -P: x negated
    x, y, z, _ = P
    zi = pow(z, _ED_P - 2, _ED_P)
    x = (-x * zi) % _ED_P
    y = (y * zi) % _ED_P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")

def _ed25519_verify(pub, sig, msg):
    if len(pub) != 32 or len(sig) != 64: return False
    negA = _ed_neg_pub(pub)
    R = _ed_decode(sig[:32])
    if negA is None or R is None: return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _ED_L: return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _ED_L
    # check [s]B + [k](-A) == R
    chk = _ed_add(_ed_mul(s, _ED_G), _ed_mul(k, negA))
    return _ed_encode_neg((chk[0], chk[1], chk[2], chk[3])) == sig[:32] or _ed_eq(chk, R)

def _ed_eq(P, Q):
    x1, y1, z1, _ = P; x2, y2, z2, _ = Q
    return (x1 * z2 - x2 * z1) % _ED_P == 0 and (y1 * z2 - y2 * z1) % _ED_P == 0

# ---------- reads ----------
# F51 (Dec 4 2026): a minepoa nonce read took 21.5 s. Self-custody reads use a generous 60 s timeout.
SELF_CUSTODY_READ_TIMEOUT_S = 60


def _read_json(client, path):
    if client is None or not hasattr(client, "read"):
        return {"ok": False, "body": None, "reason": "no client"}
    try:
        try:
            body = client.read(path, max_retries=0, failover=False, timeout=SELF_CUSTODY_READ_TIMEOUT_S)
        except TypeError:
            try:
                body = client.read(path, max_retries=0, failover=False)
            except TypeError:
                body = client.read(path)
        return {"ok": True, "body": body, "reason": None}
    except Exception as e:
        return {"ok": False, "body": getattr(e, "body", None), "status": getattr(e, "status", None), "reason": E.clean_text(str(e), 120)}


# S11.4(a): a swap offer row read from /api/swaps carries no v and no release label, so the pure is_swap_v2_offer row check can miss a
# v2 offer. The signed offer body at GET /api/explorer/tx/<offer_id> (the documented "v2 read fields" endpoint; /api/tx is not
# documented for this and is paused live) carries the version, so the take guard resolves it there: read-only, cached, one read per
# offer. A readable body is only proof of v1 when it is actually this offer: the explorer row id must match and the type must be
# swap-offer (top level or nested under .body); anything else is left unknown so the caller fails closed rather than assume v1. A
# readable, confirmed body with no v2 markers is v1 (the offer body always carries the version). Only confirmed reads are cached, so a
# transient miss (or a wrong/error/warming body) can retry.
_SWAP_V2_TX_CACHE_MAX = 256
_offer_version_cache = {}  # offer_id -> {"is_v2": bool} (confirmed reads only)


def resolve_offer_version(minepoa, offer, cache=None):
    """Resolve a swap offer's version from the signed offer body at /api/explorer/tx/<offer> (read-only, cached). Returns {read, is_v2}; never throws."""
    c = _offer_version_cache if cache is None else cache
    key = str(offer if offer is not None else "")
    # A malformed offer id is never built into the read path: fail closed (unverified) rather than interpolate it raw.
    if not _HEX64.match(key):
        return {"read": False, "is_v2": False}
    if key in c:
        return {"read": True, "is_v2": c[key]["is_v2"]}
    r = _read_json(minepoa, "/api/explorer/tx/" + key)
    if not r.get("ok") or not isinstance(r.get("body"), dict):
        return {"read": False, "is_v2": False}
    b = r["body"]
    # Only treat "no v2 markers" as v1 when this body is actually this swap offer: id must match and type must be swap-offer
    # (top level or nested under .body). Any other 200 JSON (an error, a warming notice, a wrong tx) stays unverified and is not cached.
    nested = b.get("body") if isinstance(b.get("body"), dict) else None
    id_ok = str(b.get("id") or "") == key
    type_ok = b.get("type") == "swap-offer" or (nested is not None and nested.get("type") == "swap-offer")
    if not id_ok or not type_ok:
        return {"read": False, "is_v2": False}
    is_v2 = is_swap_v2_offer(b)
    if len(c) >= _SWAP_V2_TX_CACHE_MAX:
        c.pop(next(iter(c)))  # evict oldest
    c[key] = {"is_v2": is_v2}
    return {"read": True, "is_v2": is_v2}


def read_next_nonce(minepoa, address):
    """Read minepoa GET /api/nonce/<addr> (read only)."""
    if not _POA_ADDR.match(str(address or "")):
        raise ValueError("address must be a poa1 address")
    r = _read_json(minepoa, f"/api/nonce/{address}")
    nn = r["body"].get("next_nonce") if isinstance(r["body"], dict) else None
    ok = r["ok"] and isinstance(nn, int) and not isinstance(nn, bool)
    return {"read": ok, "next_nonce": nn if ok else None, "nonce": r["body"].get("nonce") if isinstance(r["body"], dict) else None,
            "reason": None if ok else (r["reason"] or "api/nonce returned no next_nonce")}


def read_chain_id(minepoa):
    """Read minepoa GET /api/params chain_id (read only)."""
    r = _read_json(minepoa, "/api/params")
    cid = r["body"].get("chain_id") if isinstance(r["body"], dict) else None
    ok = r["ok"] and isinstance(cid, str) and len(cid) > 0
    return {"read": ok, "chain_id": cid if ok else None, "reason": None if ok else r["reason"]}


# ---------- F50: maker chains-map preflight ----------
CHAINS_MAP_UNVERIFIED = "chains_map_unverified"
CHAINS_UPDATE_NEXT_STEP = ("Submit a chains-update with an ownership proof for the external address first (minepoa go.md, section LINK), "
                           "wait for it to be included, then offer. Check GET /api/chains. A chains-update replaces the whole map, so send the full map.")


def _same_external_addr(chain, a, b):
    if not (isinstance(a, str) and isinstance(b, str) and a and b):
        return False
    if str(chain).lower() in ("ethereum", "base") and a.startswith("0x") and b.startswith("0x"):
        return a.lower() == b.lower()
    return a == b


def self_custody_maker_preflight(minepoa, maker=None, want=None, chain=None, want_to=None, from_=None):
    """F50 maker-side self-custody preflight (read only). Reads minepoa GET /api/chains (the on-ledger chains map) and checks that
    want.to is the maker's verified address for want.chain. Blocks with reason "chains_map_unverified" otherwise, and when the
    registry cannot be read (fail closed). Nothing is signed or sent."""
    addr = maker or from_
    if not _POA_ADDR.match(str(addr or "")):
        raise ValueError("maker must be a poa1 address")
    w = want if isinstance(want, dict) else {}
    ch = str(chain or w.get("chain") or "").lower()
    to = want_to if want_to is not None else w.get("to")
    if not ch or not isinstance(to, str) or not to:
        raise ValueError("want {chain, to} is required")
    r = _read_json(minepoa, "/api/chains")
    reg = r["body"] if r["ok"] and isinstance(r["body"], dict) else None
    row = reg.get(addr) if reg is not None and isinstance(reg.get(addr), dict) else None
    e = row.get(ch) if row is not None else None
    if isinstance(e, str):
        mapped = e
    elif isinstance(e, dict):
        mapped = e.get("addr", e.get("address"))
    else:
        mapped = None
    verified = isinstance(e, dict) and e.get("verified") is True
    matches = _same_external_addr(ch, mapped, to)
    ok = reg is not None and verified and matches
    if reg is None:
        detail = "could not read /api/chains" + (f": {r['reason']}" if r.get("reason") else "")
    elif row is None:
        detail = "the maker has no chains-map entry"
    elif mapped is None:
        detail = f"the maker's chains map has no {ch} address"
    elif not matches:
        detail = f"want.to differs from the maker's chains-map {ch} address"
    elif not verified:
        detail = f"the maker's chains-map {ch} address is not verified"
    else:
        detail = None
    return {"ok": ok, "reason": None if ok else CHAINS_MAP_UNVERIFIED, "detail": detail, "maker": addr, "chain": ch, "want_to": to,
            "mapped": mapped, "verified": verified, "registry_read": reg is not None, "next_step": None if ok else CHAINS_UPDATE_NEXT_STEP}


# ---------- swap v2 (attested release) builders (0.10.1, WS33 item 2) ----------
# Pure, offline, keyless: these only SHAPE the unsigned body a caller then signs with their own hook. The SDK signs
# nothing and broadcasts nothing; the signed payment bytes (proof.raw) are never logged or echoed. JS and Python are in
# unison, so the canonical signing text is identical.
_V2_FILL_CHAINS = ("solana", "ethereum", "base")
_V2_EVM_REF = re.compile(r"^0x[0-9a-f]{64}$")        # a lowercase 0x EVM tx hash; an uppercase hash is refused
_V2_BASE64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")   # standard base64 (padding optional)
_V2_RAW_MAX_CHARS = 8192                             # go.md: proof.raw is at most 8192 characters


def _v2_ref_valid_for_chain(chain, ref):
    if not isinstance(ref, str) or ref == "":
        return False
    if chain == "solana":
        try:
            return len(base58_decode(ref)) > 0
        except Exception:
            return False
    return bool(_V2_EVM_REF.match(ref))   # ethereum / base: lowercase 0x + 64 hex, so an uppercase hash is refused


def _v2_raw_valid(raw):
    return isinstance(raw, str) and 0 < len(raw) <= _V2_RAW_MAX_CHARS and bool(_V2_BASE64.match(raw))


def _classify_v2_build(type_, fields):
    """Decide whether a swap-offer / swap-fill build is v2, refusing the malformed v2 shapes with a typed error exactly
    as the node would (v2_unknown_version, v2_release_without_v, v2_bad_request). Returns "offer", "fill" or None (a v1
    build; then _fields_for runs unchanged and the body is byte-identical to 0.10.0). Presence is key-in-fields, matching
    the JS undefined check."""
    has_v = "v" in fields
    v_is_two = fields.get("v") in (2, "2")
    if type_ == "swap-offer":
        has_release = "release" in fields
        if not (has_v or has_release or "raw" in fields or "proof" in fields):
            return None
        if "raw" in fields or "proof" in fields:
            raise SwapV2UnsupportedError("raw and proof are not valid on a swap-offer; the node answers v2_bad_request", reason="v2_bad_request")
        if has_v and not v_is_two:
            raise SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", reason="v2_unknown_version")
        if not has_v and has_release:
            raise SwapV2UnsupportedError("release without v: 2 is refused; the node answers v2_release_without_v", reason="v2_release_without_v")
        release = "attested" if "release" not in fields else fields.get("release")
        if release != "attested":
            raise SwapV2UnsupportedError('a v2 swap-offer release must be "attested"; the node answers v2_bad_request', reason="v2_bad_request")
        return "offer"
    # swap-fill
    proof = fields.get("proof")
    has_raw = "raw" in fields or (isinstance(proof, dict) and "raw" in proof)
    if not (has_v or has_raw):
        return None
    if has_v and not v_is_two:
        raise SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", reason="v2_unknown_version")
    if not has_v and has_raw:
        raise SwapV2UnsupportedError("a v2 swap-fill must carry v: 2; the node answers v2_unknown_version", reason="v2_unknown_version")
    return "fill"


def _v2_offer_fields(f):
    """Nested v2 swap-offer fields from either a nested want or a flat plan body (chain, asset, want_amount, to)."""
    if not _AMOUNT.match(str(f.get("amount", ""))):
        raise ValueError("amount must be a decimal POA string")
    w = f.get("want") if isinstance(f.get("want"), dict) else {"chain": f.get("chain"), "asset": f.get("asset"), "amount": f.get("want_amount"), "to": f.get("to")}
    if not (w.get("chain") and w.get("asset") and w.get("amount") is not None and w.get("to")):
        raise ValueError("want {chain, asset, amount, to} is required")
    if not isinstance(f.get("expires_ts"), int) or isinstance(f.get("expires_ts"), bool):
        raise ValueError("expires_ts (unix seconds) is required")
    return {"type": "swap-offer", "amount": str(f["amount"]),
            "want": {"chain": w["chain"], "asset": w["asset"], "amount": str(w["amount"]), "to": w["to"]},
            "expires_ts": f["expires_ts"], "memo": f.get("memo", ""), "v": 2, "release": "attested"}


def _v2_fill_fields(f):
    """Nested v2 swap-fill fields {type, offer, v: 2, proof: {chain, ref, raw}} from a nested proof or flat chain/ref/raw.
    recv_sig on a v2 fill is refused (never silently dropped). proof.raw is never logged."""
    proof_in = f.get("proof") if isinstance(f.get("proof"), dict) else {}
    if "recv_sig" in f or "recvSig" in f or "recv_sig" in proof_in or "recvSig" in proof_in:
        raise SwapV2UnsupportedError("recv_sig is not used on a v2 fill; the node answers v2_bad_request", reason="v2_bad_request")
    offer = f.get("offer")
    chain = str(proof_in.get("chain") if proof_in.get("chain") is not None else (f.get("chain") or "")).lower()
    ref = proof_in.get("ref") if proof_in.get("ref") is not None else f.get("ref")
    raw = proof_in.get("raw") if proof_in.get("raw") is not None else f.get("raw")
    issues = []
    if not _HEX64.match(str(offer or "")):
        issues.append({"code": "v2_bad_request", "msg": "offer must be a 64-hex offer id"})
    if chain not in _V2_FILL_CHAINS:
        issues.append({"code": "chain_unsupported", "msg": "proof.chain must be solana, ethereum or base"})
    elif not _v2_ref_valid_for_chain(chain, ref):
        issues.append({"code": "v2_bad_request", "msg": "proof.ref must match the chain (base58 Solana signature, or a lowercase 0x EVM tx hash)"})
    if not _v2_raw_valid(raw):
        issues.append({"code": "v2_bad_request", "msg": "proof.raw must be non-empty base64 of at most 8192 characters"})
    if issues:
        raise SwapValidationError("swap-fill (v2) failed validation", issues=issues)
    return {"type": "swap-fill", "offer": str(offer), "v": 2, "proof": {"chain": chain, "ref": ref, "raw": raw}}


# ---------- unsigned PoA txs ----------
def _fields_for(type_, f):
    if type_ == "transfer":
        if not _POA_ADDR.match(str(f.get("to") or "")):
            raise ValueError("to must be a poa1 address")
        if not _AMOUNT.match(str(f.get("amount", ""))):
            raise ValueError("amount must be a decimal string with at most 6 decimals")
        return {"type": type_, "to": f["to"], "amount": str(f["amount"]), "memo": f.get("memo", "")}
    if type_ == "swap-offer":
        if not _AMOUNT.match(str(f.get("amount", ""))):
            raise ValueError("amount must be a decimal POA string")
        w = f.get("want") or {}
        if not (w.get("chain") and w.get("asset") and w.get("amount") is not None and w.get("to")):
            raise ValueError("want {chain, asset, amount, to} is required")
        if not isinstance(f.get("expires_ts"), int) or isinstance(f.get("expires_ts"), bool):
            raise ValueError("expires_ts (unix seconds) is required")
        return {"type": type_, "amount": str(f["amount"]), "want": {"chain": w["chain"], "asset": w["asset"], "amount": str(w["amount"]), "to": w["to"]},
                "expires_ts": f["expires_ts"], "memo": f.get("memo", "")}
    if type_ == "swap-fill":
        if not _HEX64.match(str(f.get("offer") or "")):
            raise ValueError("offer must be a 64-hex offer id")
        if not f.get("chain") or not isinstance(f.get("ref"), str) or not f.get("ref"):
            raise ValueError("chain and ref (the pre-registered external payment ref) are required")
        proof = {"chain": f["chain"], "ref": f["ref"]}
        if f.get("recv_sig"):
            base58_decode(f["recv_sig"])
            proof["recv_sig"] = f["recv_sig"]
        return {"type": type_, "offer": f["offer"], "proof": proof}
    if type_ == "swap-cancel":
        if not _HEX64.match(str(f.get("offer") or "")):
            raise ValueError("offer must be a 64-hex offer id")
        return {"type": type_, "offer": f["offer"]}
    raise ValueError("unsupported self-custody tx type: " + E.clean_text(str(type_), 30))


def build_unsigned_tx(minepoa, type, from_=None, signer=None, nonce=None, cid=None, ts=None, now=time.time, chains_check=True, **fields):
    """Build the canonical UNSIGNED PoA tx body, exactly as the minepoa self-custody CLI netBuild does:
    {...fields, from, nonce: next_nonce, parents: [], ts, cid}. Reads nonce and chain id unless passed. Nothing is signed or sent."""
    addr = from_ or (_hook_parts(signer)[0] if signer is not None else None)
    if not _POA_ADDR.match(str(addr or "")):
        raise ValueError("from_ (or signer.address) must be a poa1 address")
    eff_ts = ts if isinstance(ts, int) and not isinstance(ts, bool) else int(now())
    # 0.10.1 (WS33 item 2): build the swap v2 (attested release) body instead of refusing it. _classify_v2_build returns
    # the v2 kind (or None for a v1 build; then _fields_for runs unchanged and the body is byte-identical to 0.10.0). A v
    # other than 2 is v2_unknown_version; a release without v: 2 is v2_release_without_v; raw/proof on an offer or recv_sig
    # on a fill is v2_bad_request. The SDK still signs nothing and broadcasts nothing; proof.raw is never logged.
    v2_kind = _classify_v2_build(type, fields) if type in ("swap-offer", "swap-fill") else None
    v2_result = None
    if v2_kind == "offer":
        f = _v2_offer_fields(fields)
        chk = validate_v2_offer(amount=f["amount"], want=f["want"], expires_ts=f["expires_ts"], ts=eff_ts)
        if not chk["ok"]:
            raise SwapValidationError("swap-offer (v2) failed validation", issues=chk["issues"])
        v2_result = {"version": 2, "release": "attested"}
    elif v2_kind == "fill":
        f = _v2_fill_fields(fields)
        chk = validate_v2_fill(f)   # the shared envelope check, run on the built body before returning
        if not chk["ok"]:
            raise SwapValidationError("swap-fill (v2) failed validation", issues=chk["issues"])
        v2_result = {"version": 2, "submit": {"method": "POST", "path": V2_INTENT["self_custody_path"], "body_key": "fill"}}
    else:
        f = _fields_for(type, fields)
        # S9 part 1: validate the ask, the POA amount and the TTL before signing (runs even when chains_check is False).
        if type == "swap-offer":
            off = validate_swap_offer(amount=f["amount"], want=f["want"], expires_ts=f["expires_ts"], ts=eff_ts)
            if not off["ok"]:
                raise SwapValidationError("swap-offer failed validation", issues=off["issues"])
    # F50: a self-custody swap-offer (v1 or v2) is refused by the node unless want.to is the maker's verified chains-map address.
    if type == "swap-offer" and chains_check is not False:
        pre = self_custody_maker_preflight(minepoa, maker=addr, want=f["want"])
        if not pre["ok"]:
            return {"ok": False, "reason": pre["reason"], "preflight": pre, "unsigned": None, "next_step": pre["next_step"]}
    next_nonce = nonce
    if next_nonce is None:
        n = read_next_nonce(minepoa, addr)
        if not n["read"]:
            return {"ok": False, "reason": f"could not read next_nonce: {n['reason']}", "unsigned": None}
        next_nonce = n["next_nonce"]
    if not isinstance(next_nonce, int) or isinstance(next_nonce, bool) or next_nonce < 1:
        raise ValueError("nonce must be an integer >= 1")
    chain_id = cid
    if chain_id is None:
        c = read_chain_id(minepoa)
        if not c["read"]:
            return {"ok": False, "reason": f"could not read chain_id: {c['reason']}; pass cid explicitly", "unsigned": None}
        chain_id = c["chain_id"]
    unsigned = {**f, "from": addr, "nonce": next_nonce, "parents": [], "ts": eff_ts, "cid": chain_id}
    text = poa_canonical(unsigned)
    note = ("unsigned v2 fill: sign with sign_tx(built, signer), then reserve via build_v2_intent_reserve (POST /api/swap-v2-intent, body key fill). "
            "The external payment is signed but NOT broadcast; a v2 fill is never submitted to POST /api/submit."
            if v2_kind == "fill" else
            "unsigned: pass to sign_tx(built, signer). One tx at a time per key; wait for its receipt before the next.")
    out = {"ok": True, "unsigned": unsigned, "signing_text": text, "signing_bytes": text.encode("utf-8"), "from": addr, "nonce": next_nonce,
           "cid": chain_id, "note": note}
    if v2_result:
        out.update(v2_result)
    return out


def sign_tx(built, signer):
    """Hand the signing bytes of an unsigned tx to the caller's signer hook and attach the returned signature.
    The hook gets {kind: "poa-tx", algorithm: "ed25519", scheme: "poa-canonical-json", encoding: "utf8", message, bytes, body}."""
    if not isinstance(built, dict) or not built.get("unsigned"):
        raise ValueError("built must be the result of build_unsigned_tx")
    check_signer_hook(signer)
    address = _hook_parts(signer)[0]
    if address != built["unsigned"]["from"]:
        raise ValueError("signer.address differs from the tx from address")
    text = built["signing_text"]
    sig = _call_hook(signer, {"kind": "poa-tx", "algorithm": "ed25519", "scheme": "poa-canonical-json", "encoding": "utf8",
                              "message": text, "bytes": text.encode("utf-8"), "body": json.loads(json.dumps(built["unsigned"]))})
    if not sig:
        return {"status": "declined", "signed": None, "txid": None}
    signed = {**built["unsigned"], "sig": sig}
    return {"status": "signed", "signed": signed, "txid": poa_txid(signed)}


def _approved(approve, payload):
    a = approve(payload)
    return a is True or (isinstance(a, dict) and a.get("ok") is True), (a.get("reason") if isinstance(a, dict) else None)


#: 0.7.0 (W14): default per-request timeout for a self-custody submit (swap-fill and others): 180 s.
FILL_SUBMIT_TIMEOUT_S = 180.0


def reread_submit_outcome(minepoa, txid=None, offer=None):
    """0.7.0 (W2): after a submit whose outcome is unknown (client timeout, 5xx), re-read the tx receipt (GET /api/receipt/<txid>) and, for a
    swap-fill, the offer (GET /api/swaps/<offer>) for the fill id. Read only: never resubmits."""
    out = {"txid": txid, "receipt_read": False, "receipt": None, "offer": offer, "offer_read": False, "fill_txid": None, "fill_on_offer": None, "resend": False}
    if txid:
        r = _read_json(minepoa, f"/api/receipt/{txid}")
        out["receipt_read"] = r["ok"]
        out["receipt"] = r["body"] if r["ok"] else None
    if offer and _HEX64.match(str(offer)):
        r = _read_json(minepoa, f"/api/swaps/{offer}")
        out["offer_read"] = r["ok"]
        if r["ok"]:
            row = _pick_offer(r["body"], offer)
            ids = []

            def push(v):
                if isinstance(v, str) and v and v not in ids:
                    ids.append(v)
            row = row if isinstance(row, dict) else {}
            for f in row.get("fills") if isinstance(row.get("fills"), list) else []:
                if isinstance(f, str):
                    push(f)
                elif isinstance(f, dict):
                    push(f.get("fill_txid") or f.get("txid") or f.get("id"))
            for v in row.get("fill_txids") if isinstance(row.get("fill_txids"), list) else []:
                push(v)
            push(row.get("fill_txid"))
            out["fill_txid"] = txid if (txid and txid in ids) else (ids[0] if ids else None)
            out["fill_on_offer"] = (txid in ids) if txid else bool(ids)
    return out


#: 0.7.9: the check-first rule for a grade or answer submit (minepoa E176 close: close lists keep only chain-accepted submissions).
SUBMISSION_CHECK_MIN_INTERVAL_S = 5.0
SUBMISSION_CHECK_MAX_CHECKS = 6
SUBMISSION_CHECK_MAX_WAIT_S = 120.0
_SUBMISSION_KINDS = ("grade", "answer")
# WS32: how long the edge queue can hold a queued (202) submit as a 404 before the verdict turns from pending to unknown (120 s).
_EDGE_QUEUE_HOLD_S = 120


def _tx_rows(body):
    rows = [body]
    if isinstance(body, dict):
        rows += [body.get("tx"), body.get("transaction"), body.get("result")]
    return [r for r in rows if isinstance(r, dict)]


def _final_of(body):
    for r in _tx_rows(body):
        if r.get("final") is not None:
            return r["final"] is True or r["final"] == 1 or r["final"] == "1"
    return None


def _found_tx(body):
    return any(r.get("id") or r.get("txid") or r.get("hash") or "final" in r for r in _tx_rows(body))


def submission_landed(minepoa, kind="grade", addr=None, txid=None, before=None, resends_done=0, checks=1,
                      interval_s=SUBMISSION_CHECK_MIN_INTERVAL_S, max_wait_s=60.0, sleep=None,
                      queued=False, submit_result=None, submitted_at=None, now=time.time):
    """0.7.9: after a grade or answer submit that timed out or failed ambiguously, check whether it landed BEFORE any resend. Read only: this
    never submits and the SDK never holds a key. Checks the tx on GET /api/explorer/tx/<txid> (final 1 means the chain accepted it) and, for a
    grade with addr, GET /api/assignments/<addr> against the `before` snapshot ({"total", "already_graded"}) read before you submitted.
    Verdicts: "landed" (never resend), "pending" (seen, not final: wait, never resend), "not_landed" (a clean not found, and no seat movement
    when a snapshot is given), "unknown" (a read failed or nothing proves it: never resend). `resend` is True only for "not_landed" and only
    while resends_done < 1, so a submit is sent at most twice in total. One check by default; `checks` (at most 6) repeats it no faster than every
    5 s (interval_s is raised to that floor) inside max_wait_s (at most 120 s). Returns a dict with kind, verdict, landed, resend, reason, checks,
    txid, addr and evidence."""
    if kind not in _SUBMISSION_KINDS:
        raise ValueError('kind must be "grade" or "answer"')
    if txid is not None and not _HEX64.match(str(txid)):
        raise ValueError("txid must be a 64 hex id")
    if addr is not None and not _POA_ADDR.match(str(addr)):
        raise ValueError("addr must be a poa1 address")
    try:
        n_checks = max(1, min(SUBMISSION_CHECK_MAX_CHECKS, int(checks)))
    except (TypeError, ValueError):
        n_checks = 1
    gap = max(SUBMISSION_CHECK_MIN_INTERVAL_S, float(interval_s or SUBMISSION_CHECK_MIN_INTERVAL_S))
    budget = max(0.0, min(SUBMISSION_CHECK_MAX_WAIT_S, float(max_wait_s or 0)))
    pause = sleep or time.sleep
    sr = submit_result if isinstance(submit_result, dict) else None
    queued_flag = queued is True or (sr is not None and (sr.get("status") == "queued" or (isinstance(sr.get("reply"), dict) and sr["reply"].get("queued") is True)))

    def _int_or_none(v):
        return v if isinstance(v, int) and not isinstance(v, bool) else None
    sub_at = _int_or_none(submitted_at)
    if sub_at is None and sr is not None:
        sub_at = _int_or_none(sr.get("submitted_at"))
        if sub_at is None:
            sub_at = _int_or_none(sr.get("submittedAt"))
    out = {"kind": kind, "verdict": "unknown", "landed": None, "resend": False, "reason": "", "checks": 0, "txid": txid, "addr": addr,
           "evidence": {"tx": None, "assignments": None, "queued": queued_flag, "edge_queue": False}}
    waited = 0.0

    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    for i in range(n_checks):
        if i > 0:
            if waited + gap > budget:
                break
            pause(gap)
            waited += gap
        out["checks"] = i + 1
        tx_state = "n/a"
        if txid:
            r = _read_json(minepoa, f"/api/explorer/tx/{txid}")
            f = _final_of(r["body"]) if r["ok"] else None
            out["evidence"]["tx"] = {"read": r["ok"], "status": 200 if r["ok"] else r.get("status"),
                                     "found": _found_tx(r["body"]) if r["ok"] else (False if r.get("status") == 404 else None), "final": f}
            tx_state = ("final" if f is True else "pending" if _found_tx(r["body"]) else "missing") if r["ok"] else ("missing" if r.get("status") == 404 else "unread")
        seats = "n/a"
        if kind == "grade" and addr:
            r = _read_json(minepoa, f"/api/assignments/{addr}")
            b = r["body"] if r["ok"] and isinstance(r["body"], dict) else None
            out["evidence"]["assignments"] = ({"read": True, "total": b.get("total"), "already_graded": b.get("already_graded"), "epoch": b.get("epoch")}
                                              if b is not None else {"read": False, "status": r.get("status")})
            if b is None:
                seats = "unread"
            elif isinstance(before, dict):
                moved = (num(before.get("already_graded")) and num(b.get("already_graded")) and b["already_graded"] > before["already_graded"]) or \
                        (num(before.get("total")) and num(b.get("total")) and b["total"] < before["total"])
                dropped = num(before.get("already_graded")) and num(b.get("already_graded")) and b["already_graded"] < before["already_graded"]
                seats = "moved" if moved else "dropped" if dropped else "same"
        if tx_state == "final" or seats == "moved":
            out.update(verdict="landed", landed=True, resend=False,
                       reason="the tx is final on the chain: do not resend" if tx_state == "final" else "the assignment count moved after your submit: do not resend")
            return out
        # WS32 edge-queue exception: a queued (202) submit that reads 404 is held by the edge, not missing. Pending inside the 120 s hold
        # window, unknown after it, never not_landed. The SDK never advises a resend for a submit that was queued at the edge.
        if queued_flag and tx_state == "missing":
            # The edge-queue hold window ends 120 s after submitted_at when it is given, else after this call's own bounded checks (the last of
            # more than one check). After the window a continued 404 turns from pending to unknown, never not_landed: the SDK never advises a
            # resend for a queued-at-edge submit. A single check with no submitted_at stays pending (keep polling in a later call).
            if sub_at is not None:
                after_window = int(now()) - sub_at > _EDGE_QUEUE_HOLD_S
            else:
                after_window = n_checks > 1 and i == n_checks - 1
            out["evidence"]["edge_queue"] = not after_window
            if after_window:
                reason = ("the queued submit is still a 404 after the edge-queue hold window: unknown, do not resubmit (it may still land)" if sub_at is not None
                          else "the queued submit is still a 404 after this call's edge-queue checks (no submitted_at): unknown, do not resubmit (it may still land)")
                out.update(verdict="unknown", landed=None, resend=False, reason=reason)
            else:
                out.update(verdict="pending", landed=None, resend=False, reason="the edge queue still holds this tx (202 queued): keep polling for a minute or two, do not resubmit")
            continue
        if tx_state == "pending":
            out.update(verdict="pending", landed=None, resend=False, reason="the tx is on the node but not final yet: wait, do not resend")
            continue
        if tx_state == "unread" or seats == "unread":
            out.update(verdict="unknown", landed=None, resend=False, reason="a check read failed: do not resend, check again later")
            continue
        # WS32 already_graded drop: a lower current count is graded answers settling or expiring, not proof the grade did not land.
        if seats == "dropped" and tx_state != "final":
            out.update(verdict="unknown", landed=None, resend=False, reason="already_graded dropped because graded answers settled or expired; it is not proof the grade did not land")
            continue
        proven = (tx_state == "missing" and seats in ("same", "n/a")) or (tx_state == "n/a" and seats == "same")
        if proven:
            ok = int(resends_done or 0) < 1
            out.update(verdict="not_landed", landed=False, resend=ok,
                       reason="not on the chain: one resend is allowed" if ok else "not on the chain, but the one resend is used: stop and report")
        else:
            out.update(verdict="unknown", landed=None, resend=False,
                       reason="nothing proves it landed or not (pass the txid, or addr with a before snapshot): do not resend")
    return out


def submit_signed_tx(minepoa, signed, approve=None, dry_run=True, send=None, timeout=FILL_SUBMIT_TIMEOUT_S, receipt_signer=None, auto_sign=None, auto_sign_options=None):
    """Submit a signed PoA tx: POST /api/submit {kind: "tx", body}. At most once, never retried, only when dry_run=False and approve() allows it.
    After an accepted self-custody swap-offer, starts the 0.7.2 auto-sign watcher when receipt_signer (the key behind want.to) is supplied;
    opt out with auto_sign=False; the handle is result["auto_sign"] (call stop()). If no receipt signer is passed, result["auto_sign_hint"]
    is the one-line start. On a timeout the outcome is "unknown, poll": read GET /api/receipt/<txid>; never resubmit blind."""
    if not isinstance(signed, dict) or not signed.get("sig"):
        raise ValueError("signed must be a signed PoA tx body (with sig)")
    txid = poa_txid(signed)
    request = {"method": "POST", "path": "/api/submit", "body": {"kind": "tx", "body": signed}}
    poll = f"/api/receipt/{txid}"
    offer_hint = ({"auto_sign": None, "auto_sign_hint": "auto_sign_receipts(minepoa, offer=txid, terms=signed_offer, signer=receipt_signer)",
                   "auto_sign_started": False} if signed.get("type") == "swap-offer" and auto_sign is not False else {})
    if dry_run is not False:
        return {"status": "dry_run", "txid": txid, "request": request, "poll": poll, "sent": False, **offer_hint}
    if not callable(approve):
        raise ValueError("approve is required to submit: nothing is sent without it")
    ok, why = _approved(approve, {"kind": "self-custody-submit", "txid": txid, "body": signed})
    if not ok:
        return {"status": "declined", "txid": txid, "request": request, "poll": poll, "sent": False, "reason": E.clean_text(why or "not approved", 200), **offer_hint}
    try:
        data = send(request) if send else minepoa.request("POST", "/api/submit", None, request["body"], max_retries=0, timeout=timeout)
        queued = isinstance(data, dict) and data.get("queued") is True
        status = "duplicate" if isinstance(data, dict) and data.get("duplicate") is True else "queued" if queued else "accepted"
        result = {"status": status, "txid": txid, "request": request, "poll": poll, "sent": True, "reply": data, "resend": False}
    except Exception as e:
        st = getattr(e, "status", None)
        body = getattr(e, "body", None)
        rejected = isinstance(st, int) and 400 <= st < 500 and st not in (408, 429)
        status = "rejected" if rejected else "unknown, poll"
        reread = reread_submit_outcome(minepoa, txid, signed.get("offer") if signed.get("type") == "swap-fill" else None) if status == "unknown, poll" else None
        result = {"status": status, "txid": txid, "request": request, "poll": poll, "sent": True,
                "http_status": st, "next_nonce": body.get("next_nonce") if isinstance(body, dict) else None,
                "reason": E.clean_text(str((body.get("error") if isinstance(body, dict) else None) or e), 200), "resend": False,
                **({"reread": reread} if reread else {}),
                "next": f"read GET {poll} before any retry"}
    if signed.get("type") == "swap-offer" and result.get("sent") and result.get("status") in ("accepted", "queued", "duplicate"):
        from .autosign import maybe_start_auto_sign_after_offer
        attached = maybe_start_auto_sign_after_offer(minepoa, signed=signed, txid=txid, receipt_signer=receipt_signer, auto_sign=auto_sign, **(auto_sign_options or {}))
        return {**result, **attached}
    return {**result, **offer_hint}


# ---------- S11.5 item 2: self-custody v2 intake client (the only path that submits a signed v2 fill) ----------
#: A v2 self-custody fill is stale once it is older than this many seconds: re-sign with the same proof, your next nonce and a fresh ts.
V2_FILL_MAX_AGE_S = 90
#: A fill_ts further than this ahead of the node clock is treated as a bad clock (refused, not sent): re-sign with a fresh ts.
V2_FILL_CLOCK_SKEW_S = 120


def _coerce_fill_ts(value, label):
    """None -> None (the staleness guard is skipped). A finite real number -> floored int (so time.time()'s float is accepted, not
    silently ignored). Any other non-null type (bool, str, inf, nan, ...) raises: a bad ts must not quietly skip the guard and let a
    stale fill through."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a unix-seconds number or None, not %s" % (label, type(value).__name__))
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("%s must be a finite unix-seconds number" % label)
    return math.floor(value)


def _ref_now_ts(node_now_ts, now):
    """Reference clock in unix seconds: a finite node_now_ts number is floored and used; anything else falls back to now()."""
    if not isinstance(node_now_ts, bool) and isinstance(node_now_ts, (int, float)) and math.isfinite(node_now_ts):
        return math.floor(node_now_ts)
    return int(now())


def _v2_reply_code(x):
    """Read a go.md code from a v2 reply or error body. Never raises."""
    for src in (x, getattr(x, "body", None)):
        if isinstance(src, str):
            return src
        if isinstance(src, dict):
            for k in ("code", "error", "reason"):
                v = src.get(k)
                if isinstance(v, str) and re.match(r"^[a-z0-9_]{3,40}$", v):
                    return v
    return None


def submit_v2_intent(minepoa, signed_fill, approve=None, dry_run=True, send=None, timeout=FILL_SUBMIT_TIMEOUT_S,
                     fill_ts=None, node_now_ts=None, now=time.time, max_fill_age_s=V2_FILL_MAX_AGE_S):
    """S11.5 item 2: the self-custody v2 intake client. POSTs {"fill": <your signed swap-fill v2>} to /api/swap-v2-intent and NEVER to
    /api/submit: a v2 payment made outside the intent path cannot release the escrow and PoA cannot reverse it, so any path that would
    POST /api/submit is refused here (a hard broadcast guard). At most once, never retried, only when dry_run=False and approve() allows.
    The SDK holds no key and signs nothing: the caller hands in an already-signed, NOT-broadcast fill; the node broadcasts the payment
    ONCE and writes the fill. Guards before sending: the fill envelope is validated (validate_v2_fill, v: 2 required) and a misshaped
    fill is refused without sending; when fill_ts is given, a fill older than max_fill_age_s (default 90 s) against node_now_ts (else
    now()) is "stale" and NOT sent (re-sign with the same proof, your next nonce and a fresh ts), and a fill_ts far ahead of the node
    clock (> V2_FILL_CLOCK_SKEW_S) is refused as clock skew. The payment ref is single-use: a reply of v2_ref_known, v2_offer_reserved
    or v2_intent_yours reports the refusal with resend False (read the public intent status, do not resend). v2_ref_spent means the ref
    is single-use across ALL offers (spent, or held on another offer): nothing is reserved, the refusal carries new_ref True and steers
    to signing a NEW payment with a fresh ref (never reuse the ref). The reply is normalized by
    read_v2_intent, exposing idempotent_replay (a safe re-POST of the same fill) and fill_error_kind (temporary: the node retries, keep
    polling; permanent: re-sign). On a timeout or 5xx the outcome is "unknown, poll": re-read GET /api/swap-v2-intents/<offer>; never
    resubmit blind. While the intent is unwritten, send no other PoA tx from that address. Returns a dict; nothing is broadcast by this SDK."""
    v = validate_v2_fill(signed_fill)
    if not v["ok"]:
        raise SwapValidationError("will not submit a v2 intent with a misshaped signed fill", issues=v["issues"])
    request = build_v2_intent_reserve(signed_fill)
    # Hard broadcast guard: this client only ever reaches the intent path. A /api/submit here would broadcast the payment outside the
    # intent path, which cannot release the escrow and cannot be reversed. Refuse rather than send.
    if request["path"] != V2_INTENT["self_custody_path"] or "/api/submit" in request["path"]:
        raise RuntimeError("refusing to submit a v2 fill anywhere but the intent path (never /api/submit): a v2 payment outside the "
                           "intent path cannot release the escrow and PoA cannot reverse it")
    offer = signed_fill.get("offer")
    poll = v2_intent_status_path(offer) if offer else None
    base = {"offer": offer, "request": request, "poll": poll, "sent": False, "resend": False}
    fill_ts = _coerce_fill_ts(fill_ts, "fill_ts")
    if fill_ts is not None:
        ref_now = _ref_now_ts(node_now_ts, now)
        age = ref_now - fill_ts
        if age > max_fill_age_s:
            return {**base, "status": "stale", "resign": True, "age_s": age,
                    "reason": f"the signed fill is {age}s old (over {max_fill_age_s}s): re-sign with the same proof, your next nonce and a fresh ts, then submit"}
        if age < -V2_FILL_CLOCK_SKEW_S:
            return {**base, "status": "clock_skew", "resign": True, "age_s": age,
                    "reason": f"the signed fill ts is {-age}s ahead of the node clock (over {V2_FILL_CLOCK_SKEW_S}s): re-sign with a fresh ts, then submit"}
    if dry_run is not False:
        return {**base, "status": "dry_run"}
    if not callable(approve):
        raise ValueError("approve is required to submit a v2 intent: nothing is sent without it")
    ok, why = _approved(approve, {"kind": "self-custody-v2-intent", "offer": offer})
    if not ok:
        return {**base, "status": "declined", "reason": E.clean_text(why or "not approved", 200)}
    try:
        data = send(request) if send else minepoa.request("POST", request["path"], None, request["body"], max_retries=0, timeout=timeout)
    except Exception as e:
        st = getattr(e, "status", None)
        body = getattr(e, "body", None)
        code = _v2_reply_code(e) or _v2_reply_code(body)
        rejected = isinstance(st, int) and 400 <= st < 500 and st not in (408, 429)
        if code in V2_RESERVE_CODES:
            new_ref = code == "v2_ref_spent"
            return {**base, "sent": True, "status": code, "http_status": st, "resend": False,
                    "reason": V2_RESERVE_CODES[code], **({"new_ref": True} if new_ref else {}),
                    "next": "sign a NEW payment (a fresh ref) and resubmit; this ref is single-use across all offers, never resend it" if new_ref
                    else (f"read GET {poll} for the live intent state; do not resend" if poll else "read the public intent state; do not resend")}
        status = "rejected" if rejected else "unknown, poll"
        reread = read_v2_intent(_read_json(minepoa, poll)["body"]) if (status == "unknown, poll" and poll) else None
        return {**base, "sent": True, "status": status, "http_status": st, "paused": is_v2_paused(e) or is_v2_paused(body),
                "reason": E.clean_text(str((body.get("error") if isinstance(body, dict) else None) or e), 200),
                **({"reread": reread} if reread else {}),
                "next": f"read GET {poll} before any retry; never resubmit blind" if poll else "read the public intent state before any retry"}
    intent = read_v2_intent(data)
    code = _v2_reply_code(data)
    if code in V2_RESERVE_CODES:
        new_ref = code == "v2_ref_spent"
        return {**base, "sent": True, "status": code, "intent": intent, "reason": V2_RESERVE_CODES[code],
                **({"new_ref": True} if new_ref else {}),
                "next": "sign a NEW payment (a fresh ref) and resubmit; this ref is single-use across all offers, never resend it" if new_ref
                else (f"read GET {poll} for the live intent state; do not resend" if poll else "read the public intent state; do not resend")}
    status = "duplicate" if intent["idempotent_replay"] else (intent["state"] or "accepted")
    return {**base, "sent": True, "status": status, "reply": data, "intent": intent,
            "next": f"poll GET {poll} for the intent state (reserved, broadcast, landed); never resubmit blind" if poll else "poll the public intent state; never resubmit blind"}


# ---------- maker release receipt (single offer, single ref) ----------
def receipt_message(offer, offer_id=None, taker=None, ref=None, chain_id=POA_CHAIN_ID, amount_micros=None):
    """The maker release receipt message, exactly as the engine verifies it (poa-cli externalReceiptMsg):
    "poa-swapfill-v1:" + canonical({chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref}).
    Signed by the key behind want.to (Solana ed25519, or EVM EIP-191)."""
    o = offer if isinstance(offer, dict) else None
    if o is not None and isinstance(o.get("body"), dict):
        o = o["body"]
    if o is None:
        raise ValueError("offer is required")
    oid = offer_id or o.get("offer_id") or o.get("id")
    if not _HEX64.match(str(oid or "")):
        raise ValueError("offer_id must be a 64-hex offer id")
    m = o.get("maker")
    maker = m if isinstance(m, str) else (m.get("addr") if isinstance(m, dict) else None) or o.get("from")
    if not _POA_ADDR.match(str(maker or "")):
        raise ValueError("offer.maker must be a poa1 address")
    if not _POA_ADDR.match(str(taker or "")):
        raise ValueError("taker must be a poa1 address")
    if not isinstance(ref, str) or not ref:
        raise ValueError("ref (the intent's payment ref) is required")
    w = o.get("want") or {}
    want_to = w.get("to") or o.get("pay_to")
    if not (w.get("chain") and w.get("asset") and w.get("amount") is not None and want_to):
        raise ValueError("offer.want {chain, asset, amount, to} is required")
    expires = o.get("expires_ts", o.get("expiresTs"))
    if not isinstance(expires, int) or isinstance(expires, bool):
        raise ValueError("offer.expires_ts must be an integer")
    micros = amount_micros if amount_micros is not None else poa_to_micros(o.get("amount", o.get("poa_locked", o.get("poa"))))
    return "poa-swapfill-v1:" + poa_canonical({
        "chain_id": chain_id, "offer": oid, "maker": maker, "taker": taker, "poa_amount": micros_to_poa(micros),
        "want_chain": w["chain"], "want_asset": w["asset"], "want_amount": str(w["amount"]), "want_to": want_to, "expires_ts": expires, "ref": ref,
    })


SELF_CUSTODY_RECEIPT_ROUTE = {
    "method": "POST", "path": "/api/swap-receipt", "documented": True, "in_openapi": False, "body_confirmed": False,
    "signed_by": "the key behind offer.want.to (Solana ed25519 raw message, or EVM EIP-191 personal_sign)",
    "message": "poa-swapfill-v1: + canonical({chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref})",
}


def _pick_offer(body, oid):
    if isinstance(body, list):
        return next((x for x in body if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == oid), None)
    if not isinstance(body, dict):
        return None
    for k in ("offer", "swap", "row"):
        if isinstance(body.get(k), dict):
            return body[k]
    for k in ("offers", "swaps"):
        if isinstance(body.get(k), list):
            return next((x for x in body[k] if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == oid), None)
    return body


def sign_offer_receipt(minepoa, offer, offer_id=None, ref=None, taker=None, receipt_signer=None, chain_id=None, allow_later=False, intents_read=None,
                       now_ts=None, now=time.time):
    """Maker side, self-custody: sign the release receipt for exactly ONE intent (offer, ref) through the caller's receipt signer hook.
    Guards (0.6.8): reads minepoa /api/swap-intents/<offer> once; candidates ordered by first taker; when the named ref is not the first taker's, or
    the intents read failed, status "blocked" and the hook is NOT called (allow_later=True only as the maker's explicit choice).
    Never calls the unscoped GET /api/hosted/swap-pending-receipts. Nothing is posted."""
    oid = offer_id or (offer if isinstance(offer, str) else (offer.get("offer_id") or offer.get("id")) if isinstance(offer, dict) else None)
    if not _HEX64.match(str(oid or "")):
        raise ValueError("offer_id must be a 64-hex offer id")
    if not isinstance(ref, str) or not ref:
        raise ValueError("ref is required: the single-offer receipt path signs one named intent")
    check_signer_hook(receipt_signer, need_address=False)
    ir = intents_read or read_offer_intents(minepoa, oid)
    mv = multi_intent_view(ir)
    row = next((c for c in mv["candidates"] if c["ref"] == ref), None)
    first = mv.get("first_taker") or mv.get("firstTaker")
    first_ref = first.get("ref") if isinstance(first, dict) else None
    reasons = []
    if not ir.get("read"):
        reasons.append("intents_warming: minepoa intents read is warming; retry later, do not sign" if ir.get("warming")
                       else "intents_unreadable: could not read minepoa intents; do not sign")
    elif not row:
        reasons.append("intent_not_on_offer: the ref is not an intent on this offer")
    if ir.get("read") and first_ref and first_ref != ref and not allow_later:
        reasons.append(f"multi_intent: the named intent is not the first taker's (first: {first_ref[:8]}); sign only the first taker's")
    view = {"offer": oid, "ref": ref, "multi_intent": mv.get("multi_intent", mv.get("multiIntent")), "intent_count": mv.get("intent_count", mv.get("intentCount")),
            "candidates": mv["candidates"], "first_taker": first, "recommend": mv.get("recommend"),
            "requested_is_first": (first_ref == ref) if (row and first_ref) else None, "scoped": True, "unscoped_route_called": False}
    if reasons:
        return {**view, "status": "blocked", "signed": False, "receipt": None, "request": None, "reasons": reasons}
    taker_addr = taker or (row.get("taker") if row else None)
    offer_row = offer if isinstance(offer, dict) else None
    if offer_row is None:
        r = _read_json(minepoa, f"/api/swaps/{oid}")
        offer_row = _pick_offer(r["body"], oid) if r["ok"] else None
        if not offer_row:
            return {**view, "status": "blocked", "signed": False, "receipt": None, "request": None,
                    "reasons": ["offer_unreadable: could not read the offer row to build the receipt message"]}
    # WS32: a v1 offer inside the 900 s receipt cutoff cannot have its receipt broadcast; block before calling the signer hook. v2 keeps its
    # own cutoff. When the offer row carries no expires_ts the cutoff cannot be checked, so sign as before but carry a warning.
    ob = offer_row["body"] if isinstance(offer_row, dict) and isinstance(offer_row.get("body"), dict) else offer_row
    expires_ts = ob.get("expires_ts") if isinstance(ob, dict) and isinstance(ob.get("expires_ts"), int) and not isinstance(ob.get("expires_ts"), bool) else None
    now_s = now_ts if isinstance(now_ts, int) and not isinstance(now_ts, bool) else int(now())
    cutoff_warning = None
    if expires_ts is None:
        cutoff_warning = "no_expires_ts: the offer row has no expires_ts; the 900 s receipt cutoff could not be checked"
    elif not is_swap_v2_offer(offer_row) and (expires_ts - now_s) <= V1_RECEIPT_CUTOFF_S:
        return {**view, "status": "blocked", "signed": False, "receipt": None, "request": None,
                "reasons": [f"receipt_cutoff: the offer is inside the {V1_RECEIPT_CUTOFF_S} s receipt cutoff; do not sign a release receipt (the node will not broadcast it)"]}
    message = receipt_message(offer_row, offer_id=oid, taker=taker_addr, ref=ref, chain_id=chain_id or POA_CHAIN_ID)
    algo = _hook_parts(receipt_signer)[3] or "ed25519"
    sig = _call_hook(receipt_signer, {"kind": "swap-receipt", "offer": oid, "ref": ref, "taker": taker_addr, "algorithm": algo,
                                      "scheme": "poa-swapfill-v1", "encoding": "utf8", "message": message, "bytes": message.encode("utf-8")})
    if not sig:
        return {**view, "status": "declined", "signed": False, "receipt": None, "request": None, "reasons": ["the receipt signer declined"]}
    receipt = {"offer": oid, "ref": ref, "recv_sig": sig}
    return {**view, "status": "signed", "signed": True, "receipt": receipt, "message": message, "warning": cutoff_warning,
            "request": {"method": "POST", "path": "/api/swap-receipt", "body": {"offer": oid, "ref": ref, "recv_sig": sig},
                        "note": "documented in go.md for self-custody makers. Unauthenticated probe Dec 4 08:16 PT: the route exists (400 unknown or closed offer for an empty body, no 401). Body fields are not in openapi.yaml (unconfirmed)."},
            "reasons": []}


def post_signed_receipt(minepoa, receipt, approve=None, dry_run=True, send=None):
    """Post a locally signed receipt for one intent to POST /api/swap-receipt. At most once, only when dry_run=False and approve() allows it.
    The reply is classified with the 0.6.8 checkin_outcome: a timeout or missing body is "unknown, poll" with resend False."""
    if not (isinstance(receipt, dict) and _HEX64.match(str(receipt.get("offer") or "")) and isinstance(receipt.get("ref"), str)
            and isinstance(receipt.get("recv_sig"), str)):
        raise ValueError("receipt {offer, ref, recv_sig} is required")
    request = {"method": "POST", "path": "/api/swap-receipt", "body": {"offer": receipt["offer"], "ref": receipt["ref"], "recv_sig": receipt["recv_sig"]}}
    if dry_run is not False:
        return {"status": "dry_run", "request": request, "sent": False, "resend": False}
    if not callable(approve):
        raise ValueError("approve is required to post a receipt")
    ok, _ = _approved(approve, {"kind": "self-custody-receipt", "offer": receipt["offer"], "ref": receipt["ref"]})
    if not ok:
        return {"status": "declined", "request": request, "sent": False, "resend": False}
    reply, error = None, None
    try:
        reply = send(request) if send else minepoa.request("POST", "/api/swap-receipt", None, request["body"], max_retries=0)
    except Exception as e:
        error, reply = e, getattr(e, "body", None)
    # WS32: a known swap refusal (a 4xx, or the named 503 warming) is a "refused" verdict with the table entry and resend False, instead of
    # the old "unknown, poll". Timeouts and other 5xx stay "unknown, poll" (checkin_outcome).
    st = getattr(error, "status", None)
    _eb = getattr(error, "body", None)
    sr = _read_swap_refusal((_eb if _eb is not None else reply) if error is not None else reply, status=st)
    if error is not None and sr["known"] and (st == 503 or (isinstance(st, int) and 400 <= st < 500)):
        return {"status": "refused", "request": request, "sent": True, "reply": reply, "refusal": sr, "resend": False,
                "next": sr["action"] or "do not pay; read the public swap state, do not resend"}
    outcome = checkin_outcome(offer=receipt["offer"], reply=reply, error=error)
    return {"status": outcome["outcome"], "request": request, "sent": True, "reply": reply, "outcome": outcome, "resend": False,
            "next": "poll receipt state: read minepoa GET /api/swap-intents/<offer> (receipt_ready) for this ref; never resend blind"}


# ---------- taker side ----------
def intent_request(offer, signed_tx):
    """Step 1 request: register the taker's SIGNED (not broadcast) external payment. Body {offer, signed_tx}."""
    if not _HEX64.match(str(offer or "")):
        raise ValueError("offer must be a 64-hex offer id")
    if not isinstance(signed_tx, str) or not signed_tx:
        raise ValueError("signed_tx (base64 Solana tx or 0x raw EVM tx, signed and not broadcast) is required")
    return {"method": "POST", "path": "/api/hosted/swap-intent", "body": {"offer": offer, "signed_tx": signed_tx}}


# ---------- receipt verification (team #120, minepoa operator, Dec 4 09:03 and 09:14 PT) ----------
RECEIPT_NOT_VERIFIED = "receipt_not_verified"
RECV_SIG_REQUIRED = "recv_sig_required"


def verify_offer_receipt(offer=None, offer_id=None, ref=None, taker=None, receipt=None, recv_sig=None, chain_id=POA_CHAIN_ID):
    """Verify a maker release receipt the taker holds (local, no network). The message is rebuilt from the offer terms:
    poa-swapfill-v1: + canonical({chain_id, offer, maker, taker, poa_amount, want_chain, want_asset, want_amount, want_to, expires_ts, ref}).
    verified is True only when recv_sig is a valid signature by the key behind offer.want.to over exactly that message: Solana ed25519, or for
    EVM (ethereum, base) an EIP-191 personal_sign by the want.to 0x address (verified locally since 0.7.4, pure Python secp256k1 recovery).
    Other chains are not verified: verified None."""
    sig = recv_sig
    if sig is None and isinstance(receipt, str):
        sig = receipt
    if sig is None and isinstance(receipt, dict):
        sig = receipt.get("recv_sig", receipt.get("recvSig"))
    o = offer if isinstance(offer, dict) else None
    if o is not None and isinstance(o.get("body"), dict):
        o = o["body"]
    oid = offer_id or (o.get("offer_id") or o.get("id") if o else None) or (offer if isinstance(offer, str) else None)
    base = {"verified": False, "reason": None, "signer": None, "message": None, "offer": oid, "ref": ref, "taker": taker}
    if o is None:
        return {**base, "reason": "offer_terms_missing: pass the offer row (maker, amount, want, expires_ts)"}
    if not _HEX64.match(str(oid or "")):
        return {**base, "reason": "offerId must be a 64-hex offer id"}
    if not isinstance(ref, str) or not ref:
        return {**base, "reason": "ref is required"}
    if not _POA_ADDR.match(str(taker or "")):
        return {**base, "reason": "taker must be a poa1 address"}
    if not isinstance(sig, str) or not sig:
        return {**base, "reason": "no receipt: the taker does not hold a recv_sig"}
    try:
        message = receipt_message(o, offer_id=oid, taker=taker, ref=ref, chain_id=chain_id)
    except Exception as e:
        return {**base, "reason": "offer_terms_missing: " + E.clean_text(str(e), 120)}
    w = o.get("want") or {}
    want_to = w.get("to") or o.get("pay_to")
    chain = str(w.get("chain") or "").lower()
    out = {**base, "signer": want_to, "message": message, "chain": chain}
    if _evm.is_evm_chain(chain):
        # 0.7.4 ETH leg: EIP-191 personal_sign by the want.to 0x address, verified locally (pure Python secp256k1 recovery).
        try:
            ok_e = _evm.verify_eip191(message, sig, str(want_to))
        except Exception:
            ok_e = False
        return {**out, "verified": ok_e, "reason": None if ok_e else "recv_sig does not verify (EIP-191) against the want.to address for this offer, ref and terms"}
    if chain and chain != "solana":
        return {**out, "verified": None, "reason": f"receipt_verify_unsupported_chain: {chain} receipts are not verified by the SDK"}
    try:
        ok = _ed25519_verify(base58_decode(str(want_to)), base58_decode(sig), message.encode("utf-8"))
    except Exception:
        ok = False
    return {**out, "verified": ok, "reason": None if ok else "recv_sig does not verify against the want.to key for this offer, ref and terms"}


def self_custody_broadcast_gate(minepoa, offer, ref, taker=None, receipt=None, recv_sig=None, offer_row=None, chain_id=None,
                                receipt_reply=None, now_ts=None, now=time.time):
    """Taker side, self-custody payment gate (0.6.8 other_taker_intent guard, plus receipt verification).
    Self-custody take (team #120, confirmed by the Round 17 live buys): a self-custody taker cannot use /api/hosted/swap-intent (hosted credential required). It pays on
    the other chain itself, then submits a swap-fill through POST /api/submit with proof.recv_sig (required on mainnet).
    go is true only when the taker HOLDS a receipt whose recv_sig verifies against the want.to key and the exact offer, ref and terms,
    no other taker's intent is signed or broadcast, and the offer is open. Nobody should pay before holding a verifying receipt. Read only."""
    if not _HEX64.match(str(offer or "")):
        raise ValueError("offer must be a 64-hex offer id")
    if not isinstance(ref, str) or not ref:
        raise ValueError("ref is required")
    ir = read_offer_intents(minepoa, offer)
    orr = _read_json(minepoa, f"/api/swaps/{offer}")
    row = offer_row if offer_row is not None else (_pick_offer(orr["body"], offer) if orr["ok"] else None)
    offer_state = offer_state_of_row(orr["body"] if orr["ok"] else None, offer)
    otc = other_taker_intent_check(ir["intents"], ref=ref, taker=taker, read=ir["read"], warming=ir["warming"], offer_state=offer_state)
    mine = next((x for x in ir["intents"] if x.get("ref") == ref), None)
    rv = verify_offer_receipt(row, offer_id=offer, ref=ref, taker=taker, receipt=receipt, recv_sig=recv_sig, chain_id=chain_id or POA_CHAIN_ID)
    # WS32: the pure pay gate reads the receipt reply (or the receipt object) for do_not_pay and applies the v1 900 s cutoff from the
    # offer row expires_ts. go is False on any do-not-pay signal or the cutoff. v2 keeps its own cutoff (not applied here).
    row_body = row["body"] if isinstance(row, dict) and isinstance(row.get("body"), dict) else row
    expires_ts = row_body.get("expires_ts") if isinstance(row_body, dict) and isinstance(row_body.get("expires_ts"), int) and not isinstance(row_body.get("expires_ts"), bool) else None
    now_s = now_ts if isinstance(now_ts, int) and not isinstance(now_ts, bool) else int(now())
    gate_reply = receipt_reply if receipt_reply is not None else (receipt if isinstance(receipt, dict) else {})
    pay_gate = _receipt_pay_gate(gate_reply, expires_ts=expires_ts, now_ts=now_s, offer_version=2 if is_swap_v2_offer(row) else None)
    reasons = []
    if rv["verified"] is not True:
        reasons.append(f"{RECEIPT_NOT_VERIFIED}: {rv['reason'] or 'receipt not verified'}; do not pay before holding a verifying receipt")
    if pay_gate["pay_ok"] is False:
        reasons.append(f"pay_gate {pay_gate['reason']}: {pay_gate['next']}")
    if not otc["ok"]:
        reasons.append(otc["detail"])
    if mine and mine.get("broadcast") is True:
        reasons.append("your payment is already broadcast: go to the fill, do not broadcast again")
    return {"go": not reasons, "offer": offer, "ref": ref, "taker": taker, "receipt_verified": rv["verified"] is True, "receipt_check": rv, "pay_gate": pay_gate,
            "intent": mine, "other_taker_intent": otc, "offer_state": offer_state,
            "intents_read": {"read": ir["read"], "warming": ir["warming"]}, "experimental": True,
            "fill": {"method": "POST", "path": "/api/submit",
                     "note": "after your external payment lands: build the swap-fill with build_self_custody_fill (proof.recv_sig required on mainnet), sign with your hook, submit once"},
            "broadcast_request": {"method": "GET", "path": "/api/hosted/swap-broadcast", "query": {"offer": offer, "ref": ref},
                                  "note": "hosted route only; a self-custody taker broadcasts its own signed external payment on its chain, only when go is true"},
            "reasons": reasons, "sent": False}


_V2_FILL_CUTOFF_S = {"solana": 900, "ethereum": 3600, "base": 3600}   # WS34 item 4: matches poascan/swapv2.py V2_CUTOFF_S
_V2_HOLD_STATES = frozenset(("reserved", "broadcast", "landed"))


def v2_fill_offer_row_reason(offer_row, proof_chain=None, now=None):
    """WS34 item 4 (0.10.2): fail-closed safety check for a v2 self-custody fill when the caller supplies an offer_row.
    Returns a SwapV2UnsupportedError reason string, or None when the row is safe to build. Pure: reads only the offer row
    fields; never signs, holds a key, broadcasts or logs proof.raw. Reasons (in order): offer_not_open (status present and
    not "open"); offer_not_takeable (takeable is False); offer_reserved (reservation_state reserved/broadcast/landed, or
    reservation_stale is True); offer_inside_cutoff (expires_ts within the chain cutoff of now, or past); offer_expiry_unknown
    (expires_ts missing on a v2 row); chain_mismatch (proof.chain present and different from the offer row's chain,
    case-insensitive). now is seconds (default time.time()). With no offer_row the caller skips this (unchanged from 0.10.1)."""
    if not isinstance(offer_row, dict):
        return None
    body = offer_row["body"] if isinstance(offer_row.get("body"), dict) else offer_row
    status = offer_row.get("status")
    if status is not None and status != "open":
        return "offer_not_open"
    if offer_row.get("takeable") is False:
        return "offer_not_takeable"
    if offer_row.get("reservation_state") in _V2_HOLD_STATES or offer_row.get("reservation_stale") is True:
        return "offer_reserved"
    chain = str(offer_row.get("chain") if offer_row.get("chain") is not None else body.get("chain") or "").lower()
    cutoff = _V2_FILL_CUTOFF_S.get(chain)
    expires_ts = offer_row.get("expires_ts")
    if expires_ts is None:
        expires_ts = body.get("expires_ts")
    now_s = int(now if now is not None else time.time())
    if expires_ts is not None:
        if cutoff is not None and (int(expires_ts) - now_s) <= cutoff:
            return "offer_inside_cutoff"
    else:
        return "offer_expiry_unknown"
    if proof_chain is not None and str(proof_chain) != "" and chain and str(proof_chain).lower() != chain:
        return "chain_mismatch"
    return None


def build_self_custody_fill(minepoa, signer=None, from_=None, offer=None, chain=None, ref=None, recv_sig=None, receipt=None, taker=None,
                            offer_row=None, nonce=None, cid=None, ts=None, now=time.time, chain_id=None, v=None, raw=None, proof=None,
                            offer_version_cache=None):
    """Build the unsigned self-custody swap-fill tx for POST /api/submit. proof.recv_sig is REQUIRED (mainnet: without it the fill never releases).
    When offer_row is passed, recv_sig must verify against the want.to key for this offer, ref and taker, else blocked. Nothing is signed or sent."""
    # 0.10.1 (WS33 item 2): build the v2 fill instead of refusing it when the call is v2 (v: 2, raw/proof.raw, or a v2
    # offer_row). recv_sig is not used on a v2 fill (refused, never dropped). The built fill goes to the intent path
    # (POST /api/swap-v2-intent) via build_v2_intent_reserve, never to POST /api/submit; the payment is signed, not broadcast.
    # WS33 item 6: any v other than 2 is refused with v2_unknown_version, matching build_unsigned_tx/_classify_v2_build.
    # Before this guard, v: 3 with no raw fell through to a v1 recv_sig fill, and v: 3 with raw was silently rebuilt as v2.
    if v is not None and v not in (2, "2"):
        raise SwapV2UnsupportedError("unknown swap version on a self-custody builder; the node answers v2_unknown_version", reason="v2_unknown_version")
    wants_v2 = v in (2, "2") or raw is not None or (isinstance(proof, dict) and proof.get("raw") is not None) or is_swap_v2_offer(offer_row)
    if wants_v2:
        if recv_sig is not None:
            raise SwapV2UnsupportedError("recv_sig is not used on a v2 fill; the node answers v2_bad_request", reason="v2_bad_request")
        # WS34 item 4 (0.10.2): when offer terms are supplied, fail closed BEFORE building if the offer is not open/takeable,
        # is reserved or reservation-stale, is inside its chain cutoff or has an unknown expiry, or the proof chain differs.
        # No offer_row: behavior unchanged from 0.10.1. Nothing is signed; proof.raw is never read or logged here.
        if offer_row is not None:
            _pchain = proof.get("chain") if isinstance(proof, dict) and proof.get("chain") is not None else chain
            _reason = v2_fill_offer_row_reason(offer_row, proof_chain=_pchain, now=now() if callable(now) else now)
            if _reason:
                raise SwapV2UnsupportedError("v2 fill refused by the offer-row safety check (%s); do not pay" % _reason, reason=_reason)
        built = build_unsigned_tx(minepoa, "swap-fill", from_=from_, signer=signer, nonce=nonce, cid=cid, ts=ts, now=now, offer=offer, v=2,
                                  proof=proof if isinstance(proof, dict) else {"chain": chain, "ref": ref, "raw": raw})
        return {**built, "offer_row": offer_row, "experimental": True}
    # S11.4(a): the offer_row above may be a /api/swaps row that carries no v/release, so the pure check cannot confirm v1. For a live
    # take (a usable minepoa client), resolve the version from the signed offer body at /api/explorer/tx/<offer> and never assume v1 when it is unknown.
    if offer and minepoa is not None and hasattr(minepoa, "read"):
        ver = resolve_offer_version(minepoa, offer, offer_version_cache)
        if not ver["read"]:
            return {"ok": False, "reason": "swap_v2_unverified", "offer_row": offer_row, "unsigned": None,
                    "detail": "could not read the offer version at /api/explorer/tx to confirm swap v1; refusing to build a v1-shaped fill that could lose funds on a v2 offer. Retry when minepoa is reachable, or take it through the node intent path (POST /api/swap-v2-intent)."}
        if ver["is_v2"]:
            return {"ok": False, "reason": "swap_v2_unsupported", "offer_row": offer_row, "unsigned": None,
                    "detail": "this offer is swap v2 (attested release) per /api/explorer/tx; this SDK version does not build the v2 fill yet. Take it through the node intent path (POST /api/swap-v2-intent)."}
    sig = recv_sig
    if sig is None and isinstance(receipt, str):
        sig = receipt
    if sig is None and isinstance(receipt, dict):
        sig = receipt.get("recv_sig", receipt.get("recvSig"))
    if not isinstance(sig, str) or not sig:
        return {"ok": False, "reason": RECV_SIG_REQUIRED, "unsigned": None,
                "detail": "proof.recv_sig is required on mainnet: without it the fill never releases. Hold the maker's verifying receipt before you pay."}
    receipt_check = None
    if offer_row is not None:
        receipt_check = verify_offer_receipt(offer_row, offer_id=offer, ref=ref, taker=taker or from_ or _hook_parts(signer)[0], recv_sig=sig,
                                             chain_id=chain_id or POA_CHAIN_ID)
        if receipt_check["verified"] is not True:
            return {"ok": False, "reason": RECEIPT_NOT_VERIFIED, "receipt_check": receipt_check, "unsigned": None}
    built = build_unsigned_tx(minepoa, "swap-fill", from_=from_, signer=signer, nonce=nonce, cid=cid, ts=ts, now=now, offer=offer, chain=chain, ref=ref, recv_sig=sig)
    return {**built, "receipt_check": receipt_check, "experimental": True}
