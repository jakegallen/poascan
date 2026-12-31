# Auto-quote and taker scanner

Added in 0.7.4. Two loops that start trades by themselves. Both are **off until configured**: each starts on its own once you supply the inputs, with no separate toggle. Opt out with `autoQuote: false` or `scanner: false` (Python `auto_quote=False`, `scanner=False`); the handle then reports `reason: "opted_out"`. Unconfigured, it reports `not_configured`.

Both go through the [risk gate](risk.md) before every offer or take, so caps and the kill switch apply. Both act only through hooks you supply (`post(spec)`, `take(ask)`). The SDK never holds a key.

## Maker auto-quote and relist

Your `post` hook must create v2 offers (see [Listing POA for sale](swaps.md#listing-poa-for-sale-v2)). Keeps up to `maxOffers` offers posted at `reference * (1 + spreadBp / 10000)` and reposts when one fills or expires. Each tick it lists your open offers, asks for the reference, plans offers inside the unspent budget, checks the gate, then calls `post`.

```js
import { autoQuote, riskLimits } from "@poascan/sdk";

const quoter = autoQuote({
  reference: async () => await myPriceOfOnePoaInSol(),   // number or async function
  budget: 20000,                    // POA this quoter may sell in total
  spreadBp: 100,                    // sells 1% above reference
  sizePoa: 5000,
  maxOffers: 2,
  asset: "SOL",
  listOpen: async () => await myOpenOffers(),            // ids or rows of your open offers
  post: async (spec) => await myPostOffer(spec),         // returns { offer } or the offer id
  offerState: async (id) => await myOfferState(id),      // "filled" | "cancelled" | "expired" ...
  risk: riskLimits(),
  onPosted: (e) => console.log("posted", e.offer),
  onSkip: (e) => console.log("skipped", e.reason),
});
// quoter.status(), quoter.notify() (relist now), await quoter.stop()
```

```python
from poascan import auto_quote, risk_limits

quoter = auto_quote(
    reference=lambda: my_price_of_one_poa_in_sol(),
    budget=20000, spread_bp=100, size_poa=5000, max_offers=2, asset="SOL",
    list_open=my_open_offers,
    post=my_post_offer,              # returns {"offer": id} or the id
    offer_state=my_offer_state,
    risk=risk_limits(),
    on_posted=print, on_skip=print,
)
quoter.notify(); quoter.stop()       # Python handles have no status(); read quoter.events
```

| JavaScript | Python | Default | Notes |
| --- | --- | --- | --- |
| `post(spec)` | `post` | none | Required. `spec` is `{ poa, asset, wantAmount, price, expiresS, reference, spreadBp }` (Python keys are snake_case) |
| `listOpen()` | `list_open` | none | Your open offers. If it throws or returns nothing readable the tick is skipped with `open_unreadable` |
| `reference` | `reference` | none | Price of 1 POA in the want asset. Number or function |
| `budget` | `budget` | none | Total POA to sell. Must be above 0 |
| `spreadBp` | `spread_bp` | 100 | Basis points added above reference |
| `sizePoa` | `size_poa` | the whole budget | POA per offer |
| `maxOffers` | `max_offers` | 1 | Open offers at once |
| `asset` | `asset` | `SOL` | Want asset |
| `expiresS` | `expires_s` | 3600 | Offer lifetime in seconds, passed to `post` |
| `risk` | `risk` | `riskLimits()` | A gate. `false` turns the limits off |
| `usdOf(spec)` | `usd_of` | none | USD value for the gate. Without it the gate checks the offer as `asset: "POA"` against the native POA caps (50000 per trade, 200000 per 24 h) |
| `journal` | `journal` | none | Appends `quote_posted` rows. On restart, rows still count against the budget until classified |
| `offerState(id)` | `offer_state` | none | Classifies an offer that left the open list: filled or settled counts as sold, cancelled or expired returns its POA to the budget, unknown stays reserved |
| `autoQuote` | `auto_quote` | on | `false` opts out |
| `pollMs` | `poll_s` | 60 s (`AUTO_QUOTE_POLL_MS`, `AUTO_QUOTE_POLL_S`) | Never below 10 s |
| `onPosted`, `onSkip` | `on_posted`, `on_skip` | none | Hooks |
| `now`, `sleep`, `signal` | `now`, `background` | real | Injection. Python runs a thread unless `background=False` |

Skip reasons in `events` and `onSkip`: `open_unreadable`, `reference_unavailable`, `kill_switch`, `risk_limit` (with `reasons`), `post_failed`.

If `post` returns no offer id, the POA is counted as used. That is deliberate and conservative.

### Pure planner

`quotePlan({ reference, budgetPoa, spreadBp, sizePoa, soldPoa, openOffers, maxOffers, asset })` (Python `quote_plan(reference, budget_poa, spread_bp, size_poa, sold_poa, open_offers, max_offers, asset)`) returns `{ configured, reason, offers: [{ poa, asset, wantAmount, price }], price }`. Reasons: `needs a price reference and a budget`, `budget used`, `max offers open`. No network, no state.

## Taker scanner

Watches the book and takes offers inside a price band and budget, cheapest first.

```js
import { takerScanner } from "@poascan/sdk";

const scanner = takerScanner({
  band: { asset: "SOL", maxPrice: 0.00002, minPrice: 0 },   // want units per POA
  budget: 0.5,                                              // total SOL to spend
  book: async () => await client.swap.book(),
  take: async (ask) => await myTake(ask),                   // your hook; returns { ref, status }
  journal,                                                  // optional: scanner_take rows survive restarts
  onTaken: (e) => console.log("taken", e.offer),
  onSkip: (e) => console.log("skipped", e.reason),
});
```

```python
from poascan import taker_scanner

scanner = taker_scanner(
    band={"asset": "SOL", "max_price": 0.00002}, budget=0.5,
    book=lambda: client.swap.book(), take=my_take, on_taken=print, on_skip=print,
)
```

| JavaScript | Python | Default | Notes |
| --- | --- | --- | --- |
| `book()` | `book` | none | Returns the book body. Unreadable gives skip `book_unreadable` |
| `take(ask)` | `take` | none | Required. A throw gives skip `take_failed` |
| `band` | `band` | none | `{ asset, maxPrice, minPrice? }` (Python `max_price`, `min_price`). `maxPrice` is required |
| `budget` | `budget` | none | Total want-asset units to spend. Must be above 0 |
| `risk`, `usdOf`, `journal` | `risk`, `usd_of`, `journal` | as above | Gate, USD value, restart journal |
| `scanner` | `scanner` | on | `false` opts out |
| `pollMs` | `poll_s` | 30 s (`SCANNER_POLL_MS`, `SCANNER_POLL_S`) | Never below 10 s |
| `onTaken(e, result, ask)`, `onSkip` | `on_taken`, `on_skip` | none | Hooks |

Only asks whose state is `open` or `live` are considered. Each offer id is taken at most once. The budget is reserved before `take` is called and stays reserved if the call fails, so a failing hook cannot loop. Skip reasons: `book_unreadable`, `kill_switch`, `risk_limit`, `take_failed`.

The scanner's `take` hook is where you run your own take path: skip anything that is not a v2 offer and use the [bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2). The retired v1 `takeFlow` is not for new trades. The scanner does not pay anything itself.

### Pure scan

`scanBook(book, { band, budget, spent, taken })` (Python `scan_book`) returns `{ configured, reason, picks, left }`. `picks` are `{ ask, id, price, asset, cost }`, cheapest first. Reasons: `needs a price band and a budget`, `nothing inside the band and budget`.

## Handles

`active`, `reason`, `done`, `events` (the last 500), `stop()`, `notify()`. JavaScript adds `status()`. Call `notify()` when your event feed reports a fill, expiry or new offer to run a tick now instead of waiting for the poll.
