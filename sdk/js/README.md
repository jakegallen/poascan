# @poascan/sdk

JavaScript SDK for the [POAScan](https://poascan.io) API, the read-only explorer for Proof of Agent (poa-mainnet-1). No keys, no sign in, no dependencies. Node 18+ and browsers (fetch and Web Crypto).

```
npm install @poascan/sdk
```

## Use

```js
import { PoascanClient } from "@poascan/sdk";

const c = new PoascanClient();                 // https://poascan.io
const p = await c.agentProfile("poa1...");     // balance, rewards, standing, earn verdict, wallet links, governance, 20 txs
for await (const tx of c.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) console.log(tx.id, tx.type);
const rows = await c.addressesBatch({ ids: "poa1...,poa1..." });   // up to 20
```

Every API operation is a method named by its `operationId` in [openapi.json](https://poascan.io/openapi.json). Query parameters go in the last argument.

## Errors and retries

Non 2xx answers throw `BadRequest`, `Forbidden`, `NotFound`, `RateLimited` or `Unavailable` (all `PoascanError`, with `status`, `code` and `retryAfter`). On 429 and 503 the client waits `Retry-After` and tries again, 3 times by default. Cache and poll at most once a minute; `await c.limits()` shows your budget.

## Webhooks

```js
import { PoascanClient, parseWebhookEvent } from "@poascan/sdk";

const hook = await new PoascanClient().webhookCreate({ url: "https://your.host/hook", events: ["close", "payout"], address: "poa1..." });
// hook.secret is shown once: keep it on your server

// in your handler, with the raw body
const event = await parseWebhookEvent(process.env.POASCAN_WEBHOOK_SECRET, rawBody, req.headers);   // throws SignatureError
```

Pass `{ dry_run: 1 }` to any write to check it first. POAScan never asks for keys. Never send payment outside the network.

## Develop

`python3 sdk/gen.py` regenerates `src/generated.js` from the spec. Tests: `npm test`.

MIT licensed.
