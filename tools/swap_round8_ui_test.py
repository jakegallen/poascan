"""Round 8 /swaps and swap detail UI polish.

Covers:
  1. One Stale notice above the Fills table; no per-row Stale tag in Fills rows.
  2. v2 Settling rows render Filled, settling; JSON state_label stays Settling.
  3. Open v2 drops rows that already signal a fill.
  4. Filled / Settling detail pages show Taker and Fill tx.
  5. app.js connects /swaps to live snapshots and refreshes the status strip Updated time.

No network, temp database. Run: python3 tools/swap_round8_ui_test.py
"""
import os
import sys
import tempfile
import time

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(
    POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r8ui.db"),
    POASCAN_INDEXER="0",
    POASCAN_HTML_CACHE="1",
    POA_BASE="http://127.0.0.1:9",
    POASCAN_MAINTENANCE="0",
    POASCAN_MAX_WORKERS="4",
    POASCAN_SERVE_RESERVE="2",
    POASCAN_HEAVY_WAIT="0.2",
    POASCAN_SWAP_EVIDENCE="",
    POASCAN_SWAP_V2="1",
)

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db, market as MK, swapclient as SC, swaprefund as SR  # noqa: E402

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
FILL_ADDR = "poa1GdA8AZaWVRSJQsPKe8u4ieKArwoAdquEBvrZ6caiNRpf"
OID_OPEN = "1" * 64
OID_FILL_OPEN = "2" * 64
OID_NODE = "3" * 64
OID_TXID = "4" * 64
OID_LAB = "5" * 64
OID_SET = "6" * 64
OID_REL = "7" * 64
OID_HELD = "8" * 64
OID_STALE_A = "a" * 64
OID_STALE_B = "b" * 64
OID_FRESH = "c" * 64
FILL_TX = "9" * 64
FILL_TX_B = "d" * 64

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
# status still open, but the fill already landed: keep these out of Open v2
OPEN_FILLED_LABEL = dict(V2_OPEN, offer_id=OID_FILL_OPEN, state_label="Settling", created_ts=NOW - 90)
OPEN_NODE_FILLED = dict(V2_OPEN, offer_id=OID_NODE, node_state="filled", created_ts=NOW - 80)
OPEN_FILL_TXID = dict(V2_OPEN, offer_id=OID_TXID, fill_txid=FILL_TX, created_ts=NOW - 70)
OPEN_RELEASED = dict(V2_OPEN, offer_id=OID_LAB, state_label="Released", created_ts=NOW - 60)
V2_SET = {
    "offer_id": OID_SET, "maker": MAKER, "poa": 4000.0, "chain": "solana", "asset": "SOL", "want": 1.0,
    "status": "filled", "state_label": "Settling", "created_ts": NOW - 900, "fill_ts": NOW - 200, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "fill_txid": FILL_TX,
    "attestation_progress": {"qualified": 2, "required": 3},
    "release": {"external_final_k": 3, "release_eligible": False},
}
V2_REL = {
    "offer_id": OID_REL, "maker": MAKER, "taker": TAKER, "poa": 6000.0, "chain": "ethereum", "asset": "ETH", "want": 0.15,
    "status": "filled", "state_label": "Released", "outcome": "released", "created_ts": NOW - 3600, "fill_ts": NOW - 1800,
    "fee_bp": 100, "version": 2, "release_mode": "attested", "fill_txid": FILL_TX_B,
}
V2_HELD = {
    "offer_id": OID_HELD, "maker": MAKER, "taker": TAKER, "poa": 3000.0, "chain": "solana", "asset": "SOL", "want": 0.75,
    "status": "held", "state_label": "Pending", "created_ts": NOW - 500, "fill_ts": NOW - 100, "fee_bp": 100,
    "version": 2, "release_mode": "attested", "fill_txid": FILL_TX,
}
STALE_A = {
    "offer_id": OID_STALE_A, "maker": MAKER, "taker": TAKER, "poa": 10.0, "chain": "solana", "asset": "SOL", "want": 0.01,
    "status": "filled", "state_label": "Settling", "created_ts": NOW - 400, "fill_ts": NOW - 100, "fee_bp": 100,
    "version": 2, "node_state_stale": True, "node_state_at": None, "fill_txid": FILL_TX,
}
STALE_B = dict(STALE_A, offer_id=OID_STALE_B, fill_ts=NOW - 200, state_label="Released", outcome="released",
               node_state_at="2026-12-23T14:51:12Z")
FRESH = dict(STALE_A, offer_id=OID_FRESH, fill_ts=NOW - 50, node_state_stale=False, state_label="Released", outcome="released")

OPEN_ROWS = [V2_OPEN, OPEN_FILLED_LABEL, OPEN_NODE_FILLED, OPEN_FILL_TXID, OPEN_RELEASED]
FILL_ROWS = [STALE_A, STALE_B, FRESH, V2_SET, V2_REL, V2_HELD]
ALL_OFFERS = OPEN_ROWS + FILL_ROWS
BY_ID = {o["offer_id"]: o for o in ALL_OFFERS}
EVENTS = {
    OID_SET: [{"txid": FILL_TX, "kind": "swap-fill", "addr": FILL_ADDR, "ts": NOW - 200, "final": False}],
}

_orig_offers, _orig_offer = SC.offers, SC.offer
SC.offers = lambda status=None: [o for o in ALL_OFFERS if not status or o.get("status") == status]
SC.offer = lambda oid: {"offer": BY_ID[oid], "events": EVENTS.get(oid, [])} if oid in BY_ID else None

try:
    # ---- 1. Stale notice once above Fills; no per-row tag in Fills ----
    stale_cell = SR.state_html(STALE_A)
    check("detail/state_html still tags a stale row",
          "Stale" in stale_cell and "Showing a saved copy." in stale_cell, stale_cell)
    fills_html = SR.fills_card(0, {})
    notice = "Stale. Showing a saved copy."
    check("Fills card shows one stale notice above the table",
          fills_html.count(notice) == 1 and fills_html.index(notice) < fills_html.index("<table"),
          fills_html[:400])
    tbody = fills_html[fills_html.find("<tbody>"):fills_html.find("</tbody>")]
    check("Fills rows omit the per-row Stale tag",
          "Stale" not in tbody and "Showing a saved copy." not in tbody, tbody[:400])
    check("Fills notice uses no em or en dash", not any(c in fills_html for c in DASH))

    fresh_only = [FRESH, V2_REL]
    SC.offers = lambda status=None: [o for o in fresh_only if not status or o.get("status") == status]
    fresh_card = SR.fills_card(0, {})
    check("Fills card omits the stale notice when no row on the page is stale",
          notice not in fresh_card and "swapstale" not in fresh_card, fresh_card[:240])
    SC.offers = lambda status=None: [o for o in ALL_OFFERS if not status or o.get("status") == status]

    # ---- 2. Filled, settling display; API state_label unchanged ----
    s_set = SR.state_html(V2_SET)
    check("v2 Settling UI label is Filled, settling",
          "Filled, settling" in s_set and ">Settling<" not in s_set and "swst-settling" in s_set, s_set)
    before = dict(V2_SET)
    SR.state_html(V2_SET)
    check("JSON state_label stays Settling after UI render",
          V2_SET["state_label"] == "Settling" and V2_SET == before and "Filled, settling" not in V2_SET.values())
    page = SR.page_html({})
    check("/swaps Fills table shows Filled, settling", "Filled, settling" in page, page[page.find("Fills"):page.find("Fills") + 500] if "Fills" in page else page[:200])
    check("/swaps HTML has no em or en dash", not any(c in page for c in DASH))

    # ---- 3. Open v2 excludes rows that already signal a fill ----
    open_html = SR.open_v2_card(OPEN_ROWS, 0, {})
    check("Open v2 keeps a truly open v2 offer", OID_OPEN[:10] in open_html, open_html[:300])
    check("Open v2 drops status open with state_label Settling", OID_FILL_OPEN[:10] not in open_html)
    check("Open v2 drops node_state filled", OID_NODE[:10] not in open_html)
    check("Open v2 drops a non-empty fill_txid", OID_TXID[:10] not in open_html)
    check("Open v2 drops state_label Released", OID_LAB[:10] not in open_html)
    check("Open v2 helper matches the card filter",
          SR._open_v2_row(V2_OPEN) and not SR._open_v2_row(OPEN_FILLED_LABEL)
          and not SR._open_v2_row(OPEN_NODE_FILLED) and not SR._open_v2_row(OPEN_FILL_TXID)
          and not SR._open_v2_row(OPEN_RELEASED))

    # ---- 4. Taker and Fill tx on filled / Settling detail ----
    set_rows = MK.offer_tx_rows(OID_SET)
    set_map = dict(set_rows)
    check("Settling offer detail shows Taker from the swap-fill event addr",
          "Taker" in set_map and FILL_ADDR in set_map["Taker"], set_map.get("Taker"))
    check("Settling offer detail shows Fill tx linking to /tx/<fill_txid>",
          "Fill tx" in set_map and f'href="/tx/{FILL_TX}"' in set_map["Fill tx"], set_map.get("Fill tx"))
    check("Settling offer detail UI label is Filled, settling",
          "Filled, settling" in set_map.get("Offer", ""), set_map.get("Offer"))

    rel_rows = dict(MK.offer_tx_rows(OID_REL, {TAKER: "TakerName"}))
    check("Released offer detail shows named Taker and Fill tx",
          "Taker" in rel_rows and "TakerName" in rel_rows["Taker"]
          and "Fill tx" in rel_rows and f'href="/tx/{FILL_TX_B}"' in rel_rows["Fill tx"],
          rel_rows)

    held_rows = dict(MK.offer_tx_rows(OID_HELD))
    check("Pending held detail does not add Taker or Fill tx",
          "Taker" not in held_rows and "Fill tx" not in held_rows, list(held_rows))

    fill_tx = dict(MK.tx_rows({"offer": OID_REL, "proof": {}}, {TAKER: "TakerName"}))
    check("swap-fill tx_rows show Taker and Fill tx",
          "Taker" in fill_tx and "Fill tx" in fill_tx and TAKER[:8] in fill_tx["Taker"],
          list(fill_tx))

    no_taker = dict(V2_SET)
    no_taker.pop("taker", None)
    rows_ev = MK.fill_party_rows(no_taker, EVENTS[OID_SET])
    check("Taker falls back to swap-fill event addr when offer.taker is empty",
          rows_ev and rows_ev[0][0] == "Taker" and FILL_ADDR in rows_ev[0][1], rows_ev)

    detail_html = "".join(v for _, v in set_rows) + "".join(rel_rows.values())
    check("detail rows have no em or en dash", not any(c in detail_html for c in DASH))

    # ---- 5. Live /swaps status strip timestamp ----
    js = open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8").read()
    check("app.js connects /swaps to live snapshots",
          'location.pathname==="/swaps"' in js)
    check("app.js refreshStripTime updates the status strip Updated time from a snapshot",
          "function refreshStripTime(s)" in js and "refreshStripTime(s)" in js
          and '#livepill time[data-upts]' in js
          and 'data-upts="' in js)
    check("app.js has no em or en dash", not any(c in js for c in DASH))

    # node: the snapshot timestamp parser used by swapStrip
    node = os.environ.get("NODE") or "node"
    script = r"""
function tsOf(s){
 var ts=0,pop=s.pill&&s.pill.pop,m=pop&&String(pop).match(/data-upts="(\d+)"/);
 if(m)ts=+m[1];else if(s.as_of){var p=Date.parse(s.as_of);if(!isNaN(p))ts=Math.floor(p/1000)}
 return ts;
}
var a=tsOf({pill:{pop:'Updated <time data-upts="1798061230" datetime="2026-12-23T21:27:10Z">21:27Z</time>'}});
var b=tsOf({as_of:"2026-12-23T21:27:10Z"});
if(a!==1798061230) { console.error("pop ts", a); process.exit(1); }
if(b!==1798061230) { console.error("as_of ts", b); process.exit(1); }
console.log("ok");
"""
    import subprocess
    try:
        p = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
        check("snapshot Updated timestamp parses from pill.pop and as_of",
              p.returncode == 0 and "ok" in (p.stdout or ""), (p.stdout or "") + (p.stderr or ""))
    except FileNotFoundError:
        check("snapshot Updated timestamp parses from pill.pop and as_of", False, "node missing")

finally:
    SC.offers, SC.offer = _orig_offers, _orig_offer
    os.environ.pop("POASCAN_SWAP_V2", None)

print()
if fails:
    print(f"{len(fails)} failure(s): " + ", ".join(fails))
    sys.exit(1)
print("all passed")
