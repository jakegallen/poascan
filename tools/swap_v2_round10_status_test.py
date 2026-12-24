"""WS29 swap v2 Round 10 item 1 (poascan issue 323 workstream 29): the additive v2_write_ok / v2_take_ok gate on
GET /api/v1/swaps/status, the fallback formula, and the v1_off state polish. Flag POASCAN_SWAP_V2_ROUND10_FIXES (gated
under POASCAN_SWAP_V2). No network, no database: the pure gate (swapv2.v2_status_gate) and the status body builder
(swap.hoststatus.render) are both exercised with synthetic facts.

Covers (poascan #323 comment 2026-12-24 "Tests" 1 to 5):
  1  POASwap v2_write_ok true, v2_take_ok true, status paused, code v1_off, local write_ok true: v2_write_ok true,
     v2_take_ok true, v2_basis poaswap, state not "unknown".
  2  same but POASwap v2_take_ok false: v2_take_ok false.
  3  no new fields, code v1_off, swaps_live true, write_ok true, take_paused.paused false: both true, v2_basis fallback.
  4  fallback, status paused with no v1_off code: both false; flag expired: both false; local write_ok false: v2_write_ok false.
  5  join_stale true, write_stale false: v2_write_ok unaffected.

Run: python3 tools/swap_v2_round10_status_test.py"""
import os, sys, time

os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)

from poascan import swapv2 as V2
from poascan.swap import hoststatus as HS

NOW = int(time.time())

# ---------------- flag gate ----------------
check("round10_on: off when neither flag set", not V2.round10_on())
os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
check("round10_on: still off without POASCAN_SWAP_V2", not V2.round10_on())
os.environ["POASCAN_SWAP_V2"] = "1"
check("round10_on: on when both flags set", V2.round10_on())
os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "x"
check("round10_on: exact-string only", not V2.round10_on())
os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"

# ---------------- pure gate (swapv2.v2_status_gate) ----------------
# 1: POASwap sent both booleans true, basis poaswap, local write_ok true
g = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=True), True)
check("1: v2_write_ok true (poaswap basis, write_ok true)", g["v2_write_ok"] is True)
check("1: v2_take_ok true", g["v2_take_ok"] is True)
check("1: v2_basis poaswap", g["v2_basis"] == "poaswap")
# 1b: local write_ok false ANDs v2_write_ok to false even when POASwap says true
g1b = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=True), False)
check("1b: a down/stale local write probe forces v2_write_ok false", g1b["v2_write_ok"] is False and g1b["v2_basis"] == "poaswap")

# 2: POASwap v2_take_ok false
g2 = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=False), True)
check("2: v2_take_ok false when POASwap sends it false", g2["v2_write_ok"] is True and g2["v2_take_ok"] is False)

# 3: no new fields -> fallback; code v1_off, swaps_live true, take_paused false, write_ok true
g3 = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", swaps_live=True, take_paused=False), True)
check("3: fallback v2_write_ok true (v1_off launch pause, swaps_live, write_ok)", g3["v2_write_ok"] is True)
check("3: fallback v2_take_ok true (take not paused)", g3["v2_take_ok"] is True)
check("3: v2_basis fallback", g3["v2_basis"] == "fallback")
# 3b: a string/null v2_write_ok is ignored -> fallback used
g3b = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", swaps_live=True, take_paused=False, v2_write_ok="yes", v2_take_ok=None), True)
check("3b: a non-bool POASwap v2_write_ok is ignored, fallback used", g3b["v2_basis"] == "fallback" and g3b["v2_write_ok"] is True)
# 3c: take_paused true -> take false, write still true
g3c = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="v1_off", swaps_live=True, take_paused=True), True)
check("3c: fallback take_paused true -> v2_take_ok false, v2_write_ok true", g3c["v2_write_ok"] is True and g3c["v2_take_ok"] is False)
# 3d: status live (not paused) also qualifies the fallback
g3d = V2.v2_status_gate(dict(basis="poaswap", status="live", swaps_live=True, take_paused=False), True)
check("3d: fallback v2_write_ok true when status live", g3d["v2_write_ok"] is True and g3d["v2_basis"] == "fallback")

# 4: paused with no v1_off code -> both false
g4a = V2.v2_status_gate(dict(basis="poaswap", status="paused", code="book_stale", swaps_live=True), True)
check("4a: a plain paused (no v1_off) reads both false", g4a["v2_write_ok"] is False and g4a["v2_take_ok"] is False)
# flag expired -> both false
g4b = V2.v2_status_gate(dict(basis="expired", status="unknown"), True)
check("4b: an expired flag basis reads both false", g4b["v2_write_ok"] is False and g4b["v2_take_ok"] is False)
# fallback basis (POASwap not reached) -> both false
g4c = V2.v2_status_gate(dict(basis="fallback", status="live", swaps_live=True), True)
check("4c: a fallback flag basis reads both false (never reached since boot)", g4c["v2_write_ok"] is False)
# coming_soon -> both false
g4d = V2.v2_status_gate(dict(basis="poaswap", status="coming_soon", swaps_live=False), True)
check("4d: coming_soon reads both false", g4d["v2_write_ok"] is False and g4d["v2_take_ok"] is False)
# local write_ok false -> v2_write_ok false (fallback)
g4e = V2.v2_status_gate(dict(basis="poaswap", status="live", swaps_live=True, take_paused=False), False)
check("4e: local write_ok false forces v2_write_ok false (fallback)", g4e["v2_write_ok"] is False and g4e["v2_take_ok"] is False)

# ---------------- render: state polish + field emission + flag off ----------------
def facts(flag_status, flag_basis, gate, write_kind="OK", join_ts=None):
    r = lambda k, ts=NOW: {"kind": k, "ts": ts}
    return dict(join_route=r("OK", join_ts if join_ts is not None else NOW), notices=r("OK"), maintenance=r("OK"),
                writes={"swap_offer": {"kind": write_kind, "ts": NOW, "probe": "open" if write_kind == "OK" else "down"}},
                flag_status=flag_status, flag_basis=flag_basis, flag_gate=gate, halted_routes=[])

def render(f):
    return HS.render(f, {}, NOW, NOW)

# 1 (render): v1_off pause, healthy writes -> state available (not unknown), fields present
b1 = render(facts("paused", "poaswap", dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=True)))
check("1(render): state is 'available' not 'unknown' (v1_off pause, healthy writes)", b1["state"] == "available")
check("1(render): v2_write_ok/v2_take_ok true, v2_basis poaswap", b1["v2_write_ok"] is True and b1["v2_take_ok"] is True and b1["v2_basis"] == "poaswap")
check("1(render): v2_gate names the fields", b1["v2_gate"] == {"list": "v2_write_ok", "take": "v2_take_ok"})
check("1(render): status/available/message untouched (status paused stays via extra, available false)", b1["available"] is False)

# 2 (render): take false
b2 = render(facts("paused", "poaswap", dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=False)))
check("2(render): v2_take_ok false, v2_write_ok true", b2["v2_write_ok"] is True and b2["v2_take_ok"] is False)

# 4 (render): a real DOWN write route keeps today's state (not forced available), v2_write_ok false
b4 = render(facts("paused", "poaswap", dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=True), write_kind="DOWN"))
check("4(render): a DOWN write route forces v2_write_ok false", b4["v2_write_ok"] is False)
check("4(render): a DOWN write route keeps state upgrading (not polished to available)", b4["state"] == "upgrading")

# 5 (render): join route stale, write fresh -> v2_write_ok unaffected, write_stale false, join_stale true
b5 = render(facts("live", "poaswap", dict(basis="poaswap", status="live", v2_write_ok=True, v2_take_ok=True), join_ts=NOW - HS.JOIN_STALE_S - 100))
check("5(render): join_stale true but write_stale false", b5["join_stale"] is True and b5["write_stale"] is False)
check("5(render): v2_write_ok unaffected by a stale join read", b5["v2_write_ok"] is True)

# flag off: none of the v2 fields appear, state is the baseline
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"):
    os.environ.pop(k, None)
boff = render(facts("paused", "poaswap", dict(basis="poaswap", status="paused", code="v1_off", v2_write_ok=True, v2_take_ok=True)))
check("flag off: no v2_write_ok / v2_take_ok / v2_basis / v2_gate", not any(k in boff for k in ("v2_write_ok", "v2_take_ok", "v2_basis", "v2_gate")))
check("flag off: a v1_off pause reads state unknown (baseline, no polish)", boff["state"] == "unknown")

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 10 item 1 (status gate) checks passed")
