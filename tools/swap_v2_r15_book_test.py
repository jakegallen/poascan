"""WS35 item 5 (F-05 book() last alignment), behind POASCAN_R15_MM_AND_INDEXING. PR #418 review: book() last still
showed the newest remaining fill's raw native price when a corroborated headline existed (for example 50 with 2 honest +
2 wash pairs, while last_trade was 0.5). With the WS35 flag on and a headline, every book() last is the headline
pair-median converted to that pair's native asset per 1M POA (headline / usd_rate * 1e6), the same conversion swap_stats
uses, and the fill that creates a pair's last entry must pass the accepted-pair rule. Flag off: byte-identical to
87447980 (the hardening book, newest qualifying fill's raw price). Pure, no network. Run: python3 tools/swap_v2_r15_book_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_SWAP_V2"] = "1"
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db
db.init()
from poascan import analytics as A
from poascan.swap import market as M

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
M.H.fetch_log = lambda ep: {"last_ok": NOW, "last_err": None, "fails": 0}

_h = {"on": True}      # hardening provides the wash analysis this item builds on; on throughout
_r11 = {"on": True}; _r12 = {"on": True}; _r15 = {"on": False}
M.H.swap_pre_mainnet_hardening_on = lambda: _h["on"]
M.H.swap_v2_round11_on = lambda: _r11["on"]
M.H.swap_v2_round12_on = lambda: _r12["on"]
M.H.swap_r15_mm_on = lambda: _r15["on"]

SOLFX = {"src": "CoinGecko", "SOL": 200.0}

def _rows(rows, fx):
    M.S.swaps_all = lambda: [dict(r) for r in rows]
    M.S.fx = lambda: fx
    A._cache.clear()
    M.H.q = lambda sql, *a: [dict(r) for r in rows if r["status"] == "filled"]

# want 0.1 SOL = 20 USD, per_1m = want/200000*1e6 = 0.5; want 10 -> 50 (100x); want 0.4 -> 2.0 (4x).
def hfill(oid, mk, tk, want=0.1, ts=None):
    return dict(status="filled", offer_id=oid, fill_ts=ts or (NOW - 100), poa=200000.0, want=want, asset="SOL",
                chain="solana", maker=mk, taker=tk, fill_usd=None, fill_txid=HEX(oid[0]), node_state="filled")

# ---------- 2 honest (0.5) + 2 wash (50) pairs: headline ~0.5, book last must be 0.5 not 50 ----------
MIX = [hfill("m1", "poa1e1", "poa1e2", want=0.1, ts=NOW - 300), hfill("m2", "poa1f1", "poa1f2", want=0.1, ts=NOW - 290),
       hfill("m3", "poa1g1", "poa1g2", want=10.0, ts=NOW - 10), hfill("m4", "poa1h1", "poa1h2", want=10.0, ts=NOW - 5)]
_rows(MIX, SOLFX)
pm = M.price()
check("precondition: a corroborated headline exists for MIX (0.5 consensus)",
      pm.get("shown") is True and abs(M.swap_market()["last_trade"]["per_1m_poa"] - 0.5) < 0.05)
# flag OFF (hardening on): book last is the newest qualifying raw fill (50), the PR #418 bug
_r15["on"] = False
_rows(MIX, SOLFX)
_, bl_off = M.book()
check("off: book() SOL|solana last is the newest raw wash fill (50), the PR #418 behavior",
      abs(bl_off.get("SOL|solana", 0) - 50.0) < 1.0)
# flag ON: book last follows the headline (0.5 native-converted), matching last_trade
_r15["on"] = True
_rows(MIX, SOLFX)
_, bl_on = M.book()
check("on: book() SOL|solana last is the headline 0.5 per 1M, not the 50x wash",
      abs(bl_on.get("SOL|solana", 0) - 0.5) < 0.05)

# ---------- 3 honest (0.5) + a newer 4x (2.0): headline 0.5, book last must be 0.5 not 2.0 ----------
NEWER = [hfill("n1", "poa1a1", "poa1a2", want=0.1, ts=NOW - 300), hfill("n2", "poa1b1", "poa1b2", want=0.1, ts=NOW - 290),
         hfill("n3", "poa1c1", "poa1c2", want=0.1, ts=NOW - 280), hfill("n4", "poa1d1", "poa1d2", want=0.4, ts=NOW - 5)]
_r15["on"] = True
_rows(NEWER, SOLFX)
_, bl_new = M.book()
check("on: 3 honest + newer 4x -> book last is the headline 0.5, not the newest 2.0",
      abs(bl_new.get("SOL|solana", 0) - 0.5) < 0.05)

# ---------- no headline: book last keeps today's behavior ----------
# 1 uncorroborated pair at 50: no headline. Book last stays empty (hardening null rule), both flag states.
UNCORR = [hfill(f"u{i}", "poa1z1", "poa1z2", want=10.0, ts=NOW - 50 - i) for i in range(5)]
_r15["on"] = True
_rows(UNCORR, SOLFX)
_, bl_u = M.book()
check("on: no headline (uncorroborated) -> book last unchanged (SOL|solana absent)", "SOL|solana" not in bl_u)
_r15["on"] = False
_rows(UNCORR, SOLFX)
_, bl_u2 = M.book()
check("off: same uncorroborated case -> book last unchanged (byte-identical)", "SOL|solana" not in bl_u2)

# ---------- a pair whose asset has no USD rate keeps its native value even with the flag on ----------
# honest SOL pairs give a headline; add a separate ETH|base pair with NO ETH rate: its native last stands.
NOFX_ETH = {"src": "CoinGecko", "SOL": 200.0}   # SOL priced, ETH not
ETHPAIR = MIX + [dict(status="filled", offer_id="e1", fill_ts=NOW - 7, poa=200000.0, want=0.1, asset="ETH",
                      chain="base", maker="poa1k1", taker="poa1k2", fill_usd=None, fill_txid=HEX("e"), node_state="filled")]
_r15["on"] = True
_rows(ETHPAIR, NOFX_ETH)
_, bl_eth = M.book()
check("on: a pair whose asset has no USD rate keeps its native last (ETH|base present)",
      "ETH|base" in bl_eth and abs(bl_eth["ETH|base"] - 0.5) < 0.05)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
