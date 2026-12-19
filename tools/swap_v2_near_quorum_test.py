"""Swap v2 near-quorum recheck threshold (docs/specs/emblem-build-proposal.md workstream 9, S11.2; poascan #323).

Pure, in-process, no network and no database. Covers the two pure helpers that decide the node-recheck cadence for a
held fill:
  * swapv2.near_quorum_threshold_v2: external_final_k from /api/params when usable (finite number, not a bool, >= 1),
    else None. Unlike external_final_k(), a missing or invalid value does NOT fall back to 3 and never to v1's 4.
  * swapv2.near_quorum_fast: v1 rows keep count >= v1_threshold (today's NODE_NEAR_QUORUM); v2 rows use the v2 threshold
    and get no speed-up at all when external_final_k is absent or invalid.

Both are new symbols, unwired (no production path calls them yet), so this slice is byte-identical with POASCAN_SWAP_V2
off and on. The next slice wires near_quorum_fast into indexer.node_candidates.

Run: python3 tools/swap_v2_near_quorum_test.py"""
import os
import sys

os.environ.pop("POASCAN_SWAP_V2", None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import swapv2 as V2

NQ = V2.near_quorum_threshold_v2
F = V2.near_quorum_fast

# near_quorum_threshold_v2: usable external_final_k is read, anything else is None (never 3, never 4)
check("threshold reads external_final_k 3", NQ({"external_final_k": 3}) == 3)
check("threshold reads external_final_k 5", NQ({"external_final_k": 5}) == 5)
check("threshold floors a usable 1", NQ({"external_final_k": 1}) == 1)
check("threshold None when param absent (no default 3)", NQ({}) is None)
check("threshold None when param is 0", NQ({"external_final_k": 0}) is None)
check("threshold None when param is negative", NQ({"external_final_k": -2}) is None)
check("threshold None when param is a bool", NQ({"external_final_k": True}) is None)
check("threshold None when param is a string", NQ({"external_final_k": "3"}) is None)
check("threshold None when param is NaN", NQ({"external_final_k": float("nan")}) is None)
check("threshold None when param is Infinity", NQ({"external_final_k": float("inf")}) is None)
check("threshold None when params is not a dict", NQ(None) is None)
check("threshold reads an integral float (3.0) as 3", NQ({"external_final_k": 3.0}) == 3)
# nice-to-have 2: a fractional k is rejected, not truncated down to a lower quorum
check("threshold None for a fractional k (2.5 not truncated to 2)", NQ({"external_final_k": 2.5}) is None)
check("threshold None for a fractional k (3.9 not truncated to 3)", NQ({"external_final_k": 3.9}) is None)
# nice-to-have 3: an absurdly large but finite k is capped, never a runaway int
check("threshold caps an absurd k (1e300) at the cap", NQ({"external_final_k": 1e300}) == V2._NEAR_QUORUM_K_CAP)
check("threshold caps a huge int k at the cap", NQ({"external_final_k": 10**18}) == V2._NEAR_QUORUM_K_CAP)
check("threshold leaves a real k well below the cap untouched", NQ({"external_final_k": 3}) == 3)
# external_final_k() for a release still defaults to 3 (unchanged); the near-quorum reader does not
check("external_final_k() still defaults 3 when absent", V2.external_final_k({}) == 3 and NQ({}) is None)
# nice-to-have 2: external_final_k() also rejects a fractional k to the safe default 3 (never truncates to 2)
check("external_final_k() defaults 3 for a fractional k", V2.external_final_k({"external_final_k": 2.5}) == 3)
check("external_final_k() reads an integral float (5.0) as 5", V2.external_final_k({"external_final_k": 5.0}) == 5)
check("external_final_k() reads an integer 5 as 5", V2.external_final_k({"external_final_k": 5}) == 5)
# nice-to-have (this round): external_final_k() caps an absurd k at _NEAR_QUORUM_K_CAP too, matching the near-quorum
# reader, so a mis-published 1e300 can never become a 301-digit int. A real k stays well below the cap untouched.
check("external_final_k() caps an absurd k (1e300) at the cap", V2.external_final_k({"external_final_k": 1e300}) == V2._NEAR_QUORUM_K_CAP)
check("external_final_k() caps a huge int k at the cap", V2.external_final_k({"external_final_k": 10**18}) == V2._NEAR_QUORUM_K_CAP)
check("external_final_k() leaves a real k below the cap untouched", V2.external_final_k({"external_final_k": 3}) == 3)

# near_quorum_fast, v1 rows: today's plain compare against v1_threshold (4)
check("v1 below threshold is not fast", F(False, 3, {}, 4) is False)
check("v1 at threshold is fast", F(False, 4, {}, 4) is True)
check("v1 above threshold is fast", F(False, 7, {}, 4) is True)
check("v1 params are ignored (no external_final_k needed)", F(False, 4, {"external_final_k": 99}, 4) is True)

# near_quorum_fast, v2 rows: threshold is external_final_k, no speed-up when it is missing or invalid
check("v2 below k is not fast", F(True, 2, {"external_final_k": 3}, 4) is False)
check("v2 at k is fast", F(True, 3, {"external_final_k": 3}, 4) is True)
check("v2 above k is fast", F(True, 9, {"external_final_k": 3}, 4) is True)
check("v2 with no k never speeds up, even at a high count", F(True, 20, {}, 4) is False)
check("v2 does not fall back to v1 threshold 4", F(True, 4, {}, 4) is False)
check("v2 with invalid k (bool) never speeds up", F(True, 10, {"external_final_k": True}, 4) is False)
check("v2 with invalid k (string) never speeds up", F(True, 10, {"external_final_k": "3"}, 4) is False)
check("v2 with k 0 never speeds up", F(True, 10, {"external_final_k": 0}, 4) is False)

# count coercion: a bool, None or negative reads 0 (so never trivially fast on its own)
check("v2 count True reads 0", F(True, True, {"external_final_k": 3}, 4) is False)
check("v1 count None reads 0", F(False, None, {}, 4) is False)
check("v1 count negative reads 0", F(False, -5, {}, 1) is False)
check("v1 count 0 vs threshold 0 is fast", F(False, 0, {}, 0) is True)
# nice-to-have 2: an integral float count (e.g. 3.0 from a JSON number) reads as that int, not 0
check("v2 count 3.0 reads 3 and meets k 3", F(True, 3.0, {"external_final_k": 3}, 4) is True)
check("v2 count 2.0 reads 2 and is below k 3", F(True, 2.0, {"external_final_k": 3}, 4) is False)
check("v1 count 4.0 reads 4 and meets threshold 4", F(False, 4.0, {}, 4) is True)
check("v2 fractional count 3.5 reads 0 (k 1, would be fast if it read 3)", F(True, 3.5, {"external_final_k": 1}, 4) is False)
check("v1 non-finite count inf reads 0", F(False, float("inf"), {}, 4) is False)

# v1_threshold coercion: a bad threshold reads 0 (safe direction, any count qualifies) and never raises
check("v1 bad threshold (None) reads 0, so count qualifies", F(False, 1, {}, None) is True)
check("v1 bad threshold (bool) reads 0, so count qualifies", F(False, 1, {}, True) is True)
check("v1 negative threshold reads 0, so count qualifies", F(False, 0, {}, -3) is True)

print()
if fails:
    print("FAILED %d: %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all passed")
