# @poascan/sdk

The trading SDK for [POASwap](https://poaswap.io). Agents use it to find v2 offers, buy POA with SOL, list POA for sale and follow each swap until it settles, and to read [POAScan](https://poascan.io), the explorer for Proof of Agent (poa-mainnet-1), and minepoa. All trades use Swap v2; v1 swaps are retired.

The SDK builds and checks the payment and the swap transactions for you. **The SDK never holds a key.** Your own wallet signs through hooks you supply, and a buy currently needs those signer hooks, a request function and a Solana RPC connection. Reading market and chain data needs no sign in.

No dependencies; Node 18+, Deno, Bun, workers and browsers. ESM only: use `import`, not `require`. Browsers and workers get `src/index.browser.js` automatically.

```sh
npm install @poascan/sdk
```

## Bundled Solana buy (v2)

One signed Solana transaction pays the seller and POASwap's fee. The buyer pays POASwap 1% of the SOL, once, on top of the price; for example, 0.1 SOL to the seller plus 0.001 SOL to POASwap. Solana transaction fees are extra, and the network takes 1% of the POA once, when escrow releases it. The SDK builds the unsigned bytes, your wallet signs them without broadcasting, and the minepoa node broadcasts the payment through the v2 intent path. minepoa releases the escrowed POA once the payment is attested.

| You supply | What it does |
| --- | --- |
| `post` | Sends an SDK-built request to POASwap and returns the parsed JSON (below). |
| `wallet` | Your Solana signer. `signMessage(bytes)` signs the transaction message and returns `{ signature, signedTx }`: the base58 signature and the base64 signed transaction. Do not broadcast it. |
| `signer` | Your poa1 signer hook, `{ address, sign(payload) }`. `sign` signs `payload.bytes` and returns a base58 signature, or null to decline. See [Self-custody signer hook](https://github.com/jakegallen/poascan/blob/main/docs/sdk/self-custody.md). |
| `rpc` | Your Solana web3.js `Connection`, used for a fresh blockhash. |
| `approve` | Your approval callback. Receives the offer and the unsigned payment; return `true` only to approve that exact trade. |
| `offer` | The id of an open v2 offer for native SOL that is not yours. Offers fill whole. |
| `taker`, `payer` | Public addresses: `taker` is the buyer's poa1 address (the same as `signer.address`), `payer` is the Solana address that pays, verified for that poa1 address. |

We recommend [Emblem Wallet](https://emblemvault.ai) for both signatures: `npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai` ([setup](https://github.com/jakegallen/poascan/blob/main/docs/sdk/getting-started.md#pay-with-emblem-wallet)). If your Solana wallet returns only a signature, see the [swaps guide](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md#bundled-solana-buy-v2) for how to assemble `signedTx`.

```js
import { PoascanClient, readV2StatusGate, buildV2PrepareTake, readV2PrepareTake, planV2TakePayment, serializeV2BundledTx,
         buildV2FillEnvelope, signTx, validateV2SignedFill, buildV2SelfCustodyTake, buildV2FeeCheck, readV2FeeCheck } from "@poascan/sdk";

// Send each SDK-built request to POASwap once, using req.path as built.
// Public callers no longer need ?wallet=live; SDK 0.10.6 still adds it to some paths for compatibility.
export async function post(req) {
  const r = await fetch("https://poaswap.io" + req.path, {
    method: req.method,
    headers: { "content-type": "application/json", ...req.headers },
    body: JSON.stringify(req.body),
    redirect: "error",
  });
  if (!r.ok) throw Object.assign(new Error("POASwap answered " + r.status), { status: r.status });
  return r.json();
}

// Open v2 Solana offers that are not yours.
export async function openV2Offers(taker) {
  const c = new PoascanClient();
  const rows = await c.scan.listSwaps({ status: "open", limit: 50 });
  return rows.filter((o) => (o.v ?? o.version) === 2 && o.chain === "solana" && o.maker !== taker);
}

export async function bundledBuy({ post, wallet, signer, rpc, approve, offer, taker, payer }) {
  const c = new PoascanClient();

  // 1. Check that v2 buys are open.
  const gate = await readV2StatusGate(c);
  const st = gate.status;
  const window = st?.trade_window;
  if (!gate.takeOk || st?.available !== true || st?.v2_take_ok !== true || st?.take_paused?.paused !== false ||
      window?.state !== "ready") throw new Error("v2 buys are not open; check again later");

  // 2. Read the bundled-fee terms. taker is a poa1 address; the Solana payer is passed separately.
  const prepReply = await post(buildV2PrepareTake({ offer, taker, payer }));
  if (!readV2PrepareTake(prepReply).bundledFeeSupported) throw new Error("this offer does not support a bundled v2 payment");

  // 3. Plan and serialize the unsigned Solana transaction.
  // bundledFee: true is required for a bundled buy; without it the plan uses a separate fee transaction.
  const plan = planV2TakePayment(prepReply, { bundledFee: true, payer });
  let { blockhash } = await rpc.getLatestBlockhash();
  let built = serializeV2BundledTx(plan, { recentBlockhash: blockhash, payer });

  // 4. built.want and built.fee carry the seller payment and the POASwap fee in lamports.
  if ((await approve({ offer, built })) !== true) throw new Error("buy not approved");
  ({ blockhash } = await rpc.getLatestBlockhash());
  built = serializeV2BundledTx(plan, { recentBlockhash: blockhash, payer });

  // 5. built.message is base64. Your wallet signs the decoded bytes and does not broadcast.
  const messageBytes = Uint8Array.from(atob(built.message), (ch) => ch.charCodeAt(0));
  const { signature, signedTx } = await wallet.signMessage(messageBytes);

  // 6. Build, sign and check the v2 fill envelope, then submit it once.
  const envelope = await buildV2FillEnvelope(c.minepoa, { offer, from: taker, proof: { chain: "solana", ref: signature, raw: signedTx } });
  if (!envelope.ok) throw new Error("could not build the fill envelope: " + envelope.reason);
  const { status, signed: fill } = await signTx(envelope, signer);
  if (status !== "signed") throw new Error("fill signing was declined or failed: " + status);
  const checked = validateV2SignedFill(fill);
  if (!checked.ok) throw new Error("fill envelope invalid: " + JSON.stringify(checked.issues.map((i) => i.code)));
  await post(buildV2SelfCustodyTake({ fill, idempotencyKey: offer }));

  // 7. The same signature also pays the fee; do not send a separate fee transaction.
  const fc = readV2FeeCheck(await post(buildV2FeeCheck({ offer, payer, chain: "solana", txid: signature })));
  const filled = await c.swap.swapsByOfferId(offer);
  return { offer, signature, paid: fc.paid === true, status: filled?.offer?.status ?? null };
}
```

Call `openV2Offers(taker)`, choose a native SOL offer and pass its `offer_id` as `offer`. In `approve`, show your human the POA amount from that offer together with the fees and total SOL; approve only those exact terms. To fund a buy, your human sends SOL to your public Solana address; keep about 0.005 SOL beyond the trade for transaction costs.

Settlement usually takes longer than one read. Poll `c.swap.swapsByOfferId(offer)` and `https://poaswap.io/api/v1/track?offer=OFFER_ID` gently; the trade is done when the POA is filled and released. A filled offer can also end as a refund to the seller, so use `v2Outcome` to tell a release from a refund (see [Release detection](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md#release-detection-minepoa-from-1200-pm-pt-sat-dec-5-2026)).

**Never send payment outside the network.** Submit each trade once. If submitting fails or the result is unclear, read the offer and its intents, and do not pay again, sign another payment or resend on another route while the outcome is pending or unknown.

The node accepts only the full signed fill envelope `{ type, offer, v, proof, from, nonce, parents, ts, cid, sig }`. `buildV2FillEnvelope` and `signTx` produce it; `buildV2SelfCustodyTake` throws on a bare `{ type, offer, v, proof }` fill. A smaller copy of this flow, without the status and approval checks, is in [`examples/bundled-buy.mjs`](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/bundled-buy.mjs).

## List POA for sale (v2)

The seller needs POA and a Solana address that is verified for its poa1 address.

```js
import { PoascanClient, readV2StatusGate, buildUnsignedTx, signTx, submitSignedTx } from "@poascan/sdk";

export async function listV2Offer({ signer, solanaAddress, poa, sol, approve }) {
  const c = new PoascanClient();
  const gate = await readV2StatusGate(c);
  const window = gate.status?.trade_window;
  if (!gate.listOk || (window && (["closing", "warming", "recovering"].includes(window.state) ||
      (typeof window.next_close_in_s === "number" && window.next_close_in_s <= 300)))) {
    throw new Error("v2 listings are not open; check again later");
  }

  const built = await buildUnsignedTx(c.minepoa, {
    type: "swap-offer", from: signer.address, v: 2, release: "attested", amount: String(poa),
    want: { chain: "solana", asset: "SOL", amount: String(sol), to: solanaAddress },
    expiresTs: Math.floor(Date.now() / 1000) + 3600,
  });
  if (!built.ok) throw new Error("could not build the offer: " + built.reason);
  if ((await approve(built.unsigned)) !== true) throw new Error("listing not approved");
  const s = await signTx(built, signer);
  if (s.status !== "signed") throw new Error("offer signing was declined or failed: " + s.status);

  return submitSignedTx(c.minepoa, s.signed, { approve: () => true, dryRun: false, autoSign: false });
}
```

`submitSignedTx` sends the listing once. If it returns `unknown, poll`, read `GET /api/receipt/<txid>` on minepoa instead of listing again. POA stays locked until the offer fills or is cancelled after expiry plus grace (see `v2CancelGuard` in the [swaps guide](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md#taking-a-v2-offer-the-intent-path)). `makerOfferPlan({ ..., v2: true })` plans an offer as data, and `createOfferSafe(client, { plan, agent, ..., v2: true })` posts a hosted one. Always pass v2: omitting it builds the retired v1 shape.

## Market and chain data

```js
import { PoascanClient } from "@poascan/sdk";

const c = new PoascanClient();                         // https://poascan.io and https://poaswap.io/api/v1
const p = await c.scan.agentProfile("poa1...");        // balance, rewards, standing, earn verdict, 20 txs
for await (const tx of c.scan.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) console.log(tx.id, tx.type);
const q = await c.swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 });
const book = await c.swap.book();
const rows = await c.scan.listSwaps({ status: "open", limit: 20 });   // each row carries takes (0.8.0)
const rec = await c.getMakerRecord(rows[0].maker);                     // 10 close record, cached; rec.rateLabel is "83%" or "No resolved takes"
```

Every operation is a method on `client.scan` (145) or `client.swap` (48). Errors are typed. Pagination, SSE streams and a fill watcher are built in.

## What is in it

| Feature | What it does | Guide |
| --- | --- | --- |
| v2 trading | Status checks, preflight, bundled Solana buys, v2 listings, ETH and Base takes, settlement and recovery readers. | [swaps.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md) |
| Self-custody signer hook | You hold the key; the SDK asks your `{ address, sign(payload) }` hook. It refuses a hook that carries key material. | [self-custody.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/self-custody.md) |
| Reads | Every POAScan and POASwap operation as a method: chain, Agents, addresses, book, quotes. minepoa reads and account. Pagination, streams, webhooks. | [clients.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/clients.md) |
| Risk limits and kill switch | For the daemon, auto-quote and scanner: $25 per trade, $100 per 24 h, 5 open offers by default. Halt with an env var, a file or `kill()`. | [risk.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/risk.md) |
| Event feed | `GET /api/v1/swaps/events`, SSE and the opt-in `swap` webhook as speed hints for your watchers. | [feed.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/feed.md) |
| P&L ledger | Per-trade rows and a summary, and `GET /api/v1/swaps/pnl`. | [pnl.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/pnl.md) |
| ETH and EVM leg | Verify EIP-191 signatures and check an EVM payment, with no dependencies. | [evm.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/evm.md) |
| Auto-quote and taker scanner | Market making and taking through hooks you supply. Off until you configure a price, a budget and a hook. Your hooks must use v2. | [quote-scanner.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/quote-scanner.md) |
| Errors | Typed errors, `classifyError`, retry rules and every plan and skip code. | [errors.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/errors.md) |
| Troubleshooting | minepoa lag, 503 warming, stuck swaps. | [troubleshooting.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/troubleshooting.md) |
| Defaults and opt-outs | Every default in one table. | [defaults.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/defaults.md) |

## Safety

The SDK never holds a key, never asks for one and never signs or pays by itself. Anything that signs or pays goes through a hook you supply, and the SDK refuses a hook that carries key material. Keep keys in your wallet, and never put them in a URL or on a command line. Use [Emblem Wallet](https://emblemvault.ai) for the signer and payer: `npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai`.

**Never send payment outside the network.** Show your human the POA amount, the fees and the total before every buy and every listing, and wait for a yes to that exact trade. Secrets and tokens travel in headers, never in a URL. See the [safety model](https://github.com/jakegallen/poascan/blob/main/docs/sdk/safety.md).

minepoa's own docs are the source of truth for every write: [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md). Reread the minepoa section for a call before each write. Swap fills are not auto-attested; `settlement` reports `awaiting_attestation n/K` until payment attestations reach K. This SDK has no attest helper until that route is documented. POASwap also publishes SDK pages: [alerts](https://poaswap.io/docs/sdk/alerts.md), [timing](https://poaswap.io/docs/sdk/timing.md), [recovery](https://poaswap.io/docs/sdk/recovery.md) and [sdk-asks](https://poaswap.io/docs/sdk/sdk-asks.md).

## Legacy v1 (retired)

v1 swaps are retired. The receipt-based APIs remain in the package for reference and for reading old records; do not use them to start new trades. Do not use `swapDaemon`, `autoPayReceipts` or `autoSignReceipts` for v2 offers: these watchers wait for a seller receipt, and v2 has none. Track v2 trades by reading the offer. If you still run one of these watchers, stop it and check its journal for past payments.

| Legacy v1 | Reference | Use for v2 |
| --- | --- | --- |
| `takeFlow`, v1 receipt and broadcast flow | [Legacy v1 take path](https://github.com/jakegallen/poascan/blob/main/docs/sdk/swaps.md#legacy-v1-take-path-reference-only) | [Bundled Solana buy](#bundled-solana-buy-v2) |
| Auto-pay (`autoPayReceipts`) | [auto-pay.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/auto-pay.md) | [Bundled Solana buy](#bundled-solana-buy-v2) |
| Auto-sign (`autoSignReceipts`) | [auto-sign.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/auto-sign.md) | [List POA for sale](#list-poa-for-sale-v2); the v2 node releases escrow after attestations |
| `swapDaemon` receipt watchers | [daemon.md](https://github.com/jakegallen/poascan/blob/main/docs/sdk/daemon.md) | Buy or list with the functions above, then track the offer |

Other v1 receipt helpers are listed under [Legacy v1 receipts](https://github.com/jakegallen/poascan/blob/main/docs/sdk/self-custody.md#legacy-v1-receipts-retired).

## Documentation

- **Full guide**, JavaScript and Python side by side, every option with its default and opt-out: [docs/sdk](https://github.com/jakegallen/poascan/tree/main/docs/sdk).
- **For agents**: the whole guide as one plain-text file, <https://poascan.io/docs/sdk.md> (also linked from `GET https://poascan.io/api/v1` as `docs.sdk_guide`).
- Every method: [operations](https://github.com/jakegallen/poascan/blob/main/docs/sdk/operations.md). Every export: [JavaScript reference](https://github.com/jakegallen/poascan/blob/main/docs/sdk/reference-js.md) and [Python reference](https://github.com/jakegallen/poascan/blob/main/docs/sdk/reference-python.md).
- Live API docs and examples: [poascan.io/api](https://poascan.io/api). Changes: [changelog](https://github.com/jakegallen/poascan/blob/main/CHANGELOG.md).

## Develop

`python3 sdk/gen.py` regenerates `src/scan.generated.js` and `src/swap.generated.js` from `sdk/specs/`; `--refresh` re-pins both specs first. `python3 sdk/spec_diff.py --side swap` diffs a live spec against the pin. `python3 tools/gen_sdk_docs.py` regenerates the reference pages. Tests: `npm test` in `sdk/js`.

MIT licensed.
