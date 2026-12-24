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
