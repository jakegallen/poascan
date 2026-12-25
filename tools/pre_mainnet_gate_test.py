"""WS34 (pre-mainnet hardening) item 6 (the 426 gate: IGNORECASE UA, dynamic 0.10.2 advertised latest) and item 8
(status never says state "available" while available is false), behind POASCAN_PRE_MAINNET_HARDENING. No network: the
pure helpers are called directly. Models tools/swap_v2_round12_cli_test.py.

Tests (spec jakegallen/poascan#323):
  1. Flag on: an upper-case poascan-sdk / join-with-anything product token is matched (IGNORECASE), so it 426s like its
     lower-case form; flag off it is case sensitive (not matched), byte-identical to 405cd558.
  2. sdk_latest_for(hardening=True) and sdk_version_fields(hardening=True) advertise 0.10.2; sdk_426_body(latest) uses it.
  3. Flag on: _apply_status_consistency never leaves state "available" when available is false (paused -> "paused",
     else "upgrading"); flag off leaves the Round 10 state untouched.
Usage: python3 tools/pre_mainnet_gate_test.py"""
import os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import swapv2 as V2   # noqa: E402
from poascan.swap import hoststatus as HS   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# ---------- item 6: IGNORECASE UA under the hardening flag ----------
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
check("flag off: lower-case poascan-sdk/0.9.3 is below the min (always matched)",
      V2.sdk_below_min("poascan-sdk/0.9.3") is True)
check("flag off: UPPER-CASE POASCAN-SDK/0.9.3 is NOT matched (case sensitive), byte-identical",
      V2.sdk_below_min("POASCAN-SDK/0.9.3") is False)
check("flag off: UPPER-CASE JOIN-WITH-ANYTHING/0.9.0 is NOT matched for the CLI gate",
      V2.cli_below_min("JOIN-WITH-ANYTHING/0.9.0", "1.0.0") is False)

os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
check("flag on: UPPER-CASE POASCAN-SDK/0.9.3 is now matched and below the min (426)",
      V2.sdk_below_min("POASCAN-SDK/0.9.3") is True)
check("flag on: mixed-case Poascan-Sdk/0.9.4 equals the min, allowed (not below)",
      V2.sdk_below_min("Poascan-Sdk/0.9.4") is False)
check("flag on: UPPER-CASE JOIN-WITH-ANYTHING/0.9.0 below min 1.0.0 is matched (426)",
      V2.cli_below_min("JOIN-WITH-ANYTHING/0.9.0", "1.0.0") is True)
check("flag on: lower-case join-with-anything/1.0.0 equal to the min is allowed",
      V2.cli_below_min("join-with-anything/1.0.0", "1.0.0") is False)

# ---------- item 6: the advertised latest is 0.10.2 with the hardening flag ----------
check("sdk_latest_for(hardening=True) is 0.10.2", V2.sdk_latest_for(True, True) == "0.10.2")
check("sdk_latest_for(round12=True) stays 0.10.1 without hardening", V2.sdk_latest_for(True, False) == "0.10.1")
check("sdk_latest_for() stays 0.10.0 by default", V2.sdk_latest_for() == "0.10.0")
check("sdk_426_body() default latest is 0.10.0 (flag-off 426 byte-identical)",
      V2.sdk_426_body()["latest"] == "0.10.0")
check("sdk_426_body(0.10.2) advertises 0.10.2", V2.sdk_426_body("0.10.2")["latest"] == "0.10.2")
vf = V2.sdk_version_fields({}, round12=True, hardening=True)
check("sdk_version_fields(hardening=True) sets sdk_latest 0.10.2", vf["sdk_latest"] == "0.10.2")
vf0 = V2.sdk_version_fields({}, round12=True, hardening=False)
check("sdk_version_fields(hardening=False) stays 0.10.1 (round12)", vf0["sdk_latest"] == "0.10.1")

# ---------- item 8: status state never "available" while available is false ----------
# flag off: the Round 10 v1_off polish stands (state untouched)
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
b_off = {"state": "available", "available": False, "status": "paused"}
HS._apply_status_consistency(b_off, "paused")
check("flag off: state left as 'available' (Round 10 behavior, byte-identical)", b_off["state"] == "available")

os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
b1 = {"state": "available", "available": False, "status": "paused"}
HS._apply_status_consistency(b1, "paused")
check("flag on: available false + paused flag -> state 'paused', never 'available'", b1["state"] == "paused")
b2 = {"state": "available", "available": False, "status": "unknown"}
HS._apply_status_consistency(b2, None)
check("flag on: available false + not paused -> state 'upgrading'", b2["state"] == "upgrading")
b3 = {"state": "available", "available": True, "status": "live"}
HS._apply_status_consistency(b3, None)
check("flag on: available true -> state unchanged", b3["state"] == "available")

# ---------- Addendum 1 D: POASCAN_CLI_LATEST / POASCAN_CLI_MIN_SUPPORTED env overrides ----------
for k in ("POASCAN_CLI_LATEST", "POASCAN_CLI_MIN_SUPPORTED"):
    os.environ.pop(k, None)
PASS = {"cli_latest": "1.4.1", "cli_min_supported": "1.0.0"}

# flag off: envs ignored, passthrough stands
os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
os.environ["POASCAN_CLI_LATEST"] = "1.4.2"
check("D flag off: env ignored, passthrough 1.4.1 stands", V2.cli_versions_for(PASS, False) == ("1.4.1", "1.0.0"))

os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
check("D: override 1.4.2 above passthrough 1.4.1 -> 1.4.2", V2.cli_versions_for(PASS, True)[0] == "1.4.2")
os.environ["POASCAN_CLI_LATEST"] = "1.4.1"
check("D: override 1.4.1 below passthrough 1.4.2 -> keeps 1.4.2 (never below passthrough)",
      V2.cli_versions_for({"cli_latest": "1.4.2", "cli_min_supported": "1.0.0"}, True)[0] == "1.4.2")
os.environ["POASCAN_CLI_LATEST"] = "not-a-semver"
check("D: an invalid override is ignored, passthrough stands", V2.cli_versions_for(PASS, True)[0] == "1.4.1")
os.environ.pop("POASCAN_CLI_LATEST", None)
check("D: no env, passthrough unchanged", V2.cli_versions_for(PASS, True) == ("1.4.1", "1.0.0"))
# min override capped at the effective latest
os.environ["POASCAN_CLI_LATEST"] = "1.4.2"
os.environ["POASCAN_CLI_MIN_SUPPORTED"] = "1.4.0"
check("D: min override 1.4.0 (<= latest 1.4.2) applied", V2.cli_versions_for(PASS, True) == ("1.4.2", "1.4.0"))
os.environ["POASCAN_CLI_MIN_SUPPORTED"] = "2.0.0"
check("D: min override above the effective latest is ignored", V2.cli_versions_for(PASS, True)[1] == "1.0.0")
# the status body cli field follows the override under the flag
os.environ["POASCAN_CLI_MIN_SUPPORTED"] = "1.4.0"
vfd = V2.sdk_version_fields(PASS, round12=True, hardening=True)
check("D: sdk_version_fields cli_latest follows the override (1.4.2)", vfd["cli_latest"] == "1.4.2")
check("D: sdk_version_fields cli_min_supported follows the override (1.4.0)", vfd["cli_min_supported"] == "1.4.0")
for k in ("POASCAN_CLI_LATEST", "POASCAN_CLI_MIN_SUPPORTED"):
    os.environ.pop(k, None)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
