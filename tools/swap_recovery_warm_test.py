"""Swap/tx body recovery item 3 (poascan #323, flag POASCAN_WARM_MAX_AGE_S): a warmed page is served from htmlcache.last()
at any age, so a pin captured while health was degraded (the /swaps page pinned with Chain, Swaps and Networks as Down)
kept serving long after health recovered. With the tunable set (> 0), htmlcache.warm_pin_expired(k) is True once a warm
pin reaches that age, and server.py's _html_hit stops serving it as last-good (the request falls through to a fresh
render; the warm loop also replaces it next pass). With the tunable 0 (default) the pin is served at any age, so the
flag-off path is byte-identical to today. Pure and keyless: no server, no database, no network, only htmlcache put and
warm_pin_expired with an explicit clock. Usage: python3 tools/swap_recovery_warm_test.py"""
import os, sys, tempfile

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")   # any read we did not expect would need this; we do none
os.environ.setdefault("POA_BASE", "http://127.0.0.1:9")              # minepoa.com unreachable: an unexpected read fails loudly
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import htmlcache as HC

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# /swaps is a warmed path (in HC.WARM): its visitor key is a pin. /tx/<id> is not warmed (dynamic id route).
WARM_K = HC.key("/swaps", {}, None, False)
NONWARM_K = HC.key("/tx/abc", {}, None, False)
check("/swaps is a warmed key", HC._pinned_key(WARM_K))
check("/tx/<id> is not a warmed key", not HC._pinned_key(NONWARM_K))

NOW = 1_000_000.0
HC.put(WARM_K, "<html>swaps</html>", now=NOW - 10_000)   # a warm pin stored 10000 s ago
HC.put(NONWARM_K, "<html>tx</html>", now=NOW - 10_000)   # a non-warm copy of the same age (FIFO)

# Flag off (default 0): a warm pin is served at any age, byte-identical to today.
HC.WARM_MAX_AGE_S = 0
check("flag off: old warm pin not expired (served at any age)", HC.warm_pin_expired(WARM_K, now=NOW) is False)

# Flag on: a warm pin at least WARM_MAX_AGE_S old is expired, a younger one is not.
HC.WARM_MAX_AGE_S = 3600
check("flag on: warm pin older than max age is expired", HC.warm_pin_expired(WARM_K, now=NOW) is True)
check("flag on: warm pin younger than max age is not expired", HC.warm_pin_expired(WARM_K, now=NOW - 10_000 + 100) is False)
# boundary: age exactly == max age counts as expired (>=), so staleness is bounded by WARM_MAX_AGE_S, not that plus a tick.
check("flag on: age exactly at max age is expired", HC.warm_pin_expired(WARM_K, now=NOW - 10_000 + 3600) is True)

# A non-warm key is never gated, even with the flag on and an old copy: only warmed last-good pins are bounded.
check("flag on: non-warm key never expired", HC.warm_pin_expired(NONWARM_K, now=NOW) is False)

# No stored copy for a warm key: nothing to expire.
EMPTY_K = HC.key("/live", {}, None, False)
check("flag on: warm key with no stored copy is not expired", HC._pinned_key(EMPTY_K) and HC.warm_pin_expired(EMPTY_K, now=NOW) is False)

# A negative or zero tunable disables the gate regardless of age (same as default).
HC.WARM_MAX_AGE_S = -1
check("tunable <= 0 disables the gate", HC.warm_pin_expired(WARM_K, now=NOW) is False)

# ---- serve path through HC.render() (the gate must bite where pages are actually served, not only in warm_pin_expired) ----
# render() uses time.time() internally, so these pins are stored relative to the real clock, and a served pin starts a
# background refresh; each subtest uses its own warmed key so that refresh cannot contaminate the next assertion.
import time as _time

# Flag off (default): an old warm pin is served from render() at any age, byte-identical to today.
HC.WARM_MAX_AGE_S = 0
K_OFF = HC.key("/swaps", {}, None, False)
HC._drop_key(K_OFF)
HC.put(K_OFF, "<html>OLD</html>", now=_time.time() - 10_000)
check("render flag off: old warm pin served as last-good at any age", HC.render(K_OFF, 50, lambda: "<html>FRESH-OFF</html>") == "<html>OLD</html>")

# Flag on: an expired warm pin is dropped and render() renders fresh, returning the fresh body (not the stale copy),
# and the fallbacks cannot leak the old copy because it was dropped.
HC.WARM_MAX_AGE_S = 3600
K_EXP = HC.key("/network", {}, None, False)
HC._drop_key(K_EXP)
HC.put(K_EXP, "<html>OLD</html>", now=_time.time() - 10_000)
check("render flag on: expired warm pin renders fresh, not stale", HC.render(K_EXP, 50, lambda: "<html>FRESH-EXP</html>") == "<html>FRESH-EXP</html>")
check("render flag on: after the fresh render the pin is no longer expired", HC.warm_pin_expired(K_EXP) is False)

# Flag on: a warm pin younger than max age is still served as last-good (the serve path does not render needlessly).
HC.WARM_MAX_AGE_S = 3600
K_YOUNG = HC.key("/chain", {}, None, False)
HC._drop_key(K_YOUNG)
HC.put(K_YOUNG, "<html>YOUNG</html>", now=_time.time() - 100)
check("render flag on: young warm pin still served as last-good", HC.render(K_YOUNG, 50, lambda: "<html>FRESH-YOUNG</html>") == "<html>YOUNG</html>")

print(("FAILED: " + ", ".join(fails)) if fails else "all warm max-age recovery checks passed")
sys.exit(1 if fails else 0)
