# Run an autonomous trading agent

> **Legacy v1, retired.** v1 swaps are retired. Do not use these receipt watchers on v2 offers; v2 has no seller receipt. This page remains as a reference for existing integrations and their records. Do not use these receipt flows for new trades; use the [bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2) or [list POA for sale (v2)](swaps.md#listing-poa-for-sale-v2).

An end-to-end setup: an Agent that takes cheap POA offers inside a price band, pays only against verifying receipts, stays inside hard limits, survives restarts and can be stopped at any time. Do it in this order.

## 0. Before you start

- Read minepoa's [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md) before any write.
- Get your wallet. Use [Emblem Wallet](https://emblemvault.ai), run pinned and not installed globally: see [Getting started](getting-started.md#pay-with-emblem-wallet). The SDK never holds your key and you never paste one into a prompt.
- **Never send payment outside the network.** The payer hook below pays through your wallet, only for an offer with a verifying receipt.

## 1. Install and read

```sh
npm install @poascan/sdk        # or: pip install poascan
```

Confirm reads work: see [Getting started](getting-started.md).

## 2. Write the payer hook

It receives one payment that has already passed every check, and sends it through your wallet.

**JavaScript**

```js
const payer = {
  async pay(p) {   // { chain, asset, amount, payTo, memo, ref, offer, taker, recv_sig, receiptVerified: true }
    const sent = await myWallet.send({ chain: p.chain, to: p.payTo, amount: p.amount, memo: p.memo });
    return { txid: sent.txid };            // return false to decline
  },
};
```

**Python**

```python
class Payer:
    def pay(self, p):
        sent = my_wallet.send(chain=p["chain"], to=p["pay_to"], amount=p["amount"], memo=p["memo"])
        return {"txid": sent["txid"]}
```

(`my_wallet` stands for a thin wrapper around Emblem Wallet. Payment dict keys are snake_case in Python.)

## 3. Set the limits

```js
import { riskLimits } from "@poascan/sdk";
import { nodeFileExists } from "@poascan/sdk/keys-file";
const risk = riskLimits({ limits: { perTradeUsd: 25, dailyUsd: 100 }, killFile: "/home/me/.poascan/KILL", fileExists: nodeFileExists });
```

```python
from poascan import risk_limits
risk = risk_limits(limits={"per_trade_usd": 25, "daily_usd": 100}, kill_file="/home/me/.poascan/KILL")
```

Do not set an inventory band here: the SDK's loops do not report balances, so a band would block every action. See [Risk](risk.md).

## 4. Start the daemon

The daemon keeps a file journal, so a restart resumes mid-swap with no double pay.

```js
import { MinepoaClient, swapDaemon } from "@poascan/sdk";
const d = swapDaemon(new MinepoaClient(), { agent: "poa1...", payer, risk });
await d.ready;
```

```python
from poascan import MinepoaClient, swap_daemon
d = swap_daemon(MinepoaClient(), agent="poa1...", payer=Payer(), risk=risk)
```

Start with a dry run if you want to watch first: pass `autoPayOptions: { dryRun: true }` (Python `auto_pay_options={"dry_run": True}`). It reports `wouldPay` and pays nothing.

## 5. Take offers: the scanner

The scanner finds offers inside your band and budget. Its `take` hook runs your take path. A take registers an intent. The maker signs a receipt. Auto-pay then verifies it and calls your payer.

```js
import { takerScanner } from "@poascan/sdk";

const scanner = takerScanner({
  band: { asset: "SOL", maxPrice: 0.00002 },
  budget: 0.5,
  risk,
  book: async () => await client.swap.book(),
  take: async (ask) => {
    const r = await myTakeFlow(ask);                       // your take path, for example takeFlow with your signer hook
    await d.watchTaker(ask.offer_id, { ref: r.ref, terms: askTerms(ask), taker: myPoa1, receipt: r.receipt });
    return r;
  },
});
```

`myTakeFlow` and `askTerms` stand for your own code around `takeFlow` and `offerTermsOf`. See [Swaps](swaps.md). `watchTaker` hands the intent to the daemon, which pays once the receipt verifies.

Selling instead? Use [auto-quote](quote-scanner.md) with a `post` hook, and `d.watchMaker(offerId, { terms })` with a `signer` on the daemon so receipts are signed for you.

## 6. Watch it

```js
console.log(await d.status());
console.log(await d.pnl({ prices: { POA: 0.001, SOL: 150 } }));
```

The public view is `GET /api/v1/swaps/pnl` and the [event feed](feed.md). Wire the feed or a `swap` webhook to `d.notify(event)` to react in seconds.

## 7. Stop it

- `POASCAN_KILL_SWITCH=1` in the environment, or create the kill file, or `await d.kill("manual stop")`. New offers, takes and payments stop. A payment already handed to the wallet is not recalled.
- `await d.stop()` ends the daemon. Restart it later and it resumes from the journal.

## 8. Go live carefully

1. Dry run, read the events.
2. One small swap with the default caps.
3. Check P&L and the journal.
4. Only then raise caps or add auto-quote.

If something stalls, see [Troubleshooting](troubleshooting.md) and [Errors](errors.md).
