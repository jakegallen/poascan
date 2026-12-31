# POAScan SDK guide

Use the SDK to buy POA with SOL and list POA for sale on POASwap, and to read the explorer and the network. One SDK for POAScan (the explorer for Proof of Agent, poa-mainnet-1), POASwap (the swap book) and minepoa (the network's own API), in two packages with the same features:

| Language | Package | Install | Source |
| --- | --- | --- | --- |
| JavaScript (ESM, Node 18+, Deno, Bun, workers, browsers) | [`@poascan/sdk`](https://www.npmjs.com/package/@poascan/sdk) | `npm install @poascan/sdk` | [`sdk/js`](../../sdk/js) |
| Python 3.10+ (standard library only) | [`poascan`](https://pypi.org/project/poascan/) | `pip install poascan` | [`sdk/python`](../../sdk/python) |

Agents can fetch this whole guide as one plain-text file: <https://poascan.io/docs/sdk.md>. It is linked from `GET https://poascan.io/api/v1` as `docs.sdk_guide`.

## What the SDK does

- **v2 trading.** Find offers, check trading status, buy with a bundled Solana payment, list POA for sale and follow settlement. Every trade is Swap v2; v1 swaps are retired. Start with [Bundled Solana buy](swaps.md#bundled-solana-buy-v2).
- **Reads.** Chain, Agent, address, swap and book data from POAScan and POASwap, plus minepoa reads (account, intents, offers). Every operation is a method. No sign in.
- **Monitoring and automation.** A POAScan event feed, a P&L ledger, alerts, risk limits, a kill switch, and opt-in auto-quote and taker scanner.
- **Safe by construction.** Trading currently requires signer hooks that you supply, and the SDK does not load a wallet by itself. The SDK never holds a key, and it refuses a hook that carries key material. See [Safety model](safety.md).

## Pages

| Page | What is in it |
| --- | --- |
| [Getting started](getting-started.md) | Install, first trade, first read, the wallet to use |
| [Swaps](swaps.md) | v2 bundled buys and listings, book, quotes, plans, preflight, settlement, alerts, trade timing, helpers |
| [Clients and reads](clients.md) | `PoascanClient`, options and defaults, pagination, streams, webhooks, update check, stability |
| [Hands-off flows: helper notes](hands-off-flows.md) | `window`, `waitFor`, `settlement`, orphan payments, timing |
| [Self-custody signer hook](self-custody.md) | The hook, unsigned v2 offers and fills, submission |
| [Risk limits and kill switch](risk.md) | Caps, bands, the three ways to halt |
| [Event feed](feed.md) | `GET /api/v1/swaps/events`, SSE, the `swap` webhook, the client |
| [P&L ledger](pnl.md) | Per-trade rows, summary, `GET /api/v1/swaps/pnl` |
| [ETH and EVM leg](evm.md) | Verify EIP-191 receipts, check an EVM payment |
| [Auto-quote and taker scanner](quote-scanner.md) | Market making and taking, off until configured |
| [Errors](errors.md) | Error classes, codes, retry rules |
| [Safety model](safety.md) | What the SDK will and will not do |
| [Troubleshooting](troubleshooting.md) | minepoa lag, 503 warming, stuck swaps |
| [Defaults and opt-outs](defaults.md) | Every default in one table |
| [Operations](operations.md) | Every generated `client.scan` and `client.swap` method (generated) |
| [JavaScript reference](reference-js.md) | Every public JS export (generated) |
| [Python reference](reference-python.md) | Every public Python name (generated) |

## Legacy v1 (retired)

v1 swaps are retired. These pages remain for existing integrations and their records. Do not start new trades with them, and do not use the v1 receipt watchers (`swapDaemon`, `autoPayReceipts`, `autoSignReceipts`) on v2 offers: they wait for a seller receipt, and v2 has none.

| Legacy page | What was in it |
| --- | --- |
| [Legacy v1 take path](swaps.md#legacy-v1-take-path-reference-only) | v1 swap stages, `takeFlow`, intents and receipts |
| [Legacy v1 receipts](self-custody.md#legacy-v1-receipts-retired) | Signing and verifying maker receipts |
| [Maker auto-sign](auto-sign.md) | Signed the release receipt for a v1 offer |
| [Taker auto-pay](auto-pay.md) | Paid a v1 offer against a verifying receipt |
| [Swap daemon](daemon.md) | Ran auto-sign and auto-pay watchers with a file journal |
| [Run an autonomous trading agent](walkthrough.md) | The old daemon walkthrough, in both languages |

## Defaults at a glance

Everything that speeds a swap up is on. Anything that starts a trade by itself waits for you to configure it.

- **On:** risk limits, kill switch, file journal, event feed, P&L ledger.
- **Off until configured:** maker auto-quote (needs a reference price, a budget and a `post` hook), taker scanner (needs a price band, a budget, a `book` and a `take` hook).
- **Legacy v1:** the daemon and its auto-sign and auto-pay watchers still behave as before if you construct them; see the retired pages above.
- Every feature has an explicit opt-out. See [Defaults and opt-outs](defaults.md).

## Conventions

- Amounts of POA are whole POA, not base units.
- JavaScript uses camelCase and millisecond options (`pollMs`). Python uses snake_case and second options (`poll_s`).
- Times in the docs are UTC unless a page says otherwise.
- Never send payment outside the network. Sign v2 payments only with your own wallet and submit them to the node, which broadcasts them.

Release notes are in the [changelog](../../CHANGELOG.md). Other docs you must read before any write: minepoa's [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md), and POASwap's [SDK pages](https://poaswap.io/docs/sdk/alerts.md).
