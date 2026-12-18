"""Fixture tests for held-offer payment fields and close-record escrow_refunds.

payment_landed: bool, ISO, epoch, missing, garbage. escrow_refunds entries with or without
offer_id, txid and amount. No network. Run: python3 tools/swap_escrow_fields_test.py
"""
import os, sys, tempfile, time, json
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "escrow.db"), POASCAN_INDEXER="0",
                  POASCAN_HTML_CACHE="1", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0",
                  POASCAN_MAX_WORKERS="4", POASCAN_SERVE_RESERVE="2", POASCAN_HEAVY_WAIT="0.2",
                  POASCAN_SWAP_EVIDENCE="")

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
def nodash(s): return not any(c in (s or "") for c in DASH)

db.init()
NOW = 1796264160  # 2026-12-03 02:16:00 UTC, inside the plausible epoch range
ISO = "2026-12-03T02:16:00Z"
H1, H2, H3 = "a" * 64, "b" * 64, "c" * 64
REAL_OFFER = "f6db651a4162df24255d76597c60928cac448124233d2b670f860866b8b453ed"
REAL_MAKER = "poa15VkF3s5hK7AxJnU77nhnLtfy9GgxpFboHoToStxB3oSs"

def offer(oid, **k):
    o = dict(offer_id=oid, maker="poa1maker" + "x" * 30, poa=1000.0, chain="solana", asset="SOL", want=0.5, pay_to="So1",
             expires_ts=NOW + 3600, created_ts=NOW - 600, status="open", fee_bp=100, last_open_seen=NOW, updated=NOW)
    o.update(k)
    cols = ",".join(o)
    db.write(f"INSERT OR REPLACE INTO swaps({cols}) VALUES({','.join('?' * len(o))})", tuple(o.values()))

def enrich_one(oid):
    SA._rc.clear()
    return {r["offer_id"]: r for r in SA.enrich(SS.swaps_all())}[oid]

# ---- payment_landed shapes ----
check("missing payment_landed is unknown, never false",
      IX._parse_landed(None) == (None, None) and IX._node_doc({"state": "held"})[1] is None)
check("bool true and false",
      IX._parse_landed(True) == (True, None) and IX._parse_landed(False) == (False, None))
check("ISO timestamp is landed with unix time",
      IX._parse_landed(ISO) == (True, NOW))
check("ISO with offset and space form",
      IX._parse_landed("2026-12-03T02:16:00+00:00")[0] is True
      and IX._parse_landed("2026-12-03 02:16:00")[1] == NOW)
check("epoch int and float",
      IX._parse_landed(NOW) == (True, NOW) and IX._parse_landed(float(NOW))[0] is True)
check("epoch as digit string",
      IX._parse_landed(str(NOW)) == (True, NOW))
check("string true/false and yes/no",
      IX._parse_landed("true") == (True, None) and IX._parse_landed("FALSE") == (False, None)
      and IX._parse_landed("yes")[0] is True and IX._parse_landed("no")[0] is False)
check("integer 0 or 1 is not a bool and not a timestamp",
      IX._parse_landed(0) == (None, None) and IX._parse_landed(1) == (None, None)
      and IX._node_doc({"state": "held", "payment_landed": 1})[1] is None)
check("garbage payment_landed is unknown and never raises",
      all(IX._parse_landed(v) == (None, None)
          for v in ("", "maybe", "landed", "2026-99-99", [], {}, object(), float("nan"), -3, 42, 10**20)))

offer(H1, status="held")
IX.apply_node(H1, {"state": "held", "payment_landed": ISO, "payment_attestations": 2, "fill_attestations": 1}, NOW)
row = db.q1("SELECT payment_landed, payment_landed_at FROM swaps WHERE offer_id=?", (H1,))
api = enrich_one(H1)
check("ISO payment_landed stores a bool and a time",
      row["payment_landed"] == 1 and row["payment_landed_at"] == NOW)
check("API keeps payment_landed as bool and adds payment_landed_at ISO, warning off",
      api["payment_landed"] is True and api["payment_landed_at"] == ISO
      and api["payment_attestations"] == 2 and api["fill_attestations"] == 1
      and api.get("warning") is None and api["state_label"] == "Pending")

IX.apply_node(H1, {"state": "held", "payment_landed": False, "payment_attestations": 0}, NOW + 1)
api_f = enrich_one(H1)
check("a later bool false clears the timestamp and keeps payment_landed a bool",
      api_f["payment_landed"] is False and "payment_landed_at" not in api_f
      and api_f["warning"] == "Payment not landed"
      and db.q1("SELECT payment_landed_at FROM swaps WHERE offer_id=?", (H1,))["payment_landed_at"] is None)

# existing keys stay
for k in ("offer_id", "maker", "poa", "status", "node_state", "state_label", "taker_credit", "refund_txid", "money_moved"):
    check(f"existing key {k} still present on a held offer", k in api_f)

# ---- escrow_refunds shapes (real published shape first) ----
close_real = dict(epoch=156, ts=NOW, basis={"escrow_refunds": [
    {"amount": "5000000.000000", "maker": REAL_MAKER, "offer": REAL_OFFER},
]})
rows = SR._rows_from_close(close_real, "escrow_refunds")
check("real close shape: offer present, offer_id absent, no txid, amount and maker kept",
      len(rows) == 1 and rows[0]["offer"] == REAL_OFFER and rows[0]["maker"] == REAL_MAKER
      and rows[0]["amount"] == 5000000.0 and rows[0]["refund_txid"] is None and rows[0]["epoch"] == 156)

# variants
shapes = {
    "offer_id and refund_txid": {"offer_id": H2, "maker": REAL_MAKER, "amount": "1000.0", "refund_txid": "d" * 64},
    "txid alias": {"offer": H3, "amount": 2500, "txid": "e" * 64},
    "qty alias, no maker": {"id": "ab" * 32, "qty": "10"},
    "numeric amount only with maker": {"maker": REAL_MAKER, "poa": 3},
}
for name, entry in shapes.items():
    got = SR._rows_from_close({"epoch": 1, "ts": NOW, "basis": {"escrow_refunds": [entry]}}, "escrow_refunds")
    check(f"accepts {name}", len(got) == 1 and (got[0]["offer"] or got[0]["maker"]))

check("entry with neither offer nor maker is skipped",
      SR._rows_from_close({"basis": {"escrow_refunds": [{"amount": "1"}, "x", 3, None]}}, "escrow_refunds") == [])
check("missing or non-list escrow_refunds is empty, never raises",
      SR._rows_from_close({"basis": {}}, "escrow_refunds") == []
      and SR._rows_from_close({"basis": {"escrow_refunds": None}}, "escrow_refunds") == []
      and SR._rows_from_close({"escrow_refunds": {"offer": H1}}, "escrow_refunds") == []
      and SR._rows_from_close(None, "escrow_refunds") == []
      and SR._rows_from_close("nope", "escrow_refunds") == [])
check("top-level escrow_refunds is read when basis is missing",
      len(SR._rows_from_close({"epoch": 2, "escrow_refunds": [{"offer": H1, "amount": 1}]}, "escrow_refunds")) == 1)

# ---- UI: refunds per close, offer link, tx link only when present ----
closes = [
    dict(epoch=155, ts=NOW - 21600, segment=2, basis={"escrow_refunds": [
        {"offer": "11" * 32, "maker": REAL_MAKER, "amount": "1000.000000"},
    ]}),
    dict(epoch=156, ts=NOW, segment=2, basis={"escrow_refunds": [
        {"offer": REAL_OFFER, "maker": REAL_MAKER, "amount": "5000000.000000"},
        {"offer_id": H2, "maker": REAL_MAKER, "amount": "9", "refund_txid": "f" * 64},
    ]}),
]
with mock.patch.object(SR, "_close_records", return_value=closes):
    all_rows = SR._all_refunds()
    check("refunds newest close first, real then txid variant, then older close",
          [r["epoch"] for r in all_rows] == [156, 156, 155] and all_rows[0]["offer"] == REAL_OFFER
          and all_rows[1]["refund_txid"] == "f" * 64)
    by = SR.refund_by_offer()
    check("refund_by_offer is additive API shape with amount, epoch, offer, no invented txid",
          by[REAL_OFFER]["amount"] == 5000000.0 and by[REAL_OFFER]["epoch"] == 156
          and "refund_txid" not in by[REAL_OFFER] and by[H2]["refund_txid"] == "f" * 64
          and by[REAL_OFFER]["close_ts"] == ISO)
    html = SR.refunds_card(0)
    check("refunds UI groups per close as E156 and E155",
          "E156" in html and "E155" in html and '/epoch/156' in html and '/epoch/155' in html)
    check("offer links to /tx",
          f'href="/tx/{REAL_OFFER}"' in html and REAL_OFFER[:10] in html)
    check("txid links to the explorer when present, amount is shown",
          f'href="/tx/{"f"*64}"' in html and "POA" in html)
    check("no em or en dash, no More or Full list, card is Escrow refunds",
          nodash(html) and "More" not in html and "Full list" not in html and "Escrow refunds" in html)

# page with no closes
with mock.patch.object(SR, "_close_records", return_value=[]):
    empty = SR.refunds_card(0)
    check("empty state is No escrow refunds yet, still nodash",
          "No escrow refunds yet." in empty and nodash(empty) and "More" not in empty)

# ---- held detail rows (swap detail UI) ----
detail_iso = SR.held_detail_rows(dict(status="held", state_label="Pending", payment_landed=True,
                                      payment_landed_at=ISO, qualified_attestations=2, fill_attestations=[{"id": "x"}]))
labs = [k for k, _ in detail_iso]
check("held detail shows Payment landed as a time, and both attestation counts",
      labs == ["Payment landed", "Qualified attestations", "Fill attestations"]   # WS9 item 4: the qualified count, not payment_attestations
      and "2" in detail_iso[1][1] and detail_iso[2][1] == "1" and nodash("".join(v for _, v in detail_iso)))
check("held detail hides Payment landed when it is absent",
      SR.held_detail_rows(dict(status="held", state_label="Pending", qualified_attestations=3))
      == [("Qualified attestations", "3")])
check("held detail shows Yes / No for a bare bool, and is empty for a non-held offer",
      SR.held_detail_rows(dict(status="held", payment_landed=True)) == [("Payment landed", "Yes")]
      and SR.held_detail_rows(dict(status="held", payment_landed=False)) == [("Payment landed", "No")]
      and SR.held_detail_rows(dict(status="filled", payment_landed=True, payment_attestations=9)) == [])

# ---- enrich attaches escrow_refund additively ----
offer(REAL_OFFER, status="expired", expires_ts=NOW - 100)
with mock.patch.object(SR, "_close_records", return_value=closes):
    SA._rc.clear()
    got = enrich_one(REAL_OFFER)
check("enrich adds escrow_refund and does not drop existing keys",
      got["escrow_refund"]["amount"] == 5000000.0 and got["escrow_refund"]["epoch"] == 156
      and "refund_txid" not in got["escrow_refund"]
      and got["status"] in ("expired", "refunded") and got["offer_id"] == REAL_OFFER
      and "taker_credit" in got)

check("CLOSE_FIELD is escrow_refunds", SR.CLOSE_FIELD == "escrow_refunds")
check("no em or en dash in the modules under test",
      all(nodash(open(os.path.join(ROOT, f), encoding="utf-8").read())
          for f in ("poascan/swaprefund.py", "tools/swap_escrow_fields_test.py")))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
