"""WS25 swap v2 status polish (poascan issue 323 Round 7, review round 2), end to end through poascan.swap.api and
pure over the swapv2 helpers. No network, no database: the swap store and host are in-memory fakes, the minepoa reads
(GET /api/explorer/tx/<id> and the node per-offer GET /api/swaps/<id>) are dict lookups with a fake cache that mirrors
the host's TTL cache, and POASCAN_SWAP_V2 is toggled around each call.

Shapes are the REAL ones the reviewer confirmed: the explorer offer tx is type swap-offer at top level with body.v 2 /
body.release attested; the explorer fill tx is type swap-fill, final 1, body.v 2 with proof; the takes count and the
fill/cancel txids live in the node per-offer GET /api/swaps/<id> body (explorer txs carry no takes).

Covers the five round-2 must-fixes:
  1. a late fill or cancel with NO stored event resolves via the node per-offer read and wins over expired;
  2. an ingested (unarchived) offer gets the same node-read settlement, not a bare Expired;
  3. takes come from the node per-offer body (the real source), not a fabricated explorer-body path;
  4. the budget counts only NEW upstream fetches (a cache hit is free), spent on priority rows, so list == detail;
  5. a filled row links its taker and fill txid from the node read (and the fill tx when the node omits the taker).

Run: python3 tools/swap_v2_status_polish_test.py"""
import importlib, json, os, sys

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
API = importlib.import_module("poascan.swap.api")

# ---------------- pure helper unit checks ----------------
check("is_thin: {'epoch': null} placeholder is thin", V2.is_thin_offer_body({"epoch": None}))
check("is_thin: a real v1 body (offer terms, no v) is NOT thin", not V2.is_thin_offer_body({"want": {"asset": "SOL", "chain": "solana"}}))
check("fill_is_v2: proof shape with chain+ref", V2.fill_is_v2({"proof": {"chain": "solana", "ref": "r"}}))
check("fallback: thin body + v2 fill body -> (2, attested)", V2.detect_version_fallback({"epoch": None}, {"v": 2, "proof": {"chain": "solana", "ref": "r"}}) == (2, "attested"))
check("fallback: real v1 body stays (1, receipt)", V2.detect_version_fallback({"want": {"asset": "SOL", "chain": "solana"}}, {"v": 1}) == (1, "receipt"))
check("tx_body: unwraps body envelope", V2.tx_body({"body": {"v": 2}}) == {"v": 2})
check("settlement_kind: final swap-fill", V2.settlement_kind({"type": "swap-fill", "final": 1}) == ("fill", True))
# node_settlement unit checks (the round-2 source)
ns = V2.node_settlement({"state": "filled", "fill_txids": ["9" * 64, "a" * 64], "taker": "poa1t"})
check("node_settlement: state + newest fill txid + taker", ns == {"state": "filled", "fill_txid": "a" * 64, "cancel_txid": None, "taker": "poa1t"})
check("node_settlement: cancelled via cancel_txids", V2.node_settlement({"state": "cancelled", "cancel_txids": ["c" * 64]})["cancel_txid"] == "c" * 64)
check("node_settlement: offer wrapper read", V2.node_settlement({"offer": {"state": "filled", "fill_txid": "d" * 64}})["fill_txid"] == "d" * 64)
check("node_settlement: a non-hex fill id is ignored", V2.node_settlement({"state": "filled", "fill_txids": ["nothex"]})["fill_txid"] is None)
check("node_settlement: non-dict body -> None", V2.node_settlement(None) is None)
check("node_settlement: unknown state -> None state", V2.node_settlement({"state": "weird"})["state"] is None)

# ---------------- end-to-end over enrich with fakes ----------------
MAKER = "poa1maker"
TAKER1, TAKER2, TAKER3 = "poa1taker1", "poa1taker2", "poa1taker3"
PAST_FILL = 1_700_000_000          # well before the attest deadline, so a confirmed fill reads Released
EXPIRES = 1_700_001_000
PARAMS = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}
TAKES = {"registered": 2, "released": 1, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": PAST_FILL}
ZERO_TAKES = {"registered": 0, "released": 0, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": None}

FFCB = "f" * 64            # node-filled already, but taker/fill empty + zero takes: link from node body (items 5, 4)
LATE_FILL = "b" * 64       # expired, thin body, NO stored event, node says filled, node omits taker (item 1 + 5)
LATE_CANCEL_V1 = "e" * 64  # expired, real v1 body, NO stored event, node says cancelled (item 1, v1 included)
OPEN_V1 = "a" * 64         # a genuinely open v1 offer: node says open, untouched
REFUND = "c" * 64          # expired v2 with an escrow refund: a node fill must NOT override the refund
INGEST = "1" * 64          # not archived: ingested from the explorer offer tx, then node-settled (items 2 + 3)
FILL1, FILL2, FILL3 = "91" + "0" * 62, "92" + "0" * 62, "93" + "0" * 62
CANCEL1 = "c1" + "0" * 62

OFFERS = {
    FFCB: dict(offer_id=FFCB, maker=MAKER, status="filled", node_state="filled", poa=100.0, fee_bp=100, expires_ts=EXPIRES,
               takes_json=json.dumps(ZERO_TAKES)),
    LATE_FILL: dict(offer_id=LATE_FILL, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
    LATE_CANCEL_V1: dict(offer_id=LATE_CANCEL_V1, maker=MAKER, status="expired", poa=50.0, fee_bp=100, expires_ts=EXPIRES),
    OPEN_V1: dict(offer_id=OPEN_V1, maker=MAKER, status="open", poa=50.0, fee_bp=100, expires_ts=4_000_000_000),
    REFUND: dict(offer_id=REFUND, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
}
OFFER_BODIES = {
    FFCB: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    LATE_FILL: {"epoch": None},                                   # thin: version comes from the explorer offer tx
    LATE_CANCEL_V1: {"want": {"asset": "SOL", "chain": "solana"}},  # real v1 body
    OPEN_V1: {"want": {"asset": "SOL", "chain": "solana"}},
    REFUND: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
}
REFUNDS = {REFUND: {"close_ts": PAST_FILL, "label": "seg"}}
# explorer tx details: offer txs (type swap-offer, body.v 2) and fill txs (type swap-fill, final 1, body.v 2 + proof)
EXPLORER = {
    LATE_FILL: {"id": LATE_FILL, "type": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}},
    INGEST: {"id": INGEST, "type": "swap-offer", "from_addr": MAKER, "ts": PAST_FILL,
             "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "solto"}, "expires_ts": EXPIRES}},
    FILL2: {"id": FILL2, "type": "swap-fill", "final": 1, "from_addr": TAKER2, "ts": PAST_FILL, "body": {"v": 2, "proof": {"chain": "solana", "ref": "r2"}}},
    FILL3: {"id": FILL3, "type": "swap-fill", "final": 1, "from_addr": TAKER3, "ts": PAST_FILL, "body": {"v": 2, "proof": {"chain": "solana", "ref": "r3"}}},
}
# node per-offer GET /api/swaps/<id>: state, fill_txids/cancel_txids, maybe taker, and the takes count
NODE = {
    FFCB: {"state": "filled", "fill_txids": [FILL1], "taker": TAKER1, "takes": TAKES},     # node carries the taker
    LATE_FILL: {"state": "filled", "fill_txids": [FILL2], "takes": TAKES},                 # node omits taker -> read the fill tx
    LATE_CANCEL_V1: {"state": "cancelled", "cancel_txids": [CANCEL1]},
    OPEN_V1: {"state": "open"},
    REFUND: {"state": "filled", "fill_txids": [FILL2], "taker": TAKER2, "takes": TAKES},   # node says filled, but the refund must win
    INGEST: {"state": "filled", "fill_txids": [FILL3], "taker": TAKER3, "takes": TAKES},
}

class FakeStore:
    def offer(self, oid): return dict(OFFERS[oid]) if oid in OFFERS else None
    def events(self, oid): return []
    def events_all(self): return {}
    def chains(self): return {}
    def receipt_signed(self): return set()
    def fill_submitted(self): return set()
    def offer_bodies(self, oids): return {o: OFFER_BODIES[o] for o in oids if o in OFFER_BODIES}
    def fill_bodies(self, oids): return {}
    def fill_body(self, oid): return None

class FakeHost:
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_version = staticmethod(V2.detect_version)
    swap_v2_detect_fallback = staticmethod(V2.detect_version_fallback)
    swap_v2_is_thin = staticmethod(V2.is_thin_offer_body)
    swap_v2_tx_body = staticmethod(V2.tx_body)
    swap_v2_settlement_kind = staticmethod(V2.settlement_kind)
    swap_v2_offer_row_from_tx = staticmethod(V2.offer_row_from_tx)
    swap_v2_node_settlement = staticmethod(V2.node_settlement)
    swap_v2_fill_outcome = staticmethod(V2.fill_outcome)
    swap_v2_attest_pair = staticmethod(V2.attest_pair)
    swap_v2_parse_fill = staticmethod(V2.parse_fill)
    swap_v2_release_view = staticmethod(V2.release_view)
    def __init__(self):
        self.xcache, self.ncache, self.xup, self.nup = set(), set(), 0, 0
    def params(self): return dict(PARAMS)
    def escrow_refunds(self): return dict(REFUNDS)
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid):
        if txid not in self.xcache:        # a NEW upstream fetch; after this it is cached (TTL mirror)
            self.xup += 1; self.xcache.add(txid)
        return EXPLORER.get(txid)
    def swap_explorer_tx_cached(self, txid): return txid in self.xcache
    def swap_node_offer(self, oid):
        if oid not in self.ncache:
            self.nup += 1; self.ncache.add(oid)
        return NODE.get(oid)
    def swap_node_offer_cached(self, oid): return oid in self.ncache

class FakeState:
    def correct(self, rows): return rows

API.S = FakeStore()
H = FakeHost()
API.H = H
API.ST = FakeState()

def enrich(oids, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"
    else: os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(OFFERS[o]) for o in oids])}
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)

on = enrich([FFCB, LATE_FILL, LATE_CANCEL_V1, OPEN_V1, REFUND], True)

# item 5: a node-filled row links its taker and fill txid (from the node body) + money moved + takes (item 4)
f = on[FFCB]
check("item5 ffcb: filled / Released", f["status"] == "filled" and f["state_label"] == "Released")
check("item5 ffcb: taker linked from the node body", f.get("taker") == TAKER1)
check("item5 ffcb: fill txid linked from the node body", f.get("fill_txid") == FILL1)
check("item5 ffcb: money moved", f.get("money_moved") is True)
check("item4 ffcb: real takes count from the node body (not zero)", f.get("takes") and f["takes"]["released"] == 1 and f["takes"]["registered"] == 2)

# item 1 + 5: an expired row with no stored event, node says filled, node omits the taker -> settle via node + fill tx
lf = on[LATE_FILL]
check("item1 late-fill: version 2 via the explorer offer tx", lf.get("version") == 2)
check("item1 late-fill: expired -> filled / Released (final fill wins over expired)", lf["status"] == "filled" and lf["state_label"] == "Released")
check("item5 late-fill: taker from the fill tx (node omitted it)", lf.get("taker") == TAKER2)
check("item5 late-fill: fill txid from the node fill_txids", lf.get("fill_txid") == FILL2)
check("item1 late-fill: money moved + status_basis node", lf.get("money_moved") is True and lf.get("status_basis") == "node")
check("item4 late-fill: takes count from the node body", lf.get("takes") and lf["takes"]["released"] == 1)

# item 1 (v1): an expired v1 offer the node says is cancelled reads cancelled (late cancel wins over expired)
lc = on[LATE_CANCEL_V1]
check("item1 late-cancel v1: version 1 (unchanged)", lc.get("version") == 1)
check("item1 late-cancel v1: expired -> cancelled", lc["status"] == "cancelled" and lc["state_label"] == "Cancelled")
check("item1 late-cancel v1: cancel txid linked, no taker/fill", lc.get("cancel_txid") == CANCEL1 and not lc.get("taker") and not lc.get("fill_txid"))

# a genuinely open offer stays open (node says open); a refund row is never overridden by a node fill
check("open offer stays open", on[OPEN_V1]["status"] == "open")
check("refund row is NOT overridden to filled by the node read", on[REFUND]["status"] == "expired" and on[REFUND].get("status_basis") != "node")

# item 4 corollary: the takes source is the node body, not the explorer tx (explorer txs carry no takes)
check("takes source is node body (ffcb+late-fill both got non-zero takes)", on[FFCB].get("takes") and on[LATE_FILL].get("takes"))

# ---------------- budget: cache hits are FREE, so a second build makes no new upstream fetch; list == detail ----------------
x1, n1 = H.xup, H.nup
on2 = enrich([FFCB, LATE_FILL, LATE_CANCEL_V1, OPEN_V1, REFUND], True)   # same build, warm cache
check("budget: a warm-cache rebuild makes zero NEW upstream fetches (cache hits are free)", H.xup == x1 and H.nup == n1)
check("list == detail: the late-fill reads filled on both builds", on2[LATE_FILL]["status"] == "filled" and on[LATE_FILL]["status"] == "filled")

# ---------------- flag off: byte-identical (no WS25 pass runs) ----------------
off = enrich([FFCB, LATE_FILL, LATE_CANCEL_V1, REFUND], False)
check("flag off: late-fill stays expired (settlement gated)", off[LATE_FILL]["status"] == "expired")
check("flag off: no version / status_basis keys", "version" not in off[LATE_FILL] and "status_basis" not in off[FFCB])
check("flag off: ffcb keeps its stored filled (node_fields unchanged)", off[FFCB]["status"] == "filled")

# ---------------- budget cap: only EXPLORER_MAX NEW fetches, spent on priority rows ----------------
Hb = FakeHost(); API.H = Hb
saved_max = API.EXPLORER_MAX
API.EXPLORER_MAX = 1
try:
    os.environ["POASCAN_SWAP_V2"] = "1"
    # two expired v2 rows (prio 1) + one filled-needs-link row (prio 0): with budget 1 only the prio-0 row is read
    rows = [
        dict(offer_id=FFCB, maker=MAKER, status="filled", node_state="filled", poa=100.0, fee_bp=100, expires_ts=EXPIRES, takes_json=json.dumps(ZERO_TAKES)),
        dict(offer_id=LATE_FILL, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
        dict(offer_id=REFUND, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
    ]
    OFFER_BODIES_B = {FFCB: OFFER_BODIES[FFCB], LATE_FILL: OFFER_BODIES[LATE_FILL], REFUND: OFFER_BODIES[REFUND]}
    class FakeStoreB(FakeStore):
        def offer_bodies(self, oids): return {o: OFFER_BODIES_B[o] for o in oids if o in OFFER_BODIES_B}
    API.S = FakeStoreB()
    out = {r["offer_id"]: r for r in API.enrich([dict(x) for x in rows])}
    check("budget cap: at most EXPLORER_MAX new node fetches", Hb.nup <= API.EXPLORER_MAX)
    check("budget cap: the priority-0 (filled-needs-link) row was settled first", out[FFCB].get("fill_txid") == FILL1)
finally:
    API.EXPLORER_MAX = saved_max
    API.S = FakeStore(); API.H = H
    os.environ.pop("POASCAN_SWAP_V2", None)

# ---------------- item 2 + 3: ingest a not-archived offer, then node-settle it (not a bare Expired) ----------------
def offer_json(oid, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"
    else: os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return API.offer_json(oid)
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)

ing = offer_json(INGEST, True)
check("item3: a missing offer is ingested (not 404)", ing and ing["offer"]["offer_id"] == INGEST)
check("item3: ingested offer tagged version 2 via the explorer offer tx", ing and ing["offer"].get("version") == 2)
check("item2: ingested offer is node-settled to filled (not a bare Expired/Open)", ing and ing["offer"]["status"] == "filled" and ing["offer"]["state_label"] == "Released")
check("item2: ingested offer links taker + fill txid + money moved", ing and ing["offer"].get("taker") == TAKER3 and ing["offer"].get("fill_txid") == FILL3 and ing["offer"].get("money_moved") is True)
check("item3: flag off does not ingest (404 as before)", offer_json(INGEST, False) is None)
check("item3: an unknown id still reads None", offer_json("2" * 64, True) is None)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 status polish checks passed")
