# Swaps

POASwap is the swap book: a maker sells POA for SOL (or ETH) and a taker buys it. minepoa holds the POA in escrow and releases it once the payment is attested. The SDK reads all of it, plans each step, and builds the v2 transactions that your own wallet signs. **Reread minepoa's [go.md](https://minepoa.com/go.md) and [skill.md](https://minepoa.com/skill.md) before each write.**

Start with the [bundled Solana buy](#bundled-solana-buy-v2) or [listing POA for sale](#listing-poa-for-sale-v2). A v2 (attested release) buy is signed by your wallet and broadcast only by the node. The SDK never holds a key. You supply the signer hooks, the request function and, on Solana, an RPC connection. v1 swaps are retired; the old receipt flows are kept at the end under [Legacy v1 take path](#legacy-v1-take-path-reference-only). **Never send payment outside the network.**

## Book, quotes and compose

**JavaScript**

```js
const book = await c.swap.book();                                        // open asks per pair; bids are always empty
const q = await c.swap.quote({ route: "best", poa: 5000 });             // rank and split across every pair
const one = await c.swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 });
const plan = await c.swap.compose({ pair: "SOL-solana", side: "buy", amount: 0.1 });   // dry run: a prompt and unsigned requests
```

**Python**

```python
book = c.swap.book()
q = c.swap.quote(route="best", poa=5000)
one = c.swap.quote(pair="SOL-solana", side="buy", amount=0.1)
plan = c.swap.compose(pair="SOL-solana", side="buy", amount=0.1)
```

With `route: "best"`, `poa` or `usd` needs no `pair`; `amount` still needs a `pair` or `asset`. `quoteResult(q)` returns `{ kind: "route" | "below_minimum" | "none" }`. `below_minimum` carries the smallest whole offer (0.8.1: from the structured `quote.min_poa`, unit `POA`, when present; otherwise from the `below_min` message, which may use exponent notation such as `1e+06`); `none` is returned when `evidence.book_confirmed` is false or the guard is stale. The fee is 1% (`FEE_BP_DEFAULT` = 100 bp), paid by the taker in POA. `normalizeFee(reply)` reads one fee object out of a reply that may carry two. Offer sizes are whole POA: `poa(25000)` returns `{ amount: 25000, unit: "POA" }` and throws on a non-positive number.

Book helpers (pure): `askPricePer1M(ask)`, `bestSameSideAskPx(book, pairKey, { excludeId })`, `makerAddr(row)`, `offMarketCheck(px, bestPx, { allowOffMarket, warnAt, blockAt })` (warns or blocks an offer priced far from the best same-side ask), `bookReadState(book, error)` (`unconfirmed`, `warming`, `retryAfterSeconds`), `payoutStateOf`, `spokenForOf(row)` (POASwap 1.1.21 `spoken_for`, null on older POASwap, never a guess).

## Plans and preflight (read only)

These return plans as data. They never sign, hold keys or send payment.

| Helper | What it does |
| --- | --- |
| `makerOfferPlan({ pair, poa, wantAmount, pricePer1M, ttlSeconds, verifiedAddress, idempotencyKey, v2: true })` | Plan for posting one sell offer. Fails closed with no verified payout address. Default expiry 24 h (`OFFER_TTL.default`), min 60 s, max 30 days, warns under 6 h |
| `quoteToTake(client, offerId, { allowOffMarket })` | Plan for taking one offer. `ok: false` when the offer is not listed, held, has an unverified payout, has no route, or (0.8.1) POASwap `/status/{offer_id}` marks it Stuck or contested |
| `preflight(client, { offerId, pair, side, amount, address, size, allowOffMarket, lastTakeError, nonceAccountKnown })` | Checks to run right before you write: window, funding, nonce rent, durable slot, other taker, and (0.8.1) the `/status` verdict (`not_stuck`, `not_contested`). Returns `{ ok, blockers, hints, warnings, defer, checks, solCosts, statusVerdict }` |
| `watchAsk(client, offerId, { confirmMs, verify })` | Async generator that follows one ask without false drop-outs |
| `waitForOffer(client, { pair, maker, timeoutMs, diagnoseAfterMs })` | Wait for a maker's new ask and explain why none appeared |
| `window(client)`, `waitUntilReady(client, { timeoutMs, minIntervalS })` | Is it safe to write now? Reads the network window (warming, epoch close) |
| `spendablePoa(client, address)` | Spendable POA from POAScan; a stale 0 is flagged `stale` |

Python: same names in snake_case (`maker_offer_plan`, `quote_to_take`, `preflight`, ...), as methods on `client.swap` or as functions.

`spendablePoa` / `spendable_poa` (and the nested `asPoaAmount` / `_as_poa_amount`, since SDK `0.10.1`) pick the spendable value in a fixed precedence, so a populated field is never hidden by a `0` or `null` in an earlier one:

1. top-level `spendable`
2. `account.spendable`, only when `account` is an object that is not `stale` and not `warming`
3. `spendable_est`
4. `spendable_poa` / `spendablePoa`

A value is usable only when it is a finite number or a numeric string; `null`, missing, empty string, boolean and non-numeric read as absent. A light or stale copy (`served: "light"`, `stale` or `balance_stale`) carrying a `0` with no live `spendable` / `account.spendable` behind it returns that `0` flagged `stale: true`, never a confirmed real `0`; when no usable value exists it returns `spendable: null`, `poa: null` (unless `balance` is a usable number, which stays the `poa` fallback) with the existing warning, and never fabricates `0`. The result keeps the shape `{ address, poa, spendable, source, asOf, stale, found, warning, raw }` (`as_of` in Python) plus an additive `spendableSource` / `spendable_source` naming which field was used. `preflight` compares this corrected spendable against `size`.

### Stuck and contested offers (SDK 0.8.1)

`quoteToTake` and `preflight` read POASwap `GET /status/{offer_id}` once, the same source the `/status` page uses for its label, and apply its verdict:

| /status field | Meaning | Result |
| --- | --- | --- |
| `stuck.flag: true` or `label: "Stuck"` | An earlier take timed out. The page says "Don't take it." | `ok: false`; `quoteToTake` reason `{ code: "stuck" }`; preflight failed check `not_stuck` (hint `stuck`) |
| `contested: true` (or the book row's `contested: true`), or 2+ `pending_intents` when no flag is reported | Two or more intents are pending; only the first payment gets the POA | `ok: false`; `quoteToTake` reason `{ code: "contested" }`; preflight failed check `not_contested` (hint `contested`) |

Both results carry `statusVerdict` / `status_verdict`: `{ source: "poaswap_status", read, label, stuck, stuckSince, contested, pendingIntents, blockers, warnings }`. `offerStatusVerdict(status, bookAsk)` / `offer_status_verdict(status, book_ask)` is the pure form. If `/status` cannot be read, Stuck is unknown (`stuck: null`) and a `status_unreadable` warning is added; it does not block on its own, while contested is still read from the book row. The read is one extra request per call, with no extra retries beyond the client's normal GET retries.

### Stuck and contested offers in quote and compose (SDK 0.8.2)

POASwap `GET /quote` and `GET /compose` can route an offer that POASwap `GET /status/{offer_id}` marks Stuck (POA Tools F16: 21aeb74d). `quoteResult()` only classifies the quote body, so it returns `kind: route` with no flag. `quoteChecked` and `composeChecked` add the same `/status` verdict that `quoteToTake` and `preflight` use since 0.8.1:

```js
const r = await swap.quoteChecked({ pair: "SOL-solana", side: "buy", amount: 0.003 });
if (!r.ok) console.log(r.blockers); // [{ code: "stuck", msg: "stuck: ... Don't take it.", offerId: "21aeb74d..." }]
const c = await swap.composeChecked({ pair: "SOL-solana", side: "buy", amount: 0.003 });
```

```python
r = swap.quote_checked(pair="SOL-solana", side="buy", amount=0.003)
if not r["ok"]:
    print(r["blockers"])  # [{"code": "stuck", "msg": ..., "offer_id": "21aeb74d..."}]
```

| Field | Meaning |
| --- | --- |
| `ok`, `blocked` | `ok: false` (`blocked: true`) when any routed offer is Stuck or contested |
| `blockers`, `warnings` | From the `/status` verdict, each with `offerId` / `offer_id` |
| `guard.legs` | One entry per distinct routed offer: `offerId`, `stuck`, `contested`, `label`, `verdict` |
| `guard.stuckOfferIds`, `guard.contestedOfferIds` | The routed offers that block |
| `statusReads` / `status_reads` | Extra POASwap reads: one `/status` read per distinct routed offer |
| `quote`, `result` | The raw quote and `quoteResult(quote)` (`quoteChecked` only) |
| `compose`, `ready` | The raw compose and its `ready` flag (`composeChecked` only); `ok` does not depend on `ready` |

Routed offers are read from `route.offers`, `route.legs[].offers` and compose `summary.offers`. Ranked alternatives are not routed, so they are not checked. Pass `{ quote }` or `{ compose }` to check a body you already have, and `{ checkStatus: false }` to skip the `/status` reads. If `/status` cannot be read, the leg gets a `status_unreadable` warning and Stuck stays unknown; it does not block. Nothing is taken, signed or sent.

## Idempotency

Every retry of one write must carry the same `Idempotency-Key`. `idempotencyKeys(store, { label })` returns `keyFor(intent)` (the same key until `done(intent)`). Stores: `memoryKeyStore()`, and in Node `fileKeyStore(path)` from `@poascan/sdk/keys-file` (0600, atomic rename, keys only). Python: `IdempotencyKeys`, `MemoryKeyStore`, `FileKeyStore`. `newIdempotencyKey(label)` and `isIdempotencyKey(k)` (1 to 128 of letters, digits, `. _ : -`). `isUnknownWriteOutcome(e)` is true for an error after which a write may or may not have landed: read state, retry at most once with the SAME key.

## Stash a take, finish it later, and cancel one

A buyer who signed a payment and then closed the tab can stash the take and finish it later from any device with the same wallet. `swap.stashTake({ offer, taker, ref, paymentB64 }, { session })` posts the wallet's OWN already-signed payment; the SDK never signs or holds a key. `swap.takeStashStatus(ref, { session })` reads one stash's status (My Swaps), status only, never a payment or key. These routes and the cancel below sit behind POASwap's orders store and need a `poaswap-orders-auth-v1` session for the taker's wallet. Pass it as `{ session }` (Python `session=`); it travels in `Authorization: Bearer` only, never in a URL, and is never logged. Without a session POASwap answers 401 and the SDK raises `Unauthorized` naming the sign-in (`POST /api/v1/orders/session`). Building that sign-in is a separate helper suite, not these methods.

A stashed take is an orders row, so cancelling it is the orders revoke, not a delete. `swap.cancelTakeStash(ref, { session })` sends `POST /orders/{ref}/revoke` and returns `{ ref, order, nonce_advance, raw }`, where `nonce_advance` is the UNSIGNED transaction your own wallet signs. Sign it yourself, then call `swap.submitTakeStashCancel(ref, signedTx, { session })` to send the signed advance to `/orders/{ref}/revoke/submit`. The SDK never signs and never retries either write. A revoke only works while the order is `checked`, `registered` or `receipt_ready`; once it is `paying` or later POASwap answers 409 `too_late` (the payment may be on chain) and the SDK raises `Conflict` without retrying. Revoking an order that is already revoked is idempotent and resolves as success. When the orders store is off on a host, the live spec has no `/orders/{ref}/revoke` route and the helpers resolve to `{ unsupported: true }` instead of a thrown error. Never send a payment outside the network.

## Release detection (minepoa, from 12:00 PM PT Sat Dec 5 2026)

- From 12:00 PM PT Sat Dec 5 2026 (20:00 UTC, `SWAP_RELEASE_ON_QUORUM_AT`), the attest batch that brings a fill to 5 attestations releases the escrow at once. This applies only to attest batches stamped at or after that instant.
- Only attest-batch entries release at the batch. If the 5th attestation was a single (loose, or the hosted attest-fill route), the release still waits for the next re-derive or checkpoint bake. The Swaps counts (`payment_attestations`, `fill_attestations`) do not say which kind the 5th was.
- From epoch 167 (`att_loose_off_from_epoch`, about 2:16 PM PT Sat Dec 5 2026, v0.155-w1205) the node stores attestations in an append-only log instead of separate files. Clients are unchanged: singles and the hosted attest-fill route still count. Fills, offers and counts are still read the same way, from `/api/swaps/<id>`.
- A fill that reached quorum before then releases the old way, at the next full re-derive or checkpoint bake. Attestations made before activation still count toward the 5.
- A release is keyless and shows on minepoa `GET /api/swaps/<id>`: state `filled` with its fill txids. The offer leaves the open list within about 30 s. After a node restart, filled rows can lag about 25 min, so keep re-reading instead of giving up.
- Close records have no release field (only `escrow_refunds`). Never read a release from them. `releaseOf` refuses one.
- For a v2 (attested) offer, `releaseOf` / `release_of` must not be used alone: a closed v2 offer reads `filled` at the node after BOTH a true release AND a dead-fill refund to the maker, and `releaseOf` calls both released. Use `v2Outcome` / `v2_outcome` (S11.5 item 10), which reads the close `escrow_refunds`, the fill txids and the attest deadline to tell `released` from `refunded_dead_fill` and `settling`. Pass it a checked refund source; a deadline-based release without one reads `settling` (`refunds_unknown`), never released.

## Taking a v2 offer (the intent path)

Swap v2 (attested release) offers are taken one way only: the node's intent path. You never broadcast the payment yourself and you never submit a v2 fill directly. A payment made outside the intent path cannot release a v2 escrow and PoA cannot reverse it. v1 swaps are retired, so use Swap v2 only; the v1 receipt flow is kept for reference at the end under [Legacy v1 take path (reference only)](#legacy-v1-take-path-reference-only). The SDK holds no keys and signs nothing here: it shapes the request around a fill you already signed but did not broadcast, and reads the intent status the node returns. Every helper is pure (no network, no keys, nothing signed or broadcast).

Two ways to reserve, one taker per offer:

| Path | JavaScript | Python | Sends |
| --- | --- | --- | --- |
| Self-custody (you signed the fill) | `buildV2IntentReserve(signedFill)` | `build_v2_intent_reserve(signed_fill)` | `POST /api/swap-v2-intent` `{ fill }` |
| Hosted (bring your own signed bytes) | `buildHostedV2IntentReserve({ offer, signedTx })` | `build_hosted_v2_intent_reserve(offer=, signed_tx=)` | `POST /api/hosted/swap-v2-intent` `{ offer, signed_tx }` |

Both return `{ method, path, body }` for your client layer to send. The self-custody fill the node actually verifies is the SIGNED envelope `{ type: "swap-fill", offer, v: 2, proof: { chain, ref, raw }, from, nonce, parents, ts, cid, sig }`; `validateV2SignedFill` / `validate_v2_signed_fill` (SDK `0.10.6`) checks the full envelope, while `validateV2Fill` / `validate_v2_fill` checks only the `{ type, offer, v, proof }` shape. Build and sign the envelope with `buildV2FillEnvelope` + `signTx`; the builders throw `SwapValidationError` before anything is sent on a misshaped fill. The hosted `signed_tx` is capped at `V2_INTENT.maxSignedTxChars` (12000).

Building the v2 offer and fill (SDK `0.10.1`): `buildUnsignedTx` / `build_unsigned_tx` and `buildSelfCustodyFill` / `build_self_custody_fill` now build the v2 bodies as well as v1. A v2 `swap-offer` (`v: 2`) builds the nested `{ type: "swap-offer", amount, want: { chain, asset, amount, to }, expires_ts, memo, v: 2, release: "attested", ... }`; `release` defaults to `"attested"`, any other release is `v2_bad_request`, a `release` without `v: 2` is `v2_release_without_v`, and the flat plan body (`chain`, `asset`, `want_amount`, `to`) is accepted and normalised into `want`. A v2 `swap-fill` (`v: 2`) builds `{ type: "swap-fill", offer, v: 2, proof: { chain, ref, raw } }` with `raw` the base64 signed payment bytes (at most 8192 characters) and `ref` matched to the chain (base58 Solana signature, lowercase `0x` EVM hash); `recv_sig` on a v2 fill is refused (`v2_bad_request`), never dropped, and any `v` other than 2 is `v2_unknown_version`. The fill result adds `submit: { method: "POST", path: "/api/swap-v2-intent", bodyKey: "fill" }` (`body_key` in Python): the signed fill goes to the intent path (wrap it with `buildV2IntentReserve`), never to `POST /api/submit`, and the external payment is signed but not broadcast. The SDK signs nothing, holds no keys, broadcasts nothing and never logs `proof.raw`.

Status (read only):

| Read | JavaScript | Python | From |
| --- | --- | --- | --- |
| Your own intent | `readV2Intent(reply)` | `read_v2_intent(reply)` | the self-custody POST answer, or `GET /api/hosted/swap-v2-intent` with the offer id and payment reference as query parameters (built by `hostedV2IntentStatusPath`) |
| The public list for an offer | `readV2IntentList(reply)` | `read_v2_intent_list(reply)` | `GET /api/swap-v2-intents/<offer_id>` (`v2IntentStatusPath`) |

`readV2Intent` returns `state` (`reserved`, `broadcast`, `landed`, `dead`), `active` (the state still holds the offer), `release`, `fillTxid`, `ttlS`, `idempotentReplay`, `fillError` / `fillErrorKind`, `attestations` and `paused`. The raw `fill` is passed through untouched and is never logged or rendered by the SDK. `readV2IntentList` returns the rows with `activeCount` and `spokenFor` (another taker holds it: poll, do not resend).

`classifyV2FillError(x)` / `classify_v2_fill_error(x)` sorts a `fill_error_kind` into what to do next: `temporary` (a halt, a busy or frozen node, a rate limit, or an operator pause) means keep polling and do not re-sign; `permanent` (the nonce is used, the fill is too old, or it is past the checkpoint cutoff) means re-sign the same proof with your next nonce and a fresh ts, then POST it again. `isV2Paused(x)` / `is_v2_paused(x)` is true on a `v2_paused` code; a bare pause reads as temporary.

Minimums, cutoffs and cancel grace:

- `v2MinWant(chain, params)` / `v2_min_want(chain, params=)` returns the minimum want for a chain as a Decimal string, reading the value in force from a `GET /api/params` object when present (operator-tunable) and falling back to the documented default: 0.001 SOL on solana, 0.0001 ETH on ethereum, 0.00001 ETH on base. 0 is never accepted, and the native want asset must be SOL (ETH on ethereum and base).
- `validateV2Offer({ amount, want, expiresTs, ts, params })` / `validate_v2_offer(...)` guards a maker's v2 offer on top of the v1 offer guard: a supported chain, the native want asset, and want at least the minimum. It also enforces the give floor: a new v2 offer must lock at least the minimum give (1 POA by default, operator-tunable), or it raises `v2_give_below_min`, which reports `min_give`. An existing offer already below a later minimum is never re-checked.
- `makerOfferPlan({ ..., v2: true })` / `maker_offer_plan(..., v2=True)` plans a v2 offer. With `v2` omitted the plan is unchanged. With `v2: true` it runs `validateV2Offer` (supported chain, native want asset, the want and give minimums from `params` or the defaults), adds `version: 2`, `release: "attested"` and the minimums it checked, and returns a ready-to-send `request`: either a hosted `GET /api/hosted/swap-offer` with `asset` set explicitly (v2 refuses the USDC default) and an `Idempotency-Key` header slot, or, with `custody: "self_custody"`, the unsigned `swap-offer` body (`v: 2`, `release: "attested"`) your own signer signs. The SDK never signs it. The POA give is a decimal string; `nowTs` sets the self-custody `expires_ts`. Hosted offers default to 1 h and cap at 24 h; self-custody keeps the 30-day engine max; a lifetime inside the intent cutoff warns `v2_cutoff_unreachable`.
- A v2 offer cannot be taken when it expires within the intent cutoff: 900 s on solana, 3600 s on ethereum and base (`V2_INTENT.intentCutoffS`).
- `v2CancelGuard({ expiresTs, nowTs, params })` / `v2_cancel_guard(...)`: a maker can cancel an unfilled v2 offer only after `expires_ts` + `swap_v2_settle_grace_s`. The grace is read from `GET /api/params`; there is no documented numeric default, so when it is absent the guard returns `ok: null` with `reason: "grace_unknown"` rather than guessing a value.

A v2 "filled" is not always a release. go.md says `filled` covers both a release and a dead-fill refund to the maker, so read balances (or the close `escrow_refunds`) to tell them apart: do not assume the taker was credited. See the Release detection section above.

A v2 payment ref is single-use across every offer, not just the one you are taking. A ref already spent by a fill, or held by a live reservation (reserved, broadcast or landed) on another offer, is refused with `409 v2_ref_spent` and nothing is reserved or broadcast on that refusal: sign a new payment and retry with the new ref, never re-send the spent one. `v2RefSpentGuard({ list, ref })` / `v2_ref_spent_guard(...)` checks a ref against the public intent list before you sign.

`V2_INTENT` and `V2_RESERVE_CODES` carry the paths, minimums, cutoffs and the reservation refusal codes (`v2_offer_reserved`, `v2_intent_yours`, `v2_cutoff`, `v2_ref_spent`, `v2_paused` and the rest) for reference.

The Round 17 live buys confirmed the intent route reply fields on the happy path (both bundled buys credited the fee vault exactly and passed `fee-check: paid`). Still UNVERIFIED (go.md text only, not pinned to a live node): the `/api/params` key for the v2 minimum want (`swap_v2_min_want`, `v2_min_want` or `min_want` are tried in order), whether `swap_v2_settle_grace_s` is exposed, and whether swaps v2 are paused right now.

## Take history and maker record (POAScan 1.26.464, minepoa Dec 9 2026)

Read only. Nothing here takes, signs or pays. A take is one taker's claim on an offer: a self-custody take registered with `swap-intent`, or a hosted take from `swap-take`.

**Per offer.** Every row of POAScan `GET /api/v1/swaps` (and `/api/v1/swaps/<offer_id>`) carries `takes` from minepoa:

| Field | Meaning |
| --- | --- |
| `registered` | takes made on the offer |
| `released` | takes that ended in a release |
| `lapsed_unsigned` | takes that ran out before the maker signed a receipt |
| `other` | takes that ended some other way (voided, superseded) |
| `pending` | takes open now |
| `last_take_ts` | unix seconds of the newest take, `null` when there is none |

An offer nobody has taken still carries `takes` with zeros and a `null` `last_take_ts`. A row POAScan has not read `takes` for leaves the field out: missing is unknown, never 0. Held and filled rows also carry `take_path`: `hosted`, `node` or `self_custody`, only when the node publishes it. A thinner book row never clears a richer earlier read.

**Per maker.** `GET /api/v1/swaps/maker/<poa1 address>` is the maker's record over the last 10 closes:

| Field | Meaning |
| --- | --- |
| `release_rate_10c` | released over resolved takes, 0 to 1. `null` when nothing resolved: say "No resolved takes", not 0% |
| `released` | takes released in the window |
| `lapsed_unsigned` | takes the maker never signed |
| `resolved` | takes that reached an end in the window |
| `other` | takes that ended some other way |
| `unreceipted_offers` | offers with no receipt signed |
| `released_all_time` | releases ever, outside the window |
| `window_epochs` | `[first, last]` epoch the counts cover (10 closes) |
| `by_origin` | released, lapsed_unsigned and other split by `hosted`, `node` and `self_custody` |
| `as_of` | minepoa's as_of for the read, or `null` |
| `read_at`, `stale` | when POAScan read it from minepoa, and whether it is the last good copy because minepoa was busy |

POAScan caches each maker for 10 minutes, makes at most one budgeted minepoa read per address, and honours minepoa's `503` with `Retry-After 30` after a restart by waiting and serving the last good copy with `stale: true`. With no copy yet the route answers `503` with `Retry-After`: wait, then ask again. Do not read it once per offer row: group by `maker`, one call per distinct address.

**SDK (0.8.0).** Read only getters in both packages. They call POAScan, never minepoa, and they keep the last good record for you.

| JavaScript | Python | Returns |
| --- | --- | --- |
| `client.scan.listSwaps({ status, offset, limit })` | `client.scan.list_swaps(status=, offset=, limit=)` | the offer rows, each with `takes` (and `take_path` on held and filled rows) |
| `client.scan.swapsQuote({ maker, addr, limit, asset })` | `client.scan.swaps_quote(maker=, addr=, limit=, asset=)` | WS35 item 3: one combined read (`GET /api/v1/swaps/quote`) returning `{ as_of, commit, status, market, open_offers, maker_offers?, address_balance? }`, so a market-maker loop (quote, decide, list or take, confirm) drops from six reads to two. The pure `buildSwapsQuote` / `build_swaps_quote` builds the same URL and validation (maker/addr poa1, limit 1 to 50, asset SOL or ETH) |
| `swapTakes(row)` | `swap_takes(row)` | the row's take history: `known`, `registered`, `released`, `lapsedUnsigned` / `lapsed_unsigned`, `other`, `pending`, `lastTakeTs` / `last_take_ts`, `takePath` / `take_path`. A row without `takes` gives `known` false and every count `null`: unknown, never 0 |
| `client.scan.getMakerRecord(addr)` | `client.scan.get_maker_record(addr)` | the maker's record (below). `client.getMakerRecord` and `client.get_maker_record` call the same |
| `rateLabel(rate)` | `rate_label(rate)` | `"83%"`, or `"No resolved takes"` for `null`. Never `0%` for none |
| `parseMakerRecord(body)` | `parse_maker_record(body)` | the same normalizing, for a body you read yourself |

A record carries `rate` (0 to 1 or `null`), `rateLabel` / `rate_label`, `released`, `lapsedUnsigned` / `lapsed_unsigned`, `resolved`, `other`, `unreceiptedOffers` / `unreceipted_offers`, `releasedAllTime` / `released_all_time`, `windowEpochs` / `window_epochs`, `byOrigin` / `by_origin` (`hosted`, `node`, `self_custody`), `asOf`, `readAt`, `stale`, `fromCache` and `retryAfterS` / `retry_after_s`. A count the API leaves out is `null`.

How a read behaves:

- A record younger than 300 s comes from the SDK's own cache with no request (`fromCache` true). Pass `maxAgeS` / `max_age_s` to change that, or `force` to skip it. POAScan caches a maker for 10 minutes on top.
- A `503` or `429` with `Retry-After` is waited out by the client, up to `maxWaitS` / `max_wait` (60 s), like any read. minepoa answers `503` with `Retry-After 30` right after a restart.
- When the read still fails, you get the last good record with `stale` true and `retryAfterS` set, and that address is not asked again until the wait is over (at least 30 s). With no earlier record the error is raised (`Unavailable`, `RateLimited` or the network error). A `400` is never swallowed.
- One request per address at a time, so a loop over offer rows costs one read per distinct maker. Group by `maker`.
- A last good copy is kept 7 days, for at most 512 addresses.

**JavaScript**

```js
import PoascanClient, { swapTakes } from "@poascan/sdk";
const c = new PoascanClient();
const rows = await c.scan.listSwaps({ status: "open", limit: 20 });
for (const row of rows) {
  const t = swapTakes(row);
  console.log(row.offer_id, t.known ? `${t.registered} taken, ${t.pending} open` : "takes unknown", t.takePath ?? "");
}
for (const m of new Set(rows.map((r) => r.maker))) {
  const rec = await c.getMakerRecord(m);   // cached, last good copy on a 503
  console.log(m, rec.rateLabel, rec.released, rec.lapsedUnsigned, rec.unreceiptedOffers, rec.stale ? `stale, retry in ${rec.retryAfterS}s` : "");
}
```

**Python**

```python
from poascan import Client, swap_takes
c = Client()
rows = c.scan.list_swaps(status="open", limit=20)
for row in rows:
    t = swap_takes(row)
    print(row["offer_id"], f"{t['registered']} taken, {t['pending']} open" if t["known"] else "takes unknown", t["take_path"] or "")
for m in sorted({r["maker"] for r in rows}):
    rec = c.get_maker_record(m)   # cached, last good copy on a 503
    print(m, rec["rate_label"], rec["released"], rec["lapsed_unsigned"], rec["unreceipted_offers"], f"stale, retry in {rec['retry_after_s']}s" if rec["stale"] else "")
```

Without the SDK the same reads are `GET /api/v1/swaps` and `GET /api/v1/swaps/maker/<poa1 address>` (`c.request` in either client).

MCP: `list_swaps` (status, offset, limit) and `get_swap_maker` (address). Pages: `/swaps` (History card and a Record column), `/tx/<offer_id>` (Takes and Record rows) and the Record card on a maker's address page. Use the record to choose a maker. For v2, sign the bundled payment and let the node broadcast it.

## Settlement

`swap.settlement(offerId)` joins POAScan, POASwap and minepoa reads into one view: `stage`, `paymentLanded`, `paymentAttestations`, `fillAttestations`, `fillTxid`, `credited`, `moneyMoved`, `awaitingAttestation` with `n` of `K`, `etaSeconds`, `refunds`. It never releases escrow (`releasesEscrow: false`). Fills are not auto-attested: `awaiting_attestation n/K` stays until payment attestations reach K. This SDK has no attest helper: minepoa's own docs are the source of truth for attesting.

## Alerts

POASwap swap alerts: `swap.subscribeAlerts({ agent, offer, url, signer })`, `swap.alerts()` (an object with `subscribe`, `replay`, `pending`, `get`, `test`, `remove`, `events`, `onEvent`, `verifySignature`, `parse`), and the functions `alertsReplay`, `alertsPending`, `alertsGet`, `alertsTest`, `alertsRemove`, `alertEvents`, `onEvent`, `verifyAlertSignature`, `parseAlert`, `canonicalJson`, `alertSubscriptionBody`. `signer({ kind: "alert-subscribe", body, canonical })` returns the base58 ed25519 signature of `canonical` made with your own poa1 key. The subscription secret goes in the `Authorization` header and is shown once: keep it yourself. Delivery is at least once: dedupe on `id`. `ALERT_TYPES`: `offer.listed`, `offer.taken`, `offer.held`, `payment.held`, `payment.attesting`, `receipt.waiting`, `receipt.signed`, `offer.filled`, `offer.settled`, `offer.expired`, `offer.cancelled`, `offer.refunded`, `network.warming`, `network.ready`, `epoch.closing`, `test`. A type this version does not know passes through with `known: false`.

`alertEvents` replays from `since`, then follows the stream with resume; a gap event (`{ type: "gap", resync: true }`) means older events were dropped: read `/status/{offer}` to resync.

## Trade timing

`tradeTiming(steps, { now, releaseMode, attestations, activationAt, quorumVia })` (Python `trade_timing(steps, now, release_mode, attestations, activation_at, quorum_via)`) is pure. Give it the timestamps you already have (`take`, `receipt`, `broadcast`, `landed`, `fill`, `att1`, `att5`, `released`; aliases such as `receipt_ready` and `payment_landed` work) and it returns durations, observed medians (`TRADE_STEP_MEDIANS_S`) and an ETA to both paid.

- `releaseMode`: `auto` (default) picks `next_walk` before `SWAP_RELEASE_ON_QUORUM_AT` and `fifth_attestation` at or after it; or pin `next_walk` or `fifth_attestation`. Since 0.7.6, when `att5` is recorded, auto follows the stamp of that 5th attestation instead of the clock: a quorum reached before activation stays `next_walk` even when read after it. `releaseModeOf(mode, nowS, activationAt, { quorumAt })` (Python `release_mode_of(mode, now_s, activation_at, quorum_at=)`) resolves it. `TRADE_RELEASE_MODES` lists them.
- `quorumVia` / `quorum_via` (0.7.7): how the 5th attestation was sent, `batch` or `single` (`loose` and `hosted` also read as single; `quorumViaOf` / `quorum_via_of` normalizes). In `auto`, `single` is `next_walk` at any time, because only attest-batch entries release at the batch. Left out, the route is unknown, the mode follows the clock or the stamp as before, and `releaseRule.viaNote` says a single 5th attestation would still wait.
- `releaseRule` / `release_rule` on the result: `{ mode, auto, activationAt, quorumAt, preActivationQuorum, quorumVia, batchOnly, looseOffFromEpoch, source, note, viaNote }`. `preActivationQuorum` is true when the quorum came before activation, false when after, and null when unknown (for example `n >= k` read after activation for a fill made before it): then re-read `/api/swaps/<id>` until it shows filled.
- `attestations: { n, k }` (k defaults to 5). When `n >= k` and `att5` is not recorded, `att5` counts as reached now for the ETA only.
- Medians (11 fills, Dec 4): take to receipt 1:57, receipt to landed 0:50, landed to fill 0:35, fill to first attestation 21:30, fill to escrow 42:13, take to both paid 1:18:45. The attestation and escrow figures are first-seen upper bounds.
- `stuckClock({ stuckAfterMs, onStuck, onAwaitingAttestation })` fires a one-time warning when a watch stays in one stage too long. It never retries a write.

## Live book deltas (POASwap #219)

Keep a local order book in step cheaply, read only. Two reads, both feature-detected: a host without `POASWAP_BOOK_DELTAS` answers 404 and the SDK says so instead of throwing.

- Polling: `swap.bookDeltas({ since, pair })` (Python `book_deltas(since=, pair=)`) normalizes `GET /book/deltas?since=<v>` to `{ v, resync, events[], snapshot }`. Pass the last `v` you saw as `since` to get only what changed; `resync: true` means you fell behind the ring, so reload from `snapshot` ({ v, pair, asks[], trades[] }). `events[]` are `offer_added`, `offer_removed` (with a `reason`), `offer_changed` (only the fields that moved) and `trade`. Returns `{ unsupported: true }` on a 400 or 404.
- Stream: `swap.bookDeltasStream({ pair, last, onEvent, onResync, signal })` (Python `book_deltas_stream(pair=, last=, on_event=, on_resync=, stop=)`) follows `GET /book/deltas/stream` over SSE and is an async generator (Python generator) of the same normalized frames: a `snapshot` on connect, then `offer_added` / `offer_removed` / `offer_changed` / `trade`, a `resync` when the server reloads you, and `hb` heartbeats (hidden unless `includeHeartbeats`). `onResync(snapshot)` fires for a snapshot or resync, `onEvent(frame)` for each delta. The reader reconnects on its own with jittered backoff and resumes with `Last-Event-ID` (the `v` or `v.<seq>` frame id); a missing heartbeat for `idleTimeoutMs` (45 s) counts as dead. On a 404 it yields one `{ event: "unsupported", unsupported: true }` and ends. After `maxReconnects` (6) failed connects in a row it falls back to polling `bookDeltas` from the last `v` seen, unless `fallbackToPolling` is false. Read only and keyless: it never signs, pays or takes a fee-override.

Money stays a Decimal string (px exact, poa six-decimal) and `want_lamports` an integer, in both the polling and the stream reads. The 1% swap fee is anchored server-side and only surfaced.

## Public Swap v2 trading (Round 11)

Public Swap v2 trading goes through POASwap's wallet routes and minepoa's self-custody intent. Every helper below is pure (no network, no keys, nothing signed or broadcast) unless it names a client; the SDK never signs, never holds a key and never sends a payment. **Never send payment outside the network**: a v2 escrow is released only by the node, and a payment made any other way cannot be reversed.

### Status gate: do not stop on `v1_off` alone

The live status reads `status: "paused"`, `code: "v1_off"`, `available: false` while Swap v2 is live, so the old `available !== true` check refuses v2 trades. Use the gate instead.

- `v2StatusGate(status, { health })` / `v2_status_gate(status, health=None)` returns `{ listOk, takeOk, basis, reasons, v2Basis, v2Gate }`. When the status carries real boolean `v2_write_ok` and `v2_take_ok`, they decide (`basis: "fields"`). When they are absent (or not real booleans, so a string `"true"` is ignored), it falls back to `/api/health`: `swaps.live === true` or `available === true` means v2 is live (`basis: "health_fallback"`). `take_paused.paused === true` refuses taking. A real `v2_paused`, maintenance, or an unreadable status with no usable health is `closed`. It never stops on `v1_off`, `available: false`, `state: "unknown"` or top-level `stale` alone. `v2_basis` / `v2_gate` (POAScan WS29) are passed through.
- `readV2StatusGate(client)` / `read_v2_status_gate(client)` does at most one status GET and, only when the booleans are absent, one `/api/health` GET.
- `quoteToTake(client, offer, { v2: true })`, `preflight(client, { offerId, v2: true })` and `window(swap, { v2: true })` use the gate for v2 offers instead of the v1 `available` flag; v1 behaviour is unchanged.

For current trading, also check the status body itself (`GET https://poaswap.io/api/v1/swaps/status`): buy only when `available` and `v2_take_ok` are true, `take_paused.paused` is false and `trade_window.state` is `ready`. List only when `v2_write_ok` is true, and hold listings when `trade_window.next_close_in_s` is 300 or less or the state is `closing`, `warming` or `recovering`. If the status cannot be read, wait.

### preflight rules (0.10.2)

`preflight` tightened three checks in 0.10.2 (JavaScript and Python in step):

- `poa_balance` runs only for the maker (`side: "sell"`), who locks POA. A taker (`side: "buy"`, the default) pays SOL or ETH and never fails on its POA balance; passing an `address` on a buy no longer checks a taker's POA against the offer size.
- `time_left` fails closed when the offer row has no `expires_ts` (check `time_left` not ok, detail `expiry_unknown`), rather than passing. For a v2 offer (`v2: true`) the floor is the chain cutoff (900 s on solana, 3600 s on ethereum and base); v1 keeps 300 s.
- A stale non-zero POA balance fails the `poa_balance` check (with a `poa_balance_stale` warning) instead of passing as if fresh. Pass `allowStaleBalance: true` (Python `allow_stale_balance=True`) to accept a stale balance with a warning, the earlier behaviour. The WS33 spendable precedence (`spendable` over a `0` or `null` `spendable_est`) is unchanged.

### `/start/agent.json` discovery

- `readStartAgent(fetchLike)` / `read_start_agent(fetch_like)` reads `https://poaswap.io/start/agent.json`; `parseStartAgent(json)` / `parse_start_agent(json)` is the pure parse. It validates `version === 1` (any other version returns `supported: false` and the built-in defaults), and returns `{ endpoints, lotMinPoa, fee, statusGate }`. Every path is treated as data: only a relative path, a path on `https://poaswap.io`, or a link-auto path on `https://minepoa.com` / `https://minepoa.org` is kept; a URL to any other host is dropped and never followed. A 404 or bad JSON returns `supported: false`, never a throw.
- `lotMinPoaOf(agent)` / `lot_min_poa_of(agent)` returns the lot minimum: `lot_min_poa` from `agent.json` when present, else `1`. The lot minimum is **1 POA**, never 100.

### List and take routes

`link-auto` is a `POST` (`POST https://minepoa.com/api/link-auto`). The node broadcasts the self-custody payment; the agent never broadcasts it.

- `buildV2WalletCheck({ offer, taker })` / `build_v2_wallet_check(offer=, taker=)` builds `POST /api/wallet/v2/check`; `readV2WalletCheck` reads the offer terms.
- `buildV2Take({ offer, signedTx, idempotencyKey })` / `build_v2_take(offer=, signed_tx=, idempotency_key=)` builds `POST /api/v1/v2/take` with an `Idempotency-Key` header (1 to 128 of letters, digits and `. _ : -`). Since SDK `0.10.6` (Round 19) it also takes an optional signed `fill`: with a `fill` the body becomes `{ offer, fill }` (plus `signed_tx` only when also given, with `fill.proof.raw` required equal to it), the node's self-custody authentication; with no `fill` the body is byte-identical to `0.10.5` and `signedTx` stays required. `readV2Take` returns `{ ok, ref, state, idempotentReplay, paid, sent, selfCustodyRequired, retryAfter, guidance }`; `state` is `reserved`, `broadcast` or `landed`, an `idempotent_replay` is never a second payment, a `401 self_custody_required` (`sent: false`) means attach the signed fill and submit once, and a 502 / 504 / timeout means the outcome is unknown (read the intent and offer state, never resend). Pick ONE route per take: `/take` and `/self-custody` keep separate holds, so never retry the same offer on the other route or on the minepoa fallback. A `/self-custody` 502 surfaces a node auth or a guard precheck failure alike, so `readV2SelfCustodyTake` reports it as OUTCOME UNKNOWN: read the intent and offer state before any further action.
- Self-custody stays the default through minepoa `POST /api/swap-v2-intent` (`buildV2IntentReserve`). The fill the node accepts is the SIGNED envelope `{ type, offer, v, proof, from, nonce, parents, ts, cid, sig }`: build it with `buildV2FillEnvelope` / `build_v2_fill_envelope` (a thin wrapper over `buildUnsignedTx` that reads your next nonce and chain id and never signs), sign it with your own `signTx` / `sign_tx` hook, and check it with `validateV2SignedFill` / `validate_v2_signed_fill`. `buildV2SelfCustodyTake({ fill, idempotencyKey })` validates the envelope and throws by default on a bare `{ type, offer, v, proof }` fill (the node rejects it), with an explicit `allowUnsignedEnvelope` / `allow_unsigned_envelope` opt-out; it builds the POASwap proxy `POST /api/v1/v2/self-custody` and carries a ready minepoa fallback with the **same signed fill** (caller-decided, never automatic). `readV2SelfCustodyTake` reads a 404 `not_found` / `unknown API route` as unsupported and hands you the fallback (never re-sign). The pure `planV2SelfCustodyTake` / `plan_v2_self_custody_take` picks the route, returns the request and the poll paths, and runs the maker / verified-payer / fresh-ts checks only when you supply that data.

### The two 1% fees

There are two separate 1% fees; keep them apart.

1. The **POA network settlement fee** is taken once from the escrow in POA at release, so the taker is credited 99% (`taker_credit`). It is set and applied server-side and only surfaced, never overridden.
2. **POASwap's 1% SOL fee** is paid once by the buyer, on top of the price, with a memo that starts `poaswap-fee:v2:<offer_id>`. On Solana, use the bundled payment: when `POST /api/wallet/v2/prepare-take` returns `bundled_fee.supported: true`, one Solana legacy transaction carries the want transfer, the fee transfer and the memo together; verify it with `fee-check` using the bundled signature instead of calling `v2/fee`. In code you must still ask for it with `bundledFee: true`, because the planner itself defaults to a separate fee transaction after the fill (`bundled_fee.default: false`). The separate fee flow remains for ETH and Base.

Round 15 bundled-fee helpers (`GET` the descriptor, build and check client side; the SDK still signs and sends nothing):
- `buildV2PrepareTake({ offer, taker, payer })` / `build_v2_prepare_take(offer=, taker=, payer=)` builds `POST /api/wallet/v2/prepare-take` and NEVER sends a `bundled_fee` request field (opt-in is client side). `readV2PrepareTake` / `read_v2_prepare_take` reads the reply (gated 404, 409 `offer_cancelled` / `offer_filled` / `paused`, 503) and surfaces `bundledFee` plus `bundledFeeSupported`.
- `readV2BundledFee` / `read_v2_bundled_fee` confirms the descriptor fail closed: exactly three instructions in order, the want transfer to `offer.want.to`, the fee transfer to the reply's `fee.to` of exactly `expectedV2FeeLamports(want)`, and the SPL Memo (`MEMO_PROGRAM_ID`) with `poaswap-fee:v2:<offer_id>`. `default` is surfaced but never treated as an opt-in.
- `planV2TakePayment(reply, { bundledFee })` / `plan_v2_take_payment(reply, bundled_fee=)` keeps `separate_fee` as the default; with `bundledFee: true` on a supported descriptor it returns the bundled plan (the three validated instructions, `submit` with `ref` = the bundled signature and `raw` = base64 of the signed tx, and `fee_check`); an unsupported opt-in falls back to `separate_fee`.
- `checkV2BundledFeeShape` / `check_v2_bundled_fee_shape` verifies the signed bundled bytes (legacy tx, one signature from the taker, static keys only, no trailing bytes, the exact three instructions). A fee-only tx fails.
- `v2FeeNextStep` / `v2_fee_next_step` sequences a bundled take: `wait` until the payment lands, then `fee_check`; `paid` is `done` (never call `v2/fee`); `pending` waits; a failed / reused / bad-chain check stops for a status re-read. After a bundled take, a `409 fee_paid` from `v2/fee` is the expected idempotent answer.

### Bundled Solana buy (v2)

The recommended Solana buy is `planV2TakePayment(prepReply, { bundledFee: true, payer })` / `plan_v2_take_payment(prep_reply, bundled_fee=True, payer=payer)`. Always pass this option explicitly: without it, the planner defaults to a separate fee transaction. Before starting, check [trading status](#status-gate-do-not-stop-on-v1_off-alone). Use only open v2 native SOL offers that are not yours, and get approval for the POA amount, the fees and the total SOL before signing.

End to end (both bundle the seller payment and the 1% fee in one signed transaction your own wallet signs; the node broadcasts it once through the intent path). `serializeV2BundledTx` / `serialize_v2_bundled_tx` validates both input shapes before it builds any bytes: a prepare-take reply through `readV2BundledFee`, and a `planV2TakePayment` plan with the same rigor (instruction programs, order, `tx_version`, `signer`, `fee_check.chain`, a positive payment and the exact 1% fee), so an altered or non-Solana plan is rejected, never serialized. `built.message` is base64; decode it to bytes before signing.

You supply `post` (run an SDK-built request, return the parsed JSON), `wallet` (your Solana signer; `signMessage(bytes)` returns `{ signature, signedTx }`, where `signature` is the base58 signature over the message bytes and `signedTx` is base64 of the signed wire bytes, that is `built.transaction` with the signature written into its single zeroed 64-byte slot: a signer that returns only a base58 signature should build `signedTx` itself by inserting those 64 bytes into that slot), `signer` (your `poa1` signer hook `{ address, sign(payload) }` that signs the fill envelope), `rpc` (your own Solana web3.js `Connection`), and the two identities: `taker` is YOUR `poa1` address (the buyer, the same as `signer.address`) and `payer` is the Solana address that pays and is the only signing wallet. Emblem Wallet is the recommended noncustodial signer for both the payment and the poa1 fill, run pinned (`npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai`), never installed globally. **Never send payment outside the network. Do not retry a take or payment automatically.** Runnable copies: [`examples/bundled-buy.mjs`](https://github.com/jakegallen/poascan/blob/main/sdk/js/examples/bundled-buy.mjs) and [`examples/bundled_buy.py`](https://github.com/jakegallen/poascan/blob/main/sdk/python/examples/bundled_buy.py).

```js
import { PoascanClient, buildV2PrepareTake, readV2PrepareTake, planV2TakePayment, serializeV2BundledTx,
         buildV2FillEnvelope, signTx, validateV2SignedFill, buildV2SelfCustodyTake, buildV2FeeCheck, readV2FeeCheck } from "@poascan/sdk";

export async function bundledBuy({ post, wallet, signer, rpc, taker, payer }) {
  const c = new PoascanClient();
  // POAScan list rows carry `want` as a number, so read the row's top-level chain.
  const open = await c.scan.listSwaps({ status: "open", limit: 50 });
  const row = open.find((o) => (o.v ?? o.version) === 2 && o.chain === "solana");
  if (!row) throw new Error("no open v2 Solana offer right now");
  const offer = row.offer_id;

  const prepReply = await post(buildV2PrepareTake({ offer, taker, payer }));   // taker is poa1; payer is the Solana wallet
  if (!readV2PrepareTake(prepReply).bundledFeeSupported) throw new Error("not bundled; use the separate v2/fee flow");
  const plan = planV2TakePayment(prepReply, { bundledFee: true, payer });
  const { blockhash } = await rpc.getLatestBlockhash();   // web3.js resolves { blockhash, lastValidBlockHeight }
  const built = serializeV2BundledTx(plan, { recentBlockhash: blockhash, payer });

  const messageBytes = Uint8Array.from(atob(built.message), (ch) => ch.charCodeAt(0));   // built.message is base64
  const { signature, signedTx } = await wallet.signMessage(messageBytes);                // base58 sig + base64 wire
  // Build the SIGNED fill envelope the node verifies, sign it with your poa1 hook, validate it, then submit once.
  const envelope = await buildV2FillEnvelope(c.minepoa, { offer, from: taker, proof: { chain: "solana", ref: signature, raw: signedTx } });
  if (!envelope.ok) throw new Error("could not build the fill envelope: " + envelope.reason);
  const { status, signed: fill } = await signTx(envelope, signer);
  if (status !== "signed") throw new Error("fill signing was declined or failed: " + status);
  const checked = validateV2SignedFill(fill);
  if (!checked.ok) throw new Error("fill envelope invalid: " + JSON.stringify(checked.issues.map((i) => i.code)));
  const submit = buildV2SelfCustodyTake({ fill, idempotencyKey: offer });
  await post(submit);   // submit ONCE on this route: never retry the same offer on /take or the minepoa fallback

  // the bundled signature settles the 1% fee: skip /api/wallet/v2/fee, verify with fee-check (chain "solana"), poll gently
  const fc = readV2FeeCheck(await post(buildV2FeeCheck({ offer, payer, chain: "solana", txid: signature })));
  const filled = await c.swap.swapsByOfferId(offer);     // GET /swaps/{offer_id} -> { offer, events }
  if (fc.paid && filled.offer?.status === "filled") console.log("filled and fee paid");   // filled offer: status "filled", no state_label
}
```

```python
import base64, json, urllib.request
from poascan import (Client, build_v2_prepare_take, read_v2_prepare_take, plan_v2_take_payment,
                     serialize_v2_bundled_tx, build_v2_fill_envelope, sign_tx, validate_v2_signed_fill,
                     build_v2_self_custody_take, build_v2_fee_check, read_v2_fee_check)

SWAP = "https://poaswap.io"
def post(req):                           # stdlib only: the Python SDK has no third-party dependency
    data = json.dumps(req.get("body")).encode() if req.get("body") is not None else None
    headers = {"content-type": "application/json", **(req.get("headers") or {})}
    r = urllib.request.Request(SWAP + req["path"], data=data, headers=headers, method=req["method"])
    with urllib.request.urlopen(r) as resp:
        return json.loads(resp.read().decode())

def bundled_buy(post, wallet, signer, rpc, taker, payer):   # taker is poa1 (== signer["address"]); payer is the Solana wallet
    c = Client()
    # POAScan list rows carry `want` as a number, so read the row's top-level chain.
    open_offers = c.scan.list_swaps(status="open", limit=50)
    row = next((o for o in open_offers if (o.get("v") or o.get("version")) == 2 and o.get("chain") == "solana"), None)
    if not row:
        raise RuntimeError("no open v2 Solana offer right now")
    offer = row["offer_id"]

    prep_reply = post(build_v2_prepare_take(offer=offer, taker=taker, payer=payer))
    if not read_v2_prepare_take(prep_reply)["bundled_fee_supported"]:
        raise RuntimeError("not bundled; use the separate v2/fee flow")
    plan = plan_v2_take_payment(prep_reply, bundled_fee=True, payer=payer)
    blockhash = str(rpc.get_latest_blockhash().value.blockhash)   # .value.blockhash
    built = serialize_v2_bundled_tx(plan, recent_blockhash=blockhash, payer=payer)

    message_bytes = base64.b64decode(built["message"])   # built["message"] is base64
    signature, signed_tx = wallet.sign_message(message_bytes)        # base58 sig + base64 wire
    # Build the SIGNED fill envelope the node verifies, sign it with your poa1 hook, validate it, then submit once.
    envelope = build_v2_fill_envelope(c.minepoa, offer=offer, from_=taker, proof={"chain": "solana", "ref": signature, "raw": signed_tx})
    if not envelope["ok"]:
        raise RuntimeError(f"could not build the fill envelope: {envelope.get('reason')}")
    signed = sign_tx(envelope, signer)
    if signed["status"] != "signed":
        raise RuntimeError(f"fill signing was declined or failed: {signed['status']}")
    fill = signed["signed"]
    checked = validate_v2_signed_fill(fill)
    if not checked["ok"]:
        raise RuntimeError(f"fill envelope invalid: {[i['code'] for i in checked['issues']]}")
    submit = build_v2_self_custody_take(fill=fill, idempotency_key=offer)
    post(submit)                                                    # submit ONCE on this route: never retry on /take or the minepoa fallback

    # the bundled signature settles the 1% fee: skip /api/wallet/v2/fee, verify with fee-check (chain "solana"), poll gently
    fc = read_v2_fee_check(post(build_v2_fee_check(offer=offer, payer=payer, chain="solana", txid=signature)))
    filled = c.swap.swaps_by_offer_id(offer)                        # GET /swaps/{offer_id} -> {"offer", "events"}
    if fc["paid"] and (filled.get("offer") or {}).get("status") == "filled":   # filled offer: status "filled", no state_label
        print("filled and fee paid")
```

- `buildV2Fee({ offer, payer })` / `build_v2_fee(offer=, payer=)` builds `POST /api/wallet/v2/fee`; `buildV2FeeCheck({ offer, payer, txid })` builds `POST /api/wallet/v2/fee-check`. Public callers no longer need `?wallet=live` on these `/api/wallet/v2/*` routes. The SDK 0.10.6 builders still add it by default for compatibility; pass the request path to POASwap as built, or pass `walletLive: false` / `wallet_live=False` to omit that query parameter.
- `readV2Fee` returns the UNSIGNED `tx`, `send`, `lamports` and `fee`; the SDK signs and sends nothing. The fee vault is read from the reply, never hardcoded. `409 fee_paid` means the fee is already paid: `{ feeDue: false, paid: true, recovered: true }`, and you must never build another fee tx. `409 not_taken` means no fee is due yet; `409 bad_chain` stops; a `503 warming` retries after `retry_after_seconds` / `Retry-After`, bounded. `readV2FeeCheck` reads `paid` (done), `pending` (keep polling gently), `failed` / `short` / `missing` (unpaid) and `409 tx_reused` (stop).
- `verifyV2FeeMemo(memo, offer)` / `verify_v2_fee_memo(memo, offer)` checks a decoded fee memo starts with `poaswap-fee:v2:` and names this offer (a memo that names another offer is refused).
- `v2FeeUnlock(evidence)` / `v2_fee_unlock(evidence)` decides whether it is safe to build a fee request at all: only after the main payment was actually sent (the offer is filled or held; `payment_landed` is a real landed marker read by `paymentLandedMark`; an intent is broadcast, landed or filled; a successful take-ref tx paid this offer's `want.to` the wanted amount; or `POST /api/wallet/v2/payment` reported `sent: true`). It refuses an open offer, a reserved-only intent, an unrelated or fee-tx signature, an unsuccessful or unreadable take ref (fail closed), and always refuses an expired, cancelled, refunded or void offer.
- `checkV2PaymentShape` refuses a fee transfer bundled into the v2 payment by default (`separate_tx: true`); pass `allowBundledFee: true` / `allow_bundled_fee=True` only for the retired same-tx shape. The EVM fee stays a separate transaction too.

### Listing POA for sale (v2)

The seller must hold POA, and the payout address must be verified for the seller's poa1 address. Check the status gate first and approve the exact terms before signing. Always pass v2; a listing built without it uses the retired v1 shape.

**JavaScript**

```js
import { buildUnsignedTx, signTx, submitSignedTx } from "@poascan/sdk";

const built = await buildUnsignedTx(c.minepoa, {
  type: "swap-offer", from: signer.address, v: 2, release: "attested", amount: "10",
  want: { chain: "solana", asset: "SOL", amount: "0.001", to: verifiedSolanaAddress },
  expiresTs: Math.floor(Date.now() / 1000) + 3600,
});
if (!built.ok) throw new Error("could not build the offer: " + built.reason);
if ((await approve(built.unsigned)) !== true) throw new Error("listing not approved");
const s = await signTx(built, signer);
if (s.status !== "signed") throw new Error("offer signing was declined or failed: " + s.status);
const sent = await submitSignedTx(c.minepoa, s.signed, { approve: () => true, dryRun: false, autoSign: false });
```

**Python**

```python
import time
from poascan import build_unsigned_tx, sign_tx, submit_signed_tx

built = build_unsigned_tx(c.minepoa, type="swap-offer", from_=signer.address, v=2, release="attested", amount="10",
                          want={"chain": "solana", "asset": "SOL", "amount": "0.001", "to": verified_solana_address},
                          expires_ts=int(time.time()) + 3600)
if not built["ok"]:
    raise RuntimeError("could not build the offer: " + str(built["reason"]))
if approve(built["unsigned"]) is not True:
    raise RuntimeError("listing not approved")
s = sign_tx(built, signer)
if s["status"] != "signed":
    raise RuntimeError("offer signing was declined or failed: " + str(s["status"]))
sent = submit_signed_tx(c.minepoa, s["signed"], approve=lambda payload: True, dry_run=False, auto_sign=False)
```

POA stays locked until the offer fills or is cancelled after expiry plus grace. If the submission is unclear, read the offer or `GET /api/receipt/<txid>` on minepoa; do not list again. Hosted listings use `makerOfferPlan` and `createOfferSafe` with `v2: true` (see [Taking a v2 offer](#taking-a-v2-offer-the-intent-path)).

## Explorer and recovery readers

- `v2SwapRowFields(row)` / `v2_swap_row_fields(row)` surfaces `fee_bp_basis` (`"offer"` / `"params"`), `taker_credit`, `state_label` (`Settling` / `Released` / `Refunded` / `Filled` / `Cancelled` / `Expired`), `release_mode`, `node_state` and `chains_as_of` / `chains_age_s`, and reads Cancelled and Expired as distinct. A missing `fee_bp_basis` on a Settling row is unknown (`feeBpBasisKnown: false`), not an error.
- `resolveSwapTx(minepoa, id, body, { cache })` / `resolve_swap_tx(minepoa, id, body, cache=)` re-reads a placeholder swap-fill / swap-cancel body (for example `{ epoch: null }`) from minepoa `GET /api/explorer/tx/<id>`, bounded and cached; a final swap-cancel reads cancelled, never expired-by-guess.
- `v2HungTakeRecovery({ intentList, stored, taker })` / `v2_hung_take_recovery(intent_list=, stored=, taker=)` reads the intent list (and the stored take record) before any re-sign: if this taker already holds an intent or a fill, it adopts it and never signs a second payment.
- WS35 Addendum 1 A: a `GET /api/v1/swaps/<id>` detail carries BOTH `offer.version` and `offer.v` (equal, as ints 1 or 2) when the server's Round 15 flag is on, so the SDK's `offer.v ?? offer.version` read never falls to an explorer round trip; a thin post-boot copy derives the value locally. Both SDKs already accept `v` or `version`, so no client change is needed.

Emblem Wallet stays the recommended noncustodial wallet for signing (install per the pinned command in [Self-custody](self-custody.md)). The SDK never asks for a key.

## Legacy v1 take path (reference only)

**Retired.** v1 swaps are no longer used; only Swap v2 is used (see [Bundled Solana buy](#bundled-solana-buy-v2) and [Taking a v2 offer](#taking-a-v2-offer-the-intent-path)). The take-path material below (the v1 swap stages, the `takeFlow` receipt/broadcast flow, and the v1 intent/receipt/fill helpers) is kept only as reference for existing integrations and historical records. Do not start new trades with it. The v2 buy flow signs once (the self-custody or bundled payment) and the node broadcasts it; there is no `sign_receipt` or taker broadcast step.

### The life of a swap (legacy v1 reference)

The stages `/track` reports, in order (`SWAP_STAGES`). The middle ones are not exposed publicly until a fill.

| Stage | Meaning |
| --- | --- |
| `offered` | The maker posted a sell offer |
| `taken`, `intent` | A taker took it and has an intent (a `ref`) on the offer |
| `payment_held` | The taker's payment is built and held, not yet broadcast |
| `receipt` | The maker signed the release receipt (`recv_sig`) |
| `broadcast` | The taker broadcast the payment on SOL or ETH |
| `fill_pending`, `filled` | The payment landed and the fill went in, then was attested |

`OFFER_STAGES` is the finer minepoa-side list (`open`, `taken`, `payment_held_awaiting_receipt`, `payment_held`, `pending_receipt`, `receipt_ready`, `fill_pending`, `filled`, `attesting`, `settled`). `END_STAGES`: `expired`, `cancelled`, `refunded`, `delisted`. `OFFER_STATES` is the book's view (`live`, `held`, `expired_locked`, `expired_unlisted`, `filled`, `cancelled`, `refunded`, `delisted`, `unknown`). `stageOf(x)` returns a `SWAP_STAGES` name, or null for a name this version does not know (a "filled" object with no fill evidence reads as `fill_pending`). `offerStageOf(status, extra)` never throws and returns `unknown` for anything unrecognized. `offerStateOfRow(row)` reads a minepoa `/api/swaps/<offer>` row; a held row that lists fills is reported as filled.

Receipt rule: the maker signs `poa-swapfill-v1:` plus the canonical offer terms with the key behind `offer.want.to`. The taker pays only after holding a receipt that verifies. See [Self-custody signer hook](self-custody.md).

Release rule: until 12:00 PM PT Sat Dec 5 2026 (20:00 UTC) the maker's POA waits in escrow for minepoa's next full re-derive after the 5th attestation. From then the attest-batch that brings a fill to 5 attestations releases it immediately. `SWAP_RELEASE_ON_QUORUM_AT` is that instant (unix 1796500800). `tradeTiming` switches on it by itself.

Only attest-batch entries release at the batch. A single attestation (a loose `{kind:"att"}`, and the hosted attest-fill route, which sends one single attestation) keeps the old timing and waits for the next re-derive or checkpoint bake. So a fill releases at once only when its 5th attestation came in an attest-batch. Both singles and batch entries count toward the 5. From epoch 167 (minepoa param `att_loose_off_from_epoch`, about 2:16 PM PT Sat Dec 5 2026, `LOOSE_ATTESTATION_OFF_FROM_EPOCH`) the node stores attestations in an append-only log instead of separate files. That is a storage change only: singles and the hosted attest-fill route are accepted as before, still count, and there is no new error code. The SDK never sends attestations; it only reads their counts.

### Hands-off writes (hooks you own)

Some helpers in this table are shared with v2: pass `v2: true` to `createOfferSafe` and its plan to post a hosted v2 offer; `reclaim` also takes `v2: true`. `settlement`, `refundsByOffer` and `orphanPayment` are reads. Do not use `takeFlow`, `broadcastHeld`, `receiptGuard`, `releaseOne` or `signReceipt` for new trades.

Every write helper takes two callbacks: `signer(unsigned)` receives the unsigned request (`kind`, `request` with method, host, path, body, headers) and returns `{ headers }` with your credential (or `{ body }`, or `false` to decline). `approve(payload)` returns true only when your mandate allows that exact write. **Without `approve` nothing is sent.** Pass `send` to transport it yourself. Tokens travel in headers only.

| Need | JavaScript | Python |
| --- | --- | --- |
| Buy one offer, resumable | `swap.takeFlow({ offerId, signer, approve, store, alerts })` | `swap.take_flow(offer_id, signer=, approve=, store=)` |
| Cancel and refund | `swap.reclaim(offerId, { signer, approve, ... })` | `swap.reclaim(...)` |
| Post an offer once | `swap.createOfferSafe({ plan, agent, signer, approve })` | `swap.create_offer_safe(...)` |
| Re-broadcast a held taker payment | `swap.broadcastHeld(offerId, { store, signer, approve, autoComplete })` | `swap.broadcast_held(...)` |
| Check one intent before signing (check only) | `swap.receiptGuard({ offer, intent })`, `swap.releaseOne(offerId, ref)` | `receipt_guard`, `release_one` |
| Sign one receipt through the hosted route | `swap.signReceipt({ offer, ref })` | `swap.sign_receipt(...)` |
| Wait for a stage | `swap.waitFor(offerId, stage, { alerts, pollS, timeoutMs })` | `swap.wait_for(...)` |
| What is settled? | `swap.settlement(offerId)`, `swap.refundsByOffer(offerId)` | `swap.settlement(...)`, `refunds_by_offer` |
| Orphan payment (read only) | `swap.orphanPayment({ offer, ... })` | `swap.orphan_payment(...)` |

`takeFlow` runs: window check, preflight, intent (pinned and rechecked), approve, signer, take, wait for the receipt, complete, wait for the fill (and settlement when `until: "settled"`). The key and the stage are saved to `store` before each send, so a crash resumes with the same key and never takes twice: a take is sent at most twice, always with the same key, and never once the offer shows a take. `dryRun: true` plans and approves without sending or writing to the store. Result `status`: `settled`, `filled`, `declined`, `blocked`, `deferred`, `not_accepted`, `waiting`, `unknown`, `ended`, `dry_run`, `payment_not_broadcast`, `take_conflict`, `failed`, `unresolved_take`, `awaiting_taker_broadcast`, `awaiting_taker_broadcast_timeout`, `unsupported`.

`takeFlow` options. JavaScript: `swap.takeFlow({ offerId, ... })`. Python: `take_flow(swap, offer_id, signer, approve, ...)`. Python times are in seconds, JavaScript in milliseconds (`pollS` is seconds in both).

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `offerId` | `offer_id` | required | 64-hex offer id |
| `signer`, `approve` | `signer`, `approve` | required | Your hooks. `approve(intent)` must return true to go on |
| `store` | `store` | memory, with a warning | Saved key and stage. Use a file store to survive a crash |
| `minepoa` | `minepoa` | `swap.minepoa` | The minepoa client to read through |
| `send` | `send` | none | Transport the unsigned request yourself |
| `signal` | n/a | none | Abort (JavaScript) |
| `alerts` | `alerts` | none | `{ id, token }`: every wait is alert driven, polling is the fallback |
| `until` | `until` | `"filled"` | `"filled"` or `"settled"` |
| `notify`, `onStage` | `notify`, `on_stage` | none | Notification and stage hooks |
| `recheck` | `recheck` | `true` | Recheck the pinned intent before each write |
| `waitReady` | `wait_ready` | `true` | Wait for the network window before writing |
| `readyTimeoutMs` | `ready_timeout` | 45 min | Wait-ready limit |
| `receiptTimeoutMs` | `receipt_timeout` | 24 h | Wait for the maker receipt |
| `fillTimeoutMs` | `fill_timeout` | 1 h | Wait for the fill |
| `settleTimeoutMs` | `settle_timeout` | 1 h | Wait for settlement |
| `pollS` | `poll` | 30 | Poll interval, seconds |
| `stuckAfterMs`, `onStuck` | `stuck_after`, `on_stuck` | 20 min | Stuck warning. It never retries a write |
| n/a | `on_awaiting_attestation` | none | Python hook while a fill waits for attestations |
| `key` | `key` | generated | A valid Idempotency-Key (1 to 128 of letters, digits, `.` `_` `:` `-`) |
| `dryRun` | `dry_run` | `false` | Plan and approve without sending or writing to the store |
| `allowOffMarket` | `allow_off_market` | `false` | Let an off-market price through |
| `resetConflict` | `reset_conflict` | `false` | Clear a terminal `take_conflict` and try again (prefer a fresh key) |
| `autoComplete` | `auto_complete` | `false` | Complete the take once the receipt is ready |
| `takeTimeoutMs` | `take_timeout` | 180 s | The take call |
| `taker`, `custody`, `hostedBearer` | `taker`, `custody`, `hosted_bearer` | none | Taker address, custody mode, hosted credential |
| `intentSettleMs`, `intentSettlePollMs` | `intent_settle`, `intent_settle_poll` | 30 s, 5 s | Post-503 settle |
| `settleSleep` | `settle_sleep` | real sleep | Injection for tests |
| n/a | `cache` | none | Python read cache |
| `offerVersionCache` | `offer_version_cache` | shared | Cache for the per-offer `/api/explorer/tx` version read, shared with the self-custody guard |

Other helpers with options: `window(client, { notices })` (Python `window(swap, notices=False)`) adds the network notices. `waitFor(offerId, stage, { alerts, pollS, timeoutMs, signal, onUpdate, also, throwOnTimeout, now, stuckAfterMs, onStuck, onAwaitingAttestation })` (Python `wait_for(swap, offer_id, stage, alerts, poll, timeout, stop, on_update, also, throw_on_timeout, now, stuck_after, on_stuck, on_awaiting_attestation)`); `onUpdate` is called on each stage change, `also` can end the wait early.

Self-custody takes are not supported through `takeFlow` (`takePath` returns `unsupported`, `self_custody_take_unsupported`): minepoa's take routes are under `/api/hosted`.

A fresh hosted take of a swap v2 (attested release) offer is also refused through `takeFlow`, with `unsupported` and `reasonCode` `hosted_v2_poll_unavailable`, read-only and before anything is sent: the v1 `/api/swap-intents` receipt poll does not apply to v2, so a v2 take goes through the intent path (`buildHostedV2IntentReserve` for hosted bring-your-own-bytes, or `buildV2IntentReserve` around a swap-fill you signed), not `takeFlow`. A hosted take already in flight is never blocked on resume. An unreadable version (the `/api/explorer/tx` read fails or returns an unconfirmable body) fails closed with `reasonCode` `swap_v2_unverified` rather than proceeding as a v1 hosted take: the SDK never runs the v1 receipt flow against an offer whose version it could not confirm.

#### Post-503 intent settle

A take that gets HTTP 503 `origin_timeout` has an unknown outcome. `takeFlow` polls `swap-intents` for `intentSettleMs` (30 s, every `intentSettlePollMs` 5 s) with the same Idempotency-Key. Found: it adopts the intent and does not resend. Not found after a good read: exactly one retry with the same key. A plain 503 such as `loading_ledger` is not accepted and skips the settle. The defaults are 30000 ms and 5000 ms. Python exports them as `INTENT_SETTLE` and `INTENT_SETTLE_POLL`; the JavaScript types declare `INTENT_SETTLE_MS` and `INTENT_SETTLE_POLL_MS` but the package does not export them at runtime.

### Intents, receipts and fills (pure helpers)

| Helper | What it does |
| --- | --- |
| `orderIntents(intents)`, `normalizeIntent(it)`, `multiIntentView(read)` (Python `multi_intent_view`) | Order the intents on an offer by first taker (earliest create time, then list position) |
| `otherTakerIntentCheck(intents, { ref, taker })` (Python `other_taker_intent_check`; also used inside `takeFlow` and auto-pay) | Blocks when another taker's intent is signed or broadcast |
| `reconcileReceiptSigned`, `checkinOutcome`, `pollCheckinOutcome` | Merge signed state from swap-intents and a check-in reply. A timed-out check-in is `unknown, poll`, never `failed` |
| `fillEvidence(sources)`, `fillOwnerOf(intents, { ref, taker })` | Is there a fill, from which source, whose is it |
| `receiptAge(intents, ...)` | Age of a signed but unbroadcast receipt (it keeps the offer spoken for) |
| `nextTakeReady({ lastTakeAt, lastTakeError, durableBuild })` | When a taker's durable nonce slot frees up (`DURABLE_SLOT_TTL_S` 900, observed max 1200) |
| `dedupePendingReceipts({ checkin, intents, intentsByOffer })` | Dedupe an unscoped pending-receipts reply |
| `scopePendingReceipts({ checkin, offer, intents, intentsByOffer })` (Python `scope_pending_receipts(..., intents_by_offer=)`) | Scope that reply to ONE offer and skip already-signed receipts. Exported from `@poascan/sdk` and `poascan` |
| `fillBeatsBook({ offer, fillResponse, book })` (Python `fill_beats_book(offer, fill_response, book)`) | After a 200 fill, the offer is filled even if the book still lists it open. Exported from both packages |
| `releaseOf(reply, { offer })` (Python `release_of(reply, offer=)`) | Is the offer released? Reads only a minepoa `GET /api/swaps/<id>` reply: state `filled` with its fill txids. A close record is refused (`released: null`, `source: "close_record"`). `RELEASE_SOURCE` documents the rule |
| `fillConfirmed(x)`, `fillIdOf(x)`, `fillTxidOf(...)`, `attestationsOf(x)`, `awaitingAttestationOf(x)` | Read fill and attestation state. A "filled" claim with no fill id, payment landed, attestation or verified payout is not confirmed |
| `paymentRefFrom`, `broadcastOf`, `receiptSignedOf`, `memoOf` | Read one field out of an intent, status or row |
| `takeConflictOf(body)`, `takeErrorOf(error)`, `redactTakeError(v)` | Classify a 409 take body (`offer_settling`, `taker_has_open_intent`, `in_flight`) and keep a redacted copy |
| `readMinepoaFill`, `readOfferState`, `readReceiptState`, `refundsFromRecord`, `refundsFromStatus`, `unwrapSwapRow` | minepoa reads and row shaping |

`scopePendingReceipts`, `fillBeatsBook` and `releaseOf` are pure helpers. Since 0.7.6 the SDK's loops call them too: auto-sign scopes a `pendingReceipts` reply to its offer, auto-pay and the daemon apply `fillBeatsBook` to a `fillResponse`, and the daemon fill watch reads releases with `releaseOf`. Never sign from an unscoped pending-receipts reply.

## Other constants

`POA_UNIT`, `OFFER_TTL`, `NONCE_REFRESH_LAMPORTS` (5000), `TAKE_TIMEOUT_MS` (180 s), `TAKER_BROADCAST_TIMEOUT_MS` (20 min), `DURABLE_BUILD_TTL_S` (900), `MINEPOA_READ_TIMEOUT_MS` (8 s), `RECEIPT_READ_TIMEOUT_MS` (120 s), `SIGN_CALL_TIMEOUT_MS` (120 s), `SIGN_CALL_MIN_TIMEOUT_MS` (90 s), `PAYOUT_STATES`, `FLOW_STAGES`, `STREAMS`. Every export is listed in the [JavaScript](reference-js.md) and [Python](reference-python.md) references.
