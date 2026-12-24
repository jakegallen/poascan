"""WS29 swap v2 Round 10 items 2 and 3 (poascan issue 323 workstream 29), data side, through poascan.swap.api with
in-memory fakes. No network, no database. Flag POASCAN_SWAP_V2_ROUND10_FIXES (with POASCAN_SWAP_V2); off = byte-identical
to 5950071d. Models tools/swap_v2_round9_test.py (importlib, FakeStore/FakeHost, enrich, flag toggles).

Covers (poascan #323 comment 2026-12-24 "Tests"):
   8  detail saw filled, taker_credit 24.75; stored list row still open: list row reads filled, 24.75
   9  remembered detail filled; stored row open with same id: list shows filled, one row (no duplicate)
  10  offer known v2; a later thin-body, budget-exhausted build: version 2 (never back to 1)
  11  filled row with own fee_bp 100, Settling: fee_bp_basis "offer"; fallback row: "params"; refunded dead fill: none; open: none
  15  Fills card with a node_state "filled" row whose node read is old: no "Stale. Showing a saved copy."
  flag off: the overlay, the v2-seen upgrade and the fee_bp_basis "offer" label are all no-ops.

Run: python3 tools/swap_v2_round10_snapshot_test.py"""
import importlib, os, sys, time

os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES", "POASCAN_SWAP_V2_ROUND10_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)

from poascan import swapv2 as V2
API = importlib.import_module("poascan.swap.api")

def _r10(on):
    if on:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
    else:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ.pop("POASCAN_SWAP_V2_ROUND10_FIXES", None)
def _clear():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"): os.environ.pop(k, None)

NOW = int(time.time())
MAKER = "poa1maker"; TAKER = "poa1taker"
def row(oid, **kw):
    d = dict(offer_id=oid, maker=MAKER); d.update(kw); return d

# ---------------- item 2: overlay (_apply_overlay) ----------------
# 8: a remembered detail that is filled (taker_credit 24.75) overlays a stored OPEN list row of the same id
API._OVERLAY.clear(); API._V2_SEEN.clear()
OID = "8" * 64
API._overlay_remember(row(OID, status="filled", version=2, release_mode="attested", taker=TAKER,
                          fill_txid="f" * 64, fill_ts=NOW, taker_credit=24.75, fee_poa=0.25, node_state="filled",
                          status_basis="node", state_label="Released", money_moved=True))
rows = [row(OID, status="open", version=1)]
API._apply_overlay(rows)
check("8: an open list row is overlaid to filled from the detail", rows[0]["status"] == "filled")
check("8: taker_credit 24.75 carried from the detail", rows[0]["taker_credit"] == 24.75)
check("8: version upgraded to 2 and state_label Released", rows[0]["version"] == 2 and rows[0]["state_label"] == "Released")

# never backwards: a filled stored row is not pulled back to a (stale) open detail
API._OVERLAY.clear()
API._overlay_remember(row(OID, status="open", version=1))
rows_fwd = [row(OID, status="filled", version=2, taker_credit=9.9)]
API._apply_overlay(rows_fwd)
check("8b: a filled row is never moved back to open by a lower-rank overlay", rows_fwd[0]["status"] == "filled" and rows_fwd[0]["taker_credit"] == 9.9)
check("8b: version 2 is never moved back to 1", rows_fwd[0]["version"] == 2)

# 9: remembered filled, stored open same id -> one row, filled (through the real _build merge+overlay path, pure helpers)
API._OVERLAY.clear()
API._overlay_remember(row(OID, status="filled", version=2, taker_credit=1.0))
merged = [row(OID, status="open", version=1), row("a" * 64, status="open")]
API._apply_overlay(merged)
check("9: the overlaid id appears exactly once", [r["offer_id"] for r in merged].count(OID) == 1)
check("9: that one row reads filled", next(r for r in merged if r["offer_id"] == OID)["status"] == "filled")

# 10: an offer known v2; a later build produces version 1 (thin body, budget spent) -> _apply_v2_seen upgrades to 2
API._V2_SEEN.clear()
V2OID = "c" * 64
API._apply_v2_seen([row(V2OID, version=2, release_mode="attested")])   # first build: learns it is v2
later = [row(V2OID, version=1, release_mode="receipt")]                 # later build: thin body + exhausted budget
API._apply_v2_seen(later)
check("10: a known-v2 offer is upgraded back to version 2", later[0]["version"] == 2 and later[0]["release_mode"] == "attested")
check("10: a never-seen offer is left at version 1", (lambda rr: (API._apply_v2_seen(rr), rr[0]["version"] == 1)[1])([row("d" * 64, version=1)]))

# overlay signature moves when an offer advances (folded into _version so a cached list rebuilds)
API._OVERLAY.clear()
s0 = API._overlay_sig()
API._overlay_remember(row("e" * 64, status="filled"))
check("2(version): the overlay signature changes when a detail is remembered", API._overlay_sig() != s0)

# ---------------- round-2 MUST-FIX 1: equal-rank merge fills forward null fields (the taker_credit lag) ----------------
FF = "ff" + "0" * 62
API._OVERLAY.clear()
API._overlay_remember(row(FF, status="filled", version=2, taker_credit=24.75, fee_poa=0.25, fill_txid="f" * 64, fill_ts=NOW))
eq = [row(FF, status="filled", version=2, taker_credit=None)]
API._apply_overlay(eq)
check("MF1: an equal-rank filled list row picks up taker_credit 24.75 from the detail", eq[0]["taker_credit"] == 24.75)
check("MF1: the equal-rank merge also fills the missing fill_txid/fill_ts", eq[0]["fill_txid"] == "f" * 64 and eq[0]["fill_ts"] == NOW)
# equal rank never overwrites a value the list row already has
API._OVERLAY.clear()
API._overlay_remember(row(FF, status="filled", taker_credit=99.0))
eq2 = [row(FF, status="filled", taker_credit=5.0)]
API._apply_overlay(eq2)
check("MF1: an equal-rank merge never overwrites an existing non-null value", eq2[0]["taker_credit"] == 5.0)
# a lower-rank detail never regresses a filled row
API._OVERLAY.clear()
API._overlay_remember(row(FF, status="open"))
lo = [row(FF, status="filled", taker_credit=7.0)]
API._apply_overlay(lo)
check("MF1: a lower-rank (open) detail never pulls a filled row back to open", lo[0]["status"] == "filled" and lo[0]["taker_credit"] == 7.0)

# ---------------- round-2 MUST-FIX 2: a promote open->filled keeps/derives fee_bp_basis ----------------
PF = "fe" + "0" * 62
# detail carries no fee_bp_basis -> re-derived "offer" from the promoted row's own fee_bp
API._OVERLAY.clear()
API._overlay_remember(row(PF, status="filled", taker_credit=9.9, fee_poa=0.1, fill_txid="f" * 64, fill_ts=NOW))
pr = [row(PF, status="open", fee_bp=100)]
API._apply_overlay(pr)
check("MF2: a promoted open->filled own-fee row re-derives fee_bp_basis 'offer'", pr[0]["status"] == "filled" and pr[0]["fee_bp_basis"] == "offer")
# detail carries the params fallback label -> carried through the promote
API._OVERLAY.clear()
API._overlay_remember(row(PF, status="filled", taker_credit=9.9, fee_poa=0.1, fee_bp_basis="params", fill_txid="f" * 64))
pr2 = [row(PF, status="open", fee_bp=None)]
API._apply_overlay(pr2)
check("MF2: a promoted fallback row carries fee_bp_basis 'params'", pr2[0]["fee_bp_basis"] == "params")
# a refunded dead fill never gets fee_bp_basis, even when promoted
API._OVERLAY.clear()
API._overlay_remember(row(PF, status="filled", outcome="refunded_dead_fill", taker_credit=None, fill_txid="f" * 64))
pr3 = [row(PF, status="open", fee_bp=100)]
API._apply_overlay(pr3)
check("MF2: a promoted refunded dead fill never gets fee_bp_basis", "fee_bp_basis" not in pr3[0])
API._OVERLAY.clear()

# ---------------- round-3 MUST-FIX: equal-rank fill-forward is gated on EXACT status + not refunded ----------------
RF = "ef" + "0" * 62
# 1a: a Refunded list row must not receive taker_credit/fee_bp_basis/fill_txid/taker from an older filled detail
API._OVERLAY.clear()
API._overlay_remember(row(RF, status="filled", taker_credit=24.75, fee_bp_basis="offer", fill_txid="f" * 64, taker=TAKER))
refr = [row(RF, status="refunded", taker_credit=None)]
API._apply_overlay(refr)
check("MF3b: a Refunded list row keeps status refunded (not overwritten)", refr[0]["status"] == "refunded")
check("MF3b: a Refunded list row receives no taker_credit / fee_bp_basis / fill_txid / taker from a filled detail",
      refr[0].get("taker_credit") is None and "fee_bp_basis" not in refr[0] and not refr[0].get("fill_txid") and not refr[0].get("taker"))
# 1b: a refunded dead fill still reads status "filled" (outcome refunded_dead_fill); an older filled detail must not write to it
API._OVERLAY.clear()
API._overlay_remember(row(RF, status="filled", taker_credit=24.75, fee_bp_basis="offer", fill_txid="f" * 64, taker=TAKER))
dead = [row(RF, status="filled", outcome="refunded_dead_fill", taker_credit=None)]
API._apply_overlay(dead)
check("MF3b: a refunded dead fill (status filled) receives no credit/fill fields from an older filled detail",
      dead[0].get("taker_credit") is None and "fee_bp_basis" not in dead[0] and not dead[0].get("fill_txid") and not dead[0].get("taker"))
# 1c: a refunded-dead-fill DETAIL must not write onto a plain filled list row at equal rank either
API._OVERLAY.clear()
API._overlay_remember(row(RF, status="filled", outcome="refunded_dead_fill", fill_txid="f" * 64, taker=TAKER))
plain = [row(RF, status="filled", taker_credit=None)]
API._apply_overlay(plain)
check("MF3b: a refunded-dead-fill detail never fills a plain filled row (no fill_txid/taker written)",
      not plain[0].get("fill_txid") and not plain[0].get("taker"))
# 2: a cancelled list row must not take fill fields from a filled detail (status-boundary, same rank 2)
API._OVERLAY.clear()
API._overlay_remember(row(RF, status="filled", taker_credit=24.75, fill_txid="f" * 64, taker=TAKER))
canc = [row(RF, status="cancelled", cancel_txid="ca" + "0" * 62)]
API._apply_overlay(canc)
check("MF3b: a Cancelled list row keeps status cancelled and takes no fill fields", canc[0]["status"] == "cancelled" and not canc[0].get("fill_txid") and not canc[0].get("taker"))
# 3: the MF1 win still holds: both genuinely filled, non-refunded -> taker_credit 24.75 fills forward
API._OVERLAY.clear()
API._overlay_remember(row(RF, status="filled", taker_credit=24.75, fee_poa=0.25, fill_txid="f" * 64))
good = [row(RF, status="filled", taker_credit=None)]
API._apply_overlay(good)
check("MF3b: a legitimate both-filled non-refunded row still fills forward taker_credit 24.75", good[0]["taker_credit"] == 24.75)
API._OVERLAY.clear()

# ---------------- item 11: fee_bp_basis on every filled row (enrich with fakes) ----------------
EXP = NOW - 7200; PAST = NOW - 7200
PARAMS = {"swap_fee_bp": 100, "external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}
_PARAMS_BOX = {"p": dict(PARAMS)}
OWN = "11" + "0" * 62        # filled, OWN fee_bp 100 -> fee_bp_basis "offer"
FBK = "12" + "0" * 62        # filled, fee_bp null -> fallback -> fee_bp_basis "params"
REF = "13" + "0" * 62        # refunded dead fill (fee_bp null) -> no fee_bp_basis
OPN = "14" + "0" * 62        # open -> no fee_bp_basis
FTX = lambda p: p[:2] + "f" * 62
OFFERS = {
    OWN: dict(offer_id=OWN, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX(OWN), fill_ts=PAST, poa=10.0, fee_bp=100, expires_ts=EXP),
    FBK: dict(offer_id=FBK, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX(FBK), fill_ts=PAST, poa=10.0, fee_bp=None, expires_ts=EXP),
    REF: dict(offer_id=REF, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=FTX(REF), fill_ts=PAST, poa=10.0, fee_bp=100, expires_ts=EXP),
    OPN: dict(offer_id=OPN, maker=MAKER, status="open", poa=10.0, fee_bp=100, expires_ts=NOW + 10000),
}
BODIES = {o: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}} for o in OFFERS}

class FStore:
    def offer(self, oid): return dict(OFFERS[oid]) if oid in OFFERS else None
    def events(self, oid): return []
    def events_all(self): return {}
    def chains(self): return {}
    def receipt_signed(self): return set()
    def fill_submitted(self): return set()
    def offer_bodies(self, oids): return {o: BODIES[o] for o in oids if o in BODIES}
    def fill_bodies(self, oids): return {}
    def fill_body(self, oid): return None
    def settlement_events(self, oids): return {}
    def fill_events(self, oids): return {}
    def swaps_all(self): return [dict(OFFERS[o]) for o in OFFERS]

class FHost:
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_round8_on = staticmethod(V2.round8_on)
    swap_v2_round9_on = staticmethod(V2.round9_on)
    swap_v2_round10_on = staticmethod(V2.round10_on)
    swap_v2_version = staticmethod(V2.detect_version)
    swap_v2_detect_fallback = staticmethod(V2.detect_version_fallback)
    swap_v2_is_thin = staticmethod(V2.is_thin_offer_body)
    swap_v2_tx_body = staticmethod(V2.tx_body)
    swap_v2_settlement_kind = staticmethod(V2.settlement_kind)
    swap_v2_offer_row_from_tx = staticmethod(V2.offer_row_from_tx)
    swap_v2_node_settlement = staticmethod(V2.node_settlement)
    swap_v2_node_cancel_txids = staticmethod(V2.node_cancel_txids)
    swap_v2_node_fill_count = staticmethod(V2.node_fill_count)
    swap_v2_fill_outcome = staticmethod(V2.fill_outcome)
    swap_v2_attest_pair = staticmethod(V2.attest_pair)
    swap_v2_parse_fill = staticmethod(V2.parse_fill)
    swap_v2_release_view = staticmethod(V2.release_view)
    def params(self): return dict(_PARAMS_BOX["p"])
    def escrow_refunds(self): return {REF: {"ts": PAST, "notice_txid": "re" + "0" * 62, "close_ts": PAST}}
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid): return None
    def swap_explorer_tx_cached(self, txid): return False
    def swap_node_offer(self, oid): return None
    def swap_node_offer_cached(self, oid): return False
    def q1(self, *a): return {}
    def fetch_log(self, ep): return {}

class FState:
    def correct(self, rows): return rows

API.S = FStore(); API.H = FHost(); API.ST = FState()

def _flags(r9, r10):
    os.environ["POASCAN_SWAP_V2"] = "1"
    (os.environ.__setitem__ if r9 else os.environ.pop)("POASCAN_SWAP_V2_ROUND9_FIXES", *(("1",) if r9 else (None,)))
    (os.environ.__setitem__ if r10 else os.environ.pop)("POASCAN_SWAP_V2_ROUND10_FIXES", *(("1",) if r10 else (None,)))
def _clear_fee():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND9_FIXES", "POASCAN_SWAP_V2_ROUND10_FIXES"): os.environ.pop(k, None)

def enrich(oids, r9, r10):
    _PARAMS_BOX["p"] = dict(PARAMS); _flags(r9, r10)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(OFFERS[o]) for o in oids])}
    finally:
        _clear_fee()

# prod reality: Round 9 (the params/default fallback) and Round 10 (the "offer" label) are both on
on = enrich(list(OFFERS), True, True)
check("11: own fee_bp 100 filled row carries fee_bp_basis 'offer'", on[OWN].get("fee_bp_basis") == "offer")
check("11: the own-fee credit and fee_poa are unchanged (9.9 / 0.1)", on[OWN].get("taker_credit") == 9.9 and on[OWN].get("fee_poa") == 0.1)
check("11: a fee_bp-null filled row reads fee_bp_basis 'params' (the Round 9 fallback)", on[FBK].get("fee_bp_basis") == "params")
check("11: a refunded dead fill drops fee_bp_basis", "fee_bp_basis" not in on[REF])
check("11: a refunded dead fill keeps its own-fee fee_poa (not a fallback fee)", on[REF].get("fee_poa") == 0.1)
check("11: an open row carries no fee_bp_basis", "fee_bp_basis" not in on[OPN])
check("11: the 'offer' label persists through Released (past attest deadline)", on[OWN].get("state_label") == "Released" and on[OWN].get("fee_bp_basis") == "offer")

off = enrich([OWN], True, False)
check("flag off: an own-fee filled row carries NO fee_bp_basis (byte-identical)", "fee_bp_basis" not in off[OWN])
check("flag off: the own-fee credit is unchanged (9.9)", off[OWN].get("taker_credit") == 9.9)

# flag-off overlay/v2-seen are not applied by _build (gate off)
API.S = FStore(); API.H = FHost(); API.ST = FState()
API._OVERLAY.clear()
API._overlay_remember(dict(OFFERS[OPN], status="filled", taker_credit=5.0))
_r10(False)
try:
    built_off, _ = API._build("/api/swaps")
finally:
    _clear()
check("flag off: _build does not apply the overlay", next(r for r in built_off if r["offer_id"] == OPN)["status"] == "open")
_r10(True)
try:
    built_on, _ = API._build("/api/swaps")
finally:
    _clear()
check("flag on: _build applies the overlay (open -> filled)", next(r for r in built_on if r["offer_id"] == OPN)["status"] == "filled")
API._OVERLAY.clear()

# ---------------- item 15: the Fills "saved copy" banner ----------------
import poascan.swaprefund as SR
import poascan.swapclient as SC
FILLED_OLD = [dict(offer_id="f" * 64, maker=MAKER, poa=10.0, status="filled", node_state="filled", node_state_stale=True,
                   fill_txid="a" * 64, fill_ts=NOW, taker=TAKER, takes=None, take_path=None)]
OPEN_STALE = [dict(offer_id="b" * 64, maker=MAKER, poa=10.0, status="held", node_state="held", node_state_stale=True,
                   fill_txid=None, fill_ts=None, taker=None, takes=None, take_path=None)]
_orig_offers = SC.offers
def _banner(rows, on):
    SC.offers = lambda: [dict(r) for r in rows]
    _r10(on)
    try:
        return "Stale. Showing a saved copy." in SR.fills_card(0, {})
    except Exception as e:
        return "ERR:" + type(e).__name__
    finally:
        _clear(); SC.offers = _orig_offers

b_known_on = _banner(FILLED_OLD, True)
check("15: a node_state 'filled' (stale read) row shows NO saved-copy banner under the flag", b_known_on is False)
b_known_off = _banner(FILLED_OLD, False)
check("15 flag off: the same stale filled row DOES show the banner (byte-identical baseline)", b_known_off is True)
b_open_on = _banner(OPEN_STALE, True)
check("15: a stale held row with no settlement still shows the banner under the flag", b_open_on is True)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 10 items 2 and 3 (snapshot, fee_bp_basis) checks passed")
