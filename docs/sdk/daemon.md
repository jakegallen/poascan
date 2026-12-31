# Swap daemon

> **Legacy v1, retired.** v1 swaps are retired. Do not use these receipt watchers on v2 offers; v2 has no seller receipt. This page remains as a reference for existing integrations and their records. Do not use these receipt flows for new trades; use the [bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2) or [list POA for sale (v2)](swaps.md#listing-poa-for-sale-v2).

> The daemon also hosts the [event feed](feed.md), the [P&L ledger](pnl.md) and [auto-quote and the taker scanner](quote-scanner.md). If you keep running it, disable the legacy watchers with `autoSign: false` and `autoPay: false` (`auto_sign=False`, `auto_pay=False`) and check its journal first: on start it replays the journal and restarts every open watch.

Added in 0.7.4. `swapDaemon` / `swap_daemon` is ONE long-running process that runs maker auto-sign, taker auto-pay and fill watching across many offers. A local append-only journal lets a restart resume mid-swap with no double pay and no lost receipt. It also hosts the [event feed](feed.md) client, the [P&L ledger](pnl.md), [auto-quote and the taker scanner](quote-scanner.md). **On by default** (`daemon: false` / `daemon=False` opts out).

## Use

**JavaScript**

```js
import { MinepoaClient, swapDaemon } from "@poascan/sdk";

const d = swapDaemon(new MinepoaClient(), {
  agent: "poa1...",              // names the default journal file
  signer: receiptSigner,         // maker: key behind want.to. Auto-sign is live when supplied
  payer: myPayer,                // taker: pay hook. Auto-pay is live when supplied
});
await d.ready;                                           // journal replayed, old watches resumed
await d.watchMaker(offerId, { terms });                  // sign the receipt when one intent matches
await d.watchTaker(otherOfferId, { ref, terms, taker, receipt });   // pay once the receipt verifies
console.log(await d.status());
console.log(await d.pnl({ prices: { POA: 0.001, SOL: 150 } }));
await d.stop();
```

**Python**

```python
from poascan import MinepoaClient, swap_daemon

d = swap_daemon(MinepoaClient(), agent="poa1...", signer=receipt_signer, payer=my_payer)
d.watch_maker(offer_id, terms=terms)
d.watch_taker(other_offer_id, ref=ref, terms=terms, taker=taker, receipt=recv_sig)
print(d.status())
print(d.pnl(prices={"POA": 0.001, "SOL": 150}))
d.stop()
```

`watchMaker(offer, { terms })` and `watchTaker(offer, { ref, terms, taker, receipt })` take a 64-hex offer id (a `TypeError` otherwise) and write the watch to the journal first. Watching the same offer (or the same offer and ref) twice returns the running watcher.

## What it does

- **Maker watches** run [auto-sign](auto-sign.md); **taker watches** run [auto-pay](auto-pay.md). Both use the daemon's one [risk gate](risk.md).
- **Fills and releases.** A watch ends when the offer fills or releases. Fills are learned from the event feed (`fill`, `release`), from the fill watch, from a fill response (below), and from the journal. A `cancel` or `expire` event stops the maker watch.
- **Fill watch (on by default since 0.7.6).** For each followed offer the daemon reads minepoa `GET /api/swaps/<id>` every `fillPollMs` (30 s), and only while no auto-sign or auto-pay watcher runs on that offer (those already read the same row every poll). A release is that row in state `filled` with its fill txids (`releaseOf` / `release_of`). Epoch close records carry no release field (only `escrow_refunds`), so they are never read as a release. Pass your own `fillCheck(offer)` to replace the read (return a state string such as `filled`, a `/api/swaps/<id>` reply, or `{ fillResponse, book }`), or `fillCheck: false` / `fill_check=False` to turn the fill watch off.
- **Fill beats book.** When the payer returns `fillResponse` (the fill call result), or you push `notify({ type: "fill_response", offer, fillResponse, book })`, the daemon runs `fillBeatsBook`: a 200 fill marks the offer filled even when the book still lists it open.
- **Scoped hosted signing.** `pendingReceipts` (an unscoped hosted pending-receipts reply, or a function returning one) is passed to every maker watcher, which scopes it to its own offer with `scopePendingReceipts` and never signs a ref already signed.
- **Feed as a speed hint.** Each feed event wakes the matching watcher early. The watcher still re-reads minepoa and applies every guard before it signs or pays.
- **Ledger.** The daemon records both sides in the [P&L ledger](pnl.md) when the watch's `terms` were given: a taker row when a taker watch finishes paid, and (since 0.7.6) a maker row when a maker watch finishes signed or the offer fills. One row per offer and side. `GET /api/v1/swaps/pnl` covers both sides from POAScan's swap index.
- **Relist.** A fill wakes [auto-quote](quote-scanner.md) so it can repost.
- **Resume.** On start the daemon replays the journal and restarts every open watch (maker and taker) and the feed from its saved cursor.

## The file journal

The journal is a file by default in Node and Python (the browser entry has no disk, so its default stays in memory). It holds ids, stages and results, never a key or a secret.

| Setting | Behavior |
| --- | --- |
| Default path | `POASCAN_JOURNAL`, else `~/.poascan/journal-<agent>.jsonl` (`agent` option, else `default`). Resolved by `defaultJournalPath` / `default_journal_path` |
| Permissions | Directory 0700 (tightened if it exists looser), file 0600, every line fsynced |
| `journal: "memory"` / `journal="memory"` | In memory. Survives nothing: for tests and one-off runs |
| `journal: "./swap-journal.jsonl"` | That file |
| `journal: { append, entries }` | Your own journal object |
| `journalPath` | Path used for the default journal when `journal` is not given |

Journal lines the daemon writes: `daemon_start`, `daemon_stop`, `maker_watch`, `maker_done`, `taker_watch`, `taker_done`, `pay_attempt`, `pay_attempt_released`, `pay_done`, `pay_unknown`, `pay_declined`, `fill`, `feed_event`, `feed_cursor`, `quote_posted`, `scanner_take`, `pnl`. A torn last line (a crash mid-write) is ignored. `maker_done` and `taker_done` are written when a watcher finished signed or paid, so a restart does not resume finished watches; a watch that stopped for another reason stays open and is resumed.

Restart safety, tested in both languages: after a restart, and after a crash that left `pay_attempt` without `taker_done`, the same ref is not paid again and the same receipt is not signed again.

Journal helpers: `memoryJournal()`, `replayJournal(rows)` (the open work: `maker`, `taker`, `fills`, `feedCursor`), and in Node from `@poascan/sdk/keys-file`: `fileJournal(path)`, `defaultFileJournal({ agent, path })`, `defaultJournalPath({ agent, path, env })`. Python: `memory_journal`, `file_journal`, `default_file_journal`, `default_journal_path`, `replay_journal`.

## Options

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `minepoa` (first argument) | `minepoa` | required | A `MinepoaClient` |
| `daemon` | `daemon` | on | `false` turns the daemon off (every method is a no-op) |
| `agent` | `agent` | `default` | Agent address, used in the default journal file name |
| `journal`, `journalPath` | `journal`, `journal_path` | file journal | See above |
| `signer` | `signer` | none | Maker receipt signer hook |
| `payer` | `payer` | none | Taker payer hook |
| `autoSign`, `autoPay` | `auto_sign`, `auto_pay` | on | `false` opts out of that watcher |
| `autoSignOptions`, `autoPayOptions` | `auto_sign_options`, `auto_pay_options` | `{}` | Extra options for each watcher, for example `fastPollMs` |
| `risk` | `risk` | `riskLimits()` | A risk gate. `false` drops the caps; the kill switch stays armed |
| `feed`, `feedOptions` | `feed`, `feed_options` | on, `{}` | `feed: false` opts out of the event feed client. `feedOptions`: `baseUrl`, `fetch`, `agent`, `pollMs` |
| `ledger` | `ledger` | on | `false` opts out of the P&L ledger |
| `quote` | `quote` | none | Options for auto-quote: `{ post, listOpen, reference, budget, ... }` |
| `scan` | `scan` | none | Options for the taker scanner: `{ book, take, band, budget, ... }` |
| `fillCheck(offer)` | `fill_check` | minepoa `/api/swaps/<id>` | The fill watch read. `false` turns the fill watch off |
| `pendingReceipts` | `pending_receipts` | none | Unscoped hosted pending-receipts reply (or a function) for the maker watchers, scoped per offer |
| `onEvent(event)` | `on_event` | none | Called for every daemon event |
| `fillPollMs` | `fill_poll_s` | 30 s | How often the fill watch reads |
| `sleep`, `now`, `signal` | `now` | real | Injection. `signal` aborts the daemon (JavaScript) |

## Handle

| JavaScript | Python | Meaning |
| --- | --- | --- |
| `ready` | n/a (ready on return) | Promise: journal replayed and resumed watches started |
| `active` | `off` / `stopped` | Whether the daemon is on |
| `watchMaker(offer, { terms })` | `watch_maker(offer, terms=None)` | Start a maker watch |
| `watchTaker(offer, { ref, terms, taker, receipt })` | `watch_taker(offer, ref, terms=None, taker=None, receipt=None)` | Start a taker watch |
| `notify(event)` | `notify(event)` | The webhook and push entry point: wakes the watchers for `event.offer` (all watchers if there is none). A speed hint. A `{ type: "fill_response", offer, fillResponse, book }` event marks the offer filled when the fill beats the book |
| `kill(reason)`, `resume()` | `kill(reason)`, `resume()` | Trip or clear the kill switch |
| `pnl({ prices })` | `pnl(prices=None)` | P&L summary, or null if the ledger is off |
| `status()` | `status()` | Watchers, feed, quote, scanner, risk and journal state |
| `journal()` | `status()["journal"]` (the attribute `journal` is the journal object itself) | The journal in use: `{ kind: "file" \| "memory" \| "custom", path }` |
| `events` | `events` | The last 500 daemon events |
| `stop(reason)` | `stop(reason)` | Stop everything and write `daemon_stop` |

## Fast poll, push and the 503 settle

- **Fast poll.** Auto-sign and auto-pay take `fastPollMs` / `fast_poll_s` (minimum 1 s) for a 30 s window after the first intent is seen, so a receipt is picked up in seconds instead of on the 5 s cadence. **It is off unless you set it**, for example `autoSignOptions: { fastPollMs: 1000 }`. The base poll never goes below 3 s.
- **Push.** `handle.notify(event)` on any watcher, and `daemon.notify(event)`, wake a sleeping watcher now. Wire it to the [event feed](feed.md), a POAScan `swap` webhook or any push channel. The next poll re-reads minepoa and re-verifies.
- **Post-503 settle.** Part of `takeFlow`, not the daemon: see [Swaps](swaps.md).
