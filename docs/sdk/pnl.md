# P&L ledger

Added in 0.7.4. Two views of the same numbers: a **local ledger** in the SDK, and a **POAScan route** that computes it from the swap index.

Conventions: the maker sells POA and receives the other asset; the taker buys POA and pays the other asset. The 1% fee (`FEE_BP_DEFAULT` = 100 bp) is paid by the taker, in POA. All POA are whole POA.

## Local ledger

`pnlLedger({ journal, feeBp, now })` / `pnl_ledger(journal, fee_bp, now)` keeps one row per swap in a journal. It is **on by default inside the [swap daemon](daemon.md)** (`ledger: false` opts out). It is local, append-only and uses no network.

**JavaScript**

```js
import { pnlLedger, memoryJournal } from "@poascan/sdk";

const ledger = pnlLedger({ journal: memoryJournal() });
await ledger.record({ offer: offerId, side: "taker", poa: 1000, asset: "SOL", amount: 0.00003 });
console.log(await ledger.summary({ prices: { POA: 0.001, SOL: 150 } }));
// { swaps, makerSwaps, takerSwaps, net: { POA, SOL }, feesPoa, profitUsd }
```

**Python**

```python
from poascan import pnl_ledger, memory_journal

ledger = pnl_ledger(memory_journal())
ledger.record({"offer": offer_id, "side": "taker", "poa": 1000, "asset": "SOL", "amount": 0.00003})
print(ledger.summary({"POA": 0.001, "SOL": 150}))
```

| Function | Meaning |
| --- | --- |
| `pnlRow(trade, { feeBp, now })` | Normalize one swap `{ offer, side: "maker" \| "taker", poa, asset, amount, feeBp?, feePoa?, at? }` into a row. Throws on a bad side or non-numeric `poa` or `amount` |
| `pnlSummary(rows, { prices })` | Summarize rows. One row per offer and side is counted. `profitUsd` is the net of every moved asset at the USD prices you pass, or null unless every moved asset has a price. Rounded to micro-USD |
| `pnlLedger({ journal, feeBp, now })` | `record(trade)` (deduped per offer and side: `{ recorded, reason?, row }`), `entries()`, `summary({ prices })`. Rows are loaded from the journal on first use |
| `pnlFromSwaps(swaps, agent, { prices })` | Pure. P&L for one agent from POAScan `/api/v1/swaps` rows (filled only). Returns the summary plus `rows` |

Row fields: `kind: "pnl"`, `offer`, `side`, `asset`, `poa`, `amount`, `feePoa`, `poaDelta` (maker: `-poa`; taker: `poa - fee`), `assetDelta` (maker: `+amount`; taker: `-amount`), `at`.

**What the daemon records.** When the watch's `terms` were given, the daemon records a taker row when a taker watch finishes paid, and (since 0.7.6) a maker row when a maker watch finishes signed or the offer fills. Rows are deduped per offer and side, so a later fill does not add a second maker row.

## `GET /api/v1/swaps/pnl`

`GET https://poascan.io/api/v1/swaps/pnl?address=poa1...&offset=&limit=`

Per-agent P&L from POAScan's own swap index (no upstream read), for offers the address made (maker) or took (taker) that filled. `address` is required (400 otherwise). `limit` is 1 to 100 (default 20), `offset` default 0.

Response: `{ address, swaps, maker_swaps, taker_swaps, fees_poa, net, profit_usd, rows, total }`.

- `net`: net per asset, `{ POA: ..., SOL: ... }`.
- `profit_usd`: running profit in USD, each moved asset valued at the fill's recorded USD price when it has one, else the current reference. Null when a moved asset has no USD price, or there are no fills.
- `rows` (newest first): `{ offer, side, poa, asset, amount, fee_poa, ts, usd, running_usd }`.

The same numbers show as a P&L card on the Agent page Swaps tab on poascan.io.
