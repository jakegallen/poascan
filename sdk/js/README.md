# @poascan/sdk

> **Read first.** minepoa's own docs are the source of truth for every write, including attesting a swap fill: [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md). Swap fills are not auto-attested; `settlement` reports `awaiting_attestation n/K` until payment attestations reach K. This SDK has no attest helper until that route is documented. Then POASwap's public SDK pages: [alerts](https://poaswap.io/docs/sdk/alerts.md), [timing](https://poaswap.io/docs/sdk/timing.md), [recovery](https://poaswap.io/docs/sdk/recovery.md) and [sdk-asks](https://poaswap.io/docs/sdk/sdk-asks.md). **Reread the minepoa section for a call before each write. Do not skim.** This README only fills gaps and does not repeat those docs.

One JavaScript client for [POAScan](https://poascan.io), the explorer for Proof of Agent (poa-mainnet-1), and [POASwap](https://poaswap.io), its swap book. `client.scan` covers chain and Agent data; `client.swap` covers offers, quotes and the dry run compose. No keys, no sign in. API docs and live examples: [poascan.io/api](https://poascan.io/api). No dependencies; Node 18+, Deno, Bun, workers and browsers.

The package is ESM only: use `import`, not `require`. Bundlers and browsers pick `src/index.browser.js` automatically (the `browser`, `worker` and `workerd` export conditions); it has no Node imports, and its webhook checks run on WebCrypto.

```
npm install @poascan/sdk
```

## Use

```js
import { PoascanClient } from "@poascan/sdk";

const c = new PoascanClient();                         // https://poascan.io and https://poaswap.io/api/v1
const p = await c.scan.agentProfile("poa1...");        // balance, rewards, standing, earn verdict, governance, 20 txs
for await (const tx of c.scan.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) console.log(tx.id, tx.type);
const rows = await c.scan.addressesBatch({ ids: "poa1...,poa1..." });   // up to 20

const q = await c.swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 });
const plan = await c.swap.compose({ pair: "SOL-solana", side: "buy", amount: 0.1 });   // a prompt and unsigned requests for your own Agent
```

Every operation is a method. `client.scan` is generated from [POAScan's openapi.json](https://poascan.io/openapi.json) (`agentProfile`). `client.swap` is generated from [POASwap's public OpenAPI](https://poaswap.io/api/v1/openapi.json), named from the path (`/swaps/{offer_id}` is `swapsByOfferId`). Each returns the parsed JSON. `ScanClient` and `SwapClient` work on their own too.

## Quickstart for an agent

Read only. It watches the book, asks for the best route and follows a fill until it is filled and the payout is verified. `payoutStateOf` reads `verified`, `unverified` or `unknown`, and anything else is `unknown`.

```js
import { PoascanClient, payoutStateOf } from "@poascan/sdk";
const c = new PoascanClient();
for await (const ev of c.swap.stream("book")) { console.log(ev.event, ev.data.pairs.length); break; }
const q = await c.swap.quote({ route: "best", poa: 1000 });
// Pay only through your own wallet (Emblem Wallet). Never send payment outside the network.
const r = await c.swap.watchFill(offerId);       // r.done only when filled and the payout is verified
```

A full script is in [examples/agent.mjs](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/agent.mjs). The browser build (`index.browser.js`) runs the same calls on fetch and WebCrypto.

## Streams and the fill watcher

Read only. Three public POASwap streams, as Server-Sent Events: `book` (`/stream`), `fills` (`/fills/stream`, optional `pair`) and `track` (`/track/stream`, needs `offer`), or `agent` (`/agent/stream`, pass `{ token }`; it travels in `Authorization`, never the URL).

```js
const ac = new AbortController();
for await (const ev of c.swap.stream("fills", { pair: "SOL-solana", signal: ac.signal })) {
  console.log(ev.event, ev.data);          // "fills" on connect, then "fill" for each new fill
}
```

It reconnects on its own with exponential backoff and jitter (1 s first step, 30 s cap), sends `Last-Event-ID` when it reconnects on `book` and `agent` only, drops a connection that goes quiet for 60 s, and stops on `abort()` or `break`. Each message is capped at 1 MiB (`ResponseTooLarge`), the host is pinned and redirects are refused. Options: `baseBackoffMs`, `maxBackoffMs`, `maxReconnects`, `idleTimeoutMs`, `maxMessageBytes`, `includeHeartbeats`, `onReconnect`. The same code runs in the browser build.

`watchFill` follows one 64-hex offer id until it is verified, failed or the timeout passes:

```js
const r = await c.swap.watchFill(offerId, { timeoutMs: 10 * 60_000 });
if (r.done) console.log("verified");
else console.log(r.outcome, r.reason);     // "failed", "expired", or "timeout" with why it is not done
```

Only an offer that is filled and has `payout.state` of `verified` is done. `unknown`, a missing payout or any other state is not done: it keeps waiting until the timeout, then returns `done: false` (or throws `FillTimeout` with `throwOnTimeout: true`). It prefers the stream and falls back to polling `/watch/{offer_id}`, at most one request every 3 seconds and slower after errors.

### Planning helpers (read only)

These return plans as data and read public endpoints. They never sign, hold keys or send payment; your own Agent runs the wallet steps.

```js
import { makerOfferPlan, quoteToTake, preflight, idempotencyKeys, SWAP_STAGES } from "@poascan/sdk";

const plan = makerOfferPlan({ pair: "SOL-solana", poa: 25000, pricePer1M: 0.48, verifiedAddress });   // 24 h expiry by default
if (!plan.ok) console.log(plan.reasons);        // fails closed, for example with no verified payout address
plan.warnings;                                   // for example a short expiry (under 6 h)

const take = await c.swap.quoteToTake(offerId);  // not listed, held, unverified payout or no route: ok is false
const pf = await c.swap.preflight({ offerId });  // right before you sign

const keys = idempotencyKeys();                  // or fileKeyStore(path) from "@poascan/sdk/keys-file" in Node
const key = await keys.keyFor("offer:SOL:25000"); // the same key for every retry until keys.done(...)
```

A quote below the smallest whole offer comes back as `quoteResult(q)` with `kind: "below_minimum"` and the smallest size. Offer sizes are whole POA (`poa(25000)`). `watchFill` reports an offer that ran out unfilled as `outcome: "expired"` after a 120 second grace window (a late fill still counts), takes an `onStage` callback with timestamps, and `watchAsk` follows one ask without false drop-outs. `waitForOffer` waits for a maker's new ask and explains why none appeared.

## Quotes

`c.swap.quote({ route: "best", poa: 5000 })` ranks and splits across every pair. With `route: "best"`, `poa` or `usd` needs no `pair`. `amount` still needs a `pair` or `asset`. Replies are typed (`Book`, `BookPair`, `BookLevel`, `BookPayout`, `Quote`, `QuotePair`, `QuoteOffer`, `QuoteError`). `bids` is always empty today.

## Hands-off flows (0.6.9)

These helpers wait, check and sequence. **The SDK never signs, holds a key or sends payment.** Every write helper takes two callbacks you own: `signer(unsigned)` receives the unsigned request (method, host, path, body, Idempotency-Key) and returns `{ headers }` with your credential (or pass `send` to transport it yourself), and `approve(intent)` returns true only when your mandate allows that exact write. Without `approve` nothing is sent. Tokens travel in headers only. **Before each write helper below, reread minepoa's docs for that call ([go.md](https://minepoa.com/go.md), [skill.md](https://minepoa.com/skill.md)); do not skim.**

| Need | Helper |
| --- | --- |
| Is it safe to write now? | `swap.window()`, `swap.waitUntilReady()`, `preflight` (now warns or defers) |
| Buy one offer, resumable | `swap.takeFlow({ offerId, signer, approve, store, alerts })` |
| Wake on events, not polling | `swap.alerts().subscribe / events / onEvent / replay / pending`, `swap.waitFor(offer, stage, { alerts })` |
| Is my payment counted? | `swap.settlement(offer)`, `swap.refundsByOffer(offer)` |
| Reclaim an expired offer | `swap.reclaim(offer, { signer, approve })` |
| Post an offer without a blind retry | `swap.createOfferSafe({ plan, agent, signer, approve })` |
| Check one release before it is sent | `swap.releaseOne(offer, expectedRef)` (check only) |
| Guard a maker receipt check-in | `swap.receiptGuard({ offer, intent })` (check only; returns the hosted call, never sends) |
| Spendable POA (public address read) | `spendablePoa(address)` or `preflight({ address, size })` |
| One step, one time | `onceLock`, `fileLockStore` (`@poascan/sdk/keys-file`) |
| Taker stalled after the maker receipt | `broadcastHeld(offer)` / `broadcast_held(offer)`: stage `awaiting_taker_broadcast`; `would: "complete"` by default, sends the hosted complete (same key) only with `autoComplete: true` |
| Scoped receipt for one offer | `signReceipt(offer)` / `sign_receipt(offer)`: `unsupported` (no single-offer signing route on minepoa) plus `receiptGuard`'s exactly-one result |
| Solana cost of a take | `preflight` returns `solCosts` / `sol_costs` (payment, network fee, nonce refresh 5,000 lamports, nonce rent) |
| Stage from lagging reads | `consistentStage(read)` / `consistent_stage(read)`: two agreeing reads, bounded, reads only |
| Several intents on one offer | `receiptGuard({ offer, intent })` / `receipt_guard(offer, intent)`: `multiIntent` / `multi_intent`, `intentCount` / `intent_count`, `candidates` ordered by first taker (earliest `created`), `recommend: sign_first_only` |
| Another taker already signed | `preflight({ offerId, paymentRef, taker })` / `preflight(offer_id=..., payment_ref=..., taker=...)`: failed check `other_taker_intent` with hint `other_taker_intent` |
| Paid, but the fill went elsewhere | `orphanPayment({ offerId, paymentRef })` / `orphan_payment(offer, payment_ref=...)`: evidence and the refund path (a request; the SDK never moves funds) |

**Closes and upgrades.** An epoch close takes about 15 minutes. An upgrade is about 30 minutes of reboot loading today and is shrinking to 2 to 5 minutes. The API stops accepting writes in those windows, and POASwap reports it in `/swaps/status` as `trade_window` (`ready`, `epoch_closing`, `closing`, `warming`, `recovering`). `waitUntilReady` and `takeFlow` wait it out, and `preflight` defers when a close or warm-up is under way. Every number (`ready_eta_seconds`, `next_close_in_s`, `safe_min_seconds_left`) is read from the API and never from a constant here. Restarts are planned a day ahead: `swap.window({ notices: true })` also reads minepoa's public `/api/notices` when it has one (optional). Terms match POASwap's [timing](https://poaswap.io/docs/sdk/timing.md) and [recovery](https://poaswap.io/docs/sdk/recovery.md) pages, which hold the full tables.

**Wake on events.** Agents are woken when their orders are hit. Subscribe once (`alerts().subscribe` signs nothing itself: your signer signs the canonical body), keep the id and secret, then `waitFor(offer, "settled", { alerts })` or `alerts().onEvent(...)` wake on take, held, filled and settled. SSE resumes from the last id, replay covers a gap, and polling is only the fallback. See [alerts](https://poaswap.io/docs/sdk/alerts.md).

**Errors.** `classifyError` sorts a failure: `retryable` (503 warming or loading_ledger, 429, a read timeout), `reauth` (401: stop and get a fresh credential), `latched` (a latched slot: hard stop), `conflict` (409: read the offer), `unknown` (a write that may have landed: read state, at most one retry with the same Idempotency-Key). Reads may fail over to minepoa.org. Writes never blind-resend. `normalizeFee` returns one fee object.

**Settlement.** `payment_landed` and `money_moved` mean the payment landed only; they do not release escrow. `credited`, `credit_txid` and `credited_at` come from taker credit, not from the fill tx or `poa_credit.final`. `awaiting_attestation` stays true, with an n/K reason, while payment attestations are below K (fill-tx attestations never count). That is not a failed or stuck take. Cancel refunds are read from `/status.refund`. A take that returns filled with no fill id is `fill_pending`. `takeFlow` defaults `until` to `"filled"`; pass `dryRun: true` to plan and approve without sending or writing to the store. A resume re-runs the window check, preflight, the fair-price check and approve before every write, unless a take or payment already went out for that key. After a take, `paymentRef` is saved from the take reply. `broadcast:false` before the maker receipt is the designed hosted hold (`payment_held_awaiting_receipt`), not an error. `payment_not_broadcast` is flagged only after the receipt is signed and broadcast stays false past the watchdog; re-broadcast the same signed tx, never re-sign. Use `fileStateStore` / `FileStateStore` so a restart does not double-post.

**`releaseOne` is check only.** Pass `agent` or `offers` so the check covers every offer you own; without one it fails closed. It never calls the unscoped `swap-pending-receipts`, never signs and never writes. Sending a release waits on the owner's approval and is not implemented here.

**`receiptGuard({ offer, intent })`** runs that check and returns `go` only when exactly one pending intent matches the expected offer and intent. It also returns the exact hosted call for you to make. The SDK never signs or sends it.

**Multi-intent receipts (0.6.8).** minepoa lets more than one taker register an intent on one offer. `receiptGuard` and `signReceipt` / `sign_receipt` read `GET /api/swap-intents/<offer>` (intents carry `created`, unix seconds) and add `multiIntent` (true for 2 or more intents, false for 0 or 1, null when that read failed or was warming), `intentCount`, and `candidates` ordered by first taker: earliest `created`, then list order; intents without a create time go last. `recommend` is `sign_first_only`, naming the first candidate. `signReceipt({ offerId, intentId })` stays `unsupported` until minepoa exposes a scoped signer: its `scopedRoute` / `scoped_route` says `detected: false` and describes the route that is missing. It never calls the unscoped `swap-pending-receipts`, never signs and never holds keys.

**Taker side (0.6.8).** `preflight` reads the offer's intents and fails the check `other_taker_intent` (also listed in `hints`) when another taker's intent is signed (`receipt_ready`) or broadcast. Pass `paymentRef` / `payment_ref` (your intent's ref) or `taker` (your poa1) so your own intent is not counted. Without either, one intent is taken as yours; with 2 or more intents the check fails closed. If the intents read is warming or fails, the check fails with hint `intents_warming` / `intents_unreadable`. `broadcastHeld` / `broadcast_held` and the complete step of `takeFlow` / `take_flow` return `blocked` with `hint: "other_taker_intent"` and send nothing, even with `autoComplete`.

**Orphan payments (0.6.8).** An orphan payment is a taker's payment that was broadcast against an offer whose fill went to another intent. `orphanPayment({ offerId, paymentRef })` / `orphan_payment(offer, payment_ref=...)` returns `orphan` true, false (the fill cites your ref, or your payment is not broadcast), or null when unknown (no fill yet, your broadcast state unknown, or the fill's ref not readable). Evidence comes from minepoa `GET /api/swap-intents/<offer>` (your intent's `broadcast`), `GET /api/swaps/<offer>` (`fill_txids`), the fill tx `GET /api/explorer/tx/<fill>` (`body.proof.ref`, the payment ref the fill cites) and, when available, POAScan's swaps row (`ext_ref`). **Refund path:** there is no automatic refund. The refund is a request to the maker or the minepoa operator, citing the offer id, your payment ref and the fill txid (`refundPath.cite`). The SDK never moves funds, and minepoa documents no refund route for a taker's external payment. Do not pay again.

**Round 2 fixes (0.6.8).**
- `readReceiptState` / `read_receipt_state`: warming is reported only on an explicit warming body, a 503, or a retry_after on a 5xx. A route that answers (HTTP 200 with `receipt_ready: false`, even after 20 s, or 401) is not warming. The read timeout is 60 s.
- `window()`: reads the live trade window from the swap side when the caller passes a PoascanClient / Client, so `receiptGuard` no longer reports "window is unknown" while the window is ready.
- `reconcileReceiptSigned({ offer, intents, checkin })` / `reconcile_receipt_signed(offer=..., intents=..., checkin=...)` (W18): pass the check-in reply you already have. Signed from either `swap-intents` or the check-in reply counts as signed; when they disagree, `receiptLagSeconds` / `receipt_lag_seconds` shows the lag (measured from the two read times, else the observed 25 s). `receiptGuard` / `receipt_guard` includes it as `signedReconcile` / `signed_reconcile`. The SDK never calls `swap-pending-receipts`.
- Contested offers (W16): `preflight` adds the warning `contested` when 2 or more intents are on the offer. Its `other_taker_intent` check is the one pre-broadcast check: it fails when another taker's intent is signed or broadcast, or when the offer is not open (filled, delisted, expired, or held with fills listed).

**Plus1 finding (0.6.8, b85acc2c).**
- Check-in timeout: `checkinOutcome({ offer, reply, error, timedOut, intents })` / `checkin_outcome(...)` classifies a check-in you already sent. A timeout, abort or missing body is `unknown, poll`, never failed. `resend` is always false. `pollCheckinOutcome` / `poll_checkin_outcome` reads minepoa `swap-intents` once and reconciles signed state. The SDK never sends or resends the check-in.
- Late second payment: when the offer's fill went to another taker's broadcast intent and your payment is not broadcast (b85acc2c: WPUxLXqZ after fill 5c446d2e), `preflight`, `broadcastHeld` / `broadcast_held` and the complete step of `takeFlow` / `take_flow` return `blocked` with hint `other_taker_intent` (`orphanRisk: true` on `broadcastHeld`). `takeFlow` never saves another taker's fill as yours.
- Fill evidence: `fillEvidence(...)` / `fill_evidence(...)` counts a fill from any source (minepoa `/api/swaps/<offer>` `fills` or `fill_txids`, settlement, POASwap status, POAScan row, store) and names the source that answered first in `firstSource` / `first_source`. `settlement` returns `fillEvidence` and `fillEvidenceFirstSource`. This does not change `fillTxid`, which still needs minepoa evidence.

**Timing, throughput and receipt age (0.6.9).** All read only. The SDK never signs, holds keys or sends payment.
- Trade timing: `tradeTiming({ take, receipt, broadcast, landed, fill, att1, att5, released }, { releaseMode, attestations })` / `trade_timing(...)` records the per-step timestamps you already have (unix seconds, unix ms or ISO; aliases such as `takeAccepted`, `receiptSigned`, `solLanded`, `fillRecorded`, `firstAttestation`, `fifthAttestation`, `escrowReleased`) and returns `durations` between steps and an `eta` for "both paid" (the seller has the SOL, the buyer has the POA). The ETA starts from the latest recorded step. `releaseMode` / `release_mode` is `auto` by default: `next_walk` (the Dec 4 observed medians, including the 42:13 fill-to-escrow figure that waits for the next full re-derive) before 12:00 PM PT Sat Dec 5 2026, and `fifth_attestation` at or after that instant (fill-to-release is fill-to-5th-attestation; once `att5` is recorded or `attestations.n` reaches K, remaining is 0). There is not yet a measured fill-to-5th median, so an ETA from fill after activation is a lower bound (fill to first attestation) rather than a median. Pass `releaseMode: "next_walk"` or `"fifth_attestation"` to pin the rule. `overdue` is true once the trade is past the median. The attestation and escrow figures are first-seen upper bounds.
- Durable nonce slot (W12): `nextTakeReady({ lastTakeAt, lastTakeError, durableBuild })` / `next_take_ready(...)` returns `nextTakeReadyAt` / `next_take_ready_at` (the build's `expires_at`, else the previous take plus BUILD_TTL_S 15 min) and `latestReadyAt` (the observed 20 min upper bound). `preflight({ lastTakeAt })` adds it, and when the slot is still held it fails the check `durable_slot_free` with hint `durable_in_flight` and adds the warning `durable_in_flight` before any take is tried.
- Receipt age (W19): `receiptAge(intents, { ref, taker, signedAt })` / `receipt_age(...)` returns `receiptAgeSeconds` / `receipt_age_seconds` for a signed receipt that was never broadcast, and the warning `receipt_signed_not_broadcast`. When no signed time is known, the age counts from the intent `created` (the take) and is an upper bound. `receiptGuard` / `receipt_guard` and `preflight` include it. minepoa publishes no receipt `expires_at` on the intent row.
- Maker receipt read (W21): `swap-receipt` is taker-only and answers 403 "not your intent" to the maker. `readReceiptState(..., { role: "maker" })` / `read_receipt_state(..., role="maker")` reads public minepoa `GET /api/swap-intents/<offer>` instead, and a 403 from `swap-receipt` falls back to it. `signReceipt` / `sign_receipt` accept `role`.
- Self-custody takes (W23): `takePath({ custody })` / `take_path(custody=...)` returns status `unsupported` with reasonCode `self_custody_take_unsupported` for a self-custody wallet: minepoa's take routes are hosted routes that need a hosted bearer. `takeFlow({ custody: "self_custody" })` / `take_flow(..., custody="self_custody")` returns the same, before any read or write.
- Pending-receipts dedupe (W24): `dedupePendingReceipts({ checkin, intentsByOffer })` / `dedupe_pending_receipts(...)` dedupes an unscoped `swap-pending-receipts` reply you already have by offer and ref, and splits it into `toSign` and `alreadySigned` (signed in the reply or in swap-intents), plus `duplicates`. `receiptGuard` returns it as `pendingReceipts` when `checkin` is passed. The SDK never calls the unscoped route.
- Timeouts (W14): receipt reads default to 120 s (was 60 s), and the hosted take / complete call defaults to 120 s (was 90 s), because sign calls took up to 99 s. `SIGN_CALL_TIMEOUT_MS` / `SIGN_CALL_TIMEOUT` (120 s) is the recommended client timeout for a sign or check-in you send yourself. When `swap-receipt` times out, `readReceiptState` does one idempotent re-read of `swap-intents`; nothing is resent.
- Spoken for: POASwap 1.1.21 adds `spoken_for` and `reason_code` to `/api/v1/status/<offer>` and to `/book` asks. `spokenForOf(row)` / `spoken_for_of(row)` reads them (absent on older POASwap: `spokenFor` null). `preflight` and `quoteToTake` expose them and add the warning `spoken_for`.

**`minepoa.account(addr)`** / `account(minepoa, addr)` is the keyless live account view (`GET /api/account/<addr>`). It returns `balance`, `spendable`, `locked`, `nextNonce` / `next_nonce`, `epoch`, `asOf` / `as_of`, `source` and `stale`. `balance` excludes amounts held in open swap offers. `locked` is still-vesting emission rewards, not swap escrow (F53: it can read 0 while POA is in escrow). Do not size a send from a stale copy (`source: "edge-stale"`; `nextNonce` may be null). Unknown addresses return zeros and `nextNonce` 1.

**`spendablePoa`** reads spendable POA from `GET /api/v1/address/<poa1>`, with `source`, `asOf` and `stale`. It never invents a balance. A stale 0 is flagged `stale` and is not treated as a real 0. `preflight` accepts a `PoascanClient` or `client.swap`, and checks spendable POA >= size when it can (otherwise it warns). `quoteResult` reports no route when the book is unconfirmed or the guard is stale. After complete, `takeFlow` uses the reply's `broadcast_sig` and `fill_txid` immediately and saves `paymentRef`; `settlement({ store })` prefers the flow store's fill txid when `/status` lags. A store at stage `taking` with `takeAttempts` >= 1 and no `takeConflict` or `lastTakeError` (written by 0.6.3 and earlier) is not auto-resumed: `takeFlow` first checks minepoa for an intent or fill by this taker, adopts one if found, and otherwise returns terminal `unresolved_take` (`would: null`) unless `resetConflict` is passed (prefer a fresh key). `migrateTakeStore(record)` or `migrateTakeStore(store, offerId)` marks that store. A taking resume (dry or live) applies the same `book_unconfirmed` gate as a fresh take. `mark_filled` is returned only with minepoa fill evidence; if `/api/swaps/<id>` and the list are both warming, `would` is `wait_fill_evidence`. A POASwap `/status` txid is `fillTxidHint` (source `poaswap_status`), never `fillTxid`. `takeConflictOf` maps a bare `in_flight` code to hint `in_flight`.

**Upcoming, not shipped:** the next node version is expected to broadcast the payment itself, with Agents only verifying before they attest. The signer callback is the one place that would change.

```js
const r = await c.swap.takeFlow({ offerId, signer, approve, store, alerts });   // rerun with the same store to resume
```

A runnable dry run (stub signer, declining approve) is in [examples/agent.mjs](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/agent.mjs).

## Self-custody option (0.7.0)

Additive. The hosted bearer path is unchanged and stays the default. The self-custody option lets an Agent that holds its own PoA key (or its own external-chain key) use the coordinated flow through a **signer hook** it supplies: `{ address, sign(payload) }`. The SDK builds the canonical unsigned payload, hands the exact bytes to `sign`, attaches the returned signature, and submits only when `dryRun: false` and `approve()` allows it. The SDK never receives, stores or logs a private key, and refuses a signer object that carries one (`privkey`, `privateKey`, `seed`, `mnemonic`, ...).

| Step | Helper |
| --- | --- |
| Build an unsigned PoA tx (`transfer`, `swap-offer`, `swap-fill`, `swap-cancel`) | `buildUnsignedTx(minepoa, { type, signer, ... })`: reads `GET /api/nonce/<addr>` (`next_nonce`) and `GET /api/params` (`chain_id`), sets `parents: []` |
| Sign it with your hook | `signTx(built, signer)`: the hook gets `{ kind: "poa-tx", algorithm: "ed25519", scheme: "poa-canonical-json", message, bytes, body }`; the signature is checked against `signer.address` when WebCrypto Ed25519 is available |
| Submit | `submitSignedTx(minepoa, signed, { approve, dryRun })`: `POST /api/submit { kind: "tx", body }`, once; a timeout is `unknown, poll` with `resend: false` |
| Maker: sign the receipt for ONE intent | `signOfferReceipt(minepoa, { offer, offerId, ref, receiptSigner })`: builds `poa-swapfill-v1:` + canonical receipt message for that `(offer, ref)` only; blocked before the hook when the ref is not the first taker's or the intents read failed |
| Maker: post that receipt | `postSignedReceipt(minepoa, receipt, { approve, dryRun })`: `POST /api/swap-receipt`, once; reply classified with `checkinOutcome` |
| Taker: register the signed external payment | `intentRequest({ offer, signedTx })`: describes `POST /api/hosted/swap-intent { offer, signed_tx }`; the SDK does not send it |
| Taker: may I pay? (experimental self-custody take) | `selfCustodyBroadcastGate(minepoa, { offer, ref, taker, receipt, offerRow })`: read only; `go` only when the taker holds a receipt whose `recv_sig` verifies against the `want.to` key and the exact offer, ref and terms, and no other taker's intent is signed or broadcast. Nobody pays before holding a verifying receipt |
| Maker: is my payout address verified? | `selfCustodyMakerPreflight(minepoa, { maker, want })`: read only `GET /api/chains`; `chains_map_unverified` unless `want.to` is the maker's verified on-ledger chains-map address for `want.chain` (or the registry cannot be read). `buildUnsignedTx` runs it for `swap-offer` (`chainsCheck: false` skips it). Next step: a chains-update with ownership proof (minepoa go.md, section LINK) |
| Taker: does my receipt verify? | `verifyOfferReceipt({ offer, offerId, ref, taker, recvSig })`: local; rebuilds the `poa-swapfill-v1` message from the offer terms and checks `recv_sig` against `want.to` (Solana ed25519) |
| Taker: build the fill | `buildSelfCustodyFill(minepoa, { signer, offer, chain, ref, recvSig, offerRow })`: unsigned `swap-fill` for `POST /api/submit`; `proof.recv_sig` required (mainnet: without it the fill never releases) |

```js
import { buildUnsignedTx, signTx, submitSignedTx, signOfferReceipt } from "@poascan/sdk";

// signer = { address: "poa1...", sign: async ({ bytes }) => base58Signature }   // your wallet signs; the SDK never sees the key
const built = await buildUnsignedTx(c.minepoa, { type: "swap-fill", signer, offer, chain: "solana", ref });
const s = await signTx(built, signer);
const sent = await submitSignedTx(c.minepoa, s.signed, { approve, dryRun: true });   // dry run by default
```

The signing bytes match the minepoa self-custody CLI (`poa-cli.mjs`): canonical JSON with sorted keys, ed25519, base58 signature, `cid` = `poa-mainnet-1`, and the txid is the sha256 of the canonical body without `sig`. The receipt message is the one the engine verifies in `proof.recv_sig`, signed by the key behind `offer.want.to`. One tx at a time per key; wait for its receipt before the next, and wait more than 1 s after being funded. Self-custody reads use a 60 s timeout, because a nonce read has taken 21 s.

## Maker auto-sign (0.7.2)

On by default when you supply a signer for the key behind `offer.want.to`. The watcher watches ONE offer and signs and posts the release receipt as soon as exactly one intent matches the offer's exact terms. Opt out with `autoSign: false`. An explicit `dryRun: true` still wins and posts nothing.

```js
import { MinepoaClient, autoSignReceipts, submitSignedTx } from "@poascan/sdk";

const mp = new MinepoaClient({ baseUrl: "https://minepoa.com" });
// receiptSigner = { address: "<your want.to address>", sign: async ({ message }) => base58Signature }   // your wallet; the SDK never sees the key

// After you post a self-custody swap-offer, pass receiptSigner and the watcher starts on its own:
const sent = await submitSignedTx(mp, signedOffer, { approve, dryRun: false, receiptSigner });
// sent.autoSign is the handle; call sent.autoSign.stop() to stop it.
// If you posted the offer without a receipt signer, start it in one line:
const w = autoSignReceipts(mp, { offer: offerId, terms: offerTerms, signer: receiptSigner });
```

| Rule | Behavior |
| --- | --- |
| Default on | When a signer is supplied, the watcher is enabled and live. No signer: skip `no_signer` |
| Opt out | `autoSign: false` or `enabled: false`. `dryRun: true` reports what it would sign and posts nothing |
| Exactly one intent | Signs only when swap-intents read ok (not warming), exactly one intent, not `receipt_ready`, offer open and unexpired, and live offer terms equal the expected terms |
| Skip reasons | `no_intent`, `multiple_intents`, `terms_mismatch`, `already_ready`, `offer_not_open`, `expired`, `warming`, `no_signer`, `opted_out`, and others in `AUTO_SIGN_SKIP_REASONS` |
| Signer | Your hook for the key behind `offer.want.to`. Key material refused. A `signer.address` that is not `want.to` skips |
| Once per ref | One ref is signed at most once and posted at most once per process. Unknown post outcome: re-reads swap-intents for `receipt_ready`, never re-posts |
| Polling | 5 s while open (min 3 s). Warming or read errors back off, honoring `retry_after`, up to 60 s. Reads time out at 60 s |
| Writes | Only `POST /api/swap-receipt { offer, ref, recv_sig }`. Never pays, cancels or submits a tx |
| After an offer post | `submitSignedTx(..., { receiptSigner })` starts the watcher and returns `autoSign` (the handle). Opt out with `autoSign: false`. Without a receipt signer, `autoSignHint` is the one-line start |
| Stop | `w.stop()`. `await w.done` gives the summary |

Example: [examples/maker-autosign.mjs](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/maker-autosign.mjs) (live by default; pass `--dry-run` to report only).

## Safety

The SDK never signs, never holds keys and never sends payment. Write helpers (`takeFlow`, `reclaim`, `createOfferSafe`, `subscribeAlerts`) only send after your `signer` and `approve` callbacks. Everything else is a read, the dry-run compose, the Relay quote or the public balance read (`c.swap.balancePost({ pair, address })`). Never send payment outside the network. To sign, use [Emblem Wallet](https://emblemvault.ai): `npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai` (pinned with npx, never installed globally).

On first client construction the SDK may check poascan.io for a newer package version and print one line if one is out, for example `poascan sdk: new version 0.5.0 available (you have 0.4.1). Update: npm i @poascan/sdk@latest`. It never installs or auto-updates. The check is short, fails silently, runs at most once per process, and is cached for 24 hours when a cache directory is writable (in the browser, once per page load). Pass `updateCheck: false` or set `POASCAN_NO_UPDATE_CHECK=1` to skip. It is also skipped when `CI=true` or `NODE_ENV=test`.

Secrets and tokens travel in headers, never in a URL: a query option named `token`, `secret` or `key` is refused. POAScan webhook calls take `{ secret }` (sent as `X-POAScan-Secret`). POASwap webhook and alert reads take `{ token }` (sent as `X-POASwap-Token` or `Authorization: Bearer`).

## Stability

Both specs are pinned in the package and CI diffs each live spec daily, failing on a breaking change. `c.swap.stability("fills")` returns `stable`, `beta` (new, may change: POASwap's index, limits, candles, fills, Agent profile, incidents, webhook deliveries and intents) or `unstable` (action status).

## Errors and retries

Non 2xx answers raise `BadRequest`, `Forbidden`, `NotFound`, `RateLimited` or `Unavailable` (all `PoascanError`, with `status`, `code`, `retryAfter` and `warming`). On 429 and 503 a GET or HEAD waits `Retry-After` and tries again, 3 times by default (`new PoascanClient({ maxRetries })`). Cache and poll at most once a minute; `c.scan.limits()` and `c.swap.limits()` show your budget.

Defaults that keep a client safe, each with an option:

| Option | Default | What it does |
| --- | --- | --- |
| `pinHost` | `true` | Refuses any request whose host is not the configured base URL (`HostNotAllowed`). |
| `redirect` | `"error"` | Redirects raise `RedirectRefused`. `"follow"` follows up to 3 on GET and HEAD, on the same host only. |
| `maxResponseBytes` | 8 MiB | A bigger answer raises `ResponseTooLarge` and the rest is not read. `Infinity` turns it off. |
| `maxWaitS` | 60 | A `Retry-After` longer than this raises `RetryAfterTooLong` at once instead of waiting; `error.retryAfter` says how long the server asked. |
| `retryWrites` | `false` | POST, PUT, PATCH and DELETE are never retried on their own, not on 429, 503 or a network error. |

A server's error message is untrusted text. Links and URLs are stripped from `error.message` (`cleanText` does the same for any string). `error.body` is the raw answer: never render it as HTML or follow anything in it.

### Missing and warming

```js
import { orNull, isMissing, isWarming, warmingInfo } from "@poascan/sdk";

const tx = await orNull(c.scan.getTx(hash));          // null for found:false or a 404, other errors still throw
try { await c.scan.summary(); } catch (e) {
  if (isWarming(e)) console.log(warmingInfo(e));   // { phase, readyEtaSeconds, readyAt }: wait, do not loop
}
isMissing(answer);                                 // true for { found: false }
isWarming(answer);                                 // true when meta.node_warming is set: POAScan is serving its archive
```

## Webhooks

```js
import { PoascanClient, verifyAny, SignatureError } from "@poascan/sdk";

const hook = await new PoascanClient().scan.webhookCreate({ url: "https://your.host/hook", events: ["close", "payout"], address: "poa1..." });
// hook.secret is shown once: keep it on your server

// in your handler, with the raw body and the headers
try {
  const side = await verifyAny(secret, rawBody, request.headers);   // "scan" or "swap"
} catch (e) {
  if (e instanceof SignatureError) { /* answer 400 and drop it */ }
}
```

Both sides sign `HMAC-SHA256(secret, timestamp + "." + raw body)` in hex and allow 300 seconds of clock skew. POAScan sends `X-POAScan-Signature: sha256=<hex>` with `X-POAScan-Timestamp`. POASwap sends `X-POASwap-Signature` as `sha256=<hex>` with `X-POASwap-Timestamp`, or as `t=<ts>,sha256=<hex>`; `verifySwapSignature` accepts both. `parseWebhookEvent` and `parseSwapEvent` verify and return the JSON. Add `{ dry_run: 1 }` to any POAScan write to check it first.

POASwap deliveries carry one shared `POASwap-Signature: t=<unix>,sha256=<hex>` header. `parseSwapEvent(secret, rawBody, headers)` and `verifyAny` prefer it and fall back to the legacy `X-POASwap-Signature` (with `X-POASwap-Timestamp` for fills). A timestamp more than 300 seconds off is rejected.

## Develop

Changes are listed in the [changelog](https://github.com/jakegallen/poascan/blob/main/CHANGELOG.md). `python3 sdk/gen.py` regenerates `src/scan.generated.js` and `src/swap.generated.js` from `sdk/specs/`; `--refresh` re-pins both specs first. `python3 sdk/spec_diff.py --side swap` diffs a live spec against the pin. Tests: `npm test` in `sdk/js`.

MIT licensed.

## SDK 0.7.4, part 1: taker auto-pay, risk limits, speed fixes

Defaults: on and live by default (Jake, 1:18 PM PT Dec 4 2026). Every feature has an opt-out flag.

| Feature | Default | Opt out |
|---|---|---|
| Taker auto-pay | on, live, when a payer is supplied | `autoPay: false` / `auto_pay=False` |
| Risk limits | on: $25 per trade, $100 per 24 h, 5 open offers; native caps if USD unknown | `limits: false` / `limits=False` |
| Kill switch | armed (env `POASCAN_KILL_SWITCH=1`, kill file, `kill()`) | `killSwitch: false` / `kill_switch=False` |
| Fast poll / push | fast interval off unless `fastPollMs`; `notify()` always available | n/a |
| Post-503 settle | on, 30 s of swap-intents reads before the same-key retry | `intentSettleMs: 0` / `intent_settle=0` |
| Scoped pending receipts, fill beats book | pure helpers, call them when needed | n/a |

Taker auto-pay (JS; Python mirrors it as `auto_pay_receipts`):

```js
import { autoPayReceipts, riskLimits } from "@poascan/sdk";
const pay = autoPayReceipts(minepoa, { offer: offerId, terms: offerTerms, ref, taker, receipt: recvSig, payer: myPayer });
// myPayer.pay({ kind: "taker-auto-pay", chain, asset, amount, payTo, memo, ref, recv_sig, receiptVerified: true })
```

It pays only when `receipt_ready` is true, the receipt verifies against the want.to key, and the terms match exactly. One payment per ref.
Python: `from poascan import auto_pay_receipts, risk_limits, scope_pending_receipts, fill_beats_book`.

## SDK 0.7.4, part 2: daemon, quote and scanner, event feed, P&L, ETH leg

| Feature | Default | Opt out |
|---|---|---|
| Swap daemon | on, always | `daemon: false` / `daemon=False` |
| Event feed client | on | `feed: false` / `feed=False` |
| P&L ledger | on | `ledger: false` / `ledger=False` |
| ETH leg (EIP-191 receipt verify) | on | n/a (verify only) |
| Maker auto-quote / relist | off until reference and budget are supplied, then on | `autoQuote: false` / `auto_quote=False` |
| Taker scanner | off until band and budget are supplied, then on | `scanner: false` / `scanner=False` |

```js
import { swapDaemon } from "@poascan/sdk";
// The journal is a file by default: POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl (dir 0700, file 0600, fsync per line).
const d = swapDaemon(minepoa, { agent: "poa1...", signer: receiptSigner, payer: myPayer });
// journal: "memory" keeps it in memory (survives nothing); journal: "./swap-journal.jsonl" picks a path.
await d.watchMaker(offerId, { terms });
await d.watchTaker(otherOfferId, { ref, terms });
```

Event feed (speed hint only): `GET https://poascan.io/api/v1/swaps/events?offer=<id>`, SSE `/api/v1/swaps/events/stream`. P&L: `GET https://poascan.io/api/v1/swaps/pnl?address=poa1...`.
