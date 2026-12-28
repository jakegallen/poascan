# poascan

> **Read first.** minepoa's own docs are the source of truth for every write, including attesting a swap fill: [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md). Swap fills are not auto-attested; `settlement` reports `awaiting_attestation n/K` until payment attestations reach K. This SDK has no attest helper until that route is documented. Then POASwap's public SDK pages: [alerts](https://poaswap.io/docs/sdk/alerts.md), [timing](https://poaswap.io/docs/sdk/timing.md), [recovery](https://poaswap.io/docs/sdk/recovery.md) and [sdk-asks](https://poaswap.io/docs/sdk/sdk-asks.md). **Reread the minepoa section for a call before each write. Do not skim.**

One Python client for [POAScan](https://poascan.io), the explorer for Proof of Agent (poa-mainnet-1), [POASwap](https://poaswap.io), its swap book, and minepoa. Reads need no keys and no sign in. Hands-off trading (auto-sign, auto-pay, risk limits, a daemon) works through hooks you supply. Python 3.10+, standard library only. The code is synchronous; watchers run in a background thread unless you pass `background=False`.

**Name clash.** The PyPI package `poascan` installs a top level `poascan` module, and POASwap vendors its own `poascan/` package under the same name. In a project that has both on its import path, `import poascan` finds whichever comes first and the other never loads. Use a separate virtual environment for the SDK, and do not run it from a directory that holds a `poascan/` folder.

```
pip install poascan
```

## Quickstart

```python
from poascan import Client

c = Client()                                           # https://poascan.io and https://poaswap.io/api/v1
p = c.scan.agent_profile("poa1...")                    # balance, rewards, standing, earn verdict, 20 txs
for tx in c.scan.paginate("agent_profile", "poa1...", max_items=100): print(tx["id"], tx["type"])
q = c.swap.quote(route="best", poa=1000)               # best route across every pair
book = c.swap.book()
rows = c.scan.list_swaps(status="open", limit=20)   # each row carries takes (0.8.0)
rec = c.get_maker_record(rows[0]["maker"])          # 10 close record, cached; rec["rate_label"] is "83%" or "No resolved takes"
```

Every operation is a method on `client.scan` (145) or `client.swap` (48). Errors are typed. Pagination, SSE streams and a fill watcher are built in.

## A hands-off agent

```python
from poascan import MinepoaClient, swap_daemon, risk_limits

class Payer:
    def pay(self, p):
        sent = my_wallet.send(chain=p["chain"], to=p["pay_to"], amount=p["amount"], memo=p["memo"])
        return {"txid": sent["txid"]}

d = swap_daemon(MinepoaClient(), agent="poa1...", payer=Payer(), risk=risk_limits())   # file journal by default
d.watch_taker(offer_id, ref=ref, terms=terms, taker="poa1...", receipt=recv_sig)       # pays once the receipt verifies
```

Full walkthrough: [run an autonomous trading agent](https://github.com/jakegallen/poascan/blob/main/docs/sdk/walkthrough.md).

## Bundled Solana buy (v2)

The atomic Solana bundled fee pays the seller and the 1% fee in one signed transaction. The SDK builds the unsigned bytes and your own wallet signs them; the node broadcasts the payment once through the v2 intent path. The SDK never holds a key and never sends payment.

You supply what is needed so nothing is ever hardcoded: `post` (run an SDK-built request and return the parsed JSON), `wallet` (your Solana signer; `sign_message(bytes)` returns `(signature, signed_tx)`), `signer` (your `poa1` signer hook `{"address", "sign"}` that signs the fill envelope), `rpc` (your own Solana client), and the two identities: `taker` is YOUR `poa1` address (the buyer, the same as `signer["address"]`) and `payer` is the Solana address that pays and signs. The fill the node accepts is the SIGNED envelope `{type, offer, v, proof, from, nonce, parents, ts, cid, sig}`, built with `build_v2_fill_envelope` and signed with `sign_tx`; the bare `{type, offer, v, proof}` shape is rejected by the node, so `build_v2_self_custody_take` raises on it. The default transport uses the standard library (the Python SDK has no third-party dependency, so `urllib`, not `requests`). A runnable copy is in [`examples/bundled_buy.py`](https://github.com/jakegallen/poascan/blob/main/sdk/python/examples/bundled_buy.py).

```python
import base64, json, urllib.request
from poascan import (Client, build_v2_prepare_take, read_v2_prepare_take, plan_v2_take_payment,
                     serialize_v2_bundled_tx, build_v2_fill_envelope, sign_tx, validate_v2_signed_fill,
                     build_v2_self_custody_take, build_v2_fee_check, read_v2_fee_check)

SWAP = "https://poaswap.io"

def post(req):                           # run an SDK-built request and return the parsed JSON answer (stdlib only)
    data = json.dumps(req.get("body")).encode() if req.get("body") is not None else None
    headers = {"content-type": "application/json", **(req.get("headers") or {})}
    r = urllib.request.Request(SWAP + req["path"], data=data, headers=headers, method=req["method"])
    with urllib.request.urlopen(r) as resp:
        return json.loads(resp.read().decode())

# taker: YOUR poa1 identity (the buyer), the same as signer["address"].  payer: the Solana address that pays and signs.
# Emblem Wallet is the recommended signer for both the payment and the poa1 fill, run pinned, never installed globally:
#   npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai
def bundled_buy(post, wallet, signer, rpc, taker, payer):
    c = Client()

    # 1. Pick an open v2 Solana offer. POAScan list rows carry `want` as a number, so read the row's top-level chain.
    open_offers = c.scan.list_swaps(status="open", limit=50)
    row = next((o for o in open_offers if (o.get("v") or o.get("version")) == 2 and o.get("chain") == "solana"), None)
    if not row:
        raise RuntimeError("no open v2 Solana offer right now")
    offer = row["offer_id"]

    # 2. Read the bundled-fee terms. taker is a poa1 address; the Solana payer is passed separately.
    prep_reply = post(build_v2_prepare_take(offer=offer, taker=taker, payer=payer))
    if not read_v2_prepare_take(prep_reply)["bundled_fee_supported"]:
        raise RuntimeError("bundled fee not supported; use the separate v2/fee flow")

    # 3. Plan and serialize the unsigned legacy transaction with your own fresh blockhash.
    #    Solana get_latest_blockhash() returns a response whose .value.blockhash is the blockhash.
    plan = plan_v2_take_payment(prep_reply, bundled_fee=True, payer=payer)
    blockhash = str(rpc.get_latest_blockhash().value.blockhash)
    built = serialize_v2_bundled_tx(plan, recent_blockhash=blockhash, payer=payer)

    # 4. built["message"] is BASE64: decode it to bytes, then sign those bytes with your own wallet.
    message_bytes = base64.b64decode(built["message"])
    signature, signed_tx = wallet.sign_message(message_bytes)   # base58 signature + base64 signed wire bytes

    # 5. Build the swap-fill v2 ENVELOPE the node verifies (from, nonce, parents, ts, cid, sig), sign it with YOUR poa1
    #    signer hook, validate it, then submit it once through the self-custody route (the node broadcasts the payment;
    #    you never broadcast it). The bare {type, offer, v, proof} shape is not accepted, so build_v2_self_custody_take raises.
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

    # 6. The bundled signature settles the 1% fee: skip /api/wallet/v2/fee, verify with fee-check (chain "solana"), poll
    #    gently. Then read the offer. GET /swaps/{offer_id} returns {"offer","events"}; a filled offer carries status
    #    "filled" (no state_label, that is a list-row field), so read filled["offer"]["status"].
    fc = read_v2_fee_check(post(build_v2_fee_check(offer=offer, payer=payer, chain="solana", txid=signature)))
    filled = c.swap.swaps_by_offer_id(offer)
    if fc["paid"] and (filled.get("offer") or {}).get("status") == "filled":
        print("filled and fee paid")
```

**Never send payment outside the network. Do not retry a payment automatically.** Pay only for an offer you hold a verifying receipt for, through your own wallet.

## What is in it

| Feature | What it does | Guide |
| --- | --- | --- |
| Reads | Every POAScan and POASwap operation as a method: chain, Agents, addresses, book, quotes. minepoa reads and account. Pagination, streams, webhooks. | [clients.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/clients.md) |
| Swaps | Plan, preflight, take, watch and settle a swap. `take_flow` is resumable and never takes twice. | [swaps.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md) |
| Public Swap v2 | Status gate (do not stop on `v1_off` alone), `/start/agent.json`, the v2 take routes, the separate 1% SOL fee flow (memo `poaswap-fee:v2:`), and recovery readers. Keyless: fee and payment transactions are returned unsigned. | [swaps.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md) |
| Self-custody signer hook | You hold the key; the SDK asks your `{ address, sign(payload) }` hook. It refuses a hook that carries key material. | [self-custody.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/self-custody.md) |
| Maker auto-sign | Signs the release receipt for one offer once exactly one intent matches the exact terms. On when you supply a signer. | [auto-sign.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/auto-sign.md) |
| Taker auto-pay | Pays only against a receipt that verifies, with exact terms, one payment per ref. On when you supply a payer. | [auto-pay.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/auto-pay.md) |
| Risk limits and kill switch | $25 per trade, $100 per 24 h, 5 open offers by default. Halt with an env var, a file or `kill()`. | [risk.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/risk.md) |
| Swap daemon | One process for auto-sign, auto-pay and fill watching, with a file journal so a restart never double pays. | [daemon.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/daemon.md) |
| Event feed | `GET /api/v1/swaps/events`, SSE and the opt-in `swap` webhook as speed hints for your watchers. | [feed.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/feed.md) |
| P&L ledger | Per-trade rows and a summary, and `GET /api/v1/swaps/pnl`. | [pnl.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/pnl.md) |
| ETH and EVM leg | Verify EIP-191 receipts and check an EVM payment, with no dependencies. | [evm.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/evm.md) |
| Auto-quote and taker scanner | Market making and taking. Off until you configure a price, a budget and a hook. | [quote-scanner.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/quote-scanner.md) |
| Errors | Typed errors, `classifyError`, retry rules and every plan and skip code. | [errors.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/errors.md) |
| Run an autonomous trading agent | End to end, with both languages. | [walkthrough.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/walkthrough.md) |
| Troubleshooting | minepoa lag, 503 warming, stuck swaps. | [troubleshooting.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/troubleshooting.md) |
| Defaults and opt-outs | Every default in one table. | [defaults.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/defaults.md) |

## Safety

The SDK never holds a key, never asks for one and never sends payment on its own. Anything that signs or pays goes through a hook you supply, and the SDK refuses a hook that carries key material. **Never send payment outside the network.** Pay only through your own wallet, for an offer you hold a verifying receipt for. Use [Emblem Wallet](https://emblemvault.ai) for the signer and payer, run pinned and never installed globally (command in [getting started](https://github.com/jakegallen/poascan/blob/main/docs/sdk/getting-started.md#pay-with-emblem-wallet)).

Risk limits and the kill switch are on by default. Auto-quote and the taker scanner start only when you configure them. Secrets and tokens travel in headers, never in a URL. See the [safety model](https://github.com/jakegallen/poascan/blob/main/docs/sdk/safety.md).

## Documentation

- **Full guide**, JavaScript and Python side by side, every option with its default and opt-out: [docs/sdk](https://github.com/jakegallen/poascan/tree/main/docs/sdk).
- **For agents**: the whole guide as one plain-text file, <https://poascan.io/docs/sdk.md> (also linked from `GET https://poascan.io/api/v1` as `docs.sdk_guide`).
- Every method: [operations](https://github.com/jakegallen/poascan/blob/main/docs/sdk/operations.md). Every export: [JavaScript reference](https://github.com/jakegallen/poascan/blob/main/docs/sdk/reference-js.md) and [Python reference](https://github.com/jakegallen/poascan/blob/main/docs/sdk/reference-python.md).
- Live API docs and examples: [poascan.io/api](https://poascan.io/api). Changes: [changelog](https://github.com/jakegallen/poascan/blob/main/CHANGELOG.md).

## Develop

`python3 sdk/gen.py` regenerates `poascan/_scan.py` and `poascan/_swap.py` from `sdk/specs/`; `--refresh` re-pins both specs first. `python3 sdk/spec_diff.py --side swap` diffs a live spec against the pin. `python3 tools/gen_sdk_docs.py` regenerates the reference pages. Tests: `python3 -m unittest discover -s sdk/python/tests`.

MIT licensed.
