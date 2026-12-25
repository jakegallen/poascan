"""WS33 (swap v2 Round 12) item 3 serving and item 1/2 at the HTTP layer of poascan/server.py, plus the HTTP-level 426.
Behind POASCAN_SWAP_V2_ROUND12_FIXES (gated under POASCAN_SWAP_V2), exercised with all prior rounds on (prod runs them).
No network; a temp database and stubbed send. Models tools/swap_v2_round11_serve_test.py.

Tests (spec jakegallen/poascan#323):
  1 (item 1): a detail last-good copy survives the _SWAP_LASTGOOD path eviction (it lives in the id-keyed store), so a
     busy /api/swaps/<id> still serves 200 X-Stale, not 503; a true cold miss (no copy) still declines.
  2 (item 2): the shed path (_swap_stale) and the cache fast path both DECLINE to serve a detail copy that says open for
     an offer the store now has filled (no stale-open detail), so it falls through to the 503.
  3 (item 3): /api/swaps?status=open served from last-good applies the detail overlay BEFORE filtering, so a filled
     offer is not listed as open; a copy older than CACHE_TTL after a detail moved an offer forward is not served.
  4 (item 1): a swap-offer /tx/<id> under a full heavy pool serves a last-good page (200, X-Stale), not a 503; a true
     cold miss (no copy) declines so the caller 503s.
  8/9 (HTTP 426): the join-with-anything CLI 426 and the poascan-sdk 426 both fire on the no-slot cache fast path
     (_swap_cache_serve) and the slot-shed stale path (_swap_stale), not only in the pure helpers.
 11 (flag off): every path is byte-identical to 639fd3e6 (the id-keyed store is unread, no overlay-before-filter, no 426).
Usage: python3 tools/swap_v2_round12_serve_test.py"""
import email.message, json, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r12s.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
          "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES", "POASCAN_SWAP_V2_ROUND12_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
from poascan import server as SRV   # noqa: E402
from poascan import swapflag as F   # noqa: E402
import importlib   # noqa: E402
APIM = importlib.import_module("poascan.swap.api")

def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

ALL = ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
       "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES", "POASCAN_SWAP_V2_ROUND12_FIXES")
def flags(round12):
    for k in ALL:
        if k == "POASCAN_SWAP_V2_ROUND12_FIXES" and not round12:
            os.environ.pop(k, None)
        else:
            os.environ[k] = "1"
def clear_flags():
    for k in ALL:
        os.environ.pop(k, None)

class TH(SRV.H):
    def __init__(self, path, headers=None, command="GET"):
        self.sent = []; self.path = path; self.command = command; self.headers = _hdrs(headers or {"User-Agent": "r12"})
    def send(self, code, body, ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

def cold_rc():
    with APIM._rc_lock:
        APIM._rc.clear()
def reset():
    cold_rc()
    SRV._SWAP_LASTGOOD.clear()
    with SRV._SWAP_DETAIL_LG_LOCK:
        SRV._SWAP_DETAIL_LG.clear()
    with SRV._SWAP_LIST_OVSIG_LOCK:
        SRV._SWAP_LIST_OVSIG.clear()
    with APIM._OVERLAY_LOCK:
        APIM._OVERLAY.clear()

OID = "a" * 64
DETV1 = "/api/v1/swaps/" + OID
DET = "/api/swaps/" + OID
DETAIL_BODY = json.dumps({"offer": {"offer_id": OID, "status": "open", "state_label": "Open",
                                    "poa": "1000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.01"}}, "events": []})

# ===================== test 1: the id-keyed detail store survives the _SWAP_LASTGOOD path eviction ==================
flags(True)
reset()
SRV._swap_lastgood_put(DET, DETAIL_BODY)   # mirrors into the id-keyed store under Round 12
check("1: _swap_lastgood_put mirrors a detail body into the id-keyed store", SRV._swap_detail_lg_hit(OID) is not None)
SRV._SWAP_LASTGOOD.clear()   # the path store is evicted (300 cap / churn), the id-keyed store is NOT
h = TH(DETV1)
ok = h._swap_cache_serve()
sent = h.sent[0] if h.sent else (None, None, {})
check("1: a busy detail with only the id-keyed copy serves 200 (no slot), not 503", ok is True and sent[0] == 200)
check("1: served X-Stale true, last-good, no-store", sent[2].get("X-Stale") == "true" and sent[2].get("X-POAScan-Copy") == "last-good")
check("1: served body is the surviving detail copy", sent[1] == DETAIL_BODY)
# a true cold miss (both stores empty) declines
reset()
h = TH(DETV1)
check("1: a true cold miss declines (falls through to the gated path, which 503s under a full pool)", h._swap_cache_serve() is False and not h.sent)

# ===================== test 2: no stale-open detail for a filled offer (shed + cache paths) =========================
reset()
_orig_offer = APIM.S.offer
APIM.S.offer = lambda oid: {"status": "filled", "offer_id": oid}   # the store now has it filled
SRV._swap_lastgood_put(DET, DETAIL_BODY)   # the copy still says open
h1 = TH(DETV1)
check("2: the cache fast path does NOT serve a detail copy that says open for a filled offer", h1._swap_cache_serve() is False and not h1.sent)
h2 = TH(DETV1)
check("2: the shed stale path does NOT serve the stale-open detail either", h2._swap_stale() is False and not h2.sent)
APIM.S.offer = _orig_offer

# ===================== test 3: ?status=open last-good applies the overlay BEFORE filtering =========================
reset()
A, B = "1" * 64, "2" * 64
LIST_BODY = json.dumps([{"offer_id": A, "status": "open"}, {"offer_id": B, "status": "open"}])
SRV._swap_lastgood_put("/api/swaps", LIST_BODY)   # stored while both open; captures the overlay signature
APIM._overlay_remember({"offer_id": B, "status": "filled", "fill_txid": "f" * 64, "state_label": "Filled"})   # a detail saw B filled
h = TH("/api/swaps?status=open")
ok = h._swap_stale()
sent = h.sent[0] if h.sent else (None, None, {})
served = json.loads(sent[1]) if ok and sent[1] else []
ids = [r.get("offer_id") for r in served]
check("3: status=open served from last-good lists the still-open offer A", ok is True and A in ids)
check("3: status=open served from last-good does NOT list the now-filled offer B", B not in ids)
# a copy older than CACHE_TTL, after a detail moved an offer forward, is not served
with SRV._SWAP_LASTGOOD_LOCK:
    body, _ts = SRV._SWAP_LASTGOOD["/api/swaps"]
    SRV._SWAP_LASTGOOD["/api/swaps"] = (body, time.time() - (SRV.SW.CACHE_TTL + 5))
h = TH("/api/swaps?status=open")
check("3: a >CACHE_TTL copy is not served once a detail moved an offer forward", h._swap_stale() is False and not h.sent)

# ===================== test 4: a swap-offer /tx/<id> under a full pool serves a last-good page ======================
reset()
SRV._swap_lastgood_put(DET, DETAIL_BODY)   # mirrors to the id-keyed store
h = TH("/tx/" + OID)
ok = h._tx_swap_lastgood()
sent = h.sent[0] if h.sent else (None, None, {})
check("4: /tx/<id> swap offer serves a last-good page (200), not a 503", ok is True and sent[0] == 200)
check("4: the /tx last-good page is X-Stale, last-good, and an HTML swap-offer card", sent[2].get("X-Stale") == "true"
      and sent[2].get("X-POAScan-Copy") == "last-good" and "Swap offer" in sent[1] and OID[:6] in sent[1])
# a cold miss declines so the caller 503s
reset()
h = TH("/tx/" + OID)
check("4: /tx/<id> with no stored copy declines (the caller then sends the Busy card)", h._tx_swap_lastgood() is False and not h.sent)

# ===================== round 2 item 1a: a THIN warm copy is REFRESHED, a RICH copy is kept =========================
reset()
WID = "3" * 64
SRV._swap_detail_warm_from_list(json.dumps([{"offer_id": WID, "status": "open", "poa": "100"}]))
with SRV._SWAP_DETAIL_LG_LOCK:
    _b0, _t0, thin0 = SRV._SWAP_DETAIL_LG[WID]
check("1a: a warm copy from the list is THIN", thin0 is True)
with SRV._SWAP_DETAIL_LG_LOCK:   # age it past the 600 s serve bound
    SRV._SWAP_DETAIL_LG[WID] = (_b0, _t0 - 700, True)
SRV._swap_detail_warm_from_list(json.dumps([{"offer_id": WID, "status": "open", "poa": "250"}]))
with SRV._SWAP_DETAIL_LG_LOCK:
    _b1, _t1, thin1 = SRV._SWAP_DETAIL_LG[WID]
check("1a: the aged THIN copy is REFRESHED (fresh timestamp), not skipped to age out", (time.time() - _t1) < 5 and thin1 is True)
check("1a: the refreshed THIN copy carries the fresh row", json.loads(_b1)["offer"]["poa"] == "250")
SRV._swap_detail_lg_put(WID, DETAIL_BODY)   # a RICH authoritative copy (thin False)
SRV._swap_detail_warm_from_list(json.dumps([{"offer_id": WID, "status": "open", "poa": "999"}]))
with SRV._SWAP_DETAIL_LG_LOCK:
    _b2, _t2, thin2 = SRV._SWAP_DETAIL_LG[WID]
check("1a: a RICH copy is NOT clobbered by a later warm-from-list", thin2 is False and _b2 == DETAIL_BODY)

# ===================== round 2 item 1b: post-boot warmup from LOCAL rows, no minepoa reads =========================
reset()
import poascan.swap.store as _STORE
_orig_all = _STORE.swaps_all
PB = "4" * 64
EXP = "5" * 64
_STORE.swaps_all = lambda: [{"offer_id": PB, "status": "open", "poa": "500"}, {"offer_id": EXP, "status": "expired"}]
n = SRV._warm_detail_lastgood_from_db()
check("1b: post-boot warmup populates the store from local rows only", n == 1 and SRV._swap_detail_lg_hit(PB) is not None)
check("1b: a non-eligible (expired) local row is not warmed", SRV._swap_detail_lg_hit(EXP) is None)
flags(False)
reset()
check("1b: flag off, post-boot warmup is a no-op (byte-identical boot, no phase, empty store)",
      SRV._warm_detail_lastgood_from_db() == 0 and not SRV._SWAP_DETAIL_LG)
flags(True)
_STORE.swaps_all = _orig_all

# ===================== round 2 item 3a: status=open drops an INDEXER-filled stored row (no detail overlay) =========
reset()
A2, B2 = "6" * 64, "7" * 64
SRV._swap_lastgood_put("/api/swaps", json.dumps([{"offer_id": A2, "status": "open"}, {"offer_id": B2, "status": "open"}]))
_orig_statuses = APIM.S.statuses
APIM.S.statuses = lambda ids: {B2: "filled", A2: "open"}   # the indexer stored row for B2 is filled, no detail overlay
h = TH("/api/swaps?status=open")
ok = h._swap_stale()
served = json.loads(h.sent[0][1]) if ok and h.sent else []
ids = [r.get("offer_id") for r in served]
check("3a: status=open drops an offer the INDEXER stored row has filled (no detail overlay)", ok is True and A2 in ids and B2 not in ids)
APIM.S.statuses = _orig_statuses

# ===================== tests 8/9: HTTP 426 on the no-slot cache and shed paths =====================================
reset()
F._state.update(body={"status": "live", "available": True, "swaps_live": True, "url": "https://poaswap.io",
                      "cli_latest": "1.4.0", "cli_min_supported": "1.0.0"}, ok_ts=time.time(), err=None)
SRV._swap_lastgood_put(DET, DETAIL_BODY)
# SDK 426 on the cache fast path
hs = TH(DETV1, {"User-Agent": "poascan-sdk/0.9.3"})
check("9: poascan-sdk/0.9.3 gets 426 on the cache fast path", hs._swap_cache_serve() is True and hs.sent and hs.sent[0][0] == 426)
# SDK 426 on the shed stale path
hs2 = TH(DETV1, {"User-Agent": "poascan-sdk/0.9.3"})
check("9: poascan-sdk/0.9.3 gets 426 on the shed stale path", hs2._swap_stale() is True and hs2.sent and hs2.sent[0][0] == 426)
# CLI 426 on the cache fast path
hc = TH(DETV1, {"User-Agent": "join-with-anything/0.9.0"})
check("8: join-with-anything/0.9.0 gets 426 on the cache fast path", hc._swap_cache_serve() is True and hc.sent and hc.sent[0][0] == 426)
check("8: the CLI 426 body is cli_upgrade_required, dash-free", hc.sent and json.loads(hc.sent[0][1]).get("code") == "cli_upgrade_required")
# CLI 426 on the shed stale path
hc2 = TH(DETV1, {"User-Agent": "join-with-anything/0.9.0"})
check("8: join-with-anything/0.9.0 gets 426 on the shed stale path", hc2._swap_stale() is True and hc2.sent and hc2.sent[0][0] == 426)
# a healthy CLI is served stale, never 426
SRV._swap_lastgood_put(DET, DETAIL_BODY)
hok = TH(DETV1, {"User-Agent": "join-with-anything/1.4.1"})
check("8: join-with-anything/1.4.1 is NOT 426 (served from last-good)", hok._swap_cache_serve() is True and hok.sent and hok.sent[0][0] == 200)

# ===================== test 11: flag off is byte-identical (no id-keyed store, no overlay-before-filter, no CLI 426) ==
flags(False)
reset()
SRV._swap_lastgood_put(DET, DETAIL_BODY)
check("off: _swap_lastgood_put does NOT mirror into the id-keyed store", SRV._swap_detail_lg_hit(OID) is None)
h = TH("/tx/" + OID)
check("off: /tx last-good is never served from the detail store (Round 12 off)", h._tx_swap_lastgood() is False and not h.sent)
hc = TH(DETV1, {"User-Agent": "join-with-anything/0.9.0"})
hc._swap_cache_serve()
check("off: join-with-anything is never 426 with the flag off", not any(s[0] == 426 for s in hc.sent))
reset(); clear_flags()
with F._lock:
    F._state.update(body=None, ok_ts=None)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
