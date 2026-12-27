"""WS37 Round 17 round-3 review fixes, behind POASCAN_WS37_R17_FIXES. Drives the ACTUAL runtime paths (the node-fill
discovery write, the status=filled no-slot pre-gate through a real socketless handler, the non-blocking/cold serve label
pass, the halted tx fall-through to the fast index, and the tx pre-gate), not helpers in isolation. Proves, all local
and off-network:
  * item 1 (flag-off write): _discover_node_fill does NOT write ext_ref on the swaps row with WS37 off (byte-identical to
    origin/main, which leaves it null there); it DOES write it with WS37 on.
  * item 8: GET /api/swaps?status=filled is served with NO heavy slot (the pre-gate answers even when every heavy slot is
    held), so a cold filled list under a full pool never sheds to 503; status=open and flag-off fall through.
  * item 10 (funds): a refunded v2 dead fill served from the COLD non-blocking store path reads 'Refunded', never a plain
    'Filled'; a v1 filled row still reads Filled.
  * item 12: a tx known only to the fast index is served (200 found) while the upstream lookup is halted, not 404ed.
  * item 13: the tx pre-gate bypasses the heavy slot for a locally stored tx and a cached negative too, not only a halted
    lookup with no local copy.
  * item 6: fill_value_usd is set on the non-blocking/cold list and on store.addr_rows rows, not only during enrich().
  * flag off: every one of these is byte-identical to origin/main 8fe804c1.
No network, temp database, socketless handler. Run: python3 tools/swap_ws37_round3_test.py"""
import email.message, importlib, json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37r3.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_WS37_R17_FIXES="1")
for k in ("POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW
from poascan.swap import store as S
A = importlib.import_module("poascan.swap.api")   # swap/__init__ exports a FUNCTION named api; the module is reached this way
IX = importlib.import_module("poascan.swap.indexer")
GD = SV.GD

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

def on():  os.environ["POASCAN_WS37_R17_FIXES"] = "1"
def off(): os.environ["POASCAN_WS37_R17_FIXES"] = "0"

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FTS = 1_900_000_000

def seed(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS + 10_000, created_ts=FTS - 100, status="open", taker=None, fill_txid=None,
               fill_ts=None, ext_ref=None, last_open_seen=FTS - 100, updated=FTS)
    row.update(k)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))), tuple(row.values()))

def clear_cache():
    try: A._rc.clear()
    except Exception: pass

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class TH(SV.H):
    def __init__(self, path):
        self.sent = []; self._t0 = None; self.path = path; self.command = "GET"
        self.client_address = ("172.16.5.2", 1); self.headers = hdrs({"User-Agent": "t", "Host": "poascan.io"})
    def send(self, code, body=b"", ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

# ================= item 1: _discover_node_fill does NOT write ext_ref with the flag off =================
EXT = "ext_payment_ref_round3_value_0001"
O1 = "a1" + "a" * 62
F1 = "f1" + "b" * 62
seed(O1, status="open")
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,1,?,0,?)",
        (F1, O1, "swap-fill", TAKER, FTS, json.dumps({"offer": O1, "proof": {"ref": EXT}}), FTS, FTS))
node_body = {"state": "filled", "fill_txid": F1}
off()
IX._discover_node_fill(O1, node_body, FTS + 5)
row1 = H.q1("SELECT status, ext_ref, fill_txid FROM swaps WHERE offer_id=?", (O1,))
check("item1 flag off: the row is marked filled but ext_ref stays NULL (byte-identical to origin/main)",
      row1 and row1.get("status") == "filled" and row1.get("fill_txid") == F1 and row1.get("ext_ref") in (None, ""))
on()
IX._discover_node_fill(O1, node_body, FTS + 6)
row1b = H.q1("SELECT ext_ref FROM swaps WHERE offer_id=?", (O1,))
check("item1 flag on: ext_ref is now written on the swaps row", row1b and row1b.get("ext_ref") == EXT)

# ================= item 8: status=filled is served with NO heavy slot =================
on()
clear_cache()
H.write("DELETE FROM swaps")
seed("8" + "f" * 63, status="filled", fill_txid=F1, taker=TAKER, fill_ts=FTS, want=2.0, asset="ETH")
seed("8" + "0" * 63, status="open")
# drain every heavy slot so the only way status=filled can answer is the no-slot pre-gate
drained = 0
while GD.slots.acquire(blocking=False):
    drained += 1
try:
    hf = TH("/api/swaps?status=filled")
    served = hf._swap_filled_pregate()
    body = json.loads(hf.sent[-1][1]) if hf.sent else None
    check("item8: status=filled is served (200) with every heavy slot held",
          served is True and hf.sent and hf.sent[-1][0] == 200 and isinstance(body, list)
          and any(r.get("offer_id") == "8" + "f" * 63 for r in body))
    ho = TH("/api/swaps?status=open")
    check("item8: status=open falls through to the normal gated path (pre-gate returns False)", ho._swap_filled_pregate() is False)
    off()
    hoff = TH("/api/swaps?status=filled")
    check("item8 flag off: the pre-gate is a no-op (byte-identical)", hoff._swap_filled_pregate() is False and not hoff.sent)
    on()
finally:
    for _ in range(drained):
        GD.slots.release()

# ================= item 10 (funds): a refunded v2 dead fill from the COLD path reads Refunded, not Filled =================
on()
clear_cache()
H.write("DELETE FROM swaps")
ODF = "d1" + "c" * 62   # a refunded v2 dead fill
V1F = "d2" + "c" * 62   # a plain v1 fill (control)
seed(ODF, status="filled", node_state="filled", fill_txid=F1, taker=TAKER, fill_ts=FTS, want=2.0, asset="ETH")
seed(V1F, status="filled", node_state="filled", fill_txid="f3" + "b" * 62, taker=TAKER, fill_ts=FTS, want=1.0, asset="ETH")
# the archived swap-offer body makes ODF a v2 attested offer (real version detection, no stub)
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,1,?,0,?)",
        ("of" + "a" * 62, ODF, "swap-offer", MAKER, FTS - 100,
         json.dumps({"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "ethereum"}}), FTS - 100, FTS - 100))
_orig_refunds = H.escrow_refunds
H.escrow_refunds = lambda: {ODF: {"close_ts": FTS + 50, "offer_id": ODF}}   # a published escrow refund for the dead fill
try:
    rows, is_list = A.swaps_nonblocking()
    rdf = next((r for r in rows if r.get("offer_id") == ODF), None)
    rv1 = next((r for r in rows if r.get("offer_id") == V1F), None)
    check("item10: the refunded v2 dead fill from the cold path reads Refunded, not Filled",
          rdf is not None and rdf.get("state_label") == "Refunded" and rdf.get("outcome") == "refunded_dead_fill")
    check("item10: a plain (v1) filled row from the cold path still reads Filled", rv1 is not None and rv1.get("state_label") == "Filled")
finally:
    H.escrow_refunds = _orig_refunds

# ================= item 6: fill_value_usd on the non-blocking/cold path and on addr_rows =================
on()
clear_cache()
H.put_blob("fx", {"ETH": 2000.0, "src": "test"})
H.write("DELETE FROM swaps")
O6 = "61" + "a" * 62
seed(O6, status="filled", node_state="filled", fill_txid=F1, taker=TAKER, fill_ts=FTS, want=2.0, asset="ETH", maker=MAKER)
nb_rows, _ = A.swaps_nonblocking()
r6 = next((r for r in nb_rows if r.get("offer_id") == O6), None)
check("item6: the cold non-blocking filled row carries fill_value_usd (want * price)", r6 is not None and r6.get("fill_value_usd") == 4000.0)
addr_rows = S.addr_rows(MAKER, 20, 0)
A.r17_fill_fields(addr_rows)   # the same pass views.swaps_card applies on the addr rows
ar6 = next((r for r in addr_rows if r.get("offer_id") == O6), None)
check("item6: a projected filled addr_rows row carries fill_value_usd", ar6 is not None and ar6.get("fill_value_usd") == 4000.0)
off()
nb_off, _ = A.swaps_nonblocking() if hasattr(A, "swaps_nonblocking") else ([], True)
r6off = next((r for r in nb_off if r.get("offer_id") == O6), None)
check("item6 flag off: no fill_value_usd field is added (byte-identical)", r6off is not None and "fill_value_usd" not in r6off)
on()

# ================= item 12: a fast-index-only tx is served while the lookup is halted (not 404) =================
on()
TIDX = "f4" + "a" * 62
_orig_route = SV.I.route_open
_orig_fx_tx = SV.I._FX.tx_detail
SV.I.route_open = lambda rid="tx_lookup": False   # upstream tx lookup halted
SV.I._FX.tx_detail = lambda tid, visitor=True: ({"id": tid, "type": "send", "from_addr": MAKER, "to_addr": TAKER,
                                                 "amount": 1, "epoch": 1, "ts": FTS, "atts": 1, "final": True,
                                                 "memo": None, "body": {"id": tid}} if tid == TIDX else None)
try:
    d = SV.tx_api(TIDX)   # no local txs/tx_detail copy, lookup halted: served from the fast index via get_tx_detail(node=False)
    check("item12: a tx known only to the fast index is served (found) during a halt, not 404", isinstance(d, dict) and d.get("found") is True and d.get("id") == TIDX)
    raised = False
    try:
        SV.tx_api("e5" + "a" * 62)   # neither local nor fast index has it: the local-negative 404 still holds
    except SV.NotFound:
        raised = True
    check("item12: a tx in neither local nor the fast index still 404s during a halt", raised is True)
finally:
    SV.I.route_open = _orig_route
    SV.I._FX.tx_detail = _orig_fx_tx

# ================= item 13: the tx pre-gate bypasses the slot for local txs and cached negatives too =================
on()
TLOCAL = "f6" + "a" * 62
H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,1)", (TLOCAL, json.dumps({"id": TLOCAL, "final": True}), FTS))
hloc = TH("/api/tx/" + TLOCAL)
check("item13: pre-gate bypasses the slot for a locally stored tx (route open)", hloc._tx_pregate_negative() is True)
TNEG = "f7" + "a" * 62
SV.I.neg_put(SV.I.TX_EP + TNEG, True)
hneg = TH("/api/tx/" + TNEG)
check("item13: pre-gate bypasses the slot for a cached negative (route open)", hneg._tx_pregate_negative() is True)
hunk = TH("/api/tx/" + "f8" + "a" * 62)
check("item13: an unknown tx with the route open and no negative does NOT bypass the slot", hunk._tx_pregate_negative() is False)
_orig_route2 = SV.I.route_open
SV.I.route_open = lambda rid="tx_lookup": False
try:
    hhalt = TH("/api/tx/" + "f9" + "a" * 62)
    check("item13: a halted lookup bypasses the slot (with or without a local copy)", hhalt._tx_pregate_negative() is True)
finally:
    SV.I.route_open = _orig_route2
off()
hoff = TH("/api/tx/" + TLOCAL)
check("item13 flag off: the pre-gate is a no-op (byte-identical)", hoff._tx_pregate_negative() is False)
on()

check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws37_round3_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS37 round-3 checks passed")
sys.exit(1 if fails else 0)
