"""WS31 (swap v2 Round 11) nice-to-have A: poascan/swap/hoststatus.py builds its internal flag_gate with sdk_latest and
sdk_min_supported included (gated under round11_on()), so the POASwap passthrough in swapv2.sdk_version_fields() (used by
_apply_sdk_notice) can use a POASwap-published version when one is present. Behind POASCAN_SWAP_V2_ROUND11_FIXES (gated
under POASCAN_SWAP_V2). No network; a temp database and a monkeypatched host flag stand in for POASwap.

Tests (spec jakegallen/poascan#323, WS31 Round 11 nice-to-have A):
  * Flag on: _facts() carries the POASwap-published sdk_latest / sdk_min_supported in flag_gate, and _apply_sdk_notice
    passes a valid POASwap version through (an invalid one falls back to the POAScan constant).
  * Flag off (Round 10 only): flag_gate omits the two keys (byte-identical to before), so the body keeps the constants.
Usage: python3 tools/swap_v2_round11_flag_gate_test.py"""
import os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r11fg.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
from poascan.swap import hoststatus as HS, market as MK   # noqa: E402
from poascan import swapv2 as V   # noqa: E402

# POASwap publishes a newer sdk_latest and a higher min: POAScan reads them off the flag copy it already holds (no new
# read). A real flag may not carry these; _facts must simply include the keys so a present value can pass through.
_real_flag = MK._flag
MK._flag = lambda: {"status": "live", "basis": "poaswap", "swaps_live": True, "code": None,
                    "v2_write_ok": True, "v2_take_ok": True, "take_paused": None,
                    "sdk_latest": "0.11.0", "sdk_min_supported": "0.9.5"}

def flags(round11):
    os.environ["POASCAN_SWAP_V2"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"   # Round 10 is on in prod
    if round11:
        os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)

try:
    # ---- flag on: flag_gate carries the POASwap versions and the passthrough uses them ----
    flags(True)
    facts = HS._facts(int(time.time()))
    g = facts["flag_gate"] or {}
    check("A: flag on, flag_gate includes sdk_latest from the POASwap flag", g.get("sdk_latest") == "0.11.0")
    check("A: flag on, flag_gate includes sdk_min_supported from the POASwap flag", g.get("sdk_min_supported") == "0.9.5")
    body = {}
    HS._apply_sdk_notice(body, facts)
    check("A: flag on, the POASwap-published sdk_latest passes through to the status body", body.get("sdk_latest") == "0.11.0")
    check("A: flag on, the POASwap-published sdk_min_supported passes through", body.get("sdk_min_supported") == "0.9.5")
    check("A: flag on, cli_* mirror the passed-through sdk values", body.get("cli_latest") == "0.11.0" and body.get("cli_min_supported") == "0.9.5")

    # an invalid POASwap value falls back to the POAScan constant (sdk_version_fields validates semver)
    MK._flag = lambda: {"status": "live", "basis": "poaswap", "swaps_live": True, "sdk_latest": "not-a-version", "sdk_min_supported": "0.9.5"}
    facts2 = HS._facts(int(time.time())); body2 = {}
    HS._apply_sdk_notice(body2, facts2)
    check("A: flag on, an invalid POASwap sdk_latest falls back to the POAScan constant", body2.get("sdk_latest") == V.SDK_LATEST and body2.get("sdk_min_supported") == "0.9.5")

    # ---- flag off (Round 10 only): flag_gate omits the keys, the body keeps the constants (byte-identical) ----
    MK._flag = lambda: {"status": "live", "basis": "poaswap", "swaps_live": True, "sdk_latest": "0.11.0", "sdk_min_supported": "0.9.5"}
    flags(False)
    g_off = HS._facts(int(time.time()))["flag_gate"] or {}
    check("A: flag off, flag_gate omits sdk_latest and sdk_min_supported (byte-identical)",
          "sdk_latest" not in g_off and "sdk_min_supported" not in g_off)
    body_off = {}
    HS._apply_sdk_notice(body_off, {"flag_gate": g_off})   # off -> _apply_sdk_notice is a no-op
    check("A: flag off, _apply_sdk_notice adds nothing", body_off == {})
finally:
    MK._flag = _real_flag
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
        os.environ.pop(k, None)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
