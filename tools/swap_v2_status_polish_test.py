"""WS25 swap v2 status polish (poascan issue 323 Round 7, review round 3), end to end through poascan.swap.api and
pure over the swapv2 helpers. No network, no database: the swap store and host are in-memory fakes, the minepoa reads
(GET /api/explorer/tx/<id> and the node per-offer GET /api/swaps/<id>) are dict lookups with a fake cache that mirrors
the host's TTL cache, and POASCAN_SWAP_V2 is toggled around each call.

Shapes are the REAL ones the reviewer confirmed:
  * explorer offer tx: type swap-offer at top level, body.v 2 / body.release attested;
  * explorer fill tx: type swap-fill, final 1, body.v 2 with proof, from_addr = taker;
  * node per-offer GET /api/swaps/<id>: keys offer_id, state, fill_txids, maker, expires_ts, as_of, checkpoint_height,
    stale_age_s. It carries NO takes and NO taker, so the taker is linked from the fill tx and no takes count is set.

Covers the round-3 must-fixes and the nice-to-haves:
  1. no takes field is read from the node body (no fabricated takes), and the budget is not starved by a takes chase;
  2. priority: delisted/held and stored pending events before recently expired; ancient (pruned) expired and open rows
     get no settlement read; a delisted row settles on a cold build even behind >25 filled rows missing takes;
  3. a node-settled fill shows the filled event in the timeline;
  + pruned offer (node 404) with a stored non-final event is confirmed via the explorer fallback;
  + late fill/cancel win over expired; ingested offer is node-settled; refund is never overridden.

Run: python3 tools/swap_v2_status_polish_test.py"""
import importlib, json, os, sys, time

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
check("is_thin: a real v1 body is NOT thin", not V2.is_thin_offer_body({"want": {"asset": "SOL", "chain": "solana"}}))
check("fallback: thin body + v2 fill body -> (2, attested)", V2.detect_version_fallback({"epoch": None}, {"v": 2, "proof": {"chain": "solana", "ref": "r"}}) == (2, "attested"))
check("settlement_kind: final swap-fill", V2.settlement_kind({"type": "swap-fill", "final": 1}) == ("fill", True))
# node_settlement against the REAL shape (no taker key): taker is None, fill txid is the newest of fill_txids
real = {"offer_id": "x" * 64, "state": "filled", "fill_txids": ["9" * 64, "a" * 64], "maker": "poa1m",
        "expires_ts": 1, "as_of": 2, "checkpoint_height": 3, "stale_age_s": 4}
ns = V2.node_settlement(real)
check("node_settlement: real shape -> state filled, newest fill txid, taker None", ns == {"state": "filled", "fill_txid": "a" * 64, "cancel_txid": None, "taker": None})
check("node_settlement: cancelled via cancel_txids", V2.node_settlement({"state": "cancelled", "cancel_txids": ["c" * 64]})["cancel_txid"] == "c" * 64)
check("node_settlement: a taker IS read when present (tolerant/future-proof)", V2.node_settlement({"state": "filled", "fill_txids": ["d" * 64], "taker": "poa1t"})["taker"] == "poa1t")
check("node_settlement: non-dict -> None", V2.node_settlement(None) is None)

# ---------------- end-to-end over enrich with fakes ----------------
NOW = int(time.time())
MAKER = "poa1maker"
TAKER1, TAKER2, TAKERP, TAKER3 = "poa1taker1", "poa1taker2", "poa1takerp", "poa1taker3"
PARAMS = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}
RECENT = NOW - 7200          # 2 h ago: within the lookback window AND past the attest deadline (reads Released)
RECENT_CANCEL = NOW - 300    # 5 min ago: recently expired
ANCIENT = NOW - 10 * 86400   # 10 days ago: pruned, outside the lookback window

FFCB = "f" * 64              # node-filled, link taker+fill from the fill tx (item: #5 carry-forward); no takes set
DELIST = "d" * 64            # delisted, thin body, node says filled: settles on the list (prio 1)
LATE_CANCEL_V1 = "e" * 64    # recently expired v1, node says cancelled
ANCIENT_EXP = "a" * 64       # ancient expired, no stored event: NOT probed (bounded out), stays expired
PRUNED = "9" * 64            # ancient expired, node 404s, but a stored non-final fill event -> explorer fallback
REFUND = "c" * 64            # recently expired v2 with an escrow refund: a node fill must NOT override it
OPEN_V1 = "b" * 64           # genuinely open: no settlement read, stays open
INGEST = "1" * 64            # not archived: ingested then node-settled (recently expired)
INGEST_OPEN = "2" * 64       # not archived, brand-new fast fill: synth status open (expires_ts > now) -> forced settle
INGEST_OLD = "3" * 64        # not archived, >6h-expired: synth status expired past the window -> forced settle
PRUNED_BOTH = "7" * 64       # pruned, stored NON-final fill + final cancel: fill-not-final falls back to the cancel
FILLF, FILLD, FILLP, FILL3 = "f1" + "0" * 62, "d1" + "0" * 62, "90" + "0" * 62, "13" + "0" * 62
FILL_IO, FILL_IOLD, FILL_NF = "20" + "0" * 62, "30" + "0" * 62, "70" + "0" * 62
CANCEL1, CANCEL_FIN = "e1" + "0" * 62, "7c" + "0" * 62
TAKER_IO, TAKER_IOLD = "poa1takerio", "poa1takeriold"

OFFERS = {
    FFCB: dict(offer_id=FFCB, maker=MAKER, status="filled", node_state="filled", poa=100.0, fee_bp=100, expires_ts=RECENT),
    DELIST: dict(offer_id=DELIST, maker=MAKER, status="delisted", poa=100.0, fee_bp=100, expires_ts=RECENT),
    LATE_CANCEL_V1: dict(offer_id=LATE_CANCEL_V1, maker=MAKER, status="expired", poa=50.0, fee_bp=100, expires_ts=RECENT_CANCEL),
    ANCIENT_EXP: dict(offer_id=ANCIENT_EXP, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=ANCIENT),
    PRUNED: dict(offer_id=PRUNED, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=ANCIENT),
    PRUNED_BOTH: dict(offer_id=PRUNED_BOTH, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=ANCIENT),
    REFUND: dict(offer_id=REFUND, maker=MAKER, status="expired", poa=100.0, fee_bp=100, expires_ts=RECENT),
    OPEN_V1: dict(offer_id=OPEN_V1, maker=MAKER, status="open", poa=50.0, fee_bp=100, expires_ts=NOW + 10000),
}
OFFER_BODIES = {
    FFCB: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    DELIST: {"epoch": None},                                          # thin: version from the explorer offer tx
    LATE_CANCEL_V1: {"want": {"asset": "SOL", "chain": "solana"}},    # real v1 body
    ANCIENT_EXP: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    PRUNED: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    PRUNED_BOTH: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    REFUND: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    OPEN_V1: {"want": {"asset": "SOL", "chain": "solana"}},
}
REFUNDS = {REFUND: {"close_ts": RECENT, "label": "seg"}}

def nbody(state, fills=None, cancels=None, exp=1):
    d = {"offer_id": "x", "state": state, "maker": MAKER, "expires_ts": exp, "as_of": NOW, "checkpoint_height": 1, "stale_age_s": 0}
    if fills is not None: d["fill_txids"] = fills
    if cancels is not None: d["cancel_txids"] = cancels
    return d

EXPLORER = {   # offer txs (swap-offer, body.v 2) and fill txs (swap-fill, final 1, from_addr = taker)
    DELIST: {"id": DELIST, "type": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}},
    INGEST: {"id": INGEST, "type": "swap-offer", "from_addr": MAKER, "ts": RECENT,
             "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "solto"}, "expires_ts": RECENT}},
    INGEST_OPEN: {"id": INGEST_OPEN, "type": "swap-offer", "from_addr": MAKER, "ts": NOW,
                  "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "solto"}, "expires_ts": NOW + 10000}},
    INGEST_OLD: {"id": INGEST_OLD, "type": "swap-offer", "from_addr": MAKER, "ts": ANCIENT,
                 "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "solto"}, "expires_ts": ANCIENT}},
    FILL_IO: {"id": FILL_IO, "type": "swap-fill", "final": 1, "from_addr": TAKER_IO, "ts": NOW, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rio"}}},
    FILL_IOLD: {"id": FILL_IOLD, "type": "swap-fill", "final": 1, "from_addr": TAKER_IOLD, "ts": ANCIENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "riold"}}},
    FILL_NF: {"id": FILL_NF, "type": "swap-fill", "final": 0, "from_addr": TAKERP, "ts": RECENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rnf"}}},
    CANCEL_FIN: {"id": CANCEL_FIN, "type": "swap-cancel", "final": 1, "from_addr": MAKER, "ts": RECENT, "body": {"v": 2}},
    FILLF: {"id": FILLF, "type": "swap-fill", "final": 1, "from_addr": TAKER1, "ts": RECENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rf"}}},
    FILLD: {"id": FILLD, "type": "swap-fill", "final": 1, "from_addr": TAKER2, "ts": RECENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rd"}}},
    FILLP: {"id": FILLP, "type": "swap-fill", "final": 1, "from_addr": TAKERP, "ts": RECENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rp"}}},
    FILL3: {"id": FILL3, "type": "swap-fill", "final": 1, "from_addr": TAKER3, "ts": RECENT, "body": {"v": 2, "proof": {"chain": "solana", "ref": "r3"}}},
}
NODE = {   # GET /api/swaps/<id>: no takes, no taker; PRUNED and ANCIENT_EXP are intentionally ABSENT (node 404)
    FFCB: nbody("filled", fills=[FILLF]),
    DELIST: nbody("filled", fills=[FILLD]),
    LATE_CANCEL_V1: nbody("cancelled", cancels=[CANCEL1]),
    REFUND: nbody("filled", fills=[FILLD]),       # node says filled, but the escrow refund must win
    OPEN_V1: nbody("open"),
    INGEST: nbody("filled", fills=[FILL3]),
    INGEST_OPEN: nbody("filled", fills=[FILL_IO]),
    INGEST_OLD: nbody("filled", fills=[FILL_IOLD]),
    # PRUNED_BOTH is intentionally ABSENT (node 404)
}
SETTLE_EVENTS = {
    PRUNED: {"fill": dict(txid=FILLP, addr=TAKERP, ts=RECENT, final=False)},   # stored non-final fill event
    PRUNED_BOTH: {"fill": dict(txid=FILL_NF, addr=TAKERP, ts=RECENT, final=False),   # fill not final -> fall back to the cancel
                  "cancel": dict(txid=CANCEL_FIN, addr=MAKER, ts=RECENT, final=True)},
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
    def settlement_events(self, oids): return {o: SETTLE_EVENTS[o] for o in oids if o in SETTLE_EVENTS}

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
        if txid not in self.xcache:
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

on = enrich([FFCB, DELIST, LATE_CANCEL_V1, ANCIENT_EXP, PRUNED, PRUNED_BOTH, REFUND, OPEN_V1], True)

# #5 carry-forward: node-filled row links taker + fill from the fill tx (node body carries neither)
f = on[FFCB]
check("ffcb: filled / Released", f["status"] == "filled" and f["state_label"] == "Released")
check("ffcb: taker linked from the fill tx", f.get("taker") == TAKER1)
check("ffcb: fill txid from the node fill_txids", f.get("fill_txid") == FILLF)
check("ffcb: money moved", f.get("money_moved") is True)
check("ffcb: no takes count fabricated (no public source)", f.get("takes") is None)

# #2: a delisted row settles on the list (prio 1), not Delisted/Open; #3: the filled event shows in timeline
d = on[DELIST]
check("delist: version 2 via the explorer offer tx", d.get("version") == 2)
check("delist: delisted -> filled / Released", d["status"] == "filled" and d["state_label"] == "Released")
check("delist: taker + fill linked, money moved, status_basis node", d.get("taker") == TAKER2 and d.get("fill_txid") == FILLD and d.get("money_moved") is True and d.get("status_basis") == "node")
check("#3 timeline: node-settled fill shows a filled event with the fill txid",
      isinstance(d.get("timeline"), list) and any(e.get("event") == "filled" and e.get("txid") == FILLD for e in d["timeline"]))

# late cancel (recently expired v1) -> cancelled
lc = on[LATE_CANCEL_V1]
check("late-cancel v1: recently expired -> cancelled", lc["status"] == "cancelled" and lc["state_label"] == "Cancelled" and lc.get("cancel_txid") == CANCEL1)

# #2 bound: an ancient expired row with no stored event is NOT probed and stays expired (even though NODE would say filled)
ae = on[ANCIENT_EXP]
check("bound: ancient expired not probed, stays expired", ae["status"] == "expired")
check("bound: ancient expired offer id was never read", ANCIENT_EXP not in H.ncache)

# nice-to-have: a pruned offer (node 404) with a stored non-final fill event is confirmed via the explorer fallback
pr = on[PRUNED]
check("pruned: node 404 -> stored-event explorer fallback settles it filled", pr["status"] == "filled" and pr["state_label"] == "Released")
check("pruned: taker + fill linked via the explorer fallback, status_basis explorer", pr.get("taker") == TAKERP and pr.get("fill_txid") == FILLP and pr.get("status_basis") == "explorer")

# nice-to-have: a pruned offer with BOTH a non-final fill event and a final cancel event falls back to the cancel
pb = on[PRUNED_BOTH]
check("pruned both-events: non-final fill falls back to the final cancel -> cancelled", pb["status"] == "cancelled" and pb.get("cancel_txid") == CANCEL_FIN and not pb.get("fill_txid"))

# refund row: a node fill must NOT override the escrow refund
check("refund row is NOT overridden to filled", on[REFUND]["status"] == "expired" and on[REFUND].get("status_basis") != "node")
# open row: no settlement read, stays open
check("open offer stays open and was not read", on[OPEN_V1]["status"] == "open" and OPEN_V1 not in H.ncache)

# budget: a warm-cache rebuild makes zero NEW fetches; list == detail
x1, n1 = H.xup, H.nup
on2 = enrich([FFCB, DELIST, LATE_CANCEL_V1, ANCIENT_EXP, PRUNED, REFUND, OPEN_V1], True)
check("budget: a warm-cache rebuild makes zero new upstream fetches", H.xup == x1 and H.nup == n1)
check("list == detail: the delisted row reads filled on both builds", on2[DELIST]["status"] == "filled")

# ---------------- flag off: byte-identical (no WS25 pass runs) ----------------
off = enrich([FFCB, DELIST, LATE_CANCEL_V1, REFUND], False)
check("flag off: delisted stays delisted", off[DELIST]["status"] == "delisted")
check("flag off: no version / status_basis keys", "version" not in off[DELIST] and "status_basis" not in off[FFCB])

# ---------------- regression: >25 filled rows missing takes must NOT starve a delisted settle on a cold build ----------------
Hb = FakeHost(); API.H = Hb
try:
    os.environ["POASCAN_SWAP_V2"] = "1"
    # 30 filled rows that ALREADY have taker + fill_txid (no link needed) -> must get NO settlement read (prio None),
    # even though they carry no takes. Plus one delisted row the node says is filled -> must settle on the first build.
    big = []
    for i in range(30):
        oid = "%064x" % (0x5000 + i)
        big.append(dict(offer_id=oid, maker=MAKER, status="filled", node_state="filled", taker=TAKER1,
                        fill_txid="%064x" % (0x6000 + i), fill_ts=RECENT, poa=10.0, fee_bp=100, expires_ts=RECENT))
    big.append(dict(offer_id=DELIST, maker=MAKER, status="delisted", poa=100.0, fee_bp=100, expires_ts=RECENT))
    BIG_BODIES = {r["offer_id"]: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}} for r in big}
    BIG_BODIES[DELIST] = {"epoch": None}
    class FakeStoreBig(FakeStore):
        def offer_bodies(self, oids): return {o: BIG_BODIES[o] for o in oids if o in BIG_BODIES}
        def settlement_events(self, oids): return {}
    API.S = FakeStoreBig()
    out = {r["offer_id"]: r for r in API.enrich([dict(x) for x in big])}
    check("regression: the delisted row settles filled on the first cold build", out[DELIST]["status"] == "filled" and out[DELIST].get("fill_txid") == FILLD)
    check("regression: the 30 already-linked filled rows consumed no node reads (no takes chase)",
          all(("%064x" % (0x5000 + i)) not in Hb.ncache for i in range(30)))
    check("regression: at most EXPLORER_MAX new node fetches", Hb.nup <= API.EXPLORER_MAX)
finally:
    API.S = FakeStore(); API.H = H
    os.environ.pop("POASCAN_SWAP_V2", None)

# ---------------- ingest a not-archived offer, then node-settle it ----------------
def offer_json(oid, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"
    else: os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return API.offer_json(oid)
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)

ing = offer_json(INGEST, True)
check("ingest: a missing offer is ingested (not 404), version 2", ing and ing["offer"]["offer_id"] == INGEST and ing["offer"].get("version") == 2)
check("ingest: node-settled to filled / Released with taker + fill + money moved",
      ing and ing["offer"]["status"] == "filled" and ing["offer"]["state_label"] == "Released"
      and ing["offer"].get("taker") == TAKER3 and ing["offer"].get("fill_txid") == FILL3 and ing["offer"].get("money_moved") is True)
check("ingest: flag off does not ingest (404 as before)", offer_json(INGEST, False) is None)

# regression: an INGESTED offer is force-settled regardless of open status or the expiry window
io = offer_json(INGEST_OPEN, True)   # brand-new fast fill: synth status open (expires_ts > now)
check("ingest open: a fast-filled brand-new open offer settles to filled (forced node read, not left open)",
      io and io["offer"]["status"] == "filled" and io["offer"].get("taker") == TAKER_IO and io["offer"].get("fill_txid") == FILL_IO and io["offer"].get("money_moved") is True)
iold = offer_json(INGEST_OLD, True)   # >6h expired: outside EXPIRED_LOOKBACK_S
check("ingest old: a >6h-expired ingested offer settles to filled (forced node read, not left expired)",
      iold and iold["offer"]["status"] == "filled" and iold["offer"].get("taker") == TAKER_IOLD and iold["offer"].get("fill_txid") == FILL_IOLD)
check("ingest: the internal _ingested marker never leaks to output", io and "_ingested" not in io["offer"] and iold and "_ingested" not in iold["offer"])
check("ingest: an unknown id still reads None", offer_json("4" * 64, True) is None)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 status polish checks passed")
