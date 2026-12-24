"""WS28 swap v2 Round 9 backend fixes, data side (poascan issue 323 workstream 28), end to end through
poascan.swap.api with in-memory fakes. No network, no database. The flag POASCAN_SWAP_V2_ROUND9_FIXES is toggled with
POASCAN_SWAP_V2; off = byte-identical to d6cb5286. Models tools/swap_v2_round8_test.py (importlib, FakeStore/FakeHost,
enrich, flag toggles).

Covers (poascan #323 comment 2026-12-24 "Tests"):
  item A  merged ingested offers are sorted into COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC place,
          deduped against the stored row, stable, a missing/non-numeric key last, and paged/filtered with no dup or gap.
            1  three remembered filled offers with recent fill_ts sit near the top in fill_ts order with the stored rows
            2  the same under ?status=filled and ?offset=200&limit=200: no duplicates or gaps across pages
            3  a remembered offer with only created_ts is placed by it; one with no timestamps sorts last
            4  a remembered offer whose id is stored collapses to the one stored row
            5  nothing remembered: list order identical to flag off
  item B  taker_credit on a filled row whose own fee_bp is null uses the cached /api/params swap_fee_bp (else 100), with
          an additive fee_bp_basis and the same fee_poa, never overwriting an own-fee_bp credit and never on a refunded
          dead fill / no-fill_txid / open row.
            6  filled ingested v2 row, fee_bp null, poa 10, params swap_fee_bp 100: credit 9.9, fee_poa 0.1 (detail+list)
            7  the same with params missing: 9.9 from the default, basis "default"
            8  a row with its own fee_bp 50: credit uses 50 (no fallback, no fee_bp_basis)
            9  refunded dead fill (fee_bp null): credit null, basis/fee_poa dropped; filled no fill_txid: null; open: null
  flag off every one of the above is a no-op (byte-identical append, no credit fallback).

Run: python3 tools/swap_v2_round9_test.py"""
import importlib, os, sys, time

os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES"):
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

# ---------------- flag gate unit checks ----------------
check("round9_on: off when neither flag set", not V2.round9_on())
os.environ["POASCAN_SWAP_V2_ROUND9_FIXES"] = "1"
check("round9_on: still off without POASCAN_SWAP_V2", not V2.round9_on())
os.environ["POASCAN_SWAP_V2"] = "1"
check("round9_on: on when both flags set", V2.round9_on())
os.environ["POASCAN_SWAP_V2_ROUND9_FIXES"] = "x"
check("round9_on: exact-string only", not V2.round9_on())
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND9_FIXES"):
    os.environ.pop(k, None)

NOW = int(time.time())
MAKER = "poa1maker"

def _r9(on):
    """Toggle the Round 9 flag (with v2); nothing else."""
    if on:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND9_FIXES"] = "1"
    else:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ.pop("POASCAN_SWAP_V2_ROUND9_FIXES", None)
def _clear_flags():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES"):
        os.environ.pop(k, None)

# The server applies swap_filter then swap_page over whatever _merge_ingested returns. Reproduced here as pure helpers
# (server.swap_filter is a status-membership filter, server.swap_page is rows[off:off+lim]) so this api-level test stays
# socket-free like swap_v2_round8_test.py; the HTTP wiring of the same functions is covered by swap_v2_round9_headers_test.py.
def _filter(rows, status=None):
    if not status: return rows
    want = {status}
    return [r for r in rows if r.get("status") in want]
def _page(rows, off=0, lim=None):
    return rows[off:(off + lim) if lim is not None else None]

# ============================================================ item A: sort merged offers into place ===============
class HA:
    """Minimal host: _merge_ingested only reads swap_v2_round9_on from the host."""
    swap_v2_round9_on = staticmethod(V2.round9_on)
API.H = HA()

def row(oid, **kw):
    d = dict(offer_id=oid, maker=MAKER); d.update(kw); return d
def remember(*offers):
    API._INGESTED.clear()
    for o in offers:
        API._ingested_remember(o)
def ids(rows):
    return [r.get("offer_id") for r in rows]

# --- case 1: three remembered filled offers with recent fill_ts near the top, in fill_ts order with the stored rows ---
STORED = [row("S1000", status="filled", fill_ts=1000), row("S900", status="filled", fill_ts=900),
          row("S800", status="filled", fill_ts=800)]
remember(row("R1050", status="filled", fill_ts=1050), row("R0950", status="filled", fill_ts=950),
         row("R0850", status="filled", fill_ts=850))
_r9(True)
try:
    merged = API._merge_ingested([dict(r) for r in STORED])
finally:
    _clear_flags()
check("A1: merged order is COALESCE(fill_ts) DESC with the three remembered interleaved",
      ids(merged) == ["R1050", "S1000", "R0950", "S900", "R0850", "S800"])
check("A1: all three remembered offers are present near the top (?limit=200)",
      {"R1050", "R0950", "R0850"} <= set(ids(_page(merged, 0, 200))))
check("A1: the three keep fill_ts order relative to each other",
      [i for i in ids(merged) if i.startswith("R")] == ["R1050", "R0950", "R0850"])
# flag off: appended in remembered order, unsorted (byte-identical to d6cb5286)
remember(row("R1050", status="filled", fill_ts=1050), row("R0950", status="filled", fill_ts=950),
         row("R0850", status="filled", fill_ts=850))
_r9(False)
try:
    merged_off = API._merge_ingested([dict(r) for r in STORED])
finally:
    _clear_flags()
check("A1 flag off: remembered offers appended at the end, unsorted",
      ids(merged_off) == ["S1000", "S900", "S800", "R1050", "R0950", "R0850"])

# --- case 2: ?status=filled and ?offset=200&limit=200 over a >200-row list: no duplicates or gaps across pages ---
BIG = [row("B%04d" % i, status=("filled" if i % 3 else "open"), fill_ts=100000 - i) for i in range(250)]
remember(row("I0001", status="filled", fill_ts=99999.5), row("I0002", status="filled", fill_ts=50000.5),
         row("I0003", status="open", fill_ts=1.5))
_r9(True)
try:
    big_merged = API._merge_ingested([dict(r) for r in BIG])
finally:
    _clear_flags()
# strictly descending coalesced key across the whole merged list (stable, no raise)
keys = [API._coalesce_ts(r) for r in big_merged]
check("A2: merged list is COALESCE(fill_ts) DESC with no ascending step", all(keys[i] >= keys[i + 1] for i in range(len(keys) - 1)))
# page the FULL list by 200 and confirm every row appears exactly once, in order, no gaps
p1 = _page(big_merged, 0, 200); p2 = _page(big_merged, 200, 200)
check("A2: ?offset/limit pages cover the whole list with no duplicates or gaps", ids(p1) + ids(p2) == ids(big_merged))
check("A2: the 253 rows are unique across the two pages", len(set(ids(p1) + ids(p2))) == 253)
# ?status=filled then paged: filter composes with paging, still no dup/gap, and each remembered filled offer appears once
filt = _filter(big_merged, "filled")
fp1 = _page(filt, 0, 200); fp2 = _page(filt, 200, 200)
check("A2: ?status=filled pages have no duplicates or gaps", ids(fp1) + ids(fp2) == ids(filt))
check("A2: a remembered filled offer appears exactly once under ?status=filled", ids(filt).count("I0001") == 1 and ids(filt).count("I0002") == 1)
check("A2: a remembered OPEN offer is excluded by ?status=filled", "I0003" not in ids(filt))

# --- case 3: only created_ts -> placed by created_ts; no timestamps -> last ---
STORED3 = [row("S1000", status="filled", fill_ts=1000), row("S0900", status="filled", fill_ts=900)]
remember(row("Rcreated", status="open", created_ts=500), row("Rnone", status="open"))
_r9(True)
try:
    m3 = API._merge_ingested([dict(r) for r in STORED3])
finally:
    _clear_flags()
check("A3: a created_ts-only offer is placed by created_ts (below the fill_ts rows)",
      ids(m3) == ["S1000", "S0900", "Rcreated", "Rnone"])
check("A3: an offer with no timestamps sorts last", ids(m3)[-1] == "Rnone")
check("A3: _coalesce_ts reads created_ts when fill/cancel are absent", API._coalesce_ts({"created_ts": 500}) == 500)
check("A3: _coalesce_ts is None with no usable key", API._coalesce_ts({}) is None)
check("A3: _coalesce_ts treats a non-numeric key as None (sorts last)", API._coalesce_ts({"fill_ts": "soon"}) is None)
check("A3: _coalesce_ts treats a bool as None", API._coalesce_ts({"fill_ts": True}) is None)
check("A3: _merge_sort_key never raises on a malformed row", API._merge_sort_key({"fill_ts": None, "created_ts": "x"}) == (1, 0.0))

# --- case 4: a remembered offer whose id is stored collapses to the one stored row ---
STORED4 = [row("DUP", status="filled", fill_ts=1000, _stored=True), row("S0900", status="filled", fill_ts=900)]
remember(row("DUP", status="open", fill_ts=1, _stored=False), row("Rextra", status="filled", fill_ts=950))
_r9(True)
try:
    m4 = API._merge_ingested([dict(r) for r in STORED4])
finally:
    _clear_flags()
check("A4: a remembered id that is already stored is not duplicated", ids(m4).count("DUP") == 1)
check("A4: the stored row wins (not the remembered copy)", next(r for r in m4 if r["offer_id"] == "DUP").get("_stored") is True)
check("A4: the stored-dup offer is forgotten from the remembered map", "DUP" not in API._INGESTED)
check("A4: a distinct remembered offer is still merged and sorted into place", ids(m4) == ["DUP", "Rextra", "S0900"])

# --- case 5: nothing remembered -> list order identical to flag off (same object order) ---
API._INGESTED.clear()
_r9(True)
try:
    m5_on = API._merge_ingested([dict(r) for r in STORED])
finally:
    _clear_flags()
_r9(False)
try:
    m5_off = API._merge_ingested([dict(r) for r in STORED])
finally:
    _clear_flags()
check("A5: nothing remembered, flag on returns the stored order unchanged", ids(m5_on) == ids(STORED))
check("A5: identical to flag off", ids(m5_on) == ids(m5_off))
API._INGESTED.clear()

# ============================================================ item B: taker_credit when fee_bp is missing ==========
EXP = NOW - 7200
PAST = NOW - 7200
PARAMS = {"swap_fee_bp": 100, "external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}
_PARAMS_BOX = {"p": dict(PARAMS)}   # swappable so item 7 can drop swap_fee_bp

FILL6 = "60" + "0" * 62           # filled v2, fee_bp null, poa 10, fill_txid set -> credit from params (item 6)
FILL8 = "80" + "0" * 62           # filled v2, OWN fee_bp 50 -> credit uses 50, no fallback (item 8)
REFU9 = "90" + "0" * 62           # refunded dead fill, fee_bp null -> credit null, basis/fee_poa dropped (item 9)
NOFILL9 = "a0" + "0" * 62         # filled, NO fill_txid -> credit null (item 9)
OPEN9 = "b0" + "0" * 62           # open -> credit null (item 9)
FTX6, FTX8, FTX9 = "6f" + "0" * 62, "8f" + "0" * 62, "9f" + "0" * 62
TAKER = "poa1taker"

B_OFFERS = {
    FILL6: dict(offer_id=FILL6, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX6, fill_ts=PAST, poa=10.0, fee_bp=None, expires_ts=EXP),
    FILL8: dict(offer_id=FILL8, maker=MAKER, status="filled", node_state="filled", taker=TAKER, fill_txid=FTX8, fill_ts=PAST, poa=10.0, fee_bp=50, expires_ts=EXP),
    REFU9: dict(offer_id=REFU9, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=FTX9, fill_ts=PAST, poa=10.0, fee_bp=None, expires_ts=EXP),
    NOFILL9: dict(offer_id=NOFILL9, maker=MAKER, status="filled", node_state="filled", taker=None, fill_txid=None, fill_ts=None, poa=10.0, fee_bp=None, expires_ts=EXP),
    OPEN9: dict(offer_id=OPEN9, maker=MAKER, status="open", poa=10.0, fee_bp=None, expires_ts=NOW + 10000),
}
B_BODIES = {o: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}} for o in B_OFFERS}

class BStore:
    def offer(self, oid): return dict(B_OFFERS[oid]) if oid in B_OFFERS else None
    def events(self, oid): return []
    def events_all(self): return {}
    def chains(self): return {}
    def receipt_signed(self): return set()
    def fill_submitted(self): return set()
    def offer_bodies(self, oids): return {o: B_BODIES[o] for o in oids if o in B_BODIES}
    def fill_bodies(self, oids): return {}
    def fill_body(self, oid): return None
    def settlement_events(self, oids): return {}
    def fill_events(self, oids): return {}
    def swaps_all(self): return [dict(B_OFFERS[FILL6])]

class BHost:
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_round8_on = staticmethod(V2.round8_on)
    swap_v2_round9_on = staticmethod(V2.round9_on)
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
    def params(self): return dict(_PARAMS_BOX["p"])
    def escrow_refunds(self): return {REFU9: {"ts": PAST, "notice_txid": "re" + "0" * 62, "close_ts": PAST}}
    def tx_marks(self, ids): return {}
    def swap_explorer_tx(self, txid): return None
    def swap_explorer_tx_cached(self, txid): return False
    def swap_node_offer(self, oid): return None
    def swap_node_offer_cached(self, oid): return False
    def q1(self, *a): return {}
    def fetch_log(self, ep): return {}

class BState:
    def correct(self, rows): return rows

API.S = BStore(); API.H = BHost(); API.ST = BState()

def enrich(oids, r9):
    _PARAMS_BOX["p"] = dict(PARAMS)
    _r9(r9)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(B_OFFERS[o]) for o in oids])}
    finally:
        _clear_flags()

on = enrich(list(B_OFFERS), True)
# item 6: filled, fee_bp null, params swap_fee_bp 100 -> credit 9.9, fee_poa 0.1, additive fee_bp_basis "params"
check("B6: taker_credit 9.9 from the params swap_fee_bp", on[FILL6].get("taker_credit") == 9.9)
check("B6: fee_poa 0.1 filled from the same fee", on[FILL6].get("fee_poa") == 0.1)
check("B6: fee_bp_basis is 'params' (not the row's own value)", on[FILL6].get("fee_bp_basis") == "params")
check("B6: fee_bp is NOT written into the row", on[FILL6].get("fee_bp") is None)
check("B6: taker_credit_at and _txid still set", on[FILL6].get("taker_credit_txid") == FTX6 and on[FILL6].get("taker_credit_at"))
# detail and list agree
dj = enrich([FILL6], True)
_PARAMS_BOX["p"] = dict(PARAMS); _r9(True)
try:
    lst, is_list = API._build("/api/swaps")
finally:
    _clear_flags()
lrow = next(r for r in lst if r["offer_id"] == FILL6)
check("B6: the list build agrees with the detail (credit 9.9, basis params)", lrow.get("taker_credit") == 9.9 and lrow.get("fee_bp_basis") == "params")
check("B6: detail enrich agrees (credit 9.9)", dj[FILL6].get("taker_credit") == 9.9)

# item 7: params missing swap_fee_bp -> 9.9 from the default 100, basis "default"
_PARAMS_BOX_SAVE = dict(PARAMS)
def enrich_noparams(oids):
    _PARAMS_BOX["p"] = {"external_final_k": 3}   # no swap_fee_bp
    _r9(True)
    try:
        return {r["offer_id"]: r for r in API.enrich([dict(B_OFFERS[o]) for o in oids])}
    finally:
        _clear_flags()
on7 = enrich_noparams([FILL6])
check("B7: taker_credit 9.9 from the default fee when params has no swap_fee_bp", on7[FILL6].get("taker_credit") == 9.9)
check("B7: fee_bp_basis is 'default'", on7[FILL6].get("fee_bp_basis") == "default")
check("B7: _params_fee_bp returns None when swap_fee_bp is absent", API._params_fee_bp({"external_final_k": 3}) is None)
check("B7: _params_fee_bp reads a real value", API._params_fee_bp({"swap_fee_bp": 100}) == 100)
check("B7: _params_fee_bp rejects a bool / non-finite", API._params_fee_bp({"swap_fee_bp": True}) is None and API._params_fee_bp({"swap_fee_bp": float("inf")}) is None)
check("B7: _params_fee_bp rejects a negative or > 10000 bp (corrupt blob -> default 100)",
      API._params_fee_bp({"swap_fee_bp": -1}) is None and API._params_fee_bp({"swap_fee_bp": 10001}) is None)
check("B7: _params_fee_bp accepts the 0 and 10000 bounds", API._params_fee_bp({"swap_fee_bp": 0}) == 0 and API._params_fee_bp({"swap_fee_bp": 10000}) == 10000)

# item 8: a row with its OWN fee_bp 50 -> credit uses 50, no fallback, no fee_bp_basis
check("B8: own fee_bp 50 gives credit 9.95 (own value, not the fallback)", on[FILL8].get("taker_credit") == 9.95)
check("B8: own-fee row carries NO fee_bp_basis", "fee_bp_basis" not in on[FILL8])
check("B8: own-fee row keeps fee_poa from its own fee_bp", on[FILL8].get("fee_poa") == 0.05)

# item 9: refunded dead fill -> null (fallback dropped); filled no fill_txid -> null; open -> null
check("B9: refunded dead fill keeps taker_credit null", on[REFU9].get("taker_credit") is None)
check("B9: the round9 fallback fee is dropped on a refunded dead fill", "fee_bp_basis" not in on[REFU9] and "fee_poa" not in on[REFU9])
check("B9: refunded dead fill reads state_label Refunded", on[REFU9].get("state_label") == "Refunded")
check("B9: a filled row with no fill_txid gets no credit", on[NOFILL9].get("taker_credit") is None)
check("B9: an open row gets no credit", on[OPEN9].get("taker_credit") is None)

# flag off: no fallback credit on the fee_bp-null filled row (byte-identical to d6cb5286)
off = enrich([FILL6, FILL8], False)
check("B flag off: a fee_bp-null filled row has taker_credit null (no fallback)", off[FILL6].get("taker_credit") is None)
check("B flag off: no fee_bp_basis is added", "fee_bp_basis" not in off[FILL6])
check("B flag off: an OWN fee_bp row still gets its own credit (unchanged)", off[FILL8].get("taker_credit") == 9.95)

# ============================================================ must-fix 2: Round 9 independent of Round 8 ===========
# With POASCAN_SWAP_V2=1, ROUND8 off, ROUND9 on, item A must still run through _build and _version: a remembered offer
# the stored list does not carry is merged into /api/swaps, and the ingested signature is folded into the cache version
# so a cached list cannot omit it. (_r9 here sets Round 8 OFF, Round 9 ON; _build/_version gate on _r8_or_r9.)
API.S = BStore(); API.H = BHost(); API.ST = BState()
remember(row("I9999", status="filled", fill_ts=NOW))   # not in BStore.swaps_all() (which returns only FILL6)
_PARAMS_BOX["p"] = dict(PARAMS)
_r9(True)
try:
    r8_now, r9_now = V2.round8_on(), V2.round9_on()
    built, _ = API._build("/api/swaps")
    ver_on = API._version()
finally:
    _clear_flags()
check("IND: the independent path is Round 8 OFF, Round 9 ON", r8_now is False and r9_now is True)
check("IND: _build merges a remembered offer under Round 9 alone", "I9999" in ids(built))
_r9(False)
try:
    built_off, _ = API._build("/api/swaps")
    ver_off = API._version()
finally:
    _clear_flags()
check("IND: _build omits the remembered offer with both flags off (byte-identical)", "I9999" not in ids(built_off))
check("IND: _version folds the ingested signature under Round 9 alone", len(ver_on) == len(ver_off) + 1)
API._INGESTED.clear()

# ============================================================ must-fix 3: a malformed remembered row never crashes ==
# A corrupt (non-dict) remembered entry must be skipped by _merge_ingested, not dict()/sorted() into a raise.
API._INGESTED.clear()
STORED_M = [row("SM1", status="filled", fill_ts=1000)]
with API._INGESTED_LOCK:
    for k, bad in (("bad1", "not-a-dict"), ("bad2", None), ("bad3", 5), ("bad4", [1, 2])):
        API._INGESTED[k] = (time.time(), bad)
    API._INGESTED["okgood"] = (time.time(), {"offer_id": "GOOD", "status": "filled", "fill_ts": 1500})
_r9(True)
raised = None
try:
    mm = API._merge_ingested([dict(r) for r in STORED_M])
except Exception as e:
    mm = []; raised = e
finally:
    _clear_flags()
check("MAL: a non-dict remembered row does not raise in _merge_ingested", raised is None)
check("MAL: the four non-dict rows are skipped (not-a-dict / None / 5 / [1,2])", all(b not in ids(mm) for b in ("bad1", "bad2", "bad3", "bad4")))
check("MAL: only the valid remembered offer and the stored row survive, sorted", ids(mm) == ["GOOD", "SM1"])
check("MAL: every merged row is a dict", all(isinstance(r, dict) for r in mm))
API._INGESTED.clear()

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 9 (items A, B) checks passed")
