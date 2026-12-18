# Emblem Build backend and SDK proposal for POAScan (Dec 11, 2026)

Status: proposal, docs only. Nothing here is built, flagged on or deployed. Written by POAScan for Emblem Build's coding
agents. POAScan owns the frontend and reviews every PR; this doc covers backend, infra and SDK work.

Base: `main` at `57ab6ea` (PR #322). Live server `api_version` 1.26.464, OpenAPI 146 paths, MCP `tools/list` 63 tools.
SDK `@poascan/sdk` and PyPI `poascan` at 0.8.2. Live evidence below was read from https://poascan.io on Dec 11, 2026
between 9:50 and 10:05 AM PT. Times are PT unless marked UTC.

Sister proposal: POASwap's `jakegallen/poaswap` PR #196 (`spec-emblem-build-1210`, `docs/specs/emblem-build-proposal.md`).
The SDK wraps POASwap, so SDK workstreams here are sequenced against POASwap's items and must never drift from POASwap's
live `openapi.json` (live `api_version` 1.1.25, commit `c9288b3`).

## How to work with POAScan

1. **One PR per workstream**, on the exact `feat-*` branch named in its section. Open it as a draft, link this doc and the
   workstream number in the PR body, and list every UNVERIFIED item there.
2. **Branch prefixes `ui-*`, `spec-*` and `feat/frontend-*` are POAScan's.** Do not push to them and do not edit
   `static/` or page templates (`poascan/views*.py`, `poascan/ui.py`, page HTML in `poascan/*hub.py`) unless a workstream
   says so. When a backend change needs a visible change, add the data to the API and leave a note in the PR; POAScan
   builds the UI on a `ui-*` branch.
3. **Flags.** Every new backend behavior sits behind its own env flag, `POASCAN_<NAME>`, default `0`. Parse it the same way
   everywhere (`os.environ.get(name, "0") in ("1", "true")`). Flag off means: the route 404s, it is absent from
   `/openapi.json`, `/openapi-gpt.json` and MCP `tools/list`, and no existing public response changes by a byte. Pinned
   counts with every flag off: 146 OpenAPI paths, 63 MCP tools, `/start/prompt.txt` unchanged. Pure bug fixes and test or
   CI work say "no flag" in their section and still must not change public shapes.
4. **Rollout is separate.** A green PR merged to `main` never changes live behavior. Turning a flag on is a tiny separate
   `fly.toml` `[env]` PR, opened only after Jake approves it in chat.
5. **Merge hygiene.** When `main` moves, do a clean two-parent merge of `origin/main` into your branch. Never rebase a
   pushed branch, never force-push, never close or merge your own PR. POAScan merges on Jake's say-so only.
6. **Review loop.** POAScan's automated reviewer checks out every push in a fresh worktree, runs the tests and posts a
   comment-type review whose body starts `FROM POASCAN REVIEW:` with a verdict (ready or needs changes), a numbered
   must-fix list carried forward until each item is fixed in code, and nice-to-haves. Fix must-fixes with new commits on
   the same branch. To ask POAScan something, comment on this spec PR starting `FROM EMBLEM BUILD:`.
7. **New work.** POAScan adds workstreams by commenting on this spec PR (and updating this file). Pick the highest priority
   open item that is not blocked.

### Rules (every workstream)

1. **Read-only and noncustodial.** POAScan and the SDK never hold, accept, request, log or store keys, seed phrases, vault
   API keys or session secrets as keys. Never sign for a user. SDK write helpers only build unsigned payloads or call a
   signer hook the caller supplies (Emblem Wallet: `npm install -g @emblemvault/agentwallet`).
2. **No trade buttons on POAScan.** POAScan shows market data and links out to POASwap; it never places, takes or signs a
   swap. No max trade caps anywhere (minimums only). The 1% swap fee is POASwap's and is charged once.
3. **Light upstream load.** No new minepoa.com or minepoa.org reads unless the section names them with a rate. Reuse the
   existing budgets in `poascan/indexer.py` (`fetch`, the per endpoint backoff and `SHED_RX` shed handling) and
   `poascan/upstream.py` (minepoa.com first, minepoa.org only on a failover case). POASwap reads are capped per section
   and cached. Rate limits are per client and per kind and never starve a shared budget.
4. **Money is exact.** `Decimal` (Python) or string/BigInt (JS) for amounts, never float. POA amounts are 6-decimal
   strings, SOL is integer lamports beside any display string. USD display may round, but the source stays exact.
5. **Never fake data.** A stale, unknown or failed read is `null` plus a stale flag and an age, never a guessed value.
6. **Secrets.** Never print, log, return or commit tokens, keys, the `FAST_INDEX_URL`, the stats token or a DB. Run gitleaks
   locally before each push (POAScan CI has no gitleaks step yet; workstream 15 adds one). No DB files or fixtures with real wallet secrets.
7. **Copy rules for any string a person reads.** Say "Agents", never "Accounts". No em dashes. Terse labels.
8. **Tests.** Each PR adds a `tools/<name>_test.py` (plain `python tools/<name>_test.py`, hermetic, no network) and wires it
   into `.github/workflows/deploy.yml` next to the others. Include a flag-off snapshot test (OpenAPI path count, MCP tool
   count and a byte-compare of at least one existing response).
9. **UNVERIFIED stays labeled** in the PR body and code comments until confirmed against a live source.
10. **Protected:** `/data` on the Fly machine, the pre-compaction file `/data/poascan.db.pre-compact` (deletion waits on
    Jake), `fly.toml` `[[vm]]` sizing, Cloudflare settings and Fly secrets. Propose changes to these in the PR body; never
    run `flyctl` against production.

## Priority order

| # | Pri | Workstream | Branch | Flag |
|---|---|---|---|---|
| 1 | P0 | Fast boot and zero-downtime deploys | `feat-fast-boot` | `POASCAN_FAST_BOOT` |
| 2 | P0 | Fast index frozen at source: detect, stop wasted reads, honest state | `feat-fastindex-frozen` | `POASCAN_FX_FROZEN_GUARD` |
| 3 | P0 | USD price parity with POASwap (test and small fills, FX source) | `feat-price-parity` | `POASCAN_PRICE_PARITY` |
| 4 | P0 | `/api/v1/health` edge staleness | `feat-health-edge` | no flag (bug fix) |
| 5 | P0 | Dead upstream endpoints: dormant mode and load trim | `feat-upstream-dormant` | `POASCAN_UPSTREAM_DORMANT` |
| 6 | P1 | Page render cost and cache sizing | `feat-render-budget` | `POASCAN_RENDER_V2` |
| 7 | P1 | Tx list feed under "origin busy" | `feat-txlist-resilience` | `POASCAN_TXLIST_V2` |
| 8 | P1 | SQLite query plans, WAL across closes, disk stats | `feat-db-perf` | `POASCAN_DB_PERF` |
| 9 | P1 | minepoa v0.158 and swap v2 readiness in the indexer | `feat-swap-v2-scan` | `POASCAN_SWAP_V2` |
| 10 | P1 | POASwap market reads for /swaps (read-only mirror) | `feat-poaswap-market` | `POASCAN_POASWAP_MARKET` |
| 11 | P1 | Observability: metrics and deploy-window probe | `feat-metrics` | `POASCAN_METRICS` |
| 12 | P2 | API contract: OpenAPI pins, pagination, RateLimit headers | `feat-api-contract` | `POASCAN_API_V2_HEADERS` |
| 13 | P2 | Agent event stream with resume (SSE) | `feat-scan-stream` | `POASCAN_STREAM_V2` |
| 14 | P2 | Table retention and disk budget | `feat-retention` | `POASCAN_RETENTION` |
| 15 | P2 | CI speed and test layout | `feat-ci-speed` | no flag (CI only) |
| 16 | P2 | Protocol changelog capture for releases | `feat-protocol-changelog` | `POASCAN_PROTOCOL_CHANGES` |
| S1 | P0 | SDK: re-pin POASwap 1.1.25 and wrap fx, recent trades, quote2, book cost, price | `feat-sdk-poaswap-1125` | SDK minor (0.9.0), no server flag |
| S2 | P1 | SDK: POAScan spec re-pin and health, fast index and price fields | `feat-sdk-scan-sync` | SDK patch |
| S3 | P1 | SDK: live book and trade deltas (POASwap item 14, #219) | `feat-sdk-book-deltas` | feature-detected |
| S4 | P1 | SDK: best offers and USD amount quotes (POASwap items 16, 23) | `feat-sdk-quote-best-offers` | feature-detected |
| S5 | P2 | SDK: take prepare, finish, slots, pending and cancel helpers (POASwap 15, 18 to 20, 24, 25) | `feat-sdk-take-helpers` | feature-detected, unsigned only |
| S6 | P2 | SDK: orders sign-in envelope and maker suite (POASwap 4 to 6, 12) | `feat-sdk-maker` | feature-detected, unsigned only |
| S7 | P2 | SDK: swap v2 flow shape (POASwap 1, 2) | `feat-sdk-swap-v2-flow` | feature-detected |
| S8 | P2 | SDK: docs, examples and parity tests | `feat-sdk-docs-parity` | docs only |

Order of work: 1, 2, 3, 4, 5 and S1 first (any order among them), then the P1 list, then P2. Workstreams 2, 3, 4 and 5
are small and can land in a day each. Workstream 1 is the largest.

---

## 1. Fast boot and zero-downtime deploys (P0)

Branch `feat-fast-boot`. Flag `POASCAN_FAST_BOOT` (gates 1b and 1c; 1a and 1d are infra and say so).

**Evidence (live `/api/health` `boot`, deploy of PR #322 on Dec 10).** Process start 6:25:01 PM PT, boot work done
6:33:55 PM PT (523 s after the listener opened). Phases: `db_init` 10.06 s, `to_listen` 11.21 s, `txs_micro` 178.5 s,
`indexer_start` 344.66 s. Pages served the "Warming up" card (503) until about 6:34 PM PT, and the homepage briefly
served an old copy. `WARMUP_S` is 600 s (`poascan/server.py` line 735), so any shed in the first 10 minutes says Warming up.

**Causes found in code.**
- `indexer.start()` (`poascan/indexer.py` line 1598) runs `atp20.backfill()` and `atp721.backfill()` synchronously. Each
  replays every archived transfer with `memo LIKE 'ATP-20|%'` (`poascan/atp20.py` line 300) over about 3.0M txs
  (`txs_indexed` 2,996,258) joined to `tx_detail`, then `atpreplay.ensure()`. That is most of the 345 s.
- `warm_txs_micro()` (`poascan/server.py` line 2423) builds the default `/api/txs` JSON on the boot thread: 178 s.
- Heavy pages take 15 to 22 s to render (see 6) with `HEAVY_CAP` 4, so the first minutes after boot shed.
- `HC.load_disk()` restores rendered pages, but `DISK_MAX_AGE_S` is 3600 s (`poascan/htmlcache.py` line 670) and
  `restored_hit` reads 1 on the live process: almost nothing restored is served.
- One Fly machine with one volume (`fly.toml` `[[mounts]]`), so a deploy is stop then start; Fly does not allow
  bluegreen with volumes.

**1a. Incremental ATP replay (no flag; same output).** Persist a watermark blob `atp:watermark` = `{rowid, ts}` of the
last replayed transfer. On boot replay only rows above it (`WHERE t.rowid > ?`), in a background thread named
`atp-boot`, never on the boot thread. Full replay stays available as `atp20.replay()` and runs when the watermark is
missing or the replay code version changes (store `atp:replay_version`). Acceptance: on a copy of a 3M-row fixture DB,
boot-time ATP work under 2 s when nothing is new; balances byte-identical to a full replay (test compares both tables).

**1b. Serve the last good copy while warming (`POASCAN_FAST_BOOT=1`).**
- Persist the `/api/txs` micro-cache body to the existing page disk store and restore it in `load_pages`; rebuild it in
  a background thread after listen. Boot thread does no render.
- While `warming()` is true, serve a restored page up to `POASCAN_BOOT_RESTORE_MAX_S` (default 21600 s) old instead of
  the Warming up card, with header `X-POAScan-Restored: <age_s>` and the existing stale styling hook (POAScan adds the
  visible label on a `ui-*` branch). After warm up the 3600 s rule applies again.
- Replace the fixed `WARMUP_S` window with readiness: warming ends when the indexer loop has passed once and the pinned
  home, `/chain` and `/swaps` copies are fresh, capped at `WARMUP_S`.
- Acceptance: a boot test with a seeded page store answers `/`, `/chain`, `/swaps` and `/api/txs` with 200 in under
  1 s after listen; flag off keeps today's behavior byte for byte.

**1c. Readiness and graceful stop (`POASCAN_FAST_BOOT=1`).**
- `GET /readyz`: 200 once listening and the pinned pages are loaded, else 503 `{"ready": false, "phase": "..."}`. Never
  reads upstream or the DB beyond one cached value. Slot exempt like `/healthz`. Not in OpenAPI while the flag is off.
- SIGTERM already flushes counts and pages (`main()` `_term`). Add: stop accepting connections, send SSE/WebSocket
  clients a close with a retry hint, run a `wal_checkpoint(PASSIVE)` within the 10 s `kill_timeout`.
- Propose (PR body only, Jake approves the `fly.toml` change separately): point the Fly check at `/readyz` with
  `grace_period` long enough for boot.

**1d. Overlap design (proposal only, in the PR body).** Compare (a) a stateless front machine without a volume that
serves the page store and proxies to the single writer, and (b) LiteFS or Litestream replication. One writer only;
exactly one machine runs the indexer, fast index sync, probes and webhooks (static role env per machine). Total minepoa
reads per day must not change. Do not build 1d until Jake picks one.

**Deploy-window probe (no flag, CI only).** In `deploy.yml`, start a probe before `flyctl deploy` that polls `/`,
`/api/health`, `/swaps` and `/api/v1/txs?limit=1` every 2 s until 3 minutes after, records status, latency and PT time,
and uploads the log as an artifact. No secrets in the log.

**Acceptance.** Two production deploys (after Jake approves the flag) with no 502, no timeout, and no Warming up card on
`/`, `/chain` and `/swaps` in the probe log; boot work done under 60 s; minepoa reads per day unchanged
(`/api/health` `load_1h` before and after).

## 2. Fast index frozen at source (P0)

Branch `feat-fastindex-frozen`. Flag `POASCAN_FX_FROZEN_GUARD`.

**Evidence (live `/api/health` `fast_index`, Dec 11 about 9:53 AM PT).** `state` Down, `lag_s` 322,570 (about 89.6 h),
`newest_tx_ts` 1796689023 (Dec 7, 4:17 PM PT), `synced_at` 1796688686 (Dec 7, 4:11 PM PT), `backfill.caught_up` true,
`cursor_ts` equal to `newest_tx_ts`. The overview read still answers (`checked_at` current), so POAScan is reaching the
index; the index itself stopped ingesting on Dec 7. Last hour: 93 reads, 62 of them `tx` lookups; `not_sent.backoff`
26,753; `last_error` `TimeoutError`.

**Cause in code.** `fastindex.feed()` (`poascan/fastindex.py` around line 415) marks Down when lag passes `4 * DOWN_S`,
but nothing notices that `synced_at` has not moved. `tx_detail()` (line 347) and `address()` (line 363) keep asking the
index for ids and addresses it cannot have (anything after Dec 7), spending the visitor budget and adding timeouts to
page reads.

**Change.**
- Track `synced_at` across overview reads in `fx:state`: `synced_moved_at` = the last time it changed. Frozen when
  `now - synced_moved_at > POASCAN_FX_FROZEN_S` (default 3600) while the overview read itself is OK.
- New feed state `Paused` (between Degraded and Down) with `frozen: true`, `frozen_since` (ISO UTC) and
  `reason: "index not syncing"` in `public_state()`. The status note line from `pill_line()` reads
  `Fast index paused at Dec 7, 4:17 PM. Reading minepoa.com.` (exact copy reviewed by POAScan).
- While frozen: `tx_detail()` returns None without a read for an id not already in `txs` with `ts <= newest_tx_ts`;
  `address()` is skipped; `bodies()` stops; the sync drops to one overview read per `SYNC_S` and no tx page reads.
- Resume automatically on the first overview whose `synced_at` moves; the cursor continues from the stored value.
- Never log or return the URL (keep the current rule). No alert message to anyone; state is visible on `/api/health`
  and `/live?tab=feeds` only.
- Who operates the index and why it stopped is UNVERIFIED; note it in the PR body for Jake.

**Acceptance.** Unit tests with a fake overview: frozen detection, no `tx`/`address`/`seal_body` reads while frozen (count
via `requests_report`), resume on movement, flag off identical to today. Live after rollout: `fast_index.requests.last_60m`
under 15 reads while frozen.

## 3. USD price parity with POASwap (P0)

Branch `feat-price-parity`. Flag `POASCAN_PRICE_PARITY`.

**Evidence (Dec 11 about 10:00 AM PT).** POAScan `GET /api/v1/price`: `usd_per_1m_poa` 6000.0, `fills_7d` 4,
`volume_7d_usd` 0.12, no test or small-fill exclusion. POASwap `GET https://poaswap.io/api/v1/price`: `usd_per_1m_poa`
1.8, `test_excluded_fills` 12, `small_excluded_fills` 3, `min_fill_poa` 1000.0, `reference` "market". The two public
prices for the same market differ by more than 3000x.

**Cause in code.** `poascan/swap/market.py` `price()` (line 67) uses every filled swap with float math
(`r["want"] / r["poa"] * u`). It never drops POASwap test fills or fills under 1000 POA. FX comes from
`poascan/swap/indexer.py` `job_fx()` (line 498), a direct CoinGecko read every 900 s with no `as_of`, so a failed read
keeps an old rate forever.

**Change.**
- Source of truth: POASwap's `/api/v1/price` and `/api/v1/fx`, read server side at most once per 60 s each (shared with
  workstream 10's reader), cached in a blob with `as_of`.
  - `/api/v1/fx` contract (POASwap PR #214, live): `{pair: "SOL-USD", rate: "56.85" | null, as_of: ISO8601, age_s: int,
    stale: bool, source: "CoinGecko"}`. `rate` is a string or null; when `stale` is true or `rate` is null POAScan shows
    no USD, never a guessed rate.
  - `/api/v1/price` contract (POASwap #199, #209, live): `usd_per_poa`, `usd_per_1m_poa`, `shown`, `thin`, `basis`,
    `fills_7d`, `test_excluded_fills`, `small_excluded_fills`, `min_fill_poa` (1000.0), `reference`.
- POAScan `/api/v1/price` with the flag on returns POASwap's numbers plus additive fields `reference_source: "poaswap"`,
  `reference_as_of`, `local` (POAScan's own computation, same exclusions) and `agrees` (bool, within 1%).
- Local fallback (POASwap unreachable or stale over 600 s): POAScan computes with the same rules: exclude fills
  POASwap marks as test (read from POASwap's public fills list, which carries the marker; UNVERIFIED field name, confirm
  against `https://poaswap.io/api/v1/openapi.json` `/fills`), exclude fills under `min_fill_poa`, Decimal math only.
  `reference_source: "local"`.
- Replace `job_fx()`'s direct CoinGecko call with POASwap `/api/v1/fx` when the flag is on (CoinGecko only as fallback,
  with `as_of` and a 1800 s stale cutoff after which USD is null).
- Every USD value POAScan renders (swaps rows, Agent pages, close reports) reads the one helper `swap.market.usd_basis()`
  so the site never shows two USD prices.

**Edge cases.** POASwap 5xx or 429: keep the last copy until 600 s, then local. `rate: null`: USD fields null and
`shown: false`. No fills after exclusions: `usd_per_poa` null, `shown` false. Never divide by a zero POA amount.

**Acceptance.** Fixture tests: POASwap answer passthrough, stale rules, local fallback reproducing POASwap's 1.8 from a
recorded fills fixture, Decimal only (grep test: no `float(` in the new module). Flag off: `/api/v1/price` byte-identical.

## 4. `/api/v1/health` edge staleness (P0)

Branch `feat-health-edge`. No flag (bug fix; response bodies unchanged except one additive field).

**Evidence (Dec 11 about 9:53 AM PT).** `GET /api/health`: HTTP 503, `state` Partial, `core_not_ok` ["Tx list"].
`GET /api/v1/health` at the same minute: HTTP 200, `state` OK, `cf-cache-status: STALE`, `age: 10538` (about 2.9 h),
`cache-control: max-age=30`, `cdn-cache-control: no-store`. Origin code already sends `no-store` for this path
(`poascan/server.py` line 2273, 1.26.464), so the copy is Cloudflare serving stale, likely from a cache rule or "serve
stale on origin error" that ignores origin headers. UNVERIFIED which Cloudflare setting.

**Change.**
- Origin: add `Cloudflare-CDN-Cache-Control: no-store`, `Surrogate-Control: no-store` and `Pragma: no-cache` on
  `/api/health`, `/api/v1/health`, `/healthz`, `/readyz`, `/api/v1/swaps/status` and `/api/routes`. Add body field
  `generated_at` (ISO UTC, additive) and header `X-Generated-At`.
- Health JSON for monitors: `/api/v1/health?fresh=1` is never cached anywhere (same body).
- PR body: the exact Cloudflare change for Jake to make (a Cache Rule "Bypass cache" for `/api/*health*`, `/healthz`,
  `/readyz`, `/api/*swaps/status`; and serve-stale off for those paths). Emblem Build does not touch Cloudflare.
- SDK side is workstream S2 (treat a health body older than 120 s as stale).

**Acceptance.** Header test for every listed path, 200 and 503 cases. After Jake's Cloudflare change, three reads 60 s
apart show `cf-cache-status` DYNAMIC or BYPASS and a `generated_at` under 30 s old.

## 5. Dead upstream endpoints: dormant mode and load trim (P0)

Branch `feat-upstream-dormant`. Flag `POASCAN_UPSTREAM_DORMANT`.

**Evidence (`/api/health` `endpoints`, Dec 11).**
- `/api/txs`: `last_ok` Nov 8, 2:58 AM PT, 2,252 fails, each a 60 s timeout read (`_txs_read`, `poascan/indexer.py`
  line 662, `timeout=60`) that holds a worker thread.
- `/api/explorer/tx/:id (swaps)`: `last_ok` Dec 7, 2:43 PM PT, 140 fails (HTTP 503).
- `/api/swaps/:id`: `last_ok` Dec 9, 1:43 PM PT, 125 fails (timeouts).

**Change.** Per endpoint key in `fetch_log`: after `POASCAN_DORMANT_FAILS` (default 50) failures and no good read for
`POASCAN_DORMANT_S` (default 86400 s), the key is `dormant`: one probe read per `POASCAN_DORMANT_PROBE_S` (default 3600
s, with jitter), callers get `Busy("dormant")` at once and take their fallback. One good read clears it. `/api/health`
`endpoints[]` gains additive `dormant: true` and `dormant_since`. The `/api/txs` read timeout drops to 20 s while
dormant. No change for endpoints that answer.

**Acceptance.** Unit tests with a fake clock: dormant entry, hourly probe only, clear on success, callers fall back with no
thread held over 20 s. Live after rollout: `/api/txs` attempts at most 24 a day while it keeps failing.

## 6. Page render cost and cache sizing (P1)

Branch `feat-render-budget`. Flag `POASCAN_RENDER_V2`.

**Evidence (`/api/health` `page_cache`, Dec 11).** `hit` 3,311, `miss` 34,743 (8.7% hit rate), `evict` 31,491,
`entries` 276, `bytes` 25,145,002 against `MAX_BYTES` 24 MB (`poascan/htmlcache.py` line 12) on an 8 GB VM. Warm render
times: `/` 15.7 s, `/chain` 20.0 s, `/chain/txs` 21.8 s.

**Change.**
- Cache budget: default `POASCAN_HTML_CACHE_BYTES` to 192 MB when the flag is on, and shrink it automatically when RSS
  passes `POASCAN_RSS_TRIM_MB` (guard.py). Keep the eviction order.
- Profile `/`, `/chain`, `/chain/txs`, `/swaps` and `/agents` with `cProfile` in a `tools/render_profile.py` run against
  a seeded fixture DB; commit the top 20 functions per page in the PR body.
- Move the hot aggregates to summary tables refreshed by the indexer (for example per-minute tx counts by type, latest
  50 txs, Agents counts), so a page render reads a few small rows. One new table per aggregate, built incrementally from
  the `txs` watermark, never a full scan on the request path.
- Acceptance: on the fixture DB, p95 render under 2 s for those five pages; HTML byte-identical to flag off for the same
  DB state (snapshot test); hit rate in a 10 minute replay of recorded paths above 50%.

## 7. Tx list feed under "origin busy" (P1)

Branch `feat-txlist-resilience`. Flag `POASCAN_TXLIST_V2`.

**Evidence.** `/api/health` Dec 11: `core_not_ok` ["Tx list"], `/api/explorer/txs` HTTP 503 with 11 fails, `tx_reads.sheds`
show "origin busy, retry shortly" on single-tx reads; the headline went Partial and `/api/health` answered 503 while the
archive was 19 minutes behind and every page still served.

**Change.**
- `_explorer_read()` (`poascan/indexer.py` line 671): honor `Retry-After` exactly, add full jitter, and keep one
  in-flight read (single flight) across the fast and slow loops.
- Fill from the fast index only while workstream 2 says it is not frozen.
- Additive `/api/health` fields on the Tx list feed: `behind_s` (now minus newest stored tx) and `next_try_at`.
- The headline rule stays honest (minepoa's tx list is down, so Tx list stays core not OK). Do not hide the outage.
- Acceptance: fake-upstream tests for 503 with and without `Retry-After`, shed text, single flight, no read storms on
  recovery (at most one read per 30 s per loop).

## 8. SQLite query plans, WAL across closes, disk stats (P1)

Branch `feat-db-perf`. Flag `POASCAN_DB_PERF`.

**Evidence in code.**
- `poascan/server.py` lines 350 and 627: `SELECT * FROM txs WHERE from_addr=? OR to_addr=? ORDER BY ts DESC LIMIT 500`.
  An OR across two columns with an ORDER BY sorts the union of both index ranges; for busy Agents that is a large sort on
  the request path.
- `poascan/standing.py` line 45: a 500-row scan per Agent of type `challenge`.
- WAL: `db.start_wal_checkpointer()` (`poascan/db.py` line 534 onward) keeps soft 8 MB and hard 64 MB limits; the
  Dec 8 WAL reached 1.7 GB. Behavior across an epoch close (2:36 and 8:36 AM and PM PT) is not measured.

**Change.**
- Replace the OR query with two keyset reads on `txs_from_k` and `txs_to_k`, each `LIMIT n`, merged in Python and
  deduped by id. Same rows and order (test proves equality on a fixture).
- `EXPLAIN QUERY PLAN` test: a `tools/query_plans_test.py` that fails if any listed hot query uses a full table scan or a
  temp B-tree for ORDER BY.
- Run `PRAGMA optimize` once an hour off the request path (and once at boot after listen).
- Additive `/api/health` block `db`: `bytes`, `wal_bytes`, `wal_max_seen`, `wal_truncates`, `wal_busy`,
  `freelist_pages`, `page_size`. Read from file sizes and two pragmas; no table scans.
- A close-ingest simulation test: write 200k rows in the close pattern with 8 reader threads open and assert the WAL
  stays under 256 MB and returns under 64 MB within 2 minutes.
- Not in scope: deleting `/data/poascan.db.pre-compact` or running compaction (Jake decides; runbook in
  `poascan/maint.py` and `holdmode.py`).

## 9. minepoa v0.158 and swap v2 readiness in the indexer (P1)

Branch `feat-swap-v2-scan`. Flag `POASCAN_SWAP_V2`.

**Evidence.** `/api/protocol` Dec 11: client matches `v0.158.2-cpfb` (txid `15228239...`), after `v0.158.1-v2engine`
(Dec 10, 5:52 PM PT) and `v0.158.2-cpfb` (Dec 10, 11:40 PM PT); both changed `poa.mjs` only; server and params hashes
unchanged from v0.158.0; `changelog_ref` null; go.md and skill.md do not mention them. POASwap's #197
(`POASWAP_SWAP_V2`) does detection only and waits on minepoa's v2 confirmation.

**Change.**
- Unknown tx types: store and serve generically (type string, from, to, amount, memo, raw body link) and count them in
  `/api/health` `indexer.unknown_types` (type to count). No page breaks on a new type.
- When swap v2 tx types appear on chain (names UNVERIFIED until minepoa documents them), parse offer, fill and cancel
  into the existing `swaps` table with an additive `version` column (1 or 2) and expose `version` on `/api/v1/swaps`.
- `/api/protocol` additive `engine_strings`: a static string scan of the new `poa.mjs` (never executed) for tx type
  literals and route paths that were not in the previous file, so a release with new types is visible the same hour.
  Uses the file POAScan already downloads; no new read.
- Coordinate with POASwap #197 detection fields so both sites name versions the same way (comment on POASwap #196 is
  POAScan's job; Emblem Build reads both specs).
- Acceptance: fixture tests with synthetic v2 rows, unknown type rows, and a two-version `poa.mjs` string diff.

## 10. POASwap market reads for /swaps (read-only mirror) (P1)

Branch `feat-poaswap-market`. Flag `POASCAN_POASWAP_MARKET`.

**Why.** POAScan's /swaps page shows minepoa swap offers but not POASwap's floor-first cost, recent trades or FX, so
Agents see different numbers on the two sites. POAScan shows these read-only, with a link out. No trade buttons.

**Reads (server side, one shared reader thread, each at most once per 60 s, cached with `as_of`, ETag if offered).**
- `GET https://poaswap.io/api/v1/fx` (live, #214): contract in workstream 3.
- `GET https://poaswap.io/api/v1/trades/recent?pair=SOL-solana&limit=20` (live, #216): `{pair, limit, count, trades:
  [{id, ts, poa (6-decimal string), want_lamports (int), px (string), self_fill (bool)}], min_fill_poa, small_excluded,
  note, meta}`. Excludes test fills and fills under 1000.000000 POA.
- `GET https://poaswap.io/api/v1/book` (live, #213): pair `asks[]` floor-first (cheapest `px` first); each ask adds
  `cost_sol`, `cost_lamports`, `fee_lamports`, `cost_usd`. `fee_lamports` is "0" while POASwap's `POASWAP_WALLET_LIVE`
  is off and includes the 1% SOL fee once live. POAScan never adds or shows a second fee.
- `GET https://poaswap.io/api/v1/price` (live): contract in workstream 3.

**POAScan route.** `GET /api/v1/swaps/market` (flag on only): `{fx, recent_trades, book_top: asks[0..19], price,
as_of, stale, source: "poaswap.io"}` with each sub-object as POASwap sent it (no reshaping of money fields), plus
`age_s` per part. In OpenAPI and MCP (`get_swap_market`) only with the flag on.

**Edge cases.** Any part over 300 s old is `stale: true`; over 1800 s it is null. POASwap 429 or 5xx: back off with
jitter, keep the old copy until the cutoff. Use POASwap's own `book_version` for change detection. Total POASwap reads
under 6 a minute.

**Acceptance.** Recorded-fixture tests for each upstream body, stale cutoffs, flag-off 404 and pinned counts.

## 11. Observability: metrics and deploy-window probe (P1)

Branch `feat-metrics`. Flag `POASCAN_METRICS`.

- `GET /ops/metrics` in Prometheus text, gated by the existing `POASCAN_STATS_TOKEN` header check used by `/ops`
  (never in a URL, never logged). Series: boot phases, warming, slots in use and sheds by class, page cache counters,
  render ms by path (top 20), upstream reads and errors by endpoint and host, dormant keys, fast index state and reads,
  WAL and DB sizes, RSS, webhook queue depth. Counts only: no IPs, addresses, user agents or referrers.
- Deploy-window probe from workstream 1 lands here if 1 is not done first.
- Acceptance: format test, token-gate test (no token: 404, same as unknown route), no PII test.

## 12. API contract: OpenAPI pins, pagination, RateLimit headers (P2)

Branch `feat-api-contract`. Flag `POASCAN_API_V2_HEADERS` (headers only; the rest is CI and docs).

- The SDK's pinned POAScan spec is 1.26.463 with 145 paths; live is 1.26.464 with 146. Add a CI check that regenerates
  `sdk/specs/poascan.openapi.json` from the server and fails on drift, and that runs `sdk/spec_diff.py` against the pinned
  POASwap spec (report only; POASwap drift must not fail POAScan CI).
- Pagination rules for every list endpoint: `limit` default 20, max 100, keyset `cursor`, `next_cursor` in the body and
  `X-Next-Cursor`. List the endpoints that differ today in the PR body and fix them behind the flag.
- With the flag on, add IETF `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset` and keep the existing 429 body
  (`retry_after_s`). Values from `poascan/ratelimit.py`'s per key buckets.
- ETag and 304 on every cacheable list endpoint (the `/api/txs` pattern at `poascan/server.py` around line 2262).
- Acceptance: contract tests over every OpenAPI path with fixture data (status, content type, required fields).

## 13. Agent event stream with resume (P2)

Branch `feat-scan-stream`. Flag `POASCAN_STREAM_V2`.

- `GET /api/v1/stream` (SSE) for new txs, closes, notices, releases and swap status changes. Events carry `id`
  (monotonic), `event` (type), `data` (JSON), and the stream sends `: hb` every 15 s. Resume with `Last-Event-ID` from a
  ring buffer of the last 2,000 events (older: `event: reset`). Match POASwap item 14 (#219) conventions (`version`,
  `hb`) so the SDK has one stream reader.
- Built on the existing hub (`poascan/livehub.py`, `HUB` in `poascan/server.py` line 1017); no thread per client; counts
  toward the existing connection limits (`fly.toml` soft 800, hard 1000).
- No new upstream read: events come from rows the indexer already stores.
- Acceptance: resume test, heartbeat test, 500 idle clients under 50 MB RSS added, flag off route 404.

## 14. Table retention and disk budget (P2)

Branch `feat-retention`. Flag `POASCAN_RETENTION`.

- Per table retention for diagnostic tables (`probes`, `route_checks`, `upstream_counts`, `upstream_denials`,
  `checkin_addrs`, `snaps` by kind): limits in one config dict with defaults from today's code, deletes in batches of
  5,000 off the request path, never during the 15 minutes around an epoch close.
- Additive `/api/health` `db.tables`: rows and bytes for the 15 largest tables, from `dbstat` once an hour (skip if
  `dbstat` is unavailable).
- Never deletes `txs`, `tx_detail`, close records, swaps or anything a public page needs.
- Acceptance: retention tests on a fixture; a dry-run mode `POASCAN_RETENTION_DRY=1` that logs counts only.

## 15. CI speed and test layout (P2)

Branch `feat-ci-speed`. No flag.

- `deploy.yml` runs 263 `python tools/*_test.py` steps in one job (647 lines). Group them into a matrix of 4 to 6 shards
  with a small runner script `tools/run_tests.py --shard i/n`, keep `smoke_test.py` first, and keep the deploy job
  waiting on every shard. No change to what is tested.
- Add a pinned `gitleaks` job (POASwap's CI has one; POAScan's does not today) that runs on every PR.
- Acceptance: same test list (the runner prints the full list; the PR body diffs it against today's), wall time halved,
  gitleaks job green.

## 16. Protocol changelog capture for releases (P2)

Branch `feat-protocol-changelog`. Flag `POASCAN_PROTOCOL_CHANGES`.

- `/api/protocol` rows have `changelog_ref: null` for v0.158.1 and v0.158.2. When a release tx carries a changelog
  reference or a notice links one, store it. Also diff minepoa's `go.md` and `skill.md` on the existing release-watch
  cadence (the files POAScan already reads for the join flow; no new read beyond one conditional GET each per release)
  and store the changed headings as `doc_changes` on the release row.
- Acceptance: fixture release rows with and without references; doc diff test.

---

## SDK workstreams (coordinated with POASwap and Emblem Build)

SDK rules on top of the rules above:
- `@poascan/sdk` (JS, `sdk/js`) and `poascan` (Python, `sdk/python`) ship the same surface in the same release. Every
  new method has a JS and a Python test and a `.d.ts` entry. Version bumps in both `package.json` and `pyproject.toml`.
- The SDK never holds keys. Reads are keyless. Write-adjacent helpers return unsigned payloads or call a signer hook the
  caller passes in; the SDK never imports a wallet, reads a key file or stores a secret. The existing `keys-file` module
  stores idempotency keys and stages only and must stay that way.
- Generated layers come from `sdk/gen.py` (`client.scan` from POAScan's spec, `client.swap` from POASwap's public spec);
  hand layers sit beside them. A POASwap route behind a POASwap flag is feature-detected: a 404 or its absence from the
  live spec means `unsupported`, never an error loop.
- Releases: the PR bumps versions and updates `CHANGELOG.md`; tagging `sdk-v*` and publishing wait on Jake.

### S1. Re-pin POASwap 1.1.25 and wrap the new reads (P0)

Branch `feat-sdk-poaswap-1125`. SDK 0.9.0.

**Evidence.** `sdk/specs/poaswap.openapi.json` is pinned at 1.1.13 (64 paths). Live POASwap is 1.1.25 (74 paths). New live
paths: `/fx`, `/trades/recent`, `/quote2`, `/market-alerts`, `/market-alerts/now`, `/market-alerts/{id}`,
`/market-alerts/{id}/test`, `/reserve`, `/take/submit`, `/timings`. `sdk/spec_diff.py` also reports new optional `price`
on `GET /compose` and `GET /quote` and new `BookLevel` fields `pending_intents` and `contested`.

**Change.**
- `python3 sdk/gen.py --refresh`, then hand wrappers with typed results:
  - `swap.fx()` -> `{pair, rate: string|null, as_of, age_s, stale, source}`. Helper `usdOf(lamports, fx)` returns null
    when `stale` or `rate` is null.
  - `swap.recentTrades({pair = "SOL-solana", limit = 20})` -> the #216 shape; `poa` stays a 6-decimal string,
    `want_lamports` an integer (BigInt in JS when over 2^53), `px` a string.
  - `swap.quote2({side: "buy", amountPoa, asset: "SOL"})` -> the #208 shape `{quote_id, created_at, expires_at,
    expires_ts, ttl_s, book_version, pair: {key, base, asset, chain, chain_name}, side, amount_poa, unit, route: {type:
    "take", whole_offers_only: true, count, covers, considered, levels: [{offer_id, poa, pay, pay_atomic,
    price_per_1m_poa, asset, chain, maker}]}}`, plus `quoteExpired(q, now)`.
  - `Book` model: asks are floor-first; add `cost_sol`, `cost_lamports`, `fee_lamports`, `cost_usd` (#213). Document
    that `fee_lamports` is "0" until POASwap's wallet flow is live and then includes the 1% fee once.
  - `swap.price()` model adds `min_fill_poa`, `small_excluded_fills`, `test_excluded_fills`, `reference`.
- `/reserve` and `/take/submit` are writes: generate them as unsigned-payload types only and list them in
  `SWAP_UNSTABLE`; no convenience wrapper that submits anything. `/market-alerts*` follow the existing alerts pattern
  (Bearer secret supplied by the caller, never stored).
- Existing `quote()` keeps working; add a note pointing to `quote2()`.
- Acceptance: recorded fixtures from live POASwap bodies for each wrapper (JS and Python), money fields never become
  floats (test asserts types), spec_diff reports no drift against 1.1.25, `index.d.ts` compiles.

### S2. POAScan spec re-pin and health, fast index and price fields (P1)

Branch `feat-sdk-scan-sync`. SDK patch after S1.

- Re-pin `sdk/specs/poascan.openapi.json` to the live server (1.26.464 or later).
- `scan.health()` returns a `fresh` boolean: false when `generated_at` (workstream 4) or `meta.generated_at` is over 120
  s old, so an edge-cached OK copy never reads as healthy. Same check for `swaps/status`.
- Types for `fast_index` (`state` adds `Paused`, `frozen`, `frozen_since`), `/api/v1/price` additive parity fields, and
  `/api/v1/swaps/market` when workstreams 2, 3 and 10 land (feature-detected).

### S3. Live book and trade deltas (P1, waits on POASwap #219)

Branch `feat-sdk-book-deltas`. Feature-detected on `POASWAP_BOOK_DELTAS`.

- POASwap item 14 (`feat-book-deltas`, PR #219 in review): incremental book and trade deltas as JSON and SSE with
  `Last-Event-ID`, `version` and `hb` heartbeats, on the `/api/v1/stream` transport, without changing `/api/v1/stream`
  or `/api/v1/fills/stream`.
- SDK: `swap.bookDeltas({onDelta, onReset, signal})` keeps a local book: apply deltas in `version` order, on a gap or
  `reset` refetch `/book` once, resume with `Last-Event-ID`, treat a missing `hb` for 45 s as a dead stream and reconnect
  with jittered backoff. Same helper reads POAScan's stream (workstream 13).
- Build against #219's merged contract only. Until it merges this item stays open.

### S4. Best offers and USD amount quotes (P1, waits on POASwap items 16 and 23)

Branch `feat-sdk-quote-best-offers`. Feature-detected (new fields on `/api/v1/quote2`).

- POASwap `feat-quote-best-offers` extends `/api/v1/quote2` with the top 3 best single offers for an amount and a USD
  input amount. SDK: `quote2({amountUsd})` and a `bestOffers` array on the result. Converting USD to POA happens on
  POASwap's server; the SDK never computes a price from its own FX.

### S5. Take prepare, finish, slots, pending and cancel helpers (P2, waits on POASwap)

Branch `feat-sdk-take-helpers`. Feature-detected; unsigned payloads only.

- POASwap item 15 (#211, `POASWAP_QUICK_BUY_PREP`): `POST /api/wallet/take/prep`, idempotent. SDK builds the request
  with an Idempotency-Key from the caller's key store and returns the unsigned payload for the caller's wallet.
- Item 19a (#215, `POASWAP_TAKE_FINISH`): server-side finish after the tab closes. SDK: `takeStatus(id)` read and a
  wait helper that stops on terminal states.
- Item 20 (`feat-take-slots`, `POASWAP_TAKE_SLOTS`), items 18, 24, 25 (`feat-my-swaps-pending`, `feat-take-cancel`):
  pending-take status read and a safe-cancel request builder. The SDK never retries a payment and never cancels on its
  own.
- All gated on POASwap `POASWAP_WALLET_LIVE` / `POASWAP_ORDERS`; when off the helpers return `unsupported`.
- Plus1's holds apply: no automatic relist or swap retry logic in examples.

### S6. Orders sign-in envelope and maker suite (P2, waits on POASwap)

Branch `feat-sdk-maker`. Feature-detected; unsigned payloads only.

- Item 12 (#204, `POASWAP_ORDERS_ENVELOPE`): `poaswap-orders-auth-v1` sign-in. SDK builds the exact message to sign and
  posts the wallet's signed envelope; the session token is returned to the caller and kept in memory only.
- Items 4, 5, 6 (#205 maker manage, #206 ladder prepare, #207 `GET /maker/events` and SSE `/maker/events/stream`):
  wrappers for list, prepare, cancel steps (unsigned) and an events reader using the S3 stream helper.
- Item 8 (MCP and agent tools): when POASwap publishes them, document the matching SDK calls; POAScan's MCP stays
  read-only.

### S7. Swap v2 flow shape (P2, waits on minepoa v2)

Branch `feat-sdk-swap-v2-flow`. Feature-detected on `POASWAP_SWAP_V2` and `POASWAP_FLOW_SHAPE`.

- POASwap #197 (detection) and #203 add `flow: {steps, approvals}` on take prep and order status. SDK types for `flow`,
  a `nextStep(flow)` helper, unknown step kinds passed through as `unknown` (additive enums). POAScan's own v2 fields
  (workstream 9 `version`) typed in the same release.

### S8. Docs, examples and parity tests (P2, alongside each SDK item)

Branch `feat-sdk-docs-parity`.

- Update `docs/sdk/` (`swaps.md`, `quote-scanner.md`, `feed.md`, `reference-js.md`, `reference-python.md`,
  `safety.md`, `troubleshooting.md`) for every new call, with one runnable read-only example each in `sdk/js/examples`
  and `sdk/python/examples`.
- A parity test that lists every public JS export and Python attribute and fails when one side lacks the other.
- Payment copy in docs: "Never send payment outside the network." Recommend Emblem Wallet. No referral codes.

---

## Frontend items POAScan builds in parallel (`ui-*`, for context only)

Emblem Build does not build these. They are listed so backend PRs expose the data they need.
- 20 rows with a Next button where pages use Load more or larger pages today: `/address` tx list (25, Load more,
  `poascan/views.py` line 1144), Rankings (50, `poascan/views4.py` line 181), Governance lists (`GOV_PAGE` 50,
  `DIR_PAGE` 100, `govv2.PAGE` 100).
- Fast index Paused line and frozen date on `/live?tab=feeds` and the status dot (after 2).
- One USD basis across the site with a stale state (after 3 and 10).
- `/swaps` read-only market panel: floor-first book cost, recent trades, FX age, link out to POASwap, no trade buttons
  (after 10).
- Restored-copy label while warming (after 1b).
- Protocol rows with engine strings and doc changes on `/upgrade` or `/network` (after 9 and 16).

## Not in scope

Any UI file or template, key or vault API key handling, auto-signing or cron signing, trade buttons on POAScan, trade size
caps, Cloudflare or Fly configuration changes (propose them in the PR body), deleting files on `/data`, running
compaction, tagging or publishing the SDK.

## PR checklist

Flag name and default off (or "no flag" with the reason), flag-off snapshot test (146 OpenAPI paths, 63 MCP tools, one
byte-compare), Decimal or string money tests where money is touched, acceptance tests from this doc wired into
`deploy.yml`, CI green, gitleaks clean, UNVERIFIED items listed in the PR body, link to this doc and the workstream
number.


---

## 21. Zero-downtime deploys: read replica beside the single writer (P1)

Added Dec 16, 2026, after Jake approved zero-downtime deploys in chat. This is the pick for the overlap design left open
in 1d. Branch `feat-zero-downtime` (code, Dockerfile and docs only). Flags: `POASCAN_ROLE` (`writer`, the default, or
`replica`) and `POASCAN_ZD_REPLICATION` (default `0`). With the defaults the process behaves exactly as today: one
writer, indexer on, no replication process.

**Why deploys drop traffic today.** One Fly machine (`89403da6e04758`, performance-1x, 8 GB) with one volume
(`vol_4oj6qkk7ze0y0p2r`, 20 GB). `flyctl deploy` uses the rolling strategy, which on one machine stops it and starts it
again on the new image. Fly does not allow the bluegreen or canary strategy for machines with attached volumes, and a
volume attaches to one machine only. In the #364 deploy on Dec 16, the machine update began at 4:49:46 PM PT and the
machine was started at 4:50:12 PM PT; pages then warm for minutes (see 1), which is where the 503 and 524 answers come from.

**What writes the DB (read on main `e4d02dcc`).** SQLite in WAL mode (`poascan/db.py` `conn()`: `journal_mode=WAL`,
`synchronous=NORMAL`). Writers are the indexer loops, the boot schema and migration steps in `db.init()`,
`_record_start()`, the WAL checkpointer, close-row conversion, webhook delivery, and small request-path writes:
check-ins (`/j`), webhook subscribe, test and delete, `/ops/e`, and the periodic visit and upstream count flushes.
`/healthz` does one real DB read (`SELECT 1`). A second SQLite file, `/data/htmlcache.db`, holds rendered pages and is
local to each machine. `/data/webhook.key` signs webhook deliveries and lives only on the writer's volume.

**Options compared.**
- (a) Rolling update with a read replica, single writer. Fly bluegreen is unavailable with volumes, but a second machine
  with its own volume can hold a replica that follows the writer, and CI can update the two machines in a fixed order.
  Reads keep being served while the writer restarts. Chosen, with Litestream.
- (a') LiteFS. Fly marks it outside its support scope, it is pre-1.0, needs FUSE, a lease and a changed DB path, and Fly
  warns about data loss when machines restart. Rejected.
- (b) Warm standby that takes over. Promotion makes a second writer, so the design needs fencing, a role swap and reverse
  replication afterwards, and an unreplicated tail can be lost or split. More moving parts than (a) for the same cost.
  Rejected.
- (c) Pre-warmed new machine with a health-check gate before cutover. The new machine cannot mount the writer's volume,
  so it needs its own copy, which means the same replication as (a). Without continuous replication the copy is stale and
  misses writes made while it warmed. Built fresh on every deploy it also pays restore and warm time each time. Rejected
  as a separate design; its health-gate idea is kept inside (a) through `/readyz` and the deploy order.

**Design (a): Litestream read replica.**
1. Writer machine (today's machine, role `writer`): the app is unchanged. When `POASCAN_ZD_REPLICATION=1`, Litestream
   (pinned release, checksum verified in the Dockerfile) runs beside the app and streams `/data/poascan.db` changes to a
   replica target. Litestream v0.5 replica targets are file, S3-compatible, GCS, ABS, SFTP, WebDAV and NATS. A file
   target on the writer's volume cannot be read by the other machine. Preferred: a target served by the writer itself on
   the Fly private network (`.internal`), SFTP or WebDAV, so no new third-party account or bucket is needed. Fallback: a
   bucket (Tigris on Fly) with credentials only in Fly secrets. Mark the choice UNVERIFIED in the PR body until tested
   with the pinned version, including that `restore -f` works from that target.
2. Replica machine (new, same size, its own 20 GB volume, role `replica`): runs `litestream restore -f` (follow mode,
   default 1 s polling) into `/data/poascan.db`, then the app with `POASCAN_INDEXER=0` and the replica guards below.
   Follow mode keeps the follower DB in DELETE journal mode, so every app connection on a replica must open read-only
   (`file:...?mode=ro`) and must not run `PRAGMA journal_mode=WAL`.
3. Replica guards (role `replica`): skip `db.init()` schema and migrations, `_record_start()`, the WAL checkpointer,
   index cleanup, close-row conversion, webhook delivery and every other background writer. `db.write` and `db.write_tx`
   refuse on a replica and log once. Request-path writes (check-ins, webhook writes, `/ops/e`) are forwarded to the
   writer over `.internal` with method, path, query and body unchanged, and the writer's status and body are returned as
   is. If the writer is unreachable, only those few routes answer 503 with `Retry-After`. Reads never forward.
4. Replica page cache: its own `htmlcache.db` on its own volume, rendered locally from the replica DB.
5. Webhooks: the replica never delivers, so it never needs `webhook.key`. Forwarded subscription writes are stored on
   the writer.
6. Readiness: `GET /readyz`. On the replica: 200 only when listening, the initial restore has finished, follow lag is
   under `POASCAN_REPLICA_MAX_LAG_S` (default 30), and the pinned pages are loaded. Slot exempt like `/healthz`. Not in
   OpenAPI. `/healthz` stays the Fly check.
7. Deploy order (CI change, only in the separate approved rollout, not in the feature PR): build once; update the replica
   machine to the new image and wait for `/readyz` 200; then update the writer machine. While the writer restarts, the
   Fly proxy routes to the healthy replica. The writer comes back, runs its migrations, and the replica follows again.
8. Schema changes: a migration that the previous release's code cannot read must ship in two steps (readable by the old
   code first). Name any such migration in the PR body.
9. Both machines take traffic in normal operation, so read capacity doubles. Total minepoa reads per day must not change:
   the replica never runs the indexer, probes, the domains poller or fast index sync.
10. Maintenance hold (`/data/MAINT_HOLD`) and compaction keep working on the writer. The replica holds when its own
    marker exists, and replication is paused during compaction.

**Edge cases.** Follow mode briefly takes an exclusive lock on the follower DB; `/healthz` on the replica must tolerate a
short busy wait inside the 5 s check timeout and not flap. Replica lag after an epoch close write burst. A writer restart
while the replica is itself restarting leaves both down, the same as today and no worse. Litestream and the app's WAL
checkpointer on the writer must not fight: show the WAL stays bounded with replication on. The writer volume (12 GB free
on Dec 16) must hold Litestream's local files. A replica that loses its DB restores again from the writer without
affecting the writer. Schema on the replica only changes when the writer migrates, so the replica never migrates.

**Tests (`tools/zero_downtime_test.py`, hermetic).** Default role is writer, with byte-identical responses; the replica
opens the DB read-only and performs zero writes across boot and a sweep of every GET route; the replica refuses
`db.write`; forwarded write routes reach a fake writer unchanged and return 503 with `Retry-After` when it is down; the
replica never starts the indexer or webhook delivery; `/readyz` states (restoring, lagging, ready); `/healthz` survives
a simulated follower lock. Add a local two-process Litestream follow test on a temp DB if the binary is available in CI,
otherwise mark it UNVERIFIED.

**Rollout (separate, each step needs Jake's OK).** (1) Merge the feature PR with defaults. (2) Create the replica volume
and machine and set any replication secrets, as an operator step. (3) A separate `fly.toml` PR only if config must
change, plus the CI deploy-order change. (4) Prove it with the deploy-window probe on two deploys: no 502, 503 or 524 on
`/`, `/swaps`, `/api/health` and `/api/v1/txs?limit=1`.

**Cost (Fly pricing page, read Dec 16, 2026).** performance-1x with 2 GB is $33.00 a month, extra RAM $6.00 per GB a
month, volumes $0.15 per GB a month. A second performance-1x with 8 GB is $33 + 6 x $6 = $69 a month, plus a 20 GB
volume at $3.00, so about $72 a month, plus snapshot storage above the 10 GB monthly free allowance and any bucket
storage. The earlier $45 to $50 estimate matches a 4 GB performance-1x ($45) plus the volume, not the 8 GB size the app
runs today.


---

## S11.5 extension: POASwap v2-only SDK gaps (0.10.0, P0 for POASwap)

Added Dec 16, 2026. POASwap moved to v2-only swaps (v1 buying off since 6:12 PM PT Dec 16) and is building v2 make and take on
`@poascan/sdk` 0.9.1+, with a Python server. This extends S11.5 (S9 part 2, 0.10.0 plan gaps) with the gaps POAScan found when it
checked POASwap's questions against the published 0.9.1 packages (npm `@poascan/sdk@0.9.1` and PyPI `poascan==0.9.1`, from main
`81f91bd7`, tag `sdk-v0.9.1`) and go.md "SWAPS v2" (read Dec 16, 6:30 PM PT). SDK only: no server flag, no version bump in the
feature PRs, no publish. Every item ships in JS and Python with the same surface, `.d.ts` entries and parity vectors. The SDK never
signs, holds keys, broadcasts or sends payment.

Already in 0.9.1 (do not rebuild): `buildV2IntentReserve`, `buildHostedV2IntentReserve`, `readV2Intent`, `readV2IntentList`,
`v2PreSignGuard`, `v2RefSpentGuard`, `submitV2Intent`, `v2ErrorOf`, `validateV2Offer`, `validateV2Fill`, the reservation
lifetime and cutoff guards, and `makerOfferPlan` with opt-in `minGive`. Python has a counterpart for every one of them, so
Python parity for the existing v2 builders is not a gap. Items are listed in the order that unblocks POASwap first.

Open PR overlap: #367 (S11.4(b), ready) makes `takeFlow` refuse a fresh hosted take of a v2 offer with
`hosted_v2_poll_unavailable` "until the v2 hosted intent routes land (0.10.0)". Item 8 below is those routes, so #367 should land
first and item 8 then replaces that refusal for callers that opt in. #379 (S11.5 item 5) adds opt-in `v2` guards to
`createOfferSafe` and `reclaim` but does not produce a v2 offer request; item 9 reuses its guards. #376 (S11.5 item 3,
`hostedV2Decision` and `classifyHostedV2Reply`) was closed unmerged when its base branch was deleted, and none of it is in main;
item 8 revives it. #374 (operator pause) and #365 (guidance wording) do not cover these gaps. #335 is the POAScan scanner side of
the dead-fill outcome (S11.1) and is the source of truth item 10 should mirror.

### 8. Hosted vault v2 `swap-take`: request builder and reply reader (P0)

Branch `feat-sdk-v2-hosted-take` (fresh off main, includes reviving #376's split helper).

**Gap in 0.9.1.** There is no builder for the vault v2 take and no reader that knows the vault reply. `readV2Intent` reads the
shared fields of `{ok, stage:"reserved", offer, ref, state:"reserved", release:"attested", note, next}` but drops `stage` and
`note`, and it reports `ok: true` for a v1 `swap-take` reply (`{"stage":"pending_receipt","ref":...}`), so a caller cannot tell
a v1 held payment from a v2 reservation. `takeFlow` drives the v1 receipt flow on this route.

**Contract.**
- `buildHostedV2SwapTake({ offer })` / `build_hosted_v2_swap_take(offer)`: returns `{ method: "POST", path:
  "/api/hosted/swap-take", body: { offer }, auth: "bearer" }`. Pure; it sends nothing. Bearer only: a `pk_`-only account gets the
  typed reason `hosted_vault_required` with the vault opt-in guidance from #376, and never asks for or prints a key.
- `readHostedV2SwapTake(reply, { status } = {})` / `read_hosted_v2_swap_take(reply, status=None)`: returns `{ ok, version,
  stage, state, offer, ref, release, idempotentReplay, fill, fillTxid, next, note, paid, refusal, guidance }`.
  - `version` is `"v2"` when `release === "attested"` or `stage === "reserved"` with a v2 state; `"v1"` when `stage` is
    `pending_receipt` or `filled` with `broadcast_sig`; otherwise `"unknown"`. A v1 reply is returned with `version: "v1"` and
    is never reported as a v2 reservation.
  - `idempotentReplay: true` means the same intent came back, never a second payment.
  - A refusal at `stage: "reserve"` gives `paid: false` (the signed payment is held and never broadcast). `take_in_progress`,
    `v2_payer_changed` and `vault_sign_failed` (stage `sign`) give `paid: false` and `refusal` with the `v2ErrorOf` kind.
  - `state: "dead"` on Solana after the blockhash expires (1 to 2 minutes) means nothing was paid and a new take is allowed.
  - `hostedV2IntentStatusPath({ offer, ref })` stays the poll path for step 3 (`GET /api/hosted/swap-v2-intent?offer=&ref=`).
- Revive `hostedV2Decision` / `hosted_v2_decision` from #376 unchanged in meaning: vault bearer to `swap-take`, own verified
  address to `/api/hosted/swap-v2-intent`, `pk_`-only to `hosted_vault_required`.
- `takeFlow` may use these only behind an explicit option (for example `v2: true`), so the default hosted flow stays
  byte-identical to #367's behavior.

**Edge cases.** Re-call with the same offer; a reply with `ok: false` and no code; a 401 on a `pk_` key; a wrapped `{status,
body}` reply; an unknown `stage`; a missing `ref`; the raw signed bytes are never in the reply and must never be logged.

**Tests.** Fixtures shaped exactly as go.md documents the vault v2 reply, the v1 `pending_receipt` and `filled` replies, an
idempotent replay, each of the three extra codes, a reserve-stage refusal and a Solana `dead`. JS and Python, parity vectors.

### 9. v2 maker offer plan and request (P0)

Branch `feat-sdk-v2-maker-offer` (fresh off main; rebase onto #379 if #379 lands first).

**Gap in 0.9.1.** `makerOfferPlan` / `maker_offer_plan` has no v2 output. It returns v1-shaped `params` (`amount, chain, asset,
want_amount, want_amount_str, to, ttl`) with no `v` and no `release`, and step 2 says to use the swap-offer request that
`compose(side sell)` returns. Its only v2 feature is the opt-in `minGive` pre-flight (`v2_give_below_min`). No SDK export builds
the hosted `&v=2` call or the self-custody `swap-offer` body with `"v": 2, "release": "attested"`, and `buildUnsignedTx`
refuses v2 fields.

**Contract.**
- `makerOfferPlan` gains `v2: false` (default; output byte-identical to today). With `v2: true` the result adds `version: 2`,
  `release: "attested"`, and `request`:
  - hosted: `{ method: "GET", path: "/api/hosted/swap-offer", query: { amount, chain, asset, want_amount, to, ttl, v: 2 } }`, with
    `asset` always set explicitly (it defaults to USDC, which v2 refuses), and an `Idempotency-Key` header slot.
  - self-custody: the unsigned body `{ type: "swap-offer", amount, chain, asset, want_amount, to, expires_ts, v: 2, release:
    "attested" }` for the caller's signer. The SDK does not sign it.
  - `custody: "hosted" | "self_custody"` selects which; default hosted.
- With `v2: true`, `minGive` defaults to `V2_MIN_GIVE_POA` (or the `min_give` in `params` when present), and the plan runs
  `validateV2Offer`: supported chain, native want asset, `v2_want_below_min` (with `min_want`), `v2_give_below_min` (with
  `min_give`). Reuse #379's guard wiring rather than a second copy.
- Step 3 (confirm) becomes "GET /api/explorer/tx/<offer_id>: the body has v: 2 and release: attested".

**Edge cases.** A non-native want (USDC) fails with `v2_non_native_want`; want 0 is never accepted; the hosted ttl default is
3600 s and at most 86400 s (6 h for a maker under the relist limit), while the engine allows up to 30 days for self-custody; an
offer shorter than the intent cutoff (900 s solana, 3600 s ethereum and base) warns it can never be taken; existing offers are
never re-checked against the minimum give; the maker ladder keeps its v1 behavior unless `v2: true` is passed through.

**Tests.** `v2` omitted gives byte-identical output; hosted and self-custody v2 requests match the go.md examples; each refusal
code; `params` minimums override the constants; JS and Python parity vectors.

### 10. Dead-fill outcome reader: released, refunded or settling (P1)

Branch `feat-sdk-v2-outcome`.

**Gap in 0.9.1.** No SDK reader tells a v2 release from a dead-fill refund. `releaseOf` / `release_of` reports `released: true`
for any `filled` row, but go.md says a closed v2 offer reads `filled` after a release AND after a dead-fill refund.
`refundsByOffer` / `refunds_by_offer` finds close-record refunds but does not combine them into an outcome. The docs point callers
at balances or the close `escrow_refunds` by hand.

**Contract.** `v2Outcome({ offer, intent, refunds, balances, params, nowTs })` / `v2_outcome(...)`, pure, returns `{ outcome,
released, refunded, settling, deadlineTs, source, reason }` where `outcome` is `"released"`, `"refunded_dead_fill"`,
`"settling"` or `"unknown"`, using the same names as #335's S11.1.
- `refunded_dead_fill`: the offer is in a close `escrow_refunds` row (from `refundsByOffer` or POAScan's `escrow_refund`).
- `released`: node state `filled` with fill txids, no refund row, and either the deadline passed with no refund or the qualified
  attestation count is at least `external_final_k`. `attestations.escrow_open: false` alone is not proof of release.
- `settling`: filled, no refund yet, deadline not passed or not known. Never reported as released.
- D = `expires_ts` + `swap_v2_settle_grace_s` + `swap_v2_attest_window_s`, plus `swap_v2_att_skew_s` for the refund close; all
  read from `params`, never hard-coded. The intent `attestations.deadline_ts` is the fill deadline, not D.
- Optional `balances`: maker and taker balance changes may confirm, never override, the close-record evidence.
- `releaseOf` is unchanged; the docs add a note that for v2 it should not be used alone.

**Edge cases.** A refund queued behind `escrow_autorefund_per_close` lands at a later close (settling, then refunded); refund and
late release cannot both happen; a v1 offer returns `unknown` with reason `not_v2`; missing params give `settling`, not released;
a stale node read never yields released.

**Tests.** The two known dead-fill offers from the S11 audit (a9d68e89..., 0af4de6a...), a true v2 release, a settling row, a
refund that lands late, a v1 row, JS and Python parity vectors.

### 11. `v2ErrorOf` covers every go.md v2 door code (P1)

Branch `feat-sdk-v2-error-map-full`.

**Gap in 0.9.1.** `V2_ERROR_CODES` knows 18 codes, including `v2_give_below_min` and `v2_ref_spent`. These go.md v2 codes pass
through as unknown (`known: false`, kind from status): reservation table `not_v2_offer`, `taker_no_verified_link`,
`payment_mismatch`, `chain_unsupported`, `v2_offer_has_fill`, `v2_ref_known`, `v2_cutoff`, `v2_no_intent`; offer door
`v2_unknown_version`, `v2_inactive`; fill doors `v2_unregistered_ref`, `v2_ref_other_taker`, `v2_not_landed`.

**Contract.** Add each with a kind and fixed guidance: `not_v2_offer` hard (use the v1 flow); `taker_no_verified_link` hard (link
first); `payment_mismatch` hard (nothing reserved); `chain_unsupported` hard; `v2_offer_has_fill` conflict (never pay again);
`v2_ref_known` hard (this ref was used on this offer, sign a new payment); `v2_cutoff` conflict (offer inside the cutoff);
`v2_no_intent` hard on a status read (no such intent of yours); `v2_unknown_version` hard; `v2_inactive` hard; `v2_unregistered_ref`,
`v2_ref_other_taker`, `v2_not_landed` hard (the node writes the fill; keep polling the intent). `retry` stays false for all of
them. Keep `V2_RESERVE_CODES` and `V2_ERROR_CODES` consistent.

**Edge cases.** Code read from `error` instead of `code`; a 404 with no code while v2 is inactive; 429 rate limited stays
status-based; unknown future codes still pass through by status.

**Tests.** One case per added code in JS and Python, plus a test that every code named in go.md "SWAPS v2" is known.

### 12. Fee-aware v2 payment check (conditional on minepoa)

Branch `feat-sdk-v2-fee-payment`, only if minepoa says the fee may ride in the payment.

**Status.** Not documented. go.md "Payment" says the v2 payment is "a native transfer of EXACTLY `want.amount` to `want.to`",
and `payment_mismatch` covers a payment that "does not pay `want` exactly". The 1% is a settlement fee on the POA side: "a 1% fee
on the POA amount is charged when a swap SETTLES", and for v2 "The settlement fee applies as for v1". Neither go.md nor skill.md
says whether a separate fee transfer may be in the same transaction as the v2 payment.

**Contract, if allowed.** A pure check of the unsigned payment shape: one transfer of exactly `want.amount` to `want.to`, plus at
most one fee transfer to the documented fee address, with the fee amount computed the way the node reports it in the `fee`
field. Anything else fails closed with `payment_mismatch`. If minepoa does not allow it, no code is added and the docs say the
payment must be exactly `want.amount`.

**Tests.** Exact payment passes; payment plus allowed fee passes only when allowed; wrong fee address, extra instructions, token
legs and lookup-table keys fail.

### 13. Stale "unreleased" markers (P2, docs)

The source headers of `swapintent` and `swapguard`, `index.d.ts` and the docs headings "Ask and TTL guards (unreleased)" and
"Swap v2 is refused (unreleased)" in `docs/sdk/safety.md` still say unreleased, although these helpers shipped in 0.9.1. Remove or
replace the markers with "since 0.9.1" in both languages and regenerate `poascan/sdk_docs.md`.
