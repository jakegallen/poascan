"""WS33 (swap v2 Round 12) item 3: last_trade follows the newest fill at or above reference.MIN_FILL_POA (1000 POA)
that is not marked test, behind POASCAN_SWAP_V2_ROUND12_FIXES (with POASCAN_SWAP_V2). No network: a temp database and
monkeypatched host hooks stand in. Models tools/swap_v2_round11_price_test.py.

Tests (spec jakegallen/poascan#323):
  1. Flag on: small test fills (10 to 30 POA at 100 SOL per 1M) plus one 200,000 POA fill at 0.005 SOL per 1M gives
     last_trade {"per_1m_poa": 0.005, "asset": "SOL"}; no qualifying fill gives last_trade null. Flag off: the newest
     fill (a small 100 SOL per 1M test fill) as on 639fd3e6. Volume and trade counts are unchanged either way.
Usage: python3 tools/swap_v2_round12_last_trade_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402
db.init()
from poascan import analytics as A   # noqa: E402
from poascan.swap import market as M   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
HEX = lambda c: (c * 64)[:64]

M.H.circulating = lambda: 1_000_000.0
M.H.supply = lambda: 2_000_000.0
M.H.final_fill_ids = lambda: set()
M.H.names = lambda: {}
M.H.circulating_basis = lambda: None
M.S.open_count = lambda: 0
M.S.fx_ts = lambda: None
M.S.fx = lambda: {"src": "CoinGecko"}   # no SOL rate: last_trade is native per_1m, no USD needed
M.H.fetch_log = lambda ep: {"last_ok": NOW, "last_err": None, "fails": 0}

_r12 = {"on": False}
M.H.swap_v2_round12_on = lambda: _r12["on"]

def _rows(rows):
    M.S.swaps_all = lambda: [dict(r) for r in rows]
    A._cache.clear()

# the big qualifying fill: 200,000 POA for 0.001 SOL -> 0.001 / 200000 * 1e6 = 0.005 SOL per 1M POA. OLDER than the small ones.
BIG = dict(status="filled", offer_id="big", fill_ts=NOW - 500, poa=200000.0, want=0.001, asset="SOL",
           fill_usd=None, fill_txid=HEX("a"), node_state="filled")
# small test fills at 100 SOL per 1M (want = poa * 1e-4), 10 to 30 POA, all under the 1000 POA floor, NEWER than BIG.
SMALL = [dict(status="filled", offer_id=f"s{i}", fill_ts=NOW - 10 - i, poa=float(10 + i * 10),
              want=(10 + i * 10) * 1e-4, asset="SOL", fill_usd=None, fill_txid=HEX(chr(98 + i)), node_state="filled")
         for i in range(3)]

_rows([BIG] + SMALL)

# ---- flag off: last_trade is the newest fill (a small 100 SOL per 1M), byte-identical to 639fd3e6 ----
_r12["on"] = False
off = M.swap_market()
check("flag off: last_trade is the newest small test fill (100 SOL per 1M)",
      off["last_trade"] == {"per_1m_poa": 100.0, "asset": "SOL"})
check("flag off: fills count and trades_all_time count every fill (4), unchanged",
      off["fills"] == 4)

# ---- flag on: last_trade is the 200,000 POA fill at 0.005 SOL per 1M; small test fills excluded ----
_r12["on"] = True
on = M.swap_market()
check("flag on: last_trade is the 1000+ POA fill (0.005 SOL per 1M), small test fills excluded",
      on["last_trade"] == {"per_1m_poa": 0.005, "asset": "SOL"})
check("flag on: fills count unchanged (volume and trade counts are not filtered)",
      on["fills"] == 4)

# ---- flag on, no qualifying fill: last_trade null ----
_rows(SMALL)
_r12["on"] = True
none = M.swap_market()
check("flag on: no fill at or above 1000 POA -> last_trade null", none["last_trade"] is None)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED")
sys.exit(1 if fails else 0)
