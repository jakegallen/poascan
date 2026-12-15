"""WS14 table retention and disk budget (flag POASCAN_RETENTION, default off; dry run POASCAN_RETENTION_DRY=1).

Pure and importable, wired into nothing in this change: a per table retention policy for the diagnostic tables only,
a planner that turns a current row count into oldest first deletes in batches of 5,000, a sweep runner that drives
those deletes through injected count and execute callables (so it owns no global state and does no request path work),
an epoch close guard so a sweep never runs in the 15 minutes around a close, and a /api/health db.tables report shaped
from a dbstat read. It never names txs, tx_detail, close records, swaps or anything a public page reads. With the flag
off nothing here runs and the public surface stays byte identical.

Money is never touched here: retention only prunes diagnostic rows (probes, route checks, upstream counters, signup
check in addresses and snapshots by kind). Usage from a caller: retention.sweep(count, execute, now, closes, kinds...).
"""
import os

BATCH = 5000          # rows a delete statement removes at most, kept off the request path
CLOSE_PAD_S = 900     # 15 minutes either side of a close: no sweep runs in that window
SNAPS_KEEP = 50000    # newest rows kept for each snaps kind

# The only tables retention ever touches. order: the column whose ascending value is the oldest row. key: the columns a
# subquery selects to delete one batch (rowid for a normal table, the primary key for a WITHOUT ROWID table). keep: the
# default rows to retain, chosen high so turning the flag on with defaults prunes only clear overflow; each is tunable
# with POASCAN_RETENTION_KEEP_<TABLE>. All names are fixed here and never come from a request, so the SQL built below
# cannot be injected.
TABLES = {
    "probes":           {"order": "ts",     "key": ["rowid"],                      "keep": 500000},
    "route_checks":     {"order": "ts",     "key": ["rowid"],                      "keep": 500000},
    "upstream_counts":  {"order": "minute", "key": ["minute", "endpoint", "code"], "keep": 200000},
    "upstream_denials": {"order": "day",    "key": ["day", "endpoint", "reason"],  "keep": 50000},
    "checkin_addrs":    {"order": "ts",     "key": ["addr"],                       "keep": 1000000},
}

# A hard allowlist. A table not in here is never a retention target, whatever a config override asks for. snaps is in
# the allowlist but pruned per kind, not as a whole, so it is handled on its own path below.
SAFE = frozenset(list(TABLES) + ["snaps"])

# Spelled out so a typo in a future config can never reach a table a public page reads or that holds money or history.
NEVER = frozenset([
    "txs", "tx_detail", "invalid_txs", "swaps", "closes", "close_records", "anchors", "accounts", "answers",
    "network_daily", "uptime_daily", "agent_rank_snap", "labels", "forum_posts", "forum_comments",
])


def _int(env, name, default):
    try:
        v = int(str(env.get(name, "")).strip())
        return v if v >= 0 else default
    except (ValueError, TypeError):
        return default


def flag_on(env=None):
    env = os.environ if env is None else env
    return env.get("POASCAN_RETENTION", "") in ("1", "true")


def dry_on(env=None):
    env = os.environ if env is None else env
    return env.get("POASCAN_RETENTION_DRY", "") in ("1", "true")


def limits(env=None):
    """The one config dict: keep count per table, defaults above, each overridable with POASCAN_RETENTION_KEEP_<TABLE>
    (and POASCAN_RETENTION_KEEP_SNAPS for the per kind snaps limit). A negative or garbage override keeps the default."""
    env = os.environ if env is None else env
    out = {t: _int(env, "POASCAN_RETENTION_KEEP_" + t.upper(), c["keep"]) for t, c in TABLES.items()}
    out["snaps"] = _int(env, "POASCAN_RETENTION_KEEP_SNAPS", SNAPS_KEEP)
    return out


def within_close(now, closes, pad_s=CLOSE_PAD_S):
    """True when now is within pad_s seconds of any close timestamp (epoch seconds) in closes."""
    try:
        now = int(now)
    except (ValueError, TypeError):
        return False
    for c in closes or ():
        if c is None:
            continue
        try:
            if abs(now - int(c)) <= pad_s:
                return True
        except (ValueError, TypeError):
            continue
    return False


def _delete_sql(table, order, key, limit):
    cols = ", ".join(key)
    sub = "SELECT %s FROM %s ORDER BY %s ASC LIMIT %d" % (cols, table, order, int(limit))
    if len(key) == 1:
        return "DELETE FROM %s WHERE %s IN (%s)" % (table, key[0], sub)
    return "DELETE FROM %s WHERE (%s) IN (%s)" % (table, cols, sub)


def _snaps_delete_sql(limit):
    return ("DELETE FROM snaps WHERE rowid IN (SELECT rowid FROM snaps WHERE kind = ? "
            "ORDER BY ts ASC LIMIT %d)" % int(limit))


def _drain(execute, make_sql, params, planned, batch):
    """Delete exactly the planned oldest rows, at most batch a statement, through the injected execute(sql, params) ->
    rows deleted. Stops early if a batch frees nothing (the table drained from under us). Never deletes past planned, so
    it can never dip below the keep limit even on the last partial batch."""
    remaining = int(planned)
    done = 0
    while remaining > 0:
        lim = min(batch, remaining)
        n = int(execute(make_sql(lim), params))
        if n <= 0:
            break
        done += n
        remaining -= n
    return done


def sweep(count, execute, now, closes=(), snaps_kinds=None, env=None, dry=None, batch=BATCH):
    """Drive the retention deletes with no global state.

    count(table, kind=None) -> int reads a current row count (kind set only for snaps). execute(sql, params) -> int runs
    one batch and returns rows deleted. Returns a report dict. Runs nothing when the flag is off or inside a close
    window; in dry mode it plans and reports counts but calls execute never. snaps_kinds is the list of kinds to prune
    per kind; when None snaps is left alone (the caller supplies the live kinds)."""
    env = os.environ if env is None else env
    on = flag_on(env)
    dry = dry_on(env) if dry is None else bool(dry)
    rep = {"ran": False, "dry": bool(dry), "skipped": None, "planned": {}, "deleted": {}}
    if not on:
        rep["skipped"] = "flag_off"
        return rep
    if within_close(now, closes):
        rep["skipped"] = "close_window"
        return rep
    rep["ran"] = True
    lim = limits(env)
    for table, cfg in TABLES.items():
        if table not in SAFE or table in NEVER:
            continue
        keep = lim[table]
        cur = int(count(table))
        planned = max(0, cur - keep)
        rep["planned"][table] = planned
        if dry or planned <= 0:
            continue
        make = lambda n, _c=cfg, _t=table: _delete_sql(_t, _c["order"], _c["key"], n)
        rep["deleted"][table] = _drain(execute, make, (), planned, batch)
    keep = lim["snaps"]
    if snaps_kinds is None:
        rep["planned"]["snaps"] = "skipped_no_kinds"
    else:
        for kind in snaps_kinds:
            cur = int(count("snaps", kind))
            planned = max(0, cur - keep)
            tag = "snaps:" + str(kind)
            rep["planned"][tag] = planned
            if dry or planned <= 0:
                continue
            rep["deleted"][tag] = _drain(execute, lambda n: _snaps_delete_sql(n), (kind,), planned, batch)
    return rep


def db_tables_report(rows, top=15):
    """Shape a /api/health db.tables block from dbstat aggregate rows [{name, rows, bytes}, ...] already summed per
    table. Returns the top largest tables by bytes, bytes descending then name, as a plain list. Empty list when rows is
    falsy, which is how a caller signals dbstat is unavailable. This block is additive and must sit behind the flag so a
    flag off /api/health stays byte identical."""
    out = []
    for r in rows or ():
        name = r.get("name") if isinstance(r, dict) else None
        if not name:
            continue
        out.append({"name": name, "rows": int(r.get("rows") or 0), "bytes": int(r.get("bytes") or 0)})
    out.sort(key=lambda x: (-x["bytes"], x["name"]))
    return out[:top]
