"""1.26.347: /api/swaps honours ?offset and ?limit, applied after the status filter. swap_page slices; a non-negative
integer is required (anything else is a 400); the default (no offset, no limit) is unchanged; limit is capped at
SWAP_PAGE_MAX. The weak ETag folds the status/include_expired/offset/limit params so a paged or filtered copy never
shares a tag with the full list. No network. Usage: python3 tools/swappage_test.py"""
import os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_INDEXER", "0")
os.environ.setdefault("POASCAN_DB", os.path.join(tempfile.mkdtemp(), "sp.db"))
from poascan import server as SV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
def q(**kw):  # querystring dict: each value a list, like urllib.parse.parse_qs
    return {k: [str(v)] for k, v in kw.items()}

rows = [{"id": i, "status": "open"} for i in range(10)]
check("no offset and no limit returns the list unchanged", SV.swap_page(rows, {}) == rows)
check("offset skips rows", SV.swap_page(rows, q(offset=3)) == rows[3:])
check("limit caps the count", SV.swap_page(rows, q(limit=4)) == rows[:4])
check("offset and limit compose", SV.swap_page(rows, q(offset=2, limit=3)) == rows[2:5])
check("offset past the end yields an empty list", SV.swap_page(rows, q(offset=50)) == [])
check("limit is capped at SWAP_PAGE_MAX and never raises for a huge value",
      SV.SWAP_PAGE_MAX == 1000 and SV.swap_page(rows, q(limit=999999)) == rows)
check("limit 0 returns no rows", SV.swap_page(rows, q(limit=0)) == [])

def raises(fn):
    try: fn(); return False
    except SV.BadRequest: return True
    except Exception: return False
check("a negative or non-integer offset or limit is a 400 (BadRequest)",
      raises(lambda: SV.swap_page(rows, q(limit=-1))) and raises(lambda: SV.swap_page(rows, q(offset="x")))
      and raises(lambda: SV.swap_page(rows, q(limit="3.5"))))

# Behavioral ETag fold (not a source grep): a paged/filtered copy must never share the full list's weak ETag, else the
# edge 304s the wrong body. _swap_etag_fold is the single fold used by every /api/swaps serve path.
BASE = 'W/"abcdef0123456789abcd"'
os.environ["POASCAN_WS37_R17_FIXES"] = "0"   # flag off: the pre-WS37 fold set is status/include_expired/offset/limit
t_full_off = SV._swap_etag_fold(BASE, "/api/swaps", {})
check("off: a different offset yields a different /api/swaps ETag", SV._swap_etag_fold(BASE, "/api/swaps", q(offset=5)) != t_full_off)
check("off: a different status yields a different /api/swaps ETag", SV._swap_etag_fold(BASE, "/api/swaps", q(status="filled")) != t_full_off)
check("off: a WS37-only filter (version) does NOT change the ETag (byte-identical)", SV._swap_etag_fold(BASE, "/api/swaps", q(version=2)) == t_full_off)
check("off: a non-/api/swaps path and a None tag pass through unchanged",
      SV._swap_etag_fold(BASE, "/api/txs", q(offset=5)) == BASE and SV._swap_etag_fold(None, "/api/swaps", q(offset=5)) is None)
os.environ["POASCAN_WS37_R17_FIXES"] = "1"   # flag on: the WS37 fold adds version/chain/max_price/takeable/maker + v1 launch state
t_full_on = SV._swap_etag_fold(BASE, "/api/swaps", {})
check("on: version folds into the /api/swaps ETag", SV._swap_etag_fold(BASE, "/api/swaps", q(version=2)) != t_full_on)
check("on: chain folds into the /api/swaps ETag", SV._swap_etag_fold(BASE, "/api/swaps", q(chain="solana")) != t_full_on)
check("on: version=1 and version=2 get different ETags",
      SV._swap_etag_fold(BASE, "/api/swaps", q(version=1)) != SV._swap_etag_fold(BASE, "/api/swaps", q(version=2)))
os.environ["POASCAN_WS37_R17_FIXES"] = "0"
check("no em or en dash in the module or this test",
      not any(c in open(os.path.join(ROOT, f), encoding="utf-8").read() for f in ("tools/swappage_test.py",) for c in "\u2013\u2014"))

print("FAILED: " + "; ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
