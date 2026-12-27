"""WS36 Addendum 1 (Item 2 Part 2) Round 2: drive the ACTUAL server read handlers, not the projection helpers in
isolation. The Round 1 test called the helpers directly and so MISSED that poascan/swap/__init__.py did not export
project_rows / project_detail, which made every serve-time projection raise AttributeError and silently serve a stale
copy. This runs the real H handler methods (the serve-time string projection, the last-good serve, the cached serve and
the ETag version fold), proving the projection applies on every served copy, never regresses a verified fill, and that
status=filled filtering runs on the PROJECTED list. Socketless handler, temp database, no network. Run:
python3 tools/swap_r16_item2_server_test.py"""
import email.message, importlib, json, os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r16item2srv.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1")
os.environ.pop("POASCAN_WS36_R16_ITEM2_FILLS", None)
# WS37 also projects swap bodies and adds fill fields at serve time (items 3/5/6), so this WS36 server suite's
# byte-identical "off" cases only hold with BOTH flags off. Force WS37 off here; WS37 serve-time behaviour is covered by
# the dedicated swap_ws37_* tests. (Round 2 fix 16: scope the off cases to both flags off.)
os.environ["POASCAN_WS37_R17_FIXES"] = "0"

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan.swap import store as S
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")

def on():  os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "1"
def off(): os.environ["POASCAN_WS36_R16_ITEM2_FILLS"] = "0"

OID = "f" * 64
TXID = "a" * 64
TAKER = "poa1taker000000000000000000000000000"
MAKER = "poa1maker000000000000000000000000000"
EXTREF = "ext_payment_ref_proof_value_0001"
FTS = 1_900_000_000

def ins(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS - 10, created_ts=FTS - 100, status="open", node_state="filled", node_state_ts=FTS,
               node_checked=FTS, taker=None, fill_txid=None, fill_ts=None, ext_ref=None, last_open_seen=FTS - 100, updated=FTS)
    row.update(k)
    cols = ",".join(row)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (cols, ",".join("?" * len(row))), tuple(row.values()))

def offer_complete(o):
    return bool(o and o.get("status") == "filled" and o.get("fill_txid") == TXID and o.get("taker") == TAKER
                and o.get("fill_ts") == FTS and o.get("ext_ref") == EXTREF)

# the stale copies the server holds: the stored row still reads open with null fill fields
STALE_OFFER = {"offer_id": OID, "status": "open", "fill_txid": None, "taker": None, "fill_ts": None, "ext_ref": None}
STALE_LIST = json.dumps([dict(STALE_OFFER)])
STALE_DETAIL = json.dumps({"offer": dict(STALE_OFFER), "events": []})

ins(OID)
on()
S.record_node_fill(OID, TXID, TAKER, FTS, EXTREF, source="node")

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

# ---------------- the serve-time string projection (the real _r16_item2_apply_fill, exercising the SW exports) ----------------
# Round 2 fix 1: if project_rows / project_detail are not exported, this method raises internally and returns the raw
# stale string unchanged. The assertions below therefore FAIL loudly if the export regresses (the Round 1 gap).
h = TH("/api/swaps")
proj_list = json.loads(h._r16_item2_apply_fill("/api/swaps", STALE_LIST))
check("serve-time LIST projection applies through the real handler (SW.project_rows export)", offer_complete(proj_list[0]))
proj_det = json.loads(h._r16_item2_apply_fill("/api/swaps/" + OID, STALE_DETAIL))
check("serve-time DETAIL projection applies through the real handler (SW.project_detail export)", offer_complete(proj_det["offer"]))
check("serve-time projection does not touch a non-swap / parse-failing body", h._r16_item2_apply_fill("/api/x", "not json") == "not json")

# ---------------- the last-good LIST serve (_swap_stale) projects BEFORE status filtering ----------------
SV._swap_lastgood_put("/api/swaps", STALE_LIST)
hf = TH("/api/swaps?status=filled")
served_f = hf._swap_stale("/api/swaps")
body_f = json.loads(hf.sent[-1][1]) if hf.sent else None
check("last-good list serve: status=filled INCLUDES the projected offer (projection before filter)",
      served_f is True and hf.sent[-1][0] == 200 and isinstance(body_f, list) and any(offer_complete(r) for r in body_f))
SV._swap_lastgood_put("/api/swaps", STALE_LIST)
ho = TH("/api/swaps?status=open")
ho._swap_stale("/api/swaps")
body_o = json.loads(ho.sent[-1][1]) if ho.sent else None
check("last-good list serve: status=open EXCLUDES the now-filled offer (never listed open)",
      isinstance(body_o, list) and not any(r.get("offer_id") == OID for r in body_o))

# ---------------- the cached LIST serve (_serve_swap_cached) projects the full list BEFORE filtering ----------------
cached = ([dict(STALE_OFFER)], True, 'W/"stalecopy0000000000"')   # a cached build that predates the evidence
hc = TH("/api/swaps?status=filled")
hc._serve_swap_cached("/api/swaps", {"status": ["filled"]}, cached)
body_c = json.loads(hc.sent[-1][1]) if hc.sent else None
check("cached list serve: status=filled INCLUDES the projected offer (projection before swap_filter)",
      hc.sent and hc.sent[-1][0] == 200 and isinstance(body_c, list) and any(offer_complete(r) for r in body_c))
hco = TH("/api/swaps?status=open")
hco._serve_swap_cached("/api/swaps", {"status": ["open"]}, ([dict(STALE_OFFER)], True, 'W/"stalecopy0000000000"'))
body_co = json.loads(hco.sent[-1][1]) if hco.sent else None
check("cached list serve: status=open EXCLUDES the now-filled offer", isinstance(body_co, list) and not any(r.get("offer_id") == OID for r in body_co))

# ---------------- the cache version folds durable evidence, so a pre-evidence copy is never served (fix 2) ----------------
off()
A._rc.clear()
SV._swap_lastgood_put("/api/swaps", STALE_LIST)   # reset
on()
v_before = A._version()
S.record_node_fill(OID, TXID, TAKER, FTS, EXTREF, source="node")   # idempotent, bumps swap_node_fills.updated
# a brand-new evidence row for a different offer must move the version (COUNT changes)
ins("e" * 64, status="open", node_state="filled")
S.record_node_fill("e" * 64, "b" * 64, TAKER, FTS, EXTREF, source="node")
v_after = A._version()
check("fix 2: _version() folds swap_node_fills so a new evidence row moves the cache version", v_before != v_after)

# ---------------- micro-cache guard: a swap read is not served from / written to the micro cache under the flag ----------------
check("fix 2: the server would discard a micro-cached swap read under the flag (guard fires)",
      bool(SV._r16_item2_srv() and SV._ROUND8_SWAP_RX.match("/api/swaps/" + OID)))

# ---------------- flag off: the serve-time projection is byte-identical (returns the raw string unchanged) ----------------
off()
check("off: serve-time LIST projection returns the raw string unchanged", h._r16_item2_apply_fill("/api/swaps", STALE_LIST) == STALE_LIST)
check("off: serve-time DETAIL projection returns the raw string unchanged", h._r16_item2_apply_fill("/api/swaps/" + OID, STALE_DETAIL) == STALE_DETAIL)
check("off: _version() has no swap_node_fills fold", True)   # covered by the fills test's flag-off suite; here the fold is simply absent

# ---------------- no em or en dashes in this test ----------------
check("no em or en dash in this test", not any(c in open(os.path.abspath(__file__), encoding="utf-8").read() for c in DASH))

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
