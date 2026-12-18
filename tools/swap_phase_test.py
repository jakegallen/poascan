"""Read node payment_landed, payment_attestations and fill_attestations when published.

New names first; the dropped phase and qualified_attestations names are a fallback.
Missing or garbage stays unknown (a missing payment_landed is never false or 0).
Fixture-backed, in-process, no network. Run: python3 tools/swap_phase_test.py
"""
import os, sys, tempfile, time
from unittest import mock
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "p.db"), POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="4", POASCAN_SERVE_RESERVE="2",
                  POASCAN_HEAVY_WAIT="0.2", POASCAN_SWAP_EVIDENCE="")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, swaprefund as SR
import importlib
IX = importlib.import_module("poascan.swap.indexer")
SA = importlib.import_module("poascan.swap.api")
SS = importlib.import_module("poascan.swap.store")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in s for c in DASH)

db.init()
NOW = int(time.time())

def offer(oid, **k):
    o = dict(offer_id=oid, maker="poa1maker" + "x" * 30, poa=1000.0, chain="solana", asset="SOL", want=0.5, pay_to="So1",
             expires_ts=NOW + 3600, created_ts=NOW - 600, status="open", fee_bp=100, last_open_seen=NOW, updated=NOW)
    o.update(k)
    cols = ",".join(o)
    db.write(f"INSERT OR REPLACE INTO swaps({cols}) VALUES({','.join('?' * len(o))})", tuple(o.values()))

def enrich_one(oid):
    SA._rc.clear()
    return {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[oid]

H1, H2, F1 = "a" * 64, "b" * 64, "c" * 64
offer(H1, status="filled", fill_txid="d" * 64, fill_ts=NOW - 100, taker="poa1taker" + "y" * 30)
offer(H2, status="open")
offer(F1, status="filled", fill_txid="e" * 64, fill_ts=NOW - 200, taker="poa1taker" + "y" * 30)

# ---- parser: present, absent, garbage ----
# tuple: state, payment_landed, payment_attestations, fill_attestations, phase, qualified_attestations
check("absent fields stay unknown",
      IX._node_doc({"state": "held"}) == ("held", None, None, None, None, None))
check("a missing payment_landed is not false",
      IX._node_doc({"state": "held", "payment_attestations": 2})[1] is None
      and IX._node_doc({"state": "held"})[1] is not False)
check("valid new names are read from a per-id body",
      IX._node_doc({"state": "held", "payment_landed": False, "payment_attestations": 0,
                    "fill_attestations": 1}) == ("held", False, 0, 1, None, None))
check("offer wrapper, landed true, and a fill_attestations list",
      IX._node_doc({"offer": {"state": "held", "payment_landed": True, "payment_attestations": 3,
                              "fill_attestations": [{"id": "f1", "payment_attestations": 2}]}})
      == ("held", True, 3, [{"id": "f1", "payment_attestations": 2}], None, None))
check("new names win over the dropped phase and qualified_attestations",
      IX._node_doc({"state": "held", "payment_landed": True, "payment_attestations": 4, "fill_attestations": 1,
                    "phase": "awaiting-landing", "qualified_attestations": 9})
      == ("held", True, 4, 1, "awaiting-landing", 9))
check("dropped names are still read when the new count and landed fields are absent",
      IX._node_doc({"state": "held", "phase": "awaiting-landing", "qualified_attestations": 0,
                    "payment_landed": False}) == ("held", False, 0, None, "awaiting-landing", 0))
check("qualified_attestations fills payment_attestations when the new count is missing",
      IX._node_doc({"state": "held", "qualified_attestations": 7}) == ("held", None, 7, None, None, 7))
check("phase is case-trimmed",
      IX._node_doc({"state": "held", "phase": " Awaiting-Landing "})[4] == "awaiting-landing")

garbage_phase = [None, "", "pending", "held", "AWAITING_LANDING", 1, True, False, ["awaiting-landing"], {"phase": "awaiting-landing"}]
check("garbage phase is unknown",
      all(IX._node_doc({"state": "held", "phase": v})[4] is None for v in garbage_phase))
garbage_atts = [None, "3", 3.0, 3.5, True, False, -1, [3], "0", "+2"]
check("garbage payment_attestations is unknown, never 0",
      all(IX._node_doc({"state": "held", "payment_attestations": v})[2] is None for v in garbage_atts))
check("garbage qualified_attestations is unknown, never 0",
      all(IX._node_doc({"state": "held", "qualified_attestations": v})[5] is None for v in garbage_atts))
check("zero is kept when the node sends the integer 0",
      IX._node_doc({"state": "held", "payment_attestations": 0})[2] == 0
      and IX._node_doc({"state": "held", "qualified_attestations": 0})[5] == 0
      and IX._node_doc({"state": "held", "fill_attestations": 0})[3] == 0)
check("bool True is not a landed int or a count",
      IX._node_doc({"state": "held", "payment_landed": 1, "payment_attestations": True, "fill_attestations": True})[1:] == (None, None, None, None, None))
check("garbage fill_attestations is unknown",
      all(IX._node_doc({"state": "held", "fill_attestations": v})[3] is None
          for v in (None, "3", 3.0, True, False, -1, "0", {"id": "x"}, [{"payment_attestations": "2"}], [None])))

# ---- per-id ingest ----
IX.apply_node(H1, {"state": "held", "payment_landed": False, "payment_attestations": 2, "fill_attestations": 1}, NOW)
row = db.q1("SELECT node_state, payment_landed, node_atts, node_fill_atts, node_phase, qualified_atts FROM swaps WHERE offer_id=?", (H1,))
check("apply_node stores published new fields",
      row["node_state"] == "held" and row["payment_landed"] == 0 and row["node_atts"] == 2
      and row["node_fill_atts"] == "1" and row["node_phase"] is None and row["qualified_atts"] is None)
api = enrich_one(H1)
check("API includes the new fields only when stored",
      api["payment_landed"] is False and api["payment_attestations"] == 2 and api["fill_attestations"] == 1
      and "phase" not in api and "qualified_attestations" not in api
      and api["state_label"] == "Pending" and api["warning"] == "Payment not landed" and api["money_moved"] is None)
check("internal columns stay out of the API",
      not any(k in api for k in ("node_phase", "qualified_atts", "node_atts", "node_fill_atts", "node_checked", "node_err", "node_state_ts")))

IX.apply_node(H1, {"state": "held"}, NOW + 1)
api_clear = enrich_one(H1)
check("a later per-id body without the fields leaves them unknown, not 0 or false",
      "phase" not in api_clear and "qualified_attestations" not in api_clear and "payment_landed" not in api_clear
      and "payment_attestations" not in api_clear and "fill_attestations" not in api_clear
      and db.q1("SELECT node_phase, qualified_atts, payment_landed, node_fill_atts FROM swaps WHERE offer_id=?", (H1,))["payment_landed"] is None)

IX.apply_node(H1, {"state": "held", "phase": "nope", "qualified_attestations": "2", "payment_landed": "maybe", "fill_attestations": "1"}, NOW + 2)
api_bad = enrich_one(H1)
check("garbage on a per-id body is not stored",
      "phase" not in api_bad and "qualified_attestations" not in api_bad and "payment_landed" not in api_bad
      and "payment_attestations" not in api_bad and "fill_attestations" not in api_bad)

# ---- book ingest: set when present, do not wipe when absent ----
IX.apply_node(H1, {"state": "held", "payment_landed": True, "payment_attestations": 4, "fill_attestations": [{"id": "f1", "payment_attestations": 4}]}, NOW + 3)
IX.apply_book([{"offer_id": H1, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "held", "fee": {"fee_bp": 100}}], NOW + 4)
row = db.q1("SELECT node_atts, node_fill_atts, payment_landed FROM swaps WHERE offer_id=?", (H1,))
api_list = enrich_one(H1)
check("a thinner book row does not clear a richer per-id read",
      row["node_atts"] == 4 and row["payment_landed"] == 1 and row["node_fill_atts"] == '[{"id":"f1","payment_attestations":4}]'
      and api_list["fill_attestations"] == [{"id": "f1", "payment_attestations": 4}])

IX.apply_book([{"offer_id": H1, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "held", "fee": {"fee_bp": 100},
                "payment_landed": False, "payment_attestations": 1, "fill_attestations": 1}], NOW + 5)
row = db.q1("SELECT node_atts, node_fill_atts, payment_landed FROM swaps WHERE offer_id=?", (H1,))
check("the book stores published new fields",
      row["node_atts"] == 1 and row["node_fill_atts"] == "1" and row["payment_landed"] == 0)

IX.apply_book([{"offer_id": H2, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "open", "fee": {"fee_bp": 100},
                "payment_attestations": 8, "fill_attestations": 2}], NOW + 6)
row = db.q1("SELECT node_atts, node_fill_atts, status, payment_landed FROM swaps WHERE offer_id=?", (H2,))
check("optional fields are read from an open book row too, and a missing payment_landed stays unknown",
      row["node_atts"] == 8 and row["node_fill_atts"] == "2" and row["status"] == "open" and row["payment_landed"] is None)

# dropped-name fallback still works on a book row
IX.apply_book([{"offer_id": H2, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "open", "fee": {"fee_bp": 100},
                "phase": "awaiting-landing", "qualified_attestations": 5}], NOW + 7)
row = db.q1("SELECT node_phase, qualified_atts, node_atts FROM swaps WHERE offer_id=?", (H2,))
api_fb = enrich_one(H2)
check("dropped names are stored and the count is also exposed as payment_attestations",
      row["node_phase"] == "awaiting-landing" and row["qualified_atts"] == 5 and row["node_atts"] == 5
      and api_fb["phase"] == "awaiting-landing" and api_fb["qualified_attestations"] == 5
      and api_fb["payment_attestations"] == 5 and "payment_landed" not in api_fb)

# ---- Pending view ----
held = enrich_one(H1)
st = SR.state_html(held)
check("Pending view shows the count when present, and Payment not landed when payment_landed is false",
      "Pending" in st and "Payment not landed" in st and "1 attestation" in st
      and "Landed" not in st and "Awaiting" not in st and "%" not in st and nodash(st))
held_l = dict(held, payment_landed=True, qualified_attestations=3)   # WS9 item 4: the display reads the qualified count, not payment_attestations
held_l["warning"] = SA.node_fields(dict(held, payment_landed=1, status="held"))["warning"]
stl = SR.state_html(held_l)
check("Pending view shows Landed and no Payment not landed warning when payment_landed is true",
      "Pending" in stl and "Landed" in stl and "Payment not landed" not in stl and "3 attestations" in stl and nodash(stl))
held_q = dict(held, phase="landed-awaiting-quorum", qualified_attestations=3, payment_attestations=None)
stq = SR.state_html(held_q)
check("Pending view still shows Awaiting quorum and a plural count from the dropped names",
      "Awaiting quorum" in stq and "3 attestations" in stq and "Awaiting landing" not in stq and nodash(stq))
bare = dict(held)
for k in ("phase", "qualified_attestations", "payment_attestations", "fill_attestations", "payment_landed"):
    bare.pop(k, None)
stb = SR.state_html(bare)
check("Pending view omits landed, phase and count when they are missing",
      "Awaiting" not in stb and "attestation" not in stb and "Landed" not in stb
      and "Pending" in stb and "Payment not landed" in stb)
# Released must not grow phase/count/Landed labels even if the fields are present
IX.apply_node(F1, {"state": "filled", "payment_landed": True, "payment_attestations": 5, "fill_attestations": 5}, NOW + 8)
filled = enrich_one(F1)
stf = SR.state_html(filled)
check("Released API may include the fields; the Pending labels stay off that cell",
      filled["payment_landed"] is True and filled["payment_attestations"] == 5 and filled["fill_attestations"] == 5
      and "phase" not in filled and filled["state_label"] == "Released" and filled["money_moved"] is True
      and "Awaiting" not in stf and "attestation" not in stf and "Landed" not in stf)
check("held stays out of volume and price",
      H1 not in {r["offer_id"] for r in SS.swaps_all() if r["status"] == "filled"}
      and F1 in {r["offer_id"] for r in SS.swaps_all() if r["status"] == "filled"})

# Near-quorum recheck (Plus1, Dec 4): a held fill at 4 of 5 is retried every 60 s, not 10 min.
N4, N0 = "c" * 64, "d" * 64
offer(N4, status="held", fill_txid="e" * 64, fill_ts=NOW - 80, node_state="held", node_atts=4, node_checked=NOW - 90, qualified_atts=4)
offer(N0, status="held", fill_txid="f" * 64, fill_ts=NOW - 80, node_state="held", node_atts=1, node_checked=NOW - 90, qualified_atts=1)
cands = IX.node_candidates(NOW, limit=50)
cands_later = IX.node_candidates(NOW + IX.NODE_RECHECK_S + 1, limit=50)
check("near-quorum held fill is due at 60 s, a low-count fill is not",
      N4 in cands and N0 not in cands
      and IX.NODE_RECHECK_NEAR_QUORUM_S == 60 and IX.NODE_NEAR_QUORUM == 4)
check("low-count held fill is due after NODE_RECHECK_S", N0 in cands_later)

# 0.7.6 (minepoa v0.154-e161): a fill that reached 5 attestations before 12:00 PM PT Dec 5 releases the old way (next re-derive or
# checkpoint bake), so after activation it is still held at 5. The near-quorum recheck keeps reading the node row every 60 s until
# /api/swaps/<id> says filled; close records are not read for a release.
Q5 = "9" * 64
offer(Q5, status="held", fill_txid="8" * 64, fill_ts=NOW - 3000, node_state="held", node_atts=5, node_checked=NOW - 61, qualified_atts=5)
check("a pre-activation quorum fill still held at 5 is rechecked at 60 s", Q5 in IX.node_candidates(NOW, limit=50))
IX.apply_node(Q5, {"state": "held", "payment_attestations": 5}, NOW)
check("still held after a read: due again 60 s later, not 10 min", Q5 not in IX.node_candidates(NOW + 1, limit=50)
      and Q5 in IX.node_candidates(NOW + IX.NODE_RECHECK_NEAR_QUORUM_S + 1, limit=50))
IX.apply_node(Q5, {"state": "filled", "payment_attestations": 5, "fill_txids": ["8" * 64]}, NOW + 70)
check("once /api/swaps/<id> says filled the offer is not read again", Q5 not in IX.node_candidates(NOW + 10 * IX.NODE_RECHECK_S, limit=50))
import inspect
check("release detection reads the node per-offer row, not close records", "/api/swaps/" in inspect.getsource(IX.job_node_states)
      and "escrow_refunds" not in inspect.getsource(IX.job_node_states))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
