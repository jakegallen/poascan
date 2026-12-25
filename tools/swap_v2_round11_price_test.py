"""WS31 (swap v2 Round 11 fixes) item 1: the min-fill price and cap filter (poascan/swap/market.py, reuse
poascan/swap/reference.py), behind POASCAN_SWAP_V2_ROUND11_FIXES (with POASCAN_SWAP_V2). No network: a temp database and
monkeypatched host hooks stand in, so the test is pure and keyless.

Tests (spec jakegallen/poascan#323):
  1. Flag on: price() over the Round 11 small test fills (10 to 143 POA) plus the one 200,000 POA fill 13f2b1814d gives
     about 0.3 USD per 1M POA, and market_cap_usd is the guarded price times circulating. min_fill_poa (1000.0) and
     small_excluded_fills are present and additive; test_excluded is True.
  2. Flag on: no fill at or above 1000 POA in the window gives shown False and a null cap.
Usage: python3 tools/swap_v2_round11_price_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_SWAP_V2"] = "1"
os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402
db.init()
from poascan import analytics as A   # noqa: E402
from poascan.swap import market as M, reference as R   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
HEX = lambda c: (c * 64)[:64]

# Host hooks swap_market reads: a fixed supply, no final-fill filter, no names, no open count.
M.H.circulating = lambda: 1_000_000.0
M.H.supply = lambda: 2_000_000.0
M.H.final_fill_ids = lambda: set()
M.H.names = lambda: {}
M.H.circulating_basis = lambda: None
M.S.open_count = lambda: 0
M.S.fx_ts = lambda: None
M.S.fx = lambda: {"src": "CoinGecko"}
M.H.fetch_log = lambda ep: {"last_ok": NOW, "last_err": None, "fails": 0}
# USDC fills so _ref(r) is 1.0 and the fill's USD value is simply `want`.
def _rows(rows):
    M.S.swaps_all = lambda: [dict(r) for r in rows]
    A._cache.clear()   # price() is TTL-cached; clear so each fixture recomputes

# ---- test 1: small Round 11 test trades (under the 1000 POA floor) plus one 200,000 POA fill ----
# big fill 13f2b1814d: 200,000 POA for 0.06 USDC -> 0.06 / 200000 * 1e6 = 0.3 USD per 1M POA.
BIG = dict(status="filled", offer_id="big", fill_ts=NOW - 100, poa=200000.0, want=0.06, asset="USDC",
           fill_usd=None, fill_txid=HEX("a"), node_state="filled")
# small test trades at ~6000 USD per 1M POA (want = poa * 6e-3), 10 to 140 POA, all under the floor.
SMALL = [dict(status="filled", offer_id=f"s{i}", fill_ts=NOW - 50 - i, poa=float(10 + i * 13),
              want=(10 + i * 13) * 6e-3, asset="USDC", fill_usd=None, fill_txid=HEX(chr(98 + i)), node_state="filled")
         for i in range(5)]
_rows([BIG] + SMALL)

p = M.price()
check("price shown is True (the 200k fill passes the floor)", p["shown"] is True)
check("price is about 0.3 USD per 1M POA (small test trades excluded)", abs(float(p["usd_per_1m_poa"]) - 0.3) < 0.05)
check("min_fill_poa is 1000.0", p["min_fill_poa"] == 1000.0)
check("small_excluded_fills counts the 5 sub-1000-POA fills", p["small_excluded_fills"] == 5)
check("test_excluded_fills is 0 (POAScan does not mark its own test fills)", p["test_excluded_fills"] == 0)
check("test_excluded is True (the exclusion policy is on)", p["test_excluded"] is True)
check("fills_7d counts only the floor-passing fill", p["fills_7d"] == 1)

A._cache.clear()
m = M.swap_market()
gp = p["usd_per_poa"]
check("market_cap_usd is the guarded price times circulating", m["market_cap_usd"] == round(gp * 1_000_000.0, 2))
check("fdv_usd is the guarded price times mined supply", m["fdv_usd"] == round(gp * 2_000_000.0, 2))
check("last_fill_ts follows the 200k fill, not a small test trade", m["last_fill_ts"] == NOW - 100)
check("market.price carries the additive min_fill_poa field", m["price"]["min_fill_poa"] == 1000.0)
# the naive (no floor) number explodes to the small test trades' ~6000 per 1M, so the cap would be ~1e9 x bigger.
check("the floor actually changed the price (not the naive ~6000 per 1M)", float(p["usd_per_1m_poa"]) < 100)

# ---- test 2: no fill at or above 1000 POA in the window: shown False, null cap ----
_rows(SMALL)
p2 = M.price()
check("no floor-passing fill: shown False", p2["shown"] is False)
check("no floor-passing fill: usd_per_poa null", p2["usd_per_poa"] is None)
check("no floor-passing fill: usd_per_1m_poa null", p2["usd_per_1m_poa"] is None)
check("no floor-passing fill: small_excluded_fills counts the smalls", p2["small_excluded_fills"] == 5)
A._cache.clear()
m2 = M.swap_market()
check("no floor-passing fill: market_cap_usd null", m2["market_cap_usd"] is None)
check("no floor-passing fill: fdv_usd null", m2["fdv_usd"] is None)
check("no floor-passing fill: no ask fallback (last_fill_ts null)", m2["last_fill_ts"] is None)

# ---- test 11 (price part): flag off is byte-identical (naive all-fills price, no additive fields) ----
os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)
_rows([BIG] + SMALL)
poff = M.price()
check("11: flag off, price() carries no min_fill_poa field", "min_fill_poa" not in poff)
check("11: flag off, price() carries no small_excluded_fills/test_excluded fields",
      "small_excluded_fills" not in poff and "test_excluded" not in poff and "test_excluded_fills" not in poff)
check("11: flag off, the small test trades drive the naive price (not the 1000-POA floor)", float(poff["usd_per_1m_poa"]) > 1000)
os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"

# ---- edge: a fill of exactly 1000 POA counts ----
_rows([dict(status="filled", offer_id="e", fill_ts=NOW - 10, poa=1000.0, want=0.0003, asset="USDC",
            fill_usd=None, fill_txid=HEX("f"), node_state="filled")])
pe = M.price()
check("a fill of exactly 1000 POA counts (shown True)", pe["shown"] is True and pe["small_excluded_fills"] == 0)

# ---- nice-to-have B: price.last_fill_ts and market.last_fill_ts agree even when the newest floor fill is older than 7 days ----
# The only floor-passing fill is 10 days old (outside the 7 day price window). The window still governs the shown price
# (shown False), but the last-fill ts must follow that fill in BOTH price() and swap_market(): before this fix price
# windowed its last_fill_ts and returned None while market kept the old ts, so the two disagreed.
OLD = NOW - 10 * 86400
_rows([dict(status="filled", offer_id="old", fill_ts=OLD, poa=200000.0, want=0.06, asset="USDC",
            fill_usd=None, fill_txid=HEX("9"), node_state="filled")] + SMALL)
pb = M.price()
A._cache.clear()
mb = M.swap_market()
check("B: shown is False (no floor fill inside the 7 day window)", pb["shown"] is False)
check("B: price.last_fill_ts still points at the old floor fill (not windowed to None)", pb["last_fill_ts"] == OLD)
check("B: market.last_fill_ts points at the same old floor fill", mb["last_fill_ts"] == OLD)
check("B: price.last_fill_ts and market.last_fill_ts agree", pb["last_fill_ts"] == mb["last_fill_ts"])

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
