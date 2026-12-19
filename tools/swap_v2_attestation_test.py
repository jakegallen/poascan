"""Swap v2 attestation progress and the held landing warning (docs/specs/emblem-build-proposal.md workstream 9 S11.2,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the two things the flag turns on for a v2 offer row:
  * swapv2.attest_pair: the read-only (qualified, required) pair, required = external_final_k from /api/params, None
    until the node publishes a qualified external-final count (payment_attestations is not it).
  * api._apply_v2_attestation: a v2 row drops payment_attestations (not progress toward k), gains attestation_progress
    only when a qualified count is known, and a held v2 row that carries fill evidence stops showing "Payment not
    landed" (payment_landed reads true). A held v2 row with no fill evidence keeps whatever the node sent, so a
    node-published payment_landed false is never overwritten on held alone. A v1 row and an untagged row are untouched,
    so /api/v1/swaps is byte-identical with the flag off.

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

# v2 held WITH fill evidence (node fill attestations), payment_attestations 7, no qualified field: no progress tag,
# landing warning cleared because a fill exists on the row
r_held = row(offer_id="held", fill_attestations=2)
# v2 held, qualified count published AND fill evidence: attestation_progress pair, payment_attestations still dropped
r_qual = row(offer_id="qual", qualified_attestations=2, fill_ts=1700000000)
# S11.2 nice-to-have 1: v2 held, node published payment_landed false, NO fill evidence: the false and the warning are
# left as the node sent them, never overwritten on held alone
r_nofill = row(offer_id="nofill", payment_landed=False)
# v2 held, no fill evidence and no node landing published: the warning stays, payment_landed is not forced true
r_unknown = row(offer_id="unknown")
# a v1 held row must be untouched (keeps payment_attestations and the warning, no pair)
r_v1 = row(offer_id="v1", version=1)
# an untagged row (no version) must be untouched
r_untag = row(offer_id="untag"); r_untag.pop("version")
# a v2 open row with no warning: payment_attestations still dropped, no warning forced, payment_landed not added
r_open = row(offer_id="open", status="open", node_state=None, state_label="Open", warning=None)
r_open.pop("payment_attestations")
# S11.2 nice-to-have 6: an empty attestation set is not a fill. fill_attestations 0 or [] must NOT clear the warning
# or force payment_landed true; a positive count or a non-empty list is a fill and does.
r_fa_zero = row(offer_id="fazero", fill_attestations=0)
r_fa_empty = row(offer_id="faempty", fill_attestations=[])
r_fa_list = row(offer_id="falist", fill_attestations=[{"by": "n1"}])
# nice-to-have 1 (new): a string fill_attestations is not a recognised count, so even "0" (truthy) is not a fill,
# and "3" is not read as a count either; only a positive int or a non-empty list clears the warning.
r_fa_str0 = row(offer_id="fastr0", fill_attestations="0")
r_fa_str3 = row(offer_id="fastr3", fill_attestations="3")

rows = [r_held, r_qual, r_nofill, r_unknown, r_v1, r_untag, r_open, r_fa_zero, r_fa_empty, r_fa_list, r_fa_str0, r_fa_str3]
A._apply_v2_attestation(rows, PARAMS)

check("v2 held: payment_attestations dropped", "payment_attestations" not in r_held)
check("v2 held: no attestation_progress without a qualified count", "attestation_progress" not in r_held)
check("v2 held with fill: landing warning cleared", r_held["warning"] is None)
check("v2 held with fill: payment_landed reads true", r_held.get("payment_landed") is True)
check("v2 held no fill, node false: payment_landed stays false", r_nofill.get("payment_landed") is False)
check("v2 held no fill, node false: warning kept", r_nofill["warning"] == A.PENDING_WARNING)
check("v2 held no fill, unknown landing: warning kept", r_unknown["warning"] == A.PENDING_WARNING)
check("v2 held no fill, unknown landing: payment_landed not forced", "payment_landed" not in r_unknown)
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
check("v2 held fill_attestations 0: not a fill, warning kept", r_fa_zero["warning"] == A.PENDING_WARNING)
check("v2 held fill_attestations 0: payment_landed not forced", "payment_landed" not in r_fa_zero)
check("v2 held fill_attestations []: not a fill, warning kept", r_fa_empty["warning"] == A.PENDING_WARNING)
check("v2 held fill_attestations []: payment_landed not forced", "payment_landed" not in r_fa_empty)
check("v2 held fill_attestations non-empty list: is a fill, warning cleared", r_fa_list["warning"] is None)
check("v2 held fill_attestations non-empty list: payment_landed true", r_fa_list.get("payment_landed") is True)
check("v2 held fill_attestations string '0': not a fill, warning kept", r_fa_str0["warning"] == A.PENDING_WARNING)
check("v2 held fill_attestations string '0': payment_landed not forced", "payment_landed" not in r_fa_str0)
check("v2 held fill_attestations string '3': not a count, warning kept", r_fa_str3["warning"] == A.PENDING_WARNING)
check("v2 held fill_attestations string '3': payment_landed not forced", "payment_landed" not in r_fa_str3)

# the pass only touches v2 rows, so with no version tagged (flag off never tags) nothing changes
flagoff = [dict(status="held", warning=A.PENDING_WARNING, payment_attestations=7)]
before = [dict(r) for r in flagoff]
A._apply_v2_attestation(flagoff, PARAMS)
check("untagged rows unchanged (flag-off shape)", flagoff == before)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall passed")
sys.exit(1 if fails else 0)
