"""WS36 item 4, behind POASCAN_WS36_R16_FIXES: the shared local balance selector (accountlive.choose_balance) picks the
newest valid same-current-segment value between the explorer-derived balance and the cached /api/account document,
preserving a real zero and ignoring a warming, mismatched-address or wrong-segment account. And the Fast index frozen
guard runs under the WS36 flag (no fly.toml change) and detects a frozen index from the age of its own synced_at as well
as from observed changes, so detection works immediately after a restart.

Pure: no server, no network. accountlive.choose_balance and fastindex._frozen are driven with built state. Run:
python3 tools/r16_balance_test.py"""
import os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r16bal.db"))
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
os.environ.pop("POASCAN_FX_FROZEN_GUARD", None)

from poascan import accountlive as AL, fastindex as FX

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

A = "poa1" + "q" * 38
CUR = 2   # pretend segment 2 is current for these pure checks

def acc(balance, height=None, tail_ts=None, warming=False, stale=False, addr=A):
    as_of = None
    if height is not None or tail_ts is not None:
        as_of = {"height": height, "tail_ts": tail_ts, "push_seq": None, "live": False}
    return {"addr": addr, "balance": balance, "balance_n": None, "as_of": as_of,
            "as_of_ts": tail_ts, "source": "account", "stale": stale, "warming": warming}

# ---------------- the live F-12 bug: stale explorer 8183 + account 3968163 -> account wins ----------------
ch = AL.choose_balance(A, acc("3968163.385000", height=44010, tail_ts=2000), 2000,
                       "8183.385000", 44000, 1000, CUR, CUR)
check("account with higher checkpoint wins", ch["use"] and ch["balance"] == "3968163.385000" and ch["checkpoint"] == 44010)

# ---------------- real zero is preserved (a 0.000000 account balance is a valid value) ----------------
ch = AL.choose_balance(A, acc("0.000000", height=44010, tail_ts=2000), 2000, "5.000000", 44000, 1000, CUR, CUR)
check("real zero account balance is used when newer", ch["use"] and ch["balance"] == "0.000000")

# ---------------- explorer newer by checkpoint: keep explorer ----------------
ch = AL.choose_balance(A, acc("1.000000", height=43000, tail_ts=1000), 1000, "2.000000", 44000, 2000, CUR, CUR)
check("explorer higher checkpoint keeps explorer", ch["use"] is False)

# ---------------- no checkpoints: newer timestamp wins ----------------
ch = AL.choose_balance(A, acc("9.000000", tail_ts=5000), 5000, "1.000000", None, 1000, CUR, CUR)
check("account newer ts wins when no checkpoints", ch["use"] and ch["balance"] == "9.000000")
ch = AL.choose_balance(A, acc("9.000000", tail_ts=500), 500, "1.000000", None, 1000, CUR, CUR)
check("account older ts loses when no checkpoints", ch["use"] is False)

# ---------------- ignore warming / mismatched address / missing balance ----------------
check("warming account ignored", AL.choose_balance(A, acc("9.0", tail_ts=9000, warming=True), 9000, "1.0", None, 1, CUR, CUR)["use"] is False)
check("mismatched address ignored", AL.choose_balance(A, acc("9.0", tail_ts=9000, addr="poa1" + "z" * 38), 9000, "1.0", None, 1, CUR, CUR)["use"] is False)
check("missing account balance ignored", AL.choose_balance(A, acc(None, tail_ts=9000), 9000, "1.0", None, 1, CUR, CUR)["use"] is False)
check("no account doc ignored", AL.choose_balance(A, None, None, "1.0", None, 1, CUR, CUR)["use"] is False)

# ---------------- explorer on an earlier segment: current-segment account wins ----------------
ch = AL.choose_balance(A, acc("7.000000", tail_ts=1), 1, "1.000000", None, 9999, 1, CUR)   # exp_segment 1 != current 2
check("earlier-segment explorer yields to current account", ch["use"] and ch["balance"] == "7.000000")

# ---------------- explorer has no balance: account fills it (stale-not-null) ----------------
ch = AL.choose_balance(A, acc("3.000000", tail_ts=1), 1, None, None, None, None, CUR)
check("account fills a missing explorer balance", ch["use"] and ch["balance"] == "3.000000")

# ================= Fast index frozen guard under WS36 =================
def frozen(now, st, r16):
    if r16: os.environ["POASCAN_WS36_R16_FIXES"] = "1"
    else: os.environ.pop("POASCAN_WS36_R16_FIXES", None)
    return FX._frozen(now, dict(st))

OK_NOW = 1000000
# guard OFF (WS36 off, env guard off): never frozen, byte-identical
check("guard off -> never frozen", frozen(OK_NOW, {"synced_at": 1, "ok_at": OK_NOW, "synced_moved_at": 1, "newest_tx_ts": 1}, False)[0] is False)

# WS36 on: synced_at old by more than FROZEN_S while overview answers -> Paused, even with synced_moved_at just reseeded
st = {"synced_at": OK_NOW - FX.FROZEN_S - 10, "ok_at": OK_NOW, "synced_moved_at": OK_NOW, "newest_tx_ts": OK_NOW - FX.FROZEN_S - 10}
check("WS36 detects frozen from synced_at age after restart", frozen(OK_NOW, st, True)[0] is True)

# WS36 on: synced_at recent -> not frozen
st2 = {"synced_at": OK_NOW - 10, "ok_at": OK_NOW, "synced_moved_at": OK_NOW, "newest_tx_ts": OK_NOW - 10}
check("WS36 recent synced_at is not frozen", frozen(OK_NOW, st2, True)[0] is False)

# WS36 on but overview itself stale (ok_at old) -> Down, not Paused
st3 = {"synced_at": OK_NOW - FX.FROZEN_S - 10, "ok_at": OK_NOW - max(FX.FROZEN_S, FX.SYNC_S * 2) - 10, "synced_moved_at": 1, "newest_tx_ts": 1}
check("WS36 stale overview is not frozen (Down)", frozen(OK_NOW, st3, True)[0] is False)

os.environ.pop("POASCAN_WS36_R16_FIXES", None)
print(("FAILED " + ", ".join(fails)) if fails else "all r16 balance/frozen checks passed")
sys.exit(1 if fails else 0)
