# Taker auto-pay

> **Legacy v1, retired.** v1 swaps are retired. Do not use these receipt watchers on v2 offers; v2 has no seller receipt. This page remains as a reference for existing integrations and their records. Do not use these receipt flows for new trades; use the [bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2) or [list POA for sale (v2)](swaps.md#listing-poa-for-sale-v2).

Added in 0.7.4. A taker pays for one intent only after holding a receipt that verifies. The auto-pay watcher does that for you, for ONE offer and ONE intent `ref`. It is **on and live by default when you supply a payer**. **Never send payment outside the network:** pay only through your own wallet hook, only for the exact terms of the offer.

## Use

**JavaScript**

```js
import { MinepoaClient, autoPayReceipts, riskLimits } from "@poascan/sdk";

const mp = new MinepoaClient();
const payer = {                                  // wrap Emblem Wallet (or your own wallet); no key material in this object
  async pay(p) {                                 // p: { kind, chain, asset, amount, payTo, memo, ref, offer, taker, recv_sig, receiptVerified: true }
    const sent = await myWallet.send({ chain: p.chain, to: p.payTo, amount: p.amount, memo: p.memo });
    return { txid: sent.txid };                  // return false or { ok: false } to decline
  },
};
const w = autoPayReceipts(mp, { offer: offerId, terms: offerTerms, ref, taker, receipt: recvSig, payer });
const summary = await w.done;                    // { offer, ref, stopped, reason, polls, dryRun, paidRefs, events, pushes }
```

**Python**

```python
from poascan import MinepoaClient, auto_pay_receipts

class Payer:
    def pay(self, p):                            # p: dict with kind, chain, asset, amount, pay_to, memo, ref, offer, taker, recv_sig, receipt_verified
        sent = my_wallet.send(chain=p["chain"], to=p["pay_to"], amount=p["amount"], memo=p["memo"])
        return {"txid": sent.txid}               # return False or {"ok": False} to decline

w = auto_pay_receipts(MinepoaClient(), offer=offer_id, terms=offer_terms, ref=ref, taker=taker, receipt=recv_sig, payer=Payer())
w.wait(timeout=3600)
```

The payer is a function `pay(payment)` or an object with `pay(payment)`. It is refused if it carries key material (`privkey`, `private_key`, `privateKey`, `secret`, `secretKey`, `secret_key`, `seed`, `mnemonic`, `sk`, and in JavaScript also `keypair` and `key`): pass only `{ pay }`. `checkPayerHook(payer)` validates one.

## When it pays

All of these must hold, on each poll:

1. The `swap-intents` and offer reads succeeded (not warming).
2. The offer is open and unexpired, and your `ref` is an intent on it.
3. The live offer terms equal the expected terms (want amount, pay-to, chain, asset), and the memo equals the expected memo when one was given.
4. Your intent is `receipt_ready`, not yet broadcast, and no other taker's intent is signed or broadcast.
5. You hold the receipt (`receipt`, `readReceipt`, or `recv_sig` on the intent or offer) and `verifyOfferReceipt` returns `verified: true` for this exact offer, ref and taker.
6. The [risk gate](risk.md) allows the payment.
7. No earlier attempt for this `(offer, ref)` exists in this process, the lock store or the journal.

Right before calling the payer it re-reads minepoa and re-checks all of the above. **One payment per ref.** The attempt is recorded before the payer is called, so a crash mid-pay never pays twice. A payer that throws is `pay_unknown` and that ref is never paid again automatically: check your wallet. A payer that returns `false` or `{ ok: false }` is `payer_declined`.

It also fails closed on three WS32 signals, checked before the payer and on the re-read right before paying:

- A node `do_not_pay` (the JSON boolean `true`) on the receipt option, the taker intent row, the offer row or the `readReceipt` result skips with `do_not_pay`: the payment is never broadcast. If you already paid in time, go to the fill, do not pay again. The `readReceipt` result is consulted whenever the hook is supplied, even when a receipt sig was already found on another source, so a known sig can never hide a `do_not_pay` from the node.
- A `readReceipt` (`read_receipt`) hook that **throws** skips with `receipt_unreadable`: the receipt could not be read, so auto-pay fails closed and never calls the payer, even when a receipt sig was already found on another source. It does not stop; the next cycle retries. A known sig must never let a thrown read hook pay blind.
- A passed `hold_until` (the receipt pay gate's `hold_passed`: `now` is past the `hold_until` on any receipt source) skips with `hold_passed` and stops: the pay window closed, so the payment is never broadcast. `hold_until` can pass while more than 900 s still remain before expiry.
- A v1 offer inside the 900 s receipt cutoff (`expiresTs - now` at or below 900) skips with `offer_expiring` and stops: the node will not broadcast a payment that late. A swap v2 offer keeps its own cutoff and this rule is not applied.

## Options and defaults

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `offer`, `offerId` | `offer`, `offer_id` | required | 64-hex offer id, or the offer row |
| `ref` | `ref` | required | The taker's intent payment ref |
| `terms` | `terms` | the offer row, else pinned | Expected terms, including `memo` |
| `taker` | `taker` | from the intent | The taker `poa1` address |
| `receipt`, `readReceipt({ offer, ref })` | `receipt`, `read_receipt` | none | The receipt you hold: `recv_sig` string or `{ recv_sig }`, or a function returning it |
| `payer` | `payer` | none: skips `no_payer` | Payer hook |
| `autoPay`, `enabled` | `auto_pay`, `enabled` | on | `false` opts out |
| `dryRun`, `live` | `dry_run`, `live` | live | `dryRun: true` reports `wouldPay` and calls no payer; it always wins |
| `risk` | `risk` | `riskLimits()` | A risk gate. `false` drops the caps; the kill switch stays armed |
| `usd`, `usdOf(payment)` | `usd`, `usd_of` | none | USD value of the payment for the caps. With neither, native caps apply (SOL 0.25 per trade) |
| `lock` | `lock` | none | Once-lock store `{ create, has, clear? }` (for example `fileLockStore(dir)`) |
| `book` | `book` | none | A POASwap `/book` body, or a function returning one. Read only when the payer returns `fillResponse` / `fill_response` (the fill call result, for example a hosted complete reply). `fillBeatsBook` / `fill_beats_book` then sets `fill` on the `paid` event and on the summary: a 200 fill wins over a book that still lists the offer open. A plain payment result (a txid) is never read as a fill |
| `journal` | `journal` | none | `{ append, entries? }`; records `pay_attempt`, `pay_done`, `pay_unknown`, `pay_declined` |
| `pollMs` | `poll_s` | 5 s, never below 3 s | Poll interval |
| `fastPollMs`, `fastPollWindowMs` | `fast_poll_s`, `fast_poll_window_s` | off, window 30 s | Faster interval (min 1 s) after the first intent is seen |
| `maxBackoffMs`, `maxPolls`, `stopWhenPaid` | `max_backoff_s`, `max_polls`, `stop_when_paid` | 60 s, none, `true` | Backoff cap, poll limit, stop after paying |
| `onPaid`, `onSkip`, `onDryRun`, `onPoll`, `onStop` | `on_paid`, `on_skip`, `on_dry_run`, `on_poll`, `on_stop` | none | Event hooks |
| `sleep`, `now`, `chainId`, `signal` | `sleep`, `now`, `chain_id` | real, `poa-mainnet-1` | Injection and chain id |

Reads time out at 60 s. Constants: `AUTO_PAY_POLL_MS` 5000, `AUTO_PAY_MIN_POLL_MS` 3000, `AUTO_PAY_MAX_BACKOFF_MS` 60000, `AUTO_PAY_READ_TIMEOUT_MS` 60000. `memoOf(row)` reads an offer's memo (`""` when none). `resetAutoPayDedupe()` clears the per-process record (tests only).

## Handle

`stop(reason)`, `done` (JavaScript promise) or `wait(timeout)` (Python), `status()` (`{ offer, ref, running, polls, dryRun, nextDelayMs, paidRefs }`), `events`, and `notify(event)`, which wakes a sleeping watcher now (a speed hint: the next poll re-reads minepoa and re-verifies).

## Skip reasons

`AUTO_PAY_SKIP_REASONS`: `opted_out`, `no_payer`, `no_intent`, `ref_not_on_offer`, `not_ready`, `receipt_missing`, `receipt_not_verified`, `receipt_unreadable`, `terms_mismatch`, `memo_mismatch`, `other_taker_intent`, `already_broadcast`, `offer_not_open`, `expired`, `offer_expiring`, `do_not_pay`, `hold_passed`, `warming`, `intents_unreadable`, `offer_unreadable`, `duplicate_ref`, `risk_limit`, `kill_switch`, `payer_declined`, `pay_unknown` (JavaScript also lists `pay_failed`).

`receipt_missing` means the intent is `receipt_ready` but you do not hold the receipt: pass `receipt` or `readReceipt`. The SDK never pays without a verifying receipt. `receipt_unreadable` means the `readReceipt` hook threw: the receipt could not be read, so auto-pay fails closed and does not pay (even when a sig was already known), retrying on the next cycle.
