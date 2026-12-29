"""WS42 item 1: durable change tracking for the unofficial ATP-20, ATP-721 and AC1 replays.

On origin/main the atp20, atp721 and ac1art jobs each rescan their archive memos in full every 300 s and
rewrite every derived row, even when nothing changed, which was most of the write-lock storm in the Dec 28
dumps. Under POASCAN_WS42_OVERLOAD_RELIEF the periodic jobs instead read a small durable dirty queue:

* Every archive write path that stores a relevant transfer memo records the txid into `ws42_dirty`, with an
  independent pending flag per consumer, in the SAME transaction as the archive write (upsert_txs builds one
  combined write), so a change is never acknowledged without its dirty entry and vice versa.
* The first enabled run reconciles the gap the existing rowid watermarks left, in bounded rowid chunks (at
  most 500 matching rows per chunk) across periodic runs, because earlier boot-only incremental passes may
  have missed an in-place change (a `final` flip, a late memo, a late `tx_detail` nonce or anchor).
* After reconciliation each run ingests only the queued, deduplicated ids by indexed id lookup, bounded to
  200 changed rows per transaction, advancing cursors and clearing flags only after a successful ingest.

The schema and all of these writes exist only when the flag is on. The watermark blobs the incremental
backfill keeps are untouched, so disabling the flag returns to the full periodic backfills. On a disabled
start a prior active state is marked inactive with one write and tracking stops; the next enabled run
repeats the bounded reconciliation.
"""
import threading, time
from . import db, ws42 as WS42

STATE = "ws42:track"
MAX_RECON = 500   # relevant rows per reconciliation chunk, spread across periodic runs
MAX_BATCH = 200   # queued ids ingested per transaction (the write lock is released between batches)
FAMS = ("20", "721", "ac1")
_COL = {"20": "p20", "721": "p721", "ac1": "pac1"}
_LIKE = {"20": "ATP-20|%", "721": "ATP-721|%", "ac1": "AC1|%"}
_PREFIX = {"20": "ATP-20|", "721": "ATP-721|", "ac1": "AC1|"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ws42_dirty(
  txid TEXT PRIMARY KEY, p20 INTEGER NOT NULL DEFAULT 0, p721 INTEGER NOT NULL DEFAULT 0,
  pac1 INTEGER NOT NULL DEFAULT 0, ts INTEGER);
CREATE INDEX IF NOT EXISTS ws42_dirty_p20 ON ws42_dirty(txid) WHERE p20=1;
CREATE INDEX IF NOT EXISTS ws42_dirty_p721 ON ws42_dirty(txid) WHERE p721=1;
CREATE INDEX IF NOT EXISTS ws42_dirty_pac1 ON ws42_dirty(txid) WHERE pac1=1;
"""

_lock = threading.Lock()
_inited = [False]
_UPSERT = ("INSERT INTO ws42_dirty(txid,p20,p721,pac1,ts) VALUES(?,?,?,?,?) "
           "ON CONFLICT(txid) DO UPDATE SET p20=MAX(p20,excluded.p20), p721=MAX(p721,excluded.p721), "
           "pac1=MAX(pac1,excluded.pac1), ts=excluded.ts")


def _ensure():
    """Create the dirty-queue schema once. Only ever called from WS42-gated code, so the table exists only when
    the flag is or was on."""
    if _inited[0]:
        return
    with _lock:
        if _inited[0]:
            return
        try:
            db.conn().executescript(SCHEMA)
            _inited[0] = True
        except Exception:
            pass


def fams_for_memo(memo):
    """The consumer families a transfer memo is relevant to (the prefixes are mutually exclusive)."""
    if not memo:
        return ()
    for f in FAMS:
        if memo.startswith(_PREFIX[f]):
            return (f,)
    return ()


def dirty_rows(rows):
    """WS42: the ws42_dirty upsert rows for an upsert_txs batch. A txid is queued for a family when the incoming
    memo carries that family's prefix, or when the txid already has a row in that family's ops table (so a later
    copy that omits the memo, or a late final flip, is still picked up). An ordinary unrelated transaction adds
    nothing. Returns [] when nothing relevant is in the batch. Reads outside the write lock."""
    _ensure()
    flags = {}   # txid -> [p20, p721, pac1]
    for t in rows or []:
        tid = (t.get("id") if isinstance(t, dict) else None) or (t.get("id") if hasattr(t, "get") else None)
        if not tid:
            continue
        memo = t.get("memo") if hasattr(t, "get") else None
        for f in fams_for_memo(memo or ""):
            flags.setdefault(tid, [0, 0, 0])[FAMS.index(f)] = 1
    ids = [t.get("id") for t in rows or [] if hasattr(t, "get") and t.get("id")]
    if ids:
        for fam, table in (("20", "atp20_ops"), ("721", "atp721_ops")):
            try:
                have = {r["txid"] for r in db.q(
                    f"SELECT txid FROM {table} WHERE txid IN ({','.join('?' * len(ids))})", tuple(ids))}
            except Exception:
                have = set()
            for tid in have:
                flags.setdefault(tid, [0, 0, 0])[FAMS.index(fam)] = 1
    now = int(time.time())
    return [(tid, f[0], f[1], f[2], now) for tid, f in flags.items()]


def dirty_statement(rows):
    """WS42: (sql, params, many) to enqueue a batch's relevant txids, for upsert_txs to run in one transaction
    with the txs write, or None when nothing in the batch is relevant."""
    rws = dirty_rows(rows)
    if not rws:
        return None
    return (_UPSERT, rws, True)


def record(rows):
    """WS42: enqueue a batch's relevant txids in their own transaction (reconciliation and other non-atomic
    callers). upsert_txs uses dirty_statement() instead so the enqueue shares the archive write's transaction."""
    st = dirty_statement(rows)
    if st:
        db.write(st[0], st[1], many=True)


def _state():
    return db.get_blob(STATE)[0] or {}


def _put_state(d):
    db.put_blob(STATE, d)


def mark_inactive_if_present():
    """WS42 disabled start: if a prior enabled run left tracking state, mark it inactive with one write and stop;
    the next enabled run repeats the bounded reconciliation. A disabled start with no state writes nothing."""
    try:
        st = _state()
    except Exception:
        return
    if st.get("active"):
        _put_state(dict(st, active=False))


def _tip(like):
    r = db.q1("SELECT MAX(rowid) AS mx FROM txs WHERE type='transfer' AND memo LIKE ?", (like,))
    return int((r and r["mx"]) or 0)


def consume(fam, ingest_fn):
    """WS42: drive one family's incremental catch-up. Returns the number of rows ingested this run (0 means a true
    no-op: nothing reconciled and nothing queued, so the caller writes nothing and does not replay).

    First the bounded reconciliation: one rowid chunk (<=MAX_RECON relevant rows above the per-family reconcile
    cursor) is ingested and the cursor advanced only after success, until it reaches the tip captured when WS42
    was first enabled. Then the queued ids for this family are ingested in <=MAX_BATCH transactions, each clearing
    its flags only after a successful ingest, releasing the write lock between batches. ingest_fn(rows) ingests a
    list of txs rows without replaying (the atp_flush job coalesces one combined replay)."""
    _ensure()
    st = _state()
    key = "r" + fam
    tipkey = "tip" + fam
    activated = bool(st.get("active"))
    like = _LIKE[fam]
    n = 0
    if not activated:
        # First enabled run (or a re-enable after a disabled start cleared `active`): snapshot the tip and start
        # reconciling from 0 so any change the boot-only incremental missed is re-derived.
        st = dict(st, active=True)
        for f in FAMS:
            st.setdefault("r" + f, 0)
            st.setdefault("tip" + f, _tip(_LIKE[f]))
        _put_state(st)
    cursor = int(st.get(key) or 0)
    tip = int(st.get(tipkey) or 0)
    if cursor < tip:
        rows = [dict(r) for r in db.q(
            "SELECT t.id, t.type, t.from_addr, t.to_addr, t.amount, t.memo, t.ts, t.final, t.source, "
            "CAST(json_extract(d.json, '$.body.nonce') AS INTEGER) AS nonce "
            "FROM txs t LEFT JOIN tx_detail d ON d.id = t.id "
            "WHERE t.type='transfer' AND t.memo LIKE ? AND t.rowid > ? AND t.rowid <= ? "
            "ORDER BY t.rowid ASC LIMIT ?", (like, cursor, tip, MAX_RECON))]
        last_rowid = cursor
        if rows:
            r2 = db.q1("SELECT MAX(rowid) AS mx FROM txs WHERE type='transfer' AND memo LIKE ? AND rowid > ? AND rowid <= ?",
                       (like, cursor, tip))
            last_rowid = int((r2 and r2["mx"]) or tip)
            n += ingest_fn(rows) or 0
        else:
            last_rowid = tip
        _put_state(dict(_state(), **{key: last_rowid}))
    # queued ids (deduplicated by the PK), one bounded batch per loop, lock released between batches
    col = _COL[fam]
    while True:
        ids = [r["txid"] for r in db.q(
            f"SELECT txid FROM ws42_dirty WHERE {col}=1 ORDER BY txid LIMIT ?", (MAX_BATCH,))]
        if not ids:
            break
        rows = [dict(r) for r in db.q(
            "SELECT t.id, t.type, t.from_addr, t.to_addr, t.amount, t.memo, t.ts, t.final, t.source, "
            "CAST(json_extract(d.json, '$.body.nonce') AS INTEGER) AS nonce "
            f"FROM txs t LEFT JOIN tx_detail d ON d.id = t.id WHERE t.id IN ({','.join('?' * len(ids))})",
            tuple(ids))]
        n += ingest_fn(rows) or 0
        # clear this family's flag for the consumed ids, then drop rows no consumer still needs
        db.write(f"UPDATE ws42_dirty SET {col}=0 WHERE txid IN ({','.join('?' * len(ids))})", tuple(ids))
        db.write(f"DELETE FROM ws42_dirty WHERE txid IN ({','.join('?' * len(ids))}) AND p20=0 AND p721=0 AND pac1=0",
                 tuple(ids))
        time.sleep(0)
        if len(ids) < MAX_BATCH:
            break
    return n


def ac1_pending():
    """WS42: the AC1 cids with a queued relevant change, and whether the first-run reconciliation is still in
    progress. job_ac1art uses this to skip the discovery scans, rebuild and listing write when nothing changed."""
    _ensure()
    st = _state()
    reconciling = (not st.get("active")) or int(st.get("rac1") or 0) < int(st.get("tipac1") or 0)
    ids = [r["txid"] for r in db.q("SELECT txid FROM ws42_dirty WHERE pac1=1")]
    cids = set()
    if ids:
        try:
            from . import ac1art as _ART
            for r in db.q(f"SELECT memo FROM txs WHERE id IN ({','.join('?' * len(ids))})", tuple(ids)):
                p = _ART.parse_ac1_art(r["memo"] or "")
                if p and p.get("cid"):
                    cids.add(p["cid"])
        except Exception:
            pass
    return cids, reconciling


def ac1_ack():
    """WS42: clear the AC1 pending flag after a successful rebuild, and advance its reconciliation cursor one
    chunk. Called by job_ac1art once it has invalidated the affected works and rebuilt the listing."""
    _ensure()
    st = _state()
    if not st.get("active"):
        st = dict(st, active=True)
        for f in FAMS:
            st.setdefault("r" + f, 0)
            st.setdefault("tip" + f, _tip(_LIKE[f]))
        _put_state(st)
    cursor = int(st.get("rac1") or 0)
    tip = int(st.get("tipac1") or 0)
    if cursor < tip:
        r = db.q1("SELECT MAX(rowid) AS mx FROM (SELECT rowid FROM txs WHERE type='transfer' AND memo LIKE ? "
                  "AND rowid > ? AND rowid <= ? ORDER BY rowid ASC LIMIT ?)", (_LIKE["ac1"], cursor, tip, MAX_RECON))
        nxt = int((r and r["mx"]) or tip)
        _put_state(dict(_state(), rac1=nxt))
    db.write("UPDATE ws42_dirty SET pac1=0 WHERE pac1=1")
    db.write("DELETE FROM ws42_dirty WHERE p20=0 AND p721=0 AND pac1=0")
