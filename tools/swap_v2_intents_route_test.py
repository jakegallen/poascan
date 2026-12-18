"""WS9 (POASCAN_SWAP_V2, off by default): the item-5 per-offer v2 intents route, the offer qualifying-count ingest
that feeds _apply_release, and the swaprefund attestation tag reading the qualified count (not payment_attestations).

Pure, in-process, no network and no database:
  * swapv2.offer_qualifying_count: the node-published qualified_attestations wins when present; otherwise it is ingested
    from the offer's attest-batch entries (external-final only, maker and taker excluded); None when neither is known
    (so release_eligible is left out, never read as not-eligible).
  * GET /api/swap-v2-intents/<id> (api._build): only a lowercase-or-mixed 64-hex id routes (the id is lowercased); the
    host helper returning None (flag off, bad id, or no good read) is a 404 (KeyError), so the route is absent with the
    flag off; a stubbed rows list returns {offer, intents}. A non-hex path does not match the route.
  * swaprefund.state_html / held_detail_rows show the qualified_attestations count, never payment_attestations.

Run: python3 tools/swap_v2_intents_route_test.py
"""
import os
import sys
import tempfile

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "intents.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
os.environ.pop("POASCAN_SWAP_V2", None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from poascan import swapv2 as V2            # noqa: E402
from poascan import swaprefund as SR         # noqa: E402
import importlib                              # noqa: E402
API = importlib.import_module('poascan.swap.api')   # the submodule, not the package __init__'s api()
from poascan.swap import host as H           # noqa: E402

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


ef = lambda who: {"kind": "external-final", "attester": who}
HEX = "a" * 64

# ---- offer_qualifying_count ----
check("node qualified_attestations wins", V2.offer_qualifying_count({"qualified_attestations": 2}, {"atts": [ef("a"), ef("b"), ef("c")]}) == 2)
check("node count 0 is honored, not re-ingested", V2.offer_qualifying_count({"qualified_attestations": 0}, {"atts": [ef("a")]}) == 0)
check("ingest from attest-batch when no node count", V2.offer_qualifying_count({}, {"atts": [ef("a"), ef("b"), ef("a")]}) == 2)
check("ingest excludes maker and taker", V2.offer_qualifying_count({"maker": "a", "taker": "b"}, {"atts": [ef("a"), ef("b"), ef("c")]}) == 1)
check("loose att does not count", V2.offer_qualifying_count({}, {"atts": [{"kind": "att", "attester": "a"}]}) == 0)
check("no node count and no entries is None (not 0)", V2.offer_qualifying_count({}, None) is None)
check("unrecognized body is None (never guessed)", V2.offer_qualifying_count({}, {"n": 3}) is None)
check("non-dict offer is None", V2.offer_qualifying_count("x", {"atts": [ef("a")]}) is None)
check("bad node count falls back to ingest", V2.offer_qualifying_count({"qualified_attestations": True}, {"atts": [ef("a")]}) == 1)

# ---- GET /api/swap-v2-intents/<id> route (api._build), host stubbed ----
real = getattr(H, "swap_v2_intents", None)
try:
    H.swap_v2_intents = lambda oid: None   # flag off / bad id / no read
    try:
        API._build("/api/swap-v2-intents/" + HEX)
        check("intents route: None from host is a 404", False)
    except KeyError:
        check("intents route: None from host is a 404", True)

    seen = {}
    H.swap_v2_intents = lambda oid: (seen.__setitem__("oid", oid) or [{"taker": "poa1x", "state": "reserved"}])
    data, is_list = API._build("/api/swap-v2-intents/" + "A" * 64)
    check("intents route: lowercases the offer id for the host", seen.get("oid") == HEX)
    check("intents route: returns the lowercased offer", data.get("offer") == HEX)
    check("intents route: passes the host rows through as intents", data.get("intents") == [{"taker": "poa1x", "state": "reserved"}])
    check("intents route: not a list body", is_list is False)

    try:
        API._build("/api/swap-v2-intents/not-hex")
        check("intents route: a non-hex id does not match the route", False)
    except KeyError:
        check("intents route: a non-hex id does not match the route", True)
finally:
    if real is not None:
        H.swap_v2_intents = real

# ---- swaprefund shows the qualified count, never payment_attestations ----
o = {"status": "held", "payment_attestations": 9, "qualified_attestations": 2}
html = SR.state_html(o, counts=True)
check("state_html shows the qualified count", "2 attestations" in html)
check("state_html does not show payment_attestations as progress", "9 attestations" not in html)
rows = dict(SR.held_detail_rows({"status": "held", "payment_attestations": 9, "qualified_attestations": 2}))
check("held_detail_rows carries Qualified attestations", rows.get("Qualified attestations") == "2")
check("held_detail_rows has no Payment attestations row", "Payment attestations" not in rows)

print()
if fails:
    print("%d failure(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all passed")
