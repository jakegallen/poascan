"""Bundled Solana buy (v2), end to end. Keyless: the SDK builds the unsigned bytes, YOUR wallet signs them, and the node
broadcasts the payment once through the v2 intent path. The SDK never holds a key and never sends payment.

READ FIRST, and reread the section for a call before each write (do not skim):
  1. minepoa's own docs: https://minepoa.com/go.md and https://minepoa.com/skill.md   (the source of truth for every write)
  2. POASwap's public SDK pages: https://poaswap.io/docs/sdk/

Inject your own transport, wallet and RPC so this is testable and never hardcodes a key:
  post(req)   run an SDK-built {"method","path","headers","body"} and return the parsed JSON answer
  wallet      your own Solana signer: sign_message(bytes) -> (signature base58, signed_tx base64 wire bytes)
  signer      your own poa1 signer hook: {"address": your poa1, "sign": payload -> base58 ed25519 signature}; signs the fill
  rpc         your own Solana RPC client
  taker       YOUR poa1 identity (the buyer), the same address as signer["address"]; the contract wants taker to be a poa1 address
  payer       the Solana address that pays and is the only signing wallet; never the SDK

A standard-library default transport (the Python SDK has no third-party dependency, so use urllib, not requests):

    import json, urllib.request
    SWAP = "https://poaswap.io"
    def post(req):
        data = json.dumps(req.get("body")).encode() if req.get("body") is not None else None
        headers = {"content-type": "application/json", **(req.get("headers") or {})}
        r = urllib.request.Request(SWAP + req["path"], data=data, headers=headers, method=req["method"])
        with urllib.request.urlopen(r) as resp:
            return json.loads(resp.read().decode())

Emblem Wallet is the recommended noncustodial signer (both the Solana payment and the poa1 fill), run pinned, never
installed globally:
  npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai

**Never send payment outside the network. Do not retry a take or payment automatically.**
"""
import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import (Client, build_v2_prepare_take, read_v2_prepare_take, plan_v2_take_payment,  # noqa: E402
                     serialize_v2_bundled_tx, build_v2_fill_envelope, sign_tx, validate_v2_signed_fill,
                     build_v2_self_custody_take, build_v2_fee_check, read_v2_fee_check)


def bundled_buy(post, wallet, signer, rpc, taker, payer, client=None):
    c = client or Client()

    # 1. Pick an open v2 Solana offer. POAScan list rows carry `want` as a number, so read the row's top-level chain.
    open_offers = c.scan.list_swaps(status="open", limit=50)
    row = next((o for o in open_offers if (o.get("v") or o.get("version")) == 2 and o.get("chain") == "solana"), None)
    if not row:
        raise RuntimeError("no open v2 Solana offer right now")
    offer = row["offer_id"]

    # 2. Read the bundled-fee terms. taker is your poa1 identity; payer is the Solana paying + only signing wallet.
    prep_reply = post(build_v2_prepare_take(offer=offer, taker=taker, payer=payer))
    if not read_v2_prepare_take(prep_reply)["bundled_fee_supported"]:
        raise RuntimeError("bundled fee not supported for this offer; use the separate v2/fee flow")

    # 3. Plan the bundled payment and serialize the unsigned legacy transaction with your own fresh blockhash.
    #    Solana get_latest_blockhash() returns a response whose .value.blockhash is the blockhash.
    plan = plan_v2_take_payment(prep_reply, bundled_fee=True, payer=payer)
    blockhash = str(rpc.get_latest_blockhash().value.blockhash)
    built = serialize_v2_bundled_tx(plan, recent_blockhash=blockhash, payer=payer)

    # 4. built["message"] is BASE64: decode it to bytes, then sign those bytes with your own wallet.
    message_bytes = base64.b64decode(built["message"])
    signature, signed_tx = wallet.sign_message(message_bytes)   # base58 signature + base64 signed wire bytes

    # 5. Build the swap-fill v2 ENVELOPE the node verifies (from, nonce, parents, ts, cid, sig), sign it with YOUR poa1
    #    signer hook, validate it, then submit it once through the self-custody route (the node broadcasts the payment; you
    #    never broadcast it). The bare {type, offer, v, proof} shape is NOT accepted by the node, so build_v2_self_custody_take
    #    raises on it; build_v2_fill_envelope + sign_tx produce the signed envelope it wants.
    envelope = build_v2_fill_envelope(c.minepoa, offer=offer, from_=taker, proof={"chain": "solana", "ref": signature, "raw": signed_tx})
    if not envelope["ok"]:
        raise RuntimeError(f"could not build the fill envelope: {envelope.get('reason')}")
    signed = sign_tx(envelope, signer)                          # signer is YOUR poa1 key hook; the SDK never holds it
    if signed["status"] != "signed":
        raise RuntimeError(f"fill signing was declined or failed: {signed['status']}")
    fill = signed["signed"]
    checked = validate_v2_signed_fill(fill)
    if not checked["ok"]:
        raise RuntimeError(f"fill envelope invalid: {[i['code'] for i in checked['issues']]}")
    submit = build_v2_self_custody_take(fill=fill, idempotency_key=offer)
    post(submit)                                                # submit ONCE on this route: never retry the same offer on /take or the minepoa fallback

    # 6. The bundled signature IS the payment and carries the fee memo, so it settles the 1% fee: skip /api/wallet/v2/fee
    #    and verify with fee-check (chain "solana", the bundled signature as txid), polling gently while pending. Then read
    #    the filled offer. GET /swaps/{offer_id} returns {"offer","events"}. A filled offer carries status "filled"
    #    (offer_state "filled", fill_final true) and NO state_label (state_label is a POAScan list-row field).
    fc = read_v2_fee_check(post(build_v2_fee_check(offer=offer, payer=payer, chain="solana", txid=signature)))
    filled = c.swap.swaps_by_offer_id(offer)
    status = (filled.get("offer") or {}).get("status") if isinstance(filled, dict) else None
    return {"offer": offer, "signature": signature, "paid": fc["paid"], "status": status,
            "done": fc["paid"] and status == "filled"}
