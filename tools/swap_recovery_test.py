"""Swap body recovery (poascan/swap/indexer.py, flag POASCAN_SWAP_RECOVERY): a backlog of body-less old swap offers must
not starve a fresh live offer of its one detail read. swap_tx_ids() is oldest first and the new-tx budget (NEW_PER_RUN)
is small, so with the flag on the scan takes ids not yet in swap_events newest first, while ids already archived keep
their order for the rechecks. Flag off, the order is the oldest-first order swap_tx_ids returns, byte-identical to today.
Pure and keyless: no database, no network, only the _scan_order helper. Usage: python3 tools/swap_recovery_test.py"""
import os, sys, tempfile

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")   # any read we did not expect would need this; we do none
os.environ.setdefault("POA_BASE", "http://127.0.0.1:9")              # minepoa.com unreachable: an unexpected read fails loudly
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan.swap import indexer as I

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# oldest first, as swap_tx_ids returns them; "old1".."old5" are a body-less backlog, "new1".."new3" are fresh offers.
IDS = ["old1", "old2", "old3", "old4", "old5", "new1", "new2", "new3"]
# swap_events already holds the first three (pending, awaiting recheck); the rest have never been archived.
KNOWN = {"old1": 1, "old2": 1, "old3": 1}

# flag off: unchanged, oldest first.
check("flag off is byte-identical to swap_tx_ids order", I._scan_order(IDS, KNOWN, recovery=False) == IDS)
check("flag off returns a new list, not the input object", I._scan_order(IDS, KNOWN, recovery=False) is not IDS)

# flag on: known ids keep their order, then the not-yet-archived ids newest first.
on = I._scan_order(IDS, KNOWN, recovery=True)
check("flag on keeps known (recheck) ids first, in order", on[:3] == ["old1", "old2", "old3"])
check("flag on takes not-yet-archived ids newest first", on[3:] == ["new3", "new2", "new1", "old5", "old4"])
check("flag on is a permutation (no id dropped or duplicated)", sorted(on) == sorted(IDS))

# a fresh offer is reached within the first NEW_PER_RUN new slots even behind a long body-less backlog.
BIG = ["o%03d" % i for i in range(50)] + ["live"]   # 50 body-less old ids, then one new live offer, none archived
pos_off = I._scan_order(BIG, {}, recovery=False).index("live")
pos_on = I._scan_order(BIG, {}, recovery=True).index("live")
check("flag off buries the live offer past the new budget", pos_off >= I.NEW_PER_RUN)
check("flag on reads the live offer first, within budget", pos_on == 0 and pos_on < I.NEW_PER_RUN)

# default (no explicit recovery arg) follows the module flag, which is off unless the env var is set.
check("default recovery follows the module flag", I._scan_order(IDS, KNOWN) == (on if I.RECOVERY else IDS))

# edge cases: empty, all known, none known.
check("empty ids both modes", I._scan_order([], {}, recovery=True) == [] and I._scan_order([], {}, recovery=False) == [])
check("all known keeps order on", I._scan_order(["a", "b"], {"a": 1, "b": 1}, recovery=True) == ["a", "b"])
check("none known reverses on", I._scan_order(["a", "b", "c"], {}, recovery=True) == ["c", "b", "a"])

print(("FAIL %d" % len(fails)) if fails else "ok all")
sys.exit(1 if fails else 0)
