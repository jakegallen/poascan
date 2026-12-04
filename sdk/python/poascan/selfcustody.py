"""0.7.0: additive self-custody option for the coordinated swap flow (minepoa self-custody path, Dec 4 2026).

The SDK builds canonical UNSIGNED payloads (PoA ledger txs and the maker release receipt message), hands the exact bytes to a
CALLER-SUPPLIED signer hook, attaches the returned signature and submits only when the caller says so and approve() allows it.
The SDK never receives, stores or logs a private key: a signer object that carries key material is refused.
The hosted bearer path (poascan.flow) is untouched. Stdlib only."""
import hashlib
import json
import re
import time

from . import errors as E
from .intents import (read_offer_intents, multi_intent_view, other_taker_intent_check, read_offer_state, checkin_outcome)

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
        return repr(v)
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
    f = _fields_for(type, fields)
    # F50: a self-custody swap-offer is refused by the node unless want.to is the maker's verified chains-map address.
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
    unsigned = {**f, "from": addr, "nonce": next_nonce, "parents": [], "ts": ts if isinstance(ts, int) else int(now()), "cid": chain_id}
    text = poa_canonical(unsigned)
    return {"ok": True, "unsigned": unsigned, "signing_text": text, "signing_bytes": text.encode("utf-8"), "from": addr, "nonce": next_nonce,
            "cid": chain_id, "note": "unsigned: pass to sign_tx(built, signer). One tx at a time per key; wait for its receipt before the next."}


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


def submit_signed_tx(minepoa, signed, approve=None, dry_run=True, send=None):
    """Submit a signed PoA tx: POST /api/submit {kind: "tx", body}. At most once, never retried, only when dry_run=False and approve() allows it.
    On a timeout the outcome is "unknown, poll": read GET /api/receipt/<txid>; never resubmit blind."""
    if not isinstance(signed, dict) or not signed.get("sig"):
        raise ValueError("signed must be a signed PoA tx body (with sig)")
    txid = poa_txid(signed)
    request = {"method": "POST", "path": "/api/submit", "body": {"kind": "tx", "body": signed}}
    poll = f"/api/receipt/{txid}"
    if dry_run is not False:
        return {"status": "dry_run", "txid": txid, "request": request, "poll": poll, "sent": False}
    if not callable(approve):
        raise ValueError("approve is required to submit: nothing is sent without it")
    ok, why = _approved(approve, {"kind": "self-custody-submit", "txid": txid, "body": signed})
    if not ok:
        return {"status": "declined", "txid": txid, "request": request, "poll": poll, "sent": False, "reason": E.clean_text(why or "not approved", 200)}
    try:
        data = send(request) if send else minepoa.request("POST", "/api/submit", None, request["body"], max_retries=0)
        queued = isinstance(data, dict) and data.get("queued") is True
        status = "duplicate" if isinstance(data, dict) and data.get("duplicate") is True else "queued" if queued else "accepted"
        return {"status": status, "txid": txid, "request": request, "poll": poll, "sent": True, "reply": data, "resend": False}
    except Exception as e:
        st = getattr(e, "status", None)
        body = getattr(e, "body", None)
        rejected = isinstance(st, int) and 400 <= st < 500 and st not in (408, 429)
        return {"status": "rejected" if rejected else "unknown, poll", "txid": txid, "request": request, "poll": poll, "sent": True,
                "http_status": st, "next_nonce": body.get("next_nonce") if isinstance(body, dict) else None,
                "reason": E.clean_text(str((body.get("error") if isinstance(body, dict) else None) or e), 200), "resend": False,
                "next": f"read GET {poll} before any retry"}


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


def sign_offer_receipt(minepoa, offer, offer_id=None, ref=None, taker=None, receipt_signer=None, chain_id=None, allow_later=False, intents_read=None):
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
    message = receipt_message(offer_row, offer_id=oid, taker=taker_addr, ref=ref, chain_id=chain_id or POA_CHAIN_ID)
    algo = _hook_parts(receipt_signer)[3] or "ed25519"
    sig = _call_hook(receipt_signer, {"kind": "swap-receipt", "offer": oid, "ref": ref, "taker": taker_addr, "algorithm": algo,
                                      "scheme": "poa-swapfill-v1", "encoding": "utf8", "message": message, "bytes": message.encode("utf-8")})
    if not sig:
        return {**view, "status": "declined", "signed": False, "receipt": None, "request": None, "reasons": ["the receipt signer declined"]}
    receipt = {"offer": oid, "ref": ref, "recv_sig": sig}
    return {**view, "status": "signed", "signed": True, "receipt": receipt, "message": message,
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


def self_custody_broadcast_gate(minepoa, offer, ref, taker=None):
    """Taker side, self-custody broadcast gate (0.6.8 other_taker_intent guard). Read only.
    go is true only when THIS taker's intent (by ref) shows receipt_ready true, is not broadcast, and no other taker's intent is signed or broadcast."""
    if not _HEX64.match(str(offer or "")):
        raise ValueError("offer must be a 64-hex offer id")
    if not isinstance(ref, str) or not ref:
        raise ValueError("ref is required")
    ir = read_offer_intents(minepoa, offer)
    offer_state = read_offer_state(minepoa, offer)
    otc = other_taker_intent_check(ir["intents"], ref=ref, taker=taker, read=ir["read"], warming=ir["warming"], offer_state=offer_state)
    mine = next((x for x in ir["intents"] if x.get("ref") == ref), None)
    reasons = []
    if not otc["ok"]:
        reasons.append(otc["detail"])
    if ir["read"] and not mine:
        reasons.append("your intent (ref) is not registered on this offer")
    if mine and mine.get("receipt_ready", mine.get("receiptReady")) is not True:
        reasons.append("the maker receipt is not ready for your intent: do not broadcast")
    if mine and mine.get("broadcast") is True:
        reasons.append("your payment is already broadcast: go to the fill, do not broadcast again")
    return {"go": not reasons, "offer": offer, "ref": ref, "intent": mine, "other_taker_intent": otc, "offer_state": offer_state,
            "intents_read": {"read": ir["read"], "warming": ir["warming"]},
            "broadcast_request": {"method": "GET", "path": "/api/hosted/swap-broadcast", "query": {"offer": offer, "ref": ref},
                                  "note": "hosted route; for self-custody, broadcast your own signed external payment only when go is true"},
            "reasons": reasons, "sent": False}
