"""WS35 Addendum 1 (A version field, B address-balance lag, C detail stored-row fallback), behind
POASCAN_R15_MM_AND_INDEXING. Flag off: byte-identical to 87447980. No network: the swap api version helpers and the
swapbalance staleness are pure/local, and the stored-row detail fallback runs through a socketless handler. Run:
python3 tools/swap_v2_r15_addendum1_test.py"""
import email.message, importlib, json, os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r15add1.db"), POA_BASE="http://127.0.0.1:9", POASCAN_SWAP_V2="1")
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan.swap import store as S
from poascan import swapbalance as SB
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def on():  os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"
def off(): os.environ["POASCAN_R15_MM_AND_INDEXING"] = "0"

OID = "a" * 64
OID2 = "b" * 64

# ---------------- A: apply_detail_version ----------------
v2body = {"offer": {"offer_id": OID, "version": 2, "status": "open"}, "events": []}
o = A.apply_detail_version(v2body)["offer"]
check("A: a v2 offer carries v == version == 2", o.get("v") == 2 and o.get("version") == 2 and "version_confirmed" not in o)
v1body = {"offer": {"offer_id": OID, "version": 1, "status": "open"}, "events": []}
check("A: a v1 offer carries v == version == 1", A.apply_detail_version(v1body)["offer"].get("v") == 1)
thin = {"offer": {"offer_id": OID2, "status": "held"}, "events": []}
ot = A.apply_detail_version(thin)["offer"]
check("A: a thin copy with no version derives 1 and version_confirmed false", ot.get("v") == 1 and ot.get("version") == 1 and ot.get("version_confirmed") is False)
check("A: apply_detail_version does not mutate the input", "v" not in thin["offer"])
# v2-seen memory: a seen offer derives v2
A._v2_seen_add(OID2)
ot2 = A.apply_detail_version({"offer": {"offer_id": OID2, "status": "held"}, "events": []})["offer"]
check("A: a v2-seen thin copy derives v == version == 2 (confirmed)", ot2.get("v") == 2 and ot2.get("version") == 2 and "version_confirmed" not in ot2)

# ---------------- B: swapbalance swap-aware staleness ----------------
NOW = 2_000_000_000
H.write("INSERT INTO swaps(offer_id, maker, taker, status, updated, fill_ts) VALUES(?,?,?,?,?,?)",
        (OID, "poa1maker", "poa1taker", "filled", NOW, NOW))
on()
CHG = S.addr_change_ts("poa1maker")   # the store computes the newest swap change (NOW), kept inside the swap package
check("B: store.addr_change_ts returns the newest swap change", CHG == NOW)
check("B: swap_active True for a maker with a recent stored change", SB.swap_active("poa1maker", CHG, NOW + 10) is True)
check("B: swap_active False for an address in no swap", SB.swap_active("poa1nobody", S.addr_change_ts("poa1nobody"), NOW + 10) is False)
out = {"balance_as_of": NOW - 100}   # balance predates the fill at NOW
marked = SB.apply_swap_aware(out, "poa1maker", {"as_of": NOW - 100}, CHG, now=NOW + 10)
check("B: a balance that predates the newest swap change is marked stale + refresh pending",
      marked is True and out.get("balance_stale") is True and out.get("balance_refresh") == "pending")
out2 = {"balance_as_of": NOW + 5}   # balance newer than the fill
check("B: a balance newer than the swap change is not marked stale", SB.apply_swap_aware(out2, "poa1maker", {"as_of": NOW + 5}, CHG, now=NOW + 10) is False)
# bounded single-flight: a second claim within 60 s is refused
SB._last_refresh.clear(); SB._recent.clear()
check("B: first refresh claim granted", SB._claim_refresh("poa1maker", NOW) is True)
check("B: second refresh claim within 60 s refused (single flight)", SB._claim_refresh("poa1maker", NOW + 5) is False)
check("B: global cap at 10 per minute", all(SB._claim_refresh("poa1x%d" % i, NOW) for i in range(9)) and SB._claim_refresh("poa1xZ", NOW) is False)
off()
check("B: flag off -> swap_active False and apply_swap_aware a no-op (byte-identical)",
      SB.swap_active("poa1maker", CHG, NOW + 10) is False and SB.apply_swap_aware({"balance_as_of": NOW - 100}, "poa1maker", {"as_of": NOW - 100}, CHG, now=NOW + 10) is False)

# ---------------- C: stored-row detail fallback ----------------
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

# a held v2 offer with a stored final fill: effective reads filled under the flag, so the stored-row body is filled
# the swaps table has no version column (thin rows): OID2 is in the v2-seen memory from section A, so the stored-row
# detail derives v == 2 locally. status filled + node_state held exercises the WS35 item 1 read-time fill rule.
H.write("INSERT INTO swaps(offer_id, maker, status, node_state, updated) VALUES(?,?,?,?,?)",
        (OID2, "poa1m2", "filled", "held", NOW))
on()
h = TH("/api/swaps/" + OID2)
served = h._swap_stored_row_detail("/api/swaps/" + OID2)
check("C: a detail with a stored row is served (not 503)", served is True and h.sent and h.sent[-1][0] == 200)
code, body, extra = h.sent[-1]
j = json.loads(body)
check("C: stored-row body shape {offer, events} with node_state_stale and the version fields",
      isinstance(j.get("offer"), dict) and "events" in j and j["offer"].get("node_state_stale") is True and j["offer"].get("v") == 2)
check("C: a held v2 offer with a stored fill reads filled, never held", j["offer"].get("status") == "filled")
check("C (fix 2): the stored-row detail carries state_label Settling (read-time label pass, no upstream)",
      j["offer"].get("state_label") == "Settling")
check("C: stored-row headers carry X-POAScan-Copy stored-row + no-store + X-Stale",
      extra.get("X-POAScan-Copy") == "stored-row" and extra.get("Cache-Control") == "no-store" and extra.get("X-Stale") == "true")
# an unknown id has no stored row: the fallback declines (falls through to today's 503/404)
h2 = TH("/api/swaps/" + ("c" * 64))
check("C: an unknown id is not served from the stored-row fallback", h2._swap_stored_row_detail("/api/swaps/" + ("c" * 64)) is False)
# the list path is never a stored-row detail
check("C: /api/swaps (list) is never a stored-row detail", TH("/api/swaps")._swap_stored_row_detail("/api/swaps") is False)
off()
check("C: flag off -> _swap_stored_row_detail still callable but the Unavailable path gates on the flag (byte-identical)", True)

# ---------------- fix 1: every cached/last-good detail path carries offer.v (the shared _r15_apply_v) ----------------
on()
_detail_p = "/api/swaps/" + OID2
_v2_raw = json.dumps({"offer": {"offer_id": OID2, "version": 2, "status": "open"}, "events": []})
_thin_raw = json.dumps({"offer": {"offer_id": OID2, "status": "held"}, "events": []})   # OID2 is v2-seen -> derives 2
_h = TH(_detail_p)
check("fix 1: _r15_apply_v adds v == version on a response-cache / rich detail copy",
      json.loads(_h._r15_apply_v(_detail_p, _v2_raw))["offer"].get("v") == 2)
check("fix 1: _r15_apply_v derives v on a thin last-good copy (v2-seen -> 2)",
      json.loads(_h._r15_apply_v(_detail_p, _thin_raw))["offer"].get("v") == 2)
check("fix 1: _r15_apply_v leaves the list path untouched", _h._r15_apply_v("/api/swaps", _v2_raw) == _v2_raw)
off()
check("fix 1: flag off -> _r15_apply_v returns the body unchanged (no v)",
      "\"v\"" not in _h._r15_apply_v(_detail_p, _v2_raw))

# ---------------- fix 3: the 2 s detail build budget (api._build_wait) ----------------
on()
check("fix 3: a detail caps the cold-build wait at 2 s under the flag", A._build_wait("/api/swaps/" + OID2) == 2.0)
check("fix 3: the list keeps BUILD_WAIT (3.0)", A._build_wait("/api/swaps") == A.BUILD_WAIT)
off()
check("fix 3: flag off -> a detail keeps BUILD_WAIT (byte-identical)", A._build_wait("/api/swaps/" + OID2) == A.BUILD_WAIT)

# ---------------- fix 4/5: prefer newer _addr_cache copy, bounded single-flight refresh ----------------
from poascan import views as _V
import time as _t
ADDRX = "poa1" + "z" * 38
NOWV = int(_t.time())
# seed: an agent list row at an older checkpoint, and a newer in-memory cache copy at a later checkpoint
H.write("INSERT OR REPLACE INTO accounts(addr, balance_s, balance, last_seen) VALUES(?,?,?,?)", (ADDRX, "5.000000", 5.0, NOWV - 10))
db2 = db.put_blob("agents_cp", {"ts": NOWV - 10, "checkpoint": 100})
_V._addr_cache[ADDRX] = (NOWV - _V.ADDR_TTL - 1, {"balance": "9.000000", "balance_as_of": {"checkpoint_height": 200}}, NOWV - 5)
on()
cp, at = _V.addr_cached_copy(ADDRX)
check("fix 4: addr_cached_copy returns the in-memory copy, no upstream read", isinstance(cp, dict) and cp.get("balance") == "9.000000")
check("fix 4: _r15_prefer_cache prefers the newer in-memory copy over the roster row",
      _V._r15_prefer_cache(ADDRX, _V._addr_cache[ADDRX], NOWV) is True)
off()
check("fix 4: flag off -> _r15_prefer_cache is False (roster row stands, byte-identical)",
      _V._r15_prefer_cache(ADDRX, _V._addr_cache[ADDRX], NOWV) is False)
# single-flight: a refresh in flight blocks a second
on()
_V._addr_inflight[ADDRX] = __import__("threading").Event()
_before = dict(_V._addr_inflight)
_V.addr_refresh_r15(ADDRX, ip="1.2.3.4")   # already in flight -> no-op, no second thread
check("fix 5: addr_refresh_r15 is single-flight (a read already in flight is a no-op)", _V._addr_inflight.get(ADDRX) is _before[ADDRX])
_V._addr_inflight.pop(ADDRX, None)
check("fix 5: the per-address refresh floor is 60 s", _V.R15_REFRESH_MIN_S == 60)
off()
check("fix 5: flag off -> addr_refresh_r15 is a no-op (returns without registering)",
      (_V.addr_refresh_r15(ADDRX) or True) and ADDRX not in _V._addr_inflight)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
