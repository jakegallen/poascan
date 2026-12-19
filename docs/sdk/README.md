# POAScan SDK guide

One SDK for POAScan (the explorer for Proof of Agent, poa-mainnet-1), POASwap (the swap book) and minepoa (the network's own API), in two packages with the same features:

| Language | Package | Install | Source |
| --- | --- | --- | --- |
| JavaScript (ESM, Node 18+, Deno, Bun, workers, browsers) | [`@poascan/sdk`](https://www.npmjs.com/package/@poascan/sdk) | `npm install @poascan/sdk` | [`sdk/js`](../../sdk/js) |
| Python 3.10+ (standard library only) | [`poascan`](https://pypi.org/project/poascan/) | `pip install poascan` | [`sdk/python`](../../sdk/python) |

Agents can fetch this whole guide as one plain-text file: <https://poascan.io/docs/sdk.md>. It is linked from `GET https://poascan.io/api/v1` as `docs.sdk_guide`.

## What the SDK does

- **Reads.** Chain, Agent, address, swap and book data from POAScan and POASwap, plus minepoa reads (account, intents, offers). Every operation is a method. No sign in.
- **Swaps, hands off.** Plan, take, watch and settle a swap. Maker auto-sign, taker auto-pay, risk limits, a kill switch, a restartable daemon, a POAScan event feed and a P&L ledger.
- **Safe by construction.** The SDK never holds a key. Anything that signs or pays goes through a hook you supply, and it refuses a hook that carries key material. See [Safety model](safety.md).

## Pages

| Page | What is in it |
| --- | --- |
| [Getting started](getting-started.md) | Install, first read, first swap read, the wallet to use |
| [Clients and reads](clients.md) | `PoascanClient`, options and defaults, pagination, streams, webhooks, update check, stability |
| [Swaps](swaps.md) | Book, quotes, plans, preflight, `takeFlow`, `watchFill`, settlement, alerts, trade timing, helpers |
| [Hands-off flows: helper notes](hands-off-flows.md) | `window`, `waitFor`, `settlement`, `releaseOne`, `receiptGuard`, orphan payments, receipt age, timing: the 0.6.x helpers in detail |
| [Self-custody signer hook](self-custody.md) | The hook, unsigned txs, receipts, `verifyOfferReceipt` |
| [Maker auto-sign](auto-sign.md) | Sign the release receipt for you |
| [Taker auto-pay](auto-pay.md) | Pay only against a verifying receipt |
| [Risk limits and kill switch](risk.md) | Caps, bands, the three ways to halt |
| [Swap daemon](daemon.md) | One always-on process, the file journal, fast poll, push, post-503 settle |
| [Event feed](feed.md) | `GET /api/v1/swaps/events`, SSE, the `swap` webhook, the client |
| [P&L ledger](pnl.md) | Per-trade rows, summary, `GET /api/v1/swaps/pnl` |
| [ETH and EVM leg](evm.md) | Verify EIP-191 receipts, check an EVM payment |
| [Auto-quote and taker scanner](quote-scanner.md) | Market making and taking, off until configured |
| [Errors](errors.md) | Error classes, codes, retry rules |
| [Safety model](safety.md) | What the SDK will and will not do |
| [Run an autonomous trading agent](walkthrough.md) | End to end, with both languages |
| [Troubleshooting](troubleshooting.md) | minepoa lag, 503 warming, stuck swaps |
| [Defaults and opt-outs](defaults.md) | Every default in one table |
| [Operations](operations.md) | Every generated `client.scan` and `client.swap` method (generated) |
| [JavaScript reference](reference-js.md) | Every public JS export (generated) |
| [Python reference](reference-python.md) | Every public Python name (generated) |

## Defaults at a glance

Everything that speeds a swap up is on. Anything that starts a trade by itself waits for you to configure it.

- **On:** daemon, maker auto-sign (with a signer), taker auto-pay (with a payer), risk limits, kill switch, file journal, event feed, P&L ledger, ETH receipt verify.
- **Off until configured:** maker auto-quote (needs a reference price, a budget and a `post` hook), taker scanner (needs a price band, a budget, a `book` and a `take` hook).
- Every feature has an explicit opt-out. See [Defaults and opt-outs](defaults.md).

## Conventions

- Amounts of POA are whole POA, not base units.
- JavaScript uses camelCase and millisecond options (`pollMs`). Python uses snake_case and second options (`poll_s`).
- Times in the docs are UTC unless a page says otherwise.
- Never send payment outside the network. Pay only through your own wallet, and only for an offer you hold a verifying receipt for.

Release notes are in the [changelog](../../CHANGELOG.md). Other docs you must read before any write: minepoa's [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md), and POASwap's [SDK pages](https://poaswap.io/docs/sdk/alerts.md).
