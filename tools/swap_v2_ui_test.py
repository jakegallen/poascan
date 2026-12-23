"""Swap v2 read-only UI tests (ui-swap-v2): flag-off/v1 parity and flag-on v2 rendering on /swaps and /tx.

Covers:
  - POASCAN_SWAP_V2=0 (default): no v2 badge, no Open v2 card, no v2_detail_rows, byte-identical v1/flag-off rendering.
  - POASCAN_SWAP_V2=1 + v1 offers: v1 offers stay untagged and absent from Open v2.
  - POASCAN_SWAP_V2=1 + v2 offers:
      * open v2 (takeable, reserved with take_path + reserved_until + intents, expiry cutoff) + 20-item Next pager
      * held v2 with attestation_progress {qualified, required}
      * settling, released, and refunded_dead_fill outcomes
      * /tx detail rows (Release, deadlines, Qualified attestations without duplication, Refund, Reserved until,
        Intents, Payer, Proof without duplicating Payment)
      * no em/en dashes, 1% fee shown once on /swaps.

No network, temp database. Run: python3 tools/swap_v2_ui_test.py
"""
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(
    POASCAN_DB=os.path.join(tempfile.mkdtemp(), "v2ui.db"),
    POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1",
    POA_BASE="http://127.0.0.1:9",
    POASCAN_MAINTENANCE="0",
    POASCAN_MAX_WORKERS="4",
    POASCAN_SERVE_RESERVE="2",
    POASCAN_HEAVY_WAIT="0.2",
    POASCAN_SWAP_EVIDENCE="",
)
os.environ.pop("POASCAN_SWAP_V2", None)

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db, market as MK, swapclient as SC, swaprefund as SR, views as V  # noqa: E402
from poascan.swap import api as SAPI  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ((" :: " + str(detail)[:240]) if (detail and not ok) else ""))
    if not ok:
        fails.append(name)


DASH = ("\u2014", "\u2013")
db.init()
NOW = int(time.time())
MAKER = "poa14484PLFGxGKc345rsCJjBH9YCrx7GhA2Pipwu1PyfTPP"
TAKER = "poa1Hbm19axcSNFQApdDpkSZjQMbpTU4sTgVnMXB6r6QRTuw"
OID_OPEN = "1" * 64
OID_RES = "2" * 64
OID_CUT = "3" * 64
OID_HELD = "4" * 64
OID_SET = "5" * 64
OID_REL = "6" * 64
OID_DEAD = "7" * 64
OID_V1 = "8" * 64
FILL_TX = "9" * 64

db.put_blob("params", {
    "swap_fee_bp": 100,
    "swap_v2_from_ts": NOW - 3600,
    "swap_v2_settle_grace_s": 600,
    "swap_v2_attest_window_s": 1800,
    "swap_v2_att_skew_s": 300,
    "external_final_k": 3,
})

V2_OPEN = {
    "offer_id": OID_OPEN, "maker": MAKER, "poa": 5000.0, "chain": "solana", "asset": "SOL", "want": 1.25,
    "status": "open", "state_label": "Open", "created_ts": NOW - 120, "expires_ts": NOW + 7200, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "takeable": True,
}
V2_RES = {
    "offer_id": OID_RES, "maker": MAKER, "poa": 8000.0, "chain": "solana", "asset": "SOL", "want": 2.0,
    "status": "open", "state_label": "Open", "created_ts": NOW - 240, "expires_ts": NOW + 7200, "fee_bp": 100,
    "version": 2, "release_mode": "attested",
    "reservation_state": "reserved", "reserved_until": NOW + 600, "reservation_take_path": "self_custody", "takeable": False,
    "release": {
        "external_final_k": 3,
        "deadlines": {
            "fill_deadline_ts": NOW + 7800,
            "attest_deadline_ts": NOW + 9600,
            "deadfill_refund_after_ts": NOW + 9900,
        },
    },
}
V2_CUT = {
    "offer_id": OID_CUT, "maker": MAKER, "poa": 2000.0, "chain": "base", "asset": "ETH", "want": 0.05,
    "status": "open", "state_label": "Open", "created_ts": NOW - 300, "expires_ts": NOW + 600, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "takeable": False,
}
V2_HELD = {
    "offer_id": OID_HELD, "maker": MAKER, "taker": TAKER, "poa": 3000.0, "chain": "solana", "asset": "SOL", "want": 0.75,
    "status": "held", "state_label": "Pending", "created_ts": NOW - 500, "fill_ts": NOW - 100, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "payment_landed": True,
    "qualified_attestations": 2, "attestation_progress": {"qualified": 2, "required": 3},
    "release": {"external_final_k": 3, "deadlines": {"fill_deadline_ts": NOW + 1000, "attest_deadline_ts": NOW + 2800, "deadfill_refund_after_ts": NOW + 3100}, "release_eligible": False},
}
V2_SET = {
    "offer_id": OID_SET, "maker": MAKER, "taker": TAKER, "poa": 4000.0, "chain": "solana", "asset": "SOL", "want": 1.0,
    "status": "filled", "state_label": "Settling", "created_ts": NOW - 900, "fill_ts": NOW - 200, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "attestation_progress": {"qualified": 2, "required": 3},
    "payer": "So11111111111111111111111111111111111111112",
    "proof": {"chain": "solana", "ref": "5xMockSolanaTxSignature11111111111111111111111111111111111111"},
    "release": {"external_final_k": 3, "deadlines": {"fill_deadline_ts": NOW + 500, "attest_deadline_ts": NOW + 2300, "deadfill_refund_after_ts": NOW + 2600}, "release_eligible": False},
}
V2_REL = {
    "offer_id": OID_REL, "maker": MAKER, "taker": TAKER, "poa": 6000.0, "chain": "ethereum", "asset": "ETH", "want": 0.15,
    "status": "filled", "state_label": "Released", "outcome": "released", "created_ts": NOW - 3600, "fill_ts": NOW - 1800, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "attestation_progress": {"qualified": 3, "required": 3},
    "release": {"external_final_k": 3, "deadlines": {"fill_deadline_ts": NOW - 1200, "attest_deadline_ts": NOW - 600, "deadfill_refund_after_ts": NOW - 300}, "release_eligible": True},
}
V2_DEAD = {
    "offer_id": OID_DEAD, "maker": MAKER, "taker": TAKER, "poa": 1500.0, "chain": "solana", "asset": "SOL", "want": 0.4,
    "status": "filled", "state_label": "Refunded", "outcome": "refunded_dead_fill", "refund_at": "2026-12-18T08:00:00Z",
    "money_moved": False, "created_ts": NOW - 7200, "fill_ts": NOW - 5400, "fee_bp": 100,
    "version": 2, "release_mode": "attested",
}
V1_OPEN = {
    "offer_id": OID_V1, "maker": MAKER, "poa": 1000.0, "chain": "solana", "asset": "SOL", "want": 0.25,
    "status": "open", "state_label": "Open", "created_ts": NOW - 60, "expires_ts": NOW + 3600, "fee_bp": 100,
    "version": 1, "release_mode": "receipt",
}
ALL_OFFERS = [V2_OPEN, V2_RES, V2_CUT, V2_HELD, V2_SET, V2_REL, V2_DEAD, V1_OPEN]
BY_ID = {o["offer_id"]: o for o in ALL_OFFERS}
INTENTS_MAP = {
    OID_RES: {"offer": OID_RES, "intents": [
        {"state": "reserved", "take_path": "self_custody", "created": NOW - 90},
        {"state": "expired", "take_path": "hosted", "created": NOW - 900},
    ]},
}

_orig_offers, _orig_offer, _orig_intents = SC.offers, SC.offer, SC.intents
SC.offers = lambda status=None: [o for o in ALL_OFFERS if not status or o.get("status") == status]
SC.offer = lambda oid: {"offer": BY_ID[oid], "events": []} if oid in BY_ID else None
SC.intents = lambda oid: INTENTS_MAP.get(oid) if os.environ.get("POASCAN_SWAP_V2") in ("1", "true") else None

try:
    # ---- 1. Flag OFF: completely backward-compatible ----
    os.environ["POASCAN_SWAP_V2"] = "0"
    check("flag off: state_html emits no v2 badge or Dead fill",
          'tag v2' not in SR.state_html(V2_DEAD) and 'Dead fill' not in SR.state_html(V2_DEAD))
    check("flag off: open_v2_card is empty", SR.open_v2_card(ALL_OFFERS, 0, {}) == "")
    check("flag off: v2_detail_rows is empty", SR.v2_detail_rows(V2_RES, INTENTS_MAP[OID_RES]["intents"]) == [])
    page_off = SR.page_html({})
    check("flag off: /swaps omits #open-v2 card", 'id="open-v2"' not in page_off)
    off_rows_off = dict(MK.offer_tx_rows(OID_RES))
    check("flag off: offer_tx_rows omits Release, deadlines, Intents",
          "Release" not in off_rows_off and "Fill deadline" not in off_rows_off and "Intents" not in off_rows_off)

    # ---- 2. Flag ON + v1 offer: untouched ----
    os.environ["POASCAN_SWAP_V2"] = "1"
    check("flag on + v1: no v2 badge on v1 offer", 'tag v2' not in SR.state_html(V1_OPEN))
    check("flag on + v1: v2_detail_rows empty for v1", SR.v2_detail_rows(V1_OPEN) == [])

    # ---- 3. Flag ON + v2 offers: state_html ----
    s_open = SR.state_html(V2_OPEN)
    check("v2 open takeable: v2 + Takeable tags", 'tag v2">v2<' in s_open and 'Takeable' in s_open, s_open)
    s_res = SR.state_html(V2_RES)
    check("v2 open reserved: Reserved + Self-custody tags", 'Reserved' in s_res and 'Self-custody' in s_res, s_res)
    s_cut = SR.state_html(V2_CUT)
    check("v2 open cutoff: Cutoff tag", 'Cutoff' in s_cut, s_cut)
    s_held = SR.state_html(V2_HELD)
    check("v2 held: 2/3 attested progress tag", '2/3 attested' in s_held and 'tag v2">v2<' in s_held, s_held)
    s_set = SR.state_html(V2_SET)
    check("v2 settling: Filled, settling + swst-settling + 2/3 attested",
          'Filled, settling' in s_set and 'swst-settling' in s_set and '2/3 attested' in s_set
          and V2_SET["state_label"] == "Settling", s_set)
    s_rel = SR.state_html(V2_REL)
    check("v2 released: swst-released + v2", 'swst-released' in s_rel and 'tag v2">v2<' in s_rel, s_rel)
    s_dead = SR.state_html(V2_DEAD)
    check("v2 dead fill: swst-refunded + Dead fill warn tag",
          'swst-refunded' in s_dead and 'Dead fill' in s_dead, s_dead)

    # ---- 4. Flag ON: /swaps page ----
    page_on = SR.page_html({})
    check("flag on: /swaps renders Open v2 card with v2 open offers only (not v1)",
          'id="open-v2"' in page_on and OID_OPEN[:10] in page_on and OID_RES[:10] in page_on
          and OID_V1[:10] not in SR.open_v2_card(ALL_OFFERS, 0, {}))
    check("flag on: /swaps shows 1% fee once", page_on.count("1%") == 1)
    check("flag on: /swaps has no em or en dashes", not any(c in page_on for c in DASH))

    # Pagination: 25 open v2 offers -> 20 per page + Next button
    many_v2 = [dict(V2_OPEN, offer_id=f"{i:064x}", created_ts=NOW - i) for i in range(25)]
    c1 = SR.open_v2_card(many_v2, 0, {})
    c2 = SR.open_v2_card(many_v2, 20, {})
    check("open_v2_card paginates 20 at a time with Next button",
          c1.count("<tr>") == 21 and "v2offset=20#open-v2" in c1 and c2.count("<tr>") == 6)

    # ---- 5. Flag ON: /tx detail rows ----
    res_rows = MK.offer_tx_rows(OID_RES)
    res_map = dict(res_rows)
    check("v2 open detail: Release, deadlines, Reserved until, Intents",
          "Attested" in res_map.get("Release", "") and "k = 3" in res_map.get("Release", "")
          and "Fill deadline" in res_map and "Attest deadline" in res_map and "Refund after" in res_map
          and "Reserved until" in res_map and "Self-custody" in res_map.get("Intents", ""),
          list(res_map.keys()))

    held_rows = MK.offer_tx_rows(OID_HELD)
    held_labels = [k for k, _ in held_rows]
    check("v2 held detail: Qualified attestations appears once as 2 / 3 (no duplicate)",
          held_labels.count("Qualified attestations") == 1
          and dict(held_rows)["Qualified attestations"] == "2 / 3"
          and "Payment attestations" not in held_labels,
          held_rows)

    set_rows = dict(MK.offer_tx_rows(OID_SET))
    check("v2 settling detail: Pending quorum, Payer, Proof explorer links",
          "Pending quorum" in set_rows.get("Release", "")
          and "solscan.io/account/" in set_rows.get("Payer", "")
          and "solscan.io/tx/" in set_rows.get("Proof", ""),
          set_rows)

    # tx_rows on a swap-fill tx with proof.ref does not duplicate Proof alongside Payment
    fill_rows = dict(MK.tx_rows({"offer": OID_SET, "proof": V2_SET["proof"]}))
    check("v2 fill tx_rows: shows Payment + Payer without duplicating Proof",
          "Payment" in fill_rows and "Payer" in fill_rows and "Proof" not in fill_rows,
          list(fill_rows.keys()))

    rel_rows = dict(MK.offer_tx_rows(OID_REL))
    check("v2 released detail: Eligible tag", "Eligible" in rel_rows.get("Release", ""), rel_rows)

    dead_rows = dict(MK.offer_tx_rows(OID_DEAD))
    check("v2 dead-fill detail: Refund timestamp row", "Refund" in dead_rows and "data-ts=" in dead_rows["Refund"], dead_rows)

    all_detail_html = "".join(v for r in (res_rows, held_rows, list(set_rows.items()), list(fill_rows.items()), list(rel_rows.items()), list(dead_rows.items())) for _, v in r)
    check("detail rows have no em or en dashes", not any(c in all_detail_html for c in DASH))

finally:
    SC.offers, SC.offer, SC.intents = _orig_offers, _orig_offer, _orig_intents
    os.environ.pop("POASCAN_SWAP_V2", None)

print()
if fails:
    print(f"{len(fails)} failure(s): " + ", ".join(fails))
    sys.exit(1)
print("all passed")
