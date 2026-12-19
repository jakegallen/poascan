"""Swap v2 read helpers (docs/specs/emblem-build-proposal.md workstream 9, POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers offer version detection from the tx body (the /api/swaps rows
carry no v or release), the fill/attest/dead-fill deadline math from /api/params, the external-final attestation
predicate (a loose {"kind": "att"} never counts), and flag parity: the module is not yet wired, so the 146 OpenAPI
paths and 63 MCP tools are unchanged whether POASCAN_SWAP_V2 is off or on.

Run: python3 tools/swap_v2_scan_test.py"""
import os, sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_SWAP_V2",):
    os.environ.pop(k, None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import swapv2 as V2

# live /api/params (Dec 11, 2026)
P = {"swap_v2_from_ts": 1797024600, "swap_v2_settle_grace_s": 3600, "swap_v2_attest_window_s": 3600,
     "swap_v2_att_skew_s": 600, "external_final_k": 3, "external_final_attesters": "established"}

# ---------------- flag ----------------
check("POASCAN_SWAP_V2 defaults off", V2.swap_v2_on() is False)
for v in ("1", "true"):
    os.environ["POASCAN_SWAP_V2"] = v
    check(f"{v!r} -> on", V2.swap_v2_on() is True)
for v in ("", "0", "off", "false", "no", "on", "yes", "TRUE", "True", "True ", "disabled", "flase", "2"):
    os.environ["POASCAN_SWAP_V2"] = v
    check(f"{v!r} -> off", V2.swap_v2_on() is False)
os.environ.pop("POASCAN_SWAP_V2", None)

# ---------------- offer version detection (spec 1) ----------------
sol = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": "1.5"}}
eth_eth = {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "ethereum", "amount": "0.2"}}
eth_base = {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "base", "amount": "0.2"}}
check("v2 SOL/solana -> (2, attested)", V2.detect_version(sol) == (2, "attested"))
check("v2 ETH/ethereum -> (2, attested)", V2.detect_version(eth_eth) == (2, "attested"))
check("v2 ETH/base -> (2, attested)", V2.detect_version(eth_base) == (2, "attested"))
check("is_v2 true for an attested native offer", V2.is_v2(sol) is True)

# v:2 but a non-native pair is not a v2 attested offer
eth_poly = {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "polygon", "amount": "0.2"}}
usdc = {"v": 2, "release": "attested", "want": {"asset": "USDC", "chain": "solana", "amount": "100"}}
check("v2 marker on ETH/polygon -> v1 (not a native pair)", V2.detect_version(eth_poly) == (1, "receipt"))
check("v2 marker on USDC/solana -> v1 (not native)", V2.detect_version(usdc) == (1, "receipt"))

# missing or wrong markers -> v1 receipt
check("release missing -> v1", V2.detect_version({"v": 2, "want": {"asset": "SOL", "chain": "solana"}}) == (1, "receipt"))
check("v missing -> v1", V2.detect_version({"release": "attested", "want": {"asset": "SOL", "chain": "solana"}}) == (1, "receipt"))
check("v:1 receipt offer -> v1", V2.detect_version({"v": 1, "want": {"asset": "SOL", "chain": "solana"}}) == (1, "receipt"))
check("no v at all (classic) -> v1", V2.detect_version({"want": {"asset": "SOL", "chain": "solana"}}) == (1, "receipt"))
check("non-dict body -> v1", V2.detect_version(None) == (1, "receipt"))
check("is_v2 false for a classic offer", V2.is_v2({"want": {"asset": "SOL", "chain": "solana"}}) is False)

# ---------------- deadline math (spec 3) ----------------
dl = V2.deadlines(1000, P)
check("fill_deadline_ts = expires + settle_grace", dl["fill_deadline_ts"] == 1000 + 3600)
check("attest_deadline_ts (D) = fill + attest_window", dl["attest_deadline_ts"] == 1000 + 3600 + 3600)
check("deadfill_refund_after_ts = D + att_skew", dl["deadfill_refund_after_ts"] == 1000 + 3600 + 3600 + 600)
check("no expires_ts -> None", V2.deadlines(None, P) is None)
check("bool expires_ts -> None", V2.deadlines(True, P) is None)
# a missing param leaves its field and everything downstream None, never guessed
part = V2.deadlines(1000, {"swap_v2_settle_grace_s": 3600})
check("missing attest_window -> D and refund None, fill set", part["fill_deadline_ts"] == 4600 and part["attest_deadline_ts"] is None and part["deadfill_refund_after_ts"] is None)
check("missing settle_grace -> all three None", V2.deadlines(1000, {}) == dict(fill_deadline_ts=None, attest_deadline_ts=None, deadfill_refund_after_ts=None))

# ---------------- external-final attestations (spec 3, 7c) ----------------
check("external_final_k from params", V2.external_final_k(P) == 3)
check("external_final_k default when absent", V2.external_final_k({}) == 3)
check("external-final entry counts", V2.is_external_final({"kind": "external-final", "by": "poa1abc"}) is True)
check("loose att does not count", V2.is_external_final({"kind": "att", "by": "poa1abc"}) is False)
check("non-dict attestation does not count", V2.is_external_final("external-final") is False)
check("release eligible at k", V2.release_eligible(3, P) is True)
check("release eligible above k", V2.release_eligible(4, P) is True)
check("not eligible below k", V2.release_eligible(2, P) is False)
check("non-int count not eligible", V2.release_eligible(None, P) is False)
check("bool count not eligible", V2.release_eligible(True, P) is False)

# ---------------- swap-fill v2 parse and payer binding (spec 7a) ----------------
tc = {"solana": "SoLtakerAddr11111111111111111111111111111", "ethereum": "0xtaker0000000000000000000000000000000000"}
fill = {"proof": {"chain": "solana", "ref": "5xSig", "raw": {"slot": 42, "sig": "5xSig"}}}
pf = V2.parse_fill(fill, tc)
check("fill proof chain", pf["chain"] == "solana")
check("fill proof ref", pf["ref"] == "5xSig")
check("fill proof raw passes through", pf["raw"] == {"slot": 42, "sig": "5xSig"})
check("payer bound from taker chains-map", pf["payer"] == tc["solana"])
# no recv_sig on a v2 fill must not fail (the receipt sig is the v1 model)
check("v2 fill without recv_sig still parses", "recv_sig" not in fill["proof"] and V2.parse_fill(fill, tc) is not None)
# an eth fill binds the eth payer
eth_fill = {"proof": {"chain": "ethereum", "ref": "0xdeadbeef", "raw": "0xdeadbeef"}}
check("eth payer bound", V2.parse_fill(eth_fill, tc)["payer"] == tc["ethereum"])
# payer is None, never guessed, when the map lacks the proof chain or is absent
check("payer None when chain not in map", V2.parse_fill({"proof": {"chain": "base", "ref": "0xr"}}, tc)["payer"] is None)
check("payer None when no taker_chains", V2.parse_fill(fill, None)["payer"] is None)
check("payer None when taker_chains not a dict", V2.parse_fill(fill, "nope")["payer"] is None)
# partial or blank proof fields read as absent, parse still returns a dict (receipt model is v1 only)
blank = V2.parse_fill({"proof": {"chain": "", "ref": None}}, tc)
check("blank proof chain -> None", blank["chain"] is None)
check("blank proof ref -> None", blank["ref"] is None and blank["raw"] is None and blank["payer"] is None)
# nothing to read -> None
check("no proof dict -> None", V2.parse_fill({"ref": "top-level"}, tc) is None)
check("non-dict body -> None", V2.parse_fill(None, tc) is None)
check("non-dict proof -> None", V2.parse_fill({"proof": "nope"}, tc) is None)

# ---------------- flag parity: 146 paths, 63 tools, off and on ----------------
from poascan import agentapi as AG
def counts():
    spec = AG.openapi()
    return (len(spec.get("paths", {})), len(AG.tools_list()))
os.environ.pop("POASCAN_SWAP_V2", None)
check("flag off: 146 OpenAPI paths / 63 MCP tools", counts() == (146, 63))
os.environ["POASCAN_SWAP_V2"] = "1"
check("flag on (unwired): 146 OpenAPI paths / 63 MCP tools unchanged", counts() == (146, 63))
os.environ.pop("POASCAN_SWAP_V2", None)

# ---------------- no em or en dash ----------------
for fn in ("poascan/swapv2.py", "tools/swap_v2_scan_test.py"):
    s = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    check(f"{fn}: no em or en dash", "\u2014" not in s and "\u2013" not in s)

print(f"\n{len(fails)} failed" if fails else "\nall passed")
sys.exit(1 if fails else 0)
