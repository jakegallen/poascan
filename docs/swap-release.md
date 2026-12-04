# Swap escrow release

Threshold stays at 5 qualifying attestations on the swap-fill (external-leg, attester is neither maker nor taker, established in the landing epoch). That does not change.

## Before 12:00 PM PT Saturday Dec 5 2026 (20:00 UTC)

Release is evaluated only at the next full re-derive (base rebuild or bake) after the 5th qualifying attestation, not at the moment the 5th attestation lands.

Attest-batches that would count toward releasing an open fill are refused whole with `400 code: "f3_batch_fill"`. Those attestations have to go out as loose atts.

## From 12:00 PM PT Saturday Dec 5 2026 (20:00 UTC)

The attest-batch that brings a fill to 5 attestations releases the escrow immediately. Attest-batches on open fills, refused today with `f3_batch_fill`, are accepted. The new client code is in signed release v0.154-e161 and stays off until this instant.

## What POAScan does

- The swap indexer treats minepoa `GET /api/swaps/<offer_id>` as the authority for held vs filled and for `payment_attestations` / `fill_attestations`. It does not ingest `attest-batch` txs to decide release, so accepting those batches after activation does not require a new ingest path.
- Nothing in POAScan special-cases `f3_batch_fill`. That code is a minepoa submit refusal only.
- Held offers at or near quorum (`payment_attestations` or `qualified_attestations` >= 4) are re-read every 60 seconds so a release at the 5th attestation is not hidden for 10 minutes. Other in-flight offers stay on the 10 minute cadence. This rule does not hardcode the Saturday instant.
- `/swaps` and `/api/v1/swaps` show node state (Pending vs Released) and published attestation counts. They do not assume release happens only at a re-derive.
- The SDK `tradeTiming` / `trade_timing` helper uses `releaseMode` / `release_mode`: `auto` (the default) is `next_walk` before the Saturday instant and `fifth_attestation` after it. Post-activation, fill-to-release is fill-to-5th-attestation; once `att5` is recorded (or `attestations.n` reaches K), remaining is 0. There is not yet a measured fill-to-5th median, so an ETA from fill after activation is a lower bound.

These tracker changes need to be on poascan.io before Saturday 12:00 PM PT so a faster release is visible. The SDK ETA change should ship as 0.7.3 (0.7.2 is already on main).
