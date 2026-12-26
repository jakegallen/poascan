"""WS36 item 3, behind POASCAN_WS36_R16_FIXES and under the live WS35 flag POASCAN_R15_MM_AND_INDEXING: the light
address route must not let the WS35 in-memory copy overwrite the /api/account balance the light payload folded in. The
F-12 bug returned the stale explorer balance (8183.385000) next to a fresh account balance (3968163.385000). With the
WS36 flag on the account balance wins; flag off the route is byte-identical to 708afa43 (the stale WS35 copy stands).

No network: AL.payload, V.addr_cached_copy, V.address_balance and accountlive.cached_copy are stubbed to the F-12
values, so the real server route plus views.balance_with_account plus accountlive.choose_balance decide the ordering.
Run: python3 tools/ws35_light_fold_test.py"""
import os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws35fold.db"), POA_BASE="http://127.0.0.1:9")
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)

from poascan import db
db.init()
import poascan.server as SV
from poascan import views as V, addrlight as AL, accountlive as ACC, segments as SG

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

A = "poa1" + "q" * 38
CUR = SG.CURRENT
STALE = "8183.385000"      # the WS35 in-memory explorer copy (lower checkpoint)
FRESH = "3968163.385000"   # the fresh /api/account balance (higher checkpoint)

def acc_doc(bal, cp):
    return {"addr": A, "balance": bal, "balance_n": None,
            "as_of": {"height": cp, "tail_ts": 2000, "push_seq": None, "live": False},
            "as_of_ts": 2000, "source": "account", "stale": False, "warming": False}

# Stubs isolate the route's fold ordering from segments/networks/DB internals; balance_with_account + choose_balance run for real.
_orig = {}
def patch(mod, name, fn):
    _orig[(mod, name)] = getattr(mod, name); setattr(mod, name, fn)
def unpatch():
    for (mod, name), fn in _orig.items(): setattr(mod, name, fn)

# The light payload (item 4) already folded the fresh account balance in.
patch(AL, "payload", lambda a, reason="cache": dict(address=a, balance=FRESH, balance_as_of=2000, balance_source="account",
                                                    spendable_est=None, locked_est=None, source="account", served="light"))
# A newer-looking in-memory copy exists, so the WS35 block runs; its balance is the stale explorer copy.
patch(V, "addr_cached_copy", lambda a: ({"balance": STALE}, 1500))
patch(V, "address_balance", lambda a, d=None, at=None, acc=None: dict(balance=STALE, as_of=1000, source="explorer/address",
                                                                      stale=True, as_of_checkpoint=44000, segment=CUR))
# balance_with_account reads this cached account document: fresh, higher checkpoint, so it wins.
patch(ACC, "cached_copy", lambda a: (acc_doc(FRESH, 44010), 2000))

def call():
    AL.enter_light()
    try:
        obj, _ = SV.api("/api/address/" + A, {})
        return obj
    finally:
        AL.exit_light()

# ---- WS35 on + WS36 on: the folded account balance is kept, not overwritten by the stale WS35 copy ----
os.environ["POASCAN_R15_MM_AND_INDEXING"] = "1"; os.environ["POASCAN_WS36_R16_FIXES"] = "1"
row = call()
check("WS35+WS36 on: light route keeps the folded account balance (not the stale WS35 copy)", row.get("balance") == FRESH)
check("WS35+WS36 on: balance_source reflects the account, not explorer", row.get("balance_source") == "account")

# ---- WS35 on, WS36 off: byte-identical to 708afa43 (balance_with_account is a no-op; the WS35 copy stands) ----
os.environ.pop("POASCAN_WS36_R16_FIXES", None)
row = call()
check("WS36 off: the WS35 in-memory copy stands, no fold (byte-identical)", row.get("balance") == STALE)
check("WS36 off: balance_source is the explorer copy", row.get("balance_source") == "explorer/address")

unpatch()
os.environ.pop("POASCAN_R15_MM_AND_INDEXING", None)
print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
