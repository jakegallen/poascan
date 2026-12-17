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

print(("FAILED: " + ", ".join(fails)) if fails else "all warm max-age recovery checks passed")
sys.exit(1 if fails else 0)
