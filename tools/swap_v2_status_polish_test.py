"""WS25 swap v2 status polish (poascan issue 323 Round 7), end to end through poascan.swap.api and pure over the new
swapv2 helpers. No network, no database: the swap store and host are small in-memory fakes, the minepoa explorer read
is a dict lookup, and POASCAN_SWAP_V2 is toggled around each call.

Covers the four Round 7 fixes:
  1. v2 version/release from the explorer offer tx when the archived swap-offer body is thin (and the local swap-fill
     fallback when a v2 fill body is archived);
  2. a v2 offer with a placeholder swap-fill event reads filled / Released with taker, fill txid and money moved once
     the explorer confirms a final v2 swap-fill (never Delisted or Open), and a final swap-cancel reads cancelled;
     a node-filled open/delisted row reads filled (status_basis node);
  3. a not-yet-archived offer is ingested read-only from the explorer offer tx instead of 404ing;
  4. a filled v2 offer with an all-zero takes count surfaces the real count from the explorer tx.
Plus: flag off is byte-identical (none of the WS25 passes run), and the explorer read is bounded (EXPLORER_MAX).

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
check("is_thin: non-dict is thin", V2.is_thin_offer_body(None) and V2.is_thin_offer_body("x"))
check("is_thin: {'epoch': null} placeholder is thin", V2.is_thin_offer_body({"epoch": None}))
check("is_thin: a real v1 body (offer terms, no v) is NOT thin",
      not V2.is_thin_offer_body({"want": {"asset": "SOL", "chain": "solana"}}))
check("is_thin: a body that names v is NOT thin", not V2.is_thin_offer_body({"v": 2}))
check("fill_is_v2: v==2", V2.fill_is_v2({"v": 2}))
check("fill_is_v2: proof shape with chain+ref and no v", V2.fill_is_v2({"proof": {"chain": "solana", "ref": "r"}}))
check("fill_is_v2: explicit v==1 is never v2 even with a proof", not V2.fill_is_v2({"v": 1, "proof": {"chain": "solana", "ref": "r"}}))
check("fill_is_v2: a bare proof with no chain/ref is no signal", not V2.fill_is_v2({"proof": {}}))
check("fallback: thin offer body + v2 fill body -> (2, attested)",
      V2.detect_version_fallback({"epoch": None}, {"v": 2, "proof": {"chain": "solana", "ref": "r"}}) == (2, "attested"))
check("fallback: missing offer body + cached intents seen -> (2, attested)",
      V2.detect_version_fallback(None, None, intents_seen=True) == (2, "attested"))
check("fallback: thin offer body, no fill, no intents -> (1, receipt)",
      V2.detect_version_fallback({"epoch": None}, None) == (1, "receipt"))
check("fallback: a real v1 offer body + v1 fill stays (1, receipt)",
      V2.detect_version_fallback({"want": {"asset": "SOL", "chain": "solana"}}, {"v": 1}) == (1, "receipt"))
check("fallback: a clear v2 offer body stays (2, attested)",
      V2.detect_version_fallback({"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}) == (2, "attested"))
check("tx_body: unwraps a {'body': {...}} envelope", V2.tx_body({"body": {"v": 2}}) == {"v": 2})
check("tx_body: a dict with no body is its own body", V2.tx_body({"v": 2}) == {"v": 2})
check("tx_is_final: final true", V2.tx_is_final({"final": True}) and V2.tx_is_final({"final": 1}))
check("tx_is_final: a finality word under state", V2.tx_is_final({"state": "landed"}))
check("tx_is_final: not final on anything weaker", not V2.tx_is_final({"final": 0, "state": "pending"}))
check("settlement_kind: a final swap-fill", V2.settlement_kind({"type": "swap-fill", "final": True}) == ("fill", True))
check("settlement_kind: a non-final swap-cancel", V2.settlement_kind({"type": "swap-cancel"}) == ("cancel", False))
check("settlement_kind: an unrelated tx", V2.settlement_kind({"type": "transfer", "final": True}) == (None, True))
_orow = V2.offer_row_from_tx({"id": "f" * 64, "type": "swap-offer", "from_addr": "poa1m", "ts": 1000,
                              "body": {"amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.5, "to": "solto"}, "expires_ts": 4000000000}}, now=2000)
check("offer_row_from_tx: maps offer terms read-only",
      _orow and _orow["offer_id"] == "f" * 64 and _orow["maker"] == "poa1m" and _orow["poa"] == 100.0
      and _orow["chain"] == "solana" and _orow["asset"] == "SOL" and _orow["want"] == 1.5 and _orow["pay_to"] == "solto"
      and _orow["status"] == "open" and _orow["created_ts"] == 1000)
check("offer_row_from_tx: a non-offer tx returns None", V2.offer_row_from_tx({"id": "a" * 64, "type": "swap-fill"}) is None)

# ---------------- end-to-end over enrich with fakes ----------------
MAKER, TAKER = "poa1maker", "poa1taker"
PAST_FILL = 1_700_000_000          # well before the attest deadline computed from PARAMS, so a confirmed fill reads Released
EXPIRES = 1_700_001_000
PARAMS = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}

NF_OID = "a" * 64          # open, node_state filled -> filled/Released (item 1, node), v1 body
DELIST_OID = "b" * 64      # delisted, thin body + v2 fill body, placeholder fill event -> explorer confirms filled (item 2)
THIN_OID = "c" * 64        # open, thin body, no local v2 signal -> explorer offer tx says v2 (item 1, explorer)
ZTAKES_OID = "d" * 64      # filled v2, all-zero takes -> explorer takes count (item 4)
V1_OID = "e" * 64          # a real v1 open offer -> untouched (no reads, stays v1/open)
CANCEL_OID = "f" * 64      # delisted, v2, placeholder cancel event -> explorer confirms cancelled (item 2)
INGEST_OID = "1" * 64      # not archived -> ingested from the explorer offer tx (item 3)
FILL_TX = "9" * 64
CANCEL_TX = "8" * 64

OFFERS = {
    NF_OID: dict(offer_id=NF_OID, maker=MAKER, status="open", node_state="filled", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
    DELIST_OID: dict(offer_id=DELIST_OID, maker=MAKER, status="delisted", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
    THIN_OID: dict(offer_id=THIN_OID, maker=MAKER, status="open", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
    ZTAKES_OID: dict(offer_id=ZTAKES_OID, maker=MAKER, taker=TAKER, status="filled", poa=100.0, fee_bp=100,
                     fill_txid=FILL_TX, fill_ts=PAST_FILL, node_state="filled", expires_ts=EXPIRES,
                     takes_json=json.dumps({"registered": 0, "released": 0, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": None})),
    V1_OID: dict(offer_id=V1_OID, maker=MAKER, status="open", poa=50.0, fee_bp=100, expires_ts=4_000_000_000),
    CANCEL_OID: dict(offer_id=CANCEL_OID, maker=MAKER, status="delisted", poa=100.0, fee_bp=100, expires_ts=EXPIRES),
}
OFFER_BODIES = {
    NF_OID: {"want": {"asset": "SOL", "chain": "solana"}},            # a real v1 body (node-filled still applies)
    DELIST_OID: {"epoch": None},                                      # thin placeholder
    THIN_OID: {"epoch": None},                                       # thin placeholder
    ZTAKES_OID: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    V1_OID: {"want": {"asset": "SOL", "chain": "solana"}},
    CANCEL_OID: {"epoch": None},
}
FILL_BODIES = {DELIST_OID: {"v": 2, "proof": {"chain": "solana", "ref": "pref"}}}   # local v2 fill signal for DELIST
SETTLE_EVENTS = {
    DELIST_OID: {"fill": dict(txid=FILL_TX, addr=TAKER, ts=PAST_FILL, final=False)},   # placeholder, non-final locally
    CANCEL_OID: {"cancel": dict(txid=CANCEL_TX, addr=MAKER, ts=PAST_FILL, final=False)},
}
TAKES_DOC = {"registered": 2, "released": 1, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": PAST_FILL}
EXPLORER = {
    FILL_TX: {"id": FILL_TX, "type": "swap-fill", "final": True, "body": {"v": 2, "proof": {"chain": "solana", "ref": "pref"}, "takes": TAKES_DOC}},
    CANCEL_TX: {"id": CANCEL_TX, "type": "swap-cancel", "final": True, "body": {"v": 2}},
    THIN_OID: {"id": THIN_OID, "type": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}},
    ZTAKES_OID: {"id": ZTAKES_OID, "type": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}, "takes": TAKES_DOC}},
    CANCEL_OID: {"id": CANCEL_OID, "type": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}},
    INGEST_OID: {"id": INGEST_OID, "type": "swap-offer", "from_addr": MAKER, "ts": PAST_FILL,
                 "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "solto"}, "expires_ts": 4_000_000_000}},
}
reads = []

class FakeStore:
    def offer(self, oid): return dict(OFFERS[oid]) if oid in OFFERS else None
    def events(self, oid): return []
    def events_all(self): return {}
    def chains(self): return {}
    def receipt_signed(self): return set()
    def fill_submitted(self): return set()
    def offer_bodies(self, oids): return {o: OFFER_BODIES[o] for o in oids if o in OFFER_BODIES}
    def fill_bodies(self, oids): return {o: FILL_BODIES[o] for o in oids if o in FILL_BODIES}
    def fill_body(self, oid): return FILL_BODIES.get(oid)
    def settlement_events(self, oids): return {o: SETTLE_EVENTS[o] for o in oids if o in SETTLE_EVENTS}

class FakeHost:
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_version = staticmethod(V2.detect_version)
    swap_v2_detect_fallback = staticmethod(V2.detect_version_fallback)
    swap_v2_is_thin = staticmethod(V2.is_thin_offer_body)
    swap_v2_tx_body = staticmethod(V2.tx_body)
    swap_v2_settlement_kind = staticmethod(V2.settlement_kind)
    swap_v2_offer_row_from_tx = staticmethod(V2.offer_row_from_tx)
    swap_v2_fill_outcome = staticmethod(V2.fill_outcome)
    swap_v2_attest_pair = staticmethod(V2.attest_pair)
    swap_v2_parse_fill = staticmethod(V2.parse_fill)
    swap_v2_release_view = staticmethod(V2.release_view)
    def params(self): return dict(PARAMS)
    def escrow_refunds(self): return {}
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid):
        reads.append(txid)
        return EXPLORER.get(txid)

class FakeState:
    def correct(self, rows): return rows

API.S = FakeStore()
API.H = FakeHost()
API.ST = FakeState()

def enrich(oids, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"
    else: os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(OFFERS[o]) for o in oids])}
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)

on = enrich([NF_OID, DELIST_OID, THIN_OID, ZTAKES_OID, V1_OID, CANCEL_OID], True)

# item 1: node-filled open row reads filled/Released with money moved and status_basis node
nf = on[NF_OID]
check("item1 node: open+node filled -> status filled", nf["status"] == "filled")
check("item1 node: state_label Released", nf["state_label"] == "Released")
check("item1 node: status_basis node", nf.get("status_basis") == "node")
check("item1 node: money_moved true", nf.get("money_moved") is True)

# item 1: thin offer body with an explorer offer tx that says v2 -> version 2
th = on[THIN_OID]
check("item1 explorer: thin body + explorer v2 -> version 2", th.get("version") == 2 and th.get("release_mode") == "attested")

# item 2: delisted v2 with a placeholder fill event -> explorer confirms filled/Released, taker + fill txid + money moved
dl = on[DELIST_OID]
check("item2: version 2 from the local v2 fill fallback", dl.get("version") == 2)
check("item2: delisted -> filled (never Delisted/Open once filled)", dl["status"] == "filled" and dl["state_label"] == "Released")
check("item2: status_basis explorer", dl.get("status_basis") == "explorer")
check("item2: taker populated from the known fill event", dl.get("taker") == TAKER)
check("item2: fill txid populated", dl.get("fill_txid") == FILL_TX)
check("item2: money moved true", dl.get("money_moved") is True)
check("item2: takes count from the explorer fill", dl.get("takes") and dl["takes"].get("released") == 1 and dl["takes"].get("registered") == 2)

# item 2: a final swap-cancel marks the offer cancelled
cn = on[CANCEL_OID]
check("item2 cancel: version 2 via explorer", cn.get("version") == 2)
check("item2 cancel: delisted -> cancelled", cn["status"] == "cancelled" and cn["state_label"] == "Cancelled")
check("item2 cancel: cancel txid populated, no taker/fill", cn.get("cancel_txid") == CANCEL_TX and not cn.get("taker") and not cn.get("fill_txid"))

# item 4: a filled v2 with all-zero takes gets the real count from the explorer offer tx
zt = on[ZTAKES_OID]
check("item4: filled v2 surfaces a non-zero takes count", zt.get("takes") and zt["takes"].get("registered") == 2 and zt["takes"].get("released") == 1)

# a real v1 open offer is untouched: stays v1/open, no explorer read for it
v1 = on[V1_OID]
check("v1: stays version 1 / open", v1.get("version") == 1 and v1["status"] == "open")
check("v1: no explorer read was made for the untouched v1/real rows", V1_OID not in reads)

# bounded: no more explorer reads than EXPLORER_MAX in a build
check("bounded: EXPLORER_MAX cap exists and reads stay within it", API.EXPLORER_MAX == 25 and len(reads) <= API.EXPLORER_MAX)

# ---------------- flag off: byte-identical (no WS25 passes run) ----------------
off = enrich([NF_OID, DELIST_OID, THIN_OID, ZTAKES_OID, V1_OID], False)
check("flag off: node-filled open row stays open (correction gated)", off[NF_OID]["status"] == "open")
check("flag off: no version key", "version" not in off[NF_OID] and "version" not in off[THIN_OID])
check("flag off: no status_basis key", "status_basis" not in off[NF_OID] and "status_basis" not in off[DELIST_OID])
check("flag off: delisted stays delisted (no explorer correction)", off[DELIST_OID]["status"] == "delisted")

# ---------------- item 3: ingest a not-archived offer from the explorer offer tx ----------------
def offer_json(oid, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"
    else: os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return API.offer_json(oid)
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)

ing = offer_json(INGEST_OID, True)
check("item3: a missing offer is ingested from the explorer offer tx (flag on)",
      ing and ing["offer"]["offer_id"] == INGEST_OID and ing["offer"]["status"] == "open" and ing["offer"].get("version") == 2)
check("item3: an ingested offer carries no local events", ing and ing["events"] == [])
check("item3: flag off does not ingest (404 as before)", offer_json(INGEST_OID, False) is None)
UNKNOWN = "2" * 64
check("item3: an unknown id still reads None (no ingest)", offer_json(UNKNOWN, True) is None)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 status polish checks passed")
