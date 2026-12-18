"""Swap v2 health route under boot grace, seeded db, both flags on (docs/specs/emblem-build-proposal.md workstream 9,
POASCAN_SWAP_V2, off by default; WS17 boot grace, POASCAN_BOOT_GRACE, off by default).

The existing swap_v2_route_test.py drives /api/health and /api/protocol on an empty database, and bootgrace_test.py
drives bootgrace.apply_feeds in isolation. This test is the composition the two flags share on one real
server.api("/api/health") call over a seeded database: a just-booted box whose fetch_log rows all predate this boot
(so analytics.feeds() reads Degraded and not OK), plus one archived tx of a type the engine does not recognize.

With POASCAN_BOOT_GRACE on, that not-OK is only this-boot staleness, so the body comes back Warming with ok true (a
200), warming_ends_at and a behind_s on the Tx list row. With POASCAN_SWAP_V2 also on, the same body gains
indexer.unknown_types carrying the seeded unknown type, and /api/protocol gains engine_strings with that type in its
unknown split, while the boot-grace rewrite is untouched: the two flag-gated behaviors coexist on one call and neither
masks the other. With both off the body is the honest Degraded 503 again with no warming and no indexer key, so the
flag-off surface is unchanged. No network leaves the box (the indexer is off and the upstream is a dead host).

Run: python3 tools/swap_v2_bootgrace_route_test.py"""
import os
import sys
import tempfile
import time

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(
    POASCAN_DB=os.path.join(tempfile.mkdtemp(), "bg_route.db"),
    POASCAN_INDEXER="0",
    POA_BASE="http://127.0.0.1:9",   # a dead upstream: no seeded-db read needs to leave the box
    POASCAN_BOOT_GRACE="1",          # read at import time by bootgrace.GUARD
)
os.environ.pop("POASCAN_SWAP_V2", None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402

db.init()

NOW = int(time.time())
OLD = NOW - 10000   # every read is from before this boot: pure boot staleness, never a failure
UNKNOWN_TYPE = "zzzz-route-probe"   # not in swapv2.ENGINE_TYPES, so it lands in unknown_types / engine_strings.unknown

# fetch_log: the Tx list core feed and the two chain reads, all last read before this boot, none failed (last_err 0)
for ep in ("/api/txs", "/api/explorer/txs", "/api/status", "/api/networks"):
    db.write("INSERT OR REPLACE INTO fetch_log(endpoint, last_ok, last_err, err, fails, next_at, bytes) VALUES(?,?,?,?,?,?,?)",
             (ep, OLD, 0, None, 0, 0, 0))
# one archived tx of an unrecognized type, so unknown_types / engine_strings carry real seeded content
db.write("INSERT OR REPLACE INTO txs(id, type, segment, ts, first_seen) VALUES(?,?,?,?,?)",
         ("probe-tx-1", UNKNOWN_TYPE, 1, OLD, OLD))

from poascan import bootgrace as BG, server as S, protocol as P, analytics as A   # noqa: E402

# anchor boot grace at process start (NOW), loops not started, so the whole window is open at test time
BG.STARTED = NOW
BG.GRACE_S = 900
BG.reset()

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


def health():
    body, is_list = S.api("/api/health", {})
    return body


check("bootgrace guard on at import", BG.GUARD is True)

# ---- boot grace on, swap v2 OFF: Warming/200 from the seeded boot-stale db, and no swap v2 key ----
os.environ.pop("POASCAN_SWAP_V2", None)
h = health()
check("off: boot grace rewrote state to Warming", h.get("state") == "Warming")
check("off: ok is true (a 200 while warming)", h.get("ok") is True)
check("off: warming flag set", h.get("warming") is True)
check("off: warming_ends_at is the anchor plus the window", h.get("warming_ends_at") == NOW + 900)
check("off: core_not_ok cleared so the headline is not Partial", h.get("core_not_ok") == [])
txrow = next((f for f in h.get("feeds", []) if f.get("label") == "Tx list"), None)
check("off: Tx list row carries behind_s and warming", bool(txrow) and txrow.get("warming") is True and isinstance(txrow.get("behind_s"), int))
check("off: swap v2 adds no indexer key", "indexer" not in h)
check("off: core keys present", "txs_indexed" in h and "state" in h and h.get("ok") is not None)
check("off: protocol has no engine_strings key", "engine_strings" not in P.api())

# ---- both flags ON: the boot-grace rewrite stands AND swap v2 adds its seeded keys ----
for flag in ("1", "true"):
    os.environ["POASCAN_SWAP_V2"] = flag
    h = health()
    # boot grace still applies (composition: neither flag masks the other)
    check(flag + ": still Warming with both flags on", h.get("state") == "Warming" and h.get("ok") is True and h.get("warming") is True)
    check(flag + ": warming_ends_at unchanged by swap v2", h.get("warming_ends_at") == NOW + 900)
    # swap v2 adds indexer.unknown_types carrying the seeded unknown type
    ind = h.get("indexer")
    check(flag + ": indexer is a dict", isinstance(ind, dict))
    ut = ind.get("unknown_types") if isinstance(ind, dict) else None
    check(flag + ": unknown_types is a list", isinstance(ut, list))
    check(flag + ": seeded unknown type is surfaced with count 1", isinstance(ut, list) and {"type": UNKNOWN_TYPE, "n": 1} in ut)
    check(flag + ": core keys untouched by swap v2", "txs_indexed" in h and h.get("ok") is True)
    # /api/protocol gains engine_strings with the seeded type in its unknown split
    es = P.api().get("engine_strings")
    check(flag + ": engine_strings has known/seen/unknown", isinstance(es, dict) and set(es) == {"known", "seen", "unknown"})
    check(flag + ": seeded type is seen and unknown", isinstance(es, dict) and UNKNOWN_TYPE in es.get("seen", []) and UNKNOWN_TYPE in es.get("unknown", []))

os.environ.pop("POASCAN_SWAP_V2", None)

# ---- both flags OFF (reload bootgrace with the guard unset): the honest Degraded 503, byte-identical surface ----
os.environ.pop("POASCAN_BOOT_GRACE", None)
import importlib   # noqa: E402
BG2 = importlib.reload(BG)
check("guard off after reload", BG2.GUARD is False)
A._cache.clear()   # feeds() is cached 15 s; the boot-grace rewrite lives inside it, so bust the cache to re-decide with the guard off
h = health()
check("both off: no boot-grace rewrite (not Warming)", h.get("state") != "Warming" and h.get("ok") is False)
check("both off: no warming key", "warming" not in h and "warming_ends_at" not in h)
check("both off: no swap v2 indexer key", "indexer" not in h)
check("both off: protocol has no engine_strings key", "engine_strings" not in P.api())

import re   # noqa: E402
src = open(__file__, encoding="utf-8").read()
check("no em or en dash", "\u2013" not in src and "\u2014" not in src)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
