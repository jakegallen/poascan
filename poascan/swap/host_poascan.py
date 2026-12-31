"""POAScan as the swap module's host: its database, cache, rate-limited minepoa.com client, page layout and HTML helpers.
Loaded through host.py (the default host). Another site supplies its own host module."""
from html import escape as E   # noqa: F401  (re-exported)

# ---- storage: one SQLite database; the module owns the swaps and swap_events tables, and reads two host blobs (fx, chains) ----
from .. import db as _db
q, q1, write, get_blob, put_blob = _db.q, _db.q1, _db.write, _db.get_blob, _db.put_blob
def release():
    """Release this thread's SQLite connection (the host door for a background swap worker, so the swap package never
    imports the top-level db directly). Never raises."""
    try: _db.release()
    except Exception: pass

# ---- cache decorator (key, ttl seconds) ----
from .. import analytics as _A
cached = _A.cached
analytics_fast = _A.fast
analytics_background = _A.background   # WS43: a background refresh worker marks itself so its heavy reads are capped to ONE heavy slot (it does NOT avoid the request pool)
AnalyticsBusy = _A.Busy

# ---- network facts the module needs from the core indexer ----
def params(): return _A.params()                     # /api/params (swap_fee_bp)
def supply(): return float(_A.status().get("supply") or 0) or None   # mined supply, for FDV
def circulating(): return _A.supply_split().get("spendable")         # spendable POA, for Market Cap and the Sell max
def swap_writes():   # 1.26.127: ({swap_offer: {state, http, checked_at, since, stale}}, swaps_writable) from the write check
    from .. import hosted as _HO
    return _HO.writes()
def swap_route():   # 1.26.185: the one resolver (hosted.swap_route): state, display, writable, feed, as of the write check
    from .. import hosted as _HO
    return _HO.swap_route()
def circulating_basis(): return _A.supply_split().get("circulating_basis")   # carry_unlocked, vesting_continues or unconfirmed (1.26.123)
def names(): return _A.forum_names()                 # poa1 address -> agent name, for maker and taker links
def epoch_of_ts(ts):
    """Network epoch a ledger timestamp falls in: the epoch of the first archived close after ts, from the close archive
    of every segment (a fill may predate the current segment). A tx at a close's exact second belongs to the next epoch,
    as tx epochs on the ledger do. Epoch 0 is a segment genesis or cut close and is never returned (null instead). After
    the newest archived close it is the open epoch of the current segment, but only when a /api/status read taken at or
    after ts reports no further close; otherwise None (not yet known)."""
    import bisect, datetime as _dt
    if not ts: return None
    rows = _A.epoch_rows_all() or []
    if not rows: return None
    k = bisect.bisect_right([r["close_ts"] for r in rows], int(ts))
    if k < len(rows):
        ep = int(rows[k]["epoch"])
        return ep if ep else None   # never 0: a genesis/cut close is not a fill epoch
    # After the newest close in the whole archive: open epoch of the current segment (status.epochs_closed is that count).
    cur = _A.epoch_rows() or []
    if not cur: return None
    st, read_ts = _db.get_blob("status")
    st = st or {}
    try: as_of = int(_dt.datetime.fromisoformat(str(st.get("as_of")).replace("Z", "+00:00")).timestamp())
    except Exception: as_of = None
    seen = min([x for x in (as_of, read_ts) if x] or [0])
    return int(cur[-1]["epoch"]) + 1 if st.get("epochs_closed") == len(cur) and seen >= ts else None

def final_fill_ids():
    """swap-fill txs the ledger has finalized (core txs table): trades count only once final."""
    return {r["id"] for r in _db.q("SELECT id FROM txs WHERE type='swap-fill' AND final=1")}
def tx_marks(ids):
    """Attestation count and final flag per tx id, from the core txs table (the explorer feed keeps them current)."""
    ids = [i for i in ids if i]
    if not ids: return {}
    return {r["id"]: (r["atts"], r["final"]) for r in _db.q(f"SELECT id, atts, final FROM txs WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))}

def escrow_refunds():
    """{offer_id: escrow_refund} from close-record basis.escrow_refunds. Empty when none are published."""
    from .. import swaprefund as _SR
    try:
        return _SR.refund_by_offer()
    except Exception:
        return {}

def swap_tx_ids():
    """Swap txs the core indexer has archived, oldest first; the swap indexer reads each one's detail once."""
    return [r["id"] for r in _db.q("SELECT id FROM txs WHERE type LIKE 'swap-%' OR type='attest-fill' ORDER BY ts")]
def fast_index_up():
    """1.26.283: True when POAScan's fast index is configured. The swap ingest reads a final swap tx's signed body from it
    (node=False) instead of the minepoa.com per-tx read that has been shed since Nov 4; a box with no fast index keeps the
    normal read. Optional host hook: a host without a fast index omits it and the swap module falls back to the normal read."""
    try:
        from .. import fastindex as _FX
        return bool(_FX.enabled())
    except Exception:
        return False

# ---- upstream reads: the host's rate-limited, backed-off client for minepoa.com ----
# fetch(path, timeout, endpoint, cond), get_tx_detail(txid, bg=SWAP_TX_EP), Busy (rate limit hit), Missing (unknown id), NOT_MODIFIED (304), UA
_LAZY = ("fetch", "get_tx_detail", "Busy", "Missing", "Shed", "NOT_MODIFIED", "SWAP_TX_EP", "UA")
def __getattr__(n):   # resolved on first use, so the host indexer can import the swap jobs without a cycle
    if n in _LAZY:
        from .. import indexer as _I
        return getattr(_I, n)
    raise AttributeError(n)
def segment_cuts():
    """Segment boundaries from the segments config (poascan/segments.py)."""
    from .. import segments as _S
    return _S.cuts()

_EVID = {}
def fill_evidence():
    """offer_id -> evidence entry from poascan/swap_evidence.json (fills shown settled by public balances)."""
    if not _EVID:
        import json as _j, os as _o
        p = _o.environ.get("POASCAN_SWAP_EVIDENCE", _o.path.join(_o.path.dirname(_o.path.dirname(_o.path.abspath(__file__))), "swap_evidence.json"))
        if not p: return _EVID   # set empty: no evidence file (tests of the ledger-only states)
        try: _EVID.update({x["offer_id"]: x for x in (_j.load(open(p, encoding="utf-8")).get("fills") or [])})
        except (OSError, ValueError): pass
    return _EVID

def blob_ts(kind):
    """When the host last stored a blob (no JSON parse)."""
    r = _db.q1("SELECT ts FROM blobs WHERE kind=?", (kind,)); return r["ts"] if r else None
def swap_gen():
    """perf-memory-hotpath: a monotonic generation bumped only when a write touches a swap table. swap/api._version()
    keys on this under POASCAN_SWAP_VER_GEN instead of per-read COUNT/SUM/MAX full scans over swaps + swap_events."""
    return _db.swap_gen()
def swap_flag():
    """POASwap's swap flag as POAScan reads it (poascan/swapflag.py): status, available, url, message, source, fetched_at.
    A host without this hook keeps the module's own minepoa.com read."""
    from .. import swapflag as _F
    from . import config as _C
    return _F.current(live=_C.SWAPS_LIVE)
def swap_flag_version():
    from .. import swapflag as _F
    return _F.version()
def swap_flag_content_version():
    """WS31 item 2a: the stable flag-content signature (moves only when status/swaps_live/v2_write_ok/v2_take_ok change),
    for the Round 11 swap cache version so a per-read poll no longer evicts a fresh /api/swaps or detail copy."""
    from .. import swapflag as _F
    return _F.content_version()
def swap_v1_launch_off():
    """WS41 PR 436 round 2 M3: True when POASwap's cached launch flag says v1 is off (code "v1_off"), the same copy
    server._v1_launch_off reads. The swap module reads this through the host door (swap/api.py may not `from ..` import
    swapflag directly: the swap-boundary smoke check forbids a host import outside host*.py). Read-only from the swapflag
    copy POAScan already polls; no new upstream read."""
    from .. import swapflag as _F
    return _F.current().get("code") == "v1_off"
def swap_v2_on():
    """WS9 (POASCAN_SWAP_V2, off by default): whether the attested swap v2 version/release_mode fields are exposed on
    the swap rows. A host without this hook reads off (no v2 fields)."""
    from .. import swapv2 as _V2
    return _V2.swap_v2_on()
def swap_v2_version(body):
    """WS9: (version, release_mode) for a swap-offer body, from the shared detector. v1/receipt for a non-v2 body."""
    from .. import swapv2 as _V2
    return _V2.detect_version(body)
def swap_v2_pairs():
    """WS46: the (asset, chain) pairs a v2 attested offer is allowed on (swapv2.V2_PAIRS), so the WS46 candidate selector
    can tell whether a thin-body offer's stored asset/chain is an eligible unknown-version candidate. Read-only."""
    from .. import swapv2 as _V2
    return _V2.V2_PAIRS
def swap_v2_round8_on():
    """WS27: whether the swap v2 Round 8 display/list fixes are on (POASCAN_SWAP_V2_ROUND8_FIXES and POASCAN_SWAP_V2).
    A host without this hook reads off, so the module stays byte-identical. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.round8_on()
def swap_v2_round9_on():
    """WS28: whether the swap v2 Round 9 backend fixes are on (POASCAN_SWAP_V2_ROUND9_FIXES and POASCAN_SWAP_V2).
    A host without this hook reads off, so the module stays byte-identical to d6cb5286. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.round9_on()
def swap_snapshot_changed():
    """WS29 item 4/2: a per-offer detail moved an offer forward (fill, cancel or v2 upgrade). Drop the warmed /swaps
    page pins so the page follows the list and detail within the warm cadence. Local only, no upstream read; best effort
    (a missing htmlcache or a drop failure never breaks the detail response)."""
    try:
        from .. import htmlcache as _HC
        _HC.drop_swaps_pins()
    except Exception:
        pass
def swap_v2_round10_on():
    """WS29: whether the swap v2 Round 10 backend fixes are on (POASCAN_SWAP_V2_ROUND10_FIXES and POASCAN_SWAP_V2).
    A host without this hook reads off, so the module stays byte-identical to 5950071d. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.round10_on()
def swap_v2_round11_on():
    """WS31: whether the swap v2 Round 11 fixes are on (POASCAN_SWAP_V2_ROUND11_FIXES and POASCAN_SWAP_V2).
    A host without this hook reads off, so the module stays byte-identical to 8864e027. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.round11_on()
def swap_v2_round12_on():
    """WS33: whether the swap v2 Round 12 fixes are on (POASCAN_SWAP_V2_ROUND12_FIXES and POASCAN_SWAP_V2).
    A host without this hook reads off, so the module stays byte-identical to 639fd3e6. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.round12_on()
def swap_pre_mainnet_hardening_on():
    """WS34: whether the pre-mainnet hardening (POASCAN_PRE_MAINNET_HARDENING) is on. UNLIKE the Round hooks it is NOT
    gated under POASCAN_SWAP_V2. A host without this hook reads off, so the swap market math (self-fill / wash-trade
    guard, the $5 USD notional and the volume-weighted median) stays byte-identical to 405cd558. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.hardening_on()
def swap_r15_mm_on():
    """WS35: whether the Round 15 market-maker / fill-indexing fixes are on (POASCAN_R15_MM_AND_INDEXING, exact "1").
    Like the hardening hook it is NOT gated under POASCAN_SWAP_V2. A host without this hook reads off, so the swap
    indexer cadence, read-time fill rule, monotonic status and book() last alignment stay byte-identical to 87447980.
    From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.r15_mm_on()
def swap_r16_fixes_on():
    """WS36: whether the Round 16 fill-indexing / negative-cache / balance fixes are on (POASCAN_WS36_R16_FIXES, exact
    "1"). Like the hardening and WS35 hooks it is NOT gated under POASCAN_SWAP_V2. A host without this hook reads off, so
    the swap read projection, durable node-fill evidence, ext_ref extraction and balance selector stay byte-identical to
    708afa43. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.r16_fixes_on()
def swap_r16_item2_fills_on():
    """WS36 Addendum 1 (Item 2 Part 2): whether the monotonic swap-fill projection and node-fill durability are on
    (POASCAN_WS36_R16_ITEM2_FILLS, exact "1"). Like the WS36 hook it is NOT gated under POASCAN_SWAP_V2. A host without
    this hook reads off, so the one shared read projection, the durable swap_node_fills evidence, the node fill_txid
    discovery and the bounded frozen-index reconciliation stay byte-identical to origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.r16_item2_fills_on()
def swap_r17_fixes_on():
    """WS37: whether the Round 17 balance-freshness / latency / fill-label / tx-404 / filter / status fixes are on
    (POASCAN_WS37_R17_FIXES, exact "1"). Like the WS35 and WS36 hooks it is NOT gated under POASCAN_SWAP_V2. A host
    without this hook reads off, so the fill-indexed cache invalidation, bounded quote refresh and non-blocking filled
    list stay byte-identical to origin/main 8fe804c1. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.r17_fixes_on()
def swap_ws38_r18_fixes_on():
    """WS38: whether the Round 18 balance-watermark / latency / fill-projection / open-swap-filter fixes are on
    (POASCAN_WS38_R18_FIXES, exact "1"). Like the WS35, WS36 and WS37 hooks it is NOT gated under POASCAN_SWAP_V2. A host
    without this hook reads off, so the offer-create invalidation, the balance watermark and the extended projection stay
    byte-identical to origin/main 816b8dd6. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws38_r18_fixes_on()
def swap_ws41_restart_swaps_on():
    """WS41: whether restart-swaps serving (the list pregate, the prebuilt full-list snapshot, the boot warm, the
    local-facts status and the cold page budget) is on (POASCAN_WS41_RESTART_SWAPS, exact "1"). Like the WS35, WS36, WS37
    and WS38 hooks it is NOT gated under POASCAN_SWAP_V2. A host without this hook reads off, so the prebuilt snapshot is
    never built or served and every copy, header and the boot order stay byte-identical to origin/main. From the shared
    helper."""
    from .. import swapv2 as _V2
    return _V2.ws41_restart_swaps_on()
def swap_ws43_swaps_freshness_on():
    """WS43: whether the keep-the-WS41-snapshot-current-under-load freshness work (honest enriched refresh, serve-time
    last_open_seen overlay, store fallback and bounded background refresh retry) is on (POASCAN_WS43_SWAPS_FRESHNESS,
    exact "1"). Like the WS35..WS41 hooks it is NOT gated under POASCAN_SWAP_V2, and it only takes effect when the WS41
    restart-swaps flag is also on. A host without this hook reads off, so every copy, header, status code and the boot
    order stay byte-identical to origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws43_swaps_freshness_on()
def swap_ws44_enriched_rebuild_on():
    """WS44: whether the enriched-swaps-rebuild-under-load work (the light once-per-build epoch index, the shared-build
    /swaps page path, the upstream budget, the honest follow-up refresh and the ws44 counters) is on
    (POASCAN_WS44_ENRICHED_REBUILD, exact "1"). Like the WS35..WS43 hooks it is NOT gated under POASCAN_SWAP_V2, and it
    only takes effect when the WS41 restart-swaps AND WS43 freshness flags are also on (enforced by _ws44() in swap/api.py).
    A host without this hook reads off, so every copy, header, status code and the boot order stay byte-identical to
    origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws44_enriched_rebuild_on()
def swap_ws45_reservation_checks_on():
    """WS45: whether the move-v2-reservation-checks-out-of-the-rebuild work (the decoupled enriched rebuild, the
    dedicated bounded reservation refresher, the serve-time fail-closed reservation overlay, the AnalyticsBusy boot fix,
    the live diagnostics counters and the /api/v1/swaps/diagnostics route) is on (POASCAN_WS45_RESERVATION_CHECKS, exact
    "1"). Like the WS35..WS44 hooks it is NOT gated under POASCAN_SWAP_V2, and it only takes effect when the WS41
    restart-swaps, WS43 freshness AND WS44 enriched-rebuild flags are also on (enforced by _ws45() in swap/api.py). A host
    without this hook reads off, so every copy, header, status code, thread count and the boot order stay byte-identical
    to origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws45_reservation_checks_on()
def swap_ws46_missing_v2_fills_on():
    """WS46: whether the catch-v2-fills-before-expiry and recover-expired work is on (POASCAN_WS46_MISSING_V2_FILLS, exact
    "1"). Unlike the pure round hooks it IS gated under POASCAN_SWAP_V2 and under POASCAN_WS37_R17_FIXES or
    POASCAN_WS36_R16_ITEM2_FILLS (the durable fill projection WS46 writes to). A host without this hook reads off, so the
    extended left-book candidate selection, the guarded node-fill writes, the seven-row backfill, the recent-fill ingest
    priority, the serve-time repair and the diagnostics counters are all absent and every copy, header, status code, cache
    entry, thread count and boot order stay byte-identical to origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws46_missing_v2_fills_on()
def swap_ws47_retire_v1_on():
    """WS47: whether retiring and archiving v1 swaps is on (POASCAN_WS47_RETIRE_V1_SWAPS, exact "1"), effective only with
    POASCAN_SWAP_V2 on. A host without this hook reads off, so the durable swap_offer_versions / swap_version_probe tables
    are never created, the backfill and resolver never run, no archive exclusion applies and every copy, header, status
    code, cache entry, thread count and boot order stay byte-identical to origin/main. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws47_retire_v1_swaps_on()
def swap_ws47_classify(offer_body, fill_body=None, has_node_fill=False, intents_seen=False, v2_seen=False):
    """WS47: the pure LOCAL version classification (version, source) or (None, None) for unknown, from the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws47_classify(offer_body, fill_body, has_node_fill, intents_seen, v2_seen)
def swap_tx_detail_bodies(oids):
    """WS48 fix 1: {offer_id: swap-offer body dict} read from POAScan's LOCAL stored tx copy (the tx_detail table that
    backs GET /api/v1/tx/<id>), for offer ids whose swap-offer body is NOT already in swap_events. BATCHED (one query per
    400 ids, never per row), LOCAL only (no upstream read, no resolver budget), and unwrapped the SAME way offer_bodies
    does (store._unwrap: the body envelope of the stored detail). Only a stored swap-offer detail is returned; a missing
    id, a non-swap-offer type or an unparseable body is absent from the map, so the classifier reads it as unknown. {}
    when WS47 is off (the WS48 callers are themselves flag-gated) or on any error; never raises. This is the stored tx
    detail serving as LOCAL offer-body evidence equal to an archived swap-offer body when the swap_events body is absent."""
    if not swap_ws47_retire_v1_on():
        return {}
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return {}
    from . import store as _S
    out = {}
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for r in q("SELECT id, json FROM tx_detail WHERE id IN (%s) AND json_extract(json, '$.type')='swap-offer'" % ph,
                       tuple(chunk)):
                b = _S._unwrap(r["json"])
                if isinstance(b, dict):
                    out[r["id"]] = b
    except Exception:
        return out
    return out
def swap_tx_detail_nonoffer(oids):
    """WS48 MUST-FIX (round 4): the subset of these offer ids that have a stored LOCAL tx_detail row (the copy that backs
    GET /api/v1/tx/<id>) whose body is positively NOT a swap-offer body - its $.type is present and not 'swap-offer', a
    node/state body (served_from=node) that can NEVER confirm a v1. This is POSITIVE LOCAL evidence (no upstream read) that
    the offer's only stored tx read was node-served and was never confirmed from a valid explorer OFFER body. The WS48
    repair uses it to decide a bare resolver:offer_body durable v1 with no re-confirming body: present here -> clear (the
    mark is unsupported, e.g. d3c43e24 / 1c2660b3); absent here -> a GENUINE pre-existing resolver v1 whose offer body was
    simply not persisted, so KEEP it archived (keep unless positive evidence). The exact complement of
    swap_tx_detail_bodies's swap-offer filter: a swap-offer typed body is returned THERE (and re-confirms v1), never here.
    BATCHED (one query per 400 ids), LOCAL only, no upstream read. frozenset() when WS47 is off or on any error; never
    raises - so with the flag off this adds no read and stays byte-identical to origin/main."""
    if not swap_ws47_retire_v1_on():
        return frozenset()
    ids = [o for o in dict.fromkeys(oids) if isinstance(o, str) and o]
    if not ids:
        return frozenset()
    out = set()
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for r in q("SELECT id FROM tx_detail WHERE id IN (%s) AND json_extract(json, '$.type') IS NOT NULL "
                       "AND json_extract(json, '$.type') <> 'swap-offer'" % ph, tuple(chunk)):
                out.add(r["id"])
    except Exception:
        return frozenset(out)
    return frozenset(out)
def swap_ws49_fallback_taker_credit_on():
    """WS49: whether keeping taker credit on stored-copy fallbacks is on (POASCAN_WS49_FALLBACK_TAKER_CREDIT, exact "1"),
    effective only with POASCAN_SWAP_V2 on. A host without this hook reads off, so no stored-copy fallback computes
    settlement, no field is added and no read is added, and every copy, header, status code, cache entry, thread count and
    boot order stay byte-identical to origin/main. The swap module reads it through this door (swap/api.py never `from `
    the parent package imports swapv2). From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.ws49_fallback_taker_credit_on()
def escrow_refunds_result():
    """WS46 item 5: like escrow_refunds(), but distinguishes an EMPTY published set from a FAILED read, as
    (ok, {offer_id: escrow_refund}). Uses the STRICT swaprefund.refund_by_offer_strict, which PROPAGATES the underlying
    close-record read failure (A.epochs_raw / segment read raising) instead of swallowing it to {} the way the plain
    refund_by_offer / _close_records do. ok is True with the mapping (possibly empty) on a clean read; ok is False with an
    empty mapping when the read raised, so a WS46 write fails closed that cycle (never projects a fill the refund data
    could have blocked). escrow_refunds() keeps its {}-on-error contract for every existing caller. Never raises."""
    from .. import swaprefund as _SR
    try:
        d = _SR.refund_by_offer_strict()
        return (True, d if isinstance(d, dict) else {})
    except Exception:
        return (False, {})
def epoch_close_index():
    """WS44 item 1: a once-per-build resolver ts -> network epoch read SOLELY from analytics.epochs_raw() (light=True,
    cached; it never waits for a _heavy or _bg_heavy slot, never walks paychannels and never runs _epoch_rows_build)
    across every segment, plus the status blob for the open-epoch rule. enrich() fetches this ONCE before the filled-row
    loop and reuses it for every fill, so enrich acquires ZERO heavy slots even under full saturation (unlike the per-row
    epoch_of_ts, which goes through _A.epoch_rows_all()/_A.epoch_rows()). Reproduces epoch_of_ts semantics EXACTLY via the
    shared pure resolver (sorted (close_ts, g), bisect_right, never 0 for a genesis/cut close, the current open epoch only
    when status.epochs_closed == the current segment's close count and the status read saw ts). An empty archive or a
    missing status blob yields a resolver that returns None for every ts (no exception). Never raises."""
    import datetime as _dt
    from .. import segments as _S, swapv2 as _V2
    sel = _S.selected()
    triples = []
    cur_len = 0; cur_last = None
    for n in _S.NUMBERS:
        with _S.use(n):
            raw = _A.epochs_raw() or []
        for e in raw:
            try:
                ep = int(e["epoch"]); ct = int(e["ts"])
            except (KeyError, TypeError, ValueError):
                continue
            triples.append((ct, _S.gkey(ep, n), ep))
        if n == sel:
            cur_len = len(raw)
            if raw:
                try: cur_last = int(raw[-1]["epoch"])
                except (KeyError, TypeError, ValueError): cur_last = None
    st, read_ts = _db.get_blob("status")
    st = st or {}
    try: as_of = int(_dt.datetime.fromisoformat(str(st.get("as_of")).replace("Z", "+00:00")).timestamp())
    except Exception: as_of = None
    seen = min([x for x in (as_of, read_ts) if x] or [0])
    return _V2.epoch_close_resolver(triples, cur_len, cur_last, st.get("epochs_closed"), seen)
import threading as _threading
_fill_seen_lock = _threading.Lock()
_fill_seen = {}   # (addr, fill_id) -> last seen second, so the SAME fill does not re-invalidate the SAME address (WS37)
_ADDR_PREFIX = "poa1"
def note_swap_fill(addrs, fill_ts=None, fill_id=None, signer=None, balances_after=None):
    """WS37 item 1 (flag off: no-op): a fill was indexed or recorded for these addresses (maker and taker). Invalidate
    the cached explorer and account balance for each so the next read refreshes to the post-trade value, keeping the
    last-known value as a stale fallback. Round 2 fix 4: dedupe by the fill TRANSACTION and the address (fill_id, the
    fill txid), not by a per-second timestamp. The old ts dedupe missed two distinct fills in the same second and an
    older fill discovered later, and a missing fill_ts defaulted to now and then suppressed later real fills; keying on
    (addr, fill_id) fixes all three. A taker learned later is passed in on the later call and invalidated then, and the
    same fill seen again (same txid) does not re-invalidate. When no fill_id is given it always invalidates (it cannot
    prove the fill is a repeat). No upstream read and no DB write. Never raises."""
    if not swap_r17_fixes_on():
        return
    import time as _time
    now = int(_time.time())
    fid = fill_id if (isinstance(fill_id, str) and fill_id.strip()) else None
    ts = int(fill_ts) if isinstance(fill_ts, (int, float)) and not isinstance(fill_ts, bool) and fill_ts > 0 else None
    # The dedupe identity is the fill txid when known (Round 2 fix 4: two fills in the same second get distinct keys, and
    # an older fill discovered later still invalidates), else the real fill_ts (so identical repeated evidence does not
    # re-invalidate), else None (no identity to dedupe on: always invalidate, never defaulting to now and suppressing a
    # real later fill).
    dkey = fid if fid is not None else (("ts:%d" % ts) if ts is not None else None)
    uniq = []
    for a in (addrs or []):
        a = a.strip() if isinstance(a, str) else ""
        if a.startswith(_ADDR_PREFIX) and a not in uniq:
            uniq.append(a)
    to_invalidate = []
    with _fill_seen_lock:
        for a in uniq:
            if dkey is None:
                to_invalidate.append(a)
                continue
            key = (a, dkey)
            if key not in _fill_seen:
                _fill_seen[key] = now
                to_invalidate.append(a)
        if len(_fill_seen) > 8192:
            for k in sorted(_fill_seen, key=lambda k: _fill_seen[k])[:len(_fill_seen) - 8192]:
                _fill_seen.pop(k, None)
    if not to_invalidate:
        return
    try:
        from .. import accountlive as _AL, views as _V
    except Exception:
        return
    for a in to_invalidate:
        # WS38 round-4: a durable identity per (fill, address) so a boot replay is not re-counted; the taker (signer) is
        # nonce-advancing, the maker is not. Unknown signer (older callers) stays None -> counted as a signer change.
        ident = ("fill:%s:%s" % (dkey, a)) if dkey is not None else None
        sg = None if signer is None else (a == signer)
        # WS38 round-7 P1-3: the maker (a non-signer on the taker's fill) keeps the offer-create's expected settled
        # balance (a full fill is POA-neutral for the maker: the escrowed POA already left the displayed balance). When
        # the caller knows an exact post-fill settled balance for an address (a partial fill), it supplies it here; the
        # default None keeps the running expectation, which is the fail-safe direction (never a laggy pre-trade fresh).
        ba = balances_after.get(a) if isinstance(balances_after, dict) else None
        try: _AL.invalidate(a, ident=ident, signer=sg, balance_after=ba)
        except Exception: pass
        try: _V.invalidate_addr(a)
        except Exception: pass
_offer_seen_lock = _threading.Lock()
_offer_seen = {}   # (maker, offer_id) -> last seen second, so the SAME offer does not re-invalidate the SAME maker (WS38)
def note_swap_offer(maker, offer_id=None, poa=None):
    """WS38 item 1 (flag off: no-op): an offer was created, which locks the maker's POA into escrow and so changes the
    maker's balance (the account endpoint already excludes open-offer escrow). Offer creation never invalidated the
    account or explorer caches before, so a maker's pre-offer balance could still read fresh. Invalidate the maker's
    cached explorer and account balances (which records the per-address balance watermark and keeps the pre-change
    reading) so the next read refreshes and is never served as fresh until proven. Dedupe by (maker, offer_id) so the
    same offer re-indexed does not re-invalidate. No upstream read and no DB write. Never raises."""
    if not swap_ws38_r18_fixes_on():
        return
    import time as _time
    m = maker.strip() if isinstance(maker, str) else ""
    if not m.startswith(_ADDR_PREFIX):
        return
    oid = offer_id.strip() if isinstance(offer_id, str) and offer_id.strip() else None
    if oid is not None:
        key = (m, oid)
        now = int(_time.time())
        with _offer_seen_lock:
            if key in _offer_seen:
                return
            _offer_seen[key] = now
            if len(_offer_seen) > 8192:
                for k in sorted(_offer_seen, key=lambda k: _offer_seen[k])[:len(_offer_seen) - 8192]:
                    _offer_seen.pop(k, None)
    try:
        from .. import accountlive as _AL, views as _V
    except Exception:
        return
    # WS38 round-4: the maker SIGNS the offer-create (it advances the maker's nonce); a durable identity per (offer,
    # maker) so a boot replay is not re-counted. WS38 round-7 P1-3: the create locks `poa` POA into escrow, which the
    # account endpoint excludes from the displayed balance, so the expected settled balance drops by poa (a -poa delta).
    bd = None
    try:
        if poa is not None and float(poa) > 0:
            bd = -float(poa)
    except (TypeError, ValueError):
        bd = None
    try: _AL.invalidate(m, ident=("offer:%s:%s" % (oid, m)) if oid else None, signer=True, balance_delta=bd)
    except Exception: pass
    try: _V.invalidate_addr(m)
    except Exception: pass
_change_seen_lock = _threading.Lock()
_change_seen = {}   # (addr, change_id) -> last seen second, so the SAME cancel/refund/expiry does not re-invalidate (WS38)
def note_swap_change(addrs, change_id=None, signer=None, poa=None, maker=None, balance_delta=None, revert=False):
    """WS38 item 1 (flag off: no-op): a balance-changing swap transition OTHER than an offer-create or a fill was
    recorded (a cancel or refund releases the maker's escrowed POA, an expiry refund returns it). None of these
    invalidated the balance caches before, so a pre-change balance could still read fresh. Invalidate each address
    (which records the per-address balance watermark and keeps the pre-change reading) so the next read refreshes and is
    never served fresh until proven. Dedupe by (addr, change_id) so the same transition re-indexed does not re-invalidate;
    with no change_id it always invalidates (it cannot prove a repeat). No upstream read. Never raises."""
    if not swap_ws38_r18_fixes_on():
        return
    import time as _time
    now = int(_time.time())
    cid = change_id.strip() if isinstance(change_id, str) and change_id.strip() else None
    uniq = []
    for a in (addrs or []):
        a = a.strip() if isinstance(a, str) else ""
        if a.startswith(_ADDR_PREFIX) and a not in uniq:
            uniq.append(a)
    to_invalidate = []
    with _change_seen_lock:
        for a in uniq:
            if cid is None:
                to_invalidate.append(a); continue
            key = (a, cid)
            if key not in _change_seen:
                _change_seen[key] = now; to_invalidate.append(a)
        if len(_change_seen) > 8192:
            for k in sorted(_change_seen, key=lambda k: _change_seen[k])[:len(_change_seen) - 8192]:
                _change_seen.pop(k, None)
    if not to_invalidate:
        return
    try:
        from .. import accountlive as _AL, views as _V
    except Exception:
        return
    for a in to_invalidate:
        # WS38 round-4: a durable identity per (change, address); the cancel signer is nonce-advancing, a maker/escrow
        # owner receiving an automatic refund is not. Unknown signer (automatic refunds) stays None.
        ident = ("change:%s:%s" % (cid, a)) if cid is not None else None
        sg = None if signer is None else (a == signer)
        # WS38 round-7 P1-3: a cancel/refund releases the maker's escrowed `poa` back to the displayed balance (a +poa
        # delta on the maker's running expectation). Only the maker address is credited; any other invalidated address
        # keeps its running expectation (no fabricated value). WS38 round-8: an explicit signed `balance_delta` (a revert
        # that re-locks escrow back into a dropped-then-reverted cancel uses -poa) overrides the +poa release credit.
        # WS38 round-9 P1-3: `revert` also steps the signed target back down, since the dropped cancel it reverses never
        # consumed the nonce it had been counted for (the balance delta alone left the maker's gate waiting on nonce+1).
        bd = None
        if maker is not None and a == maker:
            if balance_delta is not None:
                try: bd = float(balance_delta)
                except (TypeError, ValueError): bd = None
            else:
                try:
                    if poa is not None and float(poa) > 0:
                        bd = float(poa)
                except (TypeError, ValueError):
                    bd = None
        try: _AL.invalidate(a, ident=ident, signer=sg, balance_delta=bd, revert=bool(revert))
        except Exception: pass
        try: _V.invalidate_addr(a)
        except Exception: pass
def swap_fast_index_frozen():
    """WS36 Addendum 1 (Item 2 Part 2): True when the Fast index frozen guard reports the external index frozen (the
    overview still answers but ingestion has stalled). Only the bounded fill reconciliation consults it, and only under
    the Addendum 1 flag, so a host without the hook reads off and the indexer stays byte-identical to origin/main."""
    try:
        from .. import fastindex as _FX
        return bool(_FX._frozen()[0])
    except Exception:
        return False
# WS34 Addendum 1 C1: the request-path upstream read cap, exposed through the host door so poascan/swap/api.py does not
# import the host app directly (the swap boundary check forbids a `..` import outside host*.py). CAP_TIMEOUT is this
# host's sentinel; cap_upstream wraps the top-level indexer's cap and translates its sentinel to this one so api.py
# compares against H.CAP_TIMEOUT. A host without these keeps the direct (uncapped) read, byte-identical.
CAP_TIMEOUT = ("poascan_cap_timeout",)
def cap_upstream(fn, cap=None):
    from .. import indexer as _I
    r = _I.cap_upstream(fn, cap)
    return CAP_TIMEOUT if r is _I.CAP_TIMEOUT else r
_V2_LEFTBOOK_DEFAULT_WINDOW_S = 3600   # WS33 item 4: conservative lookback when params are absent (settle+attest unknown)
def swap_v2_settle_attest_window_s(params):
    """WS33 item 4: settle_grace_s + attest_window_s from /api/params, the window within which a v2 offer that just left
    the book may still settle or attest. deadlines(0, params) yields attest_deadline_ts = grace + window when both params
    are published; a conservative default is used when either is absent. Bounds the extra Round 12 node recheck of
    open/delisted v2 offers so minepoa load stays light. Pure, no DB, no upstream read; never raises."""
    from .. import swapv2 as _V2
    try:
        d = _V2.deadlines(0, params or {}) or {}
        ad = d.get("attest_deadline_ts")
        if isinstance(ad, int) and not isinstance(ad, bool) and ad > 0:
            return ad
    except Exception:
        pass
    return _V2_LEFTBOOK_DEFAULT_WINDOW_S
def swap_v2_near_quorum_fast(is_v2, count, params, v1_threshold):
    """WS9 S11.2: whether a held fill qualifies for the fast node-recheck cadence at its current attestation count,
    from the shared helper. v1 rows compare count against v1_threshold; v2 rows use external_final_k from /api/params
    and get no speed-up at all when that param is absent or invalid (never v1's fixed 4). Pure, no DB, no upstream read."""
    from .. import swapv2 as _V2
    return _V2.near_quorum_fast(is_v2, count, params, v1_threshold)
def swap_v2_near_quorum_threshold(params):
    """WS9 S11.2: the v2 fast-cadence attestation count (external_final_k from /api/params), or None when the param is
    absent or invalid (a v2 row then stays on the slow cadence, never v1's fixed 4). Pure, no DB, no upstream read."""
    from .. import swapv2 as _V2
    return _V2.near_quorum_threshold_v2(params)
def swap_v2_parse_fill(body, taker_chains=None):
    """WS9: read-only proof {chain, ref, raw, payer} for a v2 attested swap-fill body, from the shared parser, or None.
    payer binds only from the taker's verified chains-map on the proof chain, never guessed elsewhere."""
    from .. import swapv2 as _V2
    return _V2.parse_fill(body, taker_chains)
def swap_v2_release_view(expires_ts, params, qualifying_count=None):
    """WS9: read-only v2 release summary (external_final_k, the deadline block, release_eligible only when a qualifying
    external-final count is known) from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.release_view(expires_ts, params, qualifying_count)
def swap_v2_fill_outcome(has_escrow_refund, node_filled, now, expires_ts, params, qualifying_count=None):
    """WS9 S11.1: the outcome of a v2 attested offer with a final swap-fill (refunded_dead_fill, released or None for
    settling) from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.fill_outcome(has_escrow_refund, node_filled, now, expires_ts, params, qualifying_count)
def swap_v2_attest_pair(qualified_count, params):
    """WS9 S11.2: the read-only (qualified, required) attestation-progress pair for a v2 offer, or None when no
    qualified external-final count is known, from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.attest_pair(qualified_count, params)
def swap_v2_offer_qualifying_count(offer, body):
    """WS9 S11.5: the qualifying external-final attester count for a v2 offer's release block (the node-published
    qualified_attestations when present, else ingested from the offer's attest-batch entries with maker/taker excluded),
    or None, from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.offer_qualifying_count(offer, body)

# ---- WS25 swap v2 status polish: pure swapv2 helpers routed through the host (the swap boundary: swap/*.py reaches
# POAScan only via host.py). Each delegates straight to swapv2; all pure, no DB and no upstream read. ----
def swap_v2_detect_fallback(offer_body, fill_body=None, intents_seen=False):
    """WS25: (version, release_mode) with the thin/missing-offer-body fallback (a v2 swap-fill body or a cached v2 intent
    read tags a thin offer v2); a real v1 body is never guessed up. From the shared helper."""
    from .. import swapv2 as _V2
    return _V2.detect_version_fallback(offer_body, fill_body, intents_seen)
def swap_v2_is_thin(body):
    """WS25: whether a swap-offer body is thin or missing (cannot confirm the version), from the shared helper."""
    from .. import swapv2 as _V2
    return _V2.is_thin_offer_body(body)
def swap_v2_tx_body(tx):
    """WS25: the inner body dict of a minepoa explorer tx detail, from the shared helper."""
    from .. import swapv2 as _V2
    return _V2.tx_body(tx)
def swap_v2_settlement_kind(tx):
    """WS25: ('fill'|'cancel'|None, final) for an explorer tx detail, from the shared helper."""
    from .. import swapv2 as _V2
    return _V2.settlement_kind(tx)
def swap_v2_offer_row_from_tx(tx, now=None):
    """WS25: a read-only swaps-row dict synthesized from an explorer swap-offer tx (the on-miss ingest), or None, from
    the shared helper. No DB write."""
    from .. import swapv2 as _V2
    return _V2.offer_row_from_tx(tx, now)

# ---- S11.3: read-only reservation intents for an OPEN v2 offer (POASCAN_SWAP_V2, off by default) ----
import re as _re, threading as _threading, time as _time   # noqa: E402
from collections import OrderedDict as _OrderedDict   # noqa: E402
_V2_INTENTS = _OrderedDict()           # offer_id -> (fetched_at, rows): the last good copy, for the 503 stale fallback
_V2_INTENTS_MAX = 256                  # bound: evict the oldest offer, never flush the whole cache
_V2_INTENTS_LOCK = _threading.Lock()
V2_INTENTS_TTL_S = 20                   # a good read is reused this long: at most one upstream read per offer per window
V2_INTENTS_EP = "/api/swap-v2-intents/:id"   # the fetch_log endpoint key (its own backoff, separate from the book read)
# WS34 item 3: a sentinel the reader returns when the hardening flag is on and a refresh failed with no copy within the
# TTL. It is neither None (no host result) nor a rows list: _apply_v2_reservation reads it as "stale, fail closed"
# (reservation_stale: true, takeable: false), so a past-TTL empty copy can never report an offer as free/takeable.
V2_INTENTS_STALE = ("v2_intents_stale",)
# WS45 item 2: a sentinel the reader returns ONLY on the dedicated refresher path (timeout given) when the upstream read
# was rate limited (HTTP 429 / _I.Limited), so the refresher can engage its backoff brake immediately instead of waiting
# for three consecutive stale reads. It is never returned to a timeout=None caller (byte-identical off), so the existing
# list/detail reservation reads never see it.
V2_INTENTS_LIMITED = ("v2_intents_limited",)

def _ws45_store_guard_on():
    """WS45 must-fix B2: whether the monotonic store guard is active (the POASCAN_WS45_RESERVATION_CHECKS flag). Off: the
    store behaves EXACTLY as origin/main (no guard). Cheap; never raises."""
    try:
        from .. import swapv2 as _V2
        return _V2.ws45_reservation_checks_on()
    except Exception:
        return False

def _v2_intents_store(offer_id, now, rows):
    """Store a good intents read and bound the cache. Re-inserts the offer at the most-recent end, then evicts the
    OLDEST offer one at a time while over _V2_INTENTS_MAX, so a hot offer's last-good copy survives a flood of new
    offer ids instead of the whole cache being flushed. Holds the lock; never raises.

    WS45 must-fix B2 (flag off: byte-identical to origin/main): when WS45 is on, IGNORE a write whose fetched_at is
    STRICTLY OLDER than the cached entry's, so a helper that timed out and only later succeeds cannot overwrite a NEWER
    refresh (e.g. replace a held reservation with an older free read whose fetched_at is still inside the 20 s TTL, which
    would serve takeable:true for a held offer). An equal or newer fetched_at refreshes as before."""
    with _V2_INTENTS_LOCK:
        cur = _V2_INTENTS.get(offer_id)
        if cur is not None:
            if _ws45_store_guard_on() and cur[0] > now:
                return   # a strictly older late write: keep the newer cached entry
            del _V2_INTENTS[offer_id]      # re-insert so this offer moves to the most-recent end
        _V2_INTENTS[offer_id] = (now, rows)
        while len(_V2_INTENTS) > _V2_INTENTS_MAX:
            _V2_INTENTS.popitem(last=False)   # drop the oldest offer only, keep every other last-good copy


def swap_v2_intents(offer_id, timeout=None, force=False):
    """WS9 S11.3 (POASCAN_SWAP_V2): the read-only reservation intents for ONE open v2 offer, as a list, or None when the
    offer could not be read. On demand only, never a full-book poll: the swap api calls this for an open v2 offer while
    the flag is on. A good read is cached V2_INTENTS_TTL_S (one upstream read per offer per window) and goes through the
    host's rate-limited, backed-off minepoa.com client (fetch handles 503 warming and 429). On any failure the last good
    copy is returned so a 503 keeps the previous reservation view, or None when there was never a good read. Never raises
    and never writes. UNVERIFIED: the live GET /api/swap-v2-intents/<id> route and its body shape are not probed in this
    branch; intent_rows tolerates a bare list or a wrapped list and anything else reads no rows.

    WS45 item 2: an OPTIONAL `timeout` (seconds) overrides the default 8 s per-read connection deadline, used by the dedicated
    reservation refresher so a slow DNS/TLS/read cannot stall a worker. When timeout is given AND the read is rate limited
    (_I.Limited / HTTP 429) the V2_INTENTS_LIMITED sentinel is returned so the refresher can brake at once; a timeout=None
    caller (every existing list/detail read) is byte-identical to origin/main (default 8 s, a 429 reads as stale/last-good
    exactly as before).

    WS45 must-fix 2: an OPTIONAL `force` (refresher only) BYPASSES the within-TTL cache-hit short-circuit, so the refresher
    ACTUALLY fetches minepoa and refreshes fetched_at BEFORE the 20 s TTL expires (otherwise a 15 s refresh hit the 15 s-old
    copy without fetching, so the copy kept aging and every warm offer went stale for 10 s each cycle). force=False (the
    default, and every list/detail caller) keeps the within-TTL copy exactly as before: byte-identical to origin/main."""
    from .. import swapv2 as _V2
    if not _V2.swap_v2_on():
        return None
    if not isinstance(offer_id, str) or not _re.fullmatch(r"[0-9a-f]{64}", offer_id):
        return None   # same shape the indexer allowlist accepts for /api/swap-v2-intents/<id> (swaps/<id> style)
    from .. import indexer as _I
    harden = _V2.hardening_on()   # WS34 item 3: fail closed on a past-TTL or failed read, instead of serving a stale empty copy as free
    now = _time.time()
    with _V2_INTENTS_LOCK:
        hit = _V2_INTENTS.get(offer_id)
        if hit and not force and now - hit[0] < V2_INTENTS_TTL_S:
            _V2_INTENTS.move_to_end(offer_id)   # LRU on read: a hot offer bumps recency too, so a flood of new offer ids evicts a cold offer first, not this one
            return hit[1]
    try:
        d = _I.fetch("/api/swap-v2-intents/" + offer_id, timeout=(timeout if timeout else 8), endpoint=V2_INTENTS_EP, soft=True)
    except _I.Limited:
        # WS45 item 2: a 429 (rate limited). Only the refresher (timeout given) gets the explicit sentinel so it brakes at
        # once; a timeout=None caller is byte-identical to the broad-except path below (stale under hardening, else last good).
        if timeout is not None:
            return V2_INTENTS_LIMITED
        if harden:
            return V2_INTENTS_STALE
        return hit[1] if hit else None
    except Exception:
        # Busy, Shed, Missing, Notice. A copy here is past the TTL (a fresh one returned above). WS34 item 3: with the
        # hardening flag on do not serve a past-TTL copy as current; signal stale so the row fails closed. Off: last good.
        if harden:
            return V2_INTENTS_STALE
        return hit[1] if hit else None
    if d is _I.NOT_MODIFIED:
        if harden and hit:
            _v2_intents_store(offer_id, now, hit[1])   # WS34 item 3: 304 confirms the copy is current; refresh its fetched_at so it is not read as stale
            return hit[1]
        if harden:
            return V2_INTENTS_STALE
        return hit[1] if hit else None
    rows = _V2.intent_rows(d)
    _v2_intents_store(offer_id, now, rows)
    return rows

def swap_v2_intents_cached(offer_id):
    """WS37 item 5: the ALREADY-cached reservation intents for offer_id as the stored list, or None when there is no
    fresh cached copy. A pure PEEK: it NEVER fetches minepoa, never writes and never raises, so the read path can give
    every open v2 offer a boolean takeable from cached data without a new upstream read (the on-demand fetch stays
    swap_v2_intents, budgeted per build). A bad id, a miss or an expired entry all read None. Not flag gated (the caller
    gates it under the WS37 flag); an empty list is a real cached value (no reservations), distinct from None (no copy)."""
    if not isinstance(offer_id, str) or not _re.fullmatch(r"[0-9a-f]{64}", offer_id):
        return None
    now = _time.time()
    with _V2_INTENTS_LOCK:
        hit = _V2_INTENTS.get(offer_id)
        if hit and now - hit[0] < V2_INTENTS_TTL_S:
            return hit[1]
    return None

def swap_v2_intents_cached_entry(offer_id, now=None):
    """WS45 item 3: a pure PEEK at the cached reservation entry for offer_id as (fetched_at, intents), or None when there
    is no copy. Unlike swap_v2_intents_cached this does NOT enforce the TTL: it returns the raw fetched_at so the
    serve-time overlay can apply its own STRICT fail-closed TTL check (never emit takeable:true for a read >= V2_INTENTS_TTL_S
    old), whatever the age of the snapshot it rides on. Never fetches minepoa, never writes and never raises. A bad id or a
    miss reads None; an empty intents list is a real cached value (no reservations), distinct from None (no copy)."""
    if not isinstance(offer_id, str) or not _re.fullmatch(r"[0-9a-f]{64}", offer_id):
        return None
    with _V2_INTENTS_LOCK:
        hit = _V2_INTENTS.get(offer_id)
        if hit:
            return (hit[0], hit[1])
    return None

def swap_v2_reservation_fields(intents, chain, expires_ts, now):
    """WS9 S11.3: the read-only reservation fields (reservation_state, reserved_until, reservation_take_path, takeable)
    for an open v2 offer row, from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.reservation_fields(intents, chain, expires_ts, now)
def swap_v2_landed_intent_fills(intents, offer_id=None):
    """WS46 item 2: the distinct landed fills a GET /api/swap-v2-intents/<id> response names (fill_txid/taker/ext_ref per
    row with state landed and a 64-hex fill, offer-matched), from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.landed_intent_fills(intents, offer_id)

# ---- WS25 swap v2 status polish: bounded, cached minepoa GET /api/explorer/tx/<id> reads (POASCAN_SWAP_V2, off) ----
# The Round 7 fixes read the minepoa explorer tx of an offer (v/release when the archived body is thin), of a known
# but placeholder swap-fill/swap-cancel (confirm finality), and of a not-yet-archived offer (on-miss ingest). Each id is
# read at most once per EXPLORER_TX_TTL_S window and the cache is LRU-bounded, so a flood of new ids never flushes a hot
# offer's copy and a fast fill is not re-fetched. The read is soft (single-id, no redirect follow) through the host's
# rate-limited, backed-off minepoa client; it never writes a swap row or any table (unlike indexer.get_tx_detail) and
# never raises. A genuinely unknown id is negative-cached for the window so a public 64-hex id cannot fan out repeats.
_EXPLORER_TX = _OrderedDict()            # txid -> (fetched_at, detail-or-None): last good copy, incl. negative (not found)
_EXPLORER_TX_MAX = 256                   # bound: evict the oldest id, never flush the whole cache
_EXPLORER_TX_LOCK = _threading.Lock()
EXPLORER_TX_TTL_S = 60                   # a read (good or not-found) is reused this long: at most one upstream read per id per window
EXPLORER_TX_EP = "/api/explorer/tx/:id (swap v2 status)"   # its own fetch_log backoff, separate from the book and the sample reads

def _explorer_tx_store(txid, now, val):
    """Store one explorer read (a detail dict, or None for a not-found id) and bound the cache. Re-inserts the id at the
    most-recent end, then evicts the OLDEST id while over the bound. Holds the lock; never raises."""
    with _EXPLORER_TX_LOCK:
        if txid in _EXPLORER_TX:
            del _EXPLORER_TX[txid]
        _EXPLORER_TX[txid] = (now, val)
        while len(_EXPLORER_TX) > _EXPLORER_TX_MAX:
            _EXPLORER_TX.popitem(last=False)

def swap_explorer_tx(txid):
    """WS25 (POASCAN_SWAP_V2): the minepoa GET /api/explorer/tx/<id> detail for ONE id (an offer, fill or cancel txid)
    as a dict, or None. On demand only, bounded and cached (EXPLORER_TX_TTL_S, LRU, _EXPLORER_TX_MAX). The read is soft
    through the host's rate-limited, backed-off client; a 404 (unknown id) is negative-cached and reads None, and on any
    other failure the last good copy is returned, else None. Never writes a swap row or any table, never raises.
    Flag-gated: None when POASCAN_SWAP_V2 is off, so the explorer path does not exist with the flag off. UNVERIFIED:
    the explorer tx body shape for swap txs is not pinned in this branch; swapv2.tx_body / settlement_kind read it
    tolerantly and apply a status change only on positive evidence."""
    from .. import swapv2 as _V2
    if not _V2.swap_v2_on():
        return None
    if not isinstance(txid, str):
        return None
    txid = txid.lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", txid):
        return None
    from .. import indexer as _I
    now = _time.time()
    with _EXPLORER_TX_LOCK:
        hit = _EXPLORER_TX.get(txid)
        if hit and now - hit[0] < EXPLORER_TX_TTL_S:
            _EXPLORER_TX.move_to_end(txid)
            return hit[1]
    try:
        d = _I.fetch("/api/explorer/tx/" + txid, timeout=8, endpoint=EXPLORER_TX_EP, soft=True)
    except _I.Missing:
        _explorer_tx_store(txid, now, None)      # unknown id: negative-cache so repeats do not hammer minepoa
        return None
    except Exception:
        return hit[1] if hit else None            # Busy, Shed, Notice, Limited: keep the last good copy, never hammer
    if d is _I.NOT_MODIFIED:
        return hit[1] if hit else None
    val = _I.public_tx(d) if isinstance(d, dict) else None   # redact a grade seal (a swap tx is unaffected)
    _explorer_tx_store(txid, now, val)
    return val

def swap_explorer_tx_cached(txid):
    """WS25 Round 2: True when txid is already in the explorer cache and still fresh (a peek, no fetch, no flag gate on
    the predicate). The budget uses this so a cache hit does not count against EXPLORER_MAX. A bad id reads False."""
    if not isinstance(txid, str):
        return False
    t = txid.lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", t):
        return False
    now = _time.time()
    with _EXPLORER_TX_LOCK:
        hit = _EXPLORER_TX.get(t)
        return bool(hit and now - hit[0] < EXPLORER_TX_TTL_S)

def swap_explorer_tx_local(txid):
    """WS36 Addendum 1 (Item 2 Part 2) Round 2 fix 7: the ALREADY-cached minepoa explorer tx body for txid, as a dict, or
    None. A pure cache PEEK: it NEVER fetches minepoa, never writes and never raises, so the bounded fill reconciliation
    on the job thread can read a cached fill tx without a synchronous upstream read. A miss, an expired entry, a bad id,
    or a negative-cached id (value None) all read None."""
    if not isinstance(txid, str):
        return None
    t = txid.lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", t):
        return None
    now = _time.time()
    with _EXPLORER_TX_LOCK:
        hit = _EXPLORER_TX.get(t)
        if hit and now - hit[0] < EXPLORER_TX_TTL_S:
            _EXPLORER_TX.move_to_end(t)
            return hit[1]
    return None

# ---- WS25 Round 2: the node per-offer read GET /api/swaps/<id>, bounded and cached (POASCAN_SWAP_V2, off) ----
# The settlement second source. Same bounded, cached, soft, flag-gated contract as swap_explorer_tx, with its own LRU
# cache and its own fetch_log backoff key (separate from the scheduled node-recheck job, so an on-demand read never
# disturbs the job's cadence accounting). Never writes a swap row, never raises. Returns the per-offer body dict or None.
_NODE_OFFER = _OrderedDict()
_NODE_OFFER_MAX = 256
_NODE_OFFER_LOCK = _threading.Lock()
NODE_OFFER_TTL_S = 60
NODE_OFFER_EP = "/api/swaps/:id (swap v2 status)"

def _node_offer_store(oid, now, val):
    with _NODE_OFFER_LOCK:
        if oid in _NODE_OFFER:
            del _NODE_OFFER[oid]
        _NODE_OFFER[oid] = (now, val)
        while len(_NODE_OFFER) > _NODE_OFFER_MAX:
            _NODE_OFFER.popitem(last=False)

def swap_node_offer(oid):
    """WS25 Round 2 (POASCAN_SWAP_V2): the minepoa GET /api/swaps/<id> per-offer body for ONE offer, as a dict, or None.
    On demand only, bounded and cached (NODE_OFFER_TTL_S, LRU, _NODE_OFFER_MAX), soft, through the host's rate-limited,
    backed-off client. A 404 is negative-cached (reads None); any other failure returns the last good copy, else None.
    Never writes a swap row or any table, never raises. Flag-gated: None when POASCAN_SWAP_V2 is off."""
    from .. import swapv2 as _V2
    if not _V2.swap_v2_on():
        return None
    if not isinstance(oid, str):
        return None
    oid = oid.lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", oid):
        return None
    from .. import indexer as _I
    now = _time.time()
    with _NODE_OFFER_LOCK:
        hit = _NODE_OFFER.get(oid)
        if hit and now - hit[0] < NODE_OFFER_TTL_S:
            _NODE_OFFER.move_to_end(oid)
            return hit[1]
    try:
        d = _I.fetch("/api/swaps/" + oid, timeout=8, endpoint=NODE_OFFER_EP, soft=True)
    except _I.Missing:
        _node_offer_store(oid, now, None)
        return None
    except Exception:
        # WS33 item 3 / item 5: with the Round 12 flag on, a failed fresh read must NOT hand back a last good copy older
        # than NODE_OFFER_TTL_S as if it were current (an old "open" copy could otherwise be reused for 20 minutes while
        # minepoa reads fail). We only reach here when the cached copy is already past the TTL (the fresh check above
        # returned). Item 5: keep that copy as a STALE-MARKED fallback instead of dropping it, so a detail build can show
        # node_state_stale true rather than silently losing the last known node state. The marker is a private key on a
        # SHALLOW COPY (the LRU cache dict is never mutated); _apply_explorer never applies a stale-marked body as the
        # current settlement, it only flags the row. A negative (404) cache entry (hit[1] None) has nothing to keep, so
        # it still reads None. Off by default this is byte-identical to 639fd3e6 (the stale copy is returned as current).
        from .. import swapv2 as _V2R12
        if _V2R12.round12_on():
            if hit and isinstance(hit[1], dict):
                return dict(hit[1], _r12_node_stale=True)
            return None
        return hit[1] if hit else None
    if d is _I.NOT_MODIFIED:
        return hit[1] if hit else None
    val = d if isinstance(d, dict) else None
    _node_offer_store(oid, now, val)
    return val

_RECHECK_INFLIGHT = set(); _RECHECK_LOCK = _threading.Lock(); _RECHECK_RECENT = []
R15_RECHECK_PER_MIN = 10

def swap_recheck_offer_bg(oid):
    """WS35 item 1: one bounded, single-flight background node recheck of an offer (GET /api/swaps/<id> then apply_node),
    OFF the request thread. Triggered when a held detail's on-demand node read failed, was skipped or came back
    stale-marked, so a held offer that could not settle live gets a prompt recheck without waiting for the 60 s job. At
    most one in flight per offer and R15_RECHECK_PER_MIN across all offers per minute, so minepoa load stays light. The
    write happens in the spawned thread, never on the request path. A no-op with the WS35 flag off."""
    from .. import swapv2 as _V2
    if not _V2.r15_mm_on():
        return
    if not (isinstance(oid, str) and _re.fullmatch(r"[0-9a-f]{64}", oid or "")):
        return
    now = _time.time()
    with _RECHECK_LOCK:
        if oid in _RECHECK_INFLIGHT:
            return
        while _RECHECK_RECENT and now - _RECHECK_RECENT[0] > 60:
            _RECHECK_RECENT.pop(0)
        if len(_RECHECK_RECENT) >= R15_RECHECK_PER_MIN:
            return
        _RECHECK_INFLIGHT.add(oid); _RECHECK_RECENT.append(now)
    from .. import indexer as _I
    from . import indexer as _SIX
    def work():
        try:
            d = _I.fetch("/api/swaps/" + oid, timeout=8, endpoint=NODE_OFFER_EP, soft=True)
            if isinstance(d, dict):
                tnow = int(_time.time())
                st = _SIX.apply_node(oid, d, tnow)
                # Round 2 note: reuse the SAME discovery step the 60 s job runs, so a background recheck that marks an
                # offer node-filled also captures its fill txid/taker/ts from this body (flag off: the hook reads off).
                item2 = getattr(_SIX, "_r16_item2", None)
                if st == "filled" and item2 and item2():
                    try: _SIX._discover_node_fill(oid, d, tnow)
                    except Exception: pass
        except Exception:
            pass
        finally:
            with _RECHECK_LOCK:
                _RECHECK_INFLIGHT.discard(oid)
            try:
                _db.release()
            except Exception:
                pass
    _threading.Thread(target=work, name="r15-offer-recheck", daemon=True).start()

def swap_node_offer_cached(oid):
    """WS25 Round 2: True when oid is already in the node-offer cache and still fresh (a peek, no fetch), so a cache hit
    does not count against the explorer budget. A bad id reads False."""
    if not isinstance(oid, str):
        return False
    o = oid.lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", o):
        return False
    now = _time.time()
    with _NODE_OFFER_LOCK:
        hit = _NODE_OFFER.get(o)
        return bool(hit and now - hit[0] < NODE_OFFER_TTL_S)

def swap_v2_node_settlement(body):
    """WS25 Round 2: read-only settlement facts (state, fill_txid, cancel_txid, taker) from a GET /api/swaps/<id> body,
    from the shared helper. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.node_settlement(body)
def swap_v2_node_cancel_txids(body):
    """WS29 item 4: every valid 64-hex cancel txid a GET /api/swaps/<id> body names, from the shared helper, so the
    orphan-cancel linker can match a thin-body archived swap-cancel to its offer. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.node_cancel_txids(body)
def swap_v2_node_fill_count(body):
    """WS27 item 3: the count of DISTINCT valid fill txids a GET /api/swaps/<id> body names, from the shared helper, so a
    row read filled by a node naming several fills does not get a 1/1 takes. Pure, no DB and no upstream read."""
    from .. import swapv2 as _V2
    return _V2.node_fill_count(body)
def fetch_log(endpoint):
    """Last ok / last error of the host's scheduled read of an upstream endpoint (no extra upstream call)."""
    return _db.q1("SELECT last_ok, last_err, err, fails FROM fetch_log WHERE endpoint=?", (endpoint,)) or {}

# ---- page layout and HTML helpers ----
def page(title, body, active, head=""):
    """The host's page chrome (header, nav, footer, base stylesheet) around the module's body; head goes into <head>."""
    from .. import views
    return views.page(title, body, active, head)
from ..ui import card, table, poa, utc, rel, addr_link, tx_link, line, plain, short, chart_skel, stat, intc, _ic  # noqa: F401,E402
from ..join import pbox, apps  # noqa: F401,E402   (the prompt box and the "Open in" app set)
from ..regcode import attrs as reg_attrs  # noqa: F401,E402   (optional wallet registry step on the Add Wallet prompt)
