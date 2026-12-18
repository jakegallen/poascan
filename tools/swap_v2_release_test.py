"""Swap v2 release block on the per-offer detail (docs/specs/emblem-build-proposal.md workstream 9,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the read-only release summary the /api/v1/swaps/<offer_id>
detail carries when POASCAN_SWAP_V2 is on and the offer is an attested v2 offer:
  * release.external_final_k is the threshold from /api/params (default 3 when absent).
  * release.deadlines is the fill/attest/dead-fill block, None when expires_ts is missing and None per field whose
    param is absent (never guessed).
  * release.release_eligible is present only when a qualifying external-final attester count is known; until the
    attest-batch ingest lands it is left out, never sent as false.
  * a v1 or untagged offer gets no release block (the detail is byte-identical).
  * the list rows never get a release block (this helper is only called on the detail).
  * flag parity: the module stays wired behind the flag, so 146 OpenAPI paths and 63 MCP tools are unchanged off or on.

Run: python3 tools/swap_v2_release_test.py"""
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
from poascan.swap.api import _apply_release

# live /api/params (Dec 11, 2026)
P = {"swap_v2_from_ts": 1797024600, "swap_v2_settle_grace_s": 3600, "swap_v2_attest_window_s": 3600,
     "swap_v2_att_skew_s": 600, "external_final_k": 3}

# ---- the pure release view the host hook wraps ----
v = V2.release_view(1000, P)
check("release_view external_final_k from params", v["external_final_k"] == 3)
check("release_view deadlines compose from expires + params", v["deadlines"] == dict(fill_deadline_ts=4600, attest_deadline_ts=8200, deadfill_refund_after_ts=8800))
check("release_view omits release_eligible when no count", "release_eligible" not in v)
check("release_view external_final_k default when params absent", V2.release_view(1000, {})["external_final_k"] == 3)
check("release_view deadlines None when no expires_ts", V2.release_view(None, P)["deadlines"] is None)
check("release_view release_eligible true at k", V2.release_view(1000, P, 3)["release_eligible"] is True)
check("release_view release_eligible false below k", V2.release_view(1000, P, 2)["release_eligible"] is False)
check("release_view release_eligible true above k", V2.release_view(1000, P, 5)["release_eligible"] is True)
check("release_view bool count omits release_eligible (never guessed)", "release_eligible" not in V2.release_view(1000, P, True))
check("release_view None count omits release_eligible", "release_eligible" not in V2.release_view(1000, P, None))

# ---- external_final_k floors invalid k at the safe default (a 0 or negative k must not release with no attesters) ----
check("external_final_k 0 reads default 3", V2.external_final_k({"external_final_k": 0}) == 3)
check("external_final_k negative reads default 3", V2.external_final_k({"external_final_k": -2}) == 3)
check("external_final_k below 1 (0.5) reads default 3", V2.external_final_k({"external_final_k": 0.5}) == 3)
check("external_final_k 1 is honoured", V2.external_final_k({"external_final_k": 1}) == 1)
check("external_final_k bool reads default 3 (not a number)", V2.external_final_k({"external_final_k": True}) == 3)
check("release_eligible false at count 0 with k=0 (floored)", V2.release_eligible(0, {"external_final_k": 0}) is False)
check("release_view k=0 reports threshold 3, no trivial eligibility", V2.release_view(1000, {"external_final_k": 0}, 0) == dict(external_final_k=3, deadlines=dict(fill_deadline_ts=None, attest_deadline_ts=None, deadfill_refund_after_ts=None), release_eligible=False))

# ---- a non finite param reads as absent (default), never errors a flag-on detail ----
check("external_final_k Infinity reads default 3", V2.external_final_k({"external_final_k": float("inf")}) == 3)
check("external_final_k NaN reads default 3", V2.external_final_k({"external_final_k": float("nan")}) == 3)
check("deadlines Infinity grace reads absent, field None", V2.deadlines(1000, {"swap_v2_settle_grace_s": float("inf")})["fill_deadline_ts"] is None)
check("deadlines NaN window reads absent, field None", V2.deadlines(1000, {"swap_v2_settle_grace_s": 3600, "swap_v2_attest_window_s": float("nan")})["attest_deadline_ts"] is None)

# ---- qualifying_attesters: distinct established external-final attesters, maker and taker excluded ----
XF = lambda who: {"kind": "external-final", "attester": who}
check("qualifying_attesters counts distinct external-final", V2.qualifying_attesters([XF("a"), XF("b"), XF("c")]) == 3)
check("qualifying_attesters ignores a loose att", V2.qualifying_attesters([XF("a"), {"kind": "att", "attester": "b"}]) == 1)
check("qualifying_attesters dedups a repeat attester", V2.qualifying_attesters([XF("a"), XF("a"), XF("b")]) == 2)
check("qualifying_attesters excludes maker and taker", V2.qualifying_attesters([XF("a"), XF("m"), XF("t")], maker="m", taker="t") == 1)
check("qualifying_attesters ignores entry with no identity", V2.qualifying_attesters([XF("a"), {"kind": "external-final"}, {"kind": "external-final", "attester": ""}]) == 1)
check("qualifying_attesters legacy id key", V2.qualifying_attesters([{"kind": "external-final", "id": "a"}, XF("b")]) == 2)
check("qualifying_attesters non-dict entries ignored", V2.qualifying_attesters([XF("a"), None, "x", 7]) == 1)
check("qualifying_attesters non-list reads 0", V2.qualifying_attesters("abc") == 0 and V2.qualifying_attesters(None) == 0)
check("qualifying_attesters None bounds exclude nothing", V2.qualifying_attesters([XF("a"), XF("b")], maker=None, taker=None) == 2)
check("qualifying_attesters strips whitespace so ' a' and 'a' are one", V2.qualifying_attesters([XF(" a"), XF("a"), XF("a ")]) == 1)
check("qualifying_attesters whitespace-only identity ignored", V2.qualifying_attesters([XF("a"), XF("   ")]) == 1)
check("qualifying_attesters keeps case distinct (base58 case-sensitive)", V2.qualifying_attesters([XF("Ab"), XF("ab")]) == 2)
check("qualifying_attesters excludes maker after stripping both sides", V2.qualifying_attesters([XF(" m"), XF("a")], maker="m ") == 1)
check("qualifying_attesters legacy id stripped too", V2.qualifying_attesters([{"kind": "external-final", "id": " a"}, XF("a")]) == 1)
check("qualifying_attesters feeds release_eligible at k", V2.release_eligible(V2.qualifying_attesters([XF("a"), XF("b"), XF("c")]), P) is True)
check("qualifying_attesters feeds release_eligible below k after exclusion", V2.release_eligible(V2.qualifying_attesters([XF("a"), XF("m")], maker="m"), P) is False)

# ---- detail enrichment: a v2 offer gets a release block ----
offer = {"version": 2, "expires_ts": 1000}
_apply_release(offer, P)
check("v2 detail carries a release block", offer.get("release") == dict(external_final_k=3, deadlines=dict(fill_deadline_ts=4600, attest_deadline_ts=8200, deadfill_refund_after_ts=8800)))
check("v2 detail release omits release_eligible without a count", "release_eligible" not in offer["release"])

# ---- a known qualifying count turns release_eligible on ----
offer = {"version": 2, "expires_ts": 1000}
_apply_release(offer, P, 3)
check("v2 detail release_eligible present with a count", offer["release"].get("release_eligible") is True)
offer = {"version": 2, "expires_ts": 1000}
_apply_release(offer, P, 1)
check("v2 detail release_eligible false below k", offer["release"].get("release_eligible") is False)

# ---- a v2 offer with no expires_ts still gets the block, deadlines None (never guessed) ----
offer = {"version": 2}
_apply_release(offer, P)
check("v2 detail with no expires_ts: block present, deadlines None", offer.get("release") == dict(external_final_k=3, deadlines=None))

# ---- empty params: external_final_k default, deadlines all None ----
offer = {"version": 2, "expires_ts": 1000}
_apply_release(offer, {})
check("empty params: external_final_k default 3, deadlines all None", offer["release"] == dict(external_final_k=3, deadlines=dict(fill_deadline_ts=None, attest_deadline_ts=None, deadfill_refund_after_ts=None)))
offer = {"version": 2, "expires_ts": 1000}
_apply_release(offer, None)
check("None params read as empty, not crash", offer["release"]["external_final_k"] == 3)

# ---- a v1 offer is skipped entirely (byte-identical detail) ----
offer = {"version": 1, "expires_ts": 1000}
_apply_release(offer, P)
check("v1 offer gets no release block", "release" not in offer)

# ---- an untagged offer (flag off: _apply_versions never ran) is skipped ----
offer = {"expires_ts": 1000}
_apply_release(offer, P)
check("untagged offer (flag off) gets no release block", "release" not in offer)

# ---- _safe_params: a params read that raises or is missing degrades to {}, never errors the detail ----
import importlib
API = importlib.import_module("poascan.swap.api")   # the submodule; poascan.swap.api as an attribute is the api() function
_orig_H = API.H
class _HRaise:
    def params(self): raise RuntimeError("params down")
class _HNone:
    def params(self): return None
class _HNoHook:
    pass
try:
    API.H = _HRaise()
    check("_safe_params returns {} when params raises", API._safe_params() == {})
    API.H = _HNone()
    check("_safe_params returns {} when params returns None", API._safe_params() == {})
    API.H = _HNoHook()
    check("_safe_params returns {} when host has no params hook", API._safe_params() == {})
    API.H = type("H", (), {"params": staticmethod(lambda: {"external_final_k": 3})})()
    check("_safe_params passes a good params map through", API._safe_params() == {"external_final_k": 3})
finally:
    API.H = _orig_H

# ---- flag parity: 146 paths, 63 tools, off and on ----
from poascan import agentapi as AG
def counts():
    spec = AG.openapi()
    return (len(spec.get("paths", {})), len(AG.tools_list()))
os.environ.pop("POASCAN_SWAP_V2", None)
check("flag off: 146 OpenAPI paths / 63 MCP tools", counts() == (146, 63))
os.environ["POASCAN_SWAP_V2"] = "1"
check("flag on: 146 OpenAPI paths / 63 MCP tools unchanged", counts() == (146, 63))
os.environ.pop("POASCAN_SWAP_V2", None)

# ---- no em or en dash ----
for fn in ("poascan/swapv2.py", "poascan/swap/api.py", "poascan/swap/host_poascan.py", "tools/swap_v2_release_test.py"):
    s = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    check(f"{fn}: no em or en dash", "\u2014" not in s and "\u2013" not in s)

print(f"\n{len(fails)} failed" if fails else "\nall passed")
sys.exit(1 if fails else 0)
