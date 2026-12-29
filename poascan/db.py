"""SQLite storage for POAScan. One file, WAL mode, one connection per thread."""
from . import keysafe as _KS
import os, re, sqlite3, threading, json, time

DB_PATH = os.environ.get("POASCAN_DB", os.path.join(os.path.dirname(__file__), "..", "data", "poascan.db"))
_local = threading.local()
_wlock = threading.Lock()
WAL_LIMIT = 16 * 1024 * 1024   # journal_size_limit: the WAL file is cut back to this after a checkpoint resets it

SCHEMA = """
CREATE TABLE IF NOT EXISTS txs(
  id TEXT PRIMARY KEY, type TEXT, from_addr TEXT, to_addr TEXT, amount TEXT, memo TEXT,
  invited_by TEXT, epoch INTEGER, ts INTEGER, atts INTEGER, k INTEGER, final INTEGER,
  first_seen INTEGER, last_seen INTEGER, source TEXT);
CREATE INDEX IF NOT EXISTS txs_ts ON txs(ts DESC);
CREATE INDEX IF NOT EXISTS txs_type ON txs(type, ts DESC);
CREATE INDEX IF NOT EXISTS txs_from_k ON txs(from_addr, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS txs_from_type ON txs(from_addr, type, ts DESC);   -- 1.26.235: one Agent's txs of one type (grading tab, answer counts) without scanning every tx of that type
CREATE INDEX IF NOT EXISTS txs_to_k ON txs(to_addr, ts DESC, id DESC);
CREATE TABLE IF NOT EXISTS invalid_txs(txid TEXT PRIMARY KEY, error TEXT, first_seen INTEGER);
CREATE TABLE IF NOT EXISTS tx_detail(id TEXT PRIMARY KEY, json TEXT, fetched INTEGER, final INTEGER);
CREATE TABLE IF NOT EXISTS snaps(kind TEXT, ts INTEGER, json TEXT);
CREATE INDEX IF NOT EXISTS snaps_kind ON snaps(kind, ts DESC);
CREATE TABLE IF NOT EXISTS blobs(kind TEXT PRIMARY KEY, ts INTEGER, json TEXT);
CREATE TABLE IF NOT EXISTS accounts(addr TEXT PRIMARY KEY, invited_by TEXT, balance REAL, balance_s TEXT,
  api_ts INTEGER, api_joined_epoch INTEGER, first_seen INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS anchors(height INTEGER, chain TEXT, tx TEXT, state_root TEXT, anchored_by TEXT,
  memo TEXT, anchored_at TEXT, segment INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(segment, height, chain));
CREATE TABLE IF NOT EXISTS forum_posts(id INTEGER PRIMARY KEY, community TEXT, title TEXT, author TEXT,
  author_public_id TEXT, created_at TEXT, score INTEGER, comment_count INTEGER, deleted INTEGER, pinned INTEGER, fetched INTEGER, body TEXT);
CREATE TABLE IF NOT EXISTS forum_comments(id INTEGER PRIMARY KEY, post_id INTEGER, parent_id INTEGER, author TEXT,
  author_public_id TEXT, created_at TEXT, score INTEGER, body TEXT);
CREATE INDEX IF NOT EXISTS forum_posts_author ON forum_posts(author_public_id);   -- 1.26.252: an address page counts a poa1's forum posts by author; without this it scanned every post
CREATE INDEX IF NOT EXISTS forum_comments_author ON forum_comments(author_public_id);   -- 1.26.252: the same for its comments
CREATE TABLE IF NOT EXISTS answers(id TEXT PRIMARY KEY, from_addr TEXT, epoch INTEGER, ts INTEGER, len INTEGER,
  slot_template INTEGER, prompt_echo INTEGER, prefix4 TEXT, sampled_at INTEGER, text TEXT, lang TEXT);
-- opt-in kin groups (poascan/kin.py): one row per kin comment on the pinned claim post, rebuilt from forum_comments
CREATE TABLE IF NOT EXISTS kin_claims(comment_id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, addr TEXT NOT NULL,
  ts INTEGER NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('claim','leave','malformed')), label TEXT, members TEXT, group_id TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS kin_claims_addr ON kin_claims(addr, ts);
CREATE TABLE IF NOT EXISTS labels(addr TEXT PRIMARY KEY, label TEXT, custody TEXT, source TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS probes(ts INTEGER, endpoint TEXT, ok INTEGER, ms INTEGER, code TEXT);
CREATE INDEX IF NOT EXISTS probes_ep ON probes(endpoint, ts);
CREATE INDEX IF NOT EXISTS probes_ts ON probes(ts);
CREATE TABLE IF NOT EXISTS uptime_daily(day INTEGER, endpoint TEXT, n INTEGER, ok INTEGER, ms INTEGER, PRIMARY KEY(day, endpoint));
CREATE TABLE IF NOT EXISTS fetch_log(endpoint TEXT PRIMARY KEY, last_ok INTEGER, last_err INTEGER, err TEXT,
  fails INTEGER, next_at INTEGER, bytes INTEGER);
-- aggregate visit counts (poascan/visits.py): daily totals only; no column can hold an IP, user agent, hash, path or URL
CREATE TABLE IF NOT EXISTS visit_views(day TEXT NOT NULL, grp TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('human','bot','agent')),
  views INTEGER NOT NULL DEFAULT 0 CHECK (views >= 0), PRIMARY KEY (day, grp, kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS visit_referrers(day TEXT NOT NULL, domain TEXT NOT NULL CHECK (length(domain) <= 64),
  views INTEGER NOT NULL DEFAULT 0 CHECK (views >= 0), PRIMARY KEY (day, domain)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS visit_uniques(day TEXT PRIMARY KEY, uniques INTEGER NOT NULL DEFAULT 0,
  segments INTEGER NOT NULL DEFAULT 1) WITHOUT ROWID;
-- daily event counts (1.23.0): every key comes from a fixed allowlist or pattern in visits.py (route template, tool name, prompt id, tag)
-- 1.26.44 adds 'pjoin' (/api/v1/prompts/join fetches by registry client id); 1.26.462 adds 'sdk' (SDK User-Agent, language and version only); init() rebuilds an older table to allow them
CREATE TABLE IF NOT EXISTS visit_counts(day TEXT NOT NULL, metric TEXT NOT NULL CHECK (metric IN ('api','mcp','client','prompt','tag','device','country','edge','search','404','5xx','ms','pjoin','sdk')),
  key TEXT NOT NULL CHECK (length(key) <= 64), n INTEGER NOT NULL DEFAULT 0 CHECK (n >= 0), PRIMARY KEY (day, metric, key)) WITHOUT ROWID;
-- daily network rollup (1.24.0, poascan/network.py): per UTC day aggregates of archived txs and snapshots, updated incrementally
CREATE TABLE IF NOT EXISTS network_daily(day INTEGER PRIMARY KEY, txs TEXT, snaps TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS network_first(addr TEXT PRIMARY KEY, ts INTEGER NOT NULL) WITHOUT ROWID;
-- private ops counters (1.26.26, poascan/opsinternal.py): the hosted route check per read, and upstream reads POAScan chose not to send
CREATE TABLE IF NOT EXISTS route_checks(ts INTEGER NOT NULL, route TEXT NOT NULL, code TEXT NOT NULL CHECK (length(code) <= 8), ms INTEGER, ok INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS route_checks_ts ON route_checks(ts);
-- signup check-ins (1.26.31, poascan/checkin.py): allowlisted version, client and step; the public poa1 address and a time.
-- No IP, user agent, URL, query string or key is ever stored.
CREATE TABLE IF NOT EXISTS checkin_counts(day TEXT NOT NULL, version TEXT NOT NULL CHECK (length(version) <= 8), client TEXT NOT NULL CHECK (length(client) <= 24),
  step TEXT NOT NULL CHECK (step IN ('start','joined')), n INTEGER NOT NULL DEFAULT 0 CHECK (n >= 0), PRIMARY KEY(day, version, client, step)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS checkin_addrs(addr TEXT PRIMARY KEY CHECK (addr LIKE 'poa1%' AND length(addr) <= 64), version TEXT NOT NULL CHECK (length(version) <= 8),
  client TEXT NOT NULL CHECK (length(client) <= 24), ts INTEGER NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS checkin_addrs_ts ON checkin_addrs(ts);
CREATE TABLE IF NOT EXISTS checkin_rates(day TEXT NOT NULL, version TEXT NOT NULL CHECK (length(version) <= 8), client TEXT NOT NULL CHECK (length(client) <= 24),
  route TEXT NOT NULL CHECK (route IN ('register','challenge','answer','mine','me')), n INTEGER NOT NULL DEFAULT 0 CHECK (n >= 0), PRIMARY KEY(day, version, client, route)) WITHOUT ROWID;
-- v2.4 probe check-ins (1.26.36): a count per day, version and client that an agent opened a link it built. The word is never stored.
CREATE TABLE IF NOT EXISTS checkin_probes(day TEXT NOT NULL, version TEXT NOT NULL CHECK (length(version) <= 8), client TEXT NOT NULL CHECK (length(client) <= 24),
  n INTEGER NOT NULL DEFAULT 0 CHECK (n >= 0), PRIMARY KEY(day, version, client)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS upstream_denials(day TEXT NOT NULL, endpoint TEXT NOT NULL CHECK (length(endpoint) <= 80), reason TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, endpoint, reason)) WITHOUT ROWID;
-- per-close agent rank snapshot (1.26, poascan/agents.py data ask 3b): top 200 addresses per metric at each close so the
-- rank page can show a prior-close rank; written lazily the first read after a new close, pruned to the last 8 closes.
CREATE TABLE IF NOT EXISTS agent_rank_snap(close_epoch INTEGER NOT NULL, metric TEXT NOT NULL CHECK (length(metric) <= 16),
  rank INTEGER NOT NULL, addr TEXT NOT NULL, value REAL NOT NULL, PRIMARY KEY(metric, close_epoch, addr)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS agent_rank_snap_rank ON agent_rank_snap(metric, close_epoch, rank);
"""

# 1.26.346: a live count of per-thread connections, for the private /ops/memory report. Each connection holds its own
# page cache (up to ~2 MB at the default cache_size), so this is the surest read on how much the pool weighs.
_conn_lock = threading.Lock()
_conn_live = 0

class _Closer:
    """1.26.357: closes its thread's connection when the thread ends. A thread-local value is dropped as soon as its
    thread exits, but the sqlite3 connection sits in a reference cycle with its statement cache, so it (and up to 2 MB
    of page cache) waited for a full GC. Short-lived threads that never call release() (the HTML refresh, live
    snapshot, chart and answer-sort workers) piled these up: 150 such threads held about 330 MB in a local test.
    This holder is not in the cycle, so it goes at once and closes the connection with it."""
    __slots__ = ("c",)
    def __init__(self, c): self.c = c
    def __del__(self):
        global _conn_live
        c, self.c = self.c, None
        if c is None: return
        try: c.close()
        except Exception: pass
        with _conn_lock: _conn_live -= 1

def conn():
    global _conn_live
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA journal_size_limit=%d" % WAL_LIMIT)   # 1.26.161: the WAL file is cut back to 16 MB after a checkpoint (it had grown to 77 MB)
        _local.c = c
        with _conn_lock: _conn_live += 1
        _local.h = _Closer(c)   # replaces (and closes) any earlier holder on this thread
    return c

def release():
    """Close this thread's connection (1.26.227). The server gives every request its own thread, and a connection left
    on a finished thread sits in a reference cycle with its statement cache until a full GC: under load about 90 of them
    (each with up to 2 MB of page cache) piled up and RSS grew about 6 MB/s. Request threads call this when they end."""
    global _conn_live
    c = getattr(_local, "c", None)
    h = getattr(_local, "h", None)
    if h is not None and h.c is c: h.c = None   # closed here, so the holder does not count it twice
    _local.h = None
    if c is not None:
        _local.c = None
        try: c.close()
        except Exception: pass
        with _conn_lock: _conn_live -= 1

def conn_stats():
    """Live per-thread connections and the page cache each holds, for /ops/memory (1.26.346). cache_size and page_size are
    read from this thread's connection (none is set, so every connection shares the default); est_cache_mb assumes that.
    cache_size is negative for a KiB budget, positive for a page count. Cheap: two pragmas, no walk, no upstream call."""
    try:
        c = conn()
        cs = c.execute("PRAGMA cache_size").fetchone()[0]
        ps = c.execute("PRAGMA page_size").fetchone()[0]
        kib = -cs if cs < 0 else (cs * ps) // 1024
        with _conn_lock: live = _conn_live
        return dict(live=live, cache_size=cs, page_size=ps, cache_kib_each=kib, est_cache_mb=(live * kib) // 1024)
    except Exception as e:
        return {"err": type(e).__name__}

def init():
    with _wlock:
        conn().executescript(SCHEMA)
        from .swap import store as _swap_store   # the swap module owns and migrates its own tables
        _swap_store.init(conn())
        from . import atp20 as _ATP
        _ATP.init(conn())
        from . import atp721 as _ATP721
        _ATP721.init(conn())
        _visit_counts_pjoin()
        _visit_counts_sdk()
        _segments()
        fl = {r[1] for r in conn().execute("PRAGMA table_info(fetch_log)")}   # 1.26.147: hard_err (the last failure that slows the feed), run401
        for col in ("hard_err", "run401"):
            if col not in fl: conn().execute(f"ALTER TABLE fetch_log ADD COLUMN {col} INTEGER")
        for t in ("forum_posts", "forum_comments"):   # LabLeak author edits set edited_at (shown publicly as an edit)
            if "edited_at" not in {r[1] for r in conn().execute(f"PRAGMA table_info({t})")}:
                conn().execute(f"ALTER TABLE {t} ADD COLUMN edited_at TEXT")
        conn().commit()
    try:   # 1.26.235: one receipt's seal txs by answer, without a scan of every tx detail
        conn().execute("CREATE INDEX IF NOT EXISTS tx_detail_assign ON tx_detail(json_extract(json, '$.body.assignment')) WHERE json_extract(json, '$.type') = 'grade-sealed'")
        conn().commit()
    except Exception: pass
    try:   # 1.26.252: graderpat.py filters grade_history by seg (WHERE seg=?); its only index starts with grader, so that scanned.
        conn().execute("CREATE INDEX IF NOT EXISTS grade_history_seg_close ON grade_history(seg, close)")   # gradehist._ensure() also makes it on a fresh DB; here it reaches the existing prod table on boot
        conn().commit()
    except Exception: pass   # the table is created lazily by gradehist._ensure() on a fresh DB; the index comes with it there
    from . import closestore as _CS   # 1.26.235: close records one row per close, rebuilt from the blobs when behind them (streamed)
    _CS.migrate()
    _regroup_reindex(_CS)

def _visit_counts_pjoin():
    """1.26.44: SQLite cannot change a CHECK in place, so a visit_counts table from before 'pjoin' is copied into a new one
    with the wider CHECK, in one transaction (every row kept, same columns and key). Runs once; a no-op afterwards."""
    c = conn(); r = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='visit_counts'").fetchone()
    if not r or "'pjoin'" in r[0]: return
    new = r[0].replace("'ms')", "'ms','pjoin')", 1).replace("visit_counts(", "visit_counts_new(", 1).replace("IF NOT EXISTS ", "", 1)
    if "'pjoin'" not in new: raise RuntimeError("visit_counts CHECK not recognised; not migrating")
    c.commit()
    c.executescript("BEGIN IMMEDIATE; DROP TABLE IF EXISTS visit_counts_new; " + new + "; INSERT INTO visit_counts_new(day,metric,key,n) SELECT day,metric,key,n FROM visit_counts;"
                    " DROP TABLE visit_counts; ALTER TABLE visit_counts_new RENAME TO visit_counts; COMMIT;")

def _visit_counts_sdk():
    """1.26.462: add 'sdk' to the visit_counts metric CHECK, same rebuild as _visit_counts_pjoin. Idempotent.
    After a prior rebuild SQLite stores the name quoted (CREATE TABLE "visit_counts"(), so a plain visit_counts( replace misses."""
    c = conn(); r = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='visit_counts'").fetchone()
    if not r or "'sdk'" in r[0]: return
    sql = r[0].replace("'pjoin')", "'pjoin','sdk')", 1)
    new = re.sub(r"CREATE TABLE (IF NOT EXISTS )?[\"']?visit_counts[\"']?\(", "CREATE TABLE visit_counts_new(", sql, count=1)
    if "'sdk'" not in new or "visit_counts_new(" not in new: raise RuntimeError("visit_counts CHECK not recognised; not migrating")
    c.commit()
    c.executescript("BEGIN IMMEDIATE; DROP TABLE IF EXISTS visit_counts_new; " + new + "; INSERT INTO visit_counts_new(day,metric,key,n) SELECT day,metric,key,n FROM visit_counts;"
                    " DROP TABLE visit_counts; ALTER TABLE visit_counts_new RENAME TO visit_counts; COMMIT;")

SEGMENT_INDEXES = ("CREATE INDEX IF NOT EXISTS txs_seg_type ON txs(segment, type, ts DESC)",
                   "CREATE INDEX IF NOT EXISTS txs_seg_from ON txs(segment, from_addr, ts DESC)")

def seg_case(col):
    """SQL CASE giving the segment of a UTC time column (segments.of_ts in SQL), from the segments config."""
    from . import segments as S
    parts = []
    for x in S.SEGMENTS[:-1]:
        if x.get("end_ts") is None: continue
        parts.append(f"WHEN COALESCE({col}, 0) != 0 AND {col} < {int(x['end_ts'])} THEN {int(x['n'])}")
    return "CASE " + " ".join(parts) + f" ELSE {int(S.CURRENT)} END" if parts else str(int(S.CURRENT))

def _segments():
    """Segments (poascan/segments.py, boundaries from segments.json). Idempotent, every row kept, run on every boot so a
    config change (a new segment or a moved boundary) is applied to what is already stored:
    * txs and answers carry a segment column, set from ts; rows whose segment no longer matches the config are reassigned.
      An insert trigger fills it for writers that omit it.
    * anchors is keyed PRIMARY KEY(segment, height, chain) (heights restart per segment); each row's segment follows
      segments.of_anchor.
    * close records: every record in the epochs blobs is regrouped by segments.of_record into its segment's blob
      ("epochs" for the current segment, "epochs:s<n>" for an archived one). Nothing is dropped: records are merged by
      (epoch, ts) and a blob is rewritten only when its set changes."""
    from . import segments as S
    c = conn(); c.commit()
    case = seg_case("ts")
    for t in ("txs", "answers"):
        if "segment" not in {r[1] for r in c.execute(f"PRAGMA table_info({t})")}:
            c.executescript(f"BEGIN IMMEDIATE; ALTER TABLE {t} ADD COLUMN segment INTEGER; COMMIT;")
        c.executescript(f"BEGIN IMMEDIATE; UPDATE {t} SET segment = {case} WHERE segment IS NOT {case}; COMMIT;")
        # an insert that names no segment (every writer but the indexer, tests, seeds) gets it from its ts, rebuilt each boot
        c.executescript(f"DROP TRIGGER IF EXISTS {t}_segment; CREATE TRIGGER {t}_segment AFTER INSERT ON {t} WHEN NEW.segment IS NULL "
                        f"BEGIN UPDATE {t} SET segment = {seg_case('NEW.ts')} WHERE rowid = NEW.rowid; END;")
    for x in SEGMENT_INDEXES: c.execute(x)
    cols = ("height", "chain", "tx", "state_root", "anchored_by", "memo", "anchored_at")
    r = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='anchors'").fetchone()
    if r and "segment" not in r[0]:
        rows = [dict(zip(cols, x)) for x in c.execute("SELECT " + ", ".join(cols) + " FROM anchors").fetchall()]
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DROP TABLE IF EXISTS anchors_new")
            c.execute("CREATE TABLE anchors_new(height INTEGER, chain TEXT, tx TEXT, state_root TEXT, anchored_by TEXT, memo TEXT, anchored_at TEXT, "
                      "segment INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(segment, height, chain))")
            c.executemany("INSERT OR IGNORE INTO anchors_new(height, chain, tx, state_root, anchored_by, memo, anchored_at, segment) VALUES(?,?,?,?,?,?,?,?)",
                          [tuple(a[k] for k in cols) + (S.of_anchor(a),) for a in rows])
            c.execute("DROP TABLE anchors"); c.execute("ALTER TABLE anchors_new RENAME TO anchors"); c.commit()
        except Exception:
            c.rollback(); raise
    elif r:
        move = [(S.of_anchor(dict(zip(cols, x[1:]))), x[0]) for x in c.execute("SELECT rowid, " + ", ".join(cols) + ", segment FROM anchors").fetchall()
                if S.of_anchor(dict(zip(cols, x[1:8]))) != x[8]]
        if move:
            c.execute("BEGIN IMMEDIATE"); c.executemany("UPDATE OR REPLACE anchors SET segment=? WHERE rowid=?", move); c.commit()
    _regroup_closes(c, S)
    c.commit()

def _blob_malformed(c, CS, k):
    """True when a leftover blobs row is not a stub and not a list of close records (empty list and null are fine)."""
    r = c.execute("SELECT json FROM blobs WHERE kind=?", (k,)).fetchone()
    if not r or r[0] is None: return False
    try: obj = json.loads(r[0])
    except Exception: return True
    if CS.is_stub(obj) or obj is None or obj == []: return False
    if not isinstance(obj, list): return True
    return any(e is not None and not isinstance(e, dict) for e in obj)

def _closes_need_regroup(c, S):
    """True when _regroup_closes would write anything: the same grouping it computes, from (epoch, ts, segment) only.
    1.26.325: close_rows are the store when present; leftover list blobs are still read. A stub with no rows is empty."""
    from . import closestore as CS
    CS.init()
    kinds = [r[0] for r in c.execute("SELECT kind FROM blobs WHERE kind='epochs' OR kind LIKE 'epochs:s%'").fetchall()]
    for r in c.execute("SELECT DISTINCT kind FROM close_rows WHERE kind='epochs' OR kind LIKE 'epochs:s%'").fetchall():
        if r[0] not in kinds: kinds.append(r[0])
    if not kinds: return False
    sig_of = lambda e: (e.get("epoch"), e.get("ts"), S.of_record(e)) if isinstance(e, dict) else None
    have = {}
    if any(_blob_malformed(c, CS, k) for k in kinds):
        return True
    for k in kinds:
        row_sigs = [(r[0], r[1], S.of_record({"epoch": r[0], "ts": r[1]}))
                    for r in c.execute("SELECT epoch, ts FROM close_rows WHERE kind=? ORDER BY pos", (k,)).fetchall()]
        if row_sigs:
            have[k] = row_sigs
            continue
        src = CS.blob_src(k)
        if src and src[1] <= CS.STUB_MAX:
            obj = None
            try:
                r = c.execute("SELECT json FROM blobs WHERE kind=?", (k,)).fetchone()
                obj = json.loads(r[0]) if r else None
            except Exception:
                obj = None
            if CS.is_stub(obj) or not obj:
                have[k] = []
                continue
            if not isinstance(obj, list):
                return True
            v = [sig_of(e) for e in obj]
            if None in v:
                return True
            have[k] = v
            continue
        # 1.26.236: streamed from the stored text in chunks (closestore.iter_blob), one record at a time; reading the
        # whole text first held it all at once (75 MB on prod at E23, 340 MB in the 5x growth bench) on every boot
        try: v = [sig_of(e) for e in CS.iter_blob(k, strict=True)]
        except ValueError: return True   # not a plain list of records: the full path below handles it exactly as before
        if None in v:
            if v: return True   # not a plain list of records: the full path below handles it exactly as before
            v = []
        have[k] = v
    by, seen = {}, set()
    for k in sorted(have, key=lambda k: (k != "epochs", k)):
        for ep, ts, n in have[k]:
            if (ep, ts) in seen: continue
            seen.add((ep, ts)); by.setdefault(n, []).append((ep, ts))
    want = {S.blob_kind(n): rows for n, rows in by.items()}
    for k, rows in want.items():
        if k not in have or sorted((ep, ts) for ep, ts, _ in have[k]) != sorted(rows): return True
    if any(k not in want and have[k] for k in have): return True
    return "epochs" not in want and "epochs" not in have

_REGROUP_REINDEX = []   # kinds whose pend_ix is rebuilt after db.init releases the write lock

def _regroup_reindex(CS):
    """pend_ix for kinds _regroup_closes moved (cannot run under db.init's write lock)."""
    kinds = list(dict.fromkeys(_REGROUP_REINDEX)); _REGROUP_REINDEX.clear()
    for k in kinds:
        CS._index(k, full=True)   # regrouped rows: never incremental

def _records_of_kind(c, CS, k):
    """Full close records of one kind: close_rows when present (raw sha/bytes kept), else a leftover list blob."""
    rows = c.execute("SELECT slim, pending, ppos, raw_sha256, raw_bytes FROM close_rows WHERE kind=? ORDER BY pos", (k,)).fetchall()
    if rows:
        out = []
        for slim, pending, ppos, raw_sha, raw_b in rows:
            e = CS.join(json.loads(CS._txt(slim)), json.loads(CS._txt(pending)) if pending is not None else None, ppos)
            if raw_sha or raw_b is not None:
                if not isinstance(e, dict): e = {"_val": e}
                e = dict(e); e["_raw"] = (raw_sha, raw_b)
            out.append(e)
        return out
    r = c.execute("SELECT json FROM blobs WHERE kind=?", (k,)).fetchone()
    if not r or r[0] is None: return []
    try: obj = json.loads(r[0])
    except Exception: return []
    if CS.is_stub(obj) or not isinstance(obj, list): return []
    return [e for e in obj if isinstance(e, dict)]

def _regroup_closes(c, S):
    # 1.26.230: every boot used to json.loads every close record blob (segment 2 alone 176 MB parsed) only to find, almost
    # always, that nothing moved. The check now reads each record's (epoch, ts) one at a time and keeps nothing else; the
    # full parse below runs only when a record has to move.
    # 1.26.325: when close_rows are the store, records are regrouped there and the blobs row stays a stub. A leftover
    # full-list blob is still read, then written as close_rows plus a stub (the raw list is not written back).
    if not _closes_need_regroup(c, S): return
    from . import closestore as CS
    CS.init()
    kinds = {}
    for k, ts, j in c.execute("SELECT kind, ts, json FROM blobs WHERE kind='epochs' OR kind LIKE 'epochs:s%'").fetchall():
        kinds[k] = (ts, _records_of_kind(c, CS, k))
    for r in c.execute("SELECT DISTINCT kind FROM close_rows WHERE kind='epochs' OR kind LIKE 'epochs:s%'").fetchall():
        if r[0] not in kinds:
            kinds[r[0]] = (int(time.time()), _records_of_kind(c, CS, r[0]))
    if not kinds: return
    by, seen = {}, set()
    for k in sorted(kinds, key=lambda k: (k != "epochs", k)):   # a record present in two blobs is kept once
        for e in kinds[k][1]:
            if not isinstance(e, dict): continue
            key = (e.get("epoch"), e.get("ts"))
            if key in seen: continue
            seen.add(key); by.setdefault(S.of_record(e), []).append(e)
    want = {S.blob_kind(n): sorted(rows, key=lambda e: int(e.get("epoch", 0))) for n, rows in by.items()}
    sig = lambda rows: sorted((e.get("epoch"), e.get("ts")) for e in rows)
    now = int(time.time()); changed = []
    for k, rows in want.items():
        if k not in kinds or sig(kinds[k][1]) != sig(rows):
            changed.append((k, rows, kinds.get(k, (now,))[0] if k != "epochs" else now))
    seen_k = {k for k, _, _ in changed}
    for k in kinds:
        if k in seen_k:
            continue
        if _blob_malformed(c, CS, k):
            changed.append((k, want.get(k, []), kinds.get(k, (now,))[0] if k != "epochs" else now))
            seen_k.add(k)
            continue
        if k not in want and kinds[k][1]:
            changed.append((k, [], now))
            seen_k.add(k)
    if "epochs" not in want and "epochs" not in kinds:
        changed.append(("epochs", [], now))
    if not changed: return
    c.execute("BEGIN IMMEDIATE")
    try:
        for k, rows, ts in changed:
            c.execute("DELETE FROM close_rows WHERE kind=?", (k,))
            for i, e in enumerate(rows):
                c.execute(CS.INS, _clean(CS._row(k, i, e)))
            stub = json.dumps(CS.stub_obj(len(rows)))
            c.execute("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,?)", (k, ts, stub))
            c.execute("INSERT OR REPLACE INTO close_meta(kind, src_ts, src_len, n, ver) VALUES(?,?,?,?,?)",
                      (k, ts, len(stub), len(rows), CS.STUB_V))
        c.commit()
    except Exception:
        c.rollback(); raise
    for k, rows, ts in changed:
        _bump(k)
        CS._ver[k] = CS._ver.get(k, 0) + 1
        CS._lru.clear()
        CS._gen[k] = blob_gen(k)
        _REGROUP_REINDEX.append(k)

def _clean(a):
    """No PoA key is ever stored: key-shaped tokens in any written string are redacted (poascan/keysafe.py)."""
    if isinstance(a, (list, tuple)): return type(a)(_clean(x) for x in a)
    return _KS.redact(a) if isinstance(a, str) else a

GEN = [0]   # bumped on every write; short read memos (maint.grading_state) key on it so a write is seen at once
SWAP_GEN = [0]   # perf-memory-hotpath: a monotonic generation bumped ONLY when a write touches a swap table
                 # (swaps / swap_events / swap_node_fills). swap/api._version() keys on this under
                 # POASCAN_SWAP_VER_GEN instead of per-read COUNT/SUM/MAX full scans, so a fx/tx/fetch_log
                 # write does not invalidate the swap read cache. Additive: nothing reads it with the flag off.
def swap_gen():
    return SWAP_GEN[0]
def _bump_swap_gen(sql):
    if isinstance(sql, str) and "swap" in sql:   # over-bump (never under-bump) is safe: at worst one extra rebuild
        SWAP_GEN[0] += 1

BIG_ARG = 1 << 20

def _has_big(args, many):
    rows = args if many else (args,)
    return any(isinstance(v, (str, bytes)) and len(v) > BIG_ARG for r in rows for v in (r if isinstance(r, (list, tuple)) else ()))

def _big_conn():
    """A connection for one write with a large value, closed right after (1.26.237). SQLite keeps a statement's bound
    values until that statement runs again, and the sqlite3 module caches statements per connection: a thread that
    once stored the close record list (80 MB) kept a copy of it bound in its INSERT for good, about 80 MB of RSS per
    writer thread after every close."""
    c = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA journal_size_limit=%d" % WAL_LIMIT)   # 1.26.464: this connection runs the biggest transactions (pend_ix rebuild), so it must also cut the WAL back when it restarts it
    return c

def _req_nowait():
    """True on a visitor or crawler request thread. Those threads must not wait on the SQLite write lock."""
    try:
        from . import indexer as _I
        ip = getattr(_I.CLIENT, "ip", None)
        return ip not in (None, "warm", "refresh")
    except Exception:
        return False

WLOCK_WARN_S = 5   # WS38 item 2: log a background write-lock wait over this many seconds (diagnostic only, no semantics change)

def _ws38_db():
    try:
        from . import swapv2 as _V2
        return _V2.ws38_r18_fixes_on()
    except Exception:
        return False

def write(sql, args=(), many=False):
    if _req_nowait(): return try_write(sql, args, many)
    args = [_clean(r) for r in args] if many else _clean(args)
    big = _has_big(args, many)
    _t0 = time.time() if _ws38_db() else None   # WS38 item 2 (flag off: None, no timing, byte-identical): measure the lock wait
    with _wlock:
        if _t0 is not None:
            _w = time.time() - _t0
            if _w > WLOCK_WARN_S:
                import logging
                logging.getLogger("poascan.db").warning("write-lock wait %.1fs on a background write", _w)
        GEN[0] += 1; _bump_swap_gen(sql); c = _big_conn() if big else conn()
        try:
            if many: c.executemany(sql, args)
            else: c.execute(sql, args)
            c.commit()
        finally:
            if big: c.close()
    return True

def try_write(sql, args=(), many=False):
    """Like write, but returns False at once when the write lock is held. Read paths use this for telemetry and cache fills."""
    if not _wlock.acquire(blocking=False): return False
    try:
        args = [_clean(r) for r in args] if many else _clean(args)
        big = _has_big(args, many)
        GEN[0] += 1; _bump_swap_gen(sql); c = _big_conn() if big else conn()
        try:
            if many: c.executemany(sql, args)
            else: c.execute(sql, args)
            c.commit()
        finally:
            if big: c.close()
        return True
    finally:
        _wlock.release()

def write_tx(stmts):
    """Several statements in one transaction under the write lock: [(sql, args, many), ...]."""
    stmts = [(sql, [_clean(r) for r in args] if many else _clean(args), many) for sql, args, many in stmts]
    big = any(_has_big(args, many) for _, args, many in stmts)
    nowait = _req_nowait()
    if not _wlock.acquire(blocking=not nowait): return False
    try:
        GEN[0] += 1
        for sql, _a, _m in stmts: _bump_swap_gen(sql)
        c = _big_conn() if big else conn()
        try:
            for sql, args, many in stmts:
                if many:
                    if args: c.executemany(sql, args)
                else: c.execute(sql, args)
            c.commit()
        except Exception:
            c.rollback(); raise
        finally:
            if big: c.close()
        return True
    finally:
        _wlock.release()

def q(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]

def qi(sql, args=()):
    """Rows one at a time (sqlite3.Row: r["col"] or r[0]) for a scan whose result is folded as it goes: q() holds every
    row twice (fetchall plus the dicts) before the caller sees the first (1.26.236)."""
    yield from conn().execute(sql, args)

def q1(sql, args=()):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None

def q1_fast(sql, args=(), default=None, busy_ms=2000):
    """WS34 Addendum 1 C6: a request-path read that waits at most busy_ms for the SQLite lock (not the 30 s default) and
    returns `default` when the database is locked by a long writer or the read errors, so the request releases its heavy
    slot and falls back to a stored / last-good value instead of blocking. A dedicated short-timeout read connection,
    closed after use. Only called on the request path with the hardening flag on; off, callers use q1()."""
    try:
        c = sqlite3.connect(DB_PATH, timeout=busy_ms / 1000.0, check_same_thread=False)
    except Exception:
        return default
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=%d" % int(busy_ms))
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else default
    except sqlite3.OperationalError:
        return default   # database is locked past the short busy timeout: fall back, never hold the slot 30 s
    except Exception:
        return default
    finally:
        try: c.close()
        except Exception: pass

# 1.26.180: blobs.ts is whole seconds, and _regroup_closes keeps a segment blob's old ts, so ts alone cannot tell two copies
# apart. Every blob write in this process bumps its kind's generation; readers that cache a parsed blob key on (ts, gen).
_blob_gen = {}
def blob_gen(kind): return _blob_gen.get(kind, 0)
def _bump(kind): _blob_gen[kind] = _blob_gen.get(kind, 0) + 1

def put_blob(kind, obj):
    if isinstance(obj, list) and len(obj) > 1:
        stored = _put_list(kind, obj)
        if stored is True: _bump(kind); return
        if stored is None: return
    if write("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,?)", (kind, int(time.time()), json.dumps(obj))): _bump(kind)

def _list_parts(obj):
    """json.dumps(obj) of a list, one redacted element at a time (same text: default separators, ASCII only)."""
    yield "["
    for i, e in enumerate(obj): yield (", " if i else "") + _KS.redact(json.dumps(e))
    yield "]"

def _put_list(kind, obj):
    """A list whose text is over BIG_ARG is written in 1 MB pieces into a value of its exact size (1.26.238). Building the
    whole text cost about 3 times its size at once (the string, the sqlite3 module's bound copy, SQLite's own copy):
    about +280 MB at each close for the 94 MB close record list. The stored bytes are the same text json.dumps gives
    (stored as a BLOB; every reader parses it with json.loads or reads it by blobopen). False when it is small."""
    n = sum(len(t) for t in _list_parts(obj))
    if n <= BIG_ARG: return False
    nowait = _req_nowait()
    if not _wlock.acquire(blocking=not nowait): return None   # request thread: skip rather than wait
    try:
        GEN[0] += 1; c = _big_conn()
        try:
            rid = c.execute("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,zeroblob(?))", (kind, int(time.time()), n)).lastrowid
            with c.blobopen("blobs", "json", rid) as b:
                buf, k, at = [], 0, 0
                for t in _list_parts(obj):
                    buf.append(t); k += len(t)
                    if k >= BIG_ARG:
                        w = "".join(buf).encode("ascii"); b.write(w); at += len(w); buf, k = [], 0
                w = "".join(buf).encode("ascii"); b.write(w); at += len(w)
            if at != n: raise ValueError("close list text changed while it was written")
            c.commit()
        except Exception:
            c.rollback(); raise
        finally:
            c.close()
        return True
    finally:
        _wlock.release()

def touch_blob(kind):
    """Move a blob's stored time without rewriting it (1.26.229: a close list re-read that brought nothing new)."""
    write("UPDATE blobs SET ts=? WHERE kind=?", (int(time.time()), kind))

def get_blob(kind):
    r = q1("SELECT ts, json FROM blobs WHERE kind=?", (kind,))
    return (json.loads(r["json"]), r["ts"]) if r else (None, None)

def add_snap(kind, obj, ts=None):
    write("INSERT INTO snaps(kind, ts, json) VALUES(?,?,?)", (kind, int(ts or time.time()), json.dumps(obj)))


# ---- 1.26.464: bounded WAL. On Dec 8 2026 the WAL reached 1.7 GB beside a 7.7 GB DB on a 10 GB volume and the disk filled.
# A WAL only shrinks when a checkpoint has copied every frame back AND no reader still pins an older snapshot; with
# many overlapping request threads the automatic PASSIVE checkpoint can go a long time without that quiet moment.
# This thread checks the file size every WAL_CKPT_S: over WAL_SOFT it runs a PASSIVE checkpoint, over WAL_HARD a
# TRUNCATE one (waits up to WAL_BUSY_MS for readers, then gives up and tries again next round). It holds no lock of
# ours, never reads a table, and never runs while the WAL is small.
WAL_CKPT_S = int(os.environ.get("POASCAN_WAL_CKPT_S", "30"))   # Dec 9 2026: 60 -> 30 s (peaks of 256 MB at 60 s)
WAL_SOFT = 8 * 1024 * 1024
WAL_HARD = 64 * 1024 * 1024
WAL_BUSY_MS = 2000
WAL_WARN = 256 * 1024 * 1024
_wal = {"runs": 0, "truncates": 0, "busy": 0, "last_ts": None, "last_mode": None, "size_before": None, "size_after": None, "max_seen": 0}
_wal_thread = None

def wal_size():
    try: return os.path.getsize(DB_PATH + "-wal")
    except OSError: return 0

def wal_checkpoint_once(soft=None, hard=None):
    """One pass: nothing when the WAL is below `soft`, PASSIVE below `hard`, TRUNCATE at or above it.
    Returns (mode, busy, size_before, size_after); mode None when it did nothing. Never raises."""
    soft = WAL_SOFT if soft is None else soft; hard = WAL_HARD if hard is None else hard
    before = wal_size()
    _wal["max_seen"] = max(_wal["max_seen"], before)
    if before < soft: return (None, 0, before, before)
    mode = "TRUNCATE" if before >= hard else "PASSIVE"
    busy = 0
    try:
        c = sqlite3.connect(DB_PATH, timeout=WAL_BUSY_MS / 1000.0, isolation_level=None)
        try:
            c.execute("PRAGMA busy_timeout=%d" % WAL_BUSY_MS)
            c.execute("PRAGMA journal_size_limit=%d" % WAL_LIMIT)
            busy = c.execute("PRAGMA wal_checkpoint(%s)" % mode).fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        busy = 1
    after = wal_size()
    _wal.update(runs=_wal["runs"] + 1, last_ts=int(time.time()), last_mode=mode, size_before=before, size_after=after)
    if mode == "TRUNCATE": _wal["truncates"] += 1
    if busy: _wal["busy"] += 1
    return (mode, busy, before, after)

def _wal_loop():
    import logging
    log = logging.getLogger("poascan.wal")
    last_warn = 0
    while True:
        time.sleep(WAL_CKPT_S)
        try:
            mode, busy, before, after = wal_checkpoint_once()
            if after >= WAL_WARN and time.time() - last_warn > 600:
                last_warn = time.time()
                log.warning("WAL %d MB after a %s checkpoint (busy=%s): a reader or a long write is holding it open", after >> 20, mode, busy)
        except Exception:
            pass

def start_wal_checkpointer():
    """Start the checkpoint thread once (server main). Safe to call twice."""
    global _wal_thread
    if _wal_thread is not None and _wal_thread.is_alive(): return _wal_thread
    _wal_thread = threading.Thread(target=_wal_loop, daemon=True, name="walckpt"); _wal_thread.start()
    return _wal_thread

def wal_stats():
    d = dict(_wal); d["wal_bytes"] = wal_size(); d["limit_bytes"] = WAL_LIMIT; d["every_s"] = WAL_CKPT_S
    return d


# ---- Dec 9 2026: txs_from(from_addr, ts DESC) and txs_to(to_addr, ts DESC) were strict prefixes of txs_from_k and
# txs_to_k (same columns in the same order, plus id DESC), so every lookup they served is served the same way by the
# longer index. Together about 411 MB on prod. Dropped off the boot path (a DROP walks every page), from a thread.
REDUNDANT_INDEXES = ("txs_from", "txs_to")

def drop_redundant_indexes():
    """Drop each index in REDUNDANT_INDEXES that still exists. Idempotent. Returns the names dropped."""
    out = []
    for ix in REDUNDANT_INDEXES:
        if q1("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (ix,)):
            write(f"DROP INDEX IF EXISTS {ix}"); out.append(ix)
    return out

def start_index_cleanup(delay_s=None):
    delay_s = int(os.environ.get("POASCAN_IXDROP_DELAY_S", "180")) if delay_s is None else delay_s
    def run():
        import logging
        time.sleep(delay_s)
        try:
            d = drop_redundant_indexes()
            if d: logging.getLogger("poascan.db").info("dropped redundant indexes: %s", ", ".join(d))
        except Exception as e:
            logging.getLogger("poascan.db").warning("index cleanup: %s", type(e).__name__)
    t = threading.Thread(target=run, daemon=True, name="ixdrop"); t.start(); return t
