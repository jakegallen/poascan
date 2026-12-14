"""WS14 table retention (poascan/retention.py, flag POASCAN_RETENTION, dry run POASCAN_RETENTION_DRY): an in memory
sqlite fixture, no network, no keys, no money. Builds the six diagnostic tables with real schemas (two WITHOUT ROWID),
fills them past their keep limits, and drives retention.sweep through plain count and execute callables.
Checks: flag off runs nothing; a close window skips; dry mode plans counts but deletes nothing; a live sweep removes
exactly the overflow (oldest first) and never dips below keep; the last partial batch does not overshoot; WITHOUT ROWID
tables (checkin_addrs, upstream_denials) prune by primary key; snaps prunes per kind and only the kinds passed; a table
outside the allowlist is never touched and the NEVER set never overlaps SAFE; db_tables_report orders by bytes and caps
at top. Usage: python3 tools/retention_test.py"""
import os, sys, sqlite3

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import retention as R

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

SCHEMA = [
    "CREATE TABLE probes(ts INTEGER, endpoint TEXT, ok INTEGER, ms INTEGER, code TEXT)",
    "CREATE TABLE route_checks(ts INTEGER NOT NULL, route TEXT NOT NULL, code TEXT NOT NULL, ms INTEGER, ok INTEGER NOT NULL)",
    "CREATE TABLE upstream_counts(minute INTEGER, endpoint TEXT, code TEXT, n INTEGER, PRIMARY KEY(minute, endpoint, code))",
    "CREATE TABLE upstream_denials(day TEXT NOT NULL, endpoint TEXT NOT NULL, reason TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, endpoint, reason)) WITHOUT ROWID",
    "CREATE TABLE checkin_addrs(addr TEXT PRIMARY KEY, version TEXT NOT NULL, client TEXT NOT NULL, ts INTEGER NOT NULL) WITHOUT ROWID",
    "CREATE TABLE snaps(kind TEXT, ts INTEGER, json TEXT)",
    # a table retention must never touch, seeded to prove it stays whole
    "CREATE TABLE txs(id TEXT PRIMARY KEY, ts INTEGER)",
]

def fresh():
    db = sqlite3.connect(":memory:")
    for s in SCHEMA:
        db.execute(s)
    # probes / route_checks: ts 1..N
    db.executemany("INSERT INTO probes(ts, endpoint, ok, ms, code) VALUES(?,?,?,?,?)",
                   [(i, "e", 1, 1, "200") for i in range(1, 121)])          # 120 rows
    db.executemany("INSERT INTO route_checks(ts, route, code, ms, ok) VALUES(?,?,?,?,?)",
                   [(i, "/r", "200", 1, 1) for i in range(1, 51)])          # 50 rows
    db.executemany("INSERT INTO upstream_counts(minute, endpoint, code, n) VALUES(?,?,?,?)",
                   [(i, "e%d" % i, "200", 1) for i in range(1, 41)])        # 40 rows, composite pk
    db.executemany("INSERT INTO upstream_denials(day, endpoint, reason, n) VALUES(?,?,?,?)",
                   [("2026-%02d-%02d" % (1 + i // 28, 1 + i % 28), "e%d" % i, "r", 1) for i in range(30)])  # 30 rows
    db.executemany("INSERT INTO checkin_addrs(addr, version, client, ts) VALUES(?,?,?,?)",
                   [("poa1" + ("%036d" % i), "v", "c", i) for i in range(1, 26)])  # 25 rows, pk addr
    db.executemany("INSERT INTO snaps(kind, ts, json) VALUES(?,?,?)",
                   [("a", i, "{}") for i in range(1, 61)] + [("b", i, "{}") for i in range(1, 11)])  # a:60 b:10
    db.executemany("INSERT INTO txs(id, ts) VALUES(?,?)", [("t%d" % i, i) for i in range(5)])
    db.commit()
    return db

def counts(db):
    def count(table, kind=None):
        if kind is None:
            return db.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        return db.execute("SELECT COUNT(*) FROM %s WHERE kind=?" % table, (kind,)).fetchone()[0]
    return count

def execer(db):
    def execute(sql, params):
        cur = db.execute(sql, params)
        db.commit()
        return cur.rowcount
    return execute

NOW = 1_000_000
# keep tiny so the fixture overflows: probes 100, route_checks 100, upstream_counts 30, upstream_denials 20,
# checkin_addrs 20, snaps 5 per kind.
ENV = {
    "POASCAN_RETENTION": "1",
    "POASCAN_RETENTION_KEEP_PROBES": "100", "POASCAN_RETENTION_KEEP_ROUTE_CHECKS": "100",
    "POASCAN_RETENTION_KEEP_UPSTREAM_COUNTS": "30", "POASCAN_RETENTION_KEEP_UPSTREAM_DENIALS": "20",
    "POASCAN_RETENTION_KEEP_CHECKIN_ADDRS": "20", "POASCAN_RETENTION_KEEP_SNAPS": "5",
}

def main():
    # ---- allowlist and never set are disjoint, and no table a public page reads is a target
    check("SAFE and NEVER are disjoint", not (R.SAFE & R.NEVER))
    check("txs, tx_detail, swaps are never targets", {"txs", "tx_detail", "swaps"} <= R.NEVER and not ({"txs", "tx_detail", "swaps"} & R.SAFE))

    # ---- flag off runs nothing
    db = fresh()
    rep = R.sweep(counts(db), execer(db), NOW, env={}, snaps_kinds=["a", "b"])
    check("flag off: skipped flag_off, nothing ran", rep["skipped"] == "flag_off" and rep["ran"] is False)
    check("flag off: probes untouched", counts(db)("probes") == 120)

    # ---- close window skips even with the flag on
    db = fresh()
    rep = R.sweep(counts(db), execer(db), NOW, closes=[NOW + 300], env=ENV, snaps_kinds=["a", "b"])
    check("close window: skipped close_window", rep["skipped"] == "close_window" and rep["ran"] is False)
    check("close window: probes untouched", counts(db)("probes") == 120)
    check("within_close true inside pad, false outside", R.within_close(NOW, [NOW + 900]) and not R.within_close(NOW, [NOW + 901]))

    # ---- dry run plans but deletes nothing
    db = fresh()
    rep = R.sweep(counts(db), execer(db), NOW, env=dict(ENV, POASCAN_RETENTION_DRY="1"), snaps_kinds=["a", "b"])
    check("dry: ran and dry flagged", rep["ran"] and rep["dry"])
    check("dry: probes planned 20 (120 - 100)", rep["planned"]["probes"] == 20)
    check("dry: snaps:a planned 55 (60 - 5)", rep["planned"]["snaps:a"] == 55)
    check("dry: nothing deleted", counts(db)("probes") == 120 and counts(db)("snaps", "a") == 60)

    # ---- live sweep removes exactly the overflow, oldest first, no overshoot
    db = fresh(); c = counts(db)
    rep = R.sweep(c, execer(db), NOW, env=ENV, snaps_kinds=["a", "b"], batch=7)  # tiny batch forces many partials
    check("live: probes down to keep 100", c("probes") == 100)
    check("live: probes deleted 20", rep["deleted"]["probes"] == 20)
    check("live: oldest probes gone (min ts now 21)", db.execute("SELECT MIN(ts) FROM probes").fetchone()[0] == 21)
    check("live: route_checks left alone (50 <= 100)", c("route_checks") == 50 and "route_checks" not in rep["deleted"])
    check("live: upstream_counts down to 30 (composite pk)", c("upstream_counts") == 30)
    check("live: upstream_counts oldest minute now 11", db.execute("SELECT MIN(minute) FROM upstream_counts").fetchone()[0] == 11)
    check("live: upstream_denials down to 20 (WITHOUT ROWID pk)", c("upstream_denials") == 20)
    check("live: checkin_addrs down to 20 (pk addr)", c("checkin_addrs") == 20)
    check("live: checkin_addrs oldest ts now 6", db.execute("SELECT MIN(ts) FROM checkin_addrs").fetchone()[0] == 6)
    check("live: snaps kind a down to 5", c("snaps", "a") == 5)
    check("live: snaps kind a oldest ts now 56", db.execute("SELECT MIN(ts) FROM snaps WHERE kind='a'").fetchone()[0] == 56)
    check("live: snaps kind b left alone (10 > 5 -> down to 5)", c("snaps", "b") == 5)
    check("live: txs never touched", c("txs") == 5)

    # ---- snaps kinds omitted: snaps left alone, noted
    db = fresh(); c = counts(db)
    rep = R.sweep(c, execer(db), NOW, env=ENV, snaps_kinds=None, batch=5000)
    check("no kinds: snaps untouched", c("snaps", "a") == 60 and c("snaps", "b") == 10)
    check("no kinds: snaps planned noted skipped_no_kinds", rep["planned"]["snaps"] == "skipped_no_kinds")

    # ---- a partial last batch never overshoots keep (120 probes, keep 7, batch 5 -> remain exactly 7)
    db = fresh(); c2 = counts(db)
    rep = R.sweep(c2, execer(db), NOW, env={"POASCAN_RETENTION": "1", "POASCAN_RETENTION_KEEP_PROBES": "7"}, snaps_kinds=[], batch=5)
    check("overshoot guard: 120 rows, keep 7, batch 5 -> exactly 7 remain", c2("probes") == 7)
    check("overshoot guard: deleted exactly 113", rep["deleted"]["probes"] == 113)

    # ---- db_tables_report
    rpt = R.db_tables_report([{"name": "a", "rows": 1, "bytes": 10}, {"name": "b", "rows": 2, "bytes": 30},
                              {"name": "c", "rows": 3, "bytes": 30}, {"name": "", "rows": 0, "bytes": 99}], top=2)
    check("report: top 2 by bytes desc then name", [r["name"] for r in rpt] == ["b", "c"])
    check("report: empty rows -> empty list (dbstat unavailable)", R.db_tables_report(None) == [])

    print(("\nFAIL %d" % len(fails)) if fails else "\nall ok")
    sys.exit(1 if fails else 0)

if __name__ == "__main__":
    main()
