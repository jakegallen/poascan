"""POASwap market mirror (docs/specs/emblem-build-proposal.md workstream 10, POASCAN_POASWAP_MARKET, off by default).

Pure, in-process, no network and no database. Covers the assembler (poascan/swap/market_mirror.market) that a later
route (/api/v1/swaps/market) and MCP tool (get_swap_market) will serve, using recorded POASwap bodies shaped like the
live /api/v1/fx, /api/v1/trades/recent, /api/v1/book and /api/v1/price contracts:
  * each present part is carried exactly as POASwap sent it (book sliced to its cheapest BOOK_TOP_N asks); no money
    field is reshaped and nothing is parsed into a float.
  * freshness cutoffs: a part older than STALE_S is stale (still shown), older than NULL_S (or never fetched) is null.
  * as_of is the oldest present part's fetch time; book_version passes through for change detection.
  * the module is unwired (no route, no MCP tool, no import from the server), so the pinned counts (146 OpenAPI paths,
    63 MCP tools) are unchanged whether the flag is off or on.

Run: python3 tools/poaswap_market_test.py"""
import os, sys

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

# ---- recorded POASwap bodies (shapes from the workstream 10 / workstream 3 contracts) ----
FX = {"pair": "SOL-USD", "rate": "182.4500", "as_of": "2026-12-11T21:00:00Z", "stale": False}
TRADES = {"pair": "SOL-solana", "limit": 20, "count": 2, "min_fill_poa": "1000.000000", "small_excluded": 3,
          "note": "excludes test fills and fills under 1000.000000 POA", "meta": {"ts": NOW},
          "trades": [{"id": "t1", "ts": NOW - 100, "poa": "1234.000000", "want_lamports": 12345678, "px": "0.0000100", "self_fill": False},
                     {"id": "t2", "ts": NOW - 200, "poa": "5000.500000", "want_lamports": 99999999, "px": "0.0000098", "self_fill": True}]}
# 25 asks floor-first; each money field a string / int exactly as POASwap sends it
BOOK = {"pair": "SOL-solana", "book_version": "v7-9f2",
        "asks": [{"id": "o%d" % i, "poa": "1000.000000", "px": "0.00001%02d" % i,
                  "cost_sol": "0.0100%02d" % i, "cost_lamports": str(10000000 + i), "fee_lamports": "0", "cost_usd": "1.8%02d" % i}
                 for i in range(25)]}
PRICE = {"usd_per_poa": "0.00000180", "usd_per_1m_poa": "1.80", "shown": True, "reference_source": "poaswap"}


def copies(fx_age=10, tr_age=10, bk_age=10, px_age=10):
    """(body, fetched_at) copies at the given ages before NOW; None for a part never fetched."""
    def c(body, age):
        return None if age is None else (body, NOW - age)
    return {"fx": c(FX, fx_age), "trades": c(TRADES, tr_age), "book": c(BOOK, bk_age), "price": c(PRICE, px_age)}


# ---- all four fresh: each part carried exactly as sent, book sliced to 20 ----
m = M.market(copies(), NOW)
check("source is poaswap.io", m["source"] == "poaswap.io")
check("fx carried identically", m["fx"] == FX)
check("recent_trades carried identically", m["recent_trades"] == TRADES)
check("price carried identically", m["price"] == PRICE)
check("book_top is the cheapest 20 asks", m["book_top"] == BOOK["asks"][:20] and len(m["book_top"]) == 20)
check("book_version passes through", m["book_version"] == "v7-9f2")
check("age_s per part present", m["age_s"] == {"fx": 10, "recent_trades": 10, "book_top": 10, "price": 10})
check("nothing stale when all fresh", m["stale"] == {"fx": False, "recent_trades": False, "book_top": False, "price": False})
check("as_of is the oldest present fetch time (all equal)", m["as_of"] == "2026-12-12T18:26:30Z")

# ---- money fields pass through untouched (strings stay strings, ints stay ints, no float) ----
check("trade poa stays a 6-decimal string", m["recent_trades"]["trades"][0]["poa"] == "1234.000000")
check("trade want_lamports stays an int", m["recent_trades"]["trades"][0]["want_lamports"] == 12345678 and isinstance(m["recent_trades"]["trades"][0]["want_lamports"], int))
check("ask cost_usd stays a string", m["book_top"][0]["cost_usd"] == "1.800")
check("ask fee_lamports string 0 untouched", all(a["fee_lamports"] == "0" for a in m["book_top"]))
check("fx rate stays a string", m["fx"]["rate"] == "182.4500")
check("no money value became a float", not any(isinstance(a["px"], float) for a in m["book_top"]))

# ---- book_top returns a copy, not POASwap's own list ----
check("book_top is a new list (caller cannot mutate the source)", M.book_top(BOOK) is not BOOK["asks"])
check("book_top of fewer-than-n asks returns them all", M.book_top({"asks": BOOK["asks"][:3]}) == BOOK["asks"][:3])
check("book_top of a non-dict is None", M.book_top("x") is None)
check("book_top when asks is not a list is None", M.book_top({"asks": 5}) is None)

# ---- staleness cutoffs: STALE_S shown-but-flagged, NULL_S dropped ----
ms = M.market(copies(fx_age=301), NOW)
check("part older than STALE_S is stale but still carried", ms["fx"] == FX and ms["stale"]["fx"] is True and ms["age_s"]["fx"] == 301)
check("other parts unaffected by one stale part", ms["stale"]["price"] is False)
mn = M.market(copies(bk_age=1801), NOW)
check("part older than NULL_S is null", mn["book_top"] is None and mn["age_s"]["book_top"] is None)
check("a null part is not counted stale (absence is not staleness)", mn["stale"]["book_top"] is False)
check("book_version is null when the book part is nulled out", mn["book_version"] is None)

# ---- never fetched: missing key and explicit None both read null ----
mm = M.market({"fx": (FX, NOW - 5)}, NOW)
check("missing part keys read null", mm["recent_trades"] is None and mm["book_top"] is None and mm["price"] is None)
check("present part still carried among missing ones", mm["fx"] == FX and mm["age_s"]["fx"] == 5)
check("as_of reflects only the present part", mm["as_of"] == "2026-12-12T18:26:35Z")

# ---- fully cold / fully stale cache: the object still answers, nothing 500s ----
cold = M.market({}, NOW)
check("empty copies answer with all parts null", all(cold[k] is None for k in ("fx", "recent_trades", "book_top", "price")))
check("cold as_of is null", cold["as_of"] is None)
check("cold stale flags are all false", cold["stale"] == {"fx": False, "recent_trades": False, "book_top": False, "price": False})
check("non-dict copies argument reads as empty", M.market("x", NOW)["as_of"] is None)

# ---- clock skew: a future fetch stamp clamps to age 0, part stays present ----
mk = M.market({"fx": (FX, NOW + 50)}, NOW)
check("future fetch stamp clamps age to 0 and keeps the part", mk["age_s"]["fx"] == 0 and mk["fx"] == FX)

# ---- any_stale convenience ----
check("any_stale true when a part is stale", M.any_stale(ms) is True)
check("any_stale false when all fresh", M.any_stale(m) is False)
check("any_stale false on a cold object", M.any_stale(cold) is False)

# ---- flag defaults off; module carries no float; module is unwired (pinned counts safe) ----
check("POASCAN_POASWAP_MARKET defaults off", C.POASWAP_MARKET is False)
src = open(os.path.join(ROOT, "poascan", "swap", "market_mirror.py"), encoding="utf-8").read()
check("market_mirror.py has no float(", "float(" not in src)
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
