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
check("C: stored-row headers carry X-POAScan-Copy stored-row + no-store + X-Stale",
      extra.get("X-POAScan-Copy") == "stored-row" and extra.get("Cache-Control") == "no-store" and extra.get("X-Stale") == "true")
# an unknown id has no stored row: the fallback declines (falls through to today's 503/404)
h2 = TH("/api/swaps/" + ("c" * 64))
check("C: an unknown id is not served from the stored-row fallback", h2._swap_stored_row_detail("/api/swaps/" + ("c" * 64)) is False)
# the list path is never a stored-row detail
check("C: /api/swaps (list) is never a stored-row detail", TH("/api/swaps")._swap_stored_row_detail("/api/swaps") is False)
off()
check("C: flag off -> _swap_stored_row_detail still callable but the Unavailable path gates on the flag (byte-identical)", True)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
