"""WS27 swap v2 Round 8 backend fixes, data/display side (poascan issue 323 workstream 27), end to end through
poascan.swap.api with in-memory fakes. No network, no database. Two flags toggled together:
POASCAN_SWAP_V2 (v2 on) and POASCAN_SWAP_V2_ROUND8_FIXES (the Round 8 fixes). Off = byte-identical to pre-Round-8.

Covers:
  item 3  a filled row with a null taker links the taker + fill_ts from the stored NON-final swap-fill event (not
          dropped, node not cancelled); a dropped event does not link; a cancelled row never gets a taker; and a v2
          filled row with one known fill derives takes 1/1 with takes_basis "fill" (open/v1 rows unchanged).
  item 4  a stored OPEN v2 row the node says is filled settles to filled on BOTH the list and the detail; an ingested
          offer is remembered and merged into the /api/swaps list so it is not missing.
  item 5  timeline shows an "offered" entry from created_ts when no swap-offer event is archived, and the "filled"
          entry carries a ts (fill_ts, else the stored event ts).
  flag off every one of the above is a no-op (byte-identical).

Run: python3 tools/swap_v2_round8_test.py"""
import importlib, json, os, sys, time

os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
    os.environ.pop(k, None)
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

# flag gate unit checks
check("round8_on: off when neither flag set", not V2.round8_on())
os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
check("round8_on: still off without POASCAN_SWAP_V2", not V2.round8_on())
os.environ["POASCAN_SWAP_V2"] = "1"
check("round8_on: on when both flags set", V2.round8_on())
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "x"
check("round8_on: exact-string only", not V2.round8_on())
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"):
    os.environ.pop(k, None)

NOW = int(time.time())
MAKER = "poa1maker"
TAKER, TAKEROP = "poa1taker", "poa1takerop"
PAST = NOW - 7200
EXP = NOW - 7200
PARAMS = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}

FILLROW = "f" * 64        # filled, taker null, stored NON-final fill event -> link taker/fill_ts + takes 1/1
DROPROW = "d" * 64        # filled, taker null, fill event DROPPED, node filled no txid -> taker null, takes OMITTED (item 5)
CANCELROW = "c" * 64      # cancelled with a fill event -> taker stays null
OPENV2 = "a" * 64         # stored open v2, node says filled -> settles on list and detail (item 4)
V1FILL = "e" * 64         # v1 filled with one fill -> no takes derivation
OFFERED = "b" * 64        # filled, created_ts set, no swap-offer event -> timeline offered + filled ts
INGEST = "1" * 64         # not archived -> ingested + merged into the list
NFFILL = "7" * 64         # filled, known fill txid, taker null, node fill tx is NON-final swap-fill -> taker/fill_ts link (item 3, no final)
MULTI = "2" * 64          # stored open v2, node says filled naming TWO fill txids -> settles but NO takes 1/1 (item 3)
REFU = "3" * 64           # filled v2 with a published escrow refund + a fill event -> no taker link, takes OMITTED (items 4, 5)
FTX, FTX_OP, FTX_IN, FTX_OF, FTX_V1 = "f0"+"0"*62, "a0"+"0"*62, "10"+"0"*62, "b0"+"0"*62, "e0"+"0"*62
FTX_NF, FTX_M1, FTX_M2, FTX_RE = "70"+"0"*62, "21"+"0"*62, "22"+"0"*62, "30"+"0"*62
TAKER3, TAKER4 = "poa1taker3", "poa1taker4"

OFFERS = {
    FILLROW: dict(offer_id=FILLROW, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=None, fill_ts=None, poa=100.0, fee_bp=100, expires_ts=EXP),
    DROPROW: dict(offer_id=DROPROW, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=None, fill_ts=None, poa=100.0, fee_bp=100, expires_ts=EXP),
    CANCELROW: dict(offer_id=CANCELROW, maker=MAKER, status="cancelled", taker=None, cancel_txid="c9"+"0"*62, poa=100.0, fee_bp=100, expires_ts=EXP),
    OPENV2: dict(offer_id=OPENV2, maker=MAKER, status="open", poa=100.0, fee_bp=100, expires_ts=NOW + 10000),
    V1FILL: dict(offer_id=V1FILL, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX_V1, fill_ts=PAST, poa=50.0, fee_bp=100, expires_ts=EXP),
    OFFERED: dict(offer_id=OFFERED, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX_OF, fill_ts=PAST, created_ts=PAST - 50, poa=100.0, fee_bp=100, expires_ts=EXP),
    NFFILL: dict(offer_id=NFFILL, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=FTX_NF, fill_ts=None, poa=100.0, fee_bp=100, expires_ts=EXP),
    MULTI: dict(offer_id=MULTI, maker=MAKER, status="open", poa=100.0, fee_bp=100, expires_ts=NOW + 10000),
    REFU: dict(offer_id=REFU, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=None, fill_ts=None, poa=100.0, fee_bp=100, expires_ts=EXP),
}
OFFER_BODIES = {
    FILLROW: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    DROPROW: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    CANCELROW: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    OPENV2: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    V1FILL: {"want": {"asset": "SOL", "chain": "solana"}},
    OFFERED: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    NFFILL: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    MULTI: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    REFU: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
}
# fill_events: earliest NON-dropped swap-fill per offer (store.fill_events already filters dropped out)
FILL_EVENTS = {
    FILLROW: dict(txid=FTX, addr=TAKER, ts=PAST, final=False),
    OFFERED: dict(txid=FTX_OF, addr=TAKER, ts=PAST, final=True),
    V1FILL: dict(txid=FTX_V1, addr=TAKER, ts=PAST, final=True),
    # DROPROW absent (its only fill event is dropped); CANCELROW's fill event present but row is cancelled
    CANCELROW: dict(txid="c8"+"0"*62, addr="poa1wouldbe", ts=PAST, final=False),
    REFU: dict(txid=FTX_RE, addr="poa1wouldbe2", ts=PAST, final=False),   # present, but the row is refunded so it never links
}
EXPLORER = {
    FTX_OP: {"id": FTX_OP, "type": "swap-fill", "final": 1, "from_addr": TAKEROP, "ts": PAST, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rop"}}},
    FTX_IN: {"id": FTX_IN, "type": "swap-fill", "final": 1, "from_addr": TAKER, "ts": PAST, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rin"}}},
    INGEST: {"id": INGEST, "type": "swap-offer", "from_addr": MAKER, "ts": PAST, "body": {"v": 2, "release": "attested", "amount": 100, "want": {"asset": "SOL", "chain": "solana", "amount": 1.0, "to": "to"}, "expires_ts": EXP}},
    FTX_NF: {"id": FTX_NF, "type": "swap-fill", "final": 0, "from_addr": TAKER3, "ts": PAST, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rnf"}}},   # item 3: NON-final fill still names the taker
    FTX_M2: {"id": FTX_M2, "type": "swap-fill", "final": 1, "from_addr": TAKER4, "ts": PAST, "body": {"v": 2, "proof": {"chain": "solana", "ref": "rm2"}}},
}
def nbody(state, fills=None):
    d = {"offer_id": "x", "state": state, "maker": MAKER, "expires_ts": 1, "as_of": NOW, "checkpoint_height": 1, "stale_age_s": 0}
    if fills is not None: d["fill_txids"] = fills
    return d
NODE = {OPENV2: nbody("filled", [FTX_OP]), INGEST: nbody("filled", [FTX_IN]),
        NFFILL: nbody("filled", [FTX_NF]), MULTI: nbody("filled", [FTX_M1, FTX_M2])}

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
    def settlement_events(self, oids): return {}
    def fill_events(self, oids): return {o: FILL_EVENTS[o] for o in oids if o in FILL_EVENTS}
    def swaps_all(self): return [dict(OFFERS[o]) for o in (FILLROW, OPENV2, V1FILL)]

class FakeHost:
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_round8_on = staticmethod(V2.round8_on)
    swap_v2_version = staticmethod(V2.detect_version)
    swap_v2_detect_fallback = staticmethod(V2.detect_version_fallback)
    swap_v2_is_thin = staticmethod(V2.is_thin_offer_body)
    swap_v2_tx_body = staticmethod(V2.tx_body)
    swap_v2_settlement_kind = staticmethod(V2.settlement_kind)
    swap_v2_offer_row_from_tx = staticmethod(V2.offer_row_from_tx)
    swap_v2_node_settlement = staticmethod(V2.node_settlement)
    swap_v2_node_fill_count = staticmethod(V2.node_fill_count)
    swap_v2_fill_outcome = staticmethod(V2.fill_outcome)
    swap_v2_attest_pair = staticmethod(V2.attest_pair)
    swap_v2_parse_fill = staticmethod(V2.parse_fill)
    swap_v2_release_view = staticmethod(V2.release_view)
    def params(self): return dict(PARAMS)
    def escrow_refunds(self): return {REFU: {"ts": PAST, "notice_txid": "re"+"0"*62, "close_ts": PAST}}
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid): return EXPLORER.get(txid)
    def swap_explorer_tx_cached(self, txid): return False
    def swap_node_offer(self, oid): return NODE.get(oid)
    def swap_node_offer_cached(self, oid): return False
    def q1(self, *a): return {}
    def fetch_log(self, ep): return {}

class FakeState:
    def correct(self, rows): return rows

API.S = FakeStore(); API.H = FakeHost(); API.ST = FakeState()

def enrich(oids, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
    else: os.environ["POASCAN_SWAP_V2"] = "1"; os.environ.pop("POASCAN_SWAP_V2_ROUND8_FIXES", None)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(OFFERS[o]) for o in oids])}
    finally:
        for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"): os.environ.pop(k, None)

on = enrich([FILLROW, DROPROW, CANCELROW, OPENV2, V1FILL, OFFERED, NFFILL, MULTI, REFU], True)

# item 3: taker/fill_ts from the stored non-final fill event + takes 1/1
fr = on[FILLROW]
check("item3: taker linked from the non-final stored fill event", fr.get("taker") == TAKER)
check("item3: fill_ts linked from the stored event", fr.get("fill_ts") == PAST)
check("item3: fill_txid linked", fr.get("fill_txid") == FTX)
check("item3: takes derived 1/1 with takes_basis fill", fr.get("takes") == {"registered": 1, "released": 1, "lapsed_unsigned": 0, "other": 0, "pending": 0, "last_take_ts": PAST} and fr.get("takes_basis") == "fill")
# item 3: dropped event (absent from fill_events) -> taker stays null
check("item3: a dropped fill event does not link a taker", on[DROPROW].get("taker") is None)
# item 6: cancelled row with a fill event -> no taker
check("item6: cancelled row keeps taker null despite a fill event", on[CANCELROW].get("taker") is None and on[CANCELROW]["status"] == "cancelled")
# item 7: v1 filled -> no takes derivation
check("item7: v1 filled row gets no derived takes", on[V1FILL].get("takes_basis") is None)

# item 5: timeline offered (from created_ts) + filled with ts
tl = on[OFFERED].get("timeline") or []
check("item5: timeline has an offered entry from created_ts", any(e.get("event") == "offered" and e.get("ts") == PAST - 50 for e in tl))
check("item5: timeline filled entry carries a ts", any(e.get("event") == "filled" and e.get("ts") == PAST for e in tl))

# item 4: a stored open v2 row the node says filled settles to filled (detail + list)
check("item4: open v2 row settles to filled via the node read", on[OPENV2]["status"] == "filled" and on[OPENV2].get("taker") == TAKEROP)

# Round 8 reviewer fix 2: the explorer fill-tx fallback no longer needs final; a NON-final swap-fill still links taker/ts
check("fix2: non-final explorer fill tx links the taker (no final required)", on[NFFILL].get("taker") == TAKER3)
check("fix2: non-final explorer fill tx links fill_ts", on[NFFILL].get("fill_ts") == PAST)
check("fix2: a single known fill still derives takes 1/1", on[NFFILL].get("takes_basis") == "fill")

# Round 8 reviewer fix 3: a node naming SEVERAL fills settles the row but derives no 1/1 takes (and omits takes)
check("fix3: multi-fill node settles the row to filled", on[MULTI]["status"] == "filled")
check("fix3: multi-fill row derives no takes 1/1", on[MULTI].get("takes_basis") is None)
check("fix3: multi-fill row omits takes rather than send 0/0", "takes" not in on[MULTI])

# Round 8 reviewer fix 5: a node-filled v2 row with NO known fill (DROPROW) derives no 1/1 and OMITS takes (no 0/0)
check("fix5: node-filled no-txid row omits takes (no misleading 0/0)", "takes" not in on[DROPROW] and on[DROPROW].get("takes_basis") is None)

# Round 8 reviewer fix 4: a filled v2 row with a published escrow refund gets neither a taker link nor a takes 1/1,
# and its 0/0 takes is omitted (item 5)
check("fix4: refunded filled row links no taker", on[REFU].get("taker") is None)
check("fix4: refunded filled row derives no takes 1/1", on[REFU].get("takes_basis") is None)
check("fix4: refunded filled row omits takes", "takes" not in on[REFU])
check("fix4: refunded row still carries its escrow_refund", on[REFU].get("escrow_refund") is not None)

# ---------------- flag off (only POASCAN_SWAP_V2 on): byte-identical, every Round 8 branch skipped ----------------
off = enrich([FILLROW, CANCELROW, OPENV2, OFFERED, NFFILL], False)
check("flag off: filled row taker stays null (no event link)", off[FILLROW].get("taker") is None)
check("flag off: no derived takes / takes_basis", off[FILLROW].get("takes_basis") is None and off[FILLROW].get("takes") is None)
check("flag off: open v2 row stays open (no prio-3 settle)", off[OPENV2]["status"] == "open")
check("flag off: no offered timeline entry", not any(e.get("event") == "offered" for e in (off[OFFERED].get("timeline") or [])))
# reviewer follow-up: _settle_from_node's dropped-final is gated on r8; flag off requires final, so a NON-final
# node fill tx does NOT link the taker (byte-identical to main), while flag on (fix2 above) does.
check("flag off: a non-final node fill tx does not link the taker (final still required)", off[NFFILL].get("taker") is None)

# ---------------- item 4: list build merges a remembered ingested offer ----------------
def offer_json(oid, flag):
    if flag: os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
    else: os.environ["POASCAN_SWAP_V2"] = "1"; os.environ.pop("POASCAN_SWAP_V2_ROUND8_FIXES", None)
    try: return API.offer_json(oid)
    finally:
        for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"): os.environ.pop(k, None)

API._INGESTED.clear()
ing = offer_json(INGEST, True)
check("item4: ingested offer settles filled on the detail", ing and ing["offer"]["status"] == "filled")
check("item4: ingested offer remembered", INGEST in API._INGESTED)
# build the list (flag on) and confirm the ingested offer is merged in
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
try:
    lst, is_list = API._build("/api/swaps")
finally:
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"): os.environ.pop(k, None)
ids = {r.get("offer_id") for r in lst}
check("item4: the ingested offer is merged into /api/swaps", INGEST in ids and FILLROW in ids)
# flag off: no merge
os.environ["POASCAN_SWAP_V2"] = "1"
try:
    lst_off, _ = API._build("/api/swaps")
finally:
    os.environ.pop("POASCAN_SWAP_V2", None)
check("flag off: ingested offer NOT merged into the list", INGEST not in {r.get("offer_id") for r in lst_off})
API._INGESTED.clear()

# _merge_ingested unit: dedup against a row already in the list
API._ingested_remember({"offer_id": INGEST, "status": "filled"})
check("_merge_ingested: appends a remembered offer not in the list", any(r.get("offer_id") == INGEST for r in API._merge_ingested([])))
check("_merge_ingested: does not duplicate one already present", sum(1 for r in API._merge_ingested([{"offer_id": INGEST, "status": "open"}]) if r.get("offer_id") == INGEST) == 1)
API._INGESTED.clear()

# ---------------- Round 8 reviewer fix 6: no TTL expiry (kept until stored) + _version folds the remembered set ----
# a remembered offer whose timestamp is far in the past is STILL merged (no 300 s TTL drop); it is only forgotten once
# the stored list carries it (archived now).
API._INGESTED.clear()
API._ingested_remember({"offer_id": INGEST, "status": "filled"})
with API._INGESTED_LOCK:
    _ts, _off = API._INGESTED[INGEST]; API._INGESTED[INGEST] = (0, _off)   # pretend it was remembered at epoch 0
check("fix6: an old remembered offer is NOT dropped on a TTL (kept until stored)", any(r.get("offer_id") == INGEST for r in API._merge_ingested([])))
check("fix6: it is still remembered after the merge", INGEST in API._INGESTED)
# once the stored list carries it, it is forgotten
API._merge_ingested([{"offer_id": INGEST, "status": "filled"}])
check("fix6: a remembered offer is dropped once the stored list carries it", INGEST not in API._INGESTED)
API._INGESTED.clear()

# _version folds the remembered set (flag on) so a just-remembered offer moves the cache version
os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND8_FIXES"] = "1"
try:
    v_before = API._version()
    API._ingested_remember({"offer_id": INGEST, "status": "filled"})
    v_after = API._version()
finally:
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES"): os.environ.pop(k, None)
check("fix6: remembering an ingested offer moves _version (flag on)", v_before != v_after)
# flag off: the remembered set is NOT folded in, so _version is unchanged by it (byte-identical)
os.environ["POASCAN_SWAP_V2"] = "1"
try:
    v_off_empty = API._version()
    API._ingested_remember({"offer_id": "9" * 64, "status": "filled"})
    v_off_more = API._version()
finally:
    os.environ.pop("POASCAN_SWAP_V2", None)
check("fix6: flag off, _version ignores the remembered set", v_off_empty == v_off_more)
API._INGESTED.clear()

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 8 checks passed")
