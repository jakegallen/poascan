"""The module's HTTP surface. The host server calls api() for JSON; it takes paths without the
/v1 prefix (the host maps /api/v1/... onto /api/...). The explorer side reads swaps only through these same routes
(poascan/swapclient.py): /api/v1/price, /api/v1/swaps, /api/v1/swaps/status, /api/v1/swaps/price-history, /api/v1/swaps/<offer_id>."""
import contextlib, hashlib, json, logging, math, os, queue, re, threading, time
from collections import OrderedDict as _OrderedDict
from . import config as C, market as M, store as S, host as H, state as ST, indexer as IX

OFFER = re.compile(r"^/api/swaps/([A-Za-z0-9_-]{1,128})$")   # after /status and /price-history
INTENTS = re.compile(r"^/api/swap-v2-intents/([0-9a-fA-F]{64})$")   # WS9 item 5: per-offer v2 reservation intents (lowercased), flag-gated

EVENT = {"swap-offer": "offered", "swap-fill": "filled", "swap-cancel": "cancelled"}

def _verified(chains, addr):
    """{chain: address} for a poa1 address's verified external-chain links, as minepoa.com /api/chains publishes them."""
    c = chains.get(addr) if addr else None
    out = {k: v["addr"] for k, v in (c or {}).items() if isinstance(v, dict) and v.get("verified") and v.get("addr")}
    return out or None

def enrich(rows, detail=False):
    """Additive fields on offer rows, each only where POAScan already holds the data (no extra upstream reads):
    timeline (ledger swap txs, then expiry), maker_chains and taker_chains (verified links), and on fills
    fee_poa, fill_atts and fill_final. A field with no data is left out, never sent as null, except fill_epoch:
    every filled row carries it, null when the host cannot place the fill in an epoch. Unfilled rows leave it out.
    Every row carries settle(): taker_credit, taker_credit_at, taker_credit_txid, refund_txid, refund_at, receipt_state, money_moved
    (null when not applicable)."""
    rows = [dict(r) for r in rows]
    if not rows: return rows
    ch = S.chains(); ev = S.events_all(); marks = H.tx_marks([r.get("fill_txid") for r in rows]); rs = S.receipt_signed(); fs = S.fill_submitted()
    refunds = H.escrow_refunds() if hasattr(H, "escrow_refunds") else {}
    ep = getattr(H, "epoch_of_ts", None)   # optional host hook: network epoch of a ledger timestamp
    ws44 = _ws44()
    ws45 = _ws45()
    ep_index = None
    if ws44:
        # WS44 item 1: ONE light close-index read for the whole build (solely from epochs_raw, no _heavy/_bg_heavy), reused
        # for every filled row instead of the per-row heavy epoch_of_ts. On a host without the hook, or a read error, fall
        # back to the per-row ep() below (still correct, just heavy) so a fill_epoch is never silently wrong.
        _cidx = getattr(H, "epoch_close_index", None)
        if _cidx is not None:
            _abusy = getattr(H, "AnalyticsBusy", None) or ()
            try: ep_index = _cidx()
            except _abusy:
                # WS45 item 4 (flag off: byte-identical, the AnalyticsBusy is swallowed to None exactly as on origin/main):
                # an analytics-busy close-index read at cold boot must NOT fall back to the per-row heavy epoch_of_ts()
                # (400+ heavy reads). Propagate so _ws43_rebuild_list's `except abusy:` records analytics_busy and falls
                # back to the store snapshot. The non-busy fallback to None below stays for hosts without the hook or a
                # genuine non-busy read error.
                if ws45: raise
                ep_index = None
            except Exception: ep_index = None
    ST.correct(rows)
    on = getattr(H, "swap_v2_on", None)   # WS9 (POASCAN_SWAP_V2): a host without the hook, or the flag off, skips every v2 pass
    flag = bool(on and on())              # off by default: when off the version/explorer/node-filled passes are skipped and the rows are byte-identical
    r8on = getattr(H, "swap_v2_round8_on", None)   # WS27: Round 8 display fixes (POASCAN_SWAP_V2_ROUND8_FIXES, gated under v2)
    r8 = bool(r8on and r8on())            # off by default: when off every Round 8 branch below is skipped (byte-identical)
    r9on = getattr(H, "swap_v2_round9_on", None)   # WS28 item B: taker_credit fallback (POASCAN_SWAP_V2_ROUND9_FIXES, gated under v2)
    r9 = bool(r9on and r9on())            # off by default: when off settle gets no fallback and the credit is byte-identical
    r10on = getattr(H, "swap_v2_round10_on", None)   # WS29 item 3: fee_bp_basis on every filled row (POASCAN_SWAP_V2_ROUND10_FIXES, gated under v2)
    r10 = bool(r10on and r10on())         # off by default: when off settle adds no fee_bp_basis on own-fee rows (byte-identical)
    ws38on = getattr(H, "swap_ws38_r18_fixes_on", None)   # WS38 round-3 P1-1: a published escrow refund records the maker's balance watermark
    ws38 = bool(ws38on and ws38on())      # off by default: when off no watermark hook fires here (byte-identical)
    ws38_hook = getattr(H, "note_swap_change", None) if ws38 else None
    r9_fee_bp = r9_fee_basis = None
    if r9:   # one params read per build: swap_fee_bp from the cached /api/params mirror, else pnl's default 100
        r9_fee_bp = _params_fee_bp(_safe_params())
        r9_fee_basis = "params" if r9_fee_bp is not None else "default"
        if r9_fee_bp is None: r9_fee_bp = 100   # pnl.FEE_BP; a params outage never errors, never a DB write
    fev = S.fill_events([r.get("offer_id") for r in rows]) if (r8 and hasattr(S, "fill_events")) else {}
    if flag:
        # WS25 items 1, 2, 4: tag version/release (local fallback), confirm thin or placeholder bodies against minepoa
        # (bounded, cached explorer reads), and mark a node- or explorer-confirmed fill BEFORE node_fields/settle run,
        # so state_label, settle and the v2 passes all see the corrected status. All stored rows are untouched.
        bodies = S.offer_bodies([r.get("offer_id") for r in rows])
        fbs = S.fill_bodies([r.get("offer_id") for r in rows]) if hasattr(S, "fill_bodies") else {}
        _apply_versions(rows, bodies, fbs)
        if _ws46():
            _ws46_version_overlay(rows, bodies)   # WS46 item 6: a backfilled/attested fill with a thin/missing offer body reads v2 on list + detail + snapshot
        if ws44:
            if r10:
                _apply_v2_seen(rows)      # WS44 item 3: tag remembered v2 BEFORE reservation so a known thin/missing-body v2 offer is covered (not left fail-closed takeable:false)
            if not ws45:
                _apply_v2_reservation(rows)   # WS44 item 3: reservation FIRST (shared upstream budget priority), over archived + seen open v2 rows. WS45 item 1: SKIP the upstream reservation fetches in the build; reservation is overlaid at serve time from the dedicated refresher's cache (_ws45_resv_overlay / _r17_fill_takeable).
        _apply_explorer(rows, bodies, refunds, r8=r8, r10=r10, detail=detail)
        _apply_node_filled(rows, refunds)
        if r8:
            _apply_round8_fill_link(rows, fev, refunds)   # WS27 item 3: taker/fill_ts from the stored (non-final) swap-fill event, plus the 1/1 takes derivation
        if r10:
            _apply_v2_seen(rows)   # WS29 item 2: remember v2 offers and never emit v1 for a known one again (before the v2 passes read version)
        if ws44 and not ws45:
            # WS44 item 3: any open offer _apply_explorer just upgraded thin->v2 missed the reservation pass above; read
            # it now within the SAME shared upstream budget (only the still-missing open v2 rows, so already-covered
            # offers are never re-read). A row the settlement passes moved off open v2 keeps no reservation fields
            # (_ws44_strip_reservation below drops them), so the field set matches the non-WS44 order exactly.
            # WS45 item 1: SKIP this second upstream pass too; reservation is overlaid at serve time.
            _apply_v2_reservation([r for r in rows if r.get("version") == 2 and r.get("status") == "open"
                                   and "takeable" not in r and "reservation_state" not in r])
    for r in rows:
        tl = [dict(event=EVENT.get(e["kind"], e["kind"]), ts=e["ts"], txid=e["txid"]) for e in ev.get(r["offer_id"], [])]
        if r.get("status") == "expired" and r.get("expires_ts"): tl.append(dict(event="expired", ts=r["expires_ts"]))
        if r.get("fill_basis") in ("balances", "explorer", "node") and r.get("fill_txid") and not any(x.get("txid") == r["fill_txid"] for x in tl): tl.append(dict(event=EVENT.get("swap-fill", "filled"), ts=r.get("fill_ts"), txid=r["fill_txid"]))
        if r8:   # WS27 item 5: a filled row with a fill txid always shows the filled entry; its ts is fill_ts, else the stored event ts
            if r.get("status") == "filled" and r.get("fill_txid") and not any(x.get("txid") == r["fill_txid"] for x in tl):
                fe = fev.get(r.get("offer_id")) or {}
                tl.append(dict(event="filled", ts=r.get("fill_ts") if r.get("fill_ts") is not None else fe.get("ts"), txid=r["fill_txid"]))
            if r.get("created_ts") and not any(x.get("event") == "offered" for x in tl):   # offered entry from created_ts when no swap-offer event is archived
                tl.insert(0, dict(event="offered", ts=r["created_ts"], txid=r.get("offer_id")))
        if r.get("status") == "refunded" and r.get("refund_basis"): tl.append(dict(event="refunded", ts=r["refund_basis"]["ts"], txid=r["refund_basis"].get("notice_txid")))
        if r10 and r.get("status") == "cancelled" and r.get("status_basis") == "node" and r.get("cancel_txid") and not any(x.get("event") == "cancelled" for x in tl):
            tl.append(dict(event="cancelled", ts=r.get("cancel_ts"), txid=r["cancel_txid"]))   # WS29 item 4: a read-time (node) cancel has no stored swap-cancel event yet; still show the cancelled step
        if tl: r["timeline"] = tl
        m = _verified(ch, r.get("maker"))
        if m: r["maker_chains"] = m
        t = _verified(ch, r.get("taker"))
        if t: r["taker_chains"] = t
        if r.get("status") == "filled":
            if ws44 and ep_index is not None:
                r["fill_epoch"] = ep_index(r.get("fill_ts"))   # WS44 item 1: the once-per-build light index (zero heavy slots)
            else:
                r["fill_epoch"] = ep(r.get("fill_ts")) if ep else None   # always on fills: null when the epoch is not determinable
            if r.get("fee_bp") is not None and r.get("poa"): r["fee_poa"] = round(r["poa"] * r["fee_bp"] / 10000, 6)
            mk = marks.get(r.get("fill_txid"))
            if mk:
                if mk[0] is not None: r["fill_atts"] = int(mk[0])
                if mk[1] is not None: r["fill_final"] = bool(mk[1])
        r.update(settle(r, r["offer_id"] in rs, r["offer_id"] in fs, fee_bp_fallback=r9_fee_bp, fee_bp_basis=r9_fee_basis, r10=r10))
        nf = node_fields(r)
        r.update(nf)
        if r.pop("_r12_node_stale", None):   # WS33 item 5: an on-demand node read failed and only a past-TTL copy exists; mark the detail stale
            r["node_state_stale"] = True
        tk = r.pop("takes_json", None); tp = r.pop("take_path", None)
        if tk:
            try: r["takes"] = json.loads(tk)
            except ValueError: pass
        if tp: r["take_path"] = tp
        for k in ("node_state_ts", "node_checked", "node_err", "node_atts", "node_phase", "qualified_atts", "node_fill_atts", "payment_landed_at", "_ingested", "_node_fill_n"): r.pop(k, None)
        if "payment_landed" in r and r["payment_landed"] is None: r.pop("payment_landed")
        if nf.get("payment_landed_at"):
            r["payment_landed_at"] = nf["payment_landed_at"]
        er = refunds.get(r.get("offer_id"))
        if er:
            r["escrow_refund"] = er
            if ws38_hook and r.get("maker"):
                # WS38 round-3 P1-1 (flag off: skipped, byte-identical): a published escrow refund releases the maker's
                # escrowed POA and so changes the maker's balance, but it is derived from a close record (never ingested
                # as a swap tx), so no watermark was recorded and a pre-refund balance could read fresh. Record it,
                # deduped per offer. round-8: feed the +poa delta (prefer the published refund amount, else swaps.poa) so
                # the request path (which wins the per-offer dedupe over the indexer cycle) does not leave the expectation
                # at the create-only value, and mark the maker as a non-signer (an automatic refund never advances its
                # nonce). No upstream read; never raises.
                try:
                    _amt = er.get("amount") if isinstance(er, dict) else None
                    if _amt is None: _amt = r.get("poa")
                    ws38_hook([r.get("maker")], change_id="escrow:" + str(r.get("offer_id")), poa=_amt, maker=r.get("maker"), signer=False)
                except Exception: pass
        _expiry_fields(r)
    if flag:   # off by default: when off this block is skipped and the rows are byte-identical (version was set above)
        pr = _safe_params()
        _apply_v2_outcome(rows, pr)        # S11.1: a v2 "filled" is refunded/settling/released, not always Released
        _apply_v2_attestation(rows, pr)    # S11.2: v2 attestation progress and the held landing warning
        if ws44:
            _ws44_strip_reservation(rows)  # WS44 item 3: reservation already ran first; drop its fields from rows no longer open v2
        else:
            _apply_v2_reservation(rows)    # S11.3: reservation state and takeable for open v2 offers (on-demand node read)
    if _r17():
        # WS37 item 6 (flag off: skipped, no field, byte-identical): fill_value_usd on every filled row = the paid amount
        # (want) multiplied by the USD price per unit of the paid asset, preferring the price recorded at fill time
        # (fill_usd) and otherwise the cached current reference. Null when no price. fill_usd keeps its own meaning. The
        # cached FX is read once for the whole response, with no upstream call.
        _fx = S.fx() or {}
        for r in rows:
            if r.get("status") == "filled" or r.get("fill_final") is True:
                r["fill_value_usd"] = _fill_value_usd(r, _fx)
        _r17_fill_takeable(rows)
    if _ws46():
        # WS46 item 5/MF1: the live list/detail build reverts a WS46-recovered fill whose refund or cancel is now
        # published, AFTER _apply_v2_outcome so the reverted STATUS (not only the Refunded label) wins. enrich already
        # works on copied rows, so replacing the list is safe.
        try: rows = S.ws46_suppress(rows)
        except Exception: pass
    return rows

def _r17_fill_takeable(rows, now=None):
    """WS37 item 5 (only called with the flag on): every OPEN v2 offer row carries a boolean takeable. _apply_v2_reservation
    already sets it for the rows it read within the per-build budget; an open v2 row still missing a boolean takeable (one
    beyond the read budget, or on a host that did not read it) is completed from the ALREADY-cached reservation intents (a
    pure peek through swap_v2_intents_cached, never a new upstream read). If no cached intents exist, or the chain or expiry
    is unknown so the field math cannot decide, fail closed with takeable False and reservation_stale True rather than
    omitting the field or guessing the offer is free. Local only; never raises.

    WS45 item 3 (flag on): the serve-time reservation overlay is STRICT and fail-closed. On every open v2 row (not only the
    ones missing a boolean takeable) it RE-DECIDES from the cached entry's own fetched_at: a takeable:true is emitted ONLY
    when a cached reservation read under V2_INTENTS_TTL_S exists and decides a boolean, otherwise the row is flipped to
    takeable:false / reservation_stale:true with any stale reservation_state / reserved_until / reservation_take_path
    dropped. This is the chokepoint the detail path and every last-good / projection copy ride through (r17_fill_fields),
    so a cached body or a 304 can never extend a takeable:true past its 20 s TTL. Off (WS45 unset): byte-identical to the
    WS37 completeness pass above."""
    now = time.time() if now is None else now
    if _ws45():
        for r in rows:
            if isinstance(r, dict) and r.get("version") == 2 and r.get("status") == "open":
                _ws45_resv_decide(r, now)   # strict fail-closed re-decide (ignores any build-time takeable), mutates r in place
        return
    peek = getattr(H, "swap_v2_intents_cached", None)
    fields = getattr(H, "swap_v2_reservation_fields", None)
    for r in rows:
        if r.get("version") != 2 or r.get("status") != "open":
            continue
        if isinstance(r.get("takeable"), bool):
            continue
        if peek is not None and fields is not None:
            try:
                intents = peek(r.get("offer_id"))
            except Exception:
                intents = None
            if intents is not None:
                try:
                    r.update(fields(intents, r.get("chain"), r.get("expires_ts"), now))
                    if isinstance(r.get("takeable"), bool) and "reservation_stale" not in r:
                        r["reservation_stale"] = False   # the cached peek decided: say so explicitly (consistent shape)
                except Exception:
                    pass
        if not isinstance(r.get("takeable"), bool):
            r["takeable"] = False
            r["reservation_stale"] = True

def r17_fill_fields(rows):
    """WS37 items 5 and 6 (only called with the flag on): the serve-time, read-only completeness pass for offer rows that
    became filled through the monotonic projection, or arrived as a last-good / stored-row / cached copy, so they carry
    the SAME fields enrich() adds: fill_value_usd on every filled row (the paid amount times the USD price per unit,
    preferring fill_usd then the cached reference) and a fail-closed boolean takeable on every OPEN v2 row still missing
    one. Reads the cached FX once; no upstream read, no DB write. Mutates and returns the same list; never raises."""
    if not _r17() or not rows:
        return rows
    # WS45 must-fix 5: do NOT note demand here. This chokepoint also runs inside background work (the /swaps HTML warmer
    # via ws44_page_offers, and the _ws43 enriched rebuild), which would hold the 120 s demand gate open forever and block
    # idle shutdown. Demand is noted ONLY on the EXTERNAL /api/v1/swaps list and /api/v1/swaps/<id> detail HTTP handlers
    # (server.py), via SW.ws45_note_demand().
    try:
        _fx = S.fx() or {}
    except Exception:
        _fx = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        if (r.get("status") == "filled" or r.get("fill_final") is True) and r.get("fill_value_usd") is None:
            r["fill_value_usd"] = _fill_value_usd(r, _fx)
    try:
        _r17_fill_takeable(rows)
    except Exception:
        pass
    if _ws46():
        # WS46 item 5/MF1: the detail / last-good / stored-row / projection copy chokepoint reverts a WS46-recovered fill
        # whose refund or cancel is now published (status, not only label). r17_fill_fields mutates in place (its callers
        # keep their row references), so the reverted fields are merged back into each original dict.
        try:
            sup = S.ws46_suppress(rows)
            if sup is not rows:
                for orig, rr in zip(rows, sup):
                    if rr is not orig and isinstance(orig, dict) and isinstance(rr, dict):
                        orig.clear(); orig.update(rr)
        except Exception:
            pass
    return rows

def _fill_value_usd(r, fx):
    """WS37 item 6 (pure): the USD value of a filled swap = the paid amount (want) times the USD price per unit of the
    paid asset. USDC is 1; otherwise prefer the price recorded at fill time (fill_usd) and fall back to the cached current
    reference (fx[asset]). None when no price exists or want is not a real number. Never raises."""
    a = (r.get("asset") or "").upper()
    upu = 1.0 if a == "USDC" else (r.get("fill_usd") or (fx or {}).get(a) or None)
    want = r.get("want")
    if upu is None or not isinstance(want, (int, float)) or isinstance(want, bool):
        return None
    return want * upu

_NO_CAP = object()    # WS34 Addendum 1 C1: stands in for H.CAP_TIMEOUT on a host without the cap hook (never matches a real result)
V2_INTENTS_MAX = 25   # cap the on-demand intent reads per build: open v2 offers are few, so this is never a full-book poll
_V2_RESV_DUST_POA = 1000.0   # WS34 item 3: an open v2 offer below this POA is dust; non-dust offers are read first
_V2_RESV_ROT = [0]           # WS34 item 3: a per-process cursor so cache misses are read round-robin across builds

def _hardening():
    """WS34: the pre-mainnet hardening flag, read through the host hook (a host without it reads off). Off by default so
    _apply_v2_reservation reads open v2 rows in list order with no stale marker, byte-identical to 405cd558."""
    f = getattr(H, "swap_pre_mainnet_hardening_on", None)
    return bool(f()) if f else False

def _rotate(lst, r):
    """lst rotated left by r positions (r is reduced modulo len), so a later build starts where the last left off. Pure."""
    if not lst:
        return lst
    r %= len(lst)
    return lst[r:] + lst[:r]

def _v2_reservation_order(open_v2):
    """WS34 item 3: order the open v2 rows for the bounded reservation reads: non-dust (>= 1000 POA) newest first, then
    dust newest first, each tier rotated by the per-process cursor so an offer skipped in one build (past the cap) is read
    in a later one. Advances the cursor by V2_INTENTS_MAX. Pure except the cursor bump."""
    def ts(r):
        return r.get("created_ts") or r.get("first_seen") or 0
    nondust = sorted([r for r in open_v2 if (r.get("poa") or 0) >= _V2_RESV_DUST_POA], key=ts, reverse=True)
    dust = sorted([r for r in open_v2 if (r.get("poa") or 0) < _V2_RESV_DUST_POA], key=ts, reverse=True)
    rot = _V2_RESV_ROT[0]
    _V2_RESV_ROT[0] = rot + V2_INTENTS_MAX
    return _rotate(nondust, rot) + _rotate(dust, rot)

def _reserve_budget_s():
    """Optional wall-clock budget for the on-demand reservation reads in one /api/swaps build
    (POASCAN_V2_RESERVE_BUDGET_S, default 0 = no budget, the prior behavior). A positive value stops starting new reads
    once that many seconds of this build have elapsed, so a slow run of up to V2_INTENTS_MAX soft reads can never stall
    the build for their full sum. The first open v2 row is always read. Only consulted on the flag-on path."""
    try:
        v = float(os.environ.get("POASCAN_V2_RESERVE_BUDGET_S", "0") or "0")
    except ValueError:
        return 0.0
    return v if v > 0 else 0.0

def _apply_v2_reservation(rows, now=None):
    """WS9 (POASCAN_SWAP_V2) S11.3: add the reservation state and a takeable flag to OPEN v2 offer rows. Only reached
    from the flag-on block, so with the flag off /api/v1/swaps is byte-identical and no field is added. For each open v2
    row (status 'open', version 2) read its reservation intents on demand through the host (H.swap_v2_intents: cached and
    backed off, open v2 offers only, never a full-book poll; an absent host hook or a read that returned None leaves the
    row unchanged) and merge the pure reservation fields (H.swap_v2_reservation_fields): reservation_state, reserved_until,
    reservation_take_path (held only) and takeable. The read is capped at V2_INTENTS_MAX offers per build and, when
    POASCAN_V2_RESERVE_BUDGET_S is set, at that wall-clock budget as well (default off, first row always read); a non-open
    or v1 row is never read. The field math is pure (swapv2.reservation_fields); the only side effect is the guarded host
    read."""
    get = getattr(H, "swap_v2_intents", None)
    fields = getattr(H, "swap_v2_reservation_fields", None)
    if get is None or fields is None: return
    now = time.time() if now is None else now
    budget = _reserve_budget_s()
    start = time.monotonic()
    harden = _hardening()
    ws44 = _ws44()
    stale = getattr(H, "V2_INTENTS_STALE", None)
    if harden or ws44:
        # WS34 item 3 / WS44 item 3: read non-dust offers first and rotate cache misses round-robin, so 25 dust offers
        # cannot starve a real offer's reservation check AND an offer skipped past the cap in one build is read in a later
        # one. Same V2_INTENTS_MAX cap and POASCAN_V2_RESERVE_BUDGET_S budget as before.
        order = _v2_reservation_order([r for r in rows if r.get("version") == 2 and r.get("status") == "open"])
    else:
        order = [r for r in rows if r.get("version") == 2 and r.get("status") == "open"]
    read = 0
    for r in order:
        if read >= V2_INTENTS_MAX: break
        if budget and read and time.monotonic() - start >= budget: break   # wall-clock budget (default off): stop starting new soft reads, first row always read
        if ws44 and _ws44_up_over() and (read or _ws45()): break   # WS44 item 3: the shared build upstream budget elapsed; start no new read. WS45 item 1: with WS45 on, honour the budget EVEN on the first read of a pass (read == 0), so an already-exhausted build budget can never start another upstream read on a second _apply_v2_reservation pass (flag off: byte-identical, the `read and` guard is unchanged).
        read += 1
        _t = time.monotonic()
        intents = get(r.get("offer_id"))
        _ws44_up_add(time.monotonic() - _t)
        if harden and stale is not None and intents is stale:
            # WS34 item 3: a past-TTL or failed intents read fails closed, so a reserved offer is never shown takeable.
            r["reservation_stale"] = True
            r["takeable"] = False
            continue
        if intents is None: continue   # no host hook result or a failed read: leave the row as-is
        r.update(fields(intents, r.get("chain"), r.get("expires_ts"), now))

def _apply_versions(rows, bodies, fill_bodies=None):
    """WS9/WS25: tag each offer row with version (1 or 2) and release_mode ('receipt' or 'attested'). The archived
    swap-offer body wins through the host's shared detector. WS25: when that reads v1 and the swap-offer body is thin or
    missing (a {"epoch": null} placeholder archived while Tx lookup is halted), fall back to the archived swap-fill body
    (detect_version_fallback: a v2 swap-fill body tags the offer v2 attested); a real v1 body is never guessed up, and
    an offer with no v2 signal stays v1/receipt. No upstream read here (the bounded explorer fallback is _apply_explorer).
    Pure over the rows and the two pre-fetched body maps, so it is testable with fake maps and no database."""
    detect = H.swap_v2_version
    fallback = getattr(H, "swap_v2_detect_fallback", None)   # WS25: thin/missing body fallback; a host without it skips it
    fb = fill_bodies or {}
    for r in rows:
        oid = r.get("offer_id")
        body = bodies.get(oid)
        version, release_mode = detect(body)
        if version != 2 and fallback:
            version, release_mode = fallback(body, fb.get(oid))
        r["version"] = version
        r["release_mode"] = release_mode


EXPLORER_MAX = 25   # cap on NEW minepoa fetches (explorer tx + node per-offer) per enrich build. A cache hit is FREE
# (does not count), so a warm cache resolves every row and the list converges with the single-row detail.
EXPIRED_LOOKBACK_S = 6 * 3600   # only a recently expired row is probed for a late fill/cancel; ancient (pruned) expired
# rows are left alone so they never churn the budget or the 60s cache (they would 404 on GET /api/swaps/<id> anyway). A
# stored non-final settlement event is probed regardless of age (bounded: only the few offers that carry one).

# NOTE (takes): the live minepoa GET /api/swaps/<id> body for a v2 offer carries no takes count (its keys are offer_id,
# state, fill_txids, maker, expires_ts, as_of, checkpoint_height, stale_age_s), and neither the explorer offer tx nor the
# fill tx carries one. There is no public single-id source for a v2 takes count. WS27 item 3 therefore does NOT read a
# takes count upstream; with POASCAN_SWAP_V2_ROUND8_FIXES on it only DERIVES a 1/1 takes (additive takes_basis "fill")
# for a v2 row that reads filled with exactly one known fill (one fill txid, the node not naming several, not refunded),
# since such an offer had exactly one taker; any other v2 filled row with missing/all-zero takes OMITS takes rather than
# send a misleading 0/0 (a row with a real positive takes is left as stored). Flag off, takes are byte-identical.


def _takes_all_zero(takes):
    """True when a takes dict carries no positive count (a filled offer should carry at least one). Pure."""
    if not isinstance(takes, dict):
        return True
    return not any(isinstance(takes.get(k), int) and not isinstance(takes.get(k), bool) and takes.get(k) > 0
                   for k in ("registered", "released", "lapsed_unsigned", "other", "pending"))


def _row_takes_missing(r):
    """True when a row carries no real takes count yet (no takes_json, or an all-zero one). Pure."""
    tj = r.get("takes_json")
    if not tj:
        return True
    try:
        return _takes_all_zero(json.loads(tj))
    except (ValueError, TypeError):
        return True


def _apply_round8_fill_link(rows, fill_events, refunds):
    """WS27 item 3 (POASCAN_SWAP_V2_ROUND8_FIXES): for a row that reads FILLED with a null taker, link the taker and
    fill_ts from the offer's stored swap-fill EVENT even when that event is not final (the explorer fill is not final
    while Fast index is down), as long as the event is not dropped and the node does not say cancelled. Never overwrites
    a non-null taker and never touches a cancelled/expired/open/v1 row; a row with a published escrow refund (items 4,5)
    gets neither the taker/fill link nor a derived takes. Then, for a v2 filled row with missing/all-zero takes: DERIVE
    an additive takes 1/1 with takes_basis 'fill' ONLY when exactly one fill is known (a fill txid is linked and the node
    did not name several, item 3) and the row is not refunded; otherwise OMIT takes (takes_json None, item 5) rather than
    send a misleading 0/0. A row carrying a real positive takes is left as stored. Pure over the rows, the pre-fetched
    fill-event map (fill_events: earliest non-dropped swap-fill per offer, from store.fill_events) and the escrow-refund
    map; no upstream read."""
    for r in rows:
        if r.get("status") != "filled":
            continue
        if r.get("node_state") == "cancelled" or r.get("cancel_txid"):
            continue
        refunded = bool(refunds.get(r.get("offer_id")))   # WS27 items 4, 5: a published escrow refund reads Refunded
        fe = fill_events.get(r.get("offer_id"))
        if not refunded and fe and fe.get("txid"):   # a refunded fill links no taker/fill
            if not r.get("taker") and fe.get("addr"):
                r["taker"] = fe["addr"]
            if r.get("fill_ts") is None and fe.get("ts") is not None:
                r["fill_ts"] = fe["ts"]
            if not r.get("fill_txid"):
                r["fill_txid"] = fe["txid"]
                r["fill_basis"] = r.get("fill_basis") or "event"
        # takes: 1/1 only for a v2 filled offer with exactly one known fill (one fill txid, node not multi-fill, not
        # refunded); any other v2 filled row with missing/all-zero takes omits takes rather than send a misleading 0/0
        if r.get("version") == 2 and _row_takes_missing(r):
            if not refunded and r.get("fill_txid") and r.get("_node_fill_n", 1) <= 1:
                r["takes_json"] = json.dumps({"registered": 1, "released": 1, "lapsed_unsigned": 0, "other": 0, "pending": 0,
                                              "last_take_ts": r.get("fill_ts")}, separators=(",", ":"))
                r["takes_basis"] = "fill"
            else:
                r["takes_json"] = None   # WS27 item 5: omit, do not send 0/0


def _settle_from_node(r, s, read_explorer, refunds, r8=False):
    """Apply read-only settlement to a row from a GET /api/swaps/<id> body (parsed by swapv2.node_settlement): a final
    node fill or cancel wins over a stale open/expired/delisted/held row (never over a cancel_txid or an escrow refund).
    On a node 'filled' set status filled with an additive status_basis 'node', a read-time node_state 'filled' (so
    node_fields reads Released and settle reads money_moved true), the fill txid from the node's fill_txids, and the
    taker from the fill tx's from_addr (the node body carries no taker; confirmed a final swap-fill via the explorer
    read). On a node 'cancelled' set status cancelled with the node's cancel txid and clear taker/fill. Stored rows are
    untouched; only the read-time row dict is edited."""
    if r.get("cancel_txid") or refunds.get(r.get("offer_id")):
        return   # never override a linked cancel or a published escrow refund
    st = (s or {}).get("state")
    if st == "filled":
        fill = s.get("fill_txid")
        taker = r.get("taker") or s.get("taker")
        fill_ts = None
        if fill and read_explorer is not None and (not taker or r.get("fill_ts") is None):
            tx = read_explorer(fill)   # confirm the fill tx and read its taker (from_addr) and ts
            kind, final = H.swap_v2_settlement_kind(tx) if isinstance(tx, dict) else (None, False)
            if isinstance(tx, dict) and kind == "fill" and (r8 or final):   # flag off: final-only (byte-identical to main). WS27 item 3 (r8 on): the explorer fill lags final while Fast index is down, so a swap-fill tx (final or not) still names the taker + ts
                taker = taker or tx.get("from_addr")
                fill_ts = tx.get("ts")
        r["status"] = "filled"; r.setdefault("status_basis", "node")
        r["node_state"] = "filled"   # read-time only: drives Released + money_moved
        if taker and not r.get("taker"): r["taker"] = taker
        if fill and not r.get("fill_txid"): r["fill_txid"] = fill
        if r.get("fill_ts") is None and fill_ts is not None: r["fill_ts"] = fill_ts
        r["fill_basis"] = r.get("fill_basis") or "node"
    elif st == "cancelled":
        r["status"] = "cancelled"; r.setdefault("status_basis", "node")
        if s.get("cancel_txid") and not r.get("cancel_txid"): r["cancel_txid"] = s["cancel_txid"]
        r["taker"] = None; r["fill_txid"] = None; r["fill_ts"] = None


def _settle_from_stored_event(r, ev, read_explorer, refunds):
    """Fallback for a PRUNED offer (GET /api/swaps/<id> 404s) that still has a stored, maybe non-final, swap-fill or
    swap-cancel EVENT: confirm that event's txid against the explorer (GET /api/explorer/tx/<txid>) and, when it is a
    final swap-fill or swap-cancel, settle the row the same way as a node fill/cancel. A fill wins over a cancel. Never
    overrides a cancel_txid or an escrow refund. Bounded (one explorer read, budget-gated and cached); no DB write."""
    if r.get("cancel_txid") or refunds.get(r.get("offer_id")) or read_explorer is None:
        return
    fill = ev.get("fill"); cancel = ev.get("cancel")
    # a final fill wins; when the fill event is not final, fall back to a final cancel (both-events case)
    if fill:
        tx = read_explorer(fill.get("txid"))
        kind, final = H.swap_v2_settlement_kind(tx) if isinstance(tx, dict) else (None, False)
        if final and kind == "fill":
            r["status"] = "filled"; r.setdefault("status_basis", "explorer"); r["node_state"] = "filled"
            if not r.get("taker"): r["taker"] = tx.get("from_addr") or fill.get("addr")
            if not r.get("fill_txid"): r["fill_txid"] = fill.get("txid")
            if r.get("fill_ts") is None: r["fill_ts"] = tx.get("ts") or fill.get("ts")
            r["fill_basis"] = r.get("fill_basis") or "explorer"
            return
    if cancel:
        tx = read_explorer(cancel.get("txid"))
        kind, final = H.swap_v2_settlement_kind(tx) if isinstance(tx, dict) else (None, False)
        if final and kind == "cancel":
            r["status"] = "cancelled"; r.setdefault("status_basis", "explorer")
            if not r.get("cancel_txid"): r["cancel_txid"] = cancel.get("txid")
            r["taker"] = None; r["fill_txid"] = None; r["fill_ts"] = None


def _round12_api():
    """WS33: whether the swap v2 Round 12 fixes are on, via the host hook (a host without it reads off). Mirrors how the
    other rounds reach the flag so the swap package stays host-agnostic."""
    f = getattr(H, "swap_v2_round12_on", None)
    return bool(f()) if f else False


def _r15_api():
    """WS35: whether the Round 15 fill-indexing fixes are on, via the host hook (a host without it reads off, so the
    overlay stays byte-identical to 87447980)."""
    f = getattr(H, "swap_r15_mm_on", None)
    return bool(f()) if f else False


def _r16_item2():
    """WS36 Addendum 1 (Item 2 Part 2): whether the monotonic fill projection and node-fill durability are on, via the
    host hook (a host without it reads off, so the cache version, the ETag and every served copy stay byte-identical to
    origin/main)."""
    f = getattr(H, "swap_r16_item2_fills_on", None)
    return bool(f()) if f else False

def _r17():
    """WS37: whether the Round 17 fixes are on, via the host hook (a host without it reads off, so enrich() and every
    served copy stay byte-identical to origin/main 8fe804c1)."""
    f = getattr(H, "swap_r17_fixes_on", None)
    return bool(f()) if f else False

def _ws46():
    """WS46: whether the catch-missing-v2-fills work is on, via the host hook (a host without it reads off, so the
    expired-node-filled upgrade, the WS46 version overlay and the diagnostics counters are absent and every served copy
    stays byte-identical to origin/main)."""
    f = getattr(H, "swap_ws46_missing_v2_fills_on", None)
    return bool(f()) if f else False

def _ws47():
    """WS47: whether retiring/archiving v1 swaps is on, via the host hook (a host without it reads off, so the durable
    version table is never read, no archive exclusion applies and every served copy and ETag stays byte-identical to
    origin/main). Gated under POASCAN_SWAP_V2 by the hook itself."""
    f = getattr(H, "swap_ws47_retire_v1_on", None)
    return bool(f()) if f else False

def ws47_on():
    """WS47: exported gate so server.py and the quote reach the flag through the swap package (never a `..` host import).
    False off-flag or when POASCAN_SWAP_V2 is off."""
    return _ws47()

def _ws49():
    """WS49: whether keeping taker credit on stored-copy fallbacks is on, via the host hook (a host without it reads off,
    so no stored-copy fallback computes settlement, no field is added and no read is added, and every served copy and
    ETag stays byte-identical to origin/main). Gated under POASCAN_SWAP_V2 by the hook itself."""
    f = getattr(H, "swap_ws49_fallback_taker_credit_on", None)
    return bool(f()) if f else False

def _ws50():
    """WS50: whether the host serves tx lookups from the local index when upstream is paused, via the host hook (a host
    without it reads off, so ws50_swap_for_txid returns None and every copy, header and ETag stays byte-identical to
    origin/main). NOT gated under POASCAN_SWAP_V2: the swap-row evidence it exposes is read regardless of v2, while the
    WS49 credit it may attach still gates on _ws49() at its own call."""
    f = getattr(H, "swap_ws50_tx_local_fallback_on", None)
    return bool(f()) if f else False

def _ws50_conflict_fill(tid, offer_ids):
    """WS50 review fix 1: two or more DISTINCT offers claim the SAME fill txid. Read only. Do not guess an offer: return
    ONLY the fields that are identical across every claiming offer (anything that differs becomes null), mark conflict True
    so the host serves it partial, and attach NO credit or settlement field. fill_final stays a pure tx property (the one
    swap_events row for this txid). Returns None if fewer than two offers actually project (the caller then continues with
    its single-offer result); never raises, never writes."""
    try:
        projs = [p for p in (S.ws50_project_ro(o) for o in offer_ids) if p]
        if len(projs) < 2:
            return None
        def common(key):
            vals = [p.get(key) for p in projs]
            return vals[0] if vals and all(v == vals[0] for v in vals) else None
        ev = H.q1("SELECT final, dropped FROM swap_events WHERE txid=? AND kind='swap-fill'", (tid,))
        fill_final = bool(ev and ev["final"] and not ev["dropped"])
        vers = set()
        for o in offer_ids:
            v = S.ws47_version_ro(o)
            vers.add(v if v in (1, 2) else None)
        ver = next(iter(vers)) if len(vers) == 1 else None
        labels = set()
        for p in projs:
            try:
                labels.add(node_fields(p).get("state_label"))
            except Exception:
                labels.add(None)
        def _as_of(p):
            return p.get("updated") or p.get("node_state_ts") or p.get("fill_ts") or p.get("created_ts")
        as_ofs = [x for x in (_as_of(p) for p in projs) if x]
        return dict(offer_id=None, role="fill", src="swaps", version=ver,
                    archived=bool(_ws47() and ver == 1 and len(vers) == 1), conflict=True,
                    status=common("status"), state_label=(next(iter(labels)) if len(labels) == 1 else None),
                    maker=common("maker"), taker=common("taker"), poa=common("poa"), asset=common("asset"),
                    want=common("want"), fill_txid=tid, cancel_txid=None,
                    fill_ts=common("fill_ts"), cancel_ts=None, created_ts=common("created_ts"),
                    node_state_ts=common("node_state_ts"), updated=common("updated"),
                    fill_final=fill_final, as_of_ts=(max(as_ofs) if as_ofs else None))
    except Exception:
        return None

def ws50_swap_for_txid(tid):
    """WS50 (read only, NO upstream read, NO DB write, NO lazy table): the local swap evidence for one exact tx id, as a
    plain dict the host tx fallback maps onto a tx, or None when no swap row references the id. The id is matched as an
    offer id, a fill_txid, a cancel_txid (all in swaps) or a durable swap_node_fills.fill_txid; the offer is then
    projected read only (store.ws50_project_ro, the SAME projection offer() builds, minus its writes). The returned dict
    carries: offer_id, role ('offer' | 'fill' | 'cancel'), version, archived (WS47 durable v1, read only), status,
    state_label, maker, taker, poa, asset, want, fill_txid, cancel_txid, fill_ts, cancel_ts, created_ts, as_of_ts (the
    stored time of the primary copy: updated, else node_state_ts, else fill/cancel/created ts), fill_final (True only
    when a final, non-dropped swap_events row records THIS fill id; node/book evidence alone is never final), and, only
    when WS49 is on AND the id is the offer's CURRENT fill, the settlement credit fields (fee_poa, taker_credit,
    taker_credit_at, taker_credit_txid, money_moved, receipt_state, refund_txid, refund_at) from
    _ws49_fallback_settlement on a read-only projection. Refunded / cancelled / held / WS46-reverted fills carry null
    credit (settle() + _apply_v2_outcome + ws46 enforce it). Returns None off the WS50 hook or on any error; never
    raises, never writes. The swap module never calls the host back; the host maps this dict onto the public tx."""
    if not (_ws50() and isinstance(tid, str) and re.fullmatch(r"[0-9a-fA-F]{64}", tid or "")):
        return None
    tid = tid.lower()
    try:
        oid = None; role = None; matched = None
        r0 = H.q1("SELECT offer_id FROM swaps WHERE offer_id=?", (tid,))
        if r0:
            oid, role, matched = tid, "offer", "swaps"
        else:
            r0 = H.q1("SELECT offer_id FROM swaps WHERE fill_txid=? LIMIT 1", (tid,))
            if r0:
                oid, role, matched = r0["offer_id"], "fill", "swaps"
            else:
                r0 = H.q1("SELECT offer_id FROM swaps WHERE cancel_txid=? LIMIT 1", (tid,))
                if r0:
                    oid, role, matched = r0["offer_id"], "cancel", "swaps"
                else:
                    r0 = H.q1("SELECT offer_id FROM swap_node_fills WHERE fill_txid=? LIMIT 1", (tid,))
                    if r0:
                        oid, role, matched = r0["offer_id"], "fill", "swap_node_fills"
        if not oid:
            return None
        # WS50 review fix 1: if this is a fill txid that 2+ DISTINCT offers claim, do not guess an offer (the LIMIT 1 above
        # picks one). Serve only the common fields, no credit. One offer (even listed in both swaps and swap_node_fills) is
        # not a conflict.
        if role == "fill":
            claimers = []
            for _t, _col in (("swaps", "fill_txid"), ("swap_node_fills", "fill_txid")):
                for row in (H.q("SELECT DISTINCT offer_id FROM %s WHERE %s=?" % (_t, _col), (tid,)) or []):
                    if row["offer_id"] and row["offer_id"] not in claimers:
                        claimers.append(row["offer_id"])
            if len(claimers) > 1:
                return _ws50_conflict_fill(tid, claimers)
        r = S.ws50_project_ro(oid)
        if not r:
            return None
        # fill finality: ONLY a final, non-dropped swap_events row for THIS exact id proves the fill final. A node-fill
        # row or a 'filled' book status is the swap OUTCOME, never tx finality (reported distinctly).
        fill_final = False
        if role == "fill":
            ev = H.q1("SELECT final, dropped FROM swap_events WHERE txid=? AND kind='swap-fill'", (tid,))
            fill_final = bool(ev and ev["final"] and not ev["dropped"])
        ver = S.ws47_version_ro(oid)
        if ver is None and r.get("version") in (1, 2):
            ver = r.get("version")
        out = dict(offer_id=oid, role=role, src=matched, version=ver,
                   archived=bool(_ws47() and ver == 1),
                   status=r.get("status"), maker=r.get("maker"), taker=r.get("taker"),
                   poa=r.get("poa"), asset=r.get("asset"), want=r.get("want"),
                   fill_txid=r.get("fill_txid"), cancel_txid=r.get("cancel_txid"),
                   fill_ts=r.get("fill_ts"), cancel_ts=r.get("cancel_ts"), created_ts=r.get("created_ts"),
                   node_state_ts=r.get("node_state_ts"), updated=r.get("updated"),
                   fill_final=fill_final)
        try:
            out["state_label"] = node_fields(r).get("state_label")
        except Exception:
            out["state_label"] = None
        out["as_of_ts"] = (r.get("updated") or r.get("node_state_ts")
                           or (r.get("fill_ts") if role == "fill" else None)
                           or (r.get("cancel_ts") if role == "cancel" else None)
                           or r.get("created_ts"))
        # WS49 credit: only when the id is the offer's CURRENT fill (not an offer tx, a cancel tx, or a different fill).
        if _ws49() and role == "fill" and r.get("fill_txid") == tid:
            try:
                st = _ws49_fallback_settlement([dict(r)])[0]
            except Exception:
                st = {}
            for k in ("fee_poa", "taker_credit", "taker_credit_at", "taker_credit_txid",
                      "money_moved", "receipt_state", "refund_txid", "refund_at"):
                if k in st:
                    out[k] = st.get(k)
        return out
    except Exception:
        return None

def ws50_event_for_txid(tid):
    """WS50 (read only, NO write): the stored swap tx event for one exact tx id, as {kind, offer_id, body, final,
    dropped, ts, as_of_ts}, or None. Keeps the swap_events read inside the swap package (the host tx fallback never reads
    swap tables itself). body is the actually-stored swap tx body (never synthesized). Never raises."""
    if not (_ws50() and isinstance(tid, str) and re.fullmatch(r"[0-9a-fA-F]{64}", tid or "")):
        return None
    tid = tid.lower()
    try:
        e = H.q1("SELECT * FROM swap_events WHERE txid=?", (tid,))
        if not e:
            return None
        k = e.keys()
        body = None
        try:
            body = json.loads(e["json"]) if e["json"] else None
        except Exception:
            body = None
        return dict(kind=e["kind"], offer_id=e["offer_id"],
                    body=body if isinstance(body, dict) else None,
                    final=bool(e["final"]) if "final" in k else False,
                    dropped=bool(e["dropped"]) if "dropped" in k else False,
                    ts=e["ts"],
                    as_of_ts=(e["checked"] if "checked" in k else None) or (e["first_seen"] if "first_seen" in k else None) or e["ts"])
    except Exception:
        return None

def ws47_versions(oids):
    """WS47: {offer_id: durable version (1 or 2)} for these offers (absent = unknown), through the store. {} off-flag or
    on error. ONE batched read, never per-row. The exported door server.py and the quote read the durable map through."""
    if not _ws47():
        return {}
    try:
        return S.ws47_versions(oids)
    except Exception:
        return {}

def _ws47_resolve(rows):
    """WS47 items 1/3 (only with the flag on): resolve the DURABLE version onto each row (a confirmed v2 WINS over a
    served/snapshot/store label of 1, so a real v2 a store copy mislabelled v1 is never dropped) and return the ARCHIVED
    offer-id set (durable confirmed v1). ONE batched read. Mutates the rows it is given (callers pass copies on a shared
    cache path). Empty set off-flag, no rows, or on error. Never raises."""
    if not _ws47() or not rows:
        return frozenset()
    try:
        dv = S.ws47_versions([r.get("offer_id") for r in rows if isinstance(r, dict)])
    except Exception:
        return frozenset()
    if not dv:
        return frozenset()
    for r in rows:
        if isinstance(r, dict) and dv.get(r.get("offer_id")) == 2 and r.get("version") != 2:
            r["version"] = 2
            r["release_mode"] = "attested"
    return frozenset(o for o, v in dv.items() if v == 1)

def ws47_filter(rows, version_param=None):
    """WS47 item 3 (only with the flag on): apply the durable archive exclusion and the redefined ?version semantics to a
    row list BEFORE counting and pagination, so the API and every server-rendered page agree. First resolves durable
    versions (a confirmed v2 wins over a mislabel); then by version_param:
      * '1'  -> ONLY archived confirmed v1 (unknown is NEVER returned as v1).
      * '2'  -> confirmed v2 AND unknown (never drops a real v2 a store copy labelled v1).
      * else -> drop archived confirmed v1 (unknown + confirmed v2 stay).
    COPIES the rows so a shared cache snapshot is never mutated, and returns the new list. Uses the DURABLE classification
    only, never the served (version or 1) label the old hide used. rows are returned unchanged off-flag. Never raises."""
    if not _ws47() or not rows:
        return rows
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    archived = _ws47_resolve(out)
    vp = (version_param or "").strip().lower()
    if vp in ("1", "v1"):
        return [r for r in out if isinstance(r, dict) and r.get("offer_id") in archived]
    # default and ?version=2 both exclude archived confirmed v1; ?version=2 additionally keeps only non-archived (which
    # is confirmed v2 + unknown). Since archived IS the confirmed-v1 set, dropping it covers both cases.
    return [r for r in out if not (isinstance(r, dict) and r.get("offer_id") in archived)]

def ws47_mark_archived_detail(body):
    """WS47 item 4 (only with the flag on): add archived:true to a {offer, events} detail whose offer is a DURABLE
    confirmed v1, and resolve a durable v2 onto the offer version. Unknown and v2 details are returned unchanged (no
    archived field). Does NOT mutate the input (fresh dicts). Never raises."""
    if not _ws47() or not isinstance(body, dict):
        return body
    offer = body.get("offer")
    if not isinstance(offer, dict):
        return body
    oid = offer.get("offer_id")
    dv = ws47_versions([oid]).get(oid) if oid else None
    if dv is None:
        return body
    out_offer = dict(offer)
    if dv == 2:
        out_offer["version"] = 2; out_offer["v"] = 2
        out_offer["release_mode"] = out_offer.get("release_mode") or "attested"
        out_offer.pop("version_confirmed", None)
    elif dv == 1:
        out_offer["archived"] = True
    out = dict(body); out["offer"] = out_offer
    return out

def ws46_on():
    """WS46: the server's diag gate (item 7 adds swap_ws46 to /api/v1/swaps/diagnostics only when BOTH WS45 and WS46 are
    on). Mirrors _ws46(); exported so server.py can gate the diag body without reaching into the swap module internals."""
    return _ws46()

def ws46_stats():
    """WS46 item 7 (read-only, zero DB, zero upstream): the in-memory WS46 indexer counters (checked, node_recorded,
    intents_recorded, backfilled, skipped_refund, conflicts, errors). Safe whatever the flag; zeros off-flag."""
    from . import indexer as _I
    try:
        return _I.ws46_stats()
    except Exception:
        return None

def _ws46_version_overlay(rows, bodies=None):
    """WS46 item 6 (only called with the flag on): a row with durable fill evidence whose archived swap-offer body is
    missing or thin reads version 2 / release_mode 'attested' on the list, detail AND the WS41 store/boot snapshot (fixes
    the backfilled offer that lists v1 but details v2). A real non-thin v1 offer body still wins (never guessed up). The
    ONE shared overlay enrich() and _r17_serve_label both call, so they cannot diverge. `bodies` is the pre-fetched
    offer-body map when the caller has one (enrich); when None it is read here (the snapshot path). Reads durable
    evidence once for the batch."""
    if not rows:
        return
    is_thin = getattr(H, "swap_v2_is_thin", None)
    oids = [r.get("offer_id") for r in rows if isinstance(r, dict)]
    if bodies is None:
        try:
            bodies = S.offer_bodies(oids)
        except Exception:
            bodies = {}
    try:
        ev = S.node_fills(oids)
    except Exception:
        ev = {}
    for r in rows:
        if not isinstance(r, dict) or r.get("version") == 2:
            continue
        oid = r.get("offer_id")
        if oid not in ev:
            continue
        body = bodies.get(oid)
        thin = bool(is_thin(body)) if is_thin else (body is None)
        if thin:
            r["version"] = 2
            r["release_mode"] = "attested"

def _ws41():
    """WS41: whether restart-swaps serving is on, via the host hook (a host without it reads off, so the prebuilt
    full-list snapshot is never built or served and every copy stays byte-identical to origin/main)."""
    f = getattr(H, "swap_ws41_restart_swaps_on", None)
    return bool(f()) if f else False

def _ws43():
    """WS43: whether the keep-the-WS41-snapshot-current-under-load freshness work is on, via the host hook, AND only
    when WS41 is on (the WS43 freshness paths live entirely inside the WS41 restart-swaps serving path). A host without
    the hook, or WS41 off, reads off, so the honest enriched refresh, the serve-time last_open_seen overlay, the store
    fallback and the bounded background refresh retry are all absent and every copy stays byte-identical to origin/main."""
    if not _ws41():
        return False
    f = getattr(H, "swap_ws43_swaps_freshness_on", None)
    return bool(f()) if f else False


def _settle_prio(r, has_event, now, r8=False, r10=False, detail=False):
    """The settlement-read priority of a row, or None when it should get no settlement read. An INGESTED row (the
    synthesized detail of an unarchived offer, _ingested set) ALWAYS gets its one settlement read (prio 0), whatever its
    status or age: it is not in the DB, so the node-recheck job never ran on it, and a brand-new fast-filled open offer
    or a >EXPIRED_LOOKBACK_S-expired one would otherwise read open/expired. This only affects the single-row detail
    build (list rows are never ingested, so the 997-row list budget is unchanged). Otherwise: 0 a filled row still
    missing its taker or fill txid (the cheap, high-value link, item 5); 1 a stored pending settlement event (any age)
    or a delisted/held row (active mismatches that may hide a late fill/cancel); 2 a RECENTLY expired row (within
    EXPIRED_LOOKBACK_S) with no stored event; 3 (WS27 item 4, only when r8) a stored OPEN v2 row, so the list sees a fast
    fill the detail would, at the LOWEST priority inside the same 25-read budget; None an ancient expired row (pruned on
    minepoa) and, when r8 is off, an open row. Keeps a tight budget on the rows that actually mismatch. Pure."""
    if r.get("_ingested"):
        return 0
    st = r.get("status")
    # WS33 item 3: on a single-offer DETAIL build with the Round 12 flag on, an open or delisted v2 row reads the node at
    # priority 0 (ahead of the delisted/held priority 1 and the Round 8 open-v2 priority 3), so a detail reflects a fast
    # fill or a fill that left the book promptly; still bounded and cached. A LIST build (detail False) is unchanged, and
    # flag off is byte-identical (open v2 keeps priority 3 under Round 8, or no read).
    if detail and r.get("version") == 2 and st in ("open", "delisted") and _round12_api():
        return 0
    if st == "filled":
        return 0 if (not r.get("fill_txid") or not r.get("taker")) else None
    if st == "cancelled":
        return None
    if has_event or st in ("delisted", "held"):
        return 1
    if st == "expired":
        exp = r.get("expires_ts")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and (now - exp) <= EXPIRED_LOOKBACK_S:
            return 2
        if r10:
            return 5   # WS29 item 4: an expired row with no stored settlement, beyond EXPIRED_LOOKBACK_S, checked against the node (lowest priority, inside the same bounded budget, cache-first) so a late cancel reads Cancelled not Expired
    if r8 and st == "open" and r.get("version") == 2:
        return 3   # WS27 item 4: a stored open v2 row, lowest priority, so list and detail agree on a fast fill
    return None


def _apply_explorer(rows, bodies, refunds, now=None, r8=False, r10=False, detail=False):
    """WS25 (POASCAN_SWAP_V2) items 1 and 2, bounded and cached. Two minepoa sources, both single-id, LRU-cached and
    rate-limited through the host:
      * GET /api/explorer/tx/<offer_id> for the version fallback (item 1): when a row is still v1 and its archived
        swap-offer body is thin, tag it v2/attested if the explorer offer tx says v == 2.
      * GET /api/swaps/<offer_id>, the node per-offer read (the same endpoint the node-recheck job uses), for settlement
        (item 2): a final node fill or cancel wins over a stale open/expired/delisted/held row, linking the taker (from
        the fill tx) and fill txid (from the node's fill_txids) and setting money moved. When the node 404s (a pruned
        offer) and the row still has a stored non-final fill/cancel event, that event's txid is confirmed against the
        explorer instead (_settle_from_stored_event).
    Budget: at most EXPLORER_MAX NEW fetches per build; a cache hit is FREE, so a warm cache resolves every row and the
    list converges with the single-row detail. Rows are walked in settlement priority (_settle_prio): a filled row
    missing its link first, then delisted/held or a stored pending event, then recently expired; ancient (pruned)
    expired and open rows get no settlement read, so they never churn the budget. Version fallback runs for any thin,
    still-v1 row. No DB write; the only side effect is the guarded, bounded host read; interpretation is pure (swapv2)."""
    explorer = getattr(H, "swap_explorer_tx", None)
    node = getattr(H, "swap_node_offer", None)
    is_thin = getattr(H, "swap_v2_is_thin", None)
    node_settle = getattr(H, "swap_v2_node_settlement", None)
    node_fill_count = getattr(H, "swap_v2_node_fill_count", None)   # WS27 item 3: distinct fill txids the node names (for the 1/1 takes gate)
    xpeek = getattr(H, "swap_explorer_tx_cached", None)
    npeek = getattr(H, "swap_node_offer_cached", None)
    if is_thin is None:
        return
    now = time.time() if now is None else now
    sev = S.settlement_events([r.get("offer_id") for r in rows]) if hasattr(S, "settlement_events") else {}
    budget = [EXPLORER_MAX]
    _harden = _hardening()   # WS34 Addendum 1 C1: cap each NEW request-path explorer/node read at ONDEMAND_TIMEOUT
    # The cap goes through the host door (H.cap_upstream / H.CAP_TIMEOUT), not a `..` import here, so the swap boundary
    # check stays clean. A host without the hook keeps the direct read (flag-off and standalone hosts byte-identical).
    _cap_fn = getattr(H, "cap_upstream", None)
    _CAP = getattr(H, "CAP_TIMEOUT", _NO_CAP)   # a unique sentinel when the host has none, so `is _CAP` never matches a real result
    def _capped(fn):
        """Run one upstream read with a wall-clock cap under the hardening flag, so a hung upstream read during a swap
        list build cannot hold the heavy slot; CAP_TIMEOUT means serve stored rows for this offer. Flag off: direct read."""
        if not _harden or _cap_fn is None:
            return fn()
        return _cap_fn(fn)

    def read_explorer(key):
        if explorer is None or not key:
            return None
        fresh = not (xpeek and xpeek(key))
        if fresh and budget[0] <= 0:
            return None            # over budget: do not start a NEW fetch (a cached copy would have been free)
        if fresh and _ws44_up_over():
            return None            # WS44 item 3: the shared build upstream budget elapsed; start no NEW read (a cached copy was free)
        _t = time.monotonic()
        tx = _capped(lambda: explorer(key))
        _ws44_up_add(time.monotonic() - _t)
        if fresh:
            budget[0] -= 1
        if tx is _CAP:   # WS34 C1: the read overran the cap; leave the row to the stored copy / a later build
            return None
        return tx

    def read_node(key):
        """(performed, body): performed is False only when a NEW fetch was skipped for budget (so the caller can tell a
        budget skip from a real 404/None result)."""
        if node is None:
            return (False, None)
        fresh = not (npeek and npeek(key))
        if fresh and budget[0] <= 0:
            return (False, None)
        if fresh and _ws44_up_over():
            return (False, None)   # WS44 item 3: the shared build upstream budget elapsed; treat as a budget skip
        _t = time.monotonic()
        nb = _capped(lambda: node(key))
        _ws44_up_add(time.monotonic() - _t)
        if fresh:
            budget[0] -= 1
        if nb is _CAP:   # WS34 C1: overran the cap; treat as a budget skip so the row keeps its stored status
            return (False, None)
        return (True, nb)

    # WS47 item 6 (flag off: empty set, byte-identical): skip node-state rechecks AND explorer version-fallback fetches
    # for offers already DURABLE-confirmed v1 AND already final (filled/cancelled/expired/delisted/refunded). An open or
    # not-confirmed offer stays eligible (it may be v2). ONE batched durable read for the whole build, never per-row.
    _ws47_skip = frozenset()
    if _ws47():
        try:
            _dv = S.ws47_versions([r.get("offer_id") for r in rows])
            _ws47_final = ("filled", "cancelled", "expired", "delisted", "refunded")
            _ws47_skip = frozenset(r.get("offer_id") for r in rows
                                   if _dv.get(r.get("offer_id")) == 1 and r.get("status") in _ws47_final)
        except Exception:
            _ws47_skip = frozenset()

    def work(r):
        oid = r.get("offer_id")
        if oid in _ws47_skip:
            return None   # WS47 item 6: a final, durable confirmed-v1 offer needs no further version/settlement read
        sp = _settle_prio(r, bool(sev.get(oid)), now, r8, r10, detail)
        thin_v1 = r.get("version") != 2 and is_thin(bodies.get(oid))
        if sp is not None:
            return sp
        return 4 if thin_v1 else None   # version-fallback-only rows last; everything else is skipped

    todo = [i for i in range(len(rows)) if work(rows[i]) is not None]
    if _hardening():
        # WS34 item 8: within each settlement-priority level, order the EXPLORER_MAX candidates non-dust (>= 1000 POA)
        # first and then by newest activity, so dust and old delisted rows cannot spend the budget ahead of recent real
        # offers. The priority levels themselves (work(r)) are unchanged. Off by default: original stable list order.
        def _erec(r):
            return r.get("fill_ts") or r.get("cancel_ts") or r.get("created_ts") or r.get("last_open_seen") or 0
        def _ekey(j):
            r = rows[j]
            return (work(r), 0 if (r.get("poa") or 0) >= _V2_RESV_DUST_POA else 1, -(_erec(r)))
        order_idx = sorted(todo, key=_ekey)
    else:
        order_idx = sorted(todo, key=lambda j: work(rows[j]))
    for i in order_idx:
        r = rows[i]
        oid = r.get("offer_id")
        if r.get("version") != 2 and is_thin(bodies.get(oid)):   # item 1: version fallback via the offer's explorer tx
            tx = read_explorer(oid)
            if isinstance(tx, dict) and H.swap_v2_version(H.swap_v2_tx_body(tx))[0] == 2:
                r["version"], r["release_mode"] = 2, "attested"
        if node_settle is None or node is None:
            continue
        if _settle_prio(r, bool(sev.get(oid)), now, r8, r10, detail) is None:
            continue
        performed, nb = read_node(oid)
        if not performed:
            continue                      # over budget: leave for a later build (cache warms)
        if isinstance(nb, dict) and nb.get("_r12_node_stale"):
            # WS33 item 5: a past-TTL node copy the host kept as a stale-marked fallback (Round 12, a failed fresh read).
            # Never apply it as the current settlement (an old "open" could overwrite a fresh fill); only flag the row so
            # a DETAIL build shows node_state_stale true. A list build keeps the stored status unchanged.
            if detail:
                r["_r12_node_stale"] = True
        elif nb is not None:
            _settle_from_node(r, node_settle(nb), read_explorer, refunds, r8=r8)
            if r8 and node_fill_count is not None:
                r["_node_fill_n"] = node_fill_count(nb)   # WS27 item 3: read-time only; popped before output; gates the 1/1 takes derivation
        elif sev.get(oid):                # node 404 (pruned): confirm a stored pending event via the explorer
            _settle_from_stored_event(r, sev[oid], read_explorer, refunds)


def _apply_node_filled(rows, refunds):
    """WS25 (POASCAN_SWAP_V2) item 1: at read time, a row the node already says is filled reads filled. When
    node_state == 'filled' and status is open, held or delisted, set status 'filled' with an additive status_basis
    'node' (stored rows untouched). A stale node_state still counts: a node 'filled' is authoritative unless an escrow
    refund exists. Never overwrites cancelled, expired or refunded, a row with a cancel_txid, or a row with an escrow
    refund. fill_txid and fill_ts are left as stored (null until the fill is linked), never invented. Applied before
    node_fields so state_label, settle and the v2 passes see the corrected status. Pure over the rows and the
    escrow-refund map; no DB or upstream read."""
    ws46 = _ws46()
    for r in rows:
        if r.get("node_state") != "filled":
            continue
        _st = r.get("status")
        if _st not in ("open", "held", "delisted"):
            # WS46 item 6 (flag off: unchanged, byte-identical): an EXPIRED row the node says is filled becomes filled
            # ONLY when a valid fill txid is known (swaps.fill_txid, or durable node-fill evidence already projected onto
            # the row), and no cancel / escrow refund blocks it (item 5). Without a fill txid it stays expired.
            if ws46 and _st == "expired" and r.get("fill_txid") and not r.get("cancel_txid") and not refunds.get(r.get("offer_id")):
                r["status"] = "filled"
                r.setdefault("status_basis", "node")
            continue
        if r.get("cancel_txid") or refunds.get(r.get("offer_id")):
            continue
        r["status"] = "filled"
        r.setdefault("status_basis", "node")

def _apply_v2_outcome(rows, params, now=None):
    """WS9 (POASCAN_SWAP_V2) S11.1: correct the money-facing fields of a v2 attested offer that has a final swap-fill.
    Only reached from the flag-on block, so with the flag off /api/v1/swaps stays byte-identical. A v1 or non-filled row
    is untouched. A v2 row with a final fill reads one of three outcomes (host's shared swap_v2_fill_outcome):
      refunded_dead_fill: state_label 'Refunded', money_moved false, taker_credit (and _at, _txid) null, refund_at the
        close time from the escrow_refund join, additive outcome 'refunded_dead_fill'. Never 'Released'.
      released: state_label 'Released', additive outcome 'released'; money_moved and taker_credit stay as settled.
      None (settling): state_label 'Settling', no outcome field; money_moved and taker_credit left as read.
    Pure over the rows, the params map and now: the escrow_refund join is already on each row from enrich(), and no
    database or upstream read happens here. qualified_attestations (node published) is passed as the qualifying count
    when present; until the node publishes one, release rests on the deadline alone (UNVERIFIED: whether the node's
    qualified_attestations is the external-final qualifying count)."""
    fo = getattr(H, "swap_v2_fill_outcome", None)
    if fo is None: return
    now = time.time() if now is None else now
    for r in rows:
        if r.get("version") != 2: continue
        if r.get("status") != "filled" and r.get("node_state") != "filled": continue
        er = r.get("escrow_refund")
        node_filled = r.get("node_state") == "filled"
        qc = r.get("qualified_attestations")
        outcome = fo(bool(er), node_filled, now, r.get("expires_ts"), params or {}, qc if isinstance(qc, int) and not isinstance(qc, bool) else None)
        if outcome == "refunded_dead_fill":
            r["state_label"] = "Refunded"; r["money_moved"] = False
            r["taker_credit"] = None; r["taker_credit_at"] = None; r["taker_credit_txid"] = None
            basis = r.get("fee_bp_basis")
            if basis:   # WS28 item B / WS29 item 3: a fee is not real on a refunded dead fill; always drop the basis label
                r.pop("fee_bp_basis", None)
                if basis in ("params", "default"):   # a round9 fallback fee_poa is not real either; an own-fee "offer" fee_poa is left as computed (taker_credit/fee_poa unchanged)
                    r.pop("fee_poa", None)
            at = er.get("close_ts") if isinstance(er, dict) else None
            if at: r["refund_at"] = at
            r["outcome"] = "refunded_dead_fill"
        elif outcome == "released":
            r["state_label"] = "Released"; r["outcome"] = "released"
        else:
            r["state_label"] = "Settling"   # outcome left out (null): not yet refunded or released

def _v2_has_fill(r):
    """S11.2 nice-to-have 1: true only when the row carries real evidence of a v2 swap-fill: a fill txid or ts, a
    non-empty node fill-attestation set, a node 'filled' state, or a filled timeline event. A held offer on its own is
    not proof of a fill, so this keeps the attestation pass from overwriting a node-published payment_landed false on
    held alone. A fill_attestations of 0 or an empty list is an empty set, not evidence of a fill, so it does not
    count: only a positive count or a non-empty list does. A positive integer counts, and so does an integral float
    (JSON often decodes a whole-number count as 3.0): a float that is_integer() and above 0 reads as that count. A
    non-integral float (2.5) is not a recognised count. A string (even "0" or "3"), a bool, or any other non
    int/float/list value is not a recognised count and is never read as a fill (a bare truthy test would have let "0"
    through)."""
    if r.get("fill_txid") or r.get("fill_ts") or r.get("fill_basis"): return True
    fa = r.get("fill_attestations")
    if isinstance(fa, (list, tuple, set)) and fa: return True
    if isinstance(fa, int) and not isinstance(fa, bool) and fa > 0: return True
    if isinstance(fa, float) and fa.is_integer() and fa > 0: return True
    if r.get("node_state") == "filled": return True
    tl = r.get("timeline")
    return bool(tl and any(isinstance(e, dict) and e.get("event") == "filled" for e in tl))

def _apply_v2_attestation(rows, params):
    """WS9 (POASCAN_SWAP_V2) S11.2: correct a v2 offer row's attestation-progress and payment-landing display. Only
    reached from the flag-on block, so with the flag off /api/v1/swaps is byte-identical and no field is added or
    removed. A v1 row and an untagged row are left untouched. For a v2 row:
      * payment_attestations is NOT the qualified external-final count (go.md: it counts every attester whatever the
        check), so it is dropped from the row: it must never read as progress toward k.
      * an additive attestation_progress pair {qualified, required} is added only when the node published a qualified
        count (the row carries qualified_attestations, feature-detected; the live field name is UNVERIFIED). When no
        qualified count is known no pair is added, never a false "0 of k".
      * a v2 fill only exists after the payment is final, so a held v2 row that carries fill evidence never shows
        "Payment not landed": the PENDING_WARNING warning is cleared and payment_landed reads true. The clear is gated
        on _v2_has_fill(r) (a fill txid/ts, node fill attestations, a node 'filled' state or a filled timeline event):
        held on its own is not proof of a fill, so a node-published payment_landed false on a held row with no fill
        evidence is left as the node sent it, never overwritten.
    Pure over the rows and params map (the qualified count is already on each row from node_fields); no database or
    upstream read happens here, so it is testable with synthetic rows."""
    ap = getattr(H, "swap_v2_attest_pair", None)
    for r in rows:
        if r.get("version") != 2: continue
        if r.get("warning") == PENDING_WARNING and _v2_has_fill(r):
            r["warning"] = None            # a v2 fill exists on this row, so the payment is final
            r["payment_landed"] = True
        r.pop("payment_attestations", None)   # not the qualified v2 count; never shown as progress toward k
        pair = ap(r.get("qualified_attestations"), params or {}) if ap else None
        if pair is not None:
            r["attestation_progress"] = pair   # {qualified, required}: only when the node published a qualified count

STATE_LABEL = {"held": "Pending", "open": "Open", "expired": "Expired", "cancelled": "Cancelled", "delisted": "Delisted", "refunded": "Refunded"}
PENDING_WARNING = "Payment not landed"
NODE_STALE_S = 1800
PHASE_LABEL = {"awaiting-landing": "Awaiting landing", "landed-awaiting-quorum": "Awaiting quorum"}

def node_fields(r, now=None):
    """1.26.448, from the node's per-offer read (GET /api/swaps/<id>), cache-first:
    node_state (held, filled, ... or null when never read), node_state_at (last good read), node_state_stale (no good read
    in NODE_STALE_S, or the last attempt failed after it), state_label (Pending for held, Released for node filled,
    Filled for a ledger fill the node has not confirmed), warning ('Payment not landed', held only).
    payment_landed, payment_attestations and fill_attestations appear only when the node publishes them;
    they are never inferred. A missing payment_landed is omitted, never sent as false. payment_landed stays a
    bool. When the node sends a timestamp (ISO or epoch), payment_landed is true and payment_landed_at is that
    time as ISO UTC. The older phase (awaiting-landing or landed-awaiting-quorum only) and
    qualified_attestations names are included when a body still carries them. The Payment not landed
    warning is held only, and is left off when payment_landed is true."""
    now = now or time.time(); ns = r.get("node_state"); st = r.get("status")
    good = r.get("node_state_ts"); chk = r.get("node_checked")
    stale = bool(ns) and (not good or now - good > NODE_STALE_S or bool(chk and r.get("node_err") and chk > good))
    if st == "held": label = "Pending"
    elif st == "filled": label = "Released" if ns == "filled" else "Filled"
    else: label = STATE_LABEL.get(st, (st or "").capitalize() or None)
    raw_landed, raw_at = r.get("payment_landed"), r.get("payment_landed_at")
    if raw_landed is None and raw_at is None:
        landed = None
    elif raw_landed is None:
        landed = True
    else:
        landed = bool(raw_landed)
    warn = None
    if st == "held" and landed is not True:
        warn = PENDING_WARNING
    out = dict(node_state=ns or None, node_state_at=_iso(good) if good else None, node_state_stale=stale, state_label=label,
               warning=warn)
    if landed is not None: out["payment_landed"] = landed
    if raw_at is not None:
        try:
            at = int(raw_at)
        except (TypeError, ValueError):
            at = None
        if at:
            iso = _iso(at)
            if iso:
                out["payment_landed_at"] = iso
    if r.get("node_atts") is not None: out["payment_attestations"] = int(r["node_atts"])
    fatts = IX._fill_load(r.get("node_fill_atts"))
    if fatts is not None: out["fill_attestations"] = fatts
    ph = r.get("node_phase")
    if ph in PHASE_LABEL: out["phase"] = ph
    if r.get("qualified_atts") is not None: out["qualified_attestations"] = int(r["qualified_atts"])
    return out

def _expiry_fields(r, now=None):
    """1.26.201, additive and only where they apply: expired_at (ISO UTC) when the offer reached expires_ts with no
    earlier final fill or cancel; cancelled_at on a cancelled offer (its final swap-cancel tx time); cancelled_after_expiry
    on a cancelled offer, true when that cancel landed after expires_ts (the maker reclaimed an offer that had already
    expired: status reads cancelled, the expiry is in expired_at)."""
    now = now or time.time(); exp = r.get("expires_ts"); st = r.get("status")
    end = r.get("cancel_ts") if st == "cancelled" else r.get("fill_ts") if st == "filled" else None
    if exp and exp <= now and st != "delisted" and (end is None or end > exp): r["expired_at"] = _iso(exp)
    if st == "cancelled" and r.get("cancel_ts"):
        r["cancelled_at"] = _iso(r["cancel_ts"])
        if exp: r["cancelled_after_expiry"] = r["cancel_ts"] > exp

def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts))) if ts else None

def _params_fee_bp(params):
    """swap_fee_bp from the cached /api/params mirror as a finite number, or None (a bool is not a number; Infinity/NaN
    read as absent). WS28 item B: the taker_credit fallback fee in basis points when a filled row has no own fee_bp."""
    v = params.get("swap_fee_bp") if isinstance(params, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 or v > 10000:
        return None   # WS28 nice-to-have: a negative or > 10000 bp blob is corrupt; fall back to the default 100
    return v

def settle(r, signed, submitted=False, fee_bp_fallback=None, fee_bp_basis=None, r10=False):
    """Settlement fields from the archived public txs only (no extra reads). taker_credit: on a filled offer (its
    swap-fill is final), poa minus fee_poa, at the fill tx time. refund_txid: on a cancelled offer, the final swap-cancel
    that returned the escrow. An expired offer keeps refund_txid null until the maker cancels; null is not proof the
    escrow stayed locked. A refunded offer (open at a segment boundary) has refund_at, refund_basis, money_moved false. receipt_state: 'signed' once a finalized swap-fill tx carries the seller's receipt signature;
    receipts before a fill are not public, so null is not proof none exists. money_moved: true on a filled offer (final
    swap-fill); null (unknown) when a swap-fill tx was submitted (not dropped) but the offer is not filled by it, since
    POAScan can't see external-chain payments; false only when no swap-fill tx exists."""
    out = dict(taker_credit=None, taker_credit_at=None, taker_credit_txid=None, refund_txid=None, refund_at=None, receipt_state="signed" if signed else None)
    if r.get("status") == "filled" and r.get("fill_txid"):
        if r.get("poa") and r.get("fee_bp") is not None:
            out["taker_credit"] = round(r["poa"] - round(r["poa"] * r["fee_bp"] / 10000, 6), 6)
            if r10:   # WS29 item 3: the credit used the row's OWN fee_bp; label it (held is excluded, status is filled). taker_credit and fee_poa are unchanged.
                out["fee_bp_basis"] = "offer"
        elif fee_bp_fallback is not None and r.get("poa") and r.get("fee_bp") is None:
            # WS28 item B: no own fee_bp; credit from the params/default fee in basis points, same formula as above and
            # the same fee_poa as line 66, plus an additive fee_bp_basis so readers know it was not the row's own value.
            # Never overwrites an own-fee_bp credit (the branch above). No fee_bp is written to the row or the DB.
            out["taker_credit"] = round(r["poa"] - round(r["poa"] * fee_bp_fallback / 10000, 6), 6)
            out["fee_poa"] = round(r["poa"] * fee_bp_fallback / 10000, 6)
            out["fee_bp_basis"] = fee_bp_basis
        out["taker_credit_at"] = _iso(r.get("fill_ts")); out["taker_credit_txid"] = r["fill_txid"]
    # 1.26.448: true only when the node says filled (released). A final ledger fill or a signed receipt alone is not
    # proof: a held fill waits on the external payment with the maker's escrow locked. Unknown (null) until the node answers.
    if r.get("node_state") == "filled": out["money_moved"] = True
    elif r.get("status") in ("filled", "held") or submitted: out["money_moved"] = None
    else: out["money_moved"] = False
    if r.get("status") == "cancelled" and r.get("cancel_txid"):
        out["refund_txid"] = r["cancel_txid"]; out["refund_at"] = _iso(r.get("cancel_ts"))
    if r.get("status") == "refunded" and r.get("refund_basis"):
        out["refund_at"] = r["refund_basis"]["at"]; out["money_moved"] = False   # refund_txid stays null: no per-offer refund tx is public
    return out

def _ws49_fallback_settlement(rows, now=None):
    """WS49 (only effective with the flag on, gated under v2): give the stored-copy fallbacks the SAME settlement fields
    enrich() computes, from LOCAL data ONLY (no minepoa / upstream read, no DB write). The stored-row detail, the WS41
    boot + store snapshots, the WS43 store fallback, the cold swaps_nonblocking() and the WS44 page store fallback all
    skipped settle(), so a filled offer answered with no taker_credit. This reuses settle() for the per-row credit, joins
    the batched escrow refunds, then applies _apply_v2_outcome and S.ws46_suppress so a current refund, cancel or dead
    fill ALWAYS wins over any credit (even one a prior enriched copy carried). Batches the local reads (receipts,
    submitted fills, refunds); never per-row. COPIES rows and is IDEMPOTENT (an already-enriched row recomputes to the
    same values, so _r17_serve_label may hand it rows it already settled). Off-flag: rows returned unchanged
    (byte-identical). Never raises past its guards."""
    if not _ws49() or not rows:
        return rows
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    dicts = [r for r in out if isinstance(r, dict)]
    if not dicts:
        return out
    now = time.time() if now is None else now
    # batched LOCAL reads (never per-row); no upstream read, no DB write
    try: rs = S.receipt_signed()
    except Exception: rs = frozenset()
    try: fs = S.fill_submitted()
    except Exception: fs = frozenset()
    refund_ok = True
    rfn = getattr(H, "escrow_refunds_result", None)   # the WS46 door: (ok, mapping) tells a FAILED read from an empty one
    if rfn is not None:
        try: refund_ok, refunds = rfn()
        except Exception: refund_ok, refunds = False, {}
    else:
        try: refunds = H.escrow_refunds() if hasattr(H, "escrow_refunds") else {}
        except Exception: refunds = {}; refund_ok = False
    if not isinstance(refunds, dict):
        refunds = {}
    # Round 9 taker_credit fallback fee: the SAME cached params / default fee enrich() uses, read once for the batch
    r9on = getattr(H, "swap_v2_round9_on", None)
    r9 = bool(r9on and r9on())
    r9_fee_bp = r9_fee_basis = None
    if r9:
        r9_fee_bp = _params_fee_bp(_safe_params())
        r9_fee_basis = "params" if r9_fee_bp is not None else "default"
        if r9_fee_bp is None: r9_fee_bp = 100
    r10 = _r10()
    for r in dicts:
        oid = r.get("offer_id")
        # recompute the settlement fields from LOCAL stored data (idempotent). settle() only credits a status=='filled'
        # row WITH a fill txid, so refunded / cancelled / held / no-txid rows get no credit; a different current fill_txid
        # naturally recomputes against it, so a stale cached credit for another txid can never survive.
        r.update(settle(r, oid in rs, oid in fs, fee_bp_fallback=r9_fee_bp, fee_bp_basis=r9_fee_basis, r10=r10))
        er = refunds.get(oid)
        if er and r.get("escrow_refund") is None:
            r["escrow_refund"] = er
    # v2 outcomes authoritative: the refunded_dead_fill / released / settling label and the credit CLEARED on a dead fill,
    # exactly as enrich() runs it AFTER settle()
    on = getattr(H, "swap_v2_on", None)
    if on and on():
        try: _apply_v2_outcome(dicts, _safe_params(), now)
        except Exception: pass
    # WS46: a recovered fill reverted by a published refund / cancel leaves ?status=filled (status, not only the label)
    if _ws46():
        try: sup = S.ws46_suppress(out, now)
        except Exception: sup = out
        if sup is not out:
            out = sup
            dicts = [r for r in out if isinstance(r, dict)]
    # a non-filled row (refunded / cancelled / held / WS46-reverted) NEVER carries a credit, even one a prior copy had
    for r in dicts:
        if r.get("status") != "filled" and (r.get("taker_credit") is not None or r.get("taker_credit_at") is not None
                                            or r.get("taker_credit_txid") is not None):
            r["taker_credit"] = None; r["taker_credit_at"] = None; r["taker_credit_txid"] = None
            r.pop("fee_bp_basis", None)
    # a FAILED local refund read must NEVER invent or restore a credit: leave it null and mark the row stale
    if not refund_ok:
        for r in dicts:
            if r.get("taker_credit") is not None or r.get("taker_credit_at") is not None or r.get("taker_credit_txid") is not None:
                r["taker_credit"] = None; r["taker_credit_at"] = None; r["taker_credit_txid"] = None
                r.pop("fee_bp_basis", None)
            r["node_state_stale"] = True
    return out

def _ws49_mark_stale(rows, now=None):
    """WS49 fix 4 (only effective with the flag on): the additive stale markers on a STORED-COPY fallback's rows, so a
    copy served without a fresh node read says so. Each row (and the single detail offer) gets node_state_stale:true and
    stale:true; node_state_at is the ISO UTC of the last good node read (node_state_ts, or an already-set node_state_at on
    an enriched previous-snapshot copy) or null; as_of is the ISO UTC of the data served (the row's stored `updated`, else
    node_state_ts, else fill_ts, else null) and is NEVER the current request time. COPIES rows; mutates and returns the
    list. Off-flag: rows returned unchanged (byte-identical)."""
    if not _ws49() or not rows:
        return rows
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    for r in out:
        if not isinstance(r, dict):
            continue
        r["node_state_stale"] = True
        r["stale"] = True
        if not r.get("node_state_at"):
            nts = r.get("node_state_ts")
            r["node_state_at"] = _iso(nts) if nts else None
        ak = r.get("updated") or r.get("node_state_ts") or r.get("fill_ts")
        r["as_of"] = _iso(ak) if ak else None
    return out

class MissingOffer(Exception):
    """A well-formed 64-hex offer id that is not in the archive yet (or ever)."""
    def __init__(self, offer_id):
        self.offer_id = offer_id
        super().__init__("offer not found")

def _apply_fill_proof(offer, body):
    """WS9 (POASCAN_SWAP_V2) per-offer detail only: on a v2 attested offer, add proof {chain, ref, raw} and payer from
    a pre-fetched swap-fill body. payer is the taker's verified chains-map address on the proof chain
    (offer['taker_chains']), left out when that map has no entry for the chain (never guessed elsewhere). Skipped for a
    v1 offer or a body with no proof dict, so a v1 detail stays byte-identical. A blank proof field is omitted, never
    sent as null. Pure over the offer dict and the body (no database, no upstream read): testable with a synthetic
    offer and body. Not called on the list rows, so /api/v1/swaps carries no proof or payer."""
    if offer.get("version") != 2: return   # version is set by _apply_versions in enrich only when the flag is on
    proof = H.swap_v2_parse_fill(body, offer.get("taker_chains"))
    if not proof: return
    p = {k: proof[k] for k in ("chain", "ref", "raw") if proof.get(k) is not None}
    if p: offer["proof"] = p
    if proof.get("payer"): offer["payer"] = proof["payer"]

def _apply_release(offer, params, qualifying_count=None):
    """WS9 (POASCAN_SWAP_V2) per-offer detail only: on a v2 attested offer, add a read-only release block
    {external_final_k, deadlines, release_eligible?} from the offer's expires_ts and /api/params via the host's shared
    helper. release_eligible is included only when a qualifying external-final attester count is known (an attest-batch
    ingest sets it); until then it is left out, never guessed. Skipped for a v1 or untagged offer, so a v1 detail stays
    byte-identical. Pure over the offer dict and the params map (no database, no upstream read)."""
    if offer.get("version") != 2: return   # version is set by _apply_versions in enrich only when the flag is on
    view = H.swap_v2_release_view(offer.get("expires_ts"), params or {}, qualifying_count)
    if view: offer["release"] = view

def _safe_params():
    """WS9 per-offer detail: /api/params for the v2 release block, degrading to {} when the host has no params hook or
    the read raises, so a params outage never errors a detail that the flag turned on (the release block falls back to
    its defaults). Off by default this is never called."""
    pr = getattr(H, "params", None)
    if not pr: return {}
    try:
        return pr() or {}
    except Exception:
        return {}

# WS27 item 4 (POASCAN_SWAP_V2_ROUND8_FIXES): a brand-new offer that filled fast can leave the book before the 60 s
# book read and before ingest_events archives its swap-offer tx, so it is NEVER stored and the list can never show it,
# even though the detail ingests and settles it. Rather than write a swap row on the read path, keep the most recent
# ingested+enriched detail rows in a bounded in-memory map and merge them into the /api/swaps list (deduped by
# offer_id), so the list matches the detail. Read-only, no DB write. (Said in the PR: the in-memory merge was chosen
# over a read-path insert.) Round 8 fix: a remembered offer is kept until the stored list carries it (it is archived),
# not dropped on a 300 s TTL, so it does not fall out of /api/swaps while Fast index is down (5251475a dropped >30 min
# after it filled); the map is still bounded by _INGESTED_MAX (LRU), and it is folded into _version() so a cached list
# copy cannot omit a just-remembered offer for up to CACHE_TTL.
_INGESTED = _OrderedDict()
_INGESTED_LOCK = threading.Lock()
_INGESTED_MAX = 128

def _ingested_remember(offer):
    """Remember one ingested+enriched offer dict (for the list merge), bounded and LRU. Never raises."""
    oid = offer.get("offer_id") if isinstance(offer, dict) else None
    if not oid:
        return
    with _INGESTED_LOCK:
        if oid in _INGESTED:
            del _INGESTED[oid]
        _INGESTED[oid] = (time.time(), dict(offer))
        while len(_INGESTED) > _INGESTED_MAX:
            _INGESTED.popitem(last=False)

def _ingested_sig():
    """A stable signature of the remembered offer ids, folded into _version() (WS27 item 6) so the list cache version
    moves when the remembered set changes. Empty tuple when nothing is remembered (the flag-off and quiescent case)."""
    with _INGESTED_LOCK:
        return tuple(sorted(_INGESTED))

def _coalesce_ts(r):
    """The COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) key swaps_all() orders by, as a finite number, or
    None when the first non-None value is absent or non-numeric (a bool is not a number; Infinity/NaN read as absent).
    Matches SQL COALESCE: stops at the first non-None field. Pure, never raises."""
    if not isinstance(r, dict):
        return None
    for k in ("fill_ts", "cancel_ts", "created_ts", "last_open_seen"):
        v = r.get(k)
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return None   # non-numeric coalesced key: sorts last
            return v
    return None

def _merge_sort_key(r):
    """Ascending sort key that reproduces COALESCE(...) DESC with a missing/non-numeric key last, under Python's stable
    sort: a present value sorts before any missing one, and -value orders higher values first. Ties keep input order
    (stored before ingested, then remembered order), so the merged list matches swaps_all()."""
    v = _coalesce_ts(r)
    if v is None:
        return (1, 0.0)
    return (0, -v)

def _merge_ingested(data, now=None):
    """Append the remembered ingested offers the stored list does not already carry (WS27 item 4), so a fast-filled,
    not-yet-archived offer appears in /api/swaps. An offer is dropped once the stored list carries it (archived now);
    otherwise it is kept (no TTL expiry, bounded only by _INGESTED_MAX) so it does not fall out while Fast index is
    down. Read-only.

    WS28 item A (POASCAN_SWAP_V2_ROUND9_FIXES): when the flag is on, sort the merged list by the same key swaps_all()
    uses, COALESCE(fill_ts, cancel_ts, created_ts, last_open_seen) DESC, with a stable sort so stored rows keep their
    relative order and ties stay stored-before-ingested (then remembered order). A missing/non-numeric key sorts last
    and never raises (a malformed remembered row is skipped by _coalesce_ts, not dropped). Done here, inside _build,
    before the response cache stores the list, so swap_filter/swap_page/ETag/CSV all page over one order. When nothing
    merged, data is returned unchanged (flag on or off). Flag off: byte-identical (data + extra, appended)."""
    have = {r.get("offer_id") for r in data if isinstance(r, dict)}
    extra = []
    with _INGESTED_LOCK:
        for oid in list(_INGESTED):
            if oid in have:
                del _INGESTED[oid]; continue   # archived now: the stored list carries it, forget the copy
            _, offer = _INGESTED[oid]
            if not isinstance(offer, dict):
                continue   # WS28: a non-dict remembered entry is skipped, never dict()/sorted() into a raise
            extra.append(dict(offer))
    if not extra:
        return data
    merged = data + extra
    r9 = getattr(H, "swap_v2_round9_on", None)
    if r9 and r9():
        try:
            merged = sorted(merged, key=_merge_sort_key)   # stable: ties keep stored-before-ingested, then remembered order
        except Exception:
            merged = data + extra   # never raise on a malformed row; fall back to the appended order
    return merged


# WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 2: one coherent snapshot. The per-offer detail build (offer_json) is the
# freshest read of an offer (it reads the node directly). The stored /api/swaps list can lag it (the book read is 60 s
# and a rebuild re-enriches every row), so list and detail could disagree (a detail filled while the list still read
# open, or a version flipping 1 then 2). Round 10 keeps a bounded in-memory map of the newest detail result per offer and
# overlays it onto the list rows the stored book is behind on, and a bounded set of offers known v2 so a thin or
# budget-exhausted build never downgrades one to v1. Read only, no DB write, no extra upstream read. Folded into
# _version() so a cached list cannot omit a just-seen detail. Off by default: none of this is reached and the list,
# detail and /swaps HTML are byte-identical to 5950071d.
_OVERLAY = _OrderedDict()
_OVERLAY_LOCK = threading.Lock()
_OVERLAY_MAX = 256
_OVERLAY_KEYS = ("status", "version", "release_mode", "taker", "fill_txid", "fill_ts", "taker_credit",
                 "fee_poa", "fee_bp_basis", "node_state", "status_basis", "state_label", "money_moved", "outcome")
_V2_SEEN = _OrderedDict()
_V2_SEEN_LOCK = threading.Lock()
_V2_SEEN_MAX = 4096
_STATUS_RANK = {"open": 0, "delisted": 0, "held": 1, "expired": 1, "filled": 2, "cancelled": 2, "refunded": 2}

def _rank(st):
    """How far along an offer's lifecycle a status is, so the overlay never moves a row backward. Open/delisted 0,
    held/expired 1, a settled status (filled, cancelled, refunded) 2. An unknown status reads 0 (never ahead)."""
    return _STATUS_RANK.get(st, 0)

def _r10():
    """WS29 item 2: Round 10 on (host hook, gated under POASCAN_SWAP_V2). A host without the hook, or the flag off,
    reads False, so the overlay, the v2-seen memory and the snapshot folding are skipped and the list is byte-identical."""
    fn = getattr(H, "swap_v2_round10_on", None)
    return bool(fn and fn())

def _r11():
    """WS31: Round 11 on (host hook, gated under POASCAN_SWAP_V2). A host without the hook, or the flag off, reads False,
    so the cache version keeps folding swap_flag_version and _overlay_sig stays the Round 10 shape (byte-identical)."""
    fn = getattr(H, "swap_v2_round11_on", None)
    return bool(fn and fn())

def _v2_seen_add(oid):
    with _V2_SEEN_LOCK:
        if oid in _V2_SEEN:
            del _V2_SEEN[oid]
        _V2_SEEN[oid] = True
        while len(_V2_SEEN) > _V2_SEEN_MAX:
            _V2_SEEN.popitem(last=False)

def _v2_seen_has(oid):
    with _V2_SEEN_LOCK:
        return oid in _V2_SEEN

def _apply_v2_seen(rows):
    """WS29 item 2: remember every offer this build knows is v2 (stored body, fill body, explorer fallback or a detail),
    bounded LRU, and set version 2 on any row a later thin or budget-exhausted build left at v1, so a known v2 offer is
    never emitted as version 1 again. Pure over the rows and the bounded map; the LRU never raises."""
    for r in rows:
        oid = r.get("offer_id")
        if not oid:
            continue
        if r.get("version") == 2:
            _v2_seen_add(oid)
        elif _v2_seen_has(oid):
            r["version"] = 2
            r["release_mode"] = "attested"

def _overlay_remember(offer):
    """WS29 item 2: remember the newest per-offer DETAIL result (money and version fields) so the /api/swaps list can
    overlay a row the stored book is behind on. Bounded LRU. Returns True when this moved the offer forward (a new
    offer, a higher-rank status, or a v2 upgrade) so the caller can refresh the /swaps snapshot. Never raises."""
    if not isinstance(offer, dict):
        return False
    oid = offer.get("offer_id")
    if not oid:
        return False
    snap = {k: offer.get(k) for k in _OVERLAY_KEYS if offer.get(k) is not None}
    snap["_rank"] = _rank(offer.get("status"))
    with _OVERLAY_LOCK:
        prev = _OVERLAY.get(oid)
        # WS35 item 1 monotonic (flag off: unchanged): merge forward only. A later lower-rank detail (for example a
        # read-time 'held' after a 'filled') must not erase a remembered higher-rank snapshot and drop the offer from
        # status=filled; keep the higher-rank snapshot. A linked cancel / refund is rank 2 and still overwrites.
        keep_prev = bool(_r15_api() and prev is not None and prev[1].get("_rank", 0) > snap["_rank"])
        store = prev[1] if keep_prev else snap
        if oid in _OVERLAY:
            del _OVERLAY[oid]
        _OVERLAY[oid] = (time.time(), store)
        while len(_OVERLAY) > _OVERLAY_MAX:
            _OVERLAY.popitem(last=False)
    if prev is None:
        return True
    if keep_prev:
        return False
    p = prev[1]
    if _r11():
        # WS31 item 2c: report a change (so the caller drops the /swaps pins) when ANY remembered field changed, not only
        # a higher-rank status or a v2 upgrade, so a same-status detail update (state_label, taker_credit, node_state,
        # fill_txid, outcome, ...) refreshes the list and the warmed /swaps page within the warm cadence (target 15 s).
        return any(snap.get(k) != p.get(k) for k in _OVERLAY_KEYS)
    return snap["_rank"] > p.get("_rank", 0) or (snap.get("version") == 2 and p.get("version") != 2)

def _overlay_sig():
    """A stable signature of the overlay, folded into _version() so a cached list rebuilds when a detail changes.
    Round 10: (offer id, status, version) per entry, so the list follows a rank/version move. Round 11 (item 2c): every
    _OVERLAY_KEYS value per entry (which includes outcome), so a detail that changes state_label, taker_credit,
    node_state, fill_txid or outcome WITHOUT changing status or version still invalidates the cached list, and the list
    and /swaps follow a detail change within CACHE_TTL. Empty tuple when nothing is remembered."""
    with _OVERLAY_LOCK:
        items = list(_OVERLAY.items())
    if _r11():
        return tuple((k, tuple(v[1].get(x) for x in _OVERLAY_KEYS)) for k, v in items)
    return tuple((k, v[1].get("status"), v[1].get("version")) for k, v in items)

def _is_refunded(d):
    """WS29 item 2 (round3): a refunded offer or a refunded dead fill. A refunded dead fill keeps status "filled" with
    outcome "refunded_dead_fill" (its escrow went back, no taker was credited), so it must never receive a credit, a
    fee_bp_basis, a fill_txid or a taker from the overlay. Pure, read-only."""
    return isinstance(d, dict) and (d.get("status") == "refunded" or d.get("outcome") == "refunded_dead_fill")

def _overlay_fee_basis(r):
    """WS29 item 2 (round2 fix): re-derive fee_bp_basis for a row the overlay left or made filled when the overlay did
    not carry one. settle() ran on the row BEFORE the overlay promoted it (an open row has no taker_credit and no
    fee_bp_basis), so a promote open->filled would otherwise lose the "offer" label the detail has. Mirror settle(): a
    filled row with a fill_txid, an own fee_bp and a real credit reads "offer"; a refunded dead fill keeps none; the
    params/default fallback label is carried from the detail (it cannot be recomputed here without the fee), never
    invented. Idempotent: a row that already carries a basis is left alone. Pure."""
    if r.get("fee_bp_basis") or r.get("status") != "filled" or not r.get("fill_txid"):
        return
    if r.get("outcome") == "refunded_dead_fill":
        return
    if r.get("fee_bp") is not None and r.get("taker_credit") is not None:
        r["fee_bp_basis"] = "offer"

def _apply_overlay(rows):
    """WS29 item 2: overlay the remembered detail result onto each list row the stored book is behind on, so the list
    matches the single-row detail. A v2-known row is upgraded to version 2 (never back to 1). Then by lifecycle rank:
      * detail rank > list rank: full promote, the detail's status and money/display fields win (open/delisted -> filled,
        etc.), so the list catches up to a fill/cancel the book has not stored yet.
      * detail rank == list rank: fill FORWARD only the fields the list row is missing or null (taker_credit, fee_poa,
        fill_txid, fill_ts, fee_bp_basis, node_state, ...), and ONLY when the exact status string matches AND neither
        side is a refunded dead fill, so a filled list row with taker_credit null picks up the detail's credit without
        any field moving backward and a Refunded or Cancelled row never receives a credit/fill from a same-rank detail
        (filled, cancelled and refunded all share rank 2). An existing non-null value is never overwritten.
      * detail rank < list rank: the list row wins (never moved backward).
    After the merge, fee_bp_basis is re-derived for a promoted/filled own-fee row the overlay did not carry one for, so a
    promote never loses the "offer" label settle() would have set had the row been filled when settle() ran. Read only
    over the rows and the bounded map."""
    if not rows:
        return rows
    with _OVERLAY_LOCK:
        snaps = {k: v[1] for k, v in _OVERLAY.items()}
    for r in rows:
        oid = r.get("offer_id")
        snap = snaps.get(oid) if oid else None
        if not snap:
            continue
        if snap.get("version") == 2 and r.get("version") != 2:
            r["version"] = 2
            r["release_mode"] = snap.get("release_mode") or "attested"
        dr, lr = snap.get("_rank", 0), _rank(r.get("status"))
        if dr > lr:
            for k in _OVERLAY_KEYS:   # full promote: the detail is further along, its fields win
                if k == "release_mode":
                    continue
                if snap.get(k) is not None:
                    r[k] = snap[k]
        elif dr == lr and snap.get("status") == r.get("status") and not _is_refunded(r) and not _is_refunded(snap):
            for k in _OVERLAY_KEYS:   # same exact status, neither refunded: fill forward only what the list row is missing/null (never backward)
                if k in ("status", "release_mode"):
                    continue
                if snap.get(k) is not None and r.get(k) is None:
                    r[k] = snap[k]
        _overlay_fee_basis(r)
    return rows

def apply_list_overlay(rows, settle=False):
    """WS33 item 3: apply the in-memory detail overlay to stored /api/swaps rows so a last-good list served under load
    does not show an offer as open that a detail has already seen filled or cancelled. Reuses _apply_overlay (the same
    rank-aware merge the fresh list build uses), so it never moves a row backward.

    With settle=True (the status filter paths), ALSO consult the CURRENT stored-row status in one local batch read and
    promote a row the INDEXER has since marked filled/cancelled/refunded (a stored move the detail overlay never saw),
    so a frozen last-good copy cannot list an indexer-filled offer as open. Rank-aware, never moves a row backward. The
    stored read is local only (store.statuses), no upstream read; it never raises."""
    rows = _apply_overlay(rows)
    if settle and rows:
        try:
            ids = [r.get("offer_id") for r in rows if isinstance(r, dict) and r.get("offer_id")]
            cur = S.statuses(ids)
            for r in rows:
                st = cur.get(r.get("offer_id"))
                if st in ("filled", "cancelled", "refunded") and _rank(st) > _rank(r.get("status")):
                    r["status"] = st   # the open filter then drops it
        except Exception:
            pass
    rows = S.project_rows(rows)   # WS36 Addendum 1 (Item 2 Part 2): fill forward durable node-fill evidence (flag off: returns rows unchanged)
    return rows

def overlay_signature():
    """WS33 item 3: a cheap in-memory signature of the detail overlay (no DB, no upstream read), so the server can tell
    whether a detail moved an offer forward since a list last-good copy was stored. Empty tuple when nothing is
    remembered."""
    return _overlay_sig()

def _ingest_offer(oid):
    """WS25 (POASCAN_SWAP_V2) item 3: a read-only offer row synthesized from the minepoa explorer tx for an offer id
    POAScan has not archived yet (a new offer 404s for minutes before the indexer stores it). Bounded and cached: the
    one explorer read is the host's cached, LRU-bounded, rate-limited read, so a fast fill is not lost to repeated
    404s and the public cannot fan out a fetch with an arbitrary id. Returns a swaps-row dict or None (flag off, no host
    hook, unreadable, or not a swap-offer). No DB write; the synthesized row flows through enrich like a stored one."""
    on = getattr(H, "swap_v2_on", None)
    if not (on and on()):
        return None
    get = getattr(H, "swap_explorer_tx", None)
    row_from_tx = getattr(H, "swap_v2_offer_row_from_tx", None)
    if get is None or row_from_tx is None:
        return None
    tx = get(oid)
    if not isinstance(tx, dict):
        return None
    row = row_from_tx(tx)
    if row is not None:
        row["_ingested"] = True   # internal marker: force the one node settlement read in _apply_explorer (popped before output)
    return row


def _r8_or_r9():
    """WS28 item A: Round 8 OR Round 9 on. The ingested-remember (offer_json), the version fold (_version) and the
    merged list (_build) must run under Round 9 alone, independent of Round 8, so these call sites gate on either flag.
    A host without the hooks, or both flags off, reads False, so the response stays byte-identical to d6cb5286."""
    r8 = getattr(H, "swap_v2_round8_on", None)
    r9 = getattr(H, "swap_v2_round9_on", None)
    return bool((r8 and r8()) or (r9 and r9()))


def _derive_version_local(oid):
    """WS35 Addendum 1 A: derive a thin copy's version (1 or 2) from local data only, the same order _apply_versions
    uses: the archived swap-offer body, then the swap-fill body fallback, then the v2-seen memory. Returns (version,
    confirmed). A real v1 body is never guessed up to v2. No upstream read, no DB write. When there is no local signal at
    all the version the normal build would send (1) is returned with confirmed False."""
    if not oid:
        return 1, False
    body = S.offer_bodies([oid]).get(oid)
    version, _ = H.swap_v2_version(body)
    fb = getattr(H, "swap_v2_detect_fallback", None)
    if version != 2 and fb:
        version, _ = fb(body, S.fill_bodies([oid]).get(oid))
    if version == 2:
        return 2, True
    if _v2_seen_has(oid):
        return 2, True
    return (version if version in (1, 2) else 1), body is not None


def apply_detail_version(body):
    """WS35 Addendum 1 A (the caller gates on the WS35 flag): return a SHALLOW copy of a GET /api/swaps/<id> detail body
    whose offer carries both version and v, with v == version as ints 1 or 2. When the copy has no version (a thin
    DB-warmed last-good or a stored-row fallback), derive it locally (_derive_version_local); if it still cannot be
    confirmed, send the derived value and add version_confirmed: false. Never omit version or v, never send null. Does
    not mutate the stored copy or the response cache (a fresh dict for the body and the offer)."""
    if not isinstance(body, dict):
        return body
    offer = body.get("offer")
    if not isinstance(offer, dict):
        return body
    ver = offer.get("version")
    confirmed = ver in (1, 2)
    if not confirmed:
        ver, confirmed = _derive_version_local(offer.get("offer_id"))
    out_offer = dict(offer)
    out_offer["version"] = ver
    out_offer["v"] = ver
    if not confirmed:
        out_offer["version_confirmed"] = False
    out = dict(body)
    out["offer"] = out_offer
    return out


def project_detail(body):
    """WS36 Addendum 1 (Item 2 Part 2): apply the ONE shared monotonic fill projection to a {offer, events} detail body
    so a last-good or stored-row copy never regresses a verified fill (status filled, fill_txid, taker, fill_ts,
    ext_ref). Flag off, a non-dict body, or no offer: the body is returned unchanged (and no evidence is read). Does not
    mutate the input."""
    if not isinstance(body, dict):
        return body
    offer = body.get("offer")
    if not isinstance(offer, dict):
        return body
    projected = S.project_rows([offer])
    if projected and projected[0] is not offer:
        out = dict(body); out["offer"] = projected[0]
        return out
    return body

def stored_row_detail(oid, now=None):
    """WS35 Addendum 1 C: a GET /api/swaps/<id> detail built from the stored row and events ONLY (no upstream read, no
    heavy slot, no DB write). The row goes through S.offer (effective plus the WS35 item 1 read-time fill rule), the
    version is derived locally (Addendum 1 A), and the SAME read-time v2 outcome label pass a normal detail runs is
    applied, so a held v2 offer with a stored final fill reads filled / Settling (never held / Pending). Returns the
    {offer, events} body with offer.node_state_stale True and offer.v == offer.version, or None when the id has no stored
    row. Pure and local; used by the server's would-be-503 stored-row fallback."""
    r = S.offer(oid)
    if not r:
        return None
    now = time.time() if now is None else now
    offer = dict(r)
    ver, confirmed = _derive_version_local(oid)
    offer["version"] = ver
    offer.setdefault("release_mode", "attested" if ver == 2 else "receipt")
    if not confirmed:
        offer["version_confirmed"] = False
    if _ws46():
        # WS46 item 6/MF A: the stored-row detail (served directly before enrich warms the v2-seen memory) must agree with
        # the list / WS41 snapshot. Apply the SAME shared overlay: a WS46-evidence thin/missing-body offer reads version 2
        # + release_mode attested, and durable evidence confirms the version so the unconfirmed marker is dropped. A real
        # non-thin v1 offer body still wins (the overlay leaves it v1, keeping version_confirmed False as derived).
        _ws46_version_overlay([offer])
        if offer.get("version") == 2 and ver != 2:
            offer.pop("version_confirmed", None)
    try:
        _apply_v2_outcome([offer], _safe_params(), now)   # local read-time state_label (Settling / Released / Refunded); no upstream read
    except Exception:
        pass
    if _r17():
        try: r17_fill_fields([offer])   # WS37 items 5/6: fill_value_usd + fail-closed takeable on the stored-row detail too
        except Exception: pass
    if _ws49():
        # WS49 (flag off: skipped, byte-identical): the stored-row detail skipped settle(), so a filled offer answered
        # with NO taker_credit / taker_credit_at / taker_credit_txid / money_moved / refund fields. Give it the SAME
        # settlement enrich() computes (credit, batched refund join, v2 outcome, WS46 suppress), from LOCAL data only.
        try: offer = _ws49_fallback_settlement([offer], now)[0]
        except Exception: pass
    offer["node_state_stale"] = True
    if _ws49():
        # WS49 fix 4: the stored-copy stale markers (node_state_stale stays true above; stale + node_state_at + as_of are
        # additive). node_state_at is the ISO of the last good node read; as_of is the data's own time, never request time.
        offer["stale"] = True
        if not offer.get("node_state_at"):
            _nts = offer.get("node_state_ts")
            offer["node_state_at"] = _iso(_nts) if _nts else None
        _ak = offer.get("updated") or offer.get("node_state_ts") or offer.get("fill_ts")
        offer["as_of"] = _iso(_ak) if _ak else None
    ev = [{k: e[k] for k in ("txid", "kind", "addr", "ts", "final")} for e in S.events(oid) if not e.get("dropped")]
    out = apply_detail_version({"offer": offer, "events": ev})
    if _ws47():   # WS47 item 4: a durable confirmed-v1 stored-row detail stays 200 with archived:true; a durable v2 wins
        out = ws47_mark_archived_detail(out)
    return out


def offer_json(oid):
    """One offer with its fill and cancel events, or None. WS25 item 3: when the offer is not archived yet, ingest it
    from the minepoa explorer tx (bounded, cached) so a brand-new offer reads instead of 404ing; an ingested offer has
    no local events yet."""
    r = S.offer(oid)
    ev = [{k: e[k] for k in ("txid", "kind", "addr", "ts", "final")} for e in S.events(oid) if not e["dropped"]] if r else []
    ingested = False
    if not r:
        r = _ingest_offer(oid)
        if not r: return None
        ingested = True
    offer = enrich([r], detail=True)[0]   # WS33 item 3: a single-offer detail build (priority-0 node read for an open/delisted v2 row under Round 12)
    if ingested:   # WS27 item 4 / WS28 item A: remember the ingested+enriched offer (Round 8 or Round 9) so the /api/swaps list is not missing it
        if _r8_or_r9():
            _ingested_remember(offer)
    if _r10():   # WS29 item 2: remember this detail so the list overlays it; refresh the /swaps snapshot when it moved an offer forward
        if _overlay_remember(offer):
            fn = getattr(H, "swap_snapshot_changed", None)
            if fn:
                try: fn()
                except Exception: pass
    on = getattr(H, "swap_v2_on", None)   # WS9: proof/payer and release block on the detail only when on; off by default keeps it byte-identical
    if on and on():
        body = S.fill_body(oid)
        _apply_fill_proof(offer, body)
        qc = getattr(H, "swap_v2_offer_qualifying_count", None)
        qualifying = qc(offer, body) if qc else None   # node qualified_attestations, else ingested from the offer's attest-batch entries (external-final only, maker/taker excluded)
        _apply_release(offer, _safe_params(), qualifying)
    if _r15_api() and (offer.get("status") == "held" or offer.get("node_state_stale")):
        # WS35 item 1 (flag off: no-op): a held detail whose on-demand node read failed, was skipped or is stale-marked
        # triggers one bounded single-flight background node recheck of this offer, so it settles without waiting for the
        # 60 s job. Off the request thread, no DB write here.
        fn = getattr(H, "swap_recheck_offer_bg", None)
        if fn:
            try: fn(oid)
            except Exception: pass
    out = dict(offer=offer, events=ev)
    if _r15_api():   # WS35 Addendum 1 A (flag off: no v field, byte-identical): the detail carries offer.v == offer.version
        out = apply_detail_version(out)
    if _ws47():   # WS47 item 4: a durable confirmed-v1 detail stays 200 (never 404) with archived:true; a durable v2 wins; unknown/v2 unchanged
        out = ws47_mark_archived_detail(out)
    return out

# Response cache (SC-004): each swap route's data is built once per data version and reused for at most CACHE_TTL s.
# The version moves when the swap job writes (every 60 s), a swap tx is stored or finalizes, the USD reference, the
# chains blob or the status and epochs blobs change, or the upstream read health changes. Mirrors polling every 60 s
# (POASwap) get a stored copy instead of paying a cold recompute. One build per route at a time.
CACHE_TTL = 30
BUILD_WAIT = float(os.environ.get("POASCAN_SWAP_WAIT_S", "3.0"))   # 1.26.424: bounded cold wait on _rc_build before failing fast
R15_DETAIL_WAIT = 2.0   # WS35 Addendum 1 C: under the flag a cold detail build fails fast at 2 s so the server answers from the stored row instead of waiting the full 3 s

def _build_wait(path):
    """WS35 Addendum 1 C (flag off: BUILD_WAIT, byte-identical): the bounded cold-build wait for a path. A single-offer
    detail (/api/swaps/<id>) caps at R15_DETAIL_WAIT (2 s) when the WS35 flag is on, so a request that has waited 2 s for
    a build raises Busy and the server serves the stored-row body; the list and every path off-flag keep BUILD_WAIT."""
    r15 = getattr(H, "swap_r15_mm_on", None)
    if r15 and r15() and isinstance(path, str) and path.startswith("/api/swaps/") and path != "/api/swaps":
        return min(BUILD_WAIT, R15_DETAIL_WAIT)
    return BUILD_WAIT
_rc, _rc_lock, _rc_build = {}, threading.Lock(), {}

# perf-memory-hotpath (fix 5): off by default a full _rc.clear() + _rc_build.clear() ran once the cache passed 512
# entries, throwing away the EXPENSIVE list/status/price copies (and the build locks) along with the cheap per-offer
# details, so the next list read cold-built under the lock. With POASCAN_SWAP_RC_LRU=1 the cache is bounded per class:
# the handful of non-detail paths (list/status/price/price-history) are never count-evicted, and only the OLDEST
# per-offer detail entries are evicted past _RC_DETAIL_MAX, never a clear(). Off by default the clear() runs,
# byte-identical to origin/main.
_RC_LRU = os.environ.get("POASCAN_SWAP_RC_LRU", "") not in ("", "0", "false", "False")
_RC_DETAIL_MAX = max(1, int(os.environ.get("POASCAN_SWAP_RC_DETAIL_MAX", "512") or "512"))
# the expensive, fixed-cardinality paths: never count-evicted. Everything else matching OFFER is a per-offer detail.
# NB: OFFER also matches /api/swaps/status and /api/swaps/price-history (both handled before it in _build), so a plain
# OFFER.match is NOT enough to tell a detail apart; exclude the known non-detail paths explicitly.
_RC_NON_DETAIL = frozenset(("/api/swaps", "/api/swaps/status", "/api/swaps/price-history", "/api/price"))

def _rc_is_detail(path):
    return bool(path not in _RC_NON_DETAIL and OFFER.match(path))

def _rc_store(path, entry):
    """Insert one built copy into _rc (caller holds _rc_lock). Flag off: the original clear-at-512 behaviour. Flag on:
    a bounded per-class LRU that evicts only the oldest per-offer DETAIL entries, never the expensive list/status copies."""
    if not _RC_LRU:
        if len(_rc) > 512: _rc.clear(); _rc_build.clear()
        _rc[path] = entry
        return
    _rc.pop(path, None)   # pop first so the reinsert makes this the most-recent detail entry
    _rc[path] = entry
    # count-evict only the oldest detail paths (a non-detail path is never dropped by count)
    details = [k for k in _rc if _rc_is_detail(k)]
    drop = len(details) - _RC_DETAIL_MAX
    for k in details[:drop] if drop > 0 else ():
        _rc.pop(k, None)
        lk = _rc_build.get(k)
        if lk is not None and not lk.locked():   # a build in flight keeps its lock; never pop a locked one
            _rc_build.pop(k, None)

class Busy(Exception): pass   # raised when a cold build is held past BUILD_WAIT with no cached copy available

_SIG_EXPR = ("offer_id||'~'||COALESCE(status,'')||'~'||COALESCE(poa,'')||'~'||COALESCE(maker,'')||'~'||COALESCE(chain,'')"
             "||'~'||COALESCE(asset,'')||'~'||COALESCE(want,'')||'~'||COALESCE(pay_to,'')||'~'||COALESCE(expires_ts,'')"
             "||'~'||COALESCE(fee_bp,'')||'~'||COALESCE(taker,'')||'~'||COALESCE(fill_txid,'')||'~'||COALESCE(fill_ts,'')"
             "||'~'||COALESCE(ext_ref,'')||'~'||COALESCE(cancel_txid,'')||'~'||COALESCE(node_state,'')"
             "||'~'||COALESCE(node_fill_atts,'')||'~'||COALESCE(node_atts,'')||'~'||COALESCE(qualified_atts,'')"
             "||'~'||COALESCE(payment_landed,'')")   # PR 436 M6: row-content columns only; excludes updated/last_open_seen/created_ts/*_ts


# perf-memory-hotpath (fix 2): off by default _version() runs COUNT/SUM/MAX full scans over swaps + swap_events on
# EVERY read and folds fetch_log.last_ok/last_err (which move on every upstream poll, so each poll evicted a fresh
# /api/swaps copy). With POASCAN_SWAP_VER_GEN=1 it keys on a monotonic swap-table write generation (db.swap_gen via
# the host hook) memoized at most once a second, folds the SAME flag/overlay/ingested/blob signatures, and does NOT
# fold the fetch timestamps. A swap write still bumps the generation (so a cached copy is never served past a swap
# change), while an fx/tx/fetch_log write no longer invalidates it. Flag off: the original path below runs, byte-identical.
_VER_GEN = os.environ.get("POASCAN_SWAP_VER_GEN", "") not in ("", "0", "false", "False")
_ver_memo = [0.0, None]   # (computed_at, version) ; guarded by _ver_memo_lock
_ver_memo_lock = threading.Lock()
_VER_MEMO_TTL = 1.0       # recompute the generation version at most once a second

# ITEM C (serving-path pre-pagination, POASCAN_SWAP_PREPAGE): off by default the server's _serve_swap_cached runs a full
# project_rows + swap_filter + swap_page over the ENTIRE swap list on EVERY request (even ?limit=20). With the flag on the
# projected full list and each already filtered+sliced page are memoized, keyed on (version, filter_key), and rebuilt only
# when the data-version moves OR a next_flip boundary passes. SHARED TRAP: the swap list is time-dependent -- store.effective()
# flips an open row to expired at its expires_ts at READ time, which does NOT move _version(). A copy keyed on the version
# alone would therefore serve an expired row as still open. next_flip = min(expires_ts) over rows still open past now at build
# time; once now >= next_flip the entry is stale (in addition to a version change). See prepaged_next_flip. This pays off
# mainly with POASCAN_SWAP_VER_GEN on (live in prod): _version() is then a cheap memoized generation token. With VER_GEN off
# _version() is a per-read COUNT/SUM/MAX scan over swaps + swap_events, so the version moves far more often and the memo turns
# over faster -- still correct, just less of a win. Off by default none of these symbols are touched and the server runs the
# original two lines verbatim (byte-identical).
_PREPAGE = os.environ.get("POASCAN_SWAP_PREPAGE", "") not in ("", "0", "false", "False")
_PREPAGE_MAX = 256                      # bound the per-(version, filter_key) page cache
_prepage = {}                           # (version, filter_key) -> (next_flip, page rows)
_prepage_full = {}                      # version -> (next_flip, projected full list)
_prepage_lock = threading.Lock()
_prepage_build = {}                     # (version, filter_key) -> Lock (single-flight per page key)
_prepage_full_build = {}                # version -> Lock (single-flight for the full projection)

def _version_gen():
    """The cheap generation-keyed swap cache version (POASCAN_SWAP_VER_GEN on). Memoized at most once a second."""
    now = time.time()
    with _ver_memo_lock:
        if _ver_memo[1] is not None and now - _ver_memo[0] < _VER_MEMO_TTL:
            return _ver_memo[1]
    if _r11() and hasattr(H, "swap_flag_content_version"):
        flagv = H.swap_flag_content_version()
    else:
        flagv = H.swap_flag_version() if hasattr(H, "swap_flag_version") else None
    g = H.swap_gen() if hasattr(H, "swap_gen") else None
    ver = ("gen", g,
           tuple(H.blob_ts(k) for k in ("fx", "chains", "status", "epochs")) if hasattr(H, "blob_ts") else None,
           flagv)
    if _r8_or_r9():
        ver = ver + (_ingested_sig(),)   # in-memory remembered-ingested set (no DB scan)
    if _r10():
        ver = ver + (_overlay_sig(),)    # in-memory detail overlay (no DB scan)
    # the r16 node-fill fold is subsumed by swap_gen: a swap_node_fills write bumps the generation too.
    if _ws47():
        ver = ver + (S.ws47_gen(),)      # WS47 item 1: a durable classification change invalidates the cached copy + ETag
    with _ver_memo_lock:
        _ver_memo[0], _ver_memo[1] = now, ver
    return ver

def _version(include_bg=True):
    """The swap list/detail cache version. include_bg True (default, every existing caller) folds the background
    fetch timestamps exactly as before, so the version is byte-identical. include_bg False (PR 436 M6, the WS41
    snapshot path only) returns the ROW-CHANGING evidence only: new/changed offers, events, fills and cancels, the
    flag CONTENT version, the ingested set, the detail overlay and the durable node-fill evidence. The background
    timestamps (swaps last_ok/last_err/fails and the fx/chains/status/epochs blob times) move about once a minute
    without changing any row, so folding them into the WS41 snapshot version made the ~60 s swaps poll invalidate the
    snapshot and force an inline store rebuild on the request path."""
    if _VER_GEN and include_bg:   # M6 (PR436): the WS41 snapshot path (include_bg=False) must NOT key on swap_gen,
        return _version_gen()        # which every book poll bumps; it uses the content signature below. Default path byte-identical to main.
    v = H.q1("SELECT (SELECT MAX(updated) FROM swaps) AS u, (SELECT COUNT(*) FROM swaps) AS n, (SELECT COUNT(*) FROM swap_events) AS e, "
             "(SELECT COALESCE(SUM(final), 0) FROM swap_events) AS f, (SELECT COALESCE(SUM(dropped), 0) FROM swap_events) AS d") or {}
    fl = H.fetch_log(C.SWAPS_EP) if include_bg else None
    # WS31 item 2a: with Round 11 on, the swap cache version no longer folds the per-read swap_flag_version() (which
    # moves on every POASwap status poll, so each /api/swaps and /api/swaps/<id> copy went stale within seconds and a
    # busy detail could not be served from cache). Instead fold a flag CONTENT version that moves only when the
    # row-affecting flag fields change (status, swaps_live, v2_write_ok, v2_take_ok), with CACHE_TTL still the 30 s time
    # bound. Off by default this is the original swap_flag_version(), so the version is byte-identical to 8864e027.
    if _r11() and hasattr(H, "swap_flag_content_version"):
        flagv = H.swap_flag_content_version()
    else:
        flagv = H.swap_flag_version() if hasattr(H, "swap_flag_version") else None
    if include_bg:
        ver = (v.get("u"), v.get("n"), v.get("e"), v.get("f"), v.get("d"), fl.get("last_ok"), fl.get("last_err"), fl.get("fails"),
               tuple(H.blob_ts(k) for k in ("fx", "chains", "status", "epochs")) if hasattr(H, "blob_ts") else None,
               flagv)   # the host's swap flag (POAScan: each POASwap read, or the stable flag content under Round 11)
    else:
        # PR 436 M6: row-changing evidence only. MAX(updated) cannot be used here: apply_book() upserts every listed
        # offer with updated=now on EVERY poll (even a 304 no-change), so MAX(updated) moved about once a minute and
        # forced a request-path rebuild. Use a content signature over the fields that actually affect the served list
        # (status, price, lifecycle, gating, node progress), excluding updated/last_open_seen/created_ts and the other
        # pure timestamps, so a poll that only refreshes those does not move the version.
        sig = H.q1("SELECT COUNT(*) AS n, COALESCE(group_concat(s, char(10)), '') AS g FROM (SELECT "
                   + _SIG_EXPR + " AS s FROM swaps ORDER BY offer_id)") or {}
        csig = hashlib.sha1((sig.get("g") or "").encode()).hexdigest()
        ver = (sig.get("n"), v.get("e"), v.get("f"), v.get("d"), csig, flagv)   # count + swap_events + content sig + flag content
    if _r8_or_r9():                              # WS27 item 6 / WS28 item A: fold the remembered-ingested set into the
        ver = ver + (_ingested_sig(),)           # version (Round 8 or Round 9) so a just-remembered offer cannot be omitted
    if _r10():                                   # WS29 item 2: fold the detail overlay so a cached list rebuilds when a
        ver = ver + (_overlay_sig(),)            # detail moves an offer forward (list and HTML catch up within CACHE_TTL)
    if _r16_item2():                             # Round 2 fix 2: fold the durable node-fill evidence so a cached list or
        nf = H.q1("SELECT COUNT(*) AS n, COALESCE(MAX(updated), 0) AS u FROM swap_node_fills") or {}
        ver = ver + (nf.get("n"), nf.get("u"))   # detail (and its ETag) rebuilds the moment evidence is recorded, never serving a pre-evidence copy; off by default this fold is absent and the version is byte-identical
    if _ws47():                                  # WS47 item 1: fold the durable-classification generation so a new
        ver = ver + (S.ws47_gen(),)              # classification or a v1->v2 upgrade invalidates the list/snapshot/detail cache and its ETag (no stale 304); off by default this fold is absent and the version is byte-identical
    if _ws49():                                  # WS49: fold the flag state so a copy built with WS49 on (stored-copy
        ver = ver + ("ws49",)                    # settlement + stale markers) is never served under WS49 off and vice versa (cache key + ETag differ); off by default this fold is absent and the version is byte-identical
    return ver                                   # by a cached list for up to CACHE_TTL; off by default the version is byte-identical

def _build(path):
    if path == "/api/swaps":
        data = enrich(S.swaps_all())
        if _r8_or_r9(): data = _merge_ingested(data)   # WS27 item 4 / WS28 item A: include a fast-filled, not-yet-archived offer (Round 8 or Round 9)
        if _r10(): data = _apply_overlay(data)   # WS29 item 2: overlay the newest per-offer detail so list and detail agree
        return data, True
    if path == "/api/swaps/status": return M.swap_status_api(), False
    if path == "/api/swaps/price-history": return M.price_history(), True
    if path == "/api/price": return M.price(), False
    m = OFFER.match(path)
    if m:
        d = offer_json(m.group(1))
        if d is None:
            oid = m.group(1)
            if re.fullmatch(r"[0-9a-fA-F]{64}", oid):
                raise MissingOffer(oid.lower())
            raise KeyError(path)
        return d, False
    raise KeyError(path)

def _cached(path):
    """(data, is_list, etag) from the cache when the version matches and the copy is under CACHE_TTL s old;
    when stale or version-changed, one thread rebuilds under bounded analytics mode while concurrent waiters
    serve the last cached copy immediately or fail fast with Busy after BUILD_WAIT on a cold miss."""
    now = time.time(); ver = _version()
    with _rc_lock:
        hit = _rc.get(path)
        if hit and hit[1] == ver and now - hit[0] < CACHE_TTL: return hit[2]
        lk = _rc_build.setdefault(path, threading.Lock())
    got = lk.acquire(blocking=False)
    if not got:
        if hit is not None:
            return hit[2]
        got = lk.acquire(timeout=_build_wait(path))
        if not got:
            with _rc_lock:
                hit2 = _rc.get(path)
            if hit2 is not None:
                return hit2[2]
            raise Busy("swap cache busy, retry shortly")
    try:
        with _rc_lock:
            hit = _rc.get(path)
            if hit and hit[1] == ver and time.time() - hit[0] < CACHE_TTL: return hit[2]
        afast = getattr(H, "analytics_fast", None)
        abusy = getattr(H, "AnalyticsBusy", None) or ()
        try:
            with (afast(_build_wait(path)) if afast else contextlib.nullcontext()):
                data, is_list = _build(path)
        except abusy as e:
            if hit is not None:
                return hit[2]
            with _rc_lock: _rc_build.pop(path, None)
            raise Busy(str(e) or "swap cache busy, retry shortly") from e
        except Exception:
            if hit is None:
                with _rc_lock: _rc_build.pop(path, None)   # 1.26.249: an unknown id must not leave its build lock behind forever
            raise
        tag = 'W/"' + hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
        with _rc_lock:
            _rc_store(path, (time.time(), ver, (data, is_list, tag)))
        return data, is_list, tag
    finally:
        lk.release()

def cached_fresh(path):
    """WS28 item C1 (read-only): the cached (data, is_list, tag) for a swap read path when a copy is present and under
    CACHE_TTL for the current version, WITHOUT building (None on a miss or a version change). For /api/swaps the rows
    carry read-time expiry (S.effective), exactly as api() returns them, so the server applies only swap_filter and
    swap_page. The HTTP layer serves a swap read from here with no heavy slot and never a cold build on this path; a
    path with no fresh copy falls through to the normal slot-gated build."""
    now = time.time(); ver = _version()
    with _rc_lock:
        hit = _rc.get(path)
        if not (hit and hit[1] == ver and now - hit[0] < CACHE_TTL):
            return None
        data, is_list, tag = hit[2]
    if path == "/api/swaps" and is_list:
        data = [S.effective(dict(r), now) for r in data]   # mirror api(): honour expiry on this copy
    return data, is_list, tag

def prepaged_next_flip(rows, now):
    """ITEM C / ITEM D: the earliest READ-TIME expiry boundary over a (projected) swap list -- min(expires_ts) over rows
    still open/delisted whose expires_ts is strictly after now (store.effective flips exactly those to expired once now
    reaches expires_ts). None when no such row exists (no time-based invalidation needed). Pure, no DB, no clock read."""
    nf = None
    for r in rows:
        if isinstance(r, dict) and r.get("status") in ("open", "delisted"):
            ex = r.get("expires_ts")
            if ex is not None and ex > now and (nf is None or ex < nf):
                nf = ex
    if _ws45():
        # WS45 must-fix 3 (flag off: skipped, byte-identical): a cached takeable decision must also flip at fetched_at +
        # V2_INTENTS_TTL_S, so fold the earliest reservation TTL expiry into the next-flip boundary; the prepage /
        # response-bytes cache then re-projects (and re-decides, fail-closed) before a takeable:true outlives its 20 s read.
        rnf = _ws45_resv_next_flip(rows, now)
        if rnf is not None and (nf is None or rnf < nf):
            nf = rnf
    return nf

def prepaged_full(data, now=None):
    """ITEM C (only called with POASCAN_SWAP_PREPAGE on): the projected FULL swap list for the current version, memoized
    under (version + next_flip). Returns the SAME list S.project_rows(data) returns (so the server's last-good copy and
    ETag stay byte-identical), without re-running the DB-touching projection on every request. Stale once the version
    moves (a new key) OR now >= the earliest open-offer expiry captured at build time (the SHARED TRAP: store.effective
    flips open->expired at read time without moving the version). Single-flight per version."""
    now = time.time() if now is None else now
    ver = _version()
    with _prepage_lock:
        hit = _prepage_full.get(ver)
        if hit is not None and now < hit[0]:
            return hit[1]
        lk = _prepage_full_build.setdefault(ver, threading.Lock())
    with lk:
        with _prepage_lock:
            hit = _prepage_full.get(ver)
            if hit is not None and now < hit[0]:
                return hit[1]
        pdata = S.project_rows(data)
        nf = prepaged_next_flip(pdata, now)
        nf = float("inf") if nf is None else nf
        with _prepage_lock:
            _prepage_full[ver] = (nf, pdata)
            for k0 in [k for k in _prepage_full if k != ver][: max(0, len(_prepage_full) - 4)]:
                _prepage_full.pop(k0, None); _prepage_full_build.pop(k0, None)
        return pdata

def prepaged_page(path, data, qs, filter_key, swap_filter, swap_page, now=None):
    """ITEM C (only called with POASCAN_SWAP_PREPAGE on): the already filtered+sliced page for a swap list read, memoized
    under (version, filter_key) + next_flip. data is the ALREADY-projected full list (from prepaged_full); this applies
    only swap_filter then swap_page -- the SAME transforms and order the server's live path uses -- so the page is
    byte-identical. A BadRequest from swap_filter (a bad param) propagates and is NEVER cached, so a bad param still 400s
    via the live filter. Stale on a version move or once now >= next_flip (the SHARED TRAP). Single-flight per key."""
    now = time.time() if now is None else now
    ver = _version()
    key = (ver, filter_key)
    with _prepage_lock:
        hit = _prepage.get(key)
        if hit is not None and now < hit[0]:
            return hit[1]
        lk = _prepage_build.setdefault(key, threading.Lock())
    with lk:
        with _prepage_lock:
            hit = _prepage.get(key)
            if hit is not None and now < hit[0]:
                return hit[1]
        rows = swap_page(swap_filter(data, qs), qs)   # BadRequest (bad param) propagates here, never stored -> live 400
        nf = prepaged_next_flip(data, now)
        nf = float("inf") if nf is None else nf
        with _prepage_lock:
            _prepage[key] = (nf, rows)
            if len(_prepage) > _PREPAGE_MAX:
                for k0 in list(_prepage)[: len(_prepage) - _PREPAGE_MAX]:
                    _prepage.pop(k0, None); _prepage_build.pop(k0, None)
        return rows

_nb_rebuild = {}   # WS37 item 2: path -> last background rebuild kick time, so a non-blocking serve kicks at most one
def _kick_rebuild(path, now=None):
    """WS37 item 2 (only called with the flag on): start at most one background rebuild of a swap list path so a stale
    snapshot refreshes without blocking the caller. _cached already single-flights the actual build. Never raises."""
    now = time.time() if now is None else now
    with _rc_lock:
        if now - _nb_rebuild.get(path, 0) < CACHE_TTL:
            return
        lk = _rc_build.get(path)
        if lk is not None and lk.locked():
            return   # Round 2 fix (item 8): a build is already running for this path; do not start a second
        _nb_rebuild[path] = now
    try:
        threading.Thread(target=lambda: _safe_cached(path), name="r17-swaps-rebuild", daemon=True).start()
    except Exception:
        pass
def _safe_cached(path):
    try: _cached(path)
    except Exception: pass
    finally:
        # Round 2 fix (item 9): a background rebuild worker releases its own SQLite connection when it ends, so these
        # threads do not leak connections under load.
        try:
            rel = getattr(H, "release", None)
            if rel: rel()
        except Exception:
            pass

def _r17_serve_label(rows, now=None):
    """WS37 items 3/6/10 (only called with the flag on): the serve-time, read-only label pass for offer rows that do NOT
    go through enrich() - the non-blocking filled list, the previous-snapshot copy, the cold store fallback and the
    quote's offer list built from them. Those paths previously served a refunded v2 dead fill as a plain 'Filled' and a
    filled row with fill_value_usd null. This gives them the SAME money-facing shape enrich() produces: the v2 outcome
    label (a refunded v2 dead fill reads 'Refunded', never 'Filled') plus fill_value_usd on every filled row and a
    fail-closed takeable on every open v2 row. Reads only LOCAL data (archived swap-offer/fill bodies, the escrow-refund
    join, the cached params and FX); no upstream read, no DB write. COPIES each row before mutating so a shared cache
    snapshot is never corrupted, and returns the new list. Never raises."""
    if not _r17() or not rows:
        return rows
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    dicts = [r for r in out if isinstance(r, dict)]
    on = getattr(H, "swap_v2_on", None)
    if dicts and on and on():
        # version/release_mode and the escrow_refund join are exactly what _apply_v2_outcome reads; both are LOCAL (the
        # archived bodies and the close basis), so this never fans out an upstream read and matches the enrich() pass.
        try:
            bodies = S.offer_bodies([r.get("offer_id") for r in dicts])
            fbs = S.fill_bodies([r.get("offer_id") for r in dicts]) if hasattr(S, "fill_bodies") else {}
            _apply_versions(dicts, bodies, fbs)
            if _ws46():
                _ws46_version_overlay(dicts, bodies)   # WS46 item 6/MF3: the WS41 store/boot snapshot reads a thin/missing-body recovered offer as v2 too
        except Exception:
            pass
        try:
            refunds = H.escrow_refunds() if hasattr(H, "escrow_refunds") else {}
            for r in dicts:
                er = refunds.get(r.get("offer_id"))
                if er and r.get("escrow_refund") is None:
                    r["escrow_refund"] = er
            _apply_v2_outcome(dicts, _safe_params(), now)
        except Exception:
            pass
    r17_fill_fields(dicts)
    if _ws46():
        try: out = S.ws46_suppress(out, now)   # WS46 item 5/MF1: the snapshot/non-blocking/cold path reverts a refunded/cancelled WS46 fill too (status, not only label)
        except Exception: pass
    if _ws49():
        # WS49 (flag off: skipped, byte-identical): this serve-label pass never ran settle(), so a filled row served off
        # the WS41 store / boot snapshot, the WS43 store fallback, the cold swaps_nonblocking() or the WS44 page store
        # fallback carried no taker_credit. Give every such row the SAME credit enrich() computes, from LOCAL data only.
        # Idempotent, so an already-enriched row (the swaps_nonblocking fresh path) recomputes to the same values.
        try: out = _ws49_fallback_settlement(out, now)
        except Exception: pass
    return out

def swaps_nonblocking(now=None):
    """WS37 item 2 (P1, only called with the flag on): the /api/swaps list body with NO blocking upstream call and NO
    wait on a rebuild, for a status=filled request and the quote's offer list. Prefer a fresh cached copy; else serve the
    previous cached snapshot and kick one background rebuild; else fall back to the local store rows (store.swaps_all).
    Round 2 fix (item 8): every returned list is run through S.project_rows, so a newly filled offer reads filled even
    off a snapshot built before the durable fill evidence landed, and the cold-cache fallback also kicks ONE background
    rebuild so the cache warms instead of only ever serving store rows. Round 3 items 3/6/10: the list is then run through
    _r17_serve_label on every path (fresh, snapshot, cold), so a refunded v2 dead fill is never served as a plain Filled
    and every filled row carries fill_value_usd. Returns (rows, is_list). Local only; never raises."""
    now = time.time() if now is None else now
    rows = None
    stored = False   # WS49: the previous-snapshot and cold-store branches are stored copies; the fresh cached copy is not
    try:
        fr = cached_fresh("/api/swaps")
        if fr is not None:
            rows = S.project_rows(fr[0]) if fr[1] else fr[0]
        else:
            with _rc_lock:
                hit = _rc.get("/api/swaps")
            if hit is not None and hit[2] and hit[2][1]:
                _kick_rebuild("/api/swaps", now)
                rows = S.project_rows([S.effective(dict(r), now) for r in hit[2][0]])
                stored = True
    except Exception:
        rows = None
    if rows is None:
        _kick_rebuild("/api/swaps", now)   # cold cache: warm it in the background rather than only ever serving store rows
        rows = S.swaps_all()
        stored = True
    out = _r17_serve_label(rows, now)
    if stored and _ws49():
        out = _ws49_mark_stale(out, now)   # WS49 fix 4: a stored-copy fallback list carries stale / node_state_stale / node_state_at / as_of
    return out, True

# WS41 (flag on only): the prebuilt, serialized full default /api/swaps list, published as ONE snapshot so the restart
# list pregate serves it without reprojecting or reserializing every row per request (addendum 1: the full list is about
# 2 MB and over 1,300 rows). The snapshot holds the serialized body, its rows (for deriving a filtered or paged request),
# the ETag, the build second, whether it is the enriched copy (fresh within CACHE_TTL) or a local-store copy (always
# stale), and a source label. Memory stays bounded to the current snapshot plus the one being built. Off by default this
# is never touched, so every response stays byte-identical to origin/main.
_WS41_SNAP = {"body": None, "rows": None, "etag": None, "ts": 0.0, "enriched": False, "source": None, "ver": None, "v1_off": False, "v1_hidden": frozenset()}
_WS41_LOCK = threading.Lock()
_WS41_STORE_FLIGHT = threading.Lock()                     # single-flight store build (item 5: cap store-built lists at 1)
_WS41_STORE_WAIT = float(os.environ.get("POASCAN_WS41_STORE_WAIT_S", "2.0"))   # a loser waits this long for the winner's store build, then serves whatever snapshot exists
_WS41_REFRESH = {"running": False, "last": 0.0}
_WS41_REFRESH_LOCK = threading.Lock()

def _ws41_etag(body):
    return 'W/"' + hashlib.sha1(body.encode()).hexdigest()[:20] + '"'

def _v1_off():
    """PR 436 round 2 M3: True when POASwap's cached launch flag says v1 is off (code 'v1_off'), the same copy
    server._v1_launch_off reads. Used to hide OPEN v1 offers from the prebuilt full list so the unfiltered body matches
    what swap_filter serves for ?status=open. Read through the host door (H.swap_v1_launch_off), never a direct `..`
    import here (the swap-boundary check forbids a host import outside host*.py). Read-only from the swapflag copy
    POAScan already polls; a host without the hook reads off; never raises."""
    try:
        return bool(H.swap_v1_launch_off())
    except Exception:
        return False

def _ws41_hide_launch_off(rows):
    """PR 436 round 2 M3: while v1 is off, drop OPEN v1 offers from the prebuilt full list (historical v1 fills and
    cancels stay listable), matching swap_filter's hiding so the unfiltered body and ?status=open agree. Gated the same
    way swap_filter is (r17 on AND v1 off); off by default rows are returned unchanged. Pure; never raises."""
    if not (_r17() and _v1_off()) or not rows:
        return rows
    return [r for r in rows if not (isinstance(r, dict) and r.get("status") == "open" and (r.get("version") or 1) == 1)]

_WS41_VER = {"ts": 0.0, "v": None}
_WS41_VER_LOCK = threading.Lock()
_WS41_VER_TTL = 1.0


def _ws41_row_version():
    """PR 436 M6: the ROW-CHANGING swap version only (a content signature over the offer fields that affect the served
    list, plus swap_events, the flag content, the ingested set, detail overlay and durable node-fill evidence). It
    excludes the background fetch timestamps AND the per-poll updated/last_open_seen bumps, so neither the ~60 s swaps
    poll nor an fx/status blob refresh invalidates the snapshot and forces a request-path rebuild. Cached ~1 s to keep
    the aggregate/signature reads off every hot-path serve; this is safe because ws41_serve_rows overlays durable
    fills and cancels onto every served response (see _ws41_overlay), so a fill or cancel that lands inside the cache
    window is still never served as open."""
    now = time.time()
    with _WS41_VER_LOCK:
        if _WS41_VER["v"] is not None and now - _WS41_VER["ts"] < _WS41_VER_TTL:
            return _WS41_VER["v"]
    v = _version(include_bg=False)
    with _WS41_VER_LOCK:
        _WS41_VER["ts"] = now
        _WS41_VER["v"] = v
    return v


def _ws41_overlay(rows, now=None):
    """PR 436 M6: a read-only, serve-time overlay so a fill or cancel that landed after the snapshot was built (or that
    the single-flight loser's older snapshot predates) is never served as OPEN. Projects durable node-fill/event
    evidence (S.project_rows) and then re-reads the current terminal status (filled/cancelled/expired/delisted) from
    the local store for any row still shown open, overlaying it. Copies rows before mutating. Local only, a couple of
    indexed reads, no heavy slot, no upstream read. Returns (rows, changed)."""
    now = time.time() if now is None else now
    if not rows:
        return rows, False
    before = {r.get("offer_id"): r.get("status") for r in rows if isinstance(r, dict)}
    try:
        out = S.project_rows(rows)   # fills from durable node-fill / final-event evidence (copies when it changes a row)
    except Exception:
        out = rows
    open_ids = [r.get("offer_id") for r in out if isinstance(r, dict) and r.get("status") == "open" and r.get("offer_id")]
    if open_ids:
        term = {}
        try:
            for i in range(0, len(open_ids), 400):
                ch = open_ids[i:i + 400]; ph = ",".join("?" * len(ch))
                for r in H.q("SELECT offer_id, status, taker, fill_txid, fill_ts, cancel_txid FROM swaps "
                             "WHERE status IN ('filled','cancelled','expired','delisted') AND offer_id IN (%s)" % ph, tuple(ch)):
                    term[r["offer_id"]] = r
        except Exception:
            term = {}
        if term:
            res = []
            for r in out:
                if isinstance(r, dict) and r.get("status") == "open" and r.get("offer_id") in term:
                    t = term[r["offer_id"]]; r = dict(r); r["status"] = t["status"]
                    for k in ("taker", "fill_txid", "fill_ts"):
                        if t.get(k) is not None and r.get(k) is None:
                            r[k] = t[k]
                res.append(r)
            out = res
    changed = any(isinstance(r, dict) and before.get(r.get("offer_id")) != r.get("status") for r in out)
    return out, changed


def _ws41_safe_version():
    """PR 436 round 2 M2 / M6: the current WS41 snapshot version for folding into (and comparing against) a snapshot,
    or None when it cannot be read (so a transient local read error degrades to time-only freshness rather than raising
    on the serve path). With WS41 on this is the row-changing version (background timestamps excluded, cached ~1 s);
    otherwise it falls back to the full _version()."""
    try:
        return _ws41_row_version() if _ws41() else _version()
    except Exception:
        return None

def _ws41_publish(rows, enriched, source, ver=None, ts=None):
    """Serialize the full default list ONCE and publish it as the current snapshot (body, its rows and the ETag together,
    in one swap). rows are already projected and labelled. PR 436 round 2 M3: open v1 offers are dropped here while v1 is
    off so the unfiltered body matches ?status=open; the applied hiding state (v1_off) is stored so a flip invalidates the
    snapshot. PR 436 round 2 M2: the list cache version at build time is stored (ver), so later durable fill/cancel
    evidence invalidates the snapshot and a just-filled offer is never served open. Keeps memory bounded to the one
    published snapshot."""
    hide = bool(_r17() and _v1_off())
    v1_hidden = frozenset()
    if hide and _ws43():
        # WS43 MUST-FIX 1 (flag off: always the empty set, byte-identical): record the OPEN v1 offer ids that
        # _ws41_hide_launch_off is about to drop, so the serve-time missing-offer check does NOT treat an
        # intentionally-hidden open v1 offer as a snapshot that fell behind (which would mark every response stale and
        # kick the refresh on every request while v1 is off). The predicate matches _ws41_hide_launch_off exactly.
        v1_hidden = frozenset(r.get("offer_id") for r in rows if isinstance(r, dict) and r.get("offer_id")
                              and r.get("status") == "open" and (r.get("version") or 1) == 1)
    rows = _ws41_hide_launch_off(rows)
    body = json.dumps(rows, default=str)
    if ver is None:
        ver = _ws41_safe_version()
    snap = {"body": body, "rows": rows, "etag": _ws41_etag(body), "ts": time.time() if ts is None else ts,
            "enriched": bool(enriched), "source": source, "ver": ver, "v1_off": hide, "v1_hidden": v1_hidden}
    with _WS41_LOCK:
        _WS41_SNAP.update(snap)
    return dict(snap)

def ws41_snapshot():
    """A shallow copy of the current prebuilt full-list snapshot, or None when nothing is published yet. Read only; no
    build, no slot, no upstream read."""
    with _WS41_LOCK:
        if _WS41_SNAP["body"] is None:
            return None
        return dict(_WS41_SNAP)

def _ws41_store_rows(now=None):
    """The full default list rows from the LOCAL store only (store.swaps_all, already projected), run through the WS41
    serve-label pass so a filled or cancelled offer is never shown open and last_open_seen is retained. No upstream read,
    no heavy slot, never a cold synchronous rebuild."""
    now = time.time() if now is None else now
    rows = _r17_serve_label(S.swaps_all(), now)
    if _ws49():
        # WS49 fix 4 (flag off: skipped, byte-identical): the WS41 store / boot snapshot is always a stored copy (source
        # 'store', served X-POAScan-Copy:store). Bake the stale markers into its rows BEFORE the snapshot is serialized so
        # the body and ETag agree. _r17_serve_label above already gave each row its taker_credit (via the WS49 helper).
        rows = _ws49_mark_stale(rows, now)
    return rows

def ws41_build_store_snapshot(now=None):
    """Single-flight (item 5): build the full default list from LOCAL store rows and publish it as a STALE snapshot
    (source 'store'). While another store build is in flight a concurrent caller gets the snapshot that build produces, or
    the previous one. Local only; never raises."""
    now = time.time() if now is None else now
    got = _WS41_STORE_FLIGHT.acquire(blocking=False)
    if not got:
        # another store build is in flight (item 5 single-flight): wait briefly for it, then serve its copy (or the
        # previous one), never a second concurrent store build
        if _WS41_STORE_FLIGHT.acquire(timeout=_WS41_STORE_WAIT):
            _WS41_STORE_FLIGHT.release()
        return ws41_snapshot()
    try:
        ver = _ws41_safe_version()   # PR 436 round 2 M2: read the version BEFORE the rows, so evidence landing during the read reliably invalidates this snapshot
        rows = _ws41_store_rows(now)
        return _ws41_publish(rows, enriched=False, source="store", ver=ver)
    except Exception:
        return ws41_snapshot()
    finally:
        _WS41_STORE_FLIGHT.release()

def ws41_build_fresh_snapshot():
    """Build the ENRICHED full default list (the same rows api('/api/swaps') serves: enrich, the ingested merge, the
    detail overlay, the read-time projection and the r17 fill fields) and publish it as the fresh snapshot (enriched
    True). Reuses the normal single-flight cache build (_cached), so no new upstream polling and the existing local-data
    rules apply. Called only in the background; never raises."""
    if _ws43():
        return _ws43_build_fresh_snapshot()   # WS43 item 1: publish only a copy _cached actually rebuilt for the current version; never re-stamp a previous copy as fresh
    ver = _ws41_safe_version()   # PR 436 round 2 M2: read the version BEFORE the cached build, so evidence landing during the build invalidates this snapshot
    try:
        data, is_list, _tag = _cached("/api/swaps")   # the normal build (enrich / ingested merge / overlay), single-flight
    except Exception:
        return ws41_snapshot()
    if not is_list:
        return ws41_snapshot()
    now = time.time()
    rows = [S.effective(dict(r), now) for r in data]   # mirror api(): honour expiry on this copy
    rows = S.project_rows(rows)                         # settle fills from durable evidence before serialize (never open once filled)
    if _r17():
        r17_fill_fields(rows)
    return _ws41_publish(rows, enriched=True, source="live", ver=ver)

def _ws41_refresh_worker():
    try:
        ws41_build_fresh_snapshot()
    except Exception:
        pass
    finally:
        with _WS41_REFRESH_LOCK:
            _WS41_REFRESH["running"] = False
            _WS41_REFRESH["last"] = time.time()
        _ws44_followup_consume()   # WS44 item 4 (no-op off-flag / no pending): run AFTER running is cleared so the kick is not clobbered
        try:
            rel = getattr(H, "release", None)   # a background worker releases its own SQLite connection when it ends
            if rel: rel()
        except Exception:
            pass

def ws41_kick_refresh(now=None):
    """Start at most one background enriched full-list refresh (single-flight), rate limited to the existing CACHE_TTL
    cadence, so a stale snapshot refreshes without blocking the caller and without new upstream polling. Never raises."""
    now = time.time() if now is None else now
    with _WS41_REFRESH_LOCK:
        if _WS41_REFRESH["running"]:
            return
        if now - _WS41_REFRESH["last"] < CACHE_TTL:
            return
        _WS41_REFRESH["running"] = True
    try:
        threading.Thread(target=_ws41_refresh_worker, name="ws41-list-refresh", daemon=True).start()
    except Exception:
        with _WS41_REFRESH_LOCK:
            _WS41_REFRESH["running"] = False

def ws41_serve_rows(now=None):
    """The rows the WS41 list pregate serves, plus freshness, for a full or filtered or paged request. Returns
    (rows, body_or_None, etag_or_None, stale, source, age_s): when the current snapshot is the fresh enriched copy and
    under CACHE_TTL it is not stale and body/etag are the prebuilt serialized full list; otherwise it is served stale (a
    previous snapshot or a store-built one) and a background refresh is kicked. With no snapshot yet, a store snapshot is
    built single-flight. Returns None only when no local rows can be read (the caller keeps today's 503). Local only; never
    an upstream read, never a heavy slot."""
    now = time.time() if now is None else now
    cur_ver = _ws41_safe_version()        # PR 436 round 2 M2: the current list cache version (durable fills/cancels folded in)
    cur_hide = bool(_r17() and _v1_off())  # PR 436 round 2 M3: the current v1-off hiding state
    snap = ws41_snapshot()
    if snap is None:
        snap = ws41_build_store_snapshot(now)
        ws41_kick_refresh(now)
    if snap is None or snap.get("rows") is None:
        return None
    # PR 436 round 2 M2/M3: the published snapshot is invalid once durable evidence advanced (a fill or cancel landed) or
    # the v1-off launch state flipped since it was built. Rebuild it from the LOCAL store (projected through swaps_all, so
    # a filled or cancelled offer is never served open, and the current v1-off hiding applied), serve it stale, and kick
    # the enriched refresh at once (bypassing the CACHE_TTL cooldown). Never an upstream read, never a heavy slot.
    invalid = ((cur_ver is not None and snap.get("ver") is not None and snap.get("ver") != cur_ver)
               or (snap.get("v1_off") != cur_hide))
    if invalid:
        snap2 = ws41_build_store_snapshot(now)
        if snap2 is not None and snap2.get("rows") is not None:
            snap = snap2
        with _WS41_REFRESH_LOCK:
            _WS41_REFRESH["last"] = 0.0   # bypass the CACHE_TTL cooldown so a version/launch change refreshes immediately (still single-flight)
        ws41_kick_refresh(now)
    age = max(0, int(now - (snap.get("ts") or now)))
    fresh = (bool(snap.get("enriched")) and (now - (snap.get("ts") or 0)) < CACHE_TTL
             and (cur_ver is None or snap.get("ver") == cur_ver) and snap.get("v1_off") == cur_hide)
    if not fresh:
        ws41_kick_refresh(now)   # previous snapshot or store copy: refresh in the background, keep serving this one
    # PR 436 M6: overlay durable fills and cancels onto whatever snapshot is served, so a fill or cancel that landed
    # after this snapshot was built is never served OPEN, including to the single-flight loser that got back the older
    # snapshot during a slow store build and to a caller inside the ~1 s version-cache window. When the overlay changed
    # a row the body/etag are reserialized and the answer is marked stale; otherwise the prebuilt body is served as is.
    rows, body, etag = snap["rows"], snap.get("body"), snap.get("etag")
    ov, changed = _ws41_overlay(rows, now)
    if changed:
        rows = ov
        if _ws49():
            # WS49 fix 2 (flag off: skipped, byte-identical): _ws41_overlay just promoted one or more rows to filled from
            # durable evidence AFTER the snapshot was labelled, so those rows carry no taker_credit. Settle them (LOCAL
            # only, idempotent) BEFORE reserializing, so the returned rows, body and ETag all agree on the credit.
            try: rows = _ws49_fallback_settlement(rows, now)
            except Exception: pass
        body = json.dumps(rows, default=str)
        etag = _ws41_etag(body)
    stale = (not fresh) or changed
    if _ws43():
        # WS43 items 3/4 (flag off: skipped, byte-identical): overlay the current stored last_open_seen onto served open
        # rows (the row version excludes it, so a book poll that only bumped it is otherwise invisible until a rebuild),
        # and flag + background-refresh a snapshot that lacks an open offer the store holds. The snapshot's v1_hidden set
        # (open v1 offers dropped while v1 is off) is excluded from the missing check so v1_off does not force stale.
        rows, body, etag, stale = _ws43_serve_augment(rows, body, etag, stale, now, snap.get("v1_hidden"))
    if _ws45():
        # WS45 item 3 (flag off: skipped, byte-identical): make sure the refresher is running, and apply the STRICT
        # fail-closed reservation overlay (re-decide every open v2 row's takeable from the cached read's own 20 s TTL). The
        # overlay reserializes the body/ETag only when a decision changed (memoized by snapshot ETag + decision signature)
        # and never forces X-Stale, like the WS43 overlay. Demand is NOT noted here (must-fix 5): it is noted only on the
        # external HTTP list/detail handler in server.py, so a background rebuild/warmer cannot hold the demand gate open.
        _ws45_resv_start()
        rows, body, etag = _ws45_serve_overlay(rows, body, etag, now)
    return (rows, body, etag, stale, snap.get("source"), age)

def ws41_warm(now=None):
    """Boot warm (item 2, flag on only): publish the first full-list snapshot from LOCAL store rows (marked stale) as
    early as possible, then kick one background enriched refresh. No minepoa read, no heavy slot. Returns the published
    snapshot (or None when the store cannot be read)."""
    now = time.time() if now is None else now
    snap = ws41_build_store_snapshot(now)
    ws41_kick_refresh(now)
    if _ws45():
        _ws45_note_demand(now)
        _ws45_resv_start()   # WS45 item 2: start the dedicated reservation refresher at boot warm (flag off: no thread)
    return snap

def ws41_reset():
    """Tests only: drop the prebuilt snapshot and the refresh single-flight state."""
    with _WS41_LOCK:
        _WS41_SNAP.update(body=None, rows=None, etag=None, ts=0.0, enriched=False, source=None, ver=None, v1_off=False, v1_hidden=frozenset())
    with _WS41_REFRESH_LOCK:
        _WS41_REFRESH["running"] = False; _WS41_REFRESH["last"] = 0.0
    with _WS41_VER_LOCK:
        _WS41_VER["ts"] = 0.0; _WS41_VER["v"] = None   # PR 436 M6: drop the ~1 s row-version cache
    # WS43 freshness state (inert when the WS43 flag is off, so resetting it is a no-op off-flag)
    with _WS43_STORE_FB_LOCK:
        _WS43_STORE_FB["last"] = 0.0
    with _WS43_OPEN_LOCK:
        _WS43_OPEN.update(ts=0.0, los=None, ids=None)
    # WS44 state (inert when the WS44 flag is off, so resetting it is a no-op off-flag)
    with _WS44_ADOPT_LOCK:
        _WS44_ADOPT.update(ts=0.0, rowver=None)
    with _WS44_FOLLOWUP_LOCK:
        _WS44_FOLLOWUP["last"] = 0.0; _WS44_FOLLOWUP["pending"] = False
    with _WS44_LOG_LOCK:
        _WS44_LOG["last"] = 0.0
    with _WS44_STATS_LOCK:
        for _k in ("built_fresh", "adopted_rc", "lock_timeout", "analytics_busy", "exception", "store_fallback",
                   "invalidated_after_publish"):
            _WS44_STATS[_k] = 0
        for _k in ("last_build_ms", "max_build_ms", "last_upstream_ms", "last_outcome", "last_outcome_ts", "last_err"):
            _WS44_STATS[_k] = None
    # WS45 state (inert when the WS45 flag is off, so resetting it is a no-op off-flag): stop the refresher threads and
    # clear the counters / demand / overlay memo / scheduler books so a test starts thread-free.
    _ws45_reset()

# ============================ WS43 (flag on AND WS41 on only): keep the snapshot current under load ============================
# The WS41 refresh worker published whatever _cached("/api/swaps") handed back as a FRESH enriched snapshot (ts=now,
# source live), even when _cached returned the PREVIOUS cached list without rebuilding (another thread held the build
# lock, or the analytics fast-mode build hit a busy heavy pool). Stamped with the current row version, that stale copy
# looked fresh to ws41_serve_rows, so an open row's last_open_seen could sit minutes behind the local store with no
# X-Stale. WS43 makes the refresh HONEST (publish only a copy _cached actually rebuilt for the current version), falls
# back to a store-built STALE snapshot when it cannot, overlays the current stored last_open_seen onto served open rows
# at serve time (the way _ws41_overlay overlays fills/cancels), and flags a snapshot that is missing an open offer the
# store holds. Off by default none of this is reached and every response, header and the boot order stay byte-identical.
_log = logging.getLogger("swap.ws43")

_WS43_STORE_FB = {"last": 0.0}
_WS43_STORE_FB_LOCK = threading.Lock()
_WS43_STORE_FB_TTL = float(os.environ.get("POASCAN_WS43_STORE_FB_S", str(CACHE_TTL)) or str(CACHE_TTL))   # rate-limit the store fallback (item 2)
_WS43_BG_WAIT_S = max(0.0, float(os.environ.get("POASCAN_WS43_BG_WAIT_S", "5.0") or "5.0"))   # MUST-FIX 3: the single bg refresh worker waits this long on the build lock (off the request thread) so a real build finishes under load
_WS43_OPEN = {"ts": 0.0, "los": None, "ids": None}
_WS43_OPEN_LOCK = threading.Lock()
_WS43_OPEN_TTL = float(os.environ.get("POASCAN_WS43_OPEN_TTL_S", "1.0") or "1.0")   # memoize the open-rows read ~1 s so repeated serves share it
_WS43_LOG = {"last": 0.0}
_WS43_LOG_LOCK = threading.Lock()
_WS43_LOG_TTL = 30.0

def _ws43_log(msg):
    """WS43 item 5: surface a skipped/failed background refresh at a rate-limited WARNING (at most once per _WS43_LOG_TTL),
    instead of dropping it silently. Never raises. Standard-library logging only, so it does not cross the swap module
    boundary (the smoke check forbids a host package import outside host*.py, not the standard library)."""
    now = time.time()
    with _WS43_LOG_LOCK:
        if now - _WS43_LOG["last"] < _WS43_LOG_TTL:
            return
        _WS43_LOG["last"] = now
    try:
        _log.warning("%s", msg)
    except Exception:
        pass

def _ws43_store_fallback(now=None):
    """WS43 items 2 and 4 (flag on; WS41 on): refresh the published snapshot from the LOCAL store (ws41_build_store_snapshot)
    so new offers and current timestamps appear, served STALE. Rate limited to _WS43_STORE_FB_TTL so a busy server does not
    rebuild the store list on every refresh, and SKIPPED when the current snapshot is already a fresh current-version
    enriched copy (never downgrade a fresh snapshot to a store copy). Returns the resulting snapshot. Local only; never
    raises."""
    now = time.time() if now is None else now
    snap = ws41_snapshot()
    if snap is not None:
        cur = _ws41_safe_version()
        if (bool(snap.get("enriched")) and (now - (snap.get("ts") or 0)) < CACHE_TTL
                and (cur is None or snap.get("ver") == cur) and snap.get("v1_off") == bool(_r17() and _v1_off())):
            return snap   # already fresh + current: do not downgrade to a store copy
    with _WS43_STORE_FB_LOCK:
        if now - _WS43_STORE_FB["last"] < _WS43_STORE_FB_TTL:
            return snap   # rebuilt recently: keep the current snapshot
        _WS43_STORE_FB["last"] = now
    try:
        return ws41_build_store_snapshot(now)
    except Exception:
        return ws41_snapshot()

def _ws43_rebuild_list(wait_s):
    """WS43 MUST-FIX 2 + 3 (flag on; WS41 on): the honest, background enriched /api/swaps build. Mirrors _cached's lock /
    version / store discipline but (a) EXPLICITLY reports whether a real _build ran and the entry's build second, (b)
    marks the thread as a BACKGROUND renderer (H.analytics_background: its heavy reads are capped to ONE heavy slot, so it
    does not hold both against request threads) and runs _build under analytics_fast(wait_s) so both the _bg_heavy and
    _heavy waits are bounded and a saturated pool raises AnalyticsBusy instead of blocking, and (c) WAITS up to wait_s for
    the single-flight build lock (off the request thread) so a real build finishes under load instead of giving up. When
    the pool stays saturated past the budget it returns no current copy, so the caller falls back to the store snapshot.
    Returns (payload, rebuilt, built_ts): payload is (data, is_list, tag) ONLY
    when it is the CURRENT-version copy (freshly built here, or a current copy another thread just built); rebuilt is
    True only when THIS call ran _build; built_ts is the entry's ORIGINAL build second (so the caller never relabels an
    old copy as new). (None, False, None) when only a PREVIOUS copy or no copy is available. Crucially it does NOT re-read
    _version() after the build, so a swap_gen bump DURING the build never discards the completed build. Does NOT touch
    _cached, so every non-WS43 caller is byte-identical. Background worker only; never raises."""
    path = "/api/swaps"
    ws44 = _ws44()
    now = time.time(); ver = _version()
    with _rc_lock:
        hit = _rc.get(path)
        if hit and hit[1] == ver and now - hit[0] < CACHE_TTL and hit[2] and hit[2][1]:
            if ws44: _ws44_record("adopted_rc")
            return hit[2], False, hit[0]   # a current-version copy already exists: publish it with its ORIGINAL ts, no rebuild
        adopt_hit = None
        if ws44 and hit and hit[2] and hit[2][1] and now - hit[0] < CACHE_TTL:
            # WS44 item 2: the FULL version moved (a book poll bumped swap_gen) but the ROW version is unchanged, so this
            # cached enriched copy still reflects the current rows. Adopt it with its ORIGINAL built_ts (never relabel old
            # as new) rather than rebuild under a saturated pool. Tied to the entry's built_ts so a copy some other path
            # built (whose row version we did not record) is never wrongly adopted.
            with _WS44_ADOPT_LOCK:
                a_ts, a_rv = _WS44_ADOPT["ts"], _WS44_ADOPT["rowver"]
            if a_ts == hit[0] and a_rv is not None and a_rv == _ws41_safe_version():
                adopt_hit = hit
        if adopt_hit is not None:
            _ws44_record("adopted_rc")
            return adopt_hit[2], False, adopt_hit[0]
        lk = _rc_build.setdefault(path, threading.Lock())
    got = lk.acquire(timeout=max(0.0, wait_s))   # MUST-FIX 3: bounded WAIT on the build lock, not a non-blocking give-up
    if not got:
        if ws44: _ws44_record("lock_timeout")
        return None, False, None
    try:
        with _rc_lock:
            hit = _rc.get(path)
            if hit and hit[1] == ver and time.time() - hit[0] < CACHE_TTL and hit[2] and hit[2][1]:
                if ws44: _ws44_record("adopted_rc")
                return hit[2], False, hit[0]   # another thread rebuilt the current version while we waited: publish it with its ts
        bg = getattr(H, "analytics_background", None)
        if bg:
            try: bg()        # MUST-FIX 3: mark this worker background so its heavy reads are capped to ONE heavy slot (it does not avoid the request pool)
            except Exception: pass
        afast = getattr(H, "analytics_fast", None)
        abusy = getattr(H, "AnalyticsBusy", None) or ()
        _t0 = time.monotonic()
        _prev_dl = getattr(_WS44_UP, "deadline", None); _prev_sp = getattr(_WS44_UP, "spent", None)
        if ws44:
            # WS44 item 3: bound the on-demand upstream reads inside this background enriched build to a wall-clock budget,
            # shared by _apply_explorer and _apply_v2_reservation. Once it elapses they start no new read (fail closed on
            # uncached v2 takeable) and the build publishes from whatever landed. Add NO new minepoa requests.
            _WS44_UP.deadline = time.monotonic() + _ws44_upstream_budget_s(); _WS44_UP.spent = 0.0
        try:
            # MUST-FIX 3 (re-review): bound the build end to end. Background mode alone leaves analytics.cached doing an
            # UNBOUNDED _bg_heavy + _heavy acquire, so AnalyticsBusy was unreachable and the worker blocked for as long as
            # the request pool stayed saturated (holding _rc_build, so the store fallback never ran). Wrapping _build in
            # analytics_fast(wait_s) bounds BOTH waits, so a saturated pool raises AnalyticsBusy within the budget and the
            # caller falls back to the store copy instead of blocking.
            with (afast(wait_s) if afast else contextlib.nullcontext()):
                data, is_list = _build(path)
        except abusy:
            if ws44: _ws44_record("analytics_busy")
            return None, False, None   # pool saturated past the budget: the caller falls back to the store copy instead of blocking
        except Exception as e:
            with _rc_lock:
                if _rc.get(path) is None:
                    _rc_build.pop(path, None)   # an unknown-id build must not leave its lock behind (mirrors _cached)
            if ws44:
                # WS44 item 4: never swallow an unexpected build exception silently; record it and log the class + message
                # (class name only in the counter, no secrets) rate-limited.
                _ws44_record("exception", err=type(e).__name__)
                _ws44_log("WS44 enriched swaps rebuild raised %s: %s" % (type(e).__name__, e))
            return None, False, None
        finally:
            if ws44:
                up_ms = (getattr(_WS44_UP, "spent", 0.0) or 0.0) * 1000.0
                _WS44_UP.deadline = _prev_dl; _WS44_UP.spent = _prev_sp
                _WS44_UP._up_ms = up_ms   # carried out to the built_fresh record below
        tag = 'W/"' + hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:20] + '"'
        built_ts = time.time()
        with _rc_lock:
            _rc_store(path, (built_ts, ver, (data, is_list, tag)))   # stored under the version read at entry; a swap_gen bump during the build does not discard it
        if ws44:
            with _WS44_ADOPT_LOCK:
                _WS44_ADOPT["ts"] = built_ts; _WS44_ADOPT["rowver"] = _ws41_safe_version()
            _ws44_record("built_fresh", build_ms=(time.monotonic() - _t0) * 1000.0,
                         upstream_ms=getattr(_WS44_UP, "_up_ms", None))
        return (data, is_list, tag), True, built_ts
    finally:
        lk.release()

def _ws43_build_fresh_snapshot():
    """WS43 MUST-FIX 2 + 3 (flag on; WS41 on): the HONEST enriched refresh. Publish the enriched full list ONLY when a
    CURRENT-version copy is in hand (freshly built here, or one another thread just built), stamped with that copy's
    ORIGINAL build second (never ts=now for an old copy, so a 25 s-old cache hit is not relabelled as 30 s-fresh). The
    single background worker waits boundedly on the build lock and runs its analytics reads as background work under a
    bounded fast budget, so under heavy request load it either completes a real build or, when the pool stays saturated
    past the budget, falls back WITHIN the budget to a store-built STALE snapshot (so new offers and current timestamps
    still appear and the refresh flag clears) instead of blocking. Logs a skipped rebuild rate-limited. Background only;
    never raises."""
    ws44 = _ws44()
    ver = _ws41_safe_version()   # round 2 M2 ordering: read the row version BEFORE the build so evidence landing during it invalidates this snapshot
    payload, rebuilt, built_ts = _ws43_rebuild_list(_WS43_BG_WAIT_S)
    if payload is None or not payload[1]:
        _ws43_log("WS43 enriched swaps refresh could not rebuild (build lock held or analytics busy); serving from the local store")
        if ws44: _ws44_record("store_fallback")
        _ws43_store_fallback()
        return ws41_snapshot()
    data = payload[0]
    now = time.time()
    rows = [S.effective(dict(r), now) for r in data]   # mirror api(): honour expiry on this copy
    rows = S.project_rows(rows)                         # settle fills from durable evidence before serialize (never open once filled)
    if _r17():
        r17_fill_fields(rows)
    # MUST-FIX 2: stamp the snapshot with the copy's ORIGINAL build second, not now, so a found (not freshly built) copy
    # keeps its true age and goes stale on schedule instead of looking brand-new.
    snap = _ws41_publish(rows, enriched=True, source="live", ver=ver, ts=built_ts)
    if ws44:
        # WS44 item 4: if a fill/cancel moved the row version DURING the build, this snapshot is already behind. Keep
        # today's safe behavior (ws41_serve_rows serves stale + store-rebuilds on the version mismatch) AND arrange ONE
        # immediate follow-up enriched refresh (at most once per cadence) so the list does not stay in store mode.
        if _ws41_safe_version() != ver:
            _ws44_record("invalidated_after_publish")
            _ws44_followup(now)
    return snap

def _ws43_open_read(now=None):
    """WS43 items 3 and 4 (flag on; WS41 on): ONE bounded, memoized (~_WS43_OPEN_TTL s) LOCAL read of the currently-open
    store offers. Returns ({offer_id: last_open_seen}, frozenset(open_offer_ids)); open = stored status 'open' and not
    past expires_ts at now (store.effective's open rule). Used to overlay the current last_open_seen onto served open
    rows and to detect an open offer the snapshot lacks. Memoized so repeated serves share one read; no heavy slot, no
    upstream read; returns ({}, frozenset()) on a read error so the caller serves the snapshot unchanged."""
    now = time.time() if now is None else now
    with _WS43_OPEN_LOCK:
        if _WS43_OPEN["los"] is not None and now - _WS43_OPEN["ts"] < _WS43_OPEN_TTL:
            return _WS43_OPEN["los"], _WS43_OPEN["ids"]
    los, ids = {}, set()
    try:
        for r in H.q("SELECT offer_id, last_open_seen FROM swaps WHERE status='open' "
                     "AND (expires_ts IS NULL OR expires_ts > ?)", (int(now),)):
            oid = r.get("offer_id")
            if not oid:
                continue
            ids.add(oid)
            v = r.get("last_open_seen")
            if v is not None:
                los[oid] = v
    except Exception:
        return {}, frozenset()
    ids = frozenset(ids)
    with _WS43_OPEN_LOCK:
        _WS43_OPEN.update(ts=now, los=los, ids=ids)
    return los, ids

def _ws43_los_overlay(rows, now=None, hidden=None):
    """WS43 items 3 and 4 (flag on; WS41 on): a read-only, serve-time overlay so a served OPEN row carries the CURRENT
    stored last_open_seen (which the WS41 row version deliberately excludes, so a book poll that only bumped it never
    rebuilds), and so a snapshot that LACKS an open offer the store holds is caught. `hidden` is the set of open offer ids
    the snapshot INTENTIONALLY dropped (v1 offers while v1 is off, from _ws41_publish); those are not treated as missing
    (MUST-FIX 1), so an open v1 offer under v1_off does not mark every response stale. Never moves last_open_seen backward.
    Copies a row before mutating it; never mutates the shared snapshot rows. One memoized local read (open rows only),
    no heavy slot, no upstream read. Returns (rows, changed, missing). On no open rows / empty store / a read error the
    rows are returned unchanged (changed False)."""
    now = time.time() if now is None else now
    hidden = hidden or frozenset()
    los, ids = _ws43_open_read(now)
    present = {r.get("offer_id") for r in rows if isinstance(r, dict) and r.get("offer_id")} if rows else set()
    missing = any(i not in present and i not in hidden for i in ids)   # a deliberately-hidden v1 offer is NOT missing
    if not rows or not los:
        return rows, False, missing
    changed = False
    out = []
    for r in rows:
        if isinstance(r, dict) and r.get("status") == "open":
            oid = r.get("offer_id")
            v = los.get(oid)
            cur = r.get("last_open_seen")
            if v is not None and (cur is None or v > cur):   # never move the value backward
                r = dict(r); r["last_open_seen"] = v; changed = True
        out.append(r)
    return out, changed, missing

def _ws43_serve_augment(rows, body, etag, stale, now, hidden=None):
    """WS43 items 3 and 4 (flag on; WS41 on): on the request path, overlay the current stored last_open_seen onto served
    open rows and, when the store holds an open offer the snapshot lacks (excluding the intentionally-hidden v1 ids), kick
    the background refresh (bypassing the CACHE_TTL cooldown, reusing the ONE refresh worker) and mark the response stale
    until it catches up. NONBLOCKING fix: a last_open_seen-only overlay onto an otherwise-fresh snapshot does NOT force
    stale (the ~60 s book poll must not mark healthy responses stale and disable edge caching); only a missing offer (or an
    already-stale snapshot) carries X-Stale. No heavy slot, no rebuild, no upstream read here. Returns (rows, body, etag,
    stale)."""
    try:
        ov, changed, missing = _ws43_los_overlay(rows, now, hidden)
    except Exception:
        return rows, body, etag, stale
    if changed:
        rows = ov
        body = json.dumps(rows, default=str)   # the overlay moved last_open_seen: reserialize, but keep the freshness unchanged
        etag = _ws41_etag(body)
    if missing:
        stale = True
        _ws43_kick_refresh_now(now)   # a new open offer the snapshot lacks: refresh in the background, serve stale until it catches up
    return rows, body, etag, stale

def _ws43_kick_refresh_now(now=None):
    """WS43 items 4 and 5: the snapshot lacks an open offer the store holds, so it must NOT keep being presented as
    current. Drop the ~1 s row-version cache so the very next serve recomputes the row version (which the new offer moves)
    and the existing WS41 invalid path rebuilds from the local store, and bypass the CACHE_TTL cooldown to kick the ONE
    background enriched refresh (single flight, reusing _WS41_REFRESH). No new thread beyond the one in flight, no request
    slot. Never raises."""
    now = time.time() if now is None else now
    try:
        with _WS41_VER_LOCK:
            _WS41_VER["ts"] = 0.0; _WS41_VER["v"] = None   # so the next serve re-reads the row version and sees the new offer
        with _WS41_REFRESH_LOCK:
            _WS41_REFRESH["last"] = 0.0
        ws41_kick_refresh(now)
    except Exception:
        pass

# ============================ WS44 (flag on AND WS43 on AND WS41 on): let the enriched rebuild complete under load =====
# At 31caa0cc, with WS41+WS43 on, GET /api/v1/swaps served 100% stale store copies because enrich() called the host's
# epoch_of_ts per filled row (~384/build) and epoch_of_ts goes through analytics.epoch_rows_all()/epoch_rows(), which
# acquire _bg_heavy (cap 1) + _heavy (cap 2). Under saturation every filled row blocked for the full analytics wait while
# holding _rc_build["/api/swaps"], so the single-flight refresh and the /swaps page warmer (swapclient.offers ->
# _cached) both timed out and fell back to the store. WS44, behind POASCAN_WS44_ENRICHED_REBUILD (exact "1") and only when
# WS41+WS43 are also on: (1) a LIGHT once-per-build epoch index read solely from epochs_raw() so enrich acquires ZERO
# heavy slots; (2) the /swaps page warmer SHARES the one build instead of starting its own, and _ws43_rebuild_list adopts
# an already-fresh _rc copy whose ROW version matches even when a book poll moved swap_gen; (3) a bounded upstream
# wall-clock budget inside the bg build, reservation reads first and rotated; (4) honest freshness plus a single
# follow-up refresh when the version moved mid-build and no silent exception swallow; (5) cheap in-memory counters; (6)
# the request path stays free of heavy slots / rebuilds / upstream reads and the bg refresh stays single-flight. Off by
# default none of this is reached and every response, header, status code and the boot order stay byte-identical.
_log44 = logging.getLogger("swap.ws44")
_WS44_UP = threading.local()   # per-build upstream wall-clock deadline (monotonic) + spent accumulator; set ONLY inside a WS44 bg enriched build
_WS44_ADOPT = {"ts": 0.0, "rowver": None}   # the row version of the last real enriched _rc build, tied to its built_ts (Part 2 adoption)
_WS44_ADOPT_LOCK = threading.Lock()
_WS44_FOLLOWUP = {"last": 0.0, "pending": False}   # rate-limit (last) the ONE follow-up refresh, and a pending flag the refresh worker's finally consumes AFTER it clears running (Part 4)
_WS44_FOLLOWUP_LOCK = threading.Lock()
_WS44_PAGE_WAIT_S = max(0.0, float(os.environ.get("POASCAN_WS44_PAGE_WAIT_S", "2.0") or "2.0"))   # the /swaps page warmer waits this long for the shared build
_WS44_POLL_S = 0.05
_WS44_LOG = {"last": 0.0}
_WS44_LOG_LOCK = threading.Lock()
_WS44_LOG_TTL = 30.0
_WS44_STATS_LOCK = threading.Lock()
_WS44_STATS = {"built_fresh": 0, "adopted_rc": 0, "lock_timeout": 0, "analytics_busy": 0, "exception": 0,
               "store_fallback": 0, "invalidated_after_publish": 0, "last_build_ms": None, "max_build_ms": None,
               "last_upstream_ms": None, "last_outcome": None, "last_outcome_ts": None, "last_err": None}

def _ws44():
    """WS44: whether the enriched-rebuild-under-load work is on, via the host hook, AND only when WS43 (hence WS41) is
    also on (the WS44 work lives entirely inside the WS43 freshness path). A host without the hook, or WS43 off, reads
    off, so the light epoch index, the shared-build page path, the upstream budget, the follow-up refresh and the ws44
    counters are all absent and every copy stays byte-identical to origin/main."""
    if not _ws43():
        return False
    f = getattr(H, "swap_ws44_enriched_rebuild_on", None)
    return bool(f()) if f else False

def _ws44_upstream_budget_s():
    """WS44 item 3: the total wall-clock budget for the on-demand upstream reads in one WS44 background enriched build
    (POASCAN_WS44_UPSTREAM_BUDGET_S, default 3.0 s). A non-positive or unparseable value reads as the 3.0 s default."""
    try:
        v = float(os.environ.get("POASCAN_WS44_UPSTREAM_BUDGET_S", "3.0") or "3.0")
    except ValueError:
        return 3.0
    return v if v > 0 else 3.0

def _ws44_up_over():
    """WS44 item 3: True only when a WS44 background enriched BUILD set an upstream wall-clock deadline and it has elapsed.
    The request path and every off-flag / non-WS44-build path never set the deadline, so this reads False there and the
    upstream readers behave byte-identically."""
    dl = getattr(_WS44_UP, "deadline", None)
    return dl is not None and time.monotonic() >= dl

def _ws44_up_add(dt):
    """WS44 item 5: accumulate upstream read time for the current WS44 build (no-op outside a WS44 build). Cheap."""
    cur = getattr(_WS44_UP, "spent", None)
    if cur is not None:
        _WS44_UP.spent = cur + dt

def _ws44_record(outcome, build_ms=None, upstream_ms=None, err=None):
    """WS44 item 5: bump the lock-protected in-memory counters (zero DB writes). err is an exception CLASS NAME only,
    never a message or secret. Never raises."""
    with _WS44_STATS_LOCK:
        if outcome in _WS44_STATS:
            _WS44_STATS[outcome] += 1
        _WS44_STATS["last_outcome"] = outcome
        _WS44_STATS["last_outcome_ts"] = time.time()
        if build_ms is not None:
            _WS44_STATS["last_build_ms"] = int(build_ms)
            if _WS44_STATS["max_build_ms"] is None or build_ms > _WS44_STATS["max_build_ms"]:
                _WS44_STATS["max_build_ms"] = int(build_ms)
        if upstream_ms is not None:
            _WS44_STATS["last_upstream_ms"] = int(upstream_ms)
        if err is not None:
            _WS44_STATS["last_err"] = str(err)[:64]

def ws44_stats():
    """WS44 item 5 (read-only, zero DB writes): a lock-protected copy of the WS44 counters plus the current snapshot
    state (snap_source / snap_enriched / snap_age_s). Safe whatever the flag; off-flag the counters stay at their initial
    zeros. The server surfaces this in guard telemetry and the rate-limited log line folds a compact summary."""
    with _WS44_STATS_LOCK:
        out = dict(_WS44_STATS)
    try:
        snap = ws41_snapshot()
    except Exception:
        snap = None
    if snap is not None:
        out["snap_source"] = snap.get("source")
        out["snap_enriched"] = bool(snap.get("enriched"))
        out["snap_age_s"] = max(0, int(time.time() - (snap.get("ts") or time.time())))
    else:
        out["snap_source"] = None; out["snap_enriched"] = False; out["snap_age_s"] = None
    return out

def _ws44_log(msg):
    """WS44 item 4: surface a swallowed/failed enriched refresh at a rate-limited WARNING (at most once per _WS44_LOG_TTL),
    folding a compact ws44_stats summary. Standard-library logging only (no host import, keeps the swap boundary clean).
    Never raises."""
    now = time.time()
    with _WS44_LOG_LOCK:
        if now - _WS44_LOG["last"] < _WS44_LOG_TTL:
            return
        _WS44_LOG["last"] = now
    try:
        s = ws44_stats()
        _log44.warning("%s | ws44 built_fresh=%s adopted=%s lock_timeout=%s busy=%s exc=%s store_fb=%s last_err=%s",
                       msg, s.get("built_fresh"), s.get("adopted_rc"), s.get("lock_timeout"), s.get("analytics_busy"),
                       s.get("exception"), s.get("store_fallback"), s.get("last_err"))
    except Exception:
        pass

def _ws44_strip_reservation(rows):
    """WS44 item 3: reservation ran at the TOP of the enriched build (before the settlement passes) so its bounded
    upstream reads get the budget first. A row that the settlement passes then moved off 'open' (or that is not v2) must
    not keep the reservation-only fields, which the non-WS44 order (reservation AFTER settlement) would never have added.
    Pop them so the output field set matches the original order. Pure; never raises."""
    for r in rows:
        if r.get("version") == 2 and r.get("status") == "open":
            continue
        for k in ("reservation_state", "reserved_until", "reservation_take_path", "takeable", "reservation_stale"):
            r.pop(k, None)

def _ws44_followup(now=None):
    """WS44 item 4: the row version moved DURING the enriched build, so the just-published snapshot is already behind.
    Keep today's safe behavior (ws41_serve_rows sees the version mismatch, serves stale and store-rebuilds) AND arrange
    ONE immediate follow-up enriched refresh, at most once per CACHE_TTL cadence. This runs INSIDE the refresh worker's
    try (via _ws43_build_fresh_snapshot), and the worker's finally sets _WS41_REFRESH['last']=time.time() AFTER us, which
    would clobber any cooldown clear we made here. So we only RECORD a pending follow-up (rate-limited); the worker's
    finally consumes it AFTER it clears running, clearing the cooldown and kicking the ONE single-flight refresh. The
    row-version cache is dropped now so the next serve recomputes it and sees the change. Never raises."""
    now = time.time() if now is None else now
    with _WS44_FOLLOWUP_LOCK:
        if now - _WS44_FOLLOWUP["last"] < CACHE_TTL:
            return
        _WS44_FOLLOWUP["last"] = now
        _WS44_FOLLOWUP["pending"] = True
    try:
        with _WS41_VER_LOCK:
            _WS41_VER["ts"] = 0.0; _WS41_VER["v"] = None
    except Exception:
        pass

def _ws44_followup_consume():
    """WS44 item 4: called from _ws41_refresh_worker's finally AFTER it clears running. When a follow-up is pending (the
    row version moved during the just-finished build, rate-limited once per cadence by _ws44_followup), clear the refresh
    cooldown and kick the ONE single-flight refresh so the list does not stay in store mode. No-op off-flag / no pending.
    Never raises."""
    if not _ws44():
        return
    with _WS44_FOLLOWUP_LOCK:
        pend = _WS44_FOLLOWUP.get("pending")
        _WS44_FOLLOWUP["pending"] = False
    if not pend:
        return
    try:
        with _WS41_REFRESH_LOCK:
            _WS41_REFRESH["last"] = 0.0   # the cadence cap was already enforced in _ws44_followup; allow the one kick now
        ws41_kick_refresh()
    except Exception:
        pass

def _ws44_peek_enriched(now):
    """WS44 item 2: a pure PEEK at a fresh enriched /api/swaps copy already in _rc (no build, no slot). The copy is
    accepted when it is under CACHE_TTL AND either its full version matches _version() OR (a book poll moved swap_gen
    but not the rows) the WS44 adopt row version recorded for THIS entry still matches _ws41_safe_version() -- so a
    routine book poll does not force the page warmer to spin the full wait. S.effective honours read-time expiry, then
    _ws41_overlay projects durable fills and re-reads the current terminal status so a filled or cancelled offer is NEVER
    returned open. None when no acceptable copy exists."""
    ver = _version()
    with _rc_lock:
        hit = _rc.get("/api/swaps")
    if not (hit and hit[2] and hit[2][1] and now - hit[0] < CACHE_TTL):
        return None
    if hit[1] != ver:
        with _WS44_ADOPT_LOCK:
            a_ts, a_rv = _WS44_ADOPT["ts"], _WS44_ADOPT["rowver"]
        if not (a_ts == hit[0] and a_rv is not None and a_rv == _ws41_safe_version()):
            return None
    rows = [S.effective(dict(r), now) for r in hit[2][0]]
    rows, _ = _ws41_overlay(rows, now)   # project durable fills + re-read terminal status: never serve filled/cancelled as open
    if _r17():
        r17_fill_fields(rows)
    return rows

def _ws44_last_enriched(now):
    """WS44 item 2: the LAST enriched /api/swaps copy in _rc, even when its version has moved on (a book poll), so the
    page never falls back to a store copy where it had enriched rows before. _rc only ever holds enriched copies (store
    snapshots live in _WS41_SNAP, not _rc). S.effective then _ws41_overlay (durable fills + terminal re-read), so a
    cancelled or filled offer is never returned open. None when _rc never held an enriched copy."""
    with _rc_lock:
        hit = _rc.get("/api/swaps")
    if not (hit and hit[2] and hit[2][1]):
        return None
    rows = [S.effective(dict(r), now) for r in hit[2][0]]
    rows, _ = _ws41_overlay(rows, now)
    if _r17():
        r17_fill_fields(rows)
    return rows

def ws44_page_offers(now=None):
    """WS44 item 2 (None when the flag is off -> the caller keeps its normal path, byte-identical): the full enriched
    /api/swaps rows for the /swaps page warmer (swaprefund.page -> swapclient.offers), SHARED with the one WS44 build
    instead of starting a competing _cached('/api/swaps') build that holds _rc_build while enrich stalls. Prefers a fresh
    current-version enriched copy already in _rc (a pure peek, no build, no slot); else kicks the ONE shared background
    refresh and waits a bounded time for it; else serves the LAST enriched copy (never a store copy where enriched rows
    existed); and only when no enriched copy was ever built falls back to the local store rows. The page shows the SAME
    rows it shows today (same post-processing api('/api/swaps') applies). Local only; never raises."""
    if not _ws44():
        return None
    now = time.time() if now is None else now
    try:
        rows = _ws44_peek_enriched(now)
        if rows is not None:
            return rows
        _ws43_kick_refresh_now(now)   # share the ONE single-flight bg refresh; never build on this (page) thread
        deadline = time.monotonic() + _WS44_PAGE_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(_WS44_POLL_S)
            rows = _ws44_peek_enriched(now)
            if rows is not None:
                return rows
        rows = _ws44_last_enriched(now)
        if rows is not None:
            return rows
        return _ws41_store_rows(now)
    except Exception:
        return None

# ============================ WS45 (flag on AND WS44 AND WS43 AND WS41 on only): reservation checks OUT of the rebuild ==
# origin/main (2c3a103a) ran the on-demand v2 reservation reads INSIDE the enriched /api/swaps rebuild (_apply_v2_reservation
# in enrich()), so a slow or timing-out minepoa intents read stretched a local 1.0-1.2 s build to 3.6-19.7 s and dropped
# X-Stale:false below 70% under load. WS45, behind POASCAN_WS45_RESERVATION_CHECKS (exact "1") and only when WS41+WS43+WS44
# are also on: (1) enrich() stops fetching reservation intents during the build (local build only); (2) a dedicated,
# bounded background refresher (at most POASCAN_WS45_RESV_WORKERS fetch workers + 1 scheduler, a global RPM token bucket,
# per-offer min interval, demand gating, fair non-dust-first rotation and a 429 / consecutive-error backoff brake) keeps
# the existing _V2_INTENTS cache warm through the host hooks; (3) a STRICT fail-closed serve-time overlay re-decides every
# open v2 row's takeable from the cached read's own TTL (never emitting takeable:true for a read >= V2_INTENTS_TTL_S old);
# (4) the boot AnalyticsBusy close-index read propagates to the store fallback; (5) live in-memory counters plus a
# slot-exempt GET /api/v1/swaps/diagnostics. Off by default none of this is reached: enrich() reads reservation inline
# exactly as WS44 does, no refresher thread starts, the diagnostics route 404s and every copy, header, status code, thread
# count and boot order stay byte-identical to origin/main.
_log45 = logging.getLogger("swap.ws45")
_V2_INTENTS_TTL_S = 20   # mirror of host_poascan.V2_INTENTS_TTL_S for the serve-time strict check; read via getattr(H, ...) with this as the fallback

def _ws45():
    """WS45: whether the reservation-checks-out-of-the-rebuild work is on, via the host hook, AND only when WS44 (hence
    WS43 and WS41) is also on (the WS45 work lives entirely inside the WS44 enriched-rebuild path). A host without the
    hook, or WS44 off, reads off, so the decoupled build, the refresher threads, the serve-time overlay, the AnalyticsBusy
    boot fix and the ws45 counters/route are all absent and every copy stays byte-identical to origin/main."""
    if not _ws44():
        return False
    f = getattr(H, "swap_ws45_reservation_checks_on", None)
    return bool(f()) if f else False

# ---- config readers (env, clamped; the defaults are the prod values) ----
def _ws45_resv_workers():
    try: v = int(float(os.environ.get("POASCAN_WS45_RESV_WORKERS", "2") or "2"))
    except ValueError: v = 2
    return max(1, min(4, v))

def _ws45_resv_timeout_s():
    try: v = float(os.environ.get("POASCAN_WS45_RESV_TIMEOUT_S", "2.5") or "2.5")
    except ValueError: v = 2.5
    return max(0.5, min(5.0, v))

def _ws45_resv_rpm():
    try: v = float(os.environ.get("POASCAN_WS45_RESV_RPM", "30") or "30")
    except ValueError: v = 30.0
    return max(1.0, min(50.0, v))

def _ws45_resv_refresh_s():
    try: v = float(os.environ.get("POASCAN_WS45_RESV_REFRESH_S", "15.0") or "15.0")
    except ValueError: v = 15.0
    return max(10.0, v)   # hard floor >= 10 s so the per-offer read rate can never exceed 6 reads/min/offer

def _ws45_demand_window_s():
    try: v = float(os.environ.get("POASCAN_WS45_RESV_DEMAND_S", "120") or "120")
    except ValueError: v = 120.0
    return max(1.0, v)

_WS45_RESV_BURST = 6   # token-bucket burst
_WS45_RESV_TICK = 0.5  # scheduler tick
_WS45_RESV_WALL_MARGIN = 0.25   # must-fix 6: the hard wall-clock cap is the per-read timeout + this, so a worker returns within ~timeout even when the upstream read hangs

# ---- counters (lock-protected, zero DB) ----
_WS45_STATS_LOCK = threading.Lock()
_WS45_STATS = {"resv_ok": 0, "resv_timeout": 0, "resv_err": 0, "resv_429": 0, "resv_rate_limited": 0,
               "resv_last_ms": None, "resv_max_ms": None, "resv_open_v2_count": 0, "resv_fresh_count": 0,
               "resv_stale_count": 0, "resv_last_ok_ts": None, "resv_last_err_ts": None, "resv_last_err": None}

# ---- demand gate / overlay memo / refresher runtime ----
_WS45_DEMAND = {"last": 0.0}
_WS45_DEMAND_LOCK = threading.Lock()
_WS45_OV_MEMO = {"key": None, "rows": None, "body": None, "etag": None}
_WS45_OV_MEMO_LOCK = threading.Lock()
_WS45_RT_LOCK = threading.Lock()
_WS45_RT = {"threads": [], "stop": None, "queue": None, "running": False}
_WS45_SCHED_LOCK = threading.Lock()
_WS45_LAST_ATTEMPT = {}
_WS45_LAST_SUCCESS = {}
_WS45_TB_LOCK = threading.Lock()
_WS45_TB = {"tokens": float(_WS45_RESV_BURST), "ts": 0.0}
_WS45_BACKOFF_LOCK = threading.Lock()
_WS45_BACKOFF = {"until": 0.0, "level": 0, "consec": 0}
_WS45_INFLIGHT_LOCK = threading.Lock()
_WS45_INFLIGHT = {"n": 0, "max": 0}
_WS45_HELPERS_LOCK = threading.Lock()   # must-fix B1: live ws45-resv-fetch helper threads INCLUDING orphans (a thread decrements in its own finally when it truly ends, so an orphan is counted until the upstream read returns)
_WS45_HELPERS = {"n": 0, "max": 0}

def _ws45_ttl_s():
    return getattr(H, "V2_INTENTS_TTL_S", _V2_INTENTS_TTL_S)

def _ws45_bump(key, n=1):
    with _WS45_STATS_LOCK:
        if key in _WS45_STATS and isinstance(_WS45_STATS[key], (int, float)):
            _WS45_STATS[key] = (_WS45_STATS[key] or 0) + n

def _ws45_note_demand(now=None):
    """WS45 item 2: record that a swaps list or detail read just arrived, so the refresher stays warm; outside the demand
    window it idles. Uses monotonic (the scheduler compares monotonic), so it is immune to a wall-clock step. Never raises."""
    try:
        with _WS45_DEMAND_LOCK:
            _WS45_DEMAND["last"] = time.monotonic()
    except Exception:
        pass

def ws45_note_demand():
    """WS45 must-fix 5 (public): the server's EXTERNAL /api/v1/swaps list and /api/v1/swaps/<id> detail HTTP handlers call
    this (and ONLY they do) to record live demand, so the refresher runs while real reads arrive and idles otherwise. A
    background warmer / rebuild must never call it (that would hold the 120 s demand gate open and block idle shutdown).
    No-op off-flag. Never raises."""
    if _ws45():
        _ws45_note_demand()

def ws45_cache_control_cap(rows, now=None):
    """WS45 must-fix 3 (public): the capped Cache-Control a swap response must use when it carries any OPEN v2 row with
    takeable:true, so an edge or browser copy cannot outlive the reservation read's 20 s TTL. Returns
    'public, max-age=N, s-maxage=N, stale-while-revalidate=0, stale-if-error=0' (N = floor of the smallest remaining TTL
    across the served takeable rows) when N > 0, 'no-store' when N <= 0, or None when no cap is needed (no takeable:true
    open v2 row) so the caller keeps its normal Cache-Control. The same string is used for CDN-Cache-Control. No-op
    off-flag (None). Never raises."""
    if not _ws45():
        return None
    try:
        rem = _ws45_min_remaining_ttl(rows, now)
    except Exception:
        return None
    if rem is None:
        return None
    n = int(math.floor(rem))
    if n <= 0:
        return "no-store"
    return "public, max-age=%d, s-maxage=%d, stale-while-revalidate=0, stale-if-error=0" % (n, n)

def _ws45_demand_active(now_mono):
    with _WS45_DEMAND_LOCK:
        last = _WS45_DEMAND["last"]
    return last > 0.0 and (now_mono - last) < _ws45_demand_window_s()

def _ws45_min_remaining_ttl(rows, now=None):
    """WS45 must-fix 3: the smallest remaining reservation-read TTL (seconds) across the served OPEN v2 rows that carry
    takeable:true, i.e. min(V2_INTENTS_TTL_S - (now - fetched_at)) over those rows' cached reads. Used by the server to cap
    Cache-Control / CDN-Cache-Control so an edge or browser copy of a takeable:true row cannot outlive its 20 s read.
    Returns None when no served open v2 row is takeable:true (no cap needed). Pure peek; never raises."""
    if not rows:
        return None
    now = time.time() if now is None else now
    peek = getattr(H, "swap_v2_intents_cached_entry", None)
    ttl = _ws45_ttl_s()
    out = None
    for r in rows:
        if not (isinstance(r, dict) and r.get("version") == 2 and r.get("status") == "open" and r.get("takeable") is True):
            continue
        rem = 0.0   # a takeable:true row with no cached entry should not be cached at all (fail-closed on the edge too)
        if peek is not None:
            try:
                e = peek(r.get("offer_id"), now)
            except Exception:
                e = None
            if e is not None:
                try:
                    fa = e[0]
                    if isinstance(fa, (int, float)):
                        rem = ttl - (now - fa)
                except Exception:
                    rem = 0.0
        if out is None or rem < out:
            out = rem
    return out

def _ws45_resv_next_flip(rows, now):
    """WS45 must-fix 3: the earliest moment an open v2 row's reservation decision can change (fetched_at + V2_INTENTS_TTL_S)
    across the projected rows that have a cached read, folded into prepaged_next_flip so POASCAN_SWAP_PREPAGE / the
    response-bytes cache cannot serve a cached takeable:true past its 20 s TTL. Returns None when nothing applies. Pure
    peek; never raises."""
    if not rows:
        return None
    peek = getattr(H, "swap_v2_intents_cached_entry", None)
    if peek is None:
        return None
    ttl = _ws45_ttl_s()
    nf = None
    for r in rows:
        if not (isinstance(r, dict) and r.get("version") == 2 and r.get("status") == "open"):
            continue
        try:
            e = peek(r.get("offer_id"), now)
        except Exception:
            e = None
        if e is not None:
            try:
                fa = e[0]
                if isinstance(fa, (int, float)):
                    exp = fa + ttl
                    if exp > now and (nf is None or exp < nf):
                        nf = exp
            except Exception:
                pass
    return nf

def _ws45_resv_decide(r, now):
    """WS45 item 3 (pure-ish, mutates r in place): the STRICT fail-closed serve-time reservation decision for ONE open v2
    row. Drops any stale reservation_state / reserved_until / reservation_take_path, then, ONLY when a cached intents read
    strictly under V2_INTENTS_TTL_S exists and the pure field math decides a boolean takeable, applies the fresh fields
    (takeable + held reservation_state / reserved_until / reservation_take_path, reservation_stale:False). Otherwise (no
    cached entry, the entry is >= TTL old, or the chain/expiry cannot decide a boolean) it FAILS CLOSED: takeable:False,
    reservation_stale:True. Reads the cached entry's OWN fetched_at (H.swap_v2_intents_cached_entry), so a takeable:true can
    never outlive its 20 s read even on a 21-30 s-old or last-good snapshot. Returns a small signature tuple for memoizing
    the overlaid body. Never raises."""
    for k in ("reservation_state", "reserved_until", "reservation_take_path"):
        r.pop(k, None)
    decided = False
    peek = getattr(H, "swap_v2_intents_cached_entry", None)
    fields = getattr(H, "swap_v2_reservation_fields", None)
    ttl = _ws45_ttl_s()
    if peek is not None and fields is not None:
        try:
            entry = peek(r.get("offer_id"), now)
        except Exception:
            entry = None
        if entry is not None:
            try:
                fetched_at, intents = entry
            except Exception:
                fetched_at, intents = None, None
            if isinstance(fetched_at, (int, float)) and (now - fetched_at) < ttl:
                try:
                    f = fields(intents, r.get("chain"), r.get("expires_ts"), now)
                except Exception:
                    f = None
                if isinstance(f, dict) and isinstance(f.get("takeable"), bool):
                    r.update(f)
                    r["reservation_stale"] = False
                    decided = True
    if not decided:
        r["takeable"] = False
        r["reservation_stale"] = True
    return (r.get("offer_id"), r.get("takeable"), r.get("reservation_state"), r.get("reserved_until"),
            r.get("reservation_take_path"), r.get("reservation_stale"))

def _ws45_resv_overlay(rows, now=None):
    """WS45 item 3: copy and re-decide every OPEN v2 row's reservation fields strictly (fail-closed) at serve time. The
    shared snapshot rows are NEVER mutated (a changed open v2 row is copied first). Returns (out_rows, changed, sig) where
    sig is a stable tuple of the per-row decisions, used to memoize the reserialized body so a 1500-row response is not
    rebuilt per request. Local only; never raises."""
    now = time.time() if now is None else now
    if not rows:
        return rows, False, ()
    out = []
    changed = False
    sig = []
    for r in rows:
        if isinstance(r, dict) and r.get("version") == 2 and r.get("status") == "open":
            rc = dict(r)
            sig.append(_ws45_resv_decide(rc, now))
            if rc != r:
                changed = True
            out.append(rc)
        else:
            out.append(r)
    return (out if changed else rows), changed, tuple(sig)

def _ws45_serve_overlay(rows, body, etag, now):
    """WS45 item 3 (list / filtered / paged serve path): apply the strict fail-closed reservation overlay to the rows
    ws41_serve_rows is about to return, reserializing the full body / ETag ONLY when a decision actually changed and
    memoizing the result by (incoming etag, decision signature) so an unchanged decision set never reserializes the full
    list. Does NOT touch freshness (a serve-time reservation overlay on a fresh snapshot stays not-stale, like the WS43
    last_open_seen overlay). Returns (rows, body, etag). Never raises."""
    try:
        ov, changed, sig = _ws45_resv_overlay(rows, now)
    except Exception:
        return rows, body, etag
    if not changed:
        return rows, body, etag
    key = (etag, sig)
    with _WS45_OV_MEMO_LOCK:
        if _WS45_OV_MEMO.get("key") == key and _WS45_OV_MEMO.get("body") is not None:
            return _WS45_OV_MEMO["rows"], _WS45_OV_MEMO["body"], _WS45_OV_MEMO["etag"]
    nbody = json.dumps(ov, default=str)
    netag = _ws41_etag(nbody)
    with _WS45_OV_MEMO_LOCK:
        _WS45_OV_MEMO.update(key=key, rows=ov, body=nbody, etag=netag)
    return ov, nbody, netag

# ---- the dedicated bounded reservation refresher (item 2) ----
def _ws45_tb_take():
    rpm = _ws45_resv_rpm(); rate = rpm / 60.0
    now = time.monotonic()
    with _WS45_TB_LOCK:
        if _WS45_TB["ts"] <= 0.0:
            _WS45_TB["ts"] = now
        el = now - _WS45_TB["ts"]; _WS45_TB["ts"] = now
        _WS45_TB["tokens"] = min(float(_WS45_RESV_BURST), _WS45_TB["tokens"] + el * rate)
        if _WS45_TB["tokens"] >= 1.0:
            _WS45_TB["tokens"] -= 1.0
            return True
        return False

def _ws45_tb_refund():
    with _WS45_TB_LOCK:
        _WS45_TB["tokens"] = min(float(_WS45_RESV_BURST), _WS45_TB["tokens"] + 1.0)

def _ws45_backoff_active(now_mono):
    with _WS45_BACKOFF_LOCK:
        return now_mono < _WS45_BACKOFF["until"]

def _ws45_engage_backoff(now_mono):
    with _WS45_BACKOFF_LOCK:
        _WS45_BACKOFF["level"] = min(_WS45_BACKOFF["level"] + 1, 4)
        delay = min(10.0 * (2 ** (_WS45_BACKOFF["level"] - 1)), 60.0)   # 10 -> 20 -> 40, cap 60
        _WS45_BACKOFF["until"] = now_mono + delay
        _WS45_BACKOFF["consec"] = 0

def _ws45_reset_backoff():
    with _WS45_BACKOFF_LOCK:
        _WS45_BACKOFF["until"] = 0.0; _WS45_BACKOFF["level"] = 0; _WS45_BACKOFF["consec"] = 0

def _ws45_open_v2_offers():
    try:
        snap = ws41_snapshot()
    except Exception:
        snap = None
    rows = (snap or {}).get("rows") or []
    out = []
    for r in rows:
        if isinstance(r, dict) and r.get("version") == 2 and r.get("status") == "open" and r.get("offer_id"):
            try: poa = float(r.get("poa") or 0)
            except (TypeError, ValueError): poa = 0.0
            out.append((r["offer_id"], poa))
    return out

def _ws45_refresh_order(offers, now_mono):
    refresh_s = _ws45_resv_refresh_s()
    warm_n = max(1, int(_ws45_resv_rpm() * refresh_s / 60.0))
    nondust = sorted([o for o in offers if o[1] >= _V2_RESV_DUST_POA], key=lambda o: o[1], reverse=True)
    dust = sorted([o for o in offers if o[1] < _V2_RESV_DUST_POA], key=lambda o: o[1], reverse=True)
    ranked = nondust + dust            # non-dust outrank dust; largest first within each tier
    warm = ranked[:warm_n]; rest = ranked[warm_n:]
    def due(oid):
        la = _WS45_LAST_ATTEMPT.get(oid)
        return la is None or (now_mono - la) >= refresh_s
    with _WS45_SCHED_LOCK:
        warm_due = [o[0] for o in warm if due(o[0])]
        rest_due = sorted([o[0] for o in rest if due(o[0])], key=lambda oid: _WS45_LAST_ATTEMPT.get(oid, 0.0))
    return warm_due + rest_due

def _ws45_update_cache_counts(offers):
    ttl = _ws45_ttl_s(); now = time.time()
    peek = getattr(H, "swap_v2_intents_cached_entry", None)
    fresh = 0
    if peek is not None:
        for oid, _poa in offers:
            try:
                e = peek(oid, now)
            except Exception:
                e = None
            if e is not None:
                try:
                    fa = e[0]
                    if isinstance(fa, (int, float)) and (now - fa) < ttl:
                        fresh += 1
                except Exception:
                    pass
    with _WS45_STATS_LOCK:
        _WS45_STATS["resv_open_v2_count"] = len(offers)
        _WS45_STATS["resv_fresh_count"] = fresh
        _WS45_STATS["resv_stale_count"] = max(0, len(offers) - fresh)

def _ws45_record_outcome(kind, ms):
    nowm = time.monotonic(); nowt = time.time()
    with _WS45_STATS_LOCK:
        if ms is not None:
            _WS45_STATS["resv_last_ms"] = int(ms)
            if _WS45_STATS["resv_max_ms"] is None or ms > _WS45_STATS["resv_max_ms"]:
                _WS45_STATS["resv_max_ms"] = int(ms)
    if kind == "ok":
        _ws45_bump("resv_ok")
        with _WS45_STATS_LOCK:
            _WS45_STATS["resv_last_ok_ts"] = nowt
        _ws45_reset_backoff()
        return
    # an error/timeout/429: record and drive the backoff brake
    if kind == "429":
        _ws45_bump("resv_429")
    elif kind == "timeout":
        _ws45_bump("resv_timeout")
    else:
        _ws45_bump("resv_err")
    with _WS45_STATS_LOCK:
        _WS45_STATS["resv_last_err_ts"] = nowt
        _WS45_STATS["resv_last_err"] = kind
    if kind == "429":
        _ws45_engage_backoff(nowm)   # 429: brake at once
        return
    with _WS45_BACKOFF_LOCK:
        _WS45_BACKOFF["consec"] += 1
        hit = _WS45_BACKOFF["consec"] >= 3
    if hit:
        _ws45_engage_backoff(nowm)

def _ws45_entry_fetched_at(oid):
    """WS45 must-fix 2: the cached entry's fetched_at for oid (None when no copy), through the pure host peek. Used to
    confirm a forced refresh ACTUALLY fetched (advanced fetched_at) before counting it resv_ok. Never raises."""
    peek = getattr(H, "swap_v2_intents_cached_entry", None)
    if peek is None:
        return None
    try:
        e = peek(oid, time.time())
    except Exception:
        return None
    if e is not None:
        try:
            return e[0]
        except Exception:
            return None
    return None

def _ws45_fetch_deadline(get, oid, t):
    """WS45 must-fix 6 + B1: run ONE forced reservation read under a HARD wall-clock deadline, so a hung upstream (a DNS /
    connect / TLS / read that ignores the per-read timeout) can never stall a worker past the deadline. The read runs on a
    short-lived daemon helper and is joined for at most t + _WS45_RESV_WALL_MARGIN seconds; if it is still running the
    worker returns AT ONCE and the orphan dies on its own per-read deadline (set to t).

    must-fix B1 (bound orphans): a lock-protected LIVE-HELPER counter caps outstanding helper threads at
    POASCAN_WS45_RESV_WORKERS INCLUDING orphans (a helper decrements in its OWN finally, when it truly ends, not when the
    worker gives up). When the cap is already reached the read is SKIPPED (status 'skip', counted resv_rate_limited, never
    resv_ok) instead of piling up a new thread, so total ws45-resv-fetch threads stay <= RESV_WORKERS. Returns
    (res, exc, status) where status is 'ok' (joined in time), 'wall' (deadline fired) or 'skip' (helper cap reached).
    Never raises on the worker's thread."""
    cap = _ws45_resv_workers()
    with _WS45_HELPERS_LOCK:
        if _WS45_HELPERS["n"] >= cap:
            return None, None, "skip"   # too many live helpers (orphans still running): do not spawn another
        _WS45_HELPERS["n"] += 1
        if _WS45_HELPERS["n"] > _WS45_HELPERS["max"]:
            _WS45_HELPERS["max"] = _WS45_HELPERS["n"]
    box = {}
    def _run():
        try:
            box["res"] = get(oid, timeout=t, force=True)   # force: actually fetch and refresh fetched_at before the 20 s TTL
        except Exception as e:
            box["exc"] = e
        finally:
            with _WS45_HELPERS_LOCK:
                _WS45_HELPERS["n"] -= 1   # decrement when the helper TRULY ends (so an orphan is counted until upstream returns)
    try:
        th = threading.Thread(target=_run, name="ws45-resv-fetch", daemon=True)
        th.start()
    except Exception:
        with _WS45_HELPERS_LOCK:
            _WS45_HELPERS["n"] -= 1
        return None, None, "skip"
    th.join(t + _WS45_RESV_WALL_MARGIN)
    if th.is_alive():
        return None, None, "wall"
    return box.get("res"), box.get("exc"), "ok"

def _ws45_do_refresh(oid):
    """One bounded reservation read for offer_id through the host hook, under a hard wall-clock deadline (must-fix 6) and
    forcing a real fetch (must-fix 2). Classifies the outcome (ok / timeout / 429 / error) to drive the counters and the
    backoff brake. resv_ok is recorded ONLY when a REAL fetch landed (the cached fetched_at actually advanced), so a
    within-TTL no-op can never be mistaken for a fresh read. At most POASCAN_WS45_RESV_WORKERS of these run at once (the
    worker pool); a hung read leaves at most one brief bounded orphan. Never raises."""
    get = getattr(H, "swap_v2_intents", None)
    if get is None:
        return
    t = _ws45_resv_timeout_s()
    STALE = getattr(H, "V2_INTENTS_STALE", None)
    LIMITED = getattr(H, "V2_INTENTS_LIMITED", None)
    before = _ws45_entry_fetched_at(oid)
    with _WS45_INFLIGHT_LOCK:
        _WS45_INFLIGHT["n"] += 1
        if _WS45_INFLIGHT["n"] > _WS45_INFLIGHT["max"]:
            _WS45_INFLIGHT["max"] = _WS45_INFLIGHT["n"]
    t0 = time.monotonic()
    res, exc, status = _ws45_fetch_deadline(get, oid, t)
    elapsed = time.monotonic() - t0
    with _WS45_INFLIGHT_LOCK:
        _WS45_INFLIGHT["n"] -= 1
    ms = elapsed * 1000.0
    if status == "skip":
        _ws45_bump("resv_rate_limited")   # the live-helper cap was reached: this refresh is skipped, never counted ok
        return
    if status == "wall":
        kind = "timeout"   # the hard wall-clock deadline fired: a hung upstream read
    elif exc is not None:
        cls = type(exc).__name__
        if "Limited" in cls or "429" in str(exc):
            kind = "429"
        elif elapsed >= t * 0.9:
            kind = "timeout"
        else:
            kind = "error"
    elif LIMITED is not None and res is LIMITED:
        kind = "429"
    elif elapsed >= t * 0.9 and (res is None or (STALE is not None and res is STALE)):
        kind = "timeout"   # a slow read that yielded no usable copy is an effective timeout
    elif (STALE is not None and res is STALE) or res is None:
        kind = "error"
    elif isinstance(res, (list, tuple)):
        after = _ws45_entry_fetched_at(oid)
        if after is not None and (before is None or after > before):
            kind = "ok"        # a REAL fetch landed (fetched_at advanced): a good read
            _ws45_mark_success(oid)
        else:
            kind = "error"     # a list returned but fetched_at did not advance (no real fetch): do not count resv_ok
    else:
        kind = "error"
    _ws45_record_outcome(kind, ms)

def _ws45_mark_attempt(oid, now_mono):
    with _WS45_SCHED_LOCK:
        _WS45_LAST_ATTEMPT[oid] = now_mono

def _ws45_mark_success(oid):
    with _WS45_SCHED_LOCK:
        _WS45_LAST_SUCCESS[oid] = time.monotonic()

def _ws45_resv_worker(stop, q):
    while not stop.is_set():
        try:
            oid = q.get(timeout=0.25)
        except queue.Empty:
            continue
        if oid is None:
            try: q.task_done()
            except Exception: pass
            break
        try:
            _ws45_do_refresh(oid)
        except Exception:
            pass
        finally:
            try: q.task_done()
            except Exception: pass

def _ws45_resv_scheduler(stop, q):
    while not stop.is_set():
        stop.wait(_WS45_RESV_TICK)
        if stop.is_set():
            break
        try:
            if not _ws45():
                continue
            now_mono = time.monotonic()
            if not _ws45_demand_active(now_mono):
                continue   # idle: no swaps list/detail read in the demand window, spend nothing
            offers = _ws45_open_v2_offers()
            _ws45_update_cache_counts(offers)
            if not offers:
                continue
            if _ws45_backoff_active(now_mono):
                continue   # braked after a 429 / consecutive errors
            for oid in _ws45_refresh_order(offers, now_mono):
                if stop.is_set() or _ws45_backoff_active(time.monotonic()):
                    break
                if not _ws45_tb_take():
                    _ws45_bump("resv_rate_limited")
                    break   # RPM budget spent for now
                try:
                    q.put_nowait(oid)
                except queue.Full:
                    _ws45_tb_refund()   # the worker pool is saturated; keep the token, try next tick (in-flight stays <= workers)
                    break
                _ws45_mark_attempt(oid, time.monotonic())
        except Exception:
            try: _log45.debug("ws45 scheduler tick error", exc_info=True)
            except Exception: pass

def _ws45_resv_start():
    """WS45 item 2: start the dedicated reservation refresher lazily (boot warm / first WS41 or WS43 serve), idempotent.
    A FIXED set of threads (POASCAN_WS45_RESV_WORKERS fetch workers + 1 scheduler); never a thread per tick. No-op when
    WS45 is off or the pool is already running. Import-safe: nothing starts a thread at import, only this call. Never raises."""
    if not _ws45():
        return
    try:
        with _WS45_RT_LOCK:
            if _WS45_RT["running"]:
                return
            stop = threading.Event()
            q = queue.Queue(maxsize=max(1, _ws45_resv_workers()))
            threads = [threading.Thread(target=_ws45_resv_worker, args=(stop, q), name="ws45-resv-worker-%d" % i, daemon=True)
                       for i in range(_ws45_resv_workers())]
            threads.append(threading.Thread(target=_ws45_resv_scheduler, args=(stop, q), name="ws45-resv-sched", daemon=True))
            with _WS45_TB_LOCK:
                _WS45_TB["tokens"] = float(_WS45_RESV_BURST); _WS45_TB["ts"] = time.monotonic()
            _WS45_RT.update(threads=threads, stop=stop, queue=q, running=True)
        for t in threads:
            t.start()
    except Exception:
        with _WS45_RT_LOCK:
            _WS45_RT.update(threads=[], stop=None, queue=None, running=False)

def _ws45_resv_stop():
    """Stop the refresher cleanly (tests via ws41_reset, and a flag flip). Signals the stop event, drains sentinels, and
    joins briefly so no ws45 thread survives a reset. No-op when nothing is running. Never raises."""
    try:
        with _WS45_RT_LOCK:
            rt = dict(_WS45_RT)
            _WS45_RT.update(threads=[], stop=None, queue=None, running=False)
        stop = rt.get("stop"); q = rt.get("queue"); threads = rt.get("threads") or []
        if stop is not None:
            stop.set()
        if q is not None:
            for _ in threads:
                try: q.put_nowait(None)
                except Exception: pass
        for t in threads:
            try: t.join(timeout=1.0)
            except Exception: pass
    except Exception:
        pass

def ws45_stats():
    """WS45 item 5 (read-only, zero DB, zero upstream): a lock-protected copy of the live reservation-refresher counters
    plus the live backoff / inflight / rpm-cap state. Safe whatever the flag; off-flag the counters stay at their initial
    zeros and no thread ever touched them. The server surfaces this in /api/status diagnostics and the slot-exempt
    /api/v1/swaps/diagnostics route, both only when WS45 is effective."""
    with _WS45_STATS_LOCK:
        out = dict(_WS45_STATS)
    with _WS45_BACKOFF_LOCK:
        out["resv_backoff_active"] = bool(time.monotonic() < _WS45_BACKOFF["until"])
    with _WS45_INFLIGHT_LOCK:
        out["resv_inflight"] = _WS45_INFLIGHT["n"]
    try:
        out["resv_rpm_cap"] = int(_ws45_resv_rpm())
    except Exception:
        out["resv_rpm_cap"] = None
    return out

def _ws45_reset():
    """Tests only (called from ws41_reset): stop the refresher and clear the counters / demand / memo / scheduler books, so
    each test starts from a clean, thread-free state. Inert when WS45 is off. Never raises."""
    _ws45_resv_stop()
    with _WS45_STATS_LOCK:
        for _k in ("resv_ok", "resv_timeout", "resv_err", "resv_429", "resv_rate_limited"):
            _WS45_STATS[_k] = 0
        for _k in ("resv_last_ms", "resv_max_ms", "resv_last_ok_ts", "resv_last_err_ts", "resv_last_err"):
            _WS45_STATS[_k] = None
        _WS45_STATS["resv_open_v2_count"] = 0; _WS45_STATS["resv_fresh_count"] = 0; _WS45_STATS["resv_stale_count"] = 0
    with _WS45_DEMAND_LOCK:
        _WS45_DEMAND["last"] = 0.0
    with _WS45_OV_MEMO_LOCK:
        _WS45_OV_MEMO.update(key=None, rows=None, body=None, etag=None)
    with _WS45_SCHED_LOCK:
        _WS45_LAST_ATTEMPT.clear(); _WS45_LAST_SUCCESS.clear()
    with _WS45_TB_LOCK:
        _WS45_TB["tokens"] = float(_WS45_RESV_BURST); _WS45_TB["ts"] = 0.0
    _ws45_reset_backoff()
    with _WS45_INFLIGHT_LOCK:
        _WS45_INFLIGHT["n"] = 0; _WS45_INFLIGHT["max"] = 0
    with _WS45_HELPERS_LOCK:
        _WS45_HELPERS["n"] = 0; _WS45_HELPERS["max"] = 0

def detail_lastgood_stale(oid, body_json):
    """WS33 item 3: True when a stored detail last-good copy must NOT be served because the stored offer row has moved on
    since the copy was built (the copy says one status, e.g. open, but the row is now filled or cancelled). A cheap
    single-row DB read of the current status, no enrich and no node read, compared with the copy's offer.status. On a
    parse error, a missing row, or when the statuses agree, returns False (serve as before). The caller gates this on the
    Round 12 flag, so off by default a detail last-good copy is served exactly as on 639fd3e6. Pure read."""
    try:
        data = json.loads(body_json)
        copy_status = (data.get("offer") or {}).get("status") if isinstance(data, dict) else None
    except Exception:
        return False
    if not isinstance(oid, str):
        return False
    try:
        row = S.offer(oid)
    except Exception:
        return False
    cur = row.get("status") if isinstance(row, dict) else None
    if cur is None or copy_status is None:
        return False
    return cur != copy_status


def _fresh_age(d):
    """The status copy may be up to CACHE_TTL s old: its age field is recomputed per request."""
    ok = H.fetch_log(C.SWAPS_EP).get("last_ok")
    if d.get("last_good_read_age_s") is None or not ok: return d
    return dict(d, last_good_read_age_s=int(time.time()) - int(ok))

ETAG_ROUTES = ("/api/swaps", "/api/swaps/price-history")   # list routes: unchanged data answers If-None-Match with 304

def api(path, qs):
    """(rows_or_obj, is_list) for a swap API path, or raises KeyError or MissingOffer.
    In-process /api/swaps/status is the local book and the POASwap flag, so open_offers is the live count.
    The HTTP request path does not use this: server.py serves the pinned clearance copy."""
    mi = INTENTS.match(path)
    if mi:
        # WS9 item 5 (POASCAN_SWAP_V2): per-offer v2 reservation intents. Handled OUTSIDE the cached build so the upstream
        # read never runs under _cached's analytics lock. Gated on a cheap LOCAL check (flag on, the offer exists, is open
        # and is v2) BEFORE any minepoa read, so an arbitrary 64-hex id from the public cannot fan out an upstream fetch.
        oid = mi.group(1).lower()
        on = getattr(H, "swap_v2_on", None)
        if not (on and on()):
            raise KeyError(path)                       # flag off: the route is absent (404), byte-identical
        r = S.offer(oid)
        if not r or r.get("status") != "open":
            raise MissingOffer(oid)                    # unknown or not open: 404, no upstream read
        body = S.offer_bodies([oid]).get(oid)
        ver = H.swap_v2_version(body)[0] if body else 1
        if ver != 2:
            raise MissingOffer(oid)                    # not a confirmed v2 offer: 404, no upstream read
        rows = H.swap_v2_intents(oid)                  # the host's own cache + rate-limited client, NOT under the analytics lock
        if rows is None:
            raise MissingOffer(oid)
        return {"offer": oid, "intents": rows}, False
    data, is_list, _ = _cached(path)
    if path == "/api/swaps/status": data = _fresh_age(data)
    if path == "/api/swaps" and is_list:
        now = time.time()
        data = [S.effective(dict(r), now) for r in data]  # 1.26.322: honour expiry even if this copy was built before expires_ts
        data = S.project_rows(data)   # Round 2 fix 2: project the FULL list BEFORE the server filters/pages it, and cover the window where _cached hands a concurrent waiter an older copy built before the evidence (flag off: unchanged)
        if _r17():
            # WS37 item 6 (flag off: skipped, byte-identical): a row this re-projection turned filled (evidence landed
            # after the cached enrich build) still carries no fill_value_usd; complete it here so the slot path matches
            # enrich(). project_rows returned NEW dicts for any projected row, so this never mutates the cached copy.
            r17_fill_fields(data)
    elif _r16_item2() and not is_list and isinstance(data, dict) and isinstance(data.get("offer"), dict):
        data = project_detail(data)   # Round 2 fix 2: the detail normal path projects its offer too, so a stale cached detail never serves a null/open fill (flag off: unchanged)
    return data, is_list

def etag(path):
    """Weak ETag of a list route's current data (None for other routes)."""
    return _cached(path)[2] if path in ETAG_ROUTES else None
