"""Dec 9 2026 follow-up: Network read row wording, empty Pay on Fail rows, established_* on REST /api/v1/address.
Usage: python3 tools/followup_1209_test.py"""
import os, re, sys, tempfile
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")); sys.path.insert(0, ROOT)
os.environ.setdefault("POASCAN_DB", os.path.join(tempfile.mkdtemp(), "t.db")); os.environ.setdefault("POASCAN_INDEXER", "0")
from poascan import db; db.init()
from poascan import netfacts as NF, receipts as RC
FAILS = []
def check(n, ok, d=""):
    print(("ok   " if ok else "FAIL ") + n + ((" :: " + str(d)[:300]) if d and not ok else ""))
    ok or FAILS.append(n)

src = open(os.path.join(ROOT, "poascan", "receipts.py"), encoding="utf-8").read()
seg = src[src.index("def _graded_cells"):src.index("def graded_table")]
check("Graded Pay: no lone dot on Fail or expired rows", 'pay = ""' in seg and "·</span>'" not in seg)
v = open(os.path.join(ROOT, "poascan", "views.py"), encoding="utf-8").read()
check("card no longer labels a row Established (authoritative)", "Established (authoritative)" not in open(os.path.join(ROOT, "poascan", "netfacts.py"), encoding="utf-8").read().split("return")[-1])
sv = open(os.path.join(ROOT, "poascan", "server.py"), encoding="utf-8").read()
check("REST /api/v1/address adds the established_* fields", "**_estab_until(a)" in sv and "def _estab_until" in sv)
from poascan import server as SV
x = SV._estab_until("poa1NotAnAgent")
check("_estab_until never raises and names the fields", set(x) <= {"established_expires_epoch_est", "established_expires_closes_left", "established_expires_ts_est", "established_expires_basis", "established_until_epoch", "established_warn", "established_warn_closes"} and len(x) == 7, x)
print("all ok" if not FAILS else f"{len(FAILS)} failure(s)"); sys.exit(1 if FAILS else 0)
