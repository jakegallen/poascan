"""POASwap market mirror, live /book shape (docs/specs/emblem-build-proposal.md workstream 20, flag
POASCAN_POASWAP_MARKET, off by default).

Pure, in-process, no network and no database. Workstream 20 fixes book_top and _book_version in
poascan/swap/market_mirror.py to read the live POASwap /api/v1/book body, whose asks are nested under pairs[] and whose
version is the top-level `v` (the old code read a top-level `asks` list and `book_version`, so on the live body it
returned None for both). This test would have caught that: it runs market() and book_top() on a committed capture of
the live shape (tools/fixtures/poaswap_book_live.json) and on the SDK fixture f090_book.json, and keeps the legacy
top-level shape working.

Run: python3 tools/poaswap_market_book_test.py"""
import json, os, sys

os.environ.pop("POASCAN_POASWAP_MARKET", None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan.swap import market_mirror as M
from poascan.swap import config as C

NOW = 1_797_100_000

def load(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return json.load(f)

LIVE = load("tools/fixtures/poaswap_book_live.json")          # constructed capture of the live shape, 25 SOL|solana asks
F090 = load("sdk/python/tests/fixtures/f090_book.json")       # real SDK fixture, 3 SOL|solana asks, v 397


# ---- the regression workstream 20 fixes: live pairs[].asks shape read through market() ----
m = M.market({"book": (LIVE, NOW - 10)}, NOW)
sol_asks = next(p["asks"] for p in LIVE["pairs"] if p["key"] == "SOL|solana")
check("book_top is a list of the first 20 SOL|solana asks", isinstance(m["book_top"], list) and m["book_top"] == sol_asks[:20] and len(m["book_top"]) == 20)
check("book_version equals the body's v (109)", m["book_version"] == 109)
check("asks are the same objects POASwap sent (not reshaped)", m["book_top"][0] is sol_asks[0])
check("no cross-pair merge: every carried ask is from SOL|solana", m["book_top"] == sol_asks[:20])

# the real SDK fixture, 3 asks and v 397
mf = M.market({"book": (F090, NOW - 10)}, NOW)
f090_sol = next(p["asks"] for p in F090["pairs"] if p["key"] == "SOL|solana")
check("f090 book_top is all three SOL|solana asks (fewer than 20)", mf["book_top"] == f090_sol and len(mf["book_top"]) == 3)
check("f090 book_version is the body's v (397)", mf["book_version"] == 397)

# ---- book_top directly: pair selection and separator tolerance ----
check("book_top picks SOL|solana by default", M.book_top(LIVE) == sol_asks[:20])
check("book_top accepts SOL-solana separator too", M.book_top(LIVE, pair="SOL-solana") == sol_asks[:20])
eth = next(p["asks"] for p in LIVE["pairs"] if p["key"] == "ETH|ethereum")
check("book_top can pick another pair", M.book_top(LIVE, pair="ETH|ethereum") == eth)
check("book_top is a new list (caller cannot mutate the source)", M.book_top(LIVE) is not sol_asks)

# ---- edge cases ----
check("matched pair with empty asks carries [] (not None)", M.book_top(LIVE, pair="ETH|base") == [])
check("missing pair reads None", M.book_top(LIVE, pair="DOGE|solana") is None)
check("empty pairs list reads None", M.book_top({"pairs": []}) is None)
check("pairs not a list reads None", M.book_top({"pairs": 5}) is None)
check("non-dict body reads None", M.book_top("x") is None)
check("book_top of n less than available slices", len(M.book_top(LIVE, n=5)) == 5)

# ---- legacy top-level asks shape still works (no pairs key) ----
LEGACY = {"pair": "SOL-solana", "book_version": "v7-9f2", "asks": [{"id": "o%d" % i, "px": "0.0000100", "poa": "1000.000000"} for i in range(25)]}
check("legacy top-level asks sliced to 20", M.book_top(LEGACY) == LEGACY["asks"][:20])
check("legacy body with asks list only still works", M.book_top({"asks": LEGACY["asks"][:3]}) == LEGACY["asks"][:3])
check("legacy asks not a list reads None", M.book_top({"asks": 5}) is None)

# ---- _book_version: v wins, then book_version, then None ----
check("version reads v when present", M._book_version({"v": 109}) == 109)
check("version v of 0 is honored (present, not falsy-skipped)", M._book_version({"v": 0}) == 0)
check("version v as a string passes through", M._book_version({"v": "v7-9f2"}) == "v7-9f2")
check("v wins when both v and book_version are present", M._book_version({"v": 109, "book_version": "old"}) == 109)
check("falls back to book_version when v absent", M._book_version({"book_version": "v7-9f2"}) == "v7-9f2")
check("version None when neither key present", M._book_version({"pairs": []}) is None)
check("version None on a non-dict", M._book_version("x") is None)

# ---- staleness and null cutoffs still apply to the live-shape book ----
mn = M.market({"book": (LIVE, NOW - 1801)}, NOW)
check("book older than NULL_S is nulled and so is book_version", mn["book_top"] is None and mn["book_version"] is None)
ms = M.market({"book": (LIVE, NOW - 301)}, NOW)
check("book older than STALE_S is carried but flagged stale", ms["book_top"] == sol_asks[:20] and ms["stale"]["book_top"] is True)

# ---- money fields pass through untouched; module carries no float coercion ----
check("ask px stays exactly as POASwap sent it", m["book_top"][0]["px"] == sol_asks[0]["px"])
check("ask cost_lamports stays a string", isinstance(m["book_top"][0]["cost_lamports"], str))
src = open(os.path.join(ROOT, "poascan", "swap", "market_mirror.py"), encoding="utf-8").read()
check("market_mirror.py has no float(", "float(" not in src)

# ---- flag off by default; module still unwired, pinned counts unchanged ----
check("POASCAN_POASWAP_MARKET defaults off", C.POASWAP_MARKET is False)
wired = []
for rel in ("poascan/swap/api.py", "poascan/swap/host.py", "poascan/swap/host_poascan.py", "poascan/server.py", "poascan/swap/__init__.py"):
    p = os.path.join(ROOT, rel)
    if os.path.isfile(p) and "market_mirror" in open(p, encoding="utf-8").read():
        wired.append(rel)
check("market_mirror is not imported by any route/host/server yet (unwired, counts unchanged)", wired == [])

if fails:
    print("\n%d FAILED" % len(fails))
    sys.exit(1)
print("\nall ok")
