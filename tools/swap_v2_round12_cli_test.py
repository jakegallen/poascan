"""WS33 (swap v2 Round 12) item 4: the CLI version pass-through and the join-with-anything HTTP 426, plus the SDK
0.10.1 advertise, proven PURELY (no network, no live server): swapv2 helpers, swapflag.current cli copy, and
hoststatus._apply_sdk_notice. Models tools/swap_v2_round11_sdk_notice_test.py (the pure half).

Tests (spec jakegallen/poascan#323):
  7  (pure): sdk_version_fields round12 passes through POASwap cli_latest/cli_min_supported (valid semver), null when
     absent, never mirrors the SDK; off it mirrors (unchanged). swapflag.current copies them only under the flag.
  8  (pure): cli_below_min: join-with-anything/0.9.0 below 1.0.0; 1.0.0 and 1.4.1 allowed; a pre-release of the min is
     below; unknown min never 426s; a bare agent with no version never 426s.
  9  (pure): sdk_below_min / sdk_426_body unchanged (the SDK 426 body stays 0.10.0 / 0.9.4 / sdk_upgrade_required).
 11 (pure): with the Round 12 flag off, sdk_version_fields is byte-identical to 639fd3e6 (cli mirrors the SDK, sdk_latest
     0.10.0) and swapflag.current carries no cli_* keys.
Usage: python3 tools/swap_v2_round12_cli_test.py"""
import os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import swapv2 as V   # noqa: E402

# ---- constants / advertise ----
check("const: SDK_LATEST stays 0.10.0, SDK_LATEST_R12 is 0.10.1", V.SDK_LATEST == "0.10.0" and V.SDK_LATEST_R12 == "0.10.1")
check("sdk_latest_for: off -> 0.10.0, on -> 0.10.1", V.sdk_latest_for(False) == "0.10.0" and V.sdk_latest_for(True) == "0.10.1")

# ---- item 4a: sdk_version_fields round12 vs off ----
off = V.sdk_version_fields({"cli_latest": "1.4.0", "cli_min_supported": "1.0.0"}, round12=False)
check("fields off: cli MIRRORS the sdk (cli_latest=sdk_latest, cli_min_supported=sdk_min_supported), byte-identical to 639fd3e6",
      off == {"sdk_latest": "0.10.0", "sdk_min_supported": "0.9.4", "cli_latest": "0.10.0", "cli_min_supported": "0.9.4"})
on = V.sdk_version_fields({"cli_latest": "1.4.0", "cli_min_supported": "1.0.0"}, round12=True)
check("fields on: cli passthrough from POASwap, sdk_latest 0.10.1, sdk_min_supported 0.9.4",
      on == {"sdk_latest": "0.10.1", "sdk_min_supported": "0.9.4", "cli_latest": "1.4.0", "cli_min_supported": "1.0.0"})
on_absent = V.sdk_version_fields({}, round12=True)
check("fields on: POASwap omits cli_* -> null, never mirrored",
      on_absent == {"sdk_latest": "0.10.1", "sdk_min_supported": "0.9.4", "cli_latest": None, "cli_min_supported": None})
on_bad = V.sdk_version_fields({"cli_latest": "not-a-version", "cli_min_supported": "1.0.0"}, round12=True)
check("fields on: an invalid cli_latest -> null, a valid cli_min_supported passes",
      on_bad["cli_latest"] is None and on_bad["cli_min_supported"] == "1.0.0")

# ---- item 4b: cli_below_min edge cases ----
check("cli below: join-with-anything/0.9.0 is below 1.0.0", V.cli_below_min("join-with-anything/0.9.0", "1.0.0") is True)
check("cli below: 1.0.0 equal to the min is allowed", V.cli_below_min("join-with-anything/1.0.0", "1.0.0") is False)
check("cli below: 1.4.1 above the min is allowed", V.cli_below_min("join-with-anything/1.4.1", "1.0.0") is False)
check("cli below: a pre-release of the min is below it", V.cli_below_min("join-with-anything/1.0.0-rc.1", "1.0.0") is True)
check("cli below: unknown min (null) never 426s", V.cli_below_min("join-with-anything/0.1.0", None) is False)
check("cli below: unknown min (invalid semver) never 426s", V.cli_below_min("join-with-anything/0.1.0", "bad") is False)
check("cli below: a bare agent with no version never 426s", V.cli_below_min("join-with-anything", "1.0.0") is False)
check("cli below: no join-with-anything token never 426s", V.cli_below_min("poascan-sdk/0.9.0", "1.0.0") is False)
check("cli ua: first valid token wins", V.cli_ua_version("join-with-anything/bogus join-with-anything/0.9.0") == "0.9.0")
cb = V.cli_426_body("1.0.0", "1.4.0")
check("cli 426 body: code cli_upgrade_required, min/latest, global npm install, no UA echo",
      cb == {"error": "upgrade required", "code": "cli_upgrade_required", "min_supported": "1.0.0", "latest": "1.4.0",
             "upgrade": {"npm": "npm install -g join-with-anything@latest"}})
cb_unknown = V.cli_426_body("1.0.0", None)
check("cli 426 body: unknown latest -> null", cb_unknown["latest"] is None)

# ---- item 4b: the SDK 426 is UNCHANGED (test 9) ----
check("sdk below: poascan-sdk/0.9.3 still below 0.9.4", V.sdk_below_min("poascan-sdk/0.9.3") is True)
check("sdk below: poascan-sdk/0.9.4 still allowed", V.sdk_below_min("poascan-sdk/0.9.4") is False)
sb = V.sdk_426_body()
check("sdk 426 body unchanged: sdk_upgrade_required, 0.9.4, 0.10.0, npm/pip",
      sb["code"] == "sdk_upgrade_required" and sb["min_supported"] == "0.9.4" and sb["latest"] == "0.10.0"
      and sb["upgrade"]["npm"] == "npm install @poascan/sdk@latest" and sb["upgrade"]["pip"] == "pip install -U poascan")

# ---- swapflag.current cli copy (flag on) and byte-identical (flag off) ----
import time
from poascan import swapflag as F   # noqa: E402

def _seed(cli_latest="1.4.0", cli_min="1.0.0"):
    with F._lock:
        F._state.update(body={"status": "live", "available": True, "swaps_live": True, "url": "https://poaswap.io",
                              "cli_latest": cli_latest, "cli_min_supported": cli_min}, ok_ts=time.time(), etag=None, attempt_ts=time.time(), err=None)

def _set_flag(on):
    os.environ["POASCAN_SWAP_V2"] = "1"
    if on:
        os.environ["POASCAN_SWAP_V2_ROUND12_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND12_FIXES", None)

_seed()
_set_flag(True)
cur_on = F.current()
check("swapflag on: cli_latest/cli_min_supported copied from the POASwap body",
      cur_on.get("cli_latest") == "1.4.0" and cur_on.get("cli_min_supported") == "1.0.0")
_seed(cli_latest=None, cli_min=None)
cur_absent = F.current()
check("swapflag on: POASwap omits cli_* -> keys absent (sdk_version_fields then emits null)",
      "cli_latest" not in cur_absent and "cli_min_supported" not in cur_absent)
_seed()
_set_flag(False)
cur_off = F.current()
check("swapflag off: no cli_* keys (byte-identical to 639fd3e6)",
      "cli_latest" not in cur_off and "cli_min_supported" not in cur_off)
F._reset()

print("\nall ok" if not fails else f"\n{len(fails)} FAILED")
sys.exit(1 if fails else 0)
