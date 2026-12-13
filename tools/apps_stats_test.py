"""WS18 Apps stats from summary tables (feat-apps-stats, flag POASCAN_APPS_STATS_V2).

Proves build_stats plus _stats_from_tables produce a dict byte-identical to the full memo scan
(_catalog_full_scan), that an incremental build across two batches matches a full rebuild, that a rules-hash
change triggers one full rebuild, that a row that turns final late is counted exactly once (never doubled),
and that the flag-off path is unchanged (catalog_stats returns the full scan). Local database only, no upstream
reads, no em or en dashes.
Usage: python3 tools/apps_stats_test.py"""
import os, tempfile
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
os.environ.pop("POASCAN_APPS_STATS_V2", None)
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, apps as AP, analytics as A

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")

db.init()

DEP = "poa1deployer000000000000000000000000000"
H1 = "poa1holder1000000000000000000000000000x"
H2 = "poa1holder2000000000000000000000000000y"
H3 = "poa1holder3000000000000000000000000000z"

_seq = [0]
def put_tx(memo, fr, ts=1795179000, final=1, typ="transfer"):
    """Insert straight into txs; rowid rises with insert order, which is what the watermark reads."""
    _seq[0] += 1
    tid = format(_seq[0], "064x")
    db.write("INSERT INTO txs(id,type,from_addr,to_addr,amount,memo,ts,final,source,segment) VALUES(?,?,?,?,?,?,?,?,?,1)",
             (tid, typ, fr, fr, "0.000001", memo, ts, 1 if final else 0, "test"))
    return tid

def set_final(tid, final=1):
    db.write("UPDATE txs SET final=? WHERE id=?", (1 if final else 0, tid))

def wipe_tables():
    db.write("DELETE FROM app_stats_day"); db.write("DELETE FROM app_stats_sender")
    db.write("DELETE FROM blobs WHERE kind=?", (AP.STATS_WM_BLOB,))

def v2():
    AP.build_stats(); return AP._stats_from_tables()

D0 = 1795000000
D1 = D0 + 86400
D2 = D1 + 86400

# ---- fixture: posts, three games, a shared sender across two games, a ts=0 row, a non-matching row ----
AP._stats_ensure()
put_tx("AC1|t|hello world", DEP, ts=D0)              # a post (op t)
put_tx("AC1|m|cid|1/2|chunk", H1, ts=D0)             # a post (op m)
put_tx("DICE1:bet 5", H1, ts=D0)                     # poa-dice
put_tx("DICE1:win 9", H2, ts=D1)                     # poa-dice, second sender
put_tx("betai yes 3", H1, ts=D1)                     # betai, H1 shared across two games
put_tx("al:join", H3, ts=D2)                         # agent-league
put_tx("DICE1:refund", DEP, ts=0)                    # poa-dice, ts unknown: memos and sender count, no day bucket
put_tx("nothing here", H2, ts=D2)                    # matches no app
put_tx("AC1|t|late post", H2, ts=D2, final=0)        # non-final: excluded until it turns final

REF = AP._catalog_full_scan()
check("fixture has game rows", any(v.get("memos") for v in REF["games"].values()))
check("fixture has posts", REF["posts"]["memos"] >= 2)

# ---- 1. full build (flag on) equals the full scan ----
os.environ["POASCAN_APPS_STATS_V2"] = "1"
wipe_tables(); AP._stats_inited[0] = False
GOT = v2()
check("v2 full build equals full scan (whole dict)", GOT == REF)
check("v2 games_total agents dedupes shared sender",
      GOT["games_total"]["agents"] == REF["games_total"]["agents"])

# ---- 2. incremental across two builds equals a single full build ----
wipe_tables()
AP.build_stats()                 # first pass over all current rows
mid = AP._stats_from_tables()
put_tx("DICE1:bet 2", H3, ts=D2)     # a new row archived above the watermark
put_tx("betai no 1", H2, ts=D2)
AP.build_stats()                 # incremental: only the two new rows
inc = AP._stats_from_tables()
wipe_tables(); AP.build_stats(); full = AP._stats_from_tables()   # fresh full build over everything
check("incremental build equals a fresh full build", inc == full)
check("incremental added the new dice memo", full["games"]["poa-dice"]["memos"] == mid["games"]["poa-dice"]["memos"] + 1)

# ---- 3. a non-final row is not counted until it turns final, and then counted once ----
wipe_tables(); AP.build_stats()
before = AP._stats_from_tables()["posts"]["memos"]
# the non-final AC1|t|late post row exists but was skipped
late_id = format(9, "064x")   # the 9th put_tx above
set_final(late_id, 1)
AP.build_stats()                 # picks it up from pending now that it is final
after1 = AP._stats_from_tables()["posts"]["memos"]
AP.build_stats()                 # run again: must not double count
after2 = AP._stats_from_tables()["posts"]["memos"]
check("late-final row counted after it turns final", after1 == before + 1)
check("late-final row counted exactly once (no double)", after2 == after1)

# ---- 4. a rules-hash change triggers a full rebuild that still matches the full scan ----
AP.STATS_RULES_VERSION += 1
AP.build_stats()
ref2 = AP._catalog_full_scan()
check("rules change rebuild equals the full scan", AP._stats_from_tables() == ref2)
AP.STATS_RULES_VERSION -= 1

# ---- 4b. a transfer stored final with memo NULL, given its memo later, is counted once (indexer COALESCE memo) ----
wipe_tables(); AP.build_stats()
base_dice = AP._stats_from_tables()["games"]["poa-dice"]["memos"]
nm = put_tx(None, H1, ts=D2, final=1)                 # final at insert, but no memo yet: parked, not counted
AP.build_stats()
check("final row with no memo not counted yet",
      AP._stats_from_tables()["games"]["poa-dice"]["memos"] == base_dice)
db.write("UPDATE txs SET memo=? WHERE id=?", ("DICE1:bet 7", nm))   # memo arrives after finality
AP.build_stats()                                      # pending recheck: now countable, counted once
after_nm = AP._stats_from_tables()["games"]["poa-dice"]["memos"]
AP.build_stats()                                      # run again: must not double count
check("memo-after-final row counted once it gains a memo", after_nm == base_dice + 1)
check("memo-after-final row counted exactly once (no double)",
      AP._stats_from_tables()["games"]["poa-dice"]["memos"] == after_nm)

# ---- 4c. a stale full build (reconcile) self heals drift: with the pending cap at 0 a parked row is evicted and
#          lost, then a forced full rebuild recounts it from the table scan and matches the full scan again ----
wipe_tables()
save_cap, save_rec = AP._STATS_PENDING_CAP, AP.STATS_RECONCILE_S
try:
    AP._STATS_PENDING_CAP = 1                          # only the newest parked id survives; the older is evicted
    p_evict = put_tx("DICE1:bet 8", H2, ts=D2, final=0)   # older non-final: parked then dropped at the cap
    p_keep = put_tx("DICE1:bet 9", H2, ts=D2, final=0)    # newer non-final: kept
    AP.build_stats()
    pend_list = (db.get_blob(AP.STATS_WM_BLOB)[0] or {}).get("pending", [])
    check("cap trims the oldest parked id", p_evict not in pend_list and p_keep in pend_list)
    set_final(p_evict, 1)                              # now final and countable, but it is no longer parked
    AP._STATS_PENDING_CAP = save_cap
    AP.build_stats()                                   # normal incremental cannot see it: below watermark, not parked
    check("incremental misses the evicted-then-final row (drift before reconcile)",
          AP._stats_from_tables() != AP._catalog_full_scan())
    AP.STATS_RECONCILE_S = 0                            # force the reconcile full rebuild on the next run
    AP.build_stats()
    check("reconcile full rebuild recounts the evicted row (self heal)",
          AP._stats_from_tables() == AP._catalog_full_scan())
finally:
    AP._STATS_PENDING_CAP, AP.STATS_RECONCILE_S = save_cap, save_rec

# ---- 5. flag off path is the full scan, unchanged ----
AP.build_stats()
A._cache.clear(); os.environ["POASCAN_APPS_STATS_V2"] = "1"
on = AP.catalog_stats()
A._cache.clear(); os.environ.pop("POASCAN_APPS_STATS_V2", None)
off = AP.catalog_stats()
check("flag off catalog_stats equals the full scan", off == AP._catalog_full_scan())
check("flag on catalog_stats equals the summary-table read", on == AP._stats_from_tables())
check("flag on and flag off agree on the same data", on == off)

# ---- 6. stats_job is a no-op with the flag off (no watermark written) ----
wipe_tables()
os.environ.pop("POASCAN_APPS_STATS_V2", None)
AP.stats_job()
check("stats_job no-op when flag off (no watermark)", not (db.get_blob(AP.STATS_WM_BLOB)[0] or {}))

src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "poascan", "apps.py")).read()
check("no em or en dashes in apps.py", not any(d in src for d in DASH))

print(("FAIL %d" % len(fails)) if fails else "PASS")
sys.exit(1 if fails else 0)
