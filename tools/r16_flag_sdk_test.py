"""WS36 (Round 16 fixes), behind POASCAN_WS36_R16_FIXES: the flag reads on only for the exact string "1", and the
server advertises SDK 0.10.4 (sdk_latest_for / sdk_version_fields, the status sdk_latest field and the X-POA-SDK-Latest
header path) ONLY when the flag is on. Off, the advertised latest stays 0.10.3 under WS35, byte-identical to 708afa43.

Pure: no server, no DB, no network. Run: python3 tools/r16_flag_sdk_test.py"""
import os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.pop("POASCAN_WS36_R16_FIXES", None)

from poascan import swapv2 as V

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# ---------------- the flag: exact "1" only ----------------
for val, want in (("1", True), ("true", False), ("0", False), ("2", False), ("on", False), (" 1", False), ("1 ", False)):
    os.environ["POASCAN_WS36_R16_FIXES"] = val
    check(f"flag {val!r} -> {want}", V.r16_fixes_on() is want)
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
check("flag unset -> False", V.r16_fixes_on() is False)

# ---------------- the constant ----------------
check("SDK_LATEST_R36 is 0.10.4", V.SDK_LATEST_R36 == "0.10.4")

# ---------------- sdk_latest_for priority ----------------
check("r16 wins -> 0.10.4", V.sdk_latest_for(round12=True, hardening=True, r15=True, r16=True) == "0.10.4")
check("r16 off, r15 on -> 0.10.3", V.sdk_latest_for(r15=True, r16=False) == "0.10.3")
check("r16 off, hardening on -> 0.10.2", V.sdk_latest_for(hardening=True) == "0.10.2")
check("r16 off, round12 on -> 0.10.1", V.sdk_latest_for(round12=True) == "0.10.1")
check("all off -> SDK_LATEST", V.sdk_latest_for() == V.SDK_LATEST)

# ---------------- sdk_version_fields ----------------
on = V.sdk_version_fields(round12=True, hardening=True, r15=True, r16=True)
off = V.sdk_version_fields(round12=True, hardening=True, r15=True, r16=False)
check("fields r16 on -> sdk_latest 0.10.4", on["sdk_latest"] == "0.10.4")
check("fields r16 off -> sdk_latest 0.10.3", off["sdk_latest"] == "0.10.3")
check("fields sdk_min_supported unchanged", on["sdk_min_supported"] == V.SDK_MIN_SUPPORTED == off["sdk_min_supported"])

# the default (no flags) is byte-identical to a call without r16 (backward-compatible default arg)
check("default fields unchanged by new r16 arg", V.sdk_version_fields() == dict(sdk_latest=V.SDK_LATEST, sdk_min_supported=V.SDK_MIN_SUPPORTED, cli_latest=V.SDK_LATEST, cli_min_supported=V.SDK_MIN_SUPPORTED))

print(("FAILED " + ", ".join(fails)) if fails else "all r16 flag/sdk checks passed")
sys.exit(1 if fails else 0)
