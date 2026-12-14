"""Swap v2 attestation progress and the held landing warning (docs/specs/emblem-build-proposal.md workstream 9 S11.2,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the two things the flag turns on for a v2 offer row:
  * swapv2.attest_pair: the read-only (qualified, required) pair, required = external_final_k from /api/params, None
    until the node publishes a qualified external-final count (payment_attestations is not it).
  * api._apply_v2_attestation: a v2 row drops payment_attestations (not progress toward k), gains attestation_progress
    only when a qualified count is known, and a held v2 row never shows "Payment not landed" (payment_landed reads
    true). A v1 row and an untagged row are untouched, so /api/v1/swaps is byte-identical with the flag off.

Route-shape parity with the flag off is already proven by tools/swap_v2_route_test.py (the on()/off() gate skips this
whole block when off). Run: python3 tools/swap_v2_attestation_test.py"""
import os
import sys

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
import poascan.swap.api  # noqa: F401  (the package re-exports api(); fetch the module from sys.modules)
A = sys.modules["poascan.swap.api"]

PARAMS = {"external_final_k": 3}

# ---------------- swapv2.attest_pair ----------------
check("pair: qualified 2, required 3 from params", V2.attest_pair(2, PARAMS) == {"qualified": 2, "required": 3})
check("pair: required reads external_final_k", V2.attest_pair(1, {"external_final_k": 5}) == {"qualified": 1, "required": 5})
check("pair: required default 3 when param absent", V2.attest_pair(0, {}) == {"qualified": 0, "required": 3})
check("pair: None when count unknown", V2.attest_pair(None, PARAMS) is None)
check("pair: bool count is not a count", V2.attest_pair(True, PARAMS) is None)
check("pair: negative count is unknown", V2.attest_pair(-1, PARAMS) is None)
check("pair: string count is unknown", V2.attest_pair("2", PARAMS) is None)

# ---------------- api._apply_v2_attestation ----------------
def row(**kw):
    base = dict(status="held", node_state="held", state_label="Pending", version=2,
                warning=A.PENDING_WARNING, payment_attestations=7)
    base.update(kw); return base

# v2 held, payment_attestations 7, no qualified field: no progress tag, no landed warning
r_held = row(offer_id="held")
# v2 held, qualified count published: attestation_progress pair, payment_attestations still dropped
r_qual = row(offer_id="qual", qualified_attestations=2)
# a v1 held row must be untouched (keeps payment_attestations and the warning, no pair)
r_v1 = row(offer_id="v1", version=1)
# an untagged row (no version) must be untouched
r_untag = row(offer_id="untag"); r_untag.pop("version")
# a v2 open row with no warning: payment_attestations still dropped, no warning forced, payment_landed not added
r_open = row(offer_id="open", status="open", node_state=None, state_label="Open", warning=None)
r_open.pop("payment_attestations")

rows = [r_held, r_qual, r_v1, r_untag, r_open]
A._apply_v2_attestation(rows, PARAMS)

check("v2 held: payment_attestations dropped", "payment_attestations" not in r_held)
check("v2 held: no attestation_progress without a qualified count", "attestation_progress" not in r_held)
check("v2 held: landing warning cleared", r_held["warning"] is None)
check("v2 held: payment_landed reads true", r_held.get("payment_landed") is True)
check("v2 qual: attestation_progress pair", r_qual.get("attestation_progress") == {"qualified": 2, "required": 3})
check("v2 qual: payment_attestations dropped", "payment_attestations" not in r_qual)
check("v2 qual: qualified_attestations kept (node truth)", r_qual.get("qualified_attestations") == 2)
check("v1 held: payment_attestations kept", r_v1.get("payment_attestations") == 7)
check("v1 held: warning kept", r_v1["warning"] == A.PENDING_WARNING)
check("v1 held: no attestation_progress", "attestation_progress" not in r_v1)
check("v1 held: payment_landed not forced", "payment_landed" not in r_v1)
check("untagged: payment_attestations kept", r_untag.get("payment_attestations") == 7)
check("untagged: warning kept", r_untag["warning"] == A.PENDING_WARNING)
check("v2 open: payment_attestations absent stays absent", "payment_attestations" not in r_open)
check("v2 open: warning stays None", r_open["warning"] is None)
check("v2 open: payment_landed not forced", "payment_landed" not in r_open)

# the pass only touches v2 rows, so with no version tagged (flag off never tags) nothing changes
flagoff = [dict(status="held", warning=A.PENDING_WARNING, payment_attestations=7)]
before = [dict(r) for r in flagoff]
A._apply_v2_attestation(flagoff, PARAMS)
check("untagged rows unchanged (flag-off shape)", flagoff == before)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall passed")
sys.exit(1 if fails else 0)
