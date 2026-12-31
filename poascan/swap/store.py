"""The module's own tables. The host database creates them through init() (called from the host's db.init)."""
import json, os, re, time
from . import host as H

def _r15():
    """WS35: whether the Round 15 fill-indexing fixes are on, via the host hook (a host without it reads off, so
    effective() stays byte-identical to 87447980). Mirrors how the swap package reaches the other round flags."""
    f = getattr(H, "swap_r15_mm_on", None)
    return bool(f()) if f else False

def _r16_item2():
    """WS36 Addendum 1 (Item 2 Part 2): whether the monotonic fill projection and node-fill durability are on, via the
    host hook (a host without it reads off, so effective() and every read path stay byte-identical to origin/main)."""
    f = getattr(H, "swap_r16_item2_fills_on", None)
    return bool(f()) if f else False

def _r17():
    """WS37: whether the Round 17 balance-freshness fixes are on, via the host hook (a host without it reads off, so
    addr_change_ts stays byte-identical to origin/main 8fe804c1). Mirrors how the swap package reaches the other flags."""
    f = getattr(H, "swap_r17_fixes_on", None)
    return bool(f()) if f else False

def _ws38():
    """WS38: whether the Round 18 fixes are on, via the host hook (a host without it reads off, so this module stays
    byte-identical to origin/main 816b8dd6)."""
    f = getattr(H, "swap_ws38_r18_fixes_on", None)
    return bool(f()) if f else False

SCHEMA = """
CREATE TABLE IF NOT EXISTS swaps(offer_id TEXT PRIMARY KEY, maker TEXT, poa REAL, chain TEXT, asset TEXT, want REAL, pay_to TEXT,
  expires_ts INTEGER, created_ts INTEGER, status TEXT, taker TEXT, fill_txid TEXT, fill_ts INTEGER, ext_ref TEXT,
  cancel_txid TEXT, cancel_ts INTEGER, fee_bp INTEGER, memo TEXT, last_open_seen INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS swap_events(txid TEXT PRIMARY KEY, offer_id TEXT, kind TEXT, addr TEXT, ts INTEGER, json TEXT);
CREATE TABLE IF NOT EXISTS swap_node_fills(offer_id TEXT PRIMARY KEY, fill_txid TEXT, taker TEXT, fill_ts INTEGER, ext_ref TEXT,
  source TEXT, created_ts INTEGER, updated INTEGER);
"""

def init(conn):
    """Create or migrate the swap tables on a sqlite3 connection (inside the host's write lock)."""
    conn.executescript(SCHEMA)
    if "fill_usd" not in {r[1] for r in conn.execute("PRAGMA table_info(swaps)")}:
        conn.execute("ALTER TABLE swaps ADD COLUMN fill_usd REAL")  # USD per unit of the paid asset, recorded when the fill is indexed
    scols = {r[1] for r in conn.execute("PRAGMA table_info(swaps)")}
    # 1.26.448: the node's own per-offer state (GET /api/swaps/<id>): held is pending (payment not landed), filled is
    # released. node_state_ts is the last good read; node_checked the last attempt. payment_landed and node_atts stay
    # NULL unless the node publishes them. payment_landed_at is a unix time when the node sends a timestamp (ISO or epoch), else NULL. node_fill_atts holds fill_attestations (an int or a JSON list; not the ledger fill_atts field). node_phase and
    # qualified_atts stay NULL unless the older phase or qualified_attestations names are still present (missing is
    # unknown, never 0 or false).
    for c in ("node_state TEXT", "node_state_ts INTEGER", "node_checked INTEGER", "node_err TEXT", "payment_landed INTEGER", "payment_landed_at INTEGER", "node_atts INTEGER", "node_phase TEXT", "qualified_atts INTEGER", "node_fill_atts TEXT",
              "takes_json TEXT", "take_path TEXT"):   # takes_json: minepoa's per-offer take counts; take_path: hosted, node or self_custody (NULL until the node publishes them)

        if c.split()[0] not in scols:
            conn.execute("ALTER TABLE swaps ADD COLUMN " + c)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(swap_events)")}
    if "final" not in cols:   # 1.26.3 (SC-005): ledger finality per swap tx; rows from before are re-read once (checked NULL)
        for c in ("final INTEGER", "checked INTEGER", "dropped INTEGER NOT NULL DEFAULT 0", "first_seen INTEGER"):
            conn.execute("ALTER TABLE swap_events ADD COLUMN " + c)
        conn.execute("UPDATE swap_events SET final=1, checked=0 WHERE txid IN (SELECT id FROM txs WHERE final=1)")
        conn.execute("UPDATE swap_events SET final=0, first_seen=COALESCE(ts, 0) WHERE final IS NULL")
        conn.execute("UPDATE swap_events SET first_seen=COALESCE(first_seen, ts, 0)")
    # perf-memory-hotpath (fix 2): indexes for the swap read hot paths. Idempotent and additive (output unchanged,
    # only faster); created after the ALTERs above so final/dropped exist. swap_events(offer_id,kind) and
    # (kind,final,dropped) back the per-offer event reads and the receipt_signed/fill_submitted membership scans;
    # swaps(maker)/(taker) back the address and pnl reads; swaps(updated) backs the change watermark.
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_swap_events_offer_kind ON swap_events(offer_id, kind)",
        "CREATE INDEX IF NOT EXISTS idx_swap_events_kind_final_dropped ON swap_events(kind, final, dropped)",
        "CREATE INDEX IF NOT EXISTS idx_swaps_maker ON swaps(maker)",
        "CREATE INDEX IF NOT EXISTS idx_swaps_taker ON swaps(taker)",
        "CREATE INDEX IF NOT EXISTS idx_swaps_updated ON swaps(updated)",
        # fix 4: the events feed orders/filters on the greatest per-offer change ts; an expression index on the exact
        # (deterministic) expression lets that MAX(COALESCE(...)) query use an index instead of a full table scan.
        "CREATE INDEX IF NOT EXISTS idx_swaps_change_ts ON swaps("
        "MAX(COALESCE(created_ts,0), COALESCE(node_state_ts,0), COALESCE(payment_landed_at,0), "
        "COALESCE(fill_ts,0), COALESCE(cancel_ts,0), COALESCE(expires_ts,0)))",
    ):
        conn.execute(ddl)

def effective(r, now=None):
    """Read-time status (SC-006): an open or delisted offer past its expires_ts reads as expired, even between book reads.
    1.26.448: the node's held state wins over the ledger and book (a held offer is never open, expired or filled here):
    it reads 'held' until the node says filled (released). A final cancel still reads cancelled."""
    now = time.time() if now is None else now
    ns, st = r.get("node_state"), r.get("status")
    if st != "cancelled":
        if ns == "held":
            # WS35 item 1 (flag off: unchanged): a ledger-final fill shows promptly. When resolve() has already stored
            # status 'filled' from a final swap-fill event (and there is no cancel, guarded above), read 'filled' even
            # while the stored node_state is still 'held', instead of waiting for the slow node recheck. The node stays
            # the authority for release (node_state 'filled') and refunds; the caller adds the Settling label.
            if _r15() and st == "filled":
                return dict(r, status="filled")
            return dict(r, status="held")
        if st == "held":   # stored held from the book; the node has since moved it
            if ns == "filled": return dict(r, status="filled")
            if ns in ("open", "expired"): r = dict(r, status=ns)
    if r.get("status") in ("open", "delisted") and r.get("expires_ts") is not None and r["expires_ts"] <= now:
        r = dict(r, status="expired")
    return r

# WS36 Addendum 1 (Item 2 Part 2): durable node-fill evidence and the ONE shared monotonic read projection. Once an
# offer has verified fill evidence (status filled, fill_txid, taker, fill_ts and a validated ext_ref), no fallback or
# stale copy may regress it to open or null those fields. The swap_node_fills table is additive and is read or written
# ONLY under the WS36 Addendum 1 flag, so with the flag off it stays empty and every read path is byte-identical to
# origin/main. Written from the node-fill discovery and resolve() in indexer; read here by the projection.
_FILL_COLS = ("fill_txid", "taker", "fill_ts", "ext_ref")
_TXID_RX = re.compile(r"[0-9a-fA-F]{64}")

def _valid_txid(fill_txid):
    """True for a valid 64-hex fill txid anchor. Pure."""
    return bool(isinstance(fill_txid, str) and _TXID_RX.fullmatch(fill_txid or ""))

def _clean_fill_ev(fill_txid, taker, fill_ts, ext_ref):
    """Round 2 fix 4: sanitize node-fill evidence to (txid_lower | None, taker | None, fill_ts | None, ext_ref | None).
    The 64-hex fill txid is the required anchor (None when absent or malformed); taker, fill_ts and ext_ref are each kept
    only when individually valid, so verified PARTIAL evidence is stored now and the missing fields are completed later,
    each field monotonically. Pure."""
    txid = fill_txid.lower() if _valid_txid(fill_txid) else None
    taker = taker if (isinstance(taker, str) and taker.strip()) else None
    fill_ts = int(fill_ts) if (isinstance(fill_ts, int) and not isinstance(fill_ts, bool) and fill_ts > 0) else None
    ext_ref = ext_ref if (isinstance(ext_ref, str) and ext_ref.strip()) else None
    return txid, taker, fill_ts, ext_ref

def record_node_fill(offer_id, fill_txid, taker, fill_ts, ext_ref, source="node", now=None):
    """Round 2 fix 4: persist node-fill evidence durably (additive table), idempotent and monotonic. A valid 64-hex
    fill_txid is the required anchor (it alone proves the offer filled and protects status/fill_txid from a stale copy);
    taker, fill_ts and ext_ref are each stored only when valid and may arrive on a LATER call (verified partial evidence),
    so a node that reports a fill before its ext_ref is archived still anchors the fill now and completes it later. A
    later call never clobbers a stored non-null field with null (COALESCE keeps the first good value). No-op returning
    False with the flag off, a bad offer id, an absent/malformed txid, or when a request-path write was refused
    (db.try_write returned False). Never raises."""
    if not (_r16_item2() or _r17()) or not (isinstance(offer_id, str) and offer_id):   # WS37 item 3/11: write durable evidence under WS37 too, so ext_ref surfaces on the first filled response
        return False
    txid, taker, fill_ts, ext_ref = _clean_fill_ev(fill_txid, taker, fill_ts, ext_ref)
    if not txid:
        return False
    now = int(time.time() if now is None else now)
    try:
        ok = H.write("INSERT INTO swap_node_fills(offer_id, fill_txid, taker, fill_ts, ext_ref, source, created_ts, updated) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(offer_id) DO UPDATE SET "
                "fill_txid=COALESCE(swap_node_fills.fill_txid, excluded.fill_txid), "
                "taker=COALESCE(swap_node_fills.taker, excluded.taker), "
                "fill_ts=COALESCE(swap_node_fills.fill_ts, excluded.fill_ts), "
                "ext_ref=COALESCE(swap_node_fills.ext_ref, excluded.ext_ref), "
                "source=COALESCE(swap_node_fills.source, excluded.source), updated=excluded.updated",
                (offer_id, txid, taker, fill_ts, ext_ref, source, now, now))
    except Exception:
        return False
    # WS37 item 1 (flag off: skipped, no hook call): a fill was just indexed for this offer, so the cached explorer and
    # account balances for both maker and taker are stale. Invalidate them through the host hook so the next read
    # refreshes to the post-trade value; a taker that arrives only on a later call is invalidated on that call.
    # WS38 item 1: fire the invalidation (which records the in-memory balance watermark) EVEN when the durable write was
    # refused by a held lock (ok is False), so a request-path write that could not persist still never lets a pre-trade
    # balance read as fresh. The in-memory watermark is independent of the durable row.
    if (ok is not False and _r17()) or (ok is False and _ws38()):
        try:
            hook = getattr(H, "note_swap_fill", None)
            if hook:
                mr = H.q1("SELECT maker FROM swaps WHERE offer_id=?", (offer_id,))
                hook([x for x in ((mr or {}).get("maker"), taker) if x], fill_ts, fill_id=txid, signer=taker)   # Round 2 fix 4: dedupe by fill txid + address; WS38 round-4: the taker signs the fill, the maker does not
        except Exception:
            pass
    return ok is not False   # Round 2 note: a request-path write refused by a held lock returns False, not success

def _ws46():
    """WS46: whether the catch-missing-v2-fills work is on, via the host hook (a host without it reads off, so the lazy
    swap_ws46_checks table is never created and every read/write path stays byte-identical to origin/main)."""
    f = getattr(H, "swap_ws46_missing_v2_fills_on", None)
    return bool(f()) if f else False

# WS46: the additive per-offer attempt ledger for the before-expiry left-book checks. Created LAZILY only when WS46 is on
# (not in SCHEMA), so with the flag off the table never exists and boot is byte-identical to origin/main. PK offer_id so a
# restart does not reset the attempt cap or the spacing. Written and read ONLY through the helpers below, all WS46-gated.
_WS46_TABLE_SQL = ("CREATE TABLE IF NOT EXISTS swap_ws46_checks(offer_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, "
                   "last_at INTEGER, next_at INTEGER, done INTEGER NOT NULL DEFAULT 0, expires_ts INTEGER, created_ts INTEGER, updated INTEGER)")
_WS46_TABLE = [False]   # per-process: ensured once, so a cold WS46 cycle does not re-run the DDL on every call

def ws46_ensure_table():
    """WS46: create swap_ws46_checks on first use when WS46 is on (idempotent, additive). No-op and False with the flag
    off, so the table never exists on an off-flag box. Never raises."""
    if not _ws46():
        return False
    if _WS46_TABLE[0]:
        return True
    try:
        H.write(_WS46_TABLE_SQL)
        _WS46_TABLE[0] = True
    except Exception:
        return False
    return True

def ws46_check(oid):
    """WS46: the attempt ledger row for one offer as a dict, or None (flag off, no table yet, unknown, or error)."""
    if not (_ws46() and oid and _WS46_TABLE[0]):
        return None
    try:
        r = H.q1("SELECT offer_id, attempts, last_at, next_at, done, expires_ts FROM swap_ws46_checks WHERE offer_id=?", (oid,))
    except Exception:
        return None
    return dict(r) if r else None

def ws46_checks(oids):
    """WS46: {offer_id: ledger dict} for a batch of offer ids (flag off or no table: {}). Never raises."""
    if not (_ws46() and _WS46_TABLE[0]):
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, attempts, last_at, next_at, done, expires_ts FROM swap_ws46_checks WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                out[r["offer_id"]] = dict(r)
    except Exception:
        return out
    return out

def ws46_record_attempt(oid, now, next_at, done=False, expires_ts=None):
    """WS46: count one attempt against an offer and persist last_at / next_at / done, so a restart never resets the cap or
    the spacing. Lazily ensures the table. No-op (False) with the flag off. Never raises."""
    if not _ws46() or not (isinstance(oid, str) and oid):
        return False
    if not ws46_ensure_table():
        return False
    now = int(now)
    try:
        return H.write(
            "INSERT INTO swap_ws46_checks(offer_id, attempts, last_at, next_at, done, expires_ts, created_ts, updated) "
            "VALUES(?,1,?,?,?,?,?,?) ON CONFLICT(offer_id) DO UPDATE SET attempts=swap_ws46_checks.attempts+1, "
            "last_at=excluded.last_at, next_at=excluded.next_at, done=MAX(swap_ws46_checks.done, excluded.done), "
            "expires_ts=COALESCE(excluded.expires_ts, swap_ws46_checks.expires_ts), updated=excluded.updated",
            (oid, now, next_at, 1 if done else 0, expires_ts, now, now)) is not False
    except Exception:
        return False

def ws46_mark_done(oid, now=None):
    """WS46: stop checking an offer (recorded evidence, cancel, refund or expiry). No-op with the flag off. Never raises."""
    if not _ws46() or not (isinstance(oid, str) and oid) or not ws46_ensure_table():
        return False
    now = int(time.time() if now is None else now)
    try:
        return H.write("UPDATE swap_ws46_checks SET done=1, updated=? WHERE offer_id=?", (now, oid)) is not False
    except Exception:
        return False

def ws46_prune(now, limit=100):
    """WS46: delete at most `limit` rows whose offer expired more than 7 days ago, so the ledger does not grow without
    bound. No-op with the flag off. Returns the number deleted (0 on error)."""
    if not _ws46() or not _WS46_TABLE[0]:
        return 0
    cutoff = int(now) - 7 * 86400
    try:
        H.write("DELETE FROM swap_ws46_checks WHERE offer_id IN (SELECT offer_id FROM swap_ws46_checks "
                "WHERE expires_ts IS NOT NULL AND expires_ts < ? ORDER BY expires_ts LIMIT ?)", (cutoff, int(limit)))
    except Exception:
        return 0
    return 0

# ---------------- WS47: durable per-offer version + resolver probe ledger (POASCAN_WS47_RETIRE_V1_SWAPS) ----------------
# swap_offer_versions is the ONE durable classification every serve path (list, snapshot, detail, quote, stats, price,
# pnl) and the archive decision read: version 1 or 2, and ONLY when confirmed. No row means unknown, and unknown is NOT
# v1 and is never archived. A confirmed v2 is sticky (never downgraded); a confirmed v1 may upgrade to v2, never the
# reverse. swap_version_probe is the bounded upstream-resolver attempt ledger (attempts, spacing, final-state cap) so a
# restart never resets it. BOTH tables are created LAZILY only when WS47 is on (not in SCHEMA), so with the flag off they
# never exist and boot is byte-identical to origin/main. Written and read ONLY through the WS47-gated helpers below.
def _ws47():
    """WS47: whether retiring/archiving v1 swaps is on, via the host hook (a host without it reads off, so the durable
    tables are never created and every read/write path stays byte-identical to origin/main)."""
    f = getattr(H, "swap_ws47_retire_v1_on", None)
    return bool(f()) if f else False

_WS47_VER_SQL = ("CREATE TABLE IF NOT EXISTS swap_offer_versions(offer_id TEXT PRIMARY KEY, version INTEGER NOT NULL, "
                 "source TEXT NOT NULL, confirmed_ts INTEGER NOT NULL)")
_WS47_PROBE_SQL = ("CREATE TABLE IF NOT EXISTS swap_version_probe(offer_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, "
                   "last_at INTEGER, next_at INTEGER, final INTEGER NOT NULL DEFAULT 0, updated INTEGER)")
# WS48 MUST-FIX: the durable confirm-body table. When the resolver GENUINELY confirms a v1 from the offer's OWN non-thin
# explorer OFFER body, it persists that body here as LOCAL evidence so the WS48 repair can RE-confirm the v1 with NO upstream
# read. This STORED evidence (not the bare source string "resolver:offer_body") is what keeps a genuine resolver v1 archived;
# a durable v1 with no persisted body AND no swap_events/tx_detail body clears to unknown. Lazily created with the other WS47
# tables only when the flag is on, so an off-flag box never has it and boot is byte-identical to origin/main.
_WS47_CONFIRM_SQL = ("CREATE TABLE IF NOT EXISTS swap_offer_version_bodies(offer_id TEXT PRIMARY KEY, body TEXT NOT NULL, "
                     "confirmed_ts INTEGER NOT NULL)")
_WS47_TABLE = [False]   # per-process: ensured once, so a warm WS47 cycle does not re-run the DDL on every call
_WS47_GEN = [0]         # per-process durable-classification generation; bumped on every confirmed add/upgrade so the
# swap cache version, ETags and the WS41 snapshot fold it and a stale 304/snapshot cannot serve a pre-classification copy

def ws47_gen():
    """WS47 item 1: the current durable-classification generation (bumped on every confirmed add or v1 -> v2 upgrade).
    Folded into the swap cache version and ETags when WS47 is on, so a new classification invalidates the prebuilt list,
    store/last-good snapshots, filtered pages, CSV, quote, micro caches and server-rendered pages. 0 off-flag."""
    return _WS47_GEN[0]

def ws47_ensure_table():
    """WS47: create the two durable tables on first use when WS47 is on (idempotent, additive). No-op and False with the
    flag off, so they never exist on an off-flag box. Never raises."""
    if not _ws47():
        return False
    if _WS47_TABLE[0]:
        return True
    try:
        H.write(_WS47_VER_SQL)
        H.write(_WS47_PROBE_SQL)
        H.write(_WS47_CONFIRM_SQL)   # WS48 MUST-FIX: the durable resolver v1 confirm-body evidence table
        _WS47_TABLE[0] = True
    except Exception:
        return False
    return True

def ws47_versions(oids):
    """WS47: {offer_id: version (1 or 2)} for the durable confirmed versions of these offers (an absent offer is unknown).
    Flag off: {}. Read only, in ONE batched query per 400 ids (never a per-row query), never raises.
    MF1: lazily ensure/confirm the durable table on the FIRST read (idempotent CREATE TABLE IF NOT EXISTS, sets the flag),
    so a fresh process serves durable v2 and excludes durable v1 on the FIRST request without waiting for an indexer
    cycle. Flag off: ws47_ensure_table returns False, no table, {}, byte-identical."""
    if not ws47_ensure_table():
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, version FROM swap_offer_versions WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                out[r["offer_id"]] = r["version"]
    except Exception:
        return out
    return out

def ws47_version(oid):
    """WS47: the durable confirmed version (1 or 2) of one offer, or None (flag off, unknown, or error). MF1: ws47_versions
    lazily ensures the table, so a fresh process reads the durable version on the first request, no indexer cycle needed."""
    if not (isinstance(oid, str) and oid):
        return None
    return ws47_versions([oid]).get(oid)

def ws47_sources(oids):
    """WS48 MUST-FIX (round 4): {offer_id: source} for the durable confirmed rows of these offers (absent when unknown).
    The WS48 repair reads the SOURCE to recognise a RESOLVER explorer offer-body v1 ("resolver:offer_body") - a v1 the
    resolver confirmed from the offer's OWN explorer body, which leaves NO local swap_events/tx_detail body to re-confirm
    against. A PRE-EXISTING such v1 (persisted before the confirm-body table existed, so it has no persisted body either)
    STAYS archived UNLESS there is POSITIVE LOCAL evidence against it (a contradicting node/non-swap-offer tx_detail, via
    host.swap_tx_detail_nonoffer); a non-resolver source (served / bad / book-learned) with no body still clears as before.
    ONE batched query per 400 ids (never per row). Flag off / no table: {}. Read only, never raises."""
    if not ws47_ensure_table():
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, source FROM swap_offer_versions WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                out[r["offer_id"]] = r["source"]
    except Exception:
        return out
    return out

def ws47_archived_ids(oids):
    """WS47 item 3: the subset of these offers that are ARCHIVED (durable confirmed version 1). Unknown and confirmed v2
    are never here. Batched, read only, {}-safe, never raises. MF1: ws47_versions lazily ensures the table, so the archive
    exclusion applies on the FIRST request after a restart without waiting for an indexer cycle."""
    if not _ws47():
        return frozenset()
    return frozenset(o for o, v in ws47_versions(oids).items() if v == 1)

def ws47_bump_gen():
    """WS47 nit 2: bump the durable-classification generation ONCE (per committed batch). The batch callers (backfill,
    resolver) record rows with bump=False and call this once per committed batch, and only when at least one
    classification actually changed, so a no-op batch does not churn the cache version / ETags. No-op off-flag."""
    if not _ws47():
        return False
    _WS47_GEN[0] += 1
    return True

def ws47_record(oid, version, source, now=None, bump=True):
    """WS47 item 1: persist a CONFIRMED version (1 or 2), idempotent + sticky. A confirmed v2 is NEVER downgraded (v2
    sticky); a confirmed v1 MAY upgrade to v2, never the reverse; no creation-time cutoff is ever a confirmation. Returns
    True when the stored classification CHANGED (a new row, or a v1 -> v2 upgrade) so the caller can bump the version
    generation and invalidate dependent caches, else False. No-op False with the flag off, a bad id/version, or no change.
    nit 2: with bump=True (a direct single write) a change bumps the generation inline; batch callers pass bump=False and
    bump ONCE per committed batch via ws47_bump_gen() only when a row changed, so N backfilled rows do not bump N times.
    Local + idempotent; never raises."""
    if not _ws47() or not (isinstance(oid, str) and oid) or version not in (1, 2):
        return False
    if not ws47_ensure_table():
        return False
    now = int(time.time() if now is None else now)
    try:
        cur = H.q1("SELECT version FROM swap_offer_versions WHERE offer_id=?", (oid,))
    except Exception:
        return False
    if cur is not None:
        if cur["version"] == 2 or cur["version"] == version:
            return False   # v2 is sticky, and v1 staying v1 is no change: skip the write
    try:
        # ON CONFLICT guard protects the sticky/monotonic rule under a race: an existing v2 is never overwritten, and a
        # v1 row is updated only by a v2 upgrade. A fresh offer_id inserts cleanly (no conflict).
        ok = H.write("INSERT INTO swap_offer_versions(offer_id, version, source, confirmed_ts) VALUES(?,?,?,?) "
                     "ON CONFLICT(offer_id) DO UPDATE SET version=excluded.version, source=excluded.source, "
                     "confirmed_ts=excluded.confirmed_ts WHERE excluded.version=2 AND swap_offer_versions.version=1",
                     (oid, version, source, now))
    except Exception:
        return False
    if ok is not False:
        if bump:
            _WS47_GEN[0] += 1   # a single write: bump the generation inline so every cache/ETag folds this classification
        return True             # a batch caller passes bump=False and bumps once per batch via ws47_bump_gen()
    return False

def ws47_probe(oid):
    """WS47 item 2: the upstream-resolver attempt ledger row for one offer as a dict, or None."""
    if not (_ws47() and _WS47_TABLE[0] and isinstance(oid, str) and oid):
        return None
    try:
        r = H.q1("SELECT offer_id, attempts, last_at, next_at, final FROM swap_version_probe WHERE offer_id=?", (oid,))
    except Exception:
        return None
    return dict(r) if r else None

def ws47_probes(oids):
    """WS47 item 2: {offer_id: ledger dict} for a batch of ids (flag off or no table: {}). Batched; never raises."""
    if not (_ws47() and _WS47_TABLE[0]):
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, attempts, last_at, next_at, final FROM swap_version_probe WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                out[r["offer_id"]] = dict(r)
    except Exception:
        return out
    return out

def ws47_record_probe(oid, now, next_at, final=False):
    """WS47 item 2: count one upstream resolver attempt against an offer and persist last_at / next_at / final, so a
    restart never resets the attempt cap or the backoff spacing. No-op (False) with the flag off. Never raises."""
    if not _ws47() or not (isinstance(oid, str) and oid) or not ws47_ensure_table():
        return False
    now = int(now)
    try:
        return H.write(
            "INSERT INTO swap_version_probe(offer_id, attempts, last_at, next_at, final, updated) VALUES(?,1,?,?,?,?) "
            "ON CONFLICT(offer_id) DO UPDATE SET attempts=swap_version_probe.attempts+1, last_at=excluded.last_at, "
            "next_at=excluded.next_at, final=MAX(swap_version_probe.final, excluded.final), updated=excluded.updated",
            (oid, now, int(next_at), 1 if final else 0, now)) is not False
    except Exception:
        return False

def ws47_backfill_cursor():
    """WS47 item 2: the resumable bulk-backfill cursor as (cursor_offer_id, done), from a local blob. ('', False) when
    unset or the flag is off. Local only; never raises."""
    if not _ws47():
        return ("", False)
    try:
        v = H.get_blob("swap_ws47_backfill")[0] or {}
    except Exception:
        v = {}
    if not isinstance(v, dict):
        v = {}
    return (v.get("cursor") or "", bool(v.get("done")))

def ws47_set_backfill_cursor(cursor, done):
    """WS47 item 2: persist the bulk-backfill cursor + done flag so a restart resumes where it left off. No-op with the
    flag off. Never raises."""
    if not _ws47():
        return False
    try:
        return H.put_blob("swap_ws47_backfill", {"cursor": cursor or "", "done": bool(done)}) is not False
    except Exception:
        return False

def ws47_clear_version(oid):
    """WS48 fix 3: DELETE a durable version-1 row so the offer returns to unknown + visible, used ONLY when the offer's
    local evidence no longer confirms v1 (no present non-thin no-v2-marker body from swap_events or tx_detail). NEVER
    clears a confirmed v2 (sticky) or a non-existent row. Returns True when a durable v1 row was removed (so the caller
    bumps the classification generation), else False. No-op False with the flag off; never raises."""
    if not _ws47() or not (isinstance(oid, str) and oid):
        return False
    if not ws47_ensure_table():
        return False
    try:
        r = H.q1("SELECT version FROM swap_offer_versions WHERE offer_id=?", (oid,))
        if not r or r["version"] != 1:
            return False   # only an existing durable v1 is cleared: a v2 is sticky, an unknown is already clear
        return H.write("DELETE FROM swap_offer_versions WHERE offer_id=? AND version=1", (oid,)) is not False
    except Exception:
        return False

def ws47_record_confirm_body(oid, body, now=None):
    """WS48 MUST-FIX: persist the present non-thin OFFER body that GENUINELY confirmed a durable v1 (the resolver's own
    explorer offer body), as LOCAL evidence so the WS48 repair can RE-confirm the v1 with NO upstream read. This stored
    evidence - NOT the bare source string - is what distinguishes a genuine resolver v1 (re-confirms from this body, stays
    archived, no loop) from an unsupported mark with no body (clears to unknown). Written ONLY on the resolver/upstream
    write path; the repair never writes here. Idempotent upsert keyed by offer id. No-op False off-flag, on a bad id, or a
    non-dict body; never raises."""
    if not _ws47() or not (isinstance(oid, str) and oid) or not isinstance(body, dict):
        return False
    if not ws47_ensure_table():
        return False
    now = int(time.time() if now is None else now)
    try:
        return H.write("INSERT INTO swap_offer_version_bodies(offer_id, body, confirmed_ts) VALUES(?,?,?) "
                       "ON CONFLICT(offer_id) DO UPDATE SET body=excluded.body, confirmed_ts=excluded.confirmed_ts",
                       (oid, json.dumps(body), now)) is not False
    except Exception:
        return False

def ws47_confirm_bodies(oids):
    """WS48 MUST-FIX: {offer_id: offer body dict} of the PERSISTED resolver v1 confirm-bodies for these offers (absent when
    none). The WS48 repair feeds this as LOCAL offer-body evidence so a genuine resolver-confirmed v1 re-confirms with NO
    upstream read, while a durable v1 with no persisted body (and no swap_events/tx_detail body) clears. ONE batched query
    per 400 ids (never per row). Flag off / no table: {}. Read only, never raises."""
    if not ws47_ensure_table():
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, body FROM swap_offer_version_bodies WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                try:
                    b = json.loads(r["body"] or "")
                except (ValueError, TypeError):
                    b = None
                if isinstance(b, dict):
                    out[r["offer_id"]] = b
    except Exception:
        return out
    return out

def ws48_repair_cursor():
    """WS48 fix 4: the resumable re-classification repair cursor as (cursor_offer_id, done), from a local blob, separate
    from the WS47 backfill cursor (the repair walks ALL swaps rows, not only the unclassified ones). ('', False) when
    unset or the flag is off. Local only; never raises."""
    if not _ws47():
        return ("", False)
    try:
        v = H.get_blob("swap_ws48_repair")[0] or {}
    except Exception:
        v = {}
    if not isinstance(v, dict):
        v = {}
    return (v.get("cursor") or "", bool(v.get("done")))

def ws48_set_repair_cursor(cursor, done):
    """WS48 fix 4: persist the re-classification repair cursor + done flag so a restart resumes where it left off. No-op
    with the flag off. Never raises."""
    if not _ws47():
        return False
    try:
        return H.put_blob("swap_ws48_repair", {"cursor": cursor or "", "done": bool(done)}) is not False
    except Exception:
        return False

def ws47_version_counts():
    """WS48 fix 5 (read-only, LOCAL batched reads, NO upstream): {confirmed_v1, confirmed_v2, unknown} across the durable
    swap_offer_versions table and the swaps set (unknown = a swaps row with no durable row). Zeros off-flag or when the
    durable table does not exist. Never raises."""
    out = {"confirmed_v1": 0, "confirmed_v2": 0, "unknown": 0}
    if not ws47_ensure_table():
        return out
    try:
        for r in H.q("SELECT version, COUNT(*) AS n FROM swap_offer_versions GROUP BY version"):
            if r["version"] == 1:
                out["confirmed_v1"] = r["n"]
            elif r["version"] == 2:
                out["confirmed_v2"] = r["n"]
        u = H.q1("SELECT COUNT(*) AS n FROM swaps WHERE offer_id NOT IN (SELECT offer_id FROM swap_offer_versions)")
        out["unknown"] = (u or {}).get("n") or 0
    except Exception:
        return out
    return out

def fill_conflict(offer_id, fill_txid):
    """WS46 item 2: True when recording this fill for this offer would conflict, so the guarded write must be skipped:
    the swaps row or a durable node-fill row for THIS offer already names a DIFFERENT fill txid, or the SAME fill txid is
    already linked to ANOTHER offer. Pure read; conservatively True on a read error. The caller then records nothing."""
    if not (isinstance(offer_id, str) and offer_id and _valid_txid(fill_txid)):
        return True
    txid = fill_txid.lower()
    try:
        r = H.q1("SELECT fill_txid FROM swaps WHERE offer_id=?", (offer_id,)) or {}
        cur = (r.get("fill_txid") or "").lower()
        if cur and cur != txid:
            return True
        n = H.q1("SELECT fill_txid FROM swap_node_fills WHERE offer_id=?", (offer_id,)) or {}
        ncur = (n.get("fill_txid") or "").lower()
        if ncur and ncur != txid:
            return True
        other = H.q1("SELECT offer_id FROM swap_node_fills WHERE fill_txid=? AND offer_id<>? LIMIT 1", (txid, offer_id))
        if other:
            return True
        other2 = H.q1("SELECT offer_id FROM swaps WHERE fill_txid=? AND offer_id<>? LIMIT 1", (txid, offer_id))
        if other2:
            return True
    except Exception:
        return True
    return False

def record_fill_ws46(offer_id, fill_txid, taker, fill_ts, ext_ref, source, now=None):
    """WS46 item 2: the guarded fill write for a WS46-eligible offer, used INSTEAD of the indexer's _discover_node_fill so
    the refund check still covers it. Re-checks fill_conflict() and only then records durable evidence through
    record_node_fill (which merges per field with COALESCE), so the conflict check and the insert are safe together.
    source is exactly one of ws46-node, ws46-intents, ws46-backfill. Leaves the stored swaps row unchanged (evidence
    only), so a later refund can still suppress the repair. Returns True only when a row was written. Never raises."""
    if not _ws46() or not (isinstance(offer_id, str) and offer_id) or not _valid_txid(fill_txid):
        return False
    if fill_conflict(offer_id, fill_txid):
        return False
    return record_node_fill(offer_id, fill_txid, taker, fill_ts, ext_ref, source=source, now=now)

def node_fills(oids):
    """{offer_id: {fill_txid, taker, fill_ts, ext_ref}} durable node-fill evidence for these ids, the ONE shared source
    for the monotonic projection. Read only; empty with the flag off, no ids, or on error."""
    if not (_r16_item2() or _r17()):   # WS37 item 3: the read projection reads durable evidence to surface ext_ref too (flag off: {})
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT offer_id, fill_txid, taker, fill_ts, ext_ref FROM swap_node_fills WHERE offer_id IN (%s)" % ph, tuple(chunk)):
                out[r["offer_id"]] = {k: r[k] for k in _FILL_COLS}
    except Exception:
        return out
    return out

def node_fill(oid):
    """The durable node-fill evidence for one offer, or None (flag off, unknown, or error)."""
    if not ((_r16_item2() or _r17()) and oid):   # WS37 item 3: also serve the read projection so ext_ref surfaces on the first filled response
        return None
    return node_fills([oid]).get(oid)

def project_fill(r, ev):
    """The ONE shared monotonic fill projection. ev is the durable node-fill evidence for r's offer (or None). With
    evidence and a row not already cancelled or refunded, the row reads 'filled' and its fill_txid, taker, fill_ts and
    ext_ref are filled from the evidence wherever the row is null, never nulled and never moved backward. Returns r
    unchanged (same object) when there is no evidence or nothing to add, else a NEW dict. Pure: no DB read, no flag
    read, no mutation of the input."""
    if not isinstance(r, dict):
        return r
    out = None
    if ev and r.get("status") not in ("cancelled", "refunded"):
        if r.get("status") != "filled":
            out = dict(r); out["status"] = "filled"
        for k in _FILL_COLS:
            if r.get(k) in (None, "") and ev.get(k) not in (None, ""):
                if out is None:
                    out = dict(r)
                out[k] = ev[k]
    if _r17():
        # WS37 item 3 (flag off: skipped, byte-identical): the monotonic Filled label as the final read-time step, even
        # for a filled row with no separate durable evidence. A terminal cancel or refund is preserved.
        base = out if out is not None else r
        # Round 2 fix 10 (funds-related): a refunded dead fill keeps status 'filled' but its money-facing label is
        # 'Refunded' (outcome refunded_dead_fill, set by the v2 outcome pass). The monotonic Filled relabel must NOT
        # clobber that, so a re-projected last-good/cached copy of a refunded dead fill is never shown as plain Filled.
        _refunded = base.get("outcome") == "refunded_dead_fill" or base.get("state_label") == "Refunded"
        if base.get("status") not in ("cancelled", "refunded") and not _refunded and (base.get("status") == "filled" or base.get("fill_final") is True):
            if base.get("status") != "filled" or base.get("state_label") != "Filled" or base.get("node_state") != "filled":
                out = dict(base)
                out["status"], out["state_label"], out["node_state"] = "filled", "Filled", "filled"
    return out if out is not None else r

def _event_filled_ids(oids):
    """WS38 item 2/6 (flag off: empty dict, no read): offer_ids with a final, non-dropped swap-fill, from local evidence
    only: a swap-fill in swap_events (where a local swap-fill tx lands with its offer_id) that is final either in
    swap_events (COALESCE(final,0)=1) OR in the core txs archive (txs.final=1, which is marked first and is the
    authority the swap_events final flag mirrors). This covers the case the matching swap_events row has not been marked
    final yet but the tx is already final locally. It is the evidence that an offer filled before resolve() or
    record_node_fill wrote the durable node-fill row, so the offer no longer reads open. Returns {offer_id: (taker, txid)}
    from the earliest such swap-fill per offer, so the balance watermark (WS38 round-3 P1-1) can name the taker and the
    fill tx; membership (offer_id in the map) is all the projection needs. Batched; one cheap local read, no upstream
    call. Never raises."""
    if not _ws38() or not oids:
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]; ph = ",".join("?" * len(chunk))
            for r in H.q("SELECT se.offer_id AS offer_id, se.addr AS addr, se.txid AS txid FROM swap_events se "
                         "LEFT JOIN txs t ON t.id=se.txid "
                         "WHERE se.offer_id IN (%s) AND se.kind='swap-fill' AND COALESCE(se.dropped,0)=0 "
                         "AND (COALESCE(se.final,0)=1 OR COALESCE(t.final,0)=1) ORDER BY se.ts, se.txid" % ph, tuple(chunk)):
                oid = r["offer_id"]
                if oid and oid not in out:   # keep the earliest final swap-fill per offer
                    out[oid] = (r.get("addr"), r.get("txid"))
    except Exception:
        return out
    return out

def _note_event_fills(rows, efids):
    """WS38 round-3 P1-1 (flag off: never called): record the per-address balance watermark for an offer projected
    filled from a final LOCAL swap-fill (txs.final=1) whose swap_events row is not marked final yet, so resolve() and
    record_node_fill have not run and no watermark exists. Without this a maker's/taker's pre-fill balance still read
    fresh while the list already showed the offer filled. Fire the host fill hook (which records the watermark and keeps
    the pre-change reading) for the maker and the fill's taker, deduped per fill tx so repeated list reads do not
    re-record. No upstream read. Never raises."""
    hook = getattr(H, "note_swap_fill", None)
    if not hook or not isinstance(efids, dict):
        return
    for r in rows:
        if not isinstance(r, dict):
            continue
        ev = efids.get(r.get("offer_id"))
        if not ev:
            continue
        taker, txid = ev
        try:
            hook([r.get("maker"), taker], fill_id=txid or r.get("offer_id"), signer=taker)   # WS38 round-4: the taker signs the fill, the maker does not
        except Exception:
            pass

def _project_event_fill(r, efids):
    """WS38 item 2 (pure): project an offer with final swap-fill event evidence (its offer_id in efids) to filled with
    state_label Filled, the same monotonic step project_fill applies for durable node-fill evidence, so a final
    swap-fill in swap_events (without a swap_node_fills row yet) still removes the offer from status=open. A terminal
    cancel, refund or refunded-dead-fill outcome is preserved. Returns r unchanged when nothing changes."""
    if not isinstance(r, dict) or r.get("offer_id") not in efids:
        return r
    if r.get("status") in ("cancelled", "refunded") or r.get("outcome") == "refunded_dead_fill" or r.get("state_label") == "Refunded":
        return r
    if r.get("status") == "filled" and r.get("state_label") == "Filled" and r.get("node_state") == "filled":
        return r
    out = dict(r); out["status"], out["state_label"], out["node_state"] = "filled", "Filled", "filled"
    return out

def project_rows(rows):
    """Apply the monotonic fill projection across a list of swap-row dicts in one batched evidence read. Flag-gated:
    returns rows unchanged (and reads nothing) with the flag off, so every list read path is byte-identical."""
    if (not _r16_item2() and not _r17()) or not rows:
        return rows
    # WS36 reads durable node-fill evidence to project status and backfill fill_txid/taker/fill_ts/ext_ref. WS37 item 3
    # reads it too (independently of WS36), so ext_ref from the durable swap_node_fills row is surfaced on the FIRST
    # filled response, not only after WS36 is on; project_fill only fills a null field, so a known ext_ref is never
    # nulled and no upstream read happens.
    ev = node_fills([r.get("offer_id") for r in rows if isinstance(r, dict)]) if (_r16_item2() or _r17()) else {}
    if not ev and not _r17():
        return rows
    out = [project_fill(r, ev.get(r.get("offer_id"))) if isinstance(r, dict) else r for r in rows]
    if _ws38():
        # WS38 item 2: also project offers whose fill is known only from a final swap-fill event (no durable node-fill
        # row yet) to filled, before swap_filter, so a filled offer leaves status=open on the first read after its fill
        # tx is indexed. One batched local read; preserves cancelled/refunded outcomes.
        efids = _event_filled_ids([r.get("offer_id") for r in out if isinstance(r, dict)])
        if efids:
            out = [_project_event_fill(r, efids) for r in out]
            _note_event_fills(out, efids)   # WS38 round-3 P1-1: record the balance watermark for a local-txs-only fill
    out = ws46_suppress(out)   # WS46 item 5 (flag off: no-op, byte-identical): revert a WS46-recovered fill when a refund/cancel is now published
    return out

def _ws46_pre_repair_status(b, now):
    """WS46 item 5 (pure): the pre-repair status for a reverted WS46-recovered fill: expired when past expires_ts, else
    open when still recently in the book (last_open_seen within 180 s), else delisted. Mirrors resolve()'s revert rule."""
    exp = b.get("expires_ts")
    if exp is not None and exp <= now:
        return "expired"
    return "open" if (b.get("last_open_seen") or 0) >= now - 180 else "delisted"

def _ws46_revert(r, b, refund, cancelled, now):
    """WS46 item 5 (pure): revert ONE row whose filled status came solely from WS46 node-fill evidence, given the stored
    base row b and whether a refund / cancel is now published. A cancel reads cancelled (cancel_txid carried from the
    base when the row has none); an escrow refund reads the pre-repair status plus the existing Refunded dead-fill
    outcome (outcome refunded_dead_fill, money_moved false). Returns a NEW dict when it changes the row, else r unchanged
    (a cancel wins over a refund). Never mutates r."""
    bst = (b.get("status") or ""); bns = (b.get("node_state") or "")
    has_cancel = bool(cancelled or b.get("cancel_txid") or bst == "cancelled" or bns == "cancelled")
    has_refund = bool(refund or bst == "refunded" or bns == "refunded")
    if not (has_cancel or has_refund):
        return r
    out = dict(r)
    if has_cancel:
        out["status"] = "cancelled"
        if b.get("cancel_txid") and not out.get("cancel_txid"):
            out["cancel_txid"] = b["cancel_txid"]
        # Item B: a cancelled WS46 row is a plain cancel, no money moved. Clear the projected node_state='filled' so the
        # downstream enrich passes (settle sets money_moved False for a non-filled row; _apply_v2_outcome skips a row that
        # is neither status nor node_state 'filled') do not relabel it Settling / money_moved true, and set the normal
        # Cancelled label explicitly for the store-level paths that run no serve-label recompute.
        out["node_state"] = None
        out["state_label"] = "Cancelled"   # matches api.STATE_LABEL['cancelled']
        out["money_moved"] = False
        out.pop("outcome", None)
        return out
    out["status"] = _ws46_pre_repair_status(b, now)   # escrow refund: back to the pre-repair book status, not filled
    out["outcome"] = "refunded_dead_fill"
    out["money_moved"] = False
    out["state_label"] = "Refunded"
    return out

def ws46_suppress(rows, now=None):
    """WS46 item 5/6 (money-safety): the ONE shared serve-time suppression every list/detail/snapshot path funnels
    through, so a refund or cancel published AFTER a WS46 write is never served as filled anywhere. A row is a candidate
    ONLY when its filled status came SOLELY from durable node-fill evidence: status 'filled', a swap_node_fills row for
    the offer, and NO live fill_txid on the STORED swaps row (a real resolved fill, _discover_node_fill, resolve or
    mirror all set swaps.fill_txid, so they are never touched). For such a row, when a refund (escrow_refund keyed by the
    offer, swaps status/node_state refunded) or cancel (cancel_txid, swaps status/node_state cancelled, or a final
    non-dropped swap-cancel event) is now published, the STATUS (not only the label) is reverted through _ws46_revert so
    the row leaves ?status=filled and no later projection re-fills it. Idempotent, copy-on-change; one batched local read
    each for the stored rows, durable evidence, the escrow-refund map and the cancel events. No-op (rows unchanged) with
    WS46 off, so every path stays byte-identical to origin/main. Never raises past its guards."""
    if not _ws46() or not rows:
        return rows
    now = time.time() if now is None else now
    ids = [r["offer_id"] for r in rows if isinstance(r, dict) and r.get("status") == "filled" and r.get("offer_id")]
    if not ids:
        return rows
    base = {}
    try:
        for i in range(0, len(ids), 400):
            ch = ids[i:i + 400]; ph = ",".join("?" * len(ch))
            for b in H.q("SELECT offer_id, fill_txid, status, node_state, cancel_txid, expires_ts, last_open_seen FROM swaps WHERE offer_id IN (%s)" % ph, tuple(ch)):
                base[b["offer_id"]] = b
    except Exception:
        return rows
    ev = node_fills(ids)
    try:
        refunds = H.escrow_refunds() if hasattr(H, "escrow_refunds") else {}
    except Exception:
        refunds = {}
    if not isinstance(refunds, dict):
        refunds = {}
    cancels = set()
    try:
        for i in range(0, len(ids), 400):
            ch = ids[i:i + 400]; ph = ",".join("?" * len(ch))
            for c in H.q("SELECT DISTINCT offer_id FROM swap_events WHERE kind='swap-cancel' AND final=1 "
                         "AND COALESCE(dropped,0)=0 AND offer_id IN (%s)" % ph, tuple(ch)):
                cancels.add(c["offer_id"])
    except Exception:
        pass
    out = []; changed = False
    for r in rows:
        if not (isinstance(r, dict) and r.get("status") == "filled" and r.get("offer_id") in base):
            out.append(r); continue
        oid = r["offer_id"]; b = base[oid]
        if (b.get("fill_txid") or "") or oid not in ev:   # a real resolved fill, or no durable evidence: not a WS46-only repair
            out.append(r); continue
        rr = _ws46_revert(r, b, refunds.get(oid), oid in cancels, now)
        if rr is not r:
            changed = True
        out.append(rr)
    return out if changed else rows

def swaps_all():
    now = time.time()
    rows = [effective(r, now) for r in H.q("SELECT * FROM swaps ORDER BY COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC")]
    return project_rows(rows)
def addr_count(a):
    """1.26.451: offers this address made or took (the address page Swaps tab). Round 2 fix 9: with the flag on also
    count offers this address took per durable node-fill evidence (swap_node_fills.taker), so a fill whose taker is known
    only durably (the swaps row taker still null) is not missing from the count. Flag off: byte-identical."""
    if ws47_ensure_table():
        # WS47 item 3 (flag off: skipped, byte-identical): the agent Swaps count excludes this address's ARCHIVED
        # confirmed-v1 offers, so the card total matches the (also-excluded) addr_rows list. Reuses the SAME shared durable
        # archived-ids read (ws47_archived_ids = confirmed version 1) the list/quote/stats exclusion uses, so it cannot
        # diverge; confirmed v2 and unknown stay counted. Counts AFTER the exclusion. MF1: lazily ensures the durable table
        # so a fresh process's agent card excludes archived v1 on the first request, no indexer cycle needed.
        if _r16_item2():
            ids = [r["offer_id"] for r in H.q("SELECT offer_id FROM swaps WHERE maker=? OR taker=? OR offer_id IN "
                                              "(SELECT offer_id FROM swap_node_fills WHERE taker=?)", (a, a, a))]
        else:
            ids = [r["offer_id"] for r in H.q("SELECT offer_id FROM swaps WHERE maker=? OR taker=?", (a, a))]
        arch = ws47_archived_ids(ids)
        return len([o for o in ids if o not in arch])
    if _r16_item2():
        r = H.q1("SELECT COUNT(*) AS n FROM swaps WHERE maker=? OR taker=? OR offer_id IN "
                 "(SELECT offer_id FROM swap_node_fills WHERE taker=?)", (a, a, a))
    else:
        r = H.q1("SELECT COUNT(*) AS n FROM swaps WHERE maker=? OR taker=?", (a, a))
    return int(r["n"]) if r else 0
def addr_change_ts(a):
    """WS35 Addendum 1 B: the unix second of this address's newest stored swap change as maker or taker (its offers'
    updated, fill_ts or cancel_ts), or 0 when it is in no swap. One cheap local read; no upstream read, no DB write. The
    swap-table access stays inside the swap package (poascan.swapbalance consumes this through the host boundary)."""
    if not isinstance(a, str) or not a:
        return 0
    r = H.q1("SELECT MAX(COALESCE(updated,0)) AS u, MAX(COALESCE(fill_ts,0)) AS f, MAX(COALESCE(cancel_ts,0)) AS c "
             "FROM swaps WHERE maker=? OR taker=?", (a, a))
    base = max(int((r or {}).get("u") or 0), int((r or {}).get("f") or 0), int((r or {}).get("c") or 0)) if r else 0
    if not _r17():
        return base
    # WS37 item 1 (flag off: byte-identical, returns base above): a fill the swaps row has not yet picked up can be
    # durably recorded only in swap_node_fills (its fill_ts) or appear first as a local swap-fill in swap_events (ts).
    # Fold both so a maker's or taker's newest swap change is never missed, which is what let a pre-trade balance read
    # as fresh. Cheap local reads; no upstream read, no DB write.
    nf = H.q1("SELECT MAX(COALESCE(fill_ts,0)) AS f FROM swap_node_fills WHERE taker=? "
              "OR offer_id IN (SELECT offer_id FROM swaps WHERE maker=? OR taker=?)", (a, a, a))
    # Round 2 fix 5: also count a local swap-fill or swap-cancel EVENT whose addr is this address directly (e.addr), so a
    # taker (or maker) known only from a just-archived event, before the swaps row records it, is not missed; dropped
    # events are ignored. This is what let a pre-trade balance read as fresh for a taker the row had not yet picked up.
    ev = H.q1("SELECT MAX(COALESCE(ts,0)) AS t FROM swap_events e WHERE e.kind IN ('swap-fill','swap-cancel') "
              "AND COALESCE(e.dropped,0)=0 AND (e.addr=? OR e.offer_id IN (SELECT offer_id FROM swaps WHERE maker=? OR taker=? "
              "UNION SELECT offer_id FROM swap_node_fills WHERE taker=?))", (a, a, a, a))
    return max(base, int((nf or {}).get("f") or 0), int((ev or {}).get("t") or 0))
def addr_rows(a, limit=20, offset=0):
    """1.26.451: those offers, newest first, with the read-time status (effective). Round 2 fix 9: with the flag on also
    select offers this address took per durable node-fill evidence (swap_node_fills.taker) so a durable-only taker still
    appears on its address page, then project the rows so the fill fields read through. Flag off: byte-identical."""
    now = time.time()
    if ws47_ensure_table():
        # WS47 item 3 (flag off: skipped, byte-identical): exclude this address's ARCHIVED confirmed-v1 offers from the
        # agent Swaps aggregation BEFORE paginating (so the list AND addr_count agree with the list/quote/stats
        # exclusion), via the SAME shared durable archived-ids read. Confirmed v2 and unknown remain. The address's own
        # ordered offer set is fetched (bounded per address), filtered, then sliced, so page counts and the Next link stay
        # correct after filtering. MF1: lazily ensures the durable table so a fresh process's agent page excludes archived
        # v1 on the first request, no indexer cycle needed.
        if _r16_item2():
            raw = H.q("SELECT * FROM swaps WHERE maker=? OR taker=? OR offer_id IN (SELECT offer_id FROM swap_node_fills WHERE taker=?) "
                      "ORDER BY COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC, offer_id", (a, a, a))
        else:
            raw = H.q("SELECT * FROM swaps WHERE maker=? OR taker=? ORDER BY COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC, offer_id", (a, a))
        rows = [effective(r, now) for r in raw]
        arch = ws47_archived_ids([r.get("offer_id") for r in rows])
        rows = [r for r in rows if r.get("offer_id") not in arch][int(offset):int(offset) + int(limit)]
        return project_rows(rows)
    if _r16_item2():
        rows = [effective(r, now) for r in H.q(
            "SELECT * FROM swaps WHERE maker=? OR taker=? OR offer_id IN (SELECT offer_id FROM swap_node_fills WHERE taker=?) "
            "ORDER BY COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC, offer_id LIMIT ? OFFSET ?",
            (a, a, a, int(limit), int(offset)))]
    else:
        rows = [effective(r, now) for r in H.q("SELECT * FROM swaps WHERE maker=? OR taker=? ORDER BY COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC, offer_id LIMIT ? OFFSET ?",
                                              (a, a, int(limit), int(offset)))]
    return project_rows(rows)
def offer(oid):
    r = H.q1("SELECT * FROM swaps WHERE offer_id=?", (oid,)) if oid else None
    if not r:
        return None
    r = effective(r)
    if _r16_item2() or _r17():
        r = project_fill(r, node_fill(oid) if (_r16_item2() or _r17()) else None)   # WS36 Addendum 1 / WS37 item 3: the shared monotonic projection with durable node-fill evidence (ext_ref surfaced; flag off: no-op)
    if _ws38():
        # WS38 item 6 (flag off: skipped, byte-identical): also project this single offer to filled when its fill is
        # known only from a final swap-fill event (or a final local tx) with no durable node-fill row yet, so offer() and
        # every detail built on it (stored_row_detail) agree with the list projection. One cheap local read; preserves
        # cancelled/refunded outcomes.
        efids = _event_filled_ids([oid])
        if efids:
            r = _project_event_fill(r, efids)
            _note_event_fills([r], efids)   # WS38 round-3 P1-1: record the balance watermark for a local-txs-only fill
    if _ws46() and isinstance(r, dict):
        r = ws46_suppress([r])[0]   # WS46 item 5 (flag off: no-op): revert a WS46-recovered fill on a published refund/cancel
    return r
def statuses(ids):
    """WS33 item 3: current read-time status for a batch of offer ids, as {offer_id: status}, in one local query. For
    the server's status=open last-good serving, so an offer the indexer has since marked filled/cancelled (no detail
    overlay) is not listed as open. Read only, no upstream read; empty for no ids; never raises on a bad id."""
    ids = [i for i in (ids or []) if isinstance(i, str)]
    if not ids:
        return {}
    now = time.time(); out = {}
    ev = node_fills(ids) if _r16_item2() else {}   # WS36 Addendum 1: durable node-fill evidence (empty with the flag off, so no projection runs)
    efids = _event_filled_ids(ids) if _ws38() else set()   # WS38 item 6 (flag off: empty, no read): final swap-fill event / local-tx evidence
    qs = ",".join("?" * len(ids))
    noted = []; projected = []
    for r in H.q("SELECT * FROM swaps WHERE offer_id IN (%s)" % qs, tuple(ids)):
        er = effective(r, now)
        if ev or _r17():
            er = project_fill(er, ev.get(er["offer_id"]))
        if efids:
            er = _project_event_fill(er, efids)   # WS38 item 6: a final swap-fill known only from the event/local tx is not listed open
            if er.get("offer_id") in efids:
                noted.append(er)
        projected.append(er)
    if _ws46():
        projected = ws46_suppress(projected, now)   # WS46 item 5 (flag off: no-op): a status read never lists a refunded/cancelled WS46-recovered fill as filled
    for er in projected:
        out[er["offer_id"]] = er.get("status")
    if efids and noted:
        _note_event_fills(noted, efids)   # WS38 round-4 P1-1: record the balance watermark here too, so a status read (not only /api/swaps) never leaves a local-txs-only fill without one
    return out
def events(oid):
    """Every stored swap tx of the offer, oldest first, with final (bool) and dropped; pending ones are not applied."""
    return [dict(e, final=bool(e.get("final")), dropped=bool(e.get("dropped"))) for e in H.q("SELECT * FROM swap_events WHERE offer_id=? ORDER BY ts, txid", (oid,))]
def open_count(): return H.q1("SELECT COUNT(*) AS n FROM swaps WHERE status='open' AND (expires_ts IS NULL OR expires_ts > ?)", (int(time.time()),))["n"]
def fx(): return H.get_blob("fx")[0] or {}   # {"SOL": usd, "ETH": usd, "src": "CoinGecko"}, written by indexer.job_fx
def chains(): return H.get_blob("chains")[0] or {}
def events_all():
    """Every final swap tx event, grouped by offer, oldest first (pending and dropped txs are left out)."""
    out = {}
    for e in H.q("SELECT offer_id, txid, kind, ts FROM swap_events WHERE final=1 AND dropped=0 ORDER BY ts, txid"): out.setdefault(e["offer_id"], []).append(e)
    return out
def fx_ts(): return H.get_blob("fx")[1]

RECEIPT_KEYS = ("recv_sig", "receipt_sig")   # the seller's release receipt signature on a swap-fill body (minepoa: proof.recv_sig)
def _has_receipt(body):
    try: b = json.loads(body or "{}")
    except Exception: return False
    if not isinstance(b, dict): return False
    p = b.get("proof") if isinstance(b.get("proof"), dict) else {}
    return any(isinstance(src.get(k), str) and src[k] for src in (b, p) for k in RECEIPT_KEYS)

# perf-memory-hotpath (fix 3). Off by default receipt_signed() pulls every final swap-fill body out of SQLite and
# runs json.loads on each one on EVERY /api/swaps build. With POASCAN_SWAP_ENRICH_FAST=1 the same set is computed
# with one indexed query that tests the four receipt-signature paths with json_extract, so no fill body crosses into
# Python. The predicate is the exact equivalent of _has_receipt (a non-empty text at $.recv_sig, $.receipt_sig,
# $.proof.recv_sig or $.proof.receipt_sig), guarded by json_valid so a malformed body is excluded, as json.loads
# would fail it. Off by default the Python path runs, byte-identical to origin/main.
_ENRICH_FAST = os.environ.get("POASCAN_SWAP_ENRICH_FAST", "") not in ("", "0", "false", "False")
_RECEIPT_SQL = (
    "SELECT DISTINCT offer_id FROM swap_events WHERE kind='swap-fill' AND final=1 AND COALESCE(dropped,0)=0 "
    "AND COALESCE(json_valid(json),0)=1 AND ("
    + " OR ".join("(typeof(json_extract(json,'%s'))='text' AND length(json_extract(json,'%s'))>0)" % (p, p)
                  for p in ("$.recv_sig", "$.receipt_sig", "$.proof.recv_sig", "$.proof.receipt_sig"))
    + ")")
def receipt_signed():
    """Offer ids with a finalized swap-fill tx (not dropped) that carries the seller's receipt signature. A fill that never
    finalized does not count."""
    if _ENRICH_FAST:
        return {e["offer_id"] for e in H.q(_RECEIPT_SQL)}
    return {e["offer_id"] for e in H.q("SELECT offer_id, json FROM swap_events WHERE kind='swap-fill' AND final=1 AND dropped=0") if _has_receipt(e.get("json"))}
def fill_submitted():
    """Offer ids with any archived swap-fill tx that is not dropped (final or not)."""
    return {e["offer_id"] for e in H.q("SELECT DISTINCT offer_id FROM swap_events WHERE kind='swap-fill' AND dropped=0")}

def _unwrap(j):
    """Parse a stored swap tx json into its body dict (unwrapping a {"body": {...}} envelope), or None."""
    try: b = json.loads(j or "")
    except (ValueError, TypeError): return None
    if not isinstance(b, dict): return None
    inner = b.get("body")
    return inner if isinstance(inner, dict) else b

def offer_bodies(oids):
    """{offer_id: swap-offer body dict} for offers whose swap-offer tx is already archived here (swap_events), a final
    body preferred. Read only and local: no upstream read, and an offer with no stored body is absent from the map (the
    caller then reads it as v1). Used by the WS9 version/release_mode enrichment behind POASCAN_SWAP_V2."""
    out = {}
    uniq = [o for o in dict.fromkeys(oids) if o]
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for e in H.q("SELECT offer_id, json FROM swap_events WHERE kind='swap-offer' AND dropped=0 AND offer_id IN (%s) "
                     "ORDER BY final DESC, ts DESC" % ph, tuple(chunk)):
            oid = e["offer_id"]
            if oid in out: continue   # first row wins: a final body, else the newest
            b = _unwrap(e.get("json"))
            if b is not None: out[oid] = b
    return out

def settlement_events(oids):
    """{offer_id: {"fill": row, "cancel": row}} of the newest not-dropped swap-fill and swap-cancel EVENT per offer
    (each row: txid, addr, ts, final), final or not. Read only and local, same chunking as offer_bodies. The WS25
    explorer pass uses this as the PRUNED-offer fallback: when the node per-offer read GET /api/swaps/<id> 404s (minepoa
    pruned the offer), a stored non-final fill/cancel event is confirmed against the explorer by its already-known txid,
    never inventing one. An offer with no such event is absent from the map."""
    out = {}
    uniq = [o for o in dict.fromkeys(oids) if o]
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for e in H.q("SELECT offer_id, txid, kind, addr, ts, final FROM swap_events WHERE dropped=0 "
                     "AND kind IN ('swap-fill','swap-cancel') AND offer_id IN (%s) "
                     "ORDER BY final DESC, ts DESC" % ph, tuple(chunk)):
            d = out.setdefault(e["offer_id"], {})
            key = "fill" if e["kind"] == "swap-fill" else "cancel"
            if key not in d:   # first row wins per kind: a final event, else the newest
                d[key] = dict(txid=e["txid"], addr=e["addr"], ts=e["ts"], final=bool(e["final"]))
    return out

def fill_events(oids):
    """{offer_id: {txid, addr, ts, final}} of the EARLIEST not-dropped swap-fill EVENT per offer (final or not),
    matching resolve()'s earliest-wins rule (ORDER BY ts, txid). Read only and local, same chunking as offer_bodies.
    WS27 item 3 links a filled row's taker and fill_ts from this even when the event is not final (the explorer fill
    lags while Fast index is down). An offer with no stored swap-fill is absent from the map."""
    out = {}
    uniq = [o for o in dict.fromkeys(oids) if o]
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for e in H.q("SELECT offer_id, txid, addr, ts, final FROM swap_events WHERE kind='swap-fill' AND dropped=0 "
                     "AND offer_id IN (%s) ORDER BY ts, txid" % ph, tuple(chunk)):
            oid = e["offer_id"]
            if oid in out: continue   # earliest wins, matching resolve()
            out[oid] = dict(txid=e["txid"], addr=e["addr"], ts=e["ts"], final=bool(e["final"]))
    return out

def fill_body(oid):
    """The swap-fill body dict for an offer (a final body preferred, else the newest not-dropped), or None. Read only
    and local, the same pattern as offer_bodies: no upstream read, and an offer with no archived swap-fill reads None.
    Used by the WS9 proof/payer enrichment on the per-offer detail behind POASCAN_SWAP_V2."""
    if not oid: return None
    for e in H.q("SELECT json FROM swap_events WHERE kind='swap-fill' AND dropped=0 AND offer_id=? "
                 "ORDER BY final DESC, ts DESC LIMIT 1", (oid,)):
        return _unwrap(e.get("json"))
    return None

def fill_bodies(oids):
    """{offer_id: swap-fill body dict} for offers whose swap-fill tx is archived (a final body preferred, else the
    newest not-dropped), the batch form of fill_body with the same chunking as offer_bodies. Read only and local: no
    upstream read, and an offer with no archived swap-fill is absent from the map. Used by the WS25 version fallback
    (a thin swap-offer body plus a v2 swap-fill body tags the offer v2)."""
    out = {}
    uniq = [o for o in dict.fromkeys(oids) if o]
    for i in range(0, len(uniq), 400):
        chunk = uniq[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for e in H.q("SELECT offer_id, json FROM swap_events WHERE kind='swap-fill' AND dropped=0 AND offer_id IN (%s) "
                     "ORDER BY final DESC, ts DESC" % ph, tuple(chunk)):
            oid = e["offer_id"]
            if oid in out: continue   # first row wins: a final body, else the newest
            b = _unwrap(e.get("json"))
            if b is not None: out[oid] = b
    return out
