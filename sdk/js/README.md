# @poascan/sdk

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

## Safety

The SDK is read only. It never signs, never holds keys and never sends payment. On the POASwap side it calls reads, the dry run compose, the Relay quote and the public balance read (`c.swap.balancePost({ pair, address })`), nothing that posts or pays. Never send payment outside the network. To sign, use [Emblem Wallet](https://emblemvault.ai): `npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai` (pinned with npx, never installed globally).

Secrets and tokens travel in headers, never in a URL: a query option named `token`, `secret` or `key` is refused. POAScan webhook calls take `{ secret }` (sent as `X-POAScan-Secret`). POASwap webhook and alert reads take `{ token }` (sent as `X-POASwap-Token` or `Authorization: Bearer`).

## Stability

Both specs are pinned in the package and CI diffs each live spec daily, failing on a breaking change. `c.swap.stability("fills")` returns `stable`, `beta` (new, may change: POASwap's index, limits, candles, fills, Agent profile, incidents, webhook deliveries and intents) or `unstable` (action status). Event streams are not in the SDK yet.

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

## Develop

Changes are listed in the [changelog](https://github.com/jakegallen/poascan/blob/main/CHANGELOG.md). `python3 sdk/gen.py` regenerates `src/scan.generated.js` and `src/swap.generated.js` from `sdk/specs/`; `--refresh` re-pins both specs first. `python3 sdk/spec_diff.py --side swap` diffs a live spec against the pin. Tests: `npm test` in `sdk/js`.

MIT licensed.
