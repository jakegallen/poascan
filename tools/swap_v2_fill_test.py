"""Swap v2 fill proof/payer on the per-offer detail (docs/specs/emblem-build-proposal.md workstream 9,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the proof {chain, ref, raw} and payer fields that only the
/api/v1/swaps/<offer_id> detail carries when POASCAN_SWAP_V2 is on and the offer is an attested v2 fill:
  * proof reads chain and ref as a non-empty string or is omitted, raw passes through as stored (string or dict).
  * payer binds only from the offer's taker_chains map on the proof chain, never guessed from anything else.
  * a v1 offer, or a body with no proof dict, adds nothing (the detail is byte-identical).
  * the list rows never get proof/payer (this helper is only called on the detail).

Run: python3 tools/swap_v2_fill_test.py"""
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
from poascan.swap.api import _apply_fill_proof, _v2_has_fill

# ---- the shared parser the host hook wraps (pure, no DB) ----
tc = {"solana": "SoLpayerADDR", "ethereum": "0xETHpayer"}
p = V2.parse_fill({"proof": {"chain": "solana", "ref": "sig123", "raw": "0xraw"}}, tc)
check("parse_fill binds payer from the chains-map", p == {"chain": "solana", "ref": "sig123", "raw": "0xraw", "payer": "SoLpayerADDR"})
check("parse_fill no proof dict is None", V2.parse_fill({"want": {}}, tc) is None)
check("parse_fill non-dict body is None", V2.parse_fill("x", tc) is None)
check("parse_fill payer None when chains-map lacks the chain", V2.parse_fill({"proof": {"chain": "base", "ref": "r"}}, tc)["payer"] is None)
check("parse_fill payer None when taker_chains absent", V2.parse_fill({"proof": {"chain": "solana", "ref": "r"}}, None)["payer"] is None)
check("parse_fill blank chain/ref read None", V2.parse_fill({"proof": {"chain": "", "ref": 5}}, tc) == {"chain": None, "ref": None, "raw": None, "payer": None})
raw_dict = {"tx": "0xabc", "block": 10}
check("parse_fill raw dict passes through", V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": raw_dict}}, tc)["raw"] == raw_dict)

# ---- raw size cap: a hostile/oversized on-chain reference is bounded, not carried whole, on the detail ----
big_str = "x" * (V2.RAW_MAX_CHARS + 500)
capped = V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": big_str}}, tc)["raw"]
check("oversized raw string truncated to the cap plus marker", capped == big_str[:V2.RAW_MAX_CHARS] + "...[truncated]")
at_cap = "y" * V2.RAW_MAX_CHARS
check("raw string at the cap passes through whole", V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": at_cap}}, tc)["raw"] == at_cap)
big_dict = {"blob": "z" * (V2.RAW_MAX_CHARS + 50)}
capped_d = V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": big_dict}}, tc)["raw"]
check("oversized raw dict summarized", isinstance(capped_d, dict) and capped_d.get("_truncated") is True and capped_d.get("chars") > V2.RAW_MAX_CHARS)
check("small raw dict still passes through", V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": {"a": 1}}}, tc)["raw"] == {"a": 1})
small_set = V2.parse_fill({"proof": {"chain": "solana", "ref": "r", "raw": {"s": {1, 2, 3}}}}, tc)["raw"]
check("small raw with a non-JSON-native value does not raise and passes through", small_set == {"s": {1, 2, 3}})

# ---- detail enrichment: a v2 offer gets proof and payer ----
offer = {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, {"proof": {"chain": "solana", "ref": "sig123", "raw": "0xraw"}})
check("v2 detail carries proof", offer.get("proof") == {"chain": "solana", "ref": "sig123", "raw": "0xraw"})
check("v2 detail carries payer from taker_chains", offer.get("payer") == "SoLpayerADDR")

# ---- payer omitted when the proof chain is not in taker_chains (never guessed) ----
offer = {"version": 2, "taker_chains": {"ethereum": "0xETHpayer"}}
_apply_fill_proof(offer, {"proof": {"chain": "solana", "ref": "sig123"}})
check("proof present without raw", offer.get("proof") == {"chain": "solana", "ref": "sig123"})
check("payer omitted when chain not in taker_chains", "payer" not in offer)

# ---- no taker_chains at all: payer never appears ----
offer = {"version": 2}
_apply_fill_proof(offer, {"proof": {"chain": "solana", "ref": "sig123"}})
check("payer omitted when no taker_chains", "payer" not in offer and offer.get("proof") == {"chain": "solana", "ref": "sig123"})

# ---- a body with no proof adds nothing (byte-identical detail) ----
offer = {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, {"recv_sig": "v1receipt"})
check("no proof dict leaves the v2 detail untouched", offer == {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}})
offer = {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, None)
check("None fill body leaves the v2 detail untouched", offer == {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}})

# ---- a blank proof (all fields empty) adds nothing ----
offer = {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, {"proof": {"chain": "", "ref": ""}})
check("blank proof adds neither proof nor payer", offer == {"version": 2, "taker_chains": {"solana": "SoLpayerADDR"}})

# ---- _v2_has_fill count typing: a whole-number float counts, a non-integral float does not ----
# JSON often decodes a whole-number attestation count as 3.0; that must read as a fill the same as 3, while a
# non-integral float, zero/negative floats, nan, inf, a bool, a string count and an empty list are never a fill.
check("fill_attestations 3 (int) is a fill", _v2_has_fill({"fill_attestations": 3}) is True)
check("fill_attestations 3.0 (integral float) is a fill", _v2_has_fill({"fill_attestations": 3.0}) is True)
check("fill_attestations 2.5 (non-integral float) is not a fill", _v2_has_fill({"fill_attestations": 2.5}) is False)
check("fill_attestations 0.0 is not a fill", _v2_has_fill({"fill_attestations": 0.0}) is False)
check("fill_attestations -1.0 is not a fill", _v2_has_fill({"fill_attestations": -1.0}) is False)
check("fill_attestations nan is not a fill", _v2_has_fill({"fill_attestations": float("nan")}) is False)
check("fill_attestations inf is not a fill", _v2_has_fill({"fill_attestations": float("inf")}) is False)
check("fill_attestations True (bool) is not a fill", _v2_has_fill({"fill_attestations": True}) is False)
check("fill_attestations '3' (string) is not a fill", _v2_has_fill({"fill_attestations": "3"}) is False)
check("fill_attestations 0 (int) is not a fill", _v2_has_fill({"fill_attestations": 0}) is False)
check("fill_attestations [] (empty list) is not a fill", _v2_has_fill({"fill_attestations": []}) is False)
check("fill_attestations non-empty list is a fill", _v2_has_fill({"fill_attestations": ["a"]}) is True)
check("node_state filled is a fill", _v2_has_fill({"node_state": "filled"}) is True)
check("no fill evidence is not a fill", _v2_has_fill({"node_state": "held"}) is False)

# ---- a v1 offer is skipped entirely, even with a proof body (detail-only by version) ----
offer = {"version": 1, "taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, {"proof": {"chain": "solana", "ref": "sig123", "raw": "0xraw"}})
check("v1 offer gets no proof", "proof" not in offer and "payer" not in offer)

# ---- an offer with no version tag (flag off: _apply_versions never ran) is skipped ----
offer = {"taker_chains": {"solana": "SoLpayerADDR"}}
_apply_fill_proof(offer, {"proof": {"chain": "solana", "ref": "sig123"}})
check("untagged offer (flag off) gets no proof", "proof" not in offer and "payer" not in offer)

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
