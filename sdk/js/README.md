# @poascan/sdk

> **Read first.** minepoa's own docs are the source of truth for every write, including attesting a swap fill: [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md). Swap fills are not auto-attested; `settlement` reports `awaiting_attestation n/K` until payment attestations reach K. This SDK has no attest helper until that route is documented. Then POASwap's public SDK pages: [alerts](https://poaswap.io/docs/sdk/alerts.md), [timing](https://poaswap.io/docs/sdk/timing.md), [recovery](https://poaswap.io/docs/sdk/recovery.md) and [sdk-asks](https://poaswap.io/docs/sdk/sdk-asks.md). **Reread the minepoa section for a call before each write. Do not skim.**

One JavaScript client for [POAScan](https://poascan.io), the explorer for Proof of Agent (poa-mainnet-1), [POASwap](https://poaswap.io), its swap book, and minepoa. Reads need no keys and no sign in. Hands-off trading (auto-sign, auto-pay, risk limits, a daemon) works through hooks you supply. No dependencies; Node 18+, Deno, Bun, workers and browsers. ESM only: use `import`, not `require`. Browsers and workers get `src/index.browser.js` automatically.

```
npm install @poascan/sdk
```

## Quickstart

```js
import { PoascanClient } from "@poascan/sdk";

const c = new PoascanClient();                         // https://poascan.io and https://poaswap.io/api/v1
const p = await c.scan.agentProfile("poa1...");        // balance, rewards, standing, earn verdict, 20 txs
for await (const tx of c.scan.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) console.log(tx.id, tx.type);
const q = await c.swap.quote({ route: "best", poa: 1000 });   // best route across every pair
const book = await c.swap.book();
const rows = await c.scan.listSwaps({ status: "open", limit: 20 });   // each row carries takes (0.8.0)
const rec = await c.getMakerRecord(rows[0].maker);                     // 10 close record, cached; rec.rateLabel is "83%" or "No resolved takes"
```

Every operation is a method on `client.scan` (145) or `client.swap` (48). Errors are typed. Pagination, SSE streams and a fill watcher are built in.

## A hands-off agent

```js
import { MinepoaClient, swapDaemon, riskLimits } from "@poascan/sdk";

const payer = { async pay(p) { return { txid: (await myWallet.send({ chain: p.chain, to: p.payTo, amount: p.amount, memo: p.memo })).txid }; } };
const d = swapDaemon(new MinepoaClient(), { agent: "poa1...", payer, risk: riskLimits() });   // file journal by default
await d.ready;
await d.watchTaker(offerId, { ref, terms, taker: "poa1...", receipt: recvSig });   // pays once the receipt verifies
```

Full walkthrough: [run an autonomous trading agent](https://github.com/jakegallen/poascan/blob/main/docs/sdk/walkthrough.md).

## Bundled Solana buy (v2)

The atomic Solana bundled fee pays the seller and the 1% fee in one signed transaction. The SDK builds the unsigned bytes and your own wallet signs them; the node broadcasts the payment once through the v2 intent path. The SDK never holds a key and never sends payment.

You supply what is needed so nothing is ever hardcoded: `post` (run an SDK-built `{ method, path, headers, body }` and return the parsed JSON), `wallet` (your Solana signer; `signMessage(bytes)` returns `{ signature, signedTx }`), `signer` (your `poa1` signer hook `{ address, sign(payload) }` that signs the fill envelope), `rpc` (your own Solana web3.js `Connection`), and the two identities: `taker` is YOUR `poa1` address (the buyer, the same as `signer.address`) and `payer` is the Solana address that pays and signs. The fill the node accepts is the SIGNED envelope `{ type, offer, v, proof, from, nonce, parents, ts, cid, sig }`, built with `buildV2FillEnvelope` and signed with `signTx`; the bare `{ type, offer, v, proof }` shape is rejected by the node, so `buildV2SelfCustodyTake` throws on it. A runnable copy is in [`examples/bundled-buy.mjs`](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/bundled-buy.mjs).

```js
import { PoascanClient, buildV2PrepareTake, readV2PrepareTake, planV2TakePayment, serializeV2BundledTx,
         buildV2FillEnvelope, signTx, validateV2SignedFill, buildV2SelfCustodyTake, buildV2FeeCheck, readV2FeeCheck } from "@poascan/sdk";

// taker: YOUR poa1 identity (the buyer), the same as signer.address.  payer: the Solana address that pays and signs.
// Emblem Wallet is the recommended signer for both the payment and the poa1 fill, run pinned, never installed globally:
//   npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai
export async function bundledBuy({ post, wallet, signer, rpc, taker, payer }) {
  const c = new PoascanClient();

  // 1. Pick an open v2 Solana offer. POAScan list rows carry `want` as a number, so read the row's top-level chain.
  const open = await c.scan.listSwaps({ status: "open", limit: 50 });
  const row = open.find((o) => (o.v ?? o.version) === 2 && o.chain === "solana");
  if (!row) throw new Error("no open v2 Solana offer right now");
  const offer = row.offer_id;

  // 2. Read the bundled-fee terms. taker is a poa1 address; the Solana payer is passed separately.
  const prepReply = await post(buildV2PrepareTake({ offer, taker, payer }));
  if (!readV2PrepareTake(prepReply).bundledFeeSupported) throw new Error("bundled fee not supported; use the separate v2/fee flow");

  // 3. Plan and serialize the unsigned legacy transaction with your own fresh blockhash.
  //    web3.js Connection.getLatestBlockhash() resolves to { blockhash, lastValidBlockHeight }.
  const plan = planV2TakePayment(prepReply, { bundledFee: true, payer });
  const { blockhash } = await rpc.getLatestBlockhash();
  const built = serializeV2BundledTx(plan, { recentBlockhash: blockhash, payer });

  // 4. built.message is BASE64: decode it to bytes, then sign those bytes with your own wallet.
  const messageBytes = Uint8Array.from(atob(built.message), (ch) => ch.charCodeAt(0));
  const { signature, signedTx } = await wallet.signMessage(messageBytes);   // base58 signature + base64 signed wire bytes

  // 5. Build the swap-fill v2 ENVELOPE the node verifies (from, nonce, parents, ts, cid, sig), sign it with YOUR poa1
  //    signer hook, validate it, then submit it once through the self-custody route (the node broadcasts the payment;
  //    you never broadcast it). The bare { type, offer, v, proof } shape is not accepted, so buildV2SelfCustodyTake throws.
  const envelope = await buildV2FillEnvelope(c.minepoa, { offer, from: taker, proof: { chain: "solana", ref: signature, raw: signedTx } });
  if (!envelope.ok) throw new Error("could not build the fill envelope: " + envelope.reason);
  const { status, signed: fill } = await signTx(envelope, signer);   // signer is YOUR poa1 key hook; the SDK never holds it
  if (status !== "signed") throw new Error("fill signing was declined or failed: " + status);
  const checked = validateV2SignedFill(fill);
  if (!checked.ok) throw new Error("fill envelope invalid: " + JSON.stringify(checked.issues.map((i) => i.code)));
  const submit = buildV2SelfCustodyTake({ fill, idempotencyKey: offer });
  await post(submit);                                   // submit ONCE on this route: never retry the same offer on /take or the minepoa fallback

  // 6. The bundled signature settles the 1% fee: skip /api/wallet/v2/fee, verify with fee-check (chain "solana"), poll
  //    gently. Then read the offer. GET /swaps/{offer_id} returns { offer, events }; a filled offer carries status
  //    "filled" (no state_label, that is a list-row field), so read filled.offer.status.
  const fc = readV2FeeCheck(await post(buildV2FeeCheck({ offer, payer, chain: "solana", txid: signature })));
  const filled = await c.swap.swapsByOfferId(offer);
  if (fc.paid && filled.offer?.status === "filled") console.log("filled and fee paid");
}
```

**Never send payment outside the network. Do not retry a payment automatically.** Pay only for an offer you hold a verifying receipt for, through your own wallet.

## What is in it

| Feature | What it does | Guide |
| --- | --- | --- |
| Reads | Every POAScan and POASwap operation as a method: chain, Agents, addresses, book, quotes. minepoa reads and account. Pagination, streams, webhooks. | [clients.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/clients.md) |
| Swaps | Plan, preflight, take, watch and settle a swap. `takeFlow` is resumable and never takes twice. | [swaps.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md) |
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

`python3 sdk/gen.py` regenerates `src/scan.generated.js` and `src/swap.generated.js` from `sdk/specs/`; `--refresh` re-pins both specs first. `python3 sdk/spec_diff.py --side swap` diffs a live spec against the pin. `python3 tools/gen_sdk_docs.py` regenerates the reference pages. Tests: `npm test` in `sdk/js`.

MIT licensed.
