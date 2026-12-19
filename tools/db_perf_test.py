"""WS8 db perf (poascan/dbperf.py, flag POASCAN_DB_PERF): the Agent tx list read becomes two keyset reads merged in
Python instead of one OR-across-two-columns query with an ORDER BY (a union sort on the request path). No database and
no network: the test drives the pure helpers over fixture row dicts and checks the merge matches the OR query's rows and
order exactly.
Checks: merge_keyset reproduces the reference OR+ORDER BY ts DESC, id DESC LIMIT n for a mixed from/to set; ts ties
resolve by id DESC deterministically; a self-send (from and to the same address) is kept once; n rows per column still
match the union top-n when one column holds far more than n; a limit over the row count returns all deduped rows;
keyset_sql names both indexes, unions them, orders ts DESC id DESC and takes three LIMIT binds; the flag is off by
default and on only for exact "1" or "true". Usage: python3 tools/db_perf_test.py"""
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import dbperf as D  # noqa: E402

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


def row(i, frm, to, ts):
    return dict(id="t%03d" % i, from_addr=frm, to_addr=to, amount="1", memo="", ts=ts)


# Reference: exactly what the live OR query means, with a deterministic id tiebreaker.
def reference(rows, a, n):
    hit = [r for r in rows if r["from_addr"] == a or r["to_addr"] == a]
    hit.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
    return hit[:n]


# How the two INDEXED BY reads behave: that column's own rows, newest ts,id first, capped at n.
def col_read(rows, col, a, n):
    hit = [r for r in rows if r[col] == a]
    hit.sort(key=lambda r: (r["ts"], r["id"]), reverse=True)
    return hit[:n]


def keyset(rows, a, n):
    return D.merge_keyset(col_read(rows, "from_addr", a, n), col_read(rows, "to_addr", a, n), n)


A = "poa1self"
OTHER = "poa1other"
OTH2 = "poa1third"

# 1. mixed from/to, more rows than the limit, distinct ts
mixed = [row(1, A, OTHER, 100), row(2, OTHER, A, 90), row(3, A, OTH2, 110),
         row(4, OTH2, OTHER, 80), row(5, OTHER, A, 70), row(6, A, OTHER, 60)]
check("mixed from/to top-3 matches the OR query", keyset(mixed, A, 3) == reference(mixed, A, 3))
check("mixed from/to top-5 matches the OR query", keyset(mixed, A, 5) == reference(mixed, A, 5))

# 2. ts ties resolved by id DESC
ties = [row(10, A, OTHER, 500), row(11, OTHER, A, 500), row(12, A, OTH2, 500), row(13, OTHER, A, 400)]
check("ts ties resolve by id DESC like the reference", keyset(ties, A, 2) == reference(ties, A, 2))
check("ts ties, full page, deterministic order", keyset(ties, A, 10) == reference(ties, A, 10))

# 3. self-send: from and to are both A, one id, kept once
selfs = [row(20, A, A, 300), row(21, A, OTHER, 290), row(22, OTHER, A, 280)]
ks = keyset(selfs, A, 10)
check("self-send appears exactly once", [r["id"] for r in ks].count("t020") == 1)
check("self-send result equals the OR query", ks == reference(selfs, A, 10))

# 4. one column holds far more than n: n per column still yields the union top-n
heavy = [row(100 + i, A, OTHER, 1000 + i) for i in range(50)]          # 50 as from_addr
heavy += [row(200 + i, OTHER, A, 1200 + i) for i in range(5)]          # 5 as to_addr, interleaved by ts
check("n per column matches the union top-n (heavy from side)", keyset(heavy, A, 10) == reference(heavy, A, 10))
check("n per column matches the union top-n at n=7", keyset(heavy, A, 7) == reference(heavy, A, 7))

# 5. limit over the row count returns all deduped rows
small = [row(30, A, OTHER, 5), row(31, OTHER, A, 4)]
check("limit over count returns all rows", keyset(small, A, 500) == reference(small, A, 500))

# 6. keyset_sql shape
sql, args = D.keyset_sql(500)
check("keyset_sql names txs_from_k and txs_to_k", "txs_from_k" in sql and "txs_to_k" in sql)
check("keyset_sql unions the two reads", sql.count("UNION") == 1 and "INDEXED BY" in sql)
check("keyset_sql orders ts DESC, id DESC", sql.rstrip().endswith("ORDER BY ts DESC, id DESC LIMIT ?") and sql.count("ORDER BY ts DESC, id DESC") == 3)
check("keyset_sql args bind addr, n, addr, n, n", args("poa1x") == ("poa1x", 500, "poa1x", 500, 500))
check("keyset_sql floors the limit at 1", D.keyset_sql(0)[1]("a") == ("a", 1, "a", 1, 1))

# 7. flag parse, off by default
for v, want in [(None, False), ("", False), ("0", False), ("yes", False), ("true", True), ("1", True), ("TRUE", False)]:
    os.environ.pop("POASCAN_DB_PERF", None)
    if v is not None:
        os.environ["POASCAN_DB_PERF"] = v
    check("flag %r -> %s" % (v, want), D.enabled() is want)
os.environ.pop("POASCAN_DB_PERF", None)

print()
if fails:
    print("FAILED:", ", ".join(fails))
    sys.exit(1)
print("all db perf checks passed")
