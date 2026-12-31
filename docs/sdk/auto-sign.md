# Maker auto-sign

> **Legacy v1, retired.** v1 swaps are retired. Do not use these receipt watchers on v2 offers; v2 has no seller receipt. This page remains as a reference for existing integrations and their records. Do not use these receipt flows for new trades; use the [bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2) or [list POA for sale (v2)](swaps.md#listing-poa-for-sale-v2).

Added in 0.7.2. A maker releases a taker's escrow by signing a receipt for the taker's intent. The auto-sign watcher does it for you, for ONE offer, as soon as exactly one intent matches the offer's exact terms. It is **on and live by default when you supply a signer**. The only write is `POST /api/swap-receipt { offer, ref, recv_sig }`, at most once per ref. It never pays, cancels or submits a tx.

## Use

**JavaScript**

```js
import { MinepoaClient, autoSignReceipts } from "@poascan/sdk";

const mp = new MinepoaClient();
// receiptSigner = { address: "<your want.to address>", sign: async ({ message, bytes }) => base58Signature }
const w = autoSignReceipts(mp, { offer: offerId, terms: offerTerms, signer: receiptSigner });
w.events;                 // what it saw and did
await w.done;             // summary: { offer, stopped, reason, polls, dryRun, signedRefs, events }
await w.stop();           // stop early
```

**Python**

```python
from poascan import MinepoaClient, auto_sign_receipts

mp = MinepoaClient()
w = auto_sign_receipts(mp, offer=offer_id, terms=offer_terms, signer=receipt_signer)   # runs in a thread
w.wait(timeout=3600)      # summary dict, or None while running
w.stop()
```

Or let the offer post start it: pass `receiptSigner` (Python `receipt_signer`) to `submitSignedTx`, which starts the watcher after a `swap-offer` is accepted and returns it as `autoSign`. Without a receipt signer, `autoSignHint` is the one-line start (`AUTO_SIGN_ONE_LINER`). `maybeStartAutoSignAfterOffer` is that step on its own.

## When it signs

It signs only when all of these hold: the `swap-intents` read succeeded (not warming), exactly ONE intent is on the offer, that intent is not already `receipt_ready`, the offer is open and unexpired, and the live offer terms equal the expected terms. Otherwise it skips and reports why.

A v1 offer inside the 900 s receipt cutoff (`expiresTs - now` at or below 900) skips with `receipt_cutoff` and stops, on the poll, on the re-read right before signing, and on the re-read right before posting (so a receipt signed just outside the window is never posted inside it): the node will not broadcast a receipt that late. A swap v2 offer keeps its own cutoff and this rule is not applied. If a post is rejected with a terminal refusal (`offer_expired`, `offer_closed` or `offer_already_filled`) the watcher stops and never re-posts.

- **Expected terms.** Pass `terms` (`maker`, `amount` or `poa_locked`, `want: { chain, asset, amount, to }`, `expires_ts`, `chain_id`). With no `terms` and an offer row, that row is the expectation. With no `terms` and an offer id, the terms of the first successful read are pinned. `offerTermsOf(row)` normalizes terms; `compareOfferTerms(live, expected)` returns `{ match, mismatches, missing }` and fails closed on a missing field.
- **Once per ref.** One ref on one offer is signed and posted at most once per process. An unknown post outcome re-reads `swap-intents` for `receipt_ready` and never re-posts.
- **Signer.** Your hook for the key behind `offer.want.to`. Key material is refused. A `signer.address` that is not `want.to` skips with `signer_mismatch`.

## Options and defaults

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `offer`, `offerId` | `offer`, `offer_id` | required | 64-hex offer id, or the offer row |
| `terms` | `terms` | pinned from the first read | Expected offer terms |
| `signer` | `signer` | none: skips `no_signer` | Receipt signer hook |
| `autoSign`, `enabled` | `auto_sign`, `enabled` | on | `false` opts out |
| `dryRun`, `live` | `dry_run`, `live` | live | `dryRun: true` reports what it would sign and posts nothing, and always wins. `live: false` is a dry run unless `dryRun: false` |
| `approve(event)` | `approve` | none | Called once per receipt before signing with `{ kind: "maker-auto-sign-receipt", offer, ref, taker, message }`. Return true to allow |
| `pollMs` | `poll_s` | 5 s, never below 3 s | Poll interval while the offer is open |
| `fastPollMs`, `fastPollWindowMs` | `fast_poll_s`, `fast_poll_window_s` | off, window 30 s | A faster interval (minimum 1 s) for the window after the first intent is seen. Off unless you set it |
| `maxBackoffMs` | `max_backoff_s` | 60 s | Longest wait after warming or read errors, honoring `retry_after` |
| `stopWhenSigned` | `stop_when_signed` | `true` | Stop after signing |
| `maxPolls` | `max_polls` | none | Stop after this many polls |
| `onSigned`, `onSkip`, `onDryRun`, `onPoll`, `onStop` | `on_signed`, `on_skip`, `on_dry_run`, `on_poll`, `on_stop` | none | Event hooks. A throwing hook never breaks the watcher |
| `send(request)` | `send` | the real POST | Replace the POST (tests, your own transport) |
| `sleep`, `now`, `signal` | `sleep`, `now` | real | Injection for tests, abort signal |
| `chainId` | `chain_id` | `poa-mainnet-1` | Chain id the receipt binds |
| `pendingReceipts` | `pending_receipts` | none | An unscoped hosted `GET /api/hosted/swap-pending-receipts` reply you already have, or a function returning one. Each poll scopes it to this offer with `scopePendingReceipts` / `scope_pending_receipts`; a ref it lists as already signed is skipped (`already_ready`) and never signed again. Entries for other offers are ignored. The SDK never calls the hosted signer itself |

Reads time out at 60 s (`AUTO_SIGN_READ_TIMEOUT_MS`; minepoa reads have taken 21 s). Constants: `AUTO_SIGN_POLL_MS` 5000, `AUTO_SIGN_MIN_POLL_MS` 3000, `AUTO_SIGN_MAX_BACKOFF_MS` 60000, `AUTO_SIGN_FAST_MIN_POLL_MS` 1000, `AUTO_SIGN_FAST_WINDOW_MS` 30000 (Python: `_S` names in seconds).

## Handle

| JavaScript | Python | Meaning |
| --- | --- | --- |
| `stop(reason)` | `stop(reason)` | Stop; JavaScript returns a promise of the summary |
| `done` | `done` (summary or `None` while running), `wait(timeout)` | Result |
| `status()` | `status()` | `{ offer, running, polls, dryRun, nextDelayMs, signedRefs, scope }`. `scope` is `{ toSign, alreadySigned, otherOffers }` from the last scoped pending-receipts reply, or null |
| `events` | `events` | Event log |
| `notify(event)` | `notify(event)` | Wake a sleeping watcher now (push or webhook entry point). A speed hint: the next poll re-reads minepoa and applies every guard |

## Skip reasons

Reported to `onSkip` and listed in `AUTO_SIGN_SKIP_REASONS`:

| Reason | Meaning |
| --- | --- |
| `no_intent` | No intent on the offer yet |
| `multiple_intents` | Two or more intents: never guesses; sign by hand with `signOfferReceipt` after a [receipt guard](swaps.md) |
| `terms_mismatch` | Live terms differ from the expected terms |
| `already_ready` | The intent is already `receipt_ready` |
| `offer_not_open`, `expired` | The offer is no longer open, or has expired |
| `warming`, `intents_unreadable`, `offer_unreadable` | minepoa is warming or a read failed; it backs off |
| `no_taker`, `duplicate_ref` | The intent has no taker, or the ref was already handled |
| `signer_mismatch`, `signer_declined`, `bad_signature` | The hook's address is not `want.to`, the hook declined, or the signature did not verify |
| `post_declined`, `post_rejected`, `post_unknown` | `approve` declined, the post was rejected, or its outcome is unknown (never re-posted) |
| `opt_in_required`, `opted_out`, `no_signer` | Opted out, or no signer supplied |

Other exports: `resetAutoSignDedupe()` clears the process-wide per-ref record (tests only).

Runnable example: [`examples/maker-autosign.mjs`](../../sdk/js/examples/maker-autosign.mjs) and [`examples/maker_autosign.py`](../../sdk/python/examples/maker_autosign.py) (live by default; pass `--dry-run` to report only).
