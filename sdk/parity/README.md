# SDK cross-language parity

The POAScan SDK ships in two languages, `sdk/js` (`@poascan/sdk`) and `sdk/python` (`poascan`). They are meant to behave the same: the same pure helper, given the same input, returns the same value. This harness proves it for the read-only, deterministic exports and fails CI when the two drift.

## What it checks

`vectors.json` lists one case per check. Each case names an export that exists in both SDKs and gives it either inline `args` / `kwargs` or a recorded POASwap `fixture` body. The two runners evaluate every case and print their results; the comparator lines the two up case by case.

Covered exports (JS name / Python name):

- `poa` / `poa` - whole-POA amount wrapper
- `stageOf` / `stage_of` - typed swap stage
- `bookReadState` / `book_read_state` - warming and unconfirmed read state
- `quotePlan` / `quote_plan` - pure maker quote plan
- `routedOfferIds` / `routed_offer_ids` - routed offer ids in a quote or compose body
- `routedOfferGuard` / `routed_offer_guard` - per-leg routed-offer guard
- `ladderPlan` / `ladder_plan` - stepped maker sell ladder, as data
- `fxRate` / `fx_rate` - SOL/USD rate read, null when the server marks it stale
- `recentTrades` / `recent_trades` - recent fills, Decimal poa and px, integer lamports
- `bestQuote` / `best_quote` - best-execution quote with the 1% fee surfaced once
- `bookCost` / `book_cost` - per-offer cost of the whole ask, 1% fee already applied, optional pair filter
- `bestOffer` / `best_offer` - single cheapest whole offer covering the amount
- `bestOffers` / `best_offers` - the n cheapest whole offers covering the amount
- `rateLabel` / `rate_label` - release-rate percent label
- `quorumViaOf` / `quorum_via_of` - typed quorum route (batch, single or none)
- `isIdempotencyKey` / `is_idempotency_key` - idempotency-key shape check
- `isEvmChain` / `is_evm_chain` - EVM chain membership
- `offerStatusVerdict` / `offer_status_verdict` - take verdict from a /status read (stuck, contested, unreadable)

All of these are pure and read-only. The harness never opens a socket, never touches a key, and never moves money.

## How a match is decided

The two SDKs name the same field in two casings (camelCase in JS, snake_case in Python), so before comparing, every dict key is lowered to snake_case. A key that is absent on one side and null on the other is treated as equal, because JS drops `undefined` keys from JSON while Python keeps `None`. Numbers compare with a small tolerance (`1e-9` relative) so a float printed by two runtimes still matches. Lists compare in order. Anything else that differs fails.

Money stays exact: POA sizes are whole-POA numbers and the quote math is the same rounding target in both languages, so these cases compare without relying on the float tolerance.

## Run it

```
python3 sdk/parity/parity.py          # runs both runners, prints ok/FAIL per case
python3 tools/sdk_parity_test.py      # CI wrapper: parity + fixture-drift guard
node sdk/parity/run_js.mjs            # JS result only (JSON on stdout)
python3 sdk/parity/run_py.py          # Python result only (JSON on stdout)
```

`node` must be on `PATH` for the combined run. The fixtures in `fixtures/` are copies of the SDK's own test fixtures; `tools/sdk_parity_test.py` asserts they are byte-identical to `sdk/js/test/fixtures` and `sdk/python/tests/fixtures` so the vectors can never test stale data.

## Add a case

1. Pick an export present and pure in both SDKs.
2. Add a case to `vectors.json` with a unique `id`, the shared `fn` name, and `args`, `kwargs` (snake_case; the JS runner maps them to camelCase option names) or a `fixture`.
3. If it needs a fixture, copy the SDK fixture into `fixtures/` under the same name.
4. Run `python3 tools/sdk_parity_test.py`.
