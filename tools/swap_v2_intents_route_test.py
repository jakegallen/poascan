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

# ---- GET /api/swap-v2-intents/<id> route (api.api, OUTSIDE the cached build), gates + host stubbed ----
# The route is gated on a LOCAL check (flag on, S.offer exists+open, v2) BEFORE any minepoa read, so an arbitrary 64-hex
# id can never fan out an upstream fetch. Stub H.swap_v2_on, S.offer, S.offer_bodies, H.swap_v2_version, H.swap_v2_intents.
_sv = {k: getattr(API.H, k, None) for k in ("swap_v2_on", "swap_v2_version", "swap_v2_intents")}
_so, _sob = API.S.offer, API.S.offer_bodies


def route(oid, s_offer=None, v2=True, intents=None):
    seen = {}
    API.H.swap_v2_on = lambda: True
    API.S.offer = lambda o: s_offer
    API.S.offer_bodies = lambda ids: {HEX: {"v": 2}} if s_offer else {}
    API.H.swap_v2_version = lambda b: (2 if v2 else 1, "attested" if v2 else "receipt")
    API.H.swap_v2_intents = lambda o: (seen.__setitem__("oid", o) or intents)
    try:
        d, is_list = API.api("/api/swap-v2-intents/" + oid, {})
        return ("ok", d, is_list, seen)
    except API.MissingOffer:
        return ("missing", None, None, seen)
    except KeyError:
        return ("absent", None, None, seen)


try:
    API.H.swap_v2_on = lambda: False
    try:
        API.api("/api/swap-v2-intents/" + HEX, {}); check("flag off: route absent (KeyError/404)", False)
    except KeyError:
        check("flag off: route absent (KeyError/404)", True)

    check("unknown offer: 404, no upstream read", route(HEX, s_offer=None, intents=[{"x": 1}])[0] == "missing")
    check("not-open offer: 404", route(HEX, s_offer={"status": "cancelled"}, intents=[{"x": 1}])[0] == "missing")
    check("open but not v2: 404, no upstream read", route(HEX, s_offer={"status": "open"}, v2=False, intents=[{"x": 1}])[3].get("oid") is None)
    check("open v2 but no good read: 404", route(HEX, s_offer={"status": "open"}, v2=True, intents=None)[0] == "missing")
    kind, d, is_list, seen = route("A" * 64, s_offer={"status": "open"}, v2=True, intents=[{"taker": "poa1x", "state": "reserved"}])
    check("open v2: returns the lowercased offer + intents", kind == "ok" and d.get("offer") == HEX and d.get("intents") == [{"taker": "poa1x", "state": "reserved"}] and is_list is False)
    check("open v2: the host is called with the lowercased id", seen.get("oid") == HEX)
    check("a non-hex id does not match the route regex", API.INTENTS.match("/api/swap-v2-intents/not-hex") is None)
finally:
    for k, v in _sv.items():
        if v is not None:
            setattr(API.H, k, v)
    API.S.offer, API.S.offer_bodies = _so, _sob

# ---- swaprefund: flag on + v2 shows the qualified count; flag off OR v1 keeps payment_attestations (byte-identical) ----
os.environ["POASCAN_SWAP_V2"] = "1"
ov2 = {"status": "held", "version": 2, "payment_attestations": 9, "qualified_attestations": 2}
html = SR.state_html(ov2, counts=True)
check("flag on + v2: state_html shows the qualified count, not payment_attestations", "2 attestations" in html and "9 attestations" not in html)
rows = dict(SR.held_detail_rows(ov2))
check("flag on + v2: held_detail_rows carries Qualified attestations", rows.get("Qualified attestations") == "2" and "Payment attestations" not in rows)
# a v1 offer, flag on: unchanged (payment_attestations)
html_v1 = SR.state_html({"status": "held", "payment_attestations": 9, "qualified_attestations": 2}, counts=True)
check("flag on + v1 offer: state_html keeps payment_attestations", "9 attestations" in html_v1)
# flag off: byte-identical, payment_attestations
os.environ["POASCAN_SWAP_V2"] = "0"
check("flag off: state_html shows payment_attestations (byte-identical)", "9 attestations" in SR.state_html({"status": "held", "payment_attestations": 9, "qualified_attestations": 2}, counts=True))
check("flag off: held_detail_rows keeps Payment attestations", dict(SR.held_detail_rows({"status": "held", "payment_attestations": 9})).get("Payment attestations") == "9")
os.environ.pop("POASCAN_SWAP_V2", None)

print()
if fails:
    print("%d failure(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all passed")
