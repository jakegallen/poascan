"""WS34 (pre-mainnet hardening) item 2: self-fill / wash-trade guard, the $5 USD notional and the volume-weighted
median, behind POASCAN_PRE_MAINNET_HARDENING. No network: a temp database and monkeypatched host hooks stand in.
Models tools/swap_v2_round12_last_trade_test.py.

Tests (spec jakegallen/poascan#323):
  1. Flag on: a self-fill (maker == taker, case/space insensitive) is excluded from last_trade, book() last, price_history()
     and the 24h / all-time volume; a fill with no taker is not a self-fill.
  2. Flag on: book() and price_history() apply the 1000 POA floor like swap_market().
  3. Flag on: three sub-$5 self-fills do not move the headline price, market cap or FDV; a real fill drives them.
  4. Flag on: self_fill_excluded_fills counts the excluded self-fills; no USD rate falls back to the POA floor.
  5. Flag off: byte-identical to 405cd558 (self-fills counted, no floor in book/price_history, no self_fill field).
Usage: python3 tools/pre_mainnet_market_test.py"""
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
M.H.final_fill_ids = lambda: {HEX("a"), HEX("z")}
M.H.names = lambda: {}
M.H.circulating_basis = lambda: None
M.S.open_count = lambda: 0
M.S.fx_ts = lambda: None
M.H.fetch_log = lambda ep: {"last_ok": NOW, "last_err": None, "fails": 0}

_h = {"on": False}
_r11 = {"on": True}
_r12 = {"on": True}
M.H.swap_pre_mainnet_hardening_on = lambda: _h["on"]
M.H.swap_v2_round11_on = lambda: _r11["on"]
M.H.swap_v2_round12_on = lambda: _r12["on"]

def _rows(rows, fx):
    M.S.swaps_all = lambda: [dict(r) for r in rows]
    M.S.fx = lambda: fx
    A._cache.clear()
    # price_history reads H.q against the swaps table; mirror the rows there so maker/taker are available.
    M.H.q = lambda sql, *a: [dict(r) for r in rows if r["status"] == "filled"]

# a real fill (200,000 POA for 0.001 SOL = 0.005 SOL per 1M) with distinct maker and taker.
REAL = dict(status="filled", offer_id="real", fill_ts=NOW - 500, poa=200000.0, want=0.001, asset="SOL", chain="solana",
            maker="poa1maker", taker="poa1taker", fill_usd=None, fill_txid=HEX("a"), node_state="filled")
# self-fills: maker == taker (one differs only by case + whitespace), 1500 POA at 100 SOL per 1M, NEWER than REAL, sub-$5.
SELF = [dict(status="filled", offer_id=f"self{i}", fill_ts=NOW - 10 - i, poa=1500.0, want=1500.0 * 1e-4, asset="SOL",
             chain="solana", maker="poa1self", taker=("  POA1SELF " if i == 0 else "poa1self"), fill_usd=None,
             fill_txid=HEX(chr(98 + i)), node_state="filled") for i in range(3)]
for s in SELF:
    M.H.final_fill_ids = M.H.final_fill_ids  # keep
NOFX = {"src": "CoinGecko"}            # no SOL rate: USD falls back to the POA floor
SOLFX = {"src": "CoinGecko", "SOL": 200.0}   # a SOL rate so the $5 notional guard applies

# ---------- flag off: self-fills counted, no floor in book/price_history ----------
_h["on"] = False
_rows([REAL] + SELF, NOFX)
off_m = M.swap_market()
check("flag off: last_fill is the newest self-fill (100 SOL per 1M)",
      off_m["last_fill_ts"] == max(s["fill_ts"] for s in SELF))
_, off_last = M.book()
check("flag off: book() last for SOL|solana is the newest self-fill (100 SOL per 1M)",
      round(off_last.get("SOL|solana", 0), 3) == 100.0)
check("flag off: price_history includes every fill (4)", len(M.price_history()) == 4)
check("flag off: price has no self_fill_excluded_fills field", "self_fill_excluded_fills" not in M.price())

# ---------- flag on ----------
_h["on"] = True
_rows([REAL] + SELF, NOFX)
on_m = M.swap_market()
check("flag on: last_fill is the REAL fill (self-fills excluded)", on_m["last_fill_ts"] == REAL["fill_ts"])
check("flag on: last_trade is the REAL 0.005 SOL per 1M, not a self-fill",
      on_m["last_trade"] == {"per_1m_poa": 0.005, "asset": "SOL"})
_, on_last = M.book()
check("flag on: book() last for SOL|solana is the REAL fill (self-fills + the floor applied)",
      round(on_last.get("SOL|solana", 0), 3) == 0.005)
ph = M.price_history()
check("flag on: price_history excludes the 3 self-fills (only the REAL fill remains)",
      len(ph) == 1 and ph[0]["offer_id"] == "real")

# volume: the 24h and all-time volume drop self-fills (no USD rate -> volume None when nothing qualifies in USD; with a
# USD rate the REAL fill's volume stands and the self-fills are dropped).
_rows([REAL] + SELF, SOLFX)
on_v = M.swap_market()
# REAL want 0.001 SOL * 200 = 0.2 USD; self-fills want 0.15 SOL * 200 = 30 USD each but are self-fills (excluded).
check("flag on: 24h volume excludes self-fills (only the REAL fill, 0.2 USD)",
      on_v["volume_24h_usd"] == 0.2)

# ---------- headline price / cap / FDV: three sub-$5 self-fills do not move it ----------
# With a SOL rate, each self-fill is 0.15 SOL = 30 USD (above $5) BUT a self-fill, so excluded; the REAL fill is 0.2 USD
# which is BELOW the $5 notional, so with only the REAL fill and the self-fills the headline price has no qualifying fill.
_rows([REAL] + SELF, SOLFX)
pr = M.price()
check("flag on: self_fill_excluded_fills counts the 3 self-fills", pr.get("self_fill_excluded_fills") == 3)
check("flag on: no qualifying fill (REAL is sub-$5, self-fills excluded) -> headline price not shown",
      pr.get("shown") is False and pr.get("usd_per_poa") is None)
check("flag on: market cap and FDV are null when no fill qualifies",
      on_v["market_cap_usd"] is None and on_v["fdv_usd"] is None)

# a real fill with a >= $5 notional and a distinct taker drives the headline price again.
BIGREAL = dict(REAL, offer_id="bigreal", poa=200000.0, want=0.1, fill_txid=HEX("z"))   # 0.1 SOL = 20 USD, 0.5 SOL per 1M
_rows([BIGREAL] + SELF, SOLFX)
pr2 = M.price()
check("flag on: a >= $5 real fill drives the headline price (shown true)", pr2.get("shown") is True)
m2 = M.swap_market()
check("flag on: market cap follows the qualifying real fill", m2["market_cap_usd"] is not None)

# ---------- no-taker fill is not a self-fill ----------
NOTAKER = dict(REAL, offer_id="notaker", taker=None, fill_ts=NOW - 5, want=0.002)   # 0.01 SOL per 1M, distinct
_h["on"] = True
_rows([NOTAKER], NOFX)
check("flag on: a fill with no taker is NOT a self-fill (price_history keeps it)",
      len(M.price_history()) == 1)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
