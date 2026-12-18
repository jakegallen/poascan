"""Swap v2 attest-batch to qualifying_count reader (docs/specs/emblem-build-proposal.md workstream 9,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the attest-batch entry reader (attest_batch_entries) and the
aggregated qualifying-count helper (qualifying_count_from_batches) an attest-batch ingest will pass to _apply_release
as qualifying_count:
  * entries are located tolerantly: a bare list body is its own entries, a dict body reads the first list-valued
    container key, an unrecognized shape reads [] (so it counts 0, never trivially eligible).
  * aggregation keeps qualifying_attesters semantics: external-final only, maker and taker excluded by identity,
    distinct across batches, loose {"kind": "att"} ignored.
  * the module stays unwired, so 146 OpenAPI paths and 63 MCP tools are unchanged whether the flag is off or on.

Run: python3 tools/swap_v2_attest_test.py"""
import os, sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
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

ef = lambda who: {"kind": "external-final", "attester": who}

# ---- attest_batch_entries: locate the entries list, tolerant of the container shape ----
check("entries from a bare list body", V2.attest_batch_entries([ef("a"), ef("b")]) == [ef("a"), ef("b")])
check("entries from atts key", V2.attest_batch_entries({"atts": [ef("a")]}) == [ef("a")])
check("entries from attestations key", V2.attest_batch_entries({"attestations": [ef("a")]}) == [ef("a")])
check("entries from entries key", V2.attest_batch_entries({"entries": [ef("a")]}) == [ef("a")])
check("entries from first recognized list key (atts before items)", V2.attest_batch_entries({"items": [ef("z")], "atts": [ef("a")]}) == [ef("a")])
check("unrecognized dict shape reads []", V2.attest_batch_entries({"kind": "attest-batch", "n": 3}) == [])
check("non-list value under a key reads [] (no recognized list)", V2.attest_batch_entries({"atts": 3}) == [])
check("non-dict non-list body reads []", V2.attest_batch_entries("x") == [])
check("None body reads []", V2.attest_batch_entries(None) == [])
check("empty list body reads []", V2.attest_batch_entries([]) == [])
check("empty list under earlier key does not shadow a populated later key", V2.attest_batch_entries({"atts": [], "entries": [ef("a")]}) == [ef("a")])
check("only empty lists reads []", V2.attest_batch_entries({"atts": [], "entries": []}) == [])
check("empty earlier, non-list later reads []", V2.attest_batch_entries({"atts": [], "entries": "x"}) == [])
check("first non-empty list wins across keys (atts empty, attestations populated)", V2.attest_batch_entries({"atts": [], "attestations": [ef("b")]}) == [ef("b")])
check("entries returned is a copy, not the input list", (lambda b: V2.attest_batch_entries(b) is not b)([ef("a")]))

# ---- qualifying_count_from_batches: aggregate distinct qualifying attesters across batches ----
B1 = {"atts": [ef("a"), ef("b")]}
B2 = {"atts": [ef("b"), ef("c")]}                     # b repeats across batches
check("count distinct across two batches (a,b,c)", V2.qualifying_count_from_batches([B1, B2]) == 3)
check("single batch distinct count", V2.qualifying_count_from_batches([{"atts": [ef("a"), ef("a"), ef("b")]}]) == 2)
check("loose att entry ignored", V2.qualifying_count_from_batches([{"atts": [ef("a"), {"kind": "att", "attester": "b"}]}]) == 1)
check("maker excluded by identity across batches", V2.qualifying_count_from_batches([B1, B2], maker="a") == 2)
check("taker excluded by identity across batches", V2.qualifying_count_from_batches([B1, B2], taker="c") == 2)
check("maker and taker both excluded", V2.qualifying_count_from_batches([B1, B2], maker="a", taker="c") == 1)
check("whitespace-insensitive attester identity (' a' == 'a')", V2.qualifying_count_from_batches([{"atts": [ef(" a"), ef("a")]}]) == 1)
check("blank attester dropped", V2.qualifying_count_from_batches([{"atts": [ef("  "), ef("a")]}]) == 1)
check("empty batches read 0", V2.qualifying_count_from_batches([]) == 0)
check("non-list bodies read 0", V2.qualifying_count_from_batches("x") == 0)
check("None bodies read 0", V2.qualifying_count_from_batches(None) == 0)
check("unrecognized batch shape contributes 0 (fails safe)", V2.qualifying_count_from_batches([{"n": 5}, B1]) == 2)
check("bare list batch body works", V2.qualifying_count_from_batches([[ef("a"), ef("b")]]) == 2)

# ---- the aggregated count feeds release_eligible exactly as qualifying_attesters does ----
P = {"external_final_k": 3}
check("count 3 across batches is release_eligible at k=3", V2.release_eligible(V2.qualifying_count_from_batches([B1, B2]), P) is True)
check("count 2 (maker excluded) is not eligible at k=3", V2.release_eligible(V2.qualifying_count_from_batches([B1, B2], maker="a"), P) is False)

if fails:
    print("\n%d FAILED" % len(fails))
    sys.exit(1)
print("\nall ok")
