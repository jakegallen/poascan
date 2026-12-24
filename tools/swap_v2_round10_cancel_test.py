"""WS29 swap v2 Round 10 item 4 (poascan issue 323 workstream 29): cancelled offers read cancelled, not Expired. Flag
POASCAN_SWAP_V2_ROUND10_FIXES (with POASCAN_SWAP_V2). The read-time fallback (poascan.swap.api) is exercised with in-memory
fakes; the thin-body cancel linker (poascan.swap.indexer.link_orphan_cancels) runs against a temp SQLite database.

Covers (poascan #323 comment 2026-12-24 "Tests"):
  12  expired row, node says cancelled with cancel_txids, expired more than 6 h: status cancelled, state_label Cancelled, cancel_txid set
  13  a thin-body final cancel linked through the node cancel_txids: resolve() stores cancelled
  14  expired row, node says expired: stays Expired
  flag off: an old expired row is never probed and stays Expired (byte-identical).

Run: python3 tools/swap_v2_round10_cancel_test.py"""
import importlib, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r10c.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"):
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
OLD = NOW - 13 * 3600   # expired more than EXPIRED_LOOKBACK_S (6 h) ago
CTX = "ca" + "0" * 62
MAKER = "poa1maker"

# ============================================================ item 4 read-time fallback (api.enrich) ===============
EXP = {
    "cx": dict(offer_id="cx" + "0" * 62, maker=MAKER, status="expired", expires_ts=OLD, poa=10.0, fee_bp=100),
    "ex": dict(offer_id="ex" + "0" * 62, maker=MAKER, status="expired", expires_ts=OLD, poa=10.0, fee_bp=100),
}
CXID, EXID = EXP["cx"]["offer_id"], EXP["ex"]["offer_id"]
BODIES = {o["offer_id"]: {"want": {"asset": "SOL", "chain": "solana"}, "amount": 10} for o in EXP.values()}   # not thin, not v2
NODE = {CXID: {"state": "cancelled", "cancel_txids": [CTX]}, EXID: {"state": "expired"}}

class FStore:
    def offer(self, oid): return dict(next(o for o in EXP.values() if o["offer_id"] == oid))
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
    def swaps_all(self): return [dict(o) for o in EXP.values()]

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
    def params(self): return {}
    def escrow_refunds(self): return {}
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid): return None
    def swap_explorer_tx_cached(self, txid): return False
    def swap_node_offer(self, oid): return NODE.get(oid)
    def swap_node_offer_cached(self, oid): return False
    def q1(self, *a): return {}
    def fetch_log(self, ep): return {}

class FState:
    def correct(self, rows): return rows

API.S = FStore(); API.H = FHost(); API.ST = FState()

def enrich(on):
    _r10(on)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(o) for o in EXP.values()])}
    finally:
        _clear()

on = enrich(True)
# 12: the node says cancelled for an offer expired > 6 h ago
check("12: an expired (>6h) row the node calls cancelled reads status cancelled", on[CXID].get("status") == "cancelled")
check("12: state_label Cancelled", on[CXID].get("state_label") == "Cancelled")
check("12: cancel_txid from the node cancel_txids", on[CXID].get("cancel_txid") == CTX)
check("12: status_basis node", on[CXID].get("status_basis") == "node")
check("12: refund_txid is the cancel (refund fields consistent)", on[CXID].get("refund_txid") == CTX)
check("12: a cancelled timeline step is present", any(e.get("event") == "cancelled" for e in (on[CXID].get("timeline") or [])))
# 14: the node says expired -> stays Expired, never turned cancelled
check("14: an expired row the node calls expired stays expired", on[EXID].get("status") == "expired")
check("14: its state_label stays Expired", on[EXID].get("state_label") == "Expired")

# flag off: the old expired row is never probed and stays expired (byte-identical)
off = enrich(False)
check("flag off: an old expired row is never turned cancelled (stays expired)", off[CXID].get("status") == "expired")
check("flag off: no status_basis / cancel_txid is added", "status_basis" not in off[CXID] and not off[CXID].get("cancel_txid"))

# ============================================================ item 4 linker (indexer.link_orphan_cancels, real DB) ===
os.environ["POASCAN_SWAP_V2"] = "1"   # swap_node_offer is gated on v2; the linker itself runs when job_swaps calls it under round10
from poascan import db
db.init()
IX = importlib.import_module("poascan.swap.indexer")
LOID = "1b" + "0" * 62
db.write("INSERT INTO swaps(offer_id, maker, status, expires_ts, poa, fee_bp, updated) VALUES(?,?,?,?,?,?,?)",
         (LOID, MAKER, "expired", OLD, 10.0, 100, NOW))
db.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,?,?,?,?)",
         (CTX, None, "swap-cancel", MAKER, OLD + 60, '{"epoch": null}', 1, NOW, 0, OLD))
# the node per-offer read: this offer is cancelled and names the archived thin cancel in cancel_txids
IX.H.swap_node_offer = lambda oid: {"state": "cancelled", "cancel_txids": [CTX]} if oid == LOID else None
n = IX.link_orphan_cancels(NOW)
r = db.q1("SELECT status, cancel_txid, cancel_ts FROM swaps WHERE offer_id=?", (LOID,))
check("13: link_orphan_cancels linked and resolved one offer", n == 1)
check("13: resolve() set the offer cancelled", r and r["status"] == "cancelled")
check("13: the recovered cancel_txid is stored", r and r["cancel_txid"] == CTX)
check("13: cancel_ts is the cancel tx time", r and r["cancel_ts"] == OLD + 60)
check("13: the orphan swap-cancel event now links to the offer", (db.q1("SELECT offer_id FROM swap_events WHERE txid=?", (CTX,)) or {}).get("offer_id") == LOID)

# ============================================================ round-2 MUST-FIX 3: the rotating cursor reaches rank 6+ ===
# Seven expired, unsettled offers ordered by offer_id; only the 6th (beyond the 5-per-run window) was cancelled on the
# node. A fixed top-5 window never reaches it; the persisted cursor must advance over successive runs until it does.
IX._set_cancel_cursor("")
OFFERS7 = ["%02d" % i + "0" * 62 for i in range(7)]   # "00..", "01.." ... "06.." ascending by offer_id
TGT = OFFERS7[5]                                        # the rank-6 target (the 4812b252-style row)
CTX_T = "cc" + "0" * 62
for o in OFFERS7:
    db.write("INSERT INTO swaps(offer_id, maker, status, expires_ts, poa, fee_bp, updated) VALUES(?,?,?,?,?,?,?)",
             (o, MAKER, "expired", OLD, 10.0, 100, NOW))
db.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,?,?,?,?)",
         (CTX_T, None, "swap-cancel", MAKER, OLD + 90, '{"epoch": null}', 1, NOW, 0, OLD))
calls = []
def fake_node7(oid):
    calls.append(oid)
    return {"state": "cancelled", "cancel_txids": [CTX_T]} if oid == TGT else {"state": "expired"}
IX.H.swap_node_offer = fake_node7

# run 1: the window is the first 5 offer_ids (00..04); the target is not reached, nothing linked, budget bounded
calls.clear(); IX.link_orphan_cancels(NOW)
check("MF3: run 1 reads at most CANCEL_LINK_PER_RUN offers (bounded)", len(calls) <= IX.CANCEL_LINK_PER_RUN)
check("MF3: run 1 does not reach the rank-6 target", TGT not in calls)
check("MF3: after run 1 the target is still expired", (db.q1("SELECT status FROM swaps WHERE offer_id=?", (TGT,)) or {})["status"] == "expired")

# run 2: the cursor advanced, so the window now covers the target; it gets its node cancel_txids and is linked
calls.clear(); IX.link_orphan_cancels(NOW)
check("MF3: run 2 reaches the target via the advanced cursor", TGT in calls)
check("MF3: run 2 is still bounded to CANCEL_LINK_PER_RUN reads", len(calls) <= IX.CANCEL_LINK_PER_RUN)
r7 = db.q1("SELECT status, cancel_txid FROM swaps WHERE offer_id=?", (TGT,))
check("MF3: resolve() set the rank-6 target cancelled", r7 and r7["status"] == "cancelled" and r7["cancel_txid"] == CTX_T)
check("MF3: a genuinely expired sibling (no cancel) stays expired", (db.q1("SELECT status FROM swaps WHERE offer_id=?", (OFFERS7[0],)) or {})["status"] == "expired")
_clear()

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 10 item 4 (cancelled offers) checks passed")
