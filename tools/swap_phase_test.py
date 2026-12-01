"""Review only: read node phase and qualified_attestations when published.

Fields are not yet live on minepoa. Missing or garbage stays unknown (never false or 0).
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
check("absent fields stay unknown",
      IX._node_doc({"state": "held"}) == ("held", None, None, None, None))
check("valid phase and qualified_attestations are read from a per-id body",
      IX._node_doc({"state": "held", "phase": "awaiting-landing", "qualified_attestations": 0,
                    "payment_landed": False}) == ("held", False, None, "awaiting-landing", 0))
check("offer wrapper, landed-awaiting-quorum, and a positive count",
      IX._node_doc({"offer": {"state": "held", "phase": "landed-awaiting-quorum",
                              "qualified_attestations": 3, "payment_landed": True}})
      == ("held", True, None, "landed-awaiting-quorum", 3))
check("phase is case-trimmed",
      IX._node_doc({"state": "held", "phase": " Awaiting-Landing "})[3] == "awaiting-landing")

garbage_phase = [None, "", "pending", "held", "AWAITING_LANDING", 1, True, False, ["awaiting-landing"], {"phase": "awaiting-landing"}]
check("garbage phase is unknown",
      all(IX._node_doc({"state": "held", "phase": v})[3] is None for v in garbage_phase))
garbage_atts = [None, "3", 3.0, 3.5, True, False, -1, [3], "0", "+2"]
check("garbage qualified_attestations is unknown, never 0",
      all(IX._node_doc({"state": "held", "qualified_attestations": v})[4] is None for v in garbage_atts))
check("zero is kept when the node sends the integer 0",
      IX._node_doc({"state": "held", "qualified_attestations": 0})[4] == 0)
check("bool True is not a landed int or a count",
      IX._node_doc({"state": "held", "payment_landed": 1, "qualified_attestations": True})[1:] == (None, None, None, None))

# ---- per-id ingest ----
IX.apply_node(H1, {"state": "held", "phase": "awaiting-landing", "qualified_attestations": 2, "payment_landed": False}, NOW)
row = db.q1("SELECT node_state, payment_landed, node_phase, qualified_atts FROM swaps WHERE offer_id=?", (H1,))
check("apply_node stores published phase and count",
      row["node_state"] == "held" and row["payment_landed"] == 0 and row["node_phase"] == "awaiting-landing"
      and row["qualified_atts"] == 2)
api = enrich_one(H1)
check("API includes phase and qualified_attestations only when stored",
      api["phase"] == "awaiting-landing" and api["qualified_attestations"] == 2 and api["payment_landed"] is False
      and api["state_label"] == "Pending" and api["warning"] == "Payment not landed" and api["money_moved"] is None)
check("internal columns stay out of the API",
      not any(k in api for k in ("node_phase", "qualified_atts", "node_atts", "node_checked", "node_err", "node_state_ts")))

IX.apply_node(H1, {"state": "held"}, NOW + 1)
api_clear = enrich_one(H1)
check("a later per-id body without the fields leaves them unknown, not 0 or false",
      "phase" not in api_clear and "qualified_attestations" not in api_clear and "payment_landed" not in api_clear
      and db.q1("SELECT node_phase, qualified_atts, payment_landed FROM swaps WHERE offer_id=?", (H1,))["node_phase"] is None)

IX.apply_node(H1, {"state": "held", "phase": "nope", "qualified_attestations": "2", "payment_landed": "false"}, NOW + 2)
api_bad = enrich_one(H1)
check("garbage on a per-id body is not stored",
      "phase" not in api_bad and "qualified_attestations" not in api_bad and "payment_landed" not in api_bad)

# ---- book ingest: set when present, do not wipe when absent ----
IX.apply_node(H1, {"state": "held", "phase": "landed-awaiting-quorum", "qualified_attestations": 4, "payment_landed": True}, NOW + 3)
IX.apply_book([{"offer_id": H1, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "held", "fee": {"fee_bp": 100}}], NOW + 4)
row = db.q1("SELECT node_phase, qualified_atts, payment_landed FROM swaps WHERE offer_id=?", (H1,))
check("a thinner book row does not clear a richer per-id read",
      row["node_phase"] == "landed-awaiting-quorum" and row["qualified_atts"] == 4 and row["payment_landed"] == 1)

IX.apply_book([{"offer_id": H1, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "held", "fee": {"fee_bp": 100},
                "phase": "awaiting-landing", "qualified_attestations": 1, "payment_landed": False}], NOW + 5)
row = db.q1("SELECT node_phase, qualified_atts, payment_landed FROM swaps WHERE offer_id=?", (H1,))
check("the book stores published phase and count",
      row["node_phase"] == "awaiting-landing" and row["qualified_atts"] == 1 and row["payment_landed"] == 0)

IX.apply_book([{"offer_id": H2, "maker": "poa1maker" + "x" * 30, "poa_locked": 1000, "want": {"chain": "solana", "asset": "SOL", "amount": 0.5, "to": "So1"},
                "expires_ts": NOW + 3600, "state": "open", "fee": {"fee_bp": 100},
                "phase": "awaiting-landing", "qualified_attestations": 8}], NOW + 6)
row = db.q1("SELECT node_phase, qualified_atts, status FROM swaps WHERE offer_id=?", (H2,))
check("optional fields are read from an open book row too",
      row["node_phase"] == "awaiting-landing" and row["qualified_atts"] == 8 and row["status"] == "open")

# ---- Pending view ----
held = enrich_one(H1)
st = SR.state_html(held)
check("Pending view shows Awaiting landing and the count when present",
      "Pending" in st and "Payment not landed" in st and "Awaiting landing" in st and "1 attestation" in st
      and "Awaiting quorum" not in st and "%" not in st and nodash(st))
held_q = dict(held, phase="landed-awaiting-quorum", qualified_attestations=3)
stq = SR.state_html(held_q)
check("Pending view shows Awaiting quorum and a plural count",
      "Awaiting quorum" in stq and "3 attestations" in stq and "Awaiting landing" not in stq and nodash(stq))
bare = dict(held)
bare.pop("phase", None); bare.pop("qualified_attestations", None)
stb = SR.state_html(bare)
check("Pending view omits phase and count when they are missing",
      "Awaiting" not in stb and "attestation" not in stb and "Pending" in stb and "Payment not landed" in stb)
# Released must not grow phase/count labels even if the fields are present
IX.apply_node(F1, {"state": "filled", "phase": "landed-awaiting-quorum", "qualified_attestations": 5, "payment_landed": True}, NOW + 7)
filled = enrich_one(F1)
stf = SR.state_html(filled)
check("Released API may include the fields; the Pending labels stay off that cell",
      filled["phase"] == "landed-awaiting-quorum" and filled["qualified_attestations"] == 5
      and filled["state_label"] == "Released" and filled["money_moved"] is True
      and "Awaiting" not in stf and "attestation" not in stf)
check("held stays out of volume and price",
      H1 not in {r["offer_id"] for r in SS.swaps_all() if r["status"] == "filled"}
      and F1 in {r["offer_id"] for r in SS.swaps_all() if r["status"] == "filled"})

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
