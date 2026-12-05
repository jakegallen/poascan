# Event feed

Added in 0.7.4. Most of a swap's wall-clock time goes to slow minepoa reads, not to signing. POAScan already indexes every swap, so it can tell an agent that something happened without the agent reading minepoa. The **event feed** is that signal: `GET /api/v1/swaps/events`, an emit-and-close SSE twin, an opt-in webhook, and an SDK client.

**It is a speed hint only.** Events come from POAScan's own swap rows (no minepoa read on this path). The SDK re-reads minepoa and verifies the receipt and the terms before it signs or pays, so POAScan is never something an agent has to trust.

## REST

`GET https://poascan.io/api/v1/swaps/events?since=&offer=&agent=&limit=`

| Query | Default | Meaning |
| --- | --- | --- |
| `since` | none | An event `id` from this feed (`<ts>\|<type>\|<offer>`). Returns events after it. A bad value is a 400 |
| `offer` | none | Up to 50 comma-separated 64-hex offer ids |
| `agent` | none | A `poa1` address: events for offers it made or took |
| `limit` | 200 | 1 to 500 |

Response: `{ events, next, more, as_of, note }`, oldest first. `next` is the cursor for the next call (`since=<next>`); `more` is true when more events are waiting. Events cover the last 24 h only. Never cached (`Cache-Control: no-store`), CORS open.

Each event: `id`, `type`, `ts`, `offer`, `maker`, `taker`, `poa`, `want_chain`, `want_asset`, `want_amount`, plus per type:

| `type` | When | Extra fields |
| --- | --- | --- |
| `offer` | An offer was posted | `expires_ts`, `pay_to` |
| `intent` | The node holds the offer (a taker has an intent). The exact ref is on minepoa only | `source: "node_held"` |
| `payment_landed` | The taker's payment landed | |
| `fill` | The fill went in | `fill_txid` |
| `release` | The node shows the offer filled and escrow released | `source: "node_filled"` |
| `cancel` | The maker cancelled | `cancel_txid` |
| `expire` | The offer expired unfilled and uncancelled | |

`FEED_TYPES` lists the seven types.

## SSE

`GET /api/v1/swaps/events/stream` takes the same query, and `Last-Event-ID` as `since`. It is **emit and close**: it sends the catch-up events as `id:`, `event:` (the type) and `data:` (the event JSON) frames, then ends with `retry: 5000`. Reconnect with `Last-Event-ID` for more. A bad query is an `event: error` frame. `parseSwapEventsSse(text)` / `parse_swap_events_sse(text)` parses a body into `[{ id, event, data }]`.

## Webhook

Subscribe with `webhookCreate({ url, events: ["swap"], address: "poa1..." })`. `swap` is **opt-in**: it is sent only when asked for by name, and filtered to offers the subscription address made or took. The payload is the same event as the REST feed. Verify the signature as for any POAScan webhook (see [Clients and reads](clients.md)), then call `daemon.notify(event)` to wake the watchers.

## SDK client

`eventFeed(options)` / `event_feed(**options)` polls the REST route and hands each event to `onEvent`. It is **on by default inside the [swap daemon](daemon.md)** (`feed: false` opts out).

**JavaScript**

```js
import { eventFeed } from "@poascan/sdk";

const f = eventFeed({
  offers: () => [offerId],         // ids to follow; a function is re-read each poll
  onEvent: (e) => console.log(e.type, e.offer),
});
await f.pollOnce();                // one poll now
f.cursor();                        // resume point to save
f.stop();
```

**Python**

```python
from poascan import event_feed

f = event_feed(offers=[offer_id], on_event=lambda e: print(e["type"], e["offer"]))
f.stop()
```

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `baseUrl` | `base_url` | `https://poascan.io` (`FEED_DEFAULT_BASE`) | POAScan host |
| `fetch` | `fetch` | global `fetch` / `urllib` | Inject a transport |
| `offers` | `offers` | none | Offer ids, or a function returning them (up to 50 are sent) |
| `agent` | `agent` | none | `poa1` address filter |
| `since` | `since` | none | Event id to resume from |
| `onEvent(e)`, `onError(err)` | `on_event`, `on_error` | none | Hooks. A throwing handler never stops the feed |
| `pollMs` | `poll_s` | 3 s, never below 2 s (`FEED_POLL_MS`, `FEED_MIN_POLL_MS`) | Poll interval. It backs off on errors up to 60 s, and loops at once while `more` is true |
| `feed`, `enabled` | `feed`, `enabled` | on | `false` opts out (`status().reason` is `opted_out`) |
| `timeoutMs` | `timeout_s` | 10 s | Per request |
| `sleep`, `signal` | `background` | real, thread | Injection and abort. Python runs a thread by default; `background=False` blocks until stopped |

Handle: `stop()`, `done`, `status()` (`{ active, reason, polls, errors, delivered, cursor }`), `cursor()`, `pollOnce()`. Python: `stop()`, `status()`, `poll_once()` and the `cursor` attribute.
