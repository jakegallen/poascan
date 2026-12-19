"""Swap v2 route wiring for /api/health and /api/protocol (workstream 9, POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the two flag-gated helpers the route builders call:
swapv2.apply_health (adds body.indexer.unknown_types) and swapv2.apply_protocol (adds out.engine_strings), both from a
tx_counts()-style by_type list. Flag off: both are an identity pass through, the body is the same object with no new
key, so /api/health and /api/protocol stay byte-identical (146 OpenAPI paths and 63 MCP tools unchanged). Flag on: the
keys appear with the deterministic shape of unknown_type_rows / engine_strings.

Run: python3 tools/swap_v2_wiring_test.py"""
import os
import sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
os.environ.pop("POASCAN_SWAP_V2", None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import swapv2 as V2   # noqa: E402

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


# tx_counts()-style rows: recognized engine types plus a couple the release does not recognize yet.
BY_TYPE = [
    {"type": "transfer", "n": 100},
    {"type": "join", "n": 40},
    {"type": "swap-fill", "n": 3},
    {"type": "warp", "n": 7},      # unknown
    {"type": "warp", "n": 5},      # same unknown, summed
    {"type": "teleport", "n": 7},  # unknown, same count as the summed warp -> type ascending tie break
    {"type": "", "n": 9},          # blank: dropped
    {"type": None, "n": 9},        # non-string: dropped
    "not-a-dict",                  # dropped
    {"type": "glitch", "n": -4},   # unknown, bad count -> 0
]

# --- flag off: identity pass through, byte identical ---
check("off: swap_v2_on() false", V2.swap_v2_on() is False)

hb = {"ok": True, "state": "OK"}
out_h = V2.apply_health(hb, BY_TYPE)
check("off health: same object", out_h is hb)
check("off health: no indexer key", "indexer" not in out_h)
check("off health: body unchanged", out_h == {"ok": True, "state": "OK"})

pb = {"source": "minepoa_release_and_client_files", "rows": []}
out_p = V2.apply_protocol(pb, BY_TYPE)
check("off protocol: same object", out_p is pb)
check("off protocol: no engine_strings key", "engine_strings" not in out_p)
check("off protocol: body unchanged", out_p == {"source": "minepoa_release_and_client_files", "rows": []})

# off with no rows at all is still identity
check("off health: identity with None rows", V2.apply_health({"ok": True}, None) == {"ok": True})
check("off protocol: identity with None rows", V2.apply_protocol({"a": 1}, None) == {"a": 1})

# --- flag on ---
for flag in ("1", "true"):
    os.environ["POASCAN_SWAP_V2"] = flag
    check(flag + ": swap_v2_on() true", V2.swap_v2_on() is True)

os.environ["POASCAN_SWAP_V2"] = "1"

# health: indexer.unknown_types from unknown_type_rows (deterministic: count desc, then type asc)
hb = {"ok": True, "state": "OK"}
out_h = V2.apply_health(hb, BY_TYPE)
check("on health: same object", out_h is hb)
check("on health: indexer is a dict", isinstance(out_h.get("indexer"), dict))
check("on health: unknown_types matches helper", out_h["indexer"]["unknown_types"] == V2.unknown_type_rows(BY_TYPE))
check("on health: warp summed to 12 first", out_h["indexer"]["unknown_types"][0] == {"type": "warp", "n": 12})
check("on health: recognized not listed",
      all(r["type"] not in ("transfer", "join", "swap-fill") for r in out_h["indexer"]["unknown_types"]))
check("on health: bad count reads 0",
      {"type": "glitch", "n": 0} in out_h["indexer"]["unknown_types"])
check("on health: other keys preserved", out_h["ok"] is True and out_h["state"] == "OK")

# an existing indexer dict keeps its keys
hb2 = {"ok": True, "indexer": {"lag_s": 5}}
V2.apply_health(hb2, BY_TYPE)
check("on health: existing indexer keys kept", hb2["indexer"].get("lag_s") == 5 and "unknown_types" in hb2["indexer"])

# protocol: engine_strings from engine_strings()
pb = {"source": "minepoa_release_and_client_files", "rows": []}
out_p = V2.apply_protocol(pb, BY_TYPE)
check("on protocol: same object", out_p is pb)
check("on protocol: engine_strings matches helper", out_p.get("engine_strings") == V2.engine_strings(BY_TYPE))
es = out_p["engine_strings"]
check("on protocol: known/seen/unknown keys", set(es) == {"known", "seen", "unknown"})
check("on protocol: warp in unknown", "warp" in es["unknown"] and "teleport" in es["unknown"])
check("on protocol: transfer recognized not unknown", "transfer" not in es["unknown"] and "transfer" in es["seen"])
check("on protocol: swap-fill recognized", "swap-fill" in es["known"])

# flag on with no rows: keys still present, empty where nothing seen
check("on health: empty rows -> []", V2.apply_health({}, None)["indexer"]["unknown_types"] == [])
check("on protocol: empty rows -> empty seen/unknown",
      V2.apply_protocol({}, None)["engine_strings"]["seen"] == [] and V2.apply_protocol({}, None)["engine_strings"]["unknown"] == [])

os.environ.pop("POASCAN_SWAP_V2", None)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
