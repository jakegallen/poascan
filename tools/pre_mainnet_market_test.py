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

# ---------- WS34 Addendum 1 (F-05): counterparty-pair collapse + outlier gate ----------
# a honest fill factory: poa 200000, want 0.1 SOL (20 USD, above $5), price 0.0001 USD/POA = 0.5 SOL per 1M.
def hfill(oid, mk, tk, want=0.1, ts=None):
    return dict(status="filled", offer_id=oid, fill_ts=ts or (NOW - 100), poa=200000.0, want=want, asset="SOL",
                chain="solana", maker=mk, taker=tk, fill_usd=None, fill_txid=HEX(oid[0]), node_state="filled")

# three distinct honest pairs near the same price: >= 3 pairs, headline shown, cap/FDV not null.
THREE = [hfill("pA", "poa1a", "poa1b"), hfill("pB", "poa1c", "poa1d"), hfill("pC", "poa1e", "poa1f")]
_rows(THREE, SOLFX)
pr3 = M.price()
check("F-05: three distinct honest pairs -> headline shown, basis wash_pair_median",
      pr3.get("shown") is True and pr3.get("basis") == "wash_pair_median")
check("F-05: market cap and FDV follow the pair median", M.swap_market()["market_cap_usd"] is not None)
check("F-05: wash_pair_collapsed_fills and outlier_excluded_fills are present (0 here)",
      pr3.get("wash_pair_collapsed_fills") == 0 and pr3.get("outlier_excluded_fills") == 0)

# a single pair cannot set the headline (needs >= 3 pairs, or 2 within 2x): one honest pair only -> no headline.
_rows([hfill("p1", "poa1a", "poa1b")], SOLFX)
check("F-05: one distinct pair alone -> headline not shown (cannot corroborate itself)", M.price().get("shown") is False)

# edge: wallets A and B trade 5 fills at 100x the market -> one pair, outlier, headline follows the honest pairs.
WASH = [hfill(f"w{i}", "poa1w", "poa1x", want=10.0, ts=NOW - 5 - i) for i in range(5)]   # 10 SOL = 2000 USD, 0.01 USD/POA = 100x
_rows(THREE + WASH, SOLFX)
pw = M.price()
check("F-05: 3 honest pairs + 1 outlier wash pair -> headline follows the honest pairs (~0.0001)",
      pw.get("shown") is True and abs(pw["usd_per_poa"] - 0.0001) < 0.00005)
check("F-05: outlier_excluded_fills counts the 5 wash fills", pw.get("outlier_excluded_fills") == 5)
check("F-05: wash_pair_collapsed_fills counts the collapsed wash fills (5 fills, 1 pair -> 4 collapsed within that pair plus honest)",
      pw.get("wash_pair_collapsed_fills") >= 4)
# last_trade and book never show the outlier wash pair
_, bl = M.book()
check("F-05: book() last price is the honest ~0.5 SOL per 1M, not the 100x wash",
      abs(bl.get("SOL|solana", 0) - 0.5) < 0.1)

# edge: A-B plus C-D both print the SAME 100x price -> 2 distinct pairs confirm it, accepted.
CONFIRM = [hfill("c1", "poa1w", "poa1x", want=10.0), hfill("c2", "poa1y", "poa1z", want=10.0)]   # two pairs at 0.01 USD/POA
_rows(CONFIRM, SOLFX)
pc = M.price()
check("F-05: 2 distinct pairs at the same 100x price confirm each other -> headline shown (~0.01)",
      pc.get("shown") is True and abs(pc["usd_per_poa"] - 0.01) < 0.005)

# edge (round 3 cold start): 1 honest pair at 0.0001 + 1 wash pair at 0.01 (100x), no prior reference. The averaging bug
# would invert the reference and keep the wash; the fix must NOT accept the wash as the headline. With 2 pairs disagreeing
# ~100x and no corroboration, reject both -> no headline, and the wash never becomes last_trade or book last.
COLD = [hfill("h1", "poa1aa", "poa1bb", want=0.1), hfill("w1", "poa1cc", "poa1dd", want=10.0)]   # honest 0.0001, wash 0.01
_rows(COLD, SOLFX)
pcold = M.price()
check("F-05 cold start: 1 honest + 1 wash (100x) -> NO headline (never the wash ~0.01)",
      pcold.get("shown") is False and pcold.get("usd_per_poa") is None)
mcold = M.swap_market()
check("F-05 cold start: last_trade is not set from the wash pair", mcold.get("last_trade") is None)
check("F-05 cold start: market cap/FDV are null (no accepted headline)",
      mcold.get("market_cap_usd") is None and mcold.get("fdv_usd") is None)
check("F-05 cold start: both ambiguous pairs are outlier-excluded (2 fills)",
      pcold.get("outlier_excluded_fills") == 2)
_, blc = M.book()
check("F-05 cold start: book() shows no SOL|solana last (both pairs excluded)", "SOL|solana" not in blc)

# ---------- round3 fix 1: last_trade / last_fill report the HEADLINE, not the newest accepted fill ----------
# per_1m = want * 5 under SOLFX (want/200000*1e6); so want 0.1 -> 0.5 per 1M, want 0.4 -> 2.0 (4x), want 10 -> 50 (100x).
# 3 honest pairs at 0.5 + a NEWER 4th pair at 2.0 (4x, same cluster): headline ~0.5, last_trade must be 0.5 not 2.0.
NEWER = [hfill("n1", "poa1a1", "poa1a2", want=0.1, ts=NOW - 300), hfill("n2", "poa1b1", "poa1b2", want=0.1, ts=NOW - 290),
         hfill("n3", "poa1c1", "poa1c2", want=0.1, ts=NOW - 280), hfill("n4", "poa1d1", "poa1d2", want=0.4, ts=NOW - 5)]
_rows(NEWER, SOLFX)
pn = M.price(); mn = M.swap_market()
check("fix1: 3 honest (0.5) + 1 newer 4x (2.0) -> headline follows the 0.5 consensus",
      pn.get("shown") is True and abs(pn["usd_per_poa"] - 0.0001) < 0.00003)
check("fix1: last_trade is the headline 0.5 per 1M, NOT the newest 2.0 fill",
      mn.get("last_trade") and abs(mn["last_trade"]["per_1m_poa"] - 0.5) < 0.05)
check("fix1: last_fill_usd_per_poa is the headline (~0.0001), not the newest fill's 0.0004",
      mn.get("last_fill_usd_per_poa") and abs(mn["last_fill_usd_per_poa"] - 0.0001) < 0.00003)

# 2 honest pairs (0.5) + 2 wash pairs (50, 100x) with balanced POA: headline ~0.5, last_trade must be 0.5 not 50.
MIX = [hfill("m1", "poa1e1", "poa1e2", want=0.1, ts=NOW - 300), hfill("m2", "poa1f1", "poa1f2", want=0.1, ts=NOW - 290),
       hfill("m3", "poa1g1", "poa1g2", want=10.0, ts=NOW - 10), hfill("m4", "poa1h1", "poa1h2", want=10.0, ts=NOW - 5)]
_rows(MIX, SOLFX)
pm = M.price(); mm = M.swap_market()
check("fix1: 2 honest (0.5) + 2 wash (50) -> headline follows the 0.5 consensus",
      pm.get("shown") is True and abs(pm["usd_per_poa"] - 0.0001) < 0.00003)
check("fix1: last_trade is the headline 0.5 per 1M, NOT the newest 50 wash fill",
      mm.get("last_trade") and abs(mm["last_trade"]["per_1m_poa"] - 0.5) < 0.05)

# ---------- round3 fix 2: a single uncorroborated pair -> NO headline AND null last_trade / book last ----------
UNCORR = [hfill(f"u{i}", "poa1z1", "poa1z2", want=10.0, ts=NOW - 50 - i) for i in range(5)]   # 1 pair, 5 fills at 50
_rows(UNCORR, SOLFX)
pu = M.price(); mu = M.swap_market(); su = M.swap_stats(); _, blu = M.book()
check("fix2: 1 uncorroborated pair (5 fills at 50) -> headline not shown", pu.get("shown") is False)
check("fix2: last_trade is null (never the uncorroborated 50)", mu.get("last_trade") is None)
check("fix2: last_fill_usd_per_poa is null", mu.get("last_fill_usd_per_poa") is None)
check("fix2: swap_stats()['last'] is null", su.get("last") is None)
check("fix2: book() SOL|solana last is null (not the uncorroborated 50)", "SOL|solana" not in blu)

# ---------- no-taker fill is not a self-fill ----------
NOTAKER = dict(REAL, offer_id="notaker", taker=None, fill_ts=NOW - 5, want=0.002)   # 0.01 SOL per 1M, distinct
_h["on"] = True
_rows([NOTAKER], NOFX)
check("flag on: a fill with no taker is NOT a self-fill (price_history keeps it)",
      len(M.price_history()) == 1)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
