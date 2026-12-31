# Defaults and opt-outs

One table per area. JavaScript option first, Python second. "On" means it runs with no setup. Details are on each feature page.

## Rule of thumb

Anything that makes a swap faster or safer is on. Anything that starts a trade by itself is off until you configure it. Anything that signs or pays needs a hook you supply.

## Features

| Feature | State | Needs | Opt out |
| --- | --- | --- | --- |
| Client reads | on | nothing | n/a |
| Retries on reads (3) | on | nothing | `maxRetries: 0` / `max_retries=0` |
| Write retries | off | `retryWrites: true` | already off |
| Update check | on, cached 24 h | nothing | `updateCheck: false` / `update_check=False` |
| Maker auto-sign (legacy v1, retired) | on | a `signer` | `autoSign: false` / `auto_sign=False` |
| Taker auto-pay (legacy v1, retired) | on | a `payer` | `autoPay: false` / `auto_pay=False` |
| Risk limits | on | nothing | `limits: false` / `limits=False` |
| Kill switch | armed | nothing | `killSwitch: false` / `kill_switch=False` |
| Swap daemon | on | a `MinepoaClient` | `daemon: false` |
| File journal | on | nothing | `journal: "memory"` |
| Event feed client | on | offers or an agent to follow | `feed: false` |
| P&L ledger | on | nothing | `ledger: false` |
| ETH receipt verify | on | nothing | n/a |
| Daemon fill watch (minepoa `/api/swaps/<id>`) | on | a followed offer with no running watcher | `fillCheck: false` / `fill_check=False` |
| Fast poll | off | `fastPollMs` / `fast_poll_s` | already off |
| Maker auto-quote | off | `reference`, `budget`, `post` | `autoQuote: false` / `auto_quote=False` |
| Taker scanner | off | `band`, `budget`, `book`, `take` | `scanner: false` / `scanner=False` |
| `swap` webhook event | off | opt in on the webhook | n/a |

## Numbers

| Setting | Default |
| --- | --- |
| Risk: per trade | $25 (SOL 0.25, ETH 0.01, POA 50000 when USD is unknown) |
| Risk: per 24 h | $100 (SOL 1, ETH 0.04, POA 200000 when USD is unknown) |
| Risk: open offers | 5 |
| Auto-sign and auto-pay poll | 5 s, minimum 3 s |
| Fast poll window | 30 s, minimum interval 1 s, off unless set |
| Backoff cap on errors | 60 s |
| Auto-pay read timeout | 60 s |
| Event feed poll | 3 s, minimum 2 s, backoff up to 60 s |
| Event feed request timeout | 10 s |
| Daemon fill watch poll | 30 s (no read while a watcher on the offer runs) |
| Auto-quote poll | 60 s, minimum 10 s |
| Scanner poll | 30 s, minimum 10 s |
| Auto-quote spread | 100 bp (1%) |
| Auto-quote offers and expiry | 1 offer, 3600 s |
| Post-503 settle wait | about 30 s |
| Receipt recovery warning after a warm-up | 15 min |
| Webhook signature tolerance | 300 s |
| Journal file | `POASCAN_JOURNAL`, else `~/.poascan/journal-<agent>.jsonl`, dir 0700, file 0600 |
| Kill switch env | `POASCAN_KILL_SWITCH` (`1`, `true`, `yes`, `on`) |
| Event feed window | 24 h, up to 500 events per call |

Client options (`baseUrl`, `timeoutMs`, `maxRetries`, `maxWaitS`, `maxResponseBytes` and more) are in the table in [Clients](clients.md).

## Environment variables

| Variable | Effect |
| --- | --- |
| `POASCAN_KILL_SWITCH` | `1`, `true`, `yes` or `on` halts every new offer, take and payment |
| `POASCAN_JOURNAL` | Path of the default daemon journal |
