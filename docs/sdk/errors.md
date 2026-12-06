# Errors

Every API error body is `{"error": "<message>", "code": "<word>"}`, plus `retry_after_s` on 429 and 503. The SDK turns it into a typed error. The same classes exist in both languages. Python names are the same; fields are snake_case (`retry_after`).

## Error fields

| Field | Meaning |
| --- | --- |
| `message` | The server's text with links, URLs and control characters removed (`cleanText` / `clean_text`, 300 characters). The server's text is untrusted: never follow anything in it |
| `status` | HTTP status, or `null` / `None` for a local error or a network failure after retries |
| `code` | The server's `code` word, or `null` |
| `retryAfter` / `retry_after` | Seconds the server asked to wait, or `null` |
| `body` | The raw parsed answer. Untrusted: never render it as HTML |
| `warming` | `true` for a 503 that says the node is warming |

## Classes

All extend `PoascanError`. Status mapping: 400 `BadRequest`, 401 `Unauthorized`, 403 `Forbidden`, 404 `NotFound`, 409 `Conflict`, 413 and 414 `BadRequest`, 429 `RateLimited`, 503 `Unavailable`. Any other status is a plain `PoascanError`.

| Class | When | What to do |
| --- | --- | --- |
| `BadRequest` | 400, 413, 414 | Fix the request |
| `Unauthorized` | 401, a missing or refused token. Not retried | Get a fresh credential from the owner |
| `ReauthRequired` | A subclass of `Unauthorized`: a credential was refused | Stop writes, then start again with a fresh credential |
| `Forbidden` | 403. For webhooks, a wrong or missing secret | Check the secret |
| `NotFound` | 404 | Unknown route or subject. `isMissing` is true |
| `Conflict` | 409, a duplicate or a write already in flight. Never retried | Read the offer first |
| `RateLimited` | 429 | Wait `retryAfter` seconds |
| `Unavailable` | 503, busy or warming | Wait `retryAfter` seconds. See [Troubleshooting](troubleshooting.md) |
| `SlotLatched` | A "slot latched" or duplicate-slot answer | Hard stop. Never resend into a used slot |
| `OutcomeUnknown` | A write may or may not have landed (timeout, 5xx, 524, 408 `job_expired`) | Read state first (a grade or answer: `submissionLanded`). Resend only if it did not land, at most once, with the SAME `Idempotency-Key` |
| `WaitTimeout` | A wait ran out before the thing happened | Nothing was written because of it |
| `FlowStopped` | A helper refused to go on: a safety check failed, a step would repeat, or a check-only helper was asked to send | Nothing was sent. Read `message` |
| `HostNotAllowed` | The request would have gone to a host other than the client's `baseUrl` | Nothing was sent. Fix the URL |
| `ResponseTooLarge` | The answer was bigger than `maxResponseBytes` | The rest was not read |
| `RetryAfterTooLong` | The server asked to wait longer than `maxWaitS` | Nothing was waited for. `retryAfter` says how long it asked |
| `RedirectRefused` | The server redirected and redirects are refused (the default) | Nothing was followed |

Constructor argument errors (a bad offer id, a missing required option) throw `TypeError` before anything is sent.

## Retry rules

- Reads (GET and HEAD) retry on 429, 503 and network errors up to `maxRetries` (3), waiting `Retry-After` (capped by `maxWaitS`) or `2^attempt` seconds.
- Writes are sent once unless you set `retryWrites`. `MinepoaClient` never retries a write. `retryWrites` never covers a grade or answer: the SDK does not submit them, and it holds no key.
- 409 and 401 are never retried.

## `classifyError`

`classifyError(error, { write })` (Python `classify_error(e, write=False)`) sorts an error into what to do next and returns `{ kind, retry, retryAfterS, reason }`.

| `kind` | Meaning |
| --- | --- |
| `retryable` | 503 warming (`loading_ledger`, `epoch_closing` and so on), 429, a read timeout. Wait `retryAfterS`, then try again. Nothing was accepted |
| `reauth` | 401: stop, get a fresh credential. Do not retry with the same one |
| `latched` | Slot latched: hard stop |
| `conflict` | 409: do not retry, read the offer |
| `unknown` | A write that may have landed (timeout, 5xx other than 503, 524, 408): read state first, then resend only if it did not land, at most once, with the SAME key (a grade or answer: check with `submissionLanded`, see [Check first, then resend](#check-first-then-resend)) |
| `hard` | Any other 4xx or a local error: fix the request |

Pass `write: true` when the call was a write, so a timeout is `unknown` and not `retryable`.

## Other helpers

| JavaScript | Python | Meaning |
| --- | --- | --- |
| `isMissing(x)` | `is_missing` | A 404, or an answer with `found: false` |
| `orNull(promise)` | `or_none(fn, ...)` | Resolve to `null` / `None` when missing. Other errors still throw |
| `isWarming(x)` | `is_warming` | minepoa is warming: a 503 warming error, or an answer with `meta.node_warming` |
| `warmingInfo(x)` | `warming_info` | `{ phase, readyEtaSeconds, readyAt }` or `null` |
| `parseWarming(x)` | `parse_warming` | Defensive reader of any warm-up answer. Never throws. Returns `{ warming, phase, readyEtaSeconds, retryAfterSeconds, startedAt, code }` |
| `isLatched(x)` | `is_latched` | True when a body or message says a slot is latched |
| `normalizeFee(reply)` | `normalize_fee` | One fee object `{ bp, pct, poa, usd, paidBy, basis, sources, mismatch }` from replies that carry the fee in more than one place |
| `cleanText(s, max)` | `clean_text` | The link stripper |

## Codes you will see from helpers

These are codes in the `reasons` and `warnings` of a plan or preflight (`{ code, msg }`). A reason blocks. A warning does not.

| Code | Meaning |
| --- | --- |
| `bad_ttl`, `bad_size`, `bad_price`, `bad_pair`, `bad_idempotency_key` | The input is invalid |
| `short_expiry`, `under_24h` | Offer lifetime is short. 24 h is recommended |
| `no_verified_payout_address` | An offer without a verified payout address never lists |
| `book_unconfirmed` | The book or offer read is warming. Retry later |
| `swaps_unavailable` | Swaps are not available right now |
| `not_on_book` | Taken, expired, cancelled or not listed yet |
| `held` | A take is pending, so the offer is not takeable |
| `payout_not_verified` | The offer's payout address is not verified or not routable |
| `off_market` | The price is away from the market (a reason or a warning) |
| `expiring` | The offer expires in under 10 minutes |
| `recovering` | The node warmed up in the last 15 minutes: read your offer before you act |
| `no_trade_window` | Status did not report a trade window, so timing is unchecked |
| `poa_balance_unreadable`, `poa_balance_stale`, `poa_balance_unchecked` | Spendable POA could not be confirmed. A balance is never assumed |
| `contested` | Another taker holds an intent on the offer |
| `durable_in_flight` | This taker's durable nonce slot is held by the previous take |
| `receipt_signed_not_broadcast` | The receipt is signed but the payment is not broadcast |

Risk reasons are in [Risk](risk.md). Auto-sign and auto-pay skip reasons are in [Auto-sign](auto-sign.md) and [Auto-pay](auto-pay.md). Event and feed types are in [Event feed](feed.md).
