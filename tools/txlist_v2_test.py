"""Tx list resilience helpers (docs/specs/emblem-build-proposal.md workstream 7, POASCAN_TXLIST_V2, off by default).

Pure, in-process, no network and no database. Covers the flag parser (spec rule 3), the single-flight plus per-loop
gap gate (one in-flight read across loops, at most one read per 30 s per loop, no storm on recovery), the two additive
Tx list health fields (behind_s, next_try_at), the fast-index-may-fill decision (only while workstream 2 says not
frozen), and flag parity: the module is not yet wired, so the 146 OpenAPI paths and 63 MCP tools are unchanged whether
POASCAN_TXLIST_V2 is off or on.

Run: python3 tools/txlist_v2_test.py"""
import os, sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
for k in ("POASCAN_TXLIST_V2", "POASCAN_TXLIST_MIN_GAP_S"):
    os.environ.pop(k, None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import txlistv2 as T

# ---------------- flag ----------------
check("POASCAN_TXLIST_V2 defaults off", T.txlist_v2_on() is False)
for v in ("1", "true"):
    os.environ["POASCAN_TXLIST_V2"] = v
    check(f"{v!r} -> on", T.txlist_v2_on() is True)
for v in ("", "0", "off", "false", "no", "on", "yes", "TRUE", "True", "True ", "disabled", "flase", "2"):
    os.environ["POASCAN_TXLIST_V2"] = v
    check(f"{v!r} -> off", T.txlist_v2_on() is False)
os.environ.pop("POASCAN_TXLIST_V2", None)

# ---------------- behind_s ----------------
check("behind_s no tx -> None", T.behind_s(None, now=1000) is None)
check("behind_s non-numeric -> None", T.behind_s("x", now=1000) is None)
check("behind_s bool -> None", T.behind_s(True, now=1000) is None)
check("behind_s normal", T.behind_s(900, now=1000) == 100)
check("behind_s future tx -> 0 (never negative)", T.behind_s(1200, now=1000) == 0)
check("behind_s equal -> 0", T.behind_s(1000, now=1000) == 0)

# ---------------- next_try_at ----------------
check("next_try_at nothing pending -> None", T.next_try_at(now=1000) is None)
check("next_try_at past values ignored -> None", T.next_try_at(explorer_next_at=900, txs_next_at=500, hold_until=800, now=1000) is None)
check("next_try_at hold only", T.next_try_at(hold_until=1100, now=1000) == 1100)
check("next_try_at one path backing off (other free -> path free, only that gate)",
      T.next_try_at(explorer_next_at=1100, txs_next_at=None, now=1000) == 1100)
check("next_try_at earliest of two paths (free as soon as either clears)",
      T.next_try_at(explorer_next_at=1300, txs_next_at=1100, now=1000) == 1100)
check("next_try_at hold later than path gate dominates",
      T.next_try_at(explorer_next_at=1100, txs_next_at=1100, hold_until=1500, now=1000) == 1500)
check("next_try_at path gate later than hold dominates",
      T.next_try_at(explorer_next_at=1400, txs_next_at=1400, hold_until=1100, now=1000) == 1400)
check("next_try_at a path free now but hold active -> hold",
      T.next_try_at(explorer_next_at=None, txs_next_at=1200, hold_until=1500, now=1000) == 1500)

# ---------------- may_read: single flight + per-loop gap ----------------
GAP = T.MIN_READ_GAP_S
last = {}
check("fresh loop may read", T.may_read("fast", now=1000, last_read=last, inflight=False) is True)
check("inflight blocks every loop", T.may_read("fast", now=1000, last_read=last, inflight=True) is False)
check("inflight blocks a second loop too (single flight across loops)",
      T.may_read("slow", now=1000, last_read={"fast": 999}, inflight=True) is False)
last = {"fast": 1000}
check("same loop within gap blocked (no storm on recovery)",
      T.may_read("fast", now=1000 + GAP - 1, last_read=last, inflight=False) is False)
check("same loop at gap edge may read",
      T.may_read("fast", now=1000 + GAP, last_read=last, inflight=False) is True)
check("other loop independent of this loop's last read",
      T.may_read("slow", now=1000 + 1, last_read=last, inflight=False) is True)
check("may_read non-numeric now -> treated as 0, blocked by gap when prev set",
      T.may_read("fast", now=None, last_read={"fast": 10}, inflight=False) is False)
os.environ["POASCAN_TXLIST_MIN_GAP_S"] = "60"
import importlib
importlib.reload(T)
check("MIN_READ_GAP_S honors env", T.MIN_READ_GAP_S == 60)
os.environ.pop("POASCAN_TXLIST_MIN_GAP_S", None)
importlib.reload(T)
check("MIN_READ_GAP_S default 30", T.MIN_READ_GAP_S == 30)

# ---------------- fast_index_may_fill ----------------
check("frozen index must not fill", T.fast_index_may_fill(True) is False)
check("live index may fill", T.fast_index_may_fill(False) is True)
check("non-bool truthy frozen -> no fill", T.fast_index_may_fill("frozen") is False)
check("None frozen -> may fill", T.fast_index_may_fill(None) is True)

# ---------------- health_extra ----------------
ex = T.health_extra(900, explorer_next_at=1100, txs_next_at=1300, hold_until=None, now=1000)
check("health_extra shape and values", ex == {"behind_s": 100, "next_try_at": 1100})
ex2 = T.health_extra(None, now=1000)
check("health_extra no tx, nothing pending", ex2 == {"behind_s": None, "next_try_at": None})

# ---------------- flag parity: 146 paths, 63 tools, off and on ----------------
from poascan import agentapi as AG
def counts():
    spec = AG.openapi()
    return (len(spec.get("paths", {})), len(AG.tools_list()))
os.environ.pop("POASCAN_TXLIST_V2", None)
check("flag off: 146 OpenAPI paths / 63 MCP tools", counts() == (146, 63))
os.environ["POASCAN_TXLIST_V2"] = "1"
check("flag on (unwired): 146 OpenAPI paths / 63 MCP tools unchanged", counts() == (146, 63))
os.environ.pop("POASCAN_TXLIST_V2", None)

# ---------------- no em or en dash ----------------
for fn in ("poascan/txlistv2.py", "tools/txlist_v2_test.py"):
    s = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    check(f"{fn}: no em or en dash", "\u2014" not in s and "\u2013" not in s)

print(f"\n{len(fails)} failed" if fails else "\nall passed")
sys.exit(1 if fails else 0)
