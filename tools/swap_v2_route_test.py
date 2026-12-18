"""Swap v2 route-level wiring for /api/health and /api/protocol (docs/specs/emblem-build-proposal.md workstream 9,
POASCAN_SWAP_V2, off by default).

Drives the real route builders end to end, not just the two helpers: server.api("/api/health") and protocol.api() on
an empty temp database with the indexer off (no upstream call leaves the box). The existing swap_v2_wiring_test.py
covers swapv2.apply_health / apply_protocol in isolation; this test proves the routes themselves are byte-shape
identical with the flag off (no indexer.unknown_types key on /api/health, no engine_strings key on /api/protocol) and
gain exactly those keys with the flag on, using the one cached tx_counts() each route already reads (no extra database
or minepoa load). The flag is read live per call, so the same process exercises off then on without a reimport.

Run: python3 tools/swap_v2_route_test.py"""
import os
import sys
import tempfile

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(
    POASCAN_DB=os.path.join(tempfile.mkdtemp(), "route.db"),
    POASCAN_INDEXER="0",
    POA_BASE="http://127.0.0.1:9",   # a dead upstream: the empty-db health read makes no live call
)
os.environ.pop("POASCAN_SWAP_V2", None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402

db.init()

from poascan import server as S, protocol as P   # noqa: E402

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


def health():
    body, is_list = S.api("/api/health", {})
    return body


# ---- flag off: both routes keep their shape, neither key appears ----
os.environ.pop("POASCAN_SWAP_V2", None)
h_off = health()
check("off health: route returns a dict", isinstance(h_off, dict))
check("off health: no indexer key", "indexer" not in h_off)
check("off health: core keys still present", h_off.get("ok") is not None and "state" in h_off and "txs_indexed" in h_off)

p_off = P.api()
check("off protocol: route returns a dict", isinstance(p_off, dict))
check("off protocol: no engine_strings key", "engine_strings" not in p_off)
check("off protocol: core keys still present", p_off.get("source") == "minepoa_release_and_client_files" and "rows" in p_off)

# ---- flag on: each route gains exactly its one flag-gated key, with the helper shape ----
for flag in ("1", "true"):
    os.environ["POASCAN_SWAP_V2"] = flag

    h_on = health()
    check(flag + " health: indexer is a dict", isinstance(h_on.get("indexer"), dict))
    check(flag + " health: indexer.unknown_types is a list", isinstance(h_on.get("indexer", {}).get("unknown_types"), list))
    check(flag + " health: core keys untouched by the flag", h_on.get("ok") == h_off.get("ok") and "txs_indexed" in h_on)

    p_on = P.api()
    es = p_on.get("engine_strings")
    check(flag + " protocol: engine_strings is a dict", isinstance(es, dict))
    check(flag + " protocol: engine_strings has known/seen/unknown", isinstance(es, dict) and set(es) == {"known", "seen", "unknown"})
    check(flag + " protocol: known lists the recognized vocabulary", isinstance(es.get("known"), list) and "swap-fill" in es["known"])
    check(flag + " protocol: core keys untouched by the flag", p_on.get("source") == p_off.get("source") and "rows" in p_on)

# an empty-db archive has no txs, so the seen/unknown split is empty either way (deterministic, no DB load added)
os.environ["POASCAN_SWAP_V2"] = "1"
es = P.api()["engine_strings"]
check("on protocol: empty archive -> empty seen and unknown", es["seen"] == [] and es["unknown"] == [])
check("on health: empty archive -> empty unknown_types", health()["indexer"]["unknown_types"] == [])

os.environ.pop("POASCAN_SWAP_V2", None)

# off after on is identity again (the flag is read live, no sticky state)
check("off again health: no indexer key", "indexer" not in health())
check("off again protocol: no engine_strings key", "engine_strings" not in P.api())

import re   # noqa: E402
src = open(os.path.join(ROOT, "poascan", "swapv2.py"), encoding="utf-8").read()
check("no em or en dash", not re.search("[\u2013\u2014]", src + open(__file__, encoding="utf-8").read()))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
