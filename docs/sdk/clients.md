# Clients and reads

## The clients

| Client | JavaScript | Python | Host (default) |
| --- | --- | --- | --- |
| Everything | `new PoascanClient(options)` | `Client(scan_base, swap_base, minepoa_base, **kw)` | all three below |
| POAScan | `client.scan` or `new ScanClient(options)` | `client.scan` or `ScanClient(base_url, **kw)` | `https://poascan.io` |
| POASwap | `client.swap` or `new SwapClient(options)` | `client.swap` or `SwapClient(base_url, **kw)` | `https://poaswap.io/api/v1` |
| minepoa | `client.minepoa` or `new MinepoaClient(options)` | `client.minepoa` or `MinepoaClient(base_url, **kw)` | `https://minepoa.com` (reads fail over to `minepoa.org`) |

`client.scan` is generated from [POAScan's openapi.json](https://poascan.io/openapi.json). `client.swap` is generated from [POASwap's public OpenAPI](https://poaswap.io/api/v1/openapi.json). Every operation is a method, named from its operation id in JavaScript and snake_case in Python. The list is in [Operations](operations.md). Both specs are pinned in the package (`SCAN_SPEC_VERSION`, `SWAP_SPEC_VERSION`) and CI diffs each live spec daily.

**JavaScript**

```js
import { PoascanClient } from "@poascan/sdk";
const c = new PoascanClient({ timeoutMs: 20_000 });
const p = await c.scan.agentProfile("poa1...");
const rows = await c.scan.addressesBatch({ ids: "poa1...,poa1..." });      // up to 20
for await (const tx of c.scan.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) console.log(tx.id);
```

**Python**

```python
from poascan import Client
c = Client(timeout=20)
p = c.scan.agent_profile("poa1...")
rows = c.scan.addresses_batch(ids="poa1...,poa1...")
for tx in c.scan.paginate("agent_profile", "poa1...", max_items=100):
    print(tx["id"])
```

Path parameters are positional. Query parameters go in the options object (JavaScript) or as keywords (Python). A query named `token`, `secret` or `key` is refused: secrets travel in headers only, through the `secret` or `token` option.

## Client options and defaults

| JavaScript | Python | Default | What it does |
| --- | --- | --- | --- |
| `baseUrl` (`scanBaseUrl`, `swapBaseUrl`, `minepoaBaseUrl` on `PoascanClient`) | `base_url` (`scan_base`, `swap_base`, `minepoa_base` on `Client`) | see table above | Where requests go |
| `timeoutMs` | `timeout` (s) | 30 s | Per request |
| `maxRetries` | `max_retries` | 3 | Retries on 429, 503 and network errors, for GET and HEAD only |
| `maxWaitS` | `max_wait` | 60 | Longest `Retry-After` to wait for. A longer ask throws `RetryAfterTooLong` at once. Without `Retry-After` the wait is 1, 2, 4 s |
| `maxResponseBytes` | `max_response_bytes` | 8 MiB | A bigger answer throws `ResponseTooLarge`. `Infinity` / `None` turns the cap off |
| `pinHost` | `pin_host` | `true` | Refuse any request to a host other than the base URL (`HostNotAllowed`) |
| `redirect` (`"error"` or `"follow"`) | `follow_redirects` | refuse | `"follow"` follows up to 3 on GET and HEAD, same host only. Otherwise `RedirectRefused` |
| `retryWrites` | `retry_writes` | `false` | Retry POST and other writes on 429, 503 and network errors. Off: a write is sent once. `MinepoaClient` never retries a write |
| `userAgent` | `user_agent` | `poascan-js/<version>` or `poascan-python/<version>` | Sent on every request |
| `fetch` (JS), `sleep` | `sleep` | global `fetch`, real sleep | Inject for tests |
| `updateCheck` | `update_check` | `true` | One-line newer-version notice (see below) |

Options on `Client` and `PoascanClient` apply to all three clients.

## Per-call options

JavaScript operations take `{ signal, secret, token, ...query }` as their last argument (`OpOptions`). `signal` is an `AbortSignal`. `secret` is sent as `X-POAScan-Secret`; `token` as `X-POASwap-Token` or `Authorization: Bearer`. `client.request(method, path, { query, body, headers, signal })` is the raw call (same safety rules). Endpoints newer than the SDK's pinned spec, such as `GET /api/v1/address/{address}/graded` (every graded answer with Outcome and Pay, 20 a page, `offset` and `limit`), go through `client.request` until the next SDK release.

## Pagination

`client.scan.paginate(method, args, { maxItems })` (JavaScript, an async generator) and `client.scan.paginate(method, *args, max_items=None, **params)` (Python, a generator) follow `next_cursor` or `next_tx_cursor` and yield items. The same helper exists on `client.swap`.

## Missing and warming

An answer with `found: false`, or a 404, is "missing". While minepoa.com warms up after a restart it answers 503 `warming`, and POAScan answers from its archive with `meta.node_warming` set. Wait, do not loop.

**JavaScript**

```js
import { orNull, isMissing, isWarming, warmingInfo } from "@poascan/sdk";
const tx = await orNull(c.scan.getTx(hash));            // null when missing; other errors still throw
try { await c.scan.summary(); } catch (e) { if (isWarming(e)) console.log(warmingInfo(e)); }   // { phase, readyEtaSeconds, readyAt }
```

**Python**

```python
from poascan import or_none, is_missing, is_warming, warming_info
tx = or_none(c.scan.get_tx, tx_hash)
```

`parseWarming` / `parse_warming` is the defensive reader for a 503 warm-up body; it never throws.

## Streams

Read only Server-Sent Events from POASwap: `book` (`/stream`), `fills` (`/fills/stream`, optional `pair`), `track` (`/track/stream`, needs `offer`) and `agent` (`/agent/stream`, pass `token`; it travels in `Authorization`, never the URL). The constants are in `STREAMS`.

**JavaScript**

```js
const ac = new AbortController();
for await (const ev of c.swap.stream("fills", { pair: "SOL-solana", signal: ac.signal })) {
  console.log(ev.event, ev.data);       // "fills" on connect, then "fill" per new fill
}
```

**Python**

```python
import threading
stop = threading.Event()
for ev in c.swap.stream("fills", pair="SOL-solana", stop=stop):
    print(ev["event"], ev["data"])
```

| JavaScript option | Default | Meaning |
| --- | --- | --- |
| `signal` | none | Abort the stream |
| `lastEventId` | none | Resume point. Sent on reconnect for `book` and `agent` only |
| `baseBackoffMs` / `maxBackoffMs` | 1000 / 30000 | Reconnect delays, doubled with jitter |
| `maxReconnects` | `Infinity` | Failed connects in a row before giving up |
| `idleTimeoutMs` | 60000 | Reconnect when nothing, not even a heartbeat, arrives |
| `maxMessageBytes` | 1 MiB | A bigger message throws `ResponseTooLarge` |
| `includeHeartbeats`, `stopOnEnd`, `onReconnect`, `random` | off | Heartbeats as events, stop when the server ends, a hook per reconnect, jitter source |

## Fill watcher

`client.swap.watchFill(offerId, options)` / `client.swap.watch_fill(offer_id, **opts)` follows one 64-hex offer until it is verified, failed or the timeout passes. `done` is true only when the offer is filled and `payout.state` is `verified`. It prefers the stream and falls back to polling `/watch/{offer_id}`, at most one request every 3 s.

| JavaScript option | Default | Meaning |
| --- | --- | --- |
| `timeoutMs` | 600000 | Give up after this long |
| `useStream` | `true` | Prefer the track stream |
| `minIntervalS` / `waitS` / `maxBackoffS` | 3 (min 1) / 20 (max 25) / 60 | Poll spacing, long-poll window, backoff cap |
| `throwOnTimeout` | `false` | Throw `FillTimeout` (carries `.result`) instead of returning `done: false` |
| `expiryGraceMs` | 120000 | How long an expired, unfilled offer is watched for a late fill before `outcome: "expired"` |
| `onStage(e)` | none | Called on each change of stage, payout state or outcome, with a timestamp. A throwing callback never breaks the watch |
| `stuckAfterMs` / `onStuck(e)` | 20 min | Fires once if the watch stays in `fill_pending` too long. Never retries a write |
| `alerts` `{ id, token, since }` | none | Wake on swap alerts instead of the track stream |

The result is `{ done, outcome: "verified" | "failed" | "expired" | "timeout", reason, id, stage, filled, payoutState, reply, elapsedMs }`. `judgeFill(reply)` is the pure judge. `payoutStateOf(payout)` reads `verified`, `unverified` or `unknown`; anything else is `unknown`, never `verified`.

## Webhooks

POAScan webhooks are created with `client.scan.webhookCreate({ url, events, address })` (Python `webhook_create`). The secret is shown once. Events: `close`, `standing_change`, `payout`, `route_halt`, `join`, `swap` (opt-in, see [Event feed](feed.md)). Add `dry_run: 1` to any POAScan write to check it first. Limits: 5 live per client, 5 new per client per hour, 60 deliveries per hour per subscription, 5 attempts (retries after 30 s, 2 min, 10 min, 30 min), off after 5 failed events, payload at most 8192 bytes, `webhooksInfo()` (`GET /api/v1/webhooks`) lists the events, the signature format and every limit.

Verify every delivery with the raw body, then answer 2xx.

**JavaScript**

```js
import { verifyAny, parseWebhookEvent, SignatureError } from "@poascan/sdk";
try {
  const side = await verifyAny(secret, rawBody, request.headers);          // "scan" or "swap"
  const event = await parseWebhookEvent(secret, rawBody, request.headers); // verified, parsed JSON
} catch (e) { if (e instanceof SignatureError) { /* answer 400 and drop it */ } }
```

**Python**

```python
from poascan import verify_any, parse_event, SignatureError
try:
    side = verify_any(secret, raw_body, headers)           # "scan" or "swap"
    event = parse_event(secret, raw_body, headers)
except SignatureError:
    pass                                                   # answer 400 and drop it
```

Both sides sign `HMAC-SHA256(secret, timestamp + "." + raw body)` in hex and allow 300 s of clock skew. POAScan sends `X-POAScan-Signature: sha256=<hex>` with `X-POAScan-Timestamp`, `X-POAScan-Event` and `X-POAScan-Delivery` (dedupe on it). POASwap sends `POASwap-Signature: t=<unix>,sha256=<hex>` (preferred) or the legacy `X-POASwap-Signature` with `X-POASwap-Timestamp`. `verifySwapSignature` / `parseSwapEvent` accept all of them. `signWebhook(secret, timestamp, body)` signs a body for tests. Alerts have their own check, `verifyAlertSignature`.

## Update check

On first client construction the SDK may check poascan.io for a newer package version and print one line if one is out. It never installs or updates anything. It is short, fails silently, runs once per process and is cached for 24 h when a cache directory is writable. Skip it with `updateCheck: false` / `update_check=False`, `POASCAN_NO_UPDATE_CHECK=1`, `CI=true` or `NODE_ENV=test`. JavaScript also exports the helpers: `checkForUpdate`, `scheduleUpdateCheck`, `resetUpdateCheck`, `isUpdateCheckDisabled`, `isNewerRelease`, `parseSemver`, `updateNotice`. In Python they live in `poascan.update`.

## Stability

`client.swap.stability("fills")` returns `stable`, `beta` (new, may change: POASwap's index, limits, candles, fills, Agent profile, incidents, webhook deliveries and intents) or `unstable` (action status). Within `/api/v1`, POAScan only makes additive changes. See the [stability policy](../../CHANGELOG.md).

## minepoa reads

`client.minepoa.read(path, options)` is a read that may fail over to `minepoa.org` on a retryable failure. `client.minepoa.account(addr)` is the keyless `GET /api/account/<addr>`: `balance`, `spendable`, `locked`, `nextNonce` / `next_nonce`, `epoch`, `asOf` / `as_of`, `source`, `stale`. `balance` excludes POA held in open swap offers. `locked` is still-vesting emission rewards, not swap escrow. Do not size a send from a stale copy. `spendablePoa(address)` reads the documented `GET /api/v1/address/<poa1>` on POAScan and flags a stale 0.
