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
  pac1 INTEGER NOT NULL DEFAULT 0, ts INTEGER, gen INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ws42_dirty_p20 ON ws42_dirty(txid) WHERE p20=1;
CREATE INDEX IF NOT EXISTS ws42_dirty_p721 ON ws42_dirty(txid) WHERE p721=1;
CREATE INDEX IF NOT EXISTS ws42_dirty_pac1 ON ws42_dirty(txid) WHERE pac1=1;
"""

_lock = threading.Lock()
_inited = [False]
# WS42 item 4: each enqueue bumps `gen`, so a consumer that reads (txid, gen) and later clears only the gen it read
# never erases a change written between its read and its clear (a new write bumps gen and the conditional clear misses).
_UPSERT = ("INSERT INTO ws42_dirty(txid,p20,p721,pac1,ts,gen) VALUES(?,?,?,?,?,1) "
           "ON CONFLICT(txid) DO UPDATE SET p20=MAX(p20,excluded.p20), p721=MAX(p721,excluded.p721), "
           "pac1=MAX(pac1,excluded.pac1), ts=excluded.ts, gen=ws42_dirty.gen+1")


def _ensure():
    """Create the dirty-queue schema once. Only ever called from WS42-gated code, so the table exists only when
    the flag is or was on. An existing table from an earlier build is migrated to carry the generation column."""
    if _inited[0]:
        return
    with _lock:
        if _inited[0]:
            return
        try:
            db.conn().executescript(SCHEMA)
            try:   # WS42 item 4: add the generation column to a table created before it existed (idempotent)
                cols = {r["name"] for r in db.q("PRAGMA table_info(ws42_dirty)")}
                if "gen" not in cols:
                    db.conn().execute("ALTER TABLE ws42_dirty ADD COLUMN gen INTEGER NOT NULL DEFAULT 0")
            except Exception:
                pass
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
    """WS42: the ws42_dirty upsert rows for an upsert_txs (or tx_detail) batch. A txid is queued for a family when
    the incoming memo carries that family's prefix. When the incoming copy omits the memo (a later copy, or a
    tx_detail-only write), the family is resolved from the memo already stored on the txs row, so a late final flip
    or late detail still picks up ATP-20, ATP-721 AND AC1 (there is no AC1 ops table, so this is the only path that
    catches a memo-less AC1 copy; it also catches ATP transactions not yet in an ops table). An ordinary unrelated
    transaction adds nothing: one txs lookup resolves only the ids whose incoming memo was absent, so a batch of
    unrelated rows no longer queries both ATP ops tables. Returns [] when nothing relevant is in the batch. Reads
    outside the write lock."""
    _ensure()
    flags = {}   # txid -> [p20, p721, pac1]
    missing = []   # ids whose incoming memo carries no family prefix: resolve the family from the stored txs row
    for t in rows or []:
        if not hasattr(t, "get"):
            continue
        tid = t.get("id")
        if not tid:
            continue
        fams = fams_for_memo(t.get("memo") or "")
        if fams:
            for f in fams:
                flags.setdefault(tid, [0, 0, 0])[FAMS.index(f)] = 1
        else:
            missing.append(tid)
    if missing:
        try:
            have = db.q(f"SELECT id, memo FROM txs WHERE id IN ({','.join('?' * len(missing))})", tuple(missing))
        except Exception:
            have = []
        for r in have:
            for f in fams_for_memo(r["memo"] or ""):
                flags.setdefault(r["id"], [0, 0, 0])[FAMS.index(f)] = 1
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


def _activate():
    """WS42 item 2: perform the inactive->active transition exactly once, under _lock, so concurrent family jobs
    cannot each partially initialize or overwrite the others' cursors. On the transition ALL three reconcile cursors
    are reset to 0 and fresh tips captured, so anything changed while the flag was disabled (a disabled start cleared
    `active`) is rescanned from the start. Returns the current state. A no-op (returns the live state) when already
    active, so the second and third consumers in a run keep the first's reset instead of re-snapshotting the tips."""
    with _lock:
        st = _state()
        if st.get("active"):
            return st
        st = dict(st, active=True)
        for f in FAMS:
            st["r" + f] = 0
            st["tip" + f] = _tip(_LIKE[f])
        _put_state(st)
        return st


def _set_cursor(**kv):
    """WS42: read-modify-write the shared tracking state under _lock, so two family jobs advancing their own
    reconcile cursors at the same time cannot clobber each other's (which would re-run a family's reconciliation)."""
    with _lock:
        _put_state(dict(_state(), **kv))


SLOT_BLOB = "ws42:slotlatch_sig"


def check_slotlatch():
    """WS42 item 3: when minepoa's /api/params slot_latch_overrides change, the superseded/pinned verdicts that the
    ATP-20 replay applies change even though no memo moved, so schedule one combined replay through atp_flush. A
    stored signature detects the change; the first run only records the baseline, and an unchanged signature is a
    no-op. Never raises."""
    try:
        import hashlib, json as _json
        from . import slotlatch as SL, atpreplay as AR
        ov = SL.overrides()
        sig = hashlib.sha1(_json.dumps(sorted((o["author"], o["nonce"], o["txid"]) for o in ov)).encode()).hexdigest()
        prev = (db.get_blob(SLOT_BLOB)[0] or {}).get("sig")
        if prev != sig:
            if prev is not None:   # a real change (there was a prior baseline): one combined replay
                AR.defer()         # persist the durable replay marker BEFORE saving the new signature, so an
            db.put_blob(SLOT_BLOB, {"sig": sig})   # interruption between the two re-detects the change and replays again
    except Exception:
        pass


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
    if not st.get("active"):
        st = _activate()   # WS42 item 2: reset all cursors to 0 and capture fresh tips once, under one lock
    key = "r" + fam
    tipkey = "tip" + fam
    like = _LIKE[fam]
    n = 0
    cursor = int(st.get(key) or 0)
    tip = int(st.get(tipkey) or 0)
    if cursor < tip:
        rows = [dict(r) for r in db.q(
            "SELECT t.id, t.rowid AS _rowid, t.type, t.from_addr, t.to_addr, t.amount, t.memo, t.ts, t.final, t.source, "
            "CAST(json_extract(d.json, '$.body.nonce') AS INTEGER) AS nonce "
            "FROM txs t LEFT JOIN tx_detail d ON d.id = t.id "
            "WHERE t.type='transfer' AND t.memo LIKE ? AND t.rowid > ? AND t.rowid <= ? "
            "ORDER BY t.rowid ASC LIMIT ?", (like, cursor, tip, MAX_RECON))]
        if rows:
            # WS42 item 1: advance only to the last rowid this LIMITed chunk actually read; reach the tip only when
            # the chunk was the last one (fewer than MAX_RECON rows). The old code jumped the cursor to MAX(rowid)
            # over the whole remaining range, so rows past the first MAX_RECON were skipped yet marked reconciled.
            last_rowid = tip if len(rows) < MAX_RECON else max(int(r["_rowid"]) for r in rows)
            for r in rows:
                r.pop("_rowid", None)
            for i in range(0, len(rows), MAX_BATCH):   # split a 500-row chunk into writes of at most 200 rows
                n += ingest_fn(rows[i:i + MAX_BATCH]) or 0
        else:
            last_rowid = tip
        _set_cursor(**{key: last_rowid})
    # queued ids: paginate by txid (not always the top rows), so an id that cannot be cleared yet (a detail that
    # arrived before its txs row, or a gen that changed under us) never blocks progress or loops forever.
    col = _COL[fam]
    last = ""
    while True:
        batch = db.q(f"SELECT txid, gen FROM ws42_dirty WHERE {col}=1 AND txid > ? ORDER BY txid LIMIT ?", (last, MAX_BATCH))
        if not batch:
            break
        last = batch[-1]["txid"]
        ids = [r["txid"] for r in batch]
        genmap = {r["txid"]: r["gen"] for r in batch}
        rows = [dict(r) for r in db.q(
            "SELECT t.id, t.type, t.from_addr, t.to_addr, t.amount, t.memo, t.ts, t.final, t.source, "
            "CAST(json_extract(d.json, '$.body.nonce') AS INTEGER) AS nonce "
            f"FROM txs t LEFT JOIN tx_detail d ON d.id = t.id WHERE t.id IN ({','.join('?' * len(ids))})",
            tuple(ids))]
        found = {r["id"] for r in rows}
        if rows:
            n += ingest_fn(rows) or 0
        # WS42 items 3+4: clear a family flag only for ids that were ingested (a detail-first id with no txs row yet
        # is retained) AND only while the generation still matches the one read (a write that landed during ingest
        # bumped the generation, so its flag stays set for the next run instead of being erased unprocessed).
        clear = [(tid, genmap[tid]) for tid in found]
        if clear:
            db.write(f"UPDATE ws42_dirty SET {col}=0 WHERE txid=? AND gen=?", clear, many=True)
            fids = list(found)
            db.write(f"DELETE FROM ws42_dirty WHERE txid IN ({','.join('?' * len(fids))}) AND p20=0 AND p721=0 AND pac1=0",
                     tuple(fids))
        time.sleep(0)
        if len(batch) < MAX_BATCH:
            break
    return n


def ac1_pending():
    """WS42: the AC1 cids with a queued relevant change (read in one bounded batch, not every pending id at once),
    whether the first-run reconciliation is still in progress, and the (txid, gen) entries captured so ac1_ack can
    clear exactly these, gen-matched (a write that lands during the rebuild bumps the generation and is retained).
    job_ac1art uses the cids/reconciling to skip the discovery scans, rebuild and listing write when nothing changed."""
    _ensure()
    st = _state()
    reconciling = (not st.get("active")) or int(st.get("rac1") or 0) < int(st.get("tipac1") or 0)
    batch = db.q("SELECT txid, gen FROM ws42_dirty WHERE pac1=1 ORDER BY txid LIMIT ?", (MAX_BATCH,))
    acked = [(r["txid"], r["gen"]) for r in batch]
    ids = [r["txid"] for r in batch]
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
    return cids, reconciling, acked


def ac1_recon_cids():
    """WS42 item 5: the AC1 cids in the current reconciliation chunk (above the AC1 cursor, up to the tip, bounded),
    so job_ac1art can invalidate and re-derive them before rebuilding. Without this a reconciliation call to
    work(cid, force=full) with full False returns the existing cached work, leaving artwork assembled before a missed
    memo, final flip or detail change stale until the 6 hour pass. Empty when reconciliation has caught up."""
    _ensure()
    st = _state()
    if st.get("active"):
        cursor, tip = int(st.get("rac1") or 0), int(st.get("tipac1") or 0)
    else:
        cursor, tip = 0, _tip(_LIKE["ac1"])   # a fresh enable reconciles the whole range; ac1_ack sets the cursor/tip
    if cursor >= tip:
        return set()
    cids = set()
    try:
        from . import ac1art as _ART
        for r in db.q("SELECT memo FROM txs WHERE type='transfer' AND memo LIKE ? AND rowid > ? AND rowid <= ? "
                      "ORDER BY rowid ASC LIMIT ?", (_LIKE["ac1"], cursor, tip, MAX_RECON)):
            p = _ART.parse_ac1_art(r["memo"] or "")
            if p and p.get("cid"):
                cids.add(p["cid"])
    except Exception:
        pass
    return cids


def ac1_ack(acked=None):
    """WS42: clear the AC1 pending flags for the entries captured before the rebuild (gen-matched, so a change that
    landed during the rebuild is kept), and advance the reconciliation cursor one bounded chunk. Called by job_ac1art
    once it has invalidated the affected works and rebuilt the listing."""
    _ensure()
    st = _state()
    if not st.get("active"):
        st = _activate()   # WS42 item 2: one atomic reset of all cursors/tips on the inactive->active transition
    cursor = int(st.get("rac1") or 0)
    tip = int(st.get("tipac1") or 0)
    if cursor < tip:
        chunk = db.q("SELECT rowid AS rid FROM txs WHERE type='transfer' AND memo LIKE ? "
                     "AND rowid > ? AND rowid <= ? ORDER BY rowid ASC LIMIT ?", (_LIKE["ac1"], cursor, tip, MAX_RECON))
        # advance to the last rowid this chunk read; reach the tip only when the chunk was the last one
        nxt = tip if len(chunk) < MAX_RECON else max(int(r["rid"]) for r in chunk) if chunk else tip
        _set_cursor(rac1=nxt)
    # WS42 item 4 (round 2): clear ONLY the exact (txid, gen) entries captured before the rebuild. An EMPTY list
    # (a reconciliation or 6 hour full pass that started with an empty queue) must clear NOTHING, so an artwork
    # change that arrived during the rebuild stays queued; only a None argument (a legacy/direct call) clears all.
    if acked is None:
        db.write("UPDATE ws42_dirty SET pac1=0 WHERE pac1=1")
    elif acked:
        db.write("UPDATE ws42_dirty SET pac1=0 WHERE txid=? AND gen=?", acked, many=True)
    db.write("DELETE FROM ws42_dirty WHERE p20=0 AND p721=0 AND pac1=0")
