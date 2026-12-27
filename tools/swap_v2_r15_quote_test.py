"""WS35 item 3 (combined market-maker quote endpoint and read bucket), behind POASCAN_R15_MM_AND_INDEXING. GET
/api/v1/swaps/quote (and /api/swaps/quote) is read only and local: the pinned status copy, the cached swap list and
local balance rows. One call gives status, market, open_offers, optionally maker_offers and address_balance, so a market
maker drops from six reads to two. Its own per-client bucket (2 rps, burst 60) keeps a 1 to 2 s poll off 429. Flag off:
the route is an unknown endpoint, byte-identical to 87447980. No network: SW.api and hoststatus.serve are stubbed, and
the real do_GET runs through a socketless handler (same pattern as tools/cforigin_test.py). Run: python3 tools/swap_v2_r15_quote_test.py"""
import email.message, json, os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r15quote.db"), POA_BASE="http://127.0.0.1:9", POASCAN_SWAP_V2="1")
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)
# This suite stubs SW.api to drive the R15 quote. Under WS37 the quote reads SW.swaps_nonblocking (item 2) instead, which
# is not stubbable here; force WS37 off so the R15 quote behaviour is tested in isolation whether or not the outer runner
# sets WS37=1. The WS37 non-blocking quote path is covered by the dedicated swap_ws37_* tests.
os.environ["POASCAN_WS37_R17_FIXES"] = "0"

from poascan import db
db.init()
import poascan.server as SV
from poascan.swap import hoststatus as SS

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

MK = "poa1" + "m" * 38
OTHER = "poa1" + "n" * 38
ADDR = "poa1" + "q" * 38
STATUS = {"available": True, "state": "available", "market": {"last_trade": {"per_1m_poa": 0.5, "asset": "SOL"}},
          "sdk_latest": "0.10.3", "v2_write_ok": True, "v2_take_ok": True}
ROWS = [
    {"offer_id": "o1", "status": "open", "asset": "SOL", "chain": "solana", "poa": 1000.0, "want": 0.002, "maker": MK, "created_ts": 100},
    {"offer_id": "o2", "status": "open", "asset": "SOL", "chain": "solana", "poa": 1000.0, "want": 0.001, "maker": OTHER, "created_ts": 200},
    {"offer_id": "o3", "status": "open", "asset": "ETH", "chain": "base", "poa": 1000.0, "want": 0.003, "maker": MK, "created_ts": 300},
    {"offer_id": "o4", "status": "filled", "asset": "SOL", "chain": "solana", "poa": 1000.0, "want": 0.0015, "maker": MK, "created_ts": 400},
]
SS.serve = lambda now=None: dict(STATUS)
def _stub_api(path, qs):
    if path == "/api/swaps":
        return [dict(r) for r in ROWS], True
    raise KeyError(path)   # every other swap route is unknown here (so flag-off /quote is a real unknown endpoint)
SV.SW.api = _stub_api

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

class TH(SV.H):
    def __init__(self, path):
        self.sent = []; self._t0 = None
        self.path = path; self.command = "GET"
        self.client_address = ("172.16.5.2", 12345)
        self.headers = hdrs({"User-Agent": "mm/1.0", "Host": "poascan.io"})
    def send(self, code, body=b"", ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

def drive(path):
    h = TH(path); h.do_GET(); c, b, e = h.sent[-1]
    try: j = json.loads(b) if b else None
    except Exception: j = None
    return c, j, e

def reset_bucket():
    SV.SWAP_QUOTE_LIMIT.allow.__self__ if hasattr(SV.SWAP_QUOTE_LIMIT.allow, "__self__") else None
    # rebuild a fresh limiter so each case starts with a full burst
    SV.SWAP_QUOTE_LIMIT = SV.AG.Limiter(2, 60)

# ---------------- flag OFF: the route is an unknown endpoint ----------------
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "0"
c, j, e = drive("/api/swaps/quote")
check("off: /api/swaps/quote is not a 200 (unknown endpoint)", c != 200)

# ---------------- flag ON ----------------
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"
reset_bucket()
c, j, e = drive("/api/swaps/quote")
check("on: no params -> 200", c == 200 and isinstance(j, dict))
check("on: body has as_of, status, market, open_offers", all(k in j for k in ("as_of", "status", "market", "open_offers")))
check("on: market equals the status body's market", j["market"] == STATUS["market"])
check("on: market.last_trade matches /api/v1/swaps/status", j["market"]["last_trade"] == {"per_1m_poa": 0.5, "asset": "SOL"})
check("on: open_offers are open only (no filled o4)", all(r["status"] == "open" for r in j["open_offers"]))
check("on: open_offers are best price first (cheapest native per POA)", [r["offer_id"] for r in j["open_offers"]][0] == "o2")
check("on: no maker_offers / address_balance without those params", "maker_offers" not in j and "address_balance" not in j)
check("on: headers carry the Round 8 swap cache policy", e.get("Cache-Control") == SV.ROUND8_SWAP_CC)

reset_bucket()
c, j, e = drive("/api/swaps/quote?asset=SOL&limit=1")
check("on: asset=SOL filters out the ETH offer", all((r["asset"] or "").upper() == "SOL" for r in j["open_offers"]))
check("on: limit=1 caps open_offers", len(j["open_offers"]) == 1)

reset_bucket()
c, j, e = drive("/api/swaps/quote?maker=" + MK)
check("on: maker returns that maker's offers, all statuses, newest first",
      "maker_offers" in j and all(r["maker"] == MK for r in j["maker_offers"]) and j["maker_offers"][0]["offer_id"] == "o4")

reset_bucket()
c, j, e = drive("/api/swaps/quote?addr=" + ADDR)
check("on: addr adds address_balance", "address_balance" in j and j["address_balance"]["address"] == ADDR)
check("on: a quote with addr sends no-store + CDN no-store", e.get("Cache-Control") == "no-store" and e.get("CDN-Cache-Control") == "no-store")

# ---------------- 400s ----------------
reset_bucket()
check("on: unknown param -> 400", drive("/api/swaps/quote?bogus=1")[0] == 400)
check("on: bad addr -> 400", drive("/api/swaps/quote?addr=nope")[0] == 400)
check("on: bad maker -> 400", drive("/api/swaps/quote?maker=nope")[0] == 400)
check("on: limit 0 -> 400", drive("/api/swaps/quote?limit=0")[0] == 400)
check("on: limit 51 -> 400", drive("/api/swaps/quote?limit=51")[0] == 400)
check("on: unsupported asset -> 400", drive("/api/swaps/quote?asset=DOGE")[0] == 400)
_, _, e400 = drive("/api/swaps/quote?bogus=1")
check("on: a 400 is no-store", e400.get("Cache-Control") == "no-store")

# ---------------- bucket: burst 60 ok, then 429 with Retry-After ----------------
reset_bucket()
codes = [drive("/api/swaps/quote")[0] for _ in range(60)]
check("on: a burst of 60 reads all pass (no 429)", all(c == 200 for c in codes))
c61, _, e61 = drive("/api/swaps/quote")
check("on: the 61st read past the burst is 429 with Retry-After and no-store",
      c61 == 429 and e61.get("Retry-After") and e61.get("Cache-Control") == "no-store")

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
