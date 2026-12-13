"""WS8 db perf (spec jakegallen/poascan PR 323 section 8, flag POASCAN_DB_PERF, default off).

Pure helpers for the Agent tx list read. Today poascan/server.py runs
`SELECT * FROM txs WHERE from_addr=? OR to_addr=? ORDER BY ts DESC LIMIT 500`
twice (the address payload and the earn-local address payload). An OR across two
columns with an ORDER BY sorts the union of both index ranges, a large sort on
the request path for a busy Agent.

When wired (later, behind the flag), that read becomes two keyset reads, one on
txs_from_k and one on txs_to_k, each LIMIT n, merged in Python and deduped by id,
which returns the same newest-n rows without the union sort. This is the same
shape poascan/history.py already uses in txs_page.

This module is the pure core of that change and nothing is wired yet, so with the
flag off (and even on) the public surface is byte-identical:
- enabled() reads the flag the same way poascan/swap/config.py does.
- keyset_sql(limit) builds the two-read SQL and the per-address args (it is not
  executed here; the caller runs it with db.q when the flag is on).
- merge_keyset(from_rows, to_rows, limit) reproduces ORDER BY ts DESC, id DESC
  LIMIT n over the two single-column reads, deduped by id.

Why n per column is enough to match the union top-n: a row in the union's
newest-n has fewer than n union rows newer than it; the rows newer than it in its
own column are a subset of those, so it is within that column's own newest-n.
tools/db_perf_test.py proves the equality on fixtures.
"""
import os


def enabled():
    """POASCAN_DB_PERF on. Exact "1" or "true", matching poascan/swap/config.py."""
    return os.environ.get("POASCAN_DB_PERF", "") in ("1", "true")


def keyset_sql(limit):
    """SQL and an args builder for the two-index keyset read of one address's
    newest `limit` txs (all types). Two INDEXED BY reads unioned, the same shape
    as history.txs_page without the cursor or type filter. Not executed here.
    Returns (sql, args) where args(a) gives the parameter tuple for address a."""
    n = max(1, int(limit))
    sub = "SELECT * FROM txs INDEXED BY {ix} WHERE {col} = ? ORDER BY ts DESC, id DESC LIMIT ?"
    sql = (f"SELECT * FROM ({sub.format(ix='txs_from_k', col='from_addr')}) "
           f"UNION SELECT * FROM ({sub.format(ix='txs_to_k', col='to_addr')}) "
           "ORDER BY ts DESC, id DESC LIMIT ?")

    def args(a):
        return (a, n, a, n, n)

    return sql, args


def _key(r):
    """Sort key for newest first: ts, then id as a deterministic tiebreaker.
    Rows with a missing ts or id sort last, which cannot happen for stored txs
    (id is the primary key, ts is indexed) but keeps the helper total."""
    ts = r.get("ts")
    tid = r.get("id")
    return (ts if ts is not None else -1 << 62, "" if tid is None else str(tid))


def merge_keyset(from_rows, to_rows, limit):
    """Merge the two single-column keyset reads into the newest `limit` rows,
    deduped by id, ordered by ts DESC then id DESC. Each input is that column's
    own newest rows (as the two keyset reads return). A self-send (from and to
    the same address) appears in both reads with one id and is kept once."""
    n = max(1, int(limit))
    seen = {}
    for r in list(from_rows) + list(to_rows):
        rid = r.get("id")
        if rid not in seen:
            seen[rid] = r
    rows = sorted(seen.values(), key=_key, reverse=True)
    return rows[:n]
