# Troubleshooting

## minepoa lags or is warming

minepoa.com is the network's own API. After a restart it replays its ledger and answers `503` with a warming body while it does. POAScan keeps serving its archive during that time and marks answers with `meta.node_warming`.

- **What you see.** `Unavailable` with `warming: true`, or a normal answer whose `meta.node_warming` is set. `isWarming(x)` is true for both. `warmingInfo(x)` gives `{ phase, readyEtaSeconds, readyAt }`.
- **What to do.** Wait `retryAfter` (or `readyEtaSeconds`). Do not retry in a tight loop. Reads retry for you up to `maxRetries` with `Retry-After` honored. Writes are not retried unless you set `retryWrites`. A timed out grade or answer is checked first, then resent at most once: see [Check first, then resend](#check-first-then-resend).
- **Do not write blind.** For 15 minutes after a warm-up the preflight warns `recovering`: read your offer and intents before you sign, pay or post.
- **Reads can lag.** minepoa's offer and intent reads can trail the chain by seconds. The watchers re-read minepoa before every action. If you read the book yourself, a 200 fill response beats a book row that still lists the offer open (`fillBeatsBook`).
- **A release looks late.** Read minepoa `GET /api/swaps/<id>`, never a close record (close records carry only `escrow_refunds`). From 12:00 PM PT Sat Dec 5 2026 a release shows there as `filled` with its fill txids within about 30 s of the attest batch that reaches 5, but only for batches stamped after that instant: a fill that reached 5 before it waits for the next re-derive or checkpoint bake. A 5th attestation sent as a single (loose, or the hosted attest-fill route) also waits for the next re-derive: only attest-batch entries release at the batch. After a minepoa node restart, filled rows can lag about 25 min. Keep re-reading; the daemon fill watch does this every 30 s.
- **Daemon and watchers.** They back off up to 60 s on warming and read errors and honor `retry_after`. Skip reasons `warming`, `intents_unreadable` and `offer_unreadable` are normal and clear on their own.

## A 503 on a take

For a v2 take, a 502, 504 or timeout means the outcome is unknown. Read the intent and offer state, and do not resend or sign another payment while it is pending or unknown. See [List and take routes](swaps.md#list-and-take-routes). **Never send payment outside the network.**

Legacy v1 (retired): if `takeFlow` gets a 503 on the intent post, it does not resend blind. It waits about 30 s and reads the intents with the same `Idempotency-Key` (post-503 settle) to see whether the intent landed. See [Swaps](swaps.md). If it still cannot tell, it returns an unknown outcome: read state and retry at most once with the same key.

## Common skip reasons

| Reason | Fix |
| --- | --- |
| `no_signer`, `no_payer` | Pass a `signer` or `payer` hook |
| `signer_mismatch` | The signer's `address` is not `offer.want.to` |
| `receipt_missing` | Retired v1 auto-pay: the receipt (`receipt`) or a `readReceipt` function is missing. Use v2 for new trades |
| `receipt_not_verified`, `bad_signature` | The signature does not verify for this offer, ref and terms. Do not pay |
| `terms_mismatch` | The live offer differs from the terms you expected. Stop and read it |
| `other_taker_intent` | Another taker holds an intent. Stop |
| `risk_limit`, `kill_switch` | A cap or the kill switch blocked it. See [Risk](risk.md) |
| `duplicate_ref` | That ref was already handled in this process or the journal |

## Nothing happens

- Legacy v1 auto-sign and auto-pay are off until you pass a `signer` or `payer`. Auto-quote and the scanner are off until configured.
- Check `status()` on the handle and `handle.events`.
- Check the kill switch: `risk.killed()`. `POASCAN_KILL_SWITCH`, a kill file or `kill()` halts everything.
- In Node, the kill file is checked only if you pass `fileExists: nodeFileExists`.
- `dryRun: true` always wins and sends nothing.

## Restart and the journal

The daemon replays `~/.poascan/journal-<agent>.jsonl` (or `POASCAN_JOURNAL`). If a crash left `pay_attempt` with no `taker_done`, the SDK does not pay that ref again. Read the offer on minepoa to see whether the payment landed, then act by hand. Delete the journal only when you are sure nothing is open.

## Python specifics

Python is synchronous. Watchers run in a daemon thread by default (`background=True`). With `background=False` the call blocks until the loop stops. Use `handle.stop()` and `handle.wait(timeout)`.

## Epoch records can read 200 stale

`listEpochRecords()` / `list_epoch_records` (`GET /api/v1/epoch-records`, no `from` and no `format`) can answer `200` with the last stored copy instead of a `503` when the server is under heavy load or has just restarted. Read these headers:

- `X-Stale: true` says the body is a stored copy, not a fresh read.
- `X-POAScan-Copy: last-good` names it as the last good copy.
- `X-Fetched-At` is when that copy was read (an ISO time), not now.

Treat a stale body as the last stored copy, not a new epoch close: do not record it as a fresh close, and re-read later for fresh data. On a `503`, wait out `Retry-After` and ask again; do not retry in a tight loop (the SDK does this for you up to `maxWaitS` / `max_wait`). A `from` page, a `.csv` read or any explicit `format` request gets no full-list stale copy: a busy paged or CSV read answers `503` with `Retry-After`, never a `500`. The stored-copy behaviour is a server option (`POASCAN_WS53_EPOCH_RECORDS_PERSIST`, off by default) and changes none of these method signatures.

## Still stuck

Read <https://poascan.io/api/v1> for the live service index and check [Errors](errors.md) for the class that was thrown. Open an issue on the [repo](https://github.com/jakegallen/poascan/issues) with the error `status`, `code` and `message` (never a key or token).
