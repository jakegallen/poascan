"""WS34 (pre-mainnet hardening) item 1 (negative-cache poisoning: tx pages return (status, html) tuples so HC.render
never stores them) and item 5 (the /swaps pin is kept and marked dirty, not popped, and /swaps warms first), behind
POASCAN_PRE_MAINNET_HARDENING. No network: the indexer reads are monkeypatched and HC is driven directly.

Tests (spec jakegallen/poascan#323):
  1. Flag on: tx_unavailable answers a (503, html) tuple and "Tx not found" a (404, html) tuple; HC.render never stores a
     tuple (put stores only str); flag off both are plain strings (HTTP 200) and are stored.
  2. Flag on: drop_swaps_pins keeps the /swaps pin and marks it dirty; _all_warm puts /swaps first; flag off the pin is
     popped (byte-identical to 405cd558) and WARM order is unchanged.
Usage: python3 tools/pre_mainnet_cache_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_HTML_CACHE"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402
db.init()
from poascan import views as V   # noqa: E402
from poascan import htmlcache as HC   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

TID = "f" * 64

# Force views.tx down the clean "not found" path: node answers empty (not busy), not paused, no archived row.
V.I.get_tx_detail = lambda tid, **k: {}
V.I.halted = lambda tpl: None
V.I.route_open = lambda r: True
V.db.q1 = lambda sql, *a: None

# ---------- item 1: flag off, plain 200 strings (byte-identical) ----------
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
check("flag off: tx_unavailable returns a plain string (HTTP 200)", isinstance(V.tx_unavailable(TID, False), str))
check("flag off: 'Tx not found' returns a plain string (HTTP 200)", isinstance(V.tx(TID), str))

# ---------- item 1: flag on, (status, html) tuples ----------
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
un = V.tx_unavailable(TID, False)
check("flag on: tx_unavailable returns a (503, html) tuple", isinstance(un, tuple) and un[0] == 503 and isinstance(un[1], str))
nf = V.tx(TID)
check("flag on: 'Tx not found' returns a (404, html) tuple", isinstance(nf, tuple) and nf[0] == 404 and isinstance(nf[1], str))
check("flag on: a paused tx with no archive is a (503, html) tuple", V.tx_unavailable(TID, True)[0] == 503)

# ---------- item 1: HC.render never stores a (status, html) tuple ----------
KEY = HC.key("/tx/" + TID, {}, None, False)
HC._c.pop(KEY, None); HC._pin.pop(KEY, None)
out = HC.render(KEY, 30, lambda: (404, "<html>nf</html>"))
check("HC.render passes the tuple through", isinstance(out, tuple) and out[0] == 404)
check("HC.render did not store the tuple in the cache (_c)", KEY not in HC._c)
check("HC.render did not pin the tuple (_pin)", KEY not in HC._pin)
# a real 200 string IS stored, as today
out2 = HC.render(KEY, 30, lambda: "<html>real</html>")
check("HC.render stores a real 200 string", HC.get(KEY, 30) == "<html>real</html>")

# ---------- item 5: drop_swaps_pins keeps the pin and marks it dirty under the flag ----------
def _seed_swaps_pin():
    k = ("/swaps", (), None, False)
    HC._pin[k] = (time.time(), "<html>swaps</html>", 20)
    return k

# flag OFF: the pin is popped (Round 10 behavior), returns a count > 0
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
HC._swaps_dirty[0] = False
k = _seed_swaps_pin()
n_off = HC.drop_swaps_pins()
check("flag off: drop_swaps_pins pops the /swaps pin (byte-identical)", k not in HC._pin and n_off >= 1)
check("flag off: WARM order unchanged (/swaps not forced to the front)", HC._all_warm()[0] != "/swaps" or "/swaps" not in HC.WARM)

# flag ON: the pin is kept and marked dirty, returns 0
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
HC._swaps_dirty[0] = False
k = _seed_swaps_pin()
n_on = HC.drop_swaps_pins()
check("flag on: drop_swaps_pins keeps the /swaps pin (not popped)", k in HC._pin)
check("flag on: drop_swaps_pins marks /swaps dirty and returns 0", HC._swaps_dirty[0] is True and n_on == 0)
check("flag on: _all_warm puts /swaps first", ("/swaps" not in HC.WARM) or HC._all_warm()[0] == "/swaps")

# ---------- item 4: a stale negative tx page on disk is never served under the flag ----------
# write a negative and a real /tx/ page to the disk page store (as flag-off would, HTTP 200 and disk-eligible).
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
NEG = "a" * 64
POS = "b" * 64
kneg = ("/tx/" + NEG, (), None, False)
kpos = ("/tx/" + POS, (), None, False)
HC.put(kneg, '<html><div id="txna">Tx not available</div></html>')
HC.put(kpos, "<html><div>real tx 0xdeadbeef details</div></html>")
HC.persist_disk(force=True)
# flag off: both served from disk (byte-identical)
check("item 4 flag off: a negative tx page IS served from disk (byte-identical)", HC.last_on_disk(kneg) is not None)
check("item 4 flag off: a real tx page is served from disk", HC.last_on_disk(kpos) is not None)
# flag on: the negative page is skipped, the real page still served
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
check("item 4 flag on: a stale negative tx page is NOT served from disk (flip-deploy gap closed)", HC.last_on_disk(kneg) is None)
check("item 4 flag on: a real tx page is still served from disk", HC.last_on_disk(kpos) is not None)
check("item 4: _is_negative_tx_disk detects the markers", HC._is_negative_tx_disk(kneg, '<p>Tx not found</p>') is True
      and HC._is_negative_tx_disk(kpos, "<p>real</p>") is False)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
