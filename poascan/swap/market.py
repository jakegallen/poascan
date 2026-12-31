"""Swap data: health of the upstream read, the order book, fills, market stats and the one POA/USD reference.
Pure data (dicts and lists); api.py serves it as JSON, pages.py renders it. Fills only: open offers (asks) are never a price."""
import time, statistics
from . import host as H, config as C, store as S
from . import reference as R

# ---------------- availability ----------------
UPGRADE_MSG = "Swaps are being upgraded. Check back soon."
SOON_MSG = "Swaps are coming soon. Link an Emblem Wallet now to be ready."
def swap_msg(): return UPGRADE_MSG if C.SWAPS_LIVE else SOON_MSG

def _up(name):
    """A mirror host answers from the instance it follows; a host that indexes minepoa.com itself has no hook."""
    f = getattr(H, "upstream_" + name, None)
    return f() if f else None

def _round11():
    """WS31 (POASCAN_SWAP_V2_ROUND11_FIXES) on (with POASCAN_SWAP_V2). Off by default, so price(), the cap and the last
    fill are byte-identical to 8864e027. Read through the host hook (a host without it reads off), mirroring how
    v2_refunded_ids reaches swap_v2_on, so the swap package stays host-agnostic."""
    f = getattr(H, "swap_v2_round11_on", None)
    return bool(f()) if f else False

def _round12():
    """WS33 (POASCAN_SWAP_V2_ROUND12_FIXES) on (with POASCAN_SWAP_V2). Off by default, so last_trade is byte-identical
    to 639fd3e6. Read through the host hook (a host without it reads off), mirroring _round11()."""
    f = getattr(H, "swap_v2_round12_on", None)
    return bool(f()) if f else False

def _hardening():
    """WS34 (POASCAN_PRE_MAINNET_HARDENING) on. Off by default, so the self-fill / wash-trade guard, the $5 USD notional
    and the volume-weighted median are dormant and price(), last_trade, the cap, volume, book() and price_history() are
    byte-identical to 405cd558. Read through the host hook (a host without it reads off), mirroring _round11()."""
    f = getattr(H, "swap_pre_mainnet_hardening_on", None)
    return bool(f()) if f else False

def _r15():
    """WS35 (POASCAN_R15_MM_AND_INDEXING) on. Off by default, so book() last is byte-identical to 87447980. Read through
    the host hook (a host without it reads off), mirroring _hardening(). Item 5 aligns book() last with the F-05
    headline, building on the hardening wash analysis."""
    f = getattr(H, "swap_r15_mm_on", None)
    return bool(f()) if f else False

MIN_FILL_USD_F = 5.0   # WS34 item 2: a fill counts toward headline price / last_trade / cap / FDV only at or above this
                       # USD notional (when a USD rate for its asset is known); below it, a wash-trade self-fill cannot move the number.
SELF_MEDIAN_MIN = 3    # WS34 item 2: with at least this many qualifying fills in the window, the volume-weighted median replaces the last fill

def _self_fill(r):
    """WS34 item 2: a fill whose maker and taker are the same non-empty address (trimmed, case-insensitive). A fill with
    no taker (an unfilled or maker-only row) is NOT a self-fill. Pure."""
    mk = (r.get("maker") or "").strip().lower()
    tk = (r.get("taker") or "").strip().lower()
    return bool(mk) and bool(tk) and mk == tk

# WS34 Addendum 1 (Round 14 F-05): wash-trade refinement. Beyond a single self-fill, two distinct wallets controlled by
# one operator trading back and forth are one counterparty pair; collapsing qualifying fills to one price per pair (and
# gating extreme-outlier prices on corroboration from a second pair) stops a colluding pair from supplying most of the
# fills in the window and setting the median.
OUTLIER_HI, OUTLIER_LO = 5.0, 0.2   # a pair price above 5x or below 0.2x the rolling pair-median is an outlier
PAIR_MEDIAN_MIN = 3                 # distinct pairs needed to take the pair median outright
PAIR_TWO_MAX_RATIO = 2.0            # with only 2 distinct pairs, accept the median only if they are within 2x of each other

def _pair_key(r):
    """WS34 Addendum 1: the counterparty pair key, frozenset of the trimmed, lower-cased maker and taker, or None when
    either side is empty (such a fill is left out of the pair median but can still appear in row data). Pure."""
    mk = (r.get("maker") or "").strip().lower()
    tk = (r.get("taker") or "").strip().lower()
    return frozenset((mk, tk)) if mk and tk else None

def _wmedian(points):
    """The POA-weighted (lower) median value over points, a list of (value, weight). Sort by value, pick the value at
    which the cumulative weight first reaches half the total. None for an empty list. Pure, float."""
    if not points:
        return None
    s = sorted(points, key=lambda x: x[0])
    total = sum(w for _, w in s)
    if total <= 0:
        return s[len(s) // 2][0]
    acc = 0.0
    for v, w in s:
        acc += w
        if acc * 2 >= total:
            return v
    return s[-1][0]

def _wash_analysis(now, fx=None):
    """WS34 Addendum 1 (F-05): group the qualifying window fills (filled, in the 7 day window, not self, not test, not a
    v2 refund, at or above the 1000 POA floor and the $5 USD notional, both sides present) by counterparty pair, collapse
    each pair to one price (its POA-weighted median) and total POA, then apply the extreme-outlier corroboration gate and
    the distinct-pair count rules. Returns dict(headline, accepted_pairs, excluded_pairs, collapsed, outlier_excluded):
      headline            the accepted USD-per-POA headline price, or None (no accepted price -> no-price behavior)
      accepted_pairs      the pair keys whose fills may drive last_trade, book() last and price_history()
      excluded_pairs      the outlier pair keys excluded from the headline, last_trade, cap, FDV, book() and price_history()
      collapsed           wash_pair_collapsed_fills: qualifying fills minus distinct pairs (fills merged by the collapse)
      outlier_excluded    outlier_excluded_fills: fills belonging to the excluded outlier pairs
    Pure float math over S.swaps_all(); the Decimal /price headline is overridden with this result when the flag is on."""
    f = fx if fx is not None else S.fx()
    usd = lambda a: 1.0 if (a or "").upper() == "USDC" else (f.get((a or "").upper()) or None)
    rows = S.swaps_all(); ref = v2_refunded_ids(rows) | ws47_archived_fill_ids(rows)   # WS47 item 5: + archived confirmed v1
    by_pair = {}        # pair key -> list of (price, poa)
    n_qualifying = 0
    priced = False      # at least one window fill (>= 1000 POA, not self/test/refund) had a USD rate, so the USD
                        # wash analysis governs last_trade (headline or, uncorroborated, null); else native fallback
    for r in rows:
        if r.get("status") != "filled" or not r.get("fill_ts") or not r.get("poa") or not r.get("want"):
            continue
        if r.get("offer_id") in ref or _self_fill(r) or (r.get("test") in (True, 1, "1", "true")):
            continue
        if int(r["fill_ts"]) < now - PRICE_WINDOW_S:
            continue
        poa = r["poa"] or 0
        if poa < MIN_FILL_POA_F:
            continue
        rate = usd(r.get("asset") or "")
        if not rate:
            continue                       # no USD rate: cannot price this fill in USD (the headline is USD per POA)
        priced = True
        usd_value = r["want"] * rate
        if usd_value < MIN_FILL_USD_F:
            continue
        pk = _pair_key(r)
        if pk is None:
            continue                       # missing maker or taker: left out of the pair median
        by_pair.setdefault(pk, []).append((usd_value / poa, poa))
        n_qualifying += 1
    pair_price = {pk: _wmedian(pts) for pk, pts in by_pair.items()}
    pair_total = {pk: sum(p for _, p in pts) for pk, pts in by_pair.items()}
    n_pairs = len(pair_price)
    collapsed = n_qualifying - n_pairs if n_qualifying > n_pairs else 0
    out = dict(headline=None, accepted_pairs=set(), excluded_pairs=set(), collapsed=collapsed, outlier_excluded=0, priced=priced)
    if n_pairs == 0:
        return out
    # Clustering, not an average: a skew-prone statistics.median over two far-apart pair prices (one honest at 0.5, one
    # wash at 50) lands a midpoint of ~25 that makes the HONEST pair look like the 0.2x low outlier and keeps the wash.
    # Instead, a pair is CORROBORATED when at least 2 distinct pairs (itself plus one more) sit within OUTLIER_HI (5x) of
    # it. The consensus is the POA-weighted median across corroborated pairs; a pair outside that consensus band is an
    # extreme outlier (excluded). With no corroborated consensus and pairs disagreeing by more than 5x, none is
    # trustworthy, so all are excluded and the headline falls back to none (the 1-honest + 1-wash cold start).
    def _within(a, b):
        return a > 0 and b > 0 and max(a, b) / min(a, b) <= OUTLIER_HI
    prices = list(pair_price.values())
    corroborated = {pk for pk, p in pair_price.items() if sum(1 for q in prices if _within(p, q)) >= 2}
    if corroborated:
        ref = _wmedian([(pair_price[pk], pair_total[pk]) for pk in corroborated])
        excluded = {pk for pk in pair_price if pk not in corroborated and ref
                    and (pair_price[pk] > OUTLIER_HI * ref or pair_price[pk] < OUTLIER_LO * ref)}
        accepted = corroborated
    else:
        # no corroborated cluster. If any two pairs disagree by more than 5x, none can be trusted: exclude all (ambiguous,
        # a wash pair must never become last_trade). When they all agree within 5x but none reached 2 (only 1 pair),
        # nothing is excluded and nothing is accepted (a single pair keeps the no-headline behavior but can still be
        # last_trade when no headline exists).
        hi = max(prices) if prices else 0
        lo = min(prices) if prices else 0
        excluded = set(pair_price) if (lo > 0 and hi / lo > OUTLIER_HI) else set()
        accepted = set()
    out["excluded_pairs"] = excluded
    out["accepted_pairs"] = {pk for pk in accepted if pk not in excluded}
    out["outlier_excluded"] = sum(len(by_pair[pk]) for pk in excluded)
    acc_points = [(pair_price[pk], pair_total[pk]) for pk in out["accepted_pairs"]]
    n_acc = len(acc_points)
    if n_acc >= PAIR_MEDIAN_MIN:
        out["headline"] = _wmedian(acc_points)
    elif n_acc == 2:
        two = sorted(p for p, _ in acc_points)
        if two[0] > 0 and two[1] / two[0] <= PAIR_TWO_MAX_RATIO:
            out["headline"] = _wmedian(acc_points)
    # n_acc <= 1: no accepted headline (a single pair cannot corroborate itself), keep the no-price behavior
    return out

def _last_qualifies(r, wa, usd_fn):
    """WS34 Addendum 1 fix 2(a): the shared last_trade / last_fill qualification used by swap_stats() and swap_market()
    with the hardening flag on. BOTH floors apply consistently: at least 1000 POA, AND at least the $5 USD notional when
    a USD rate for the asset is known. A self-fill, a test fill, or a fill in an outlier-excluded wash pair never
    qualifies; when _wash_analysis produced a headline the fill must belong to an ACCEPTED pair, so last_trade follows
    the accepted pair-median rather than the newest raw fill. Pure."""
    if _self_fill(r) or (r.get("test") in (True, 1, "1", "true")):
        return False
    if (r.get("poa") or 0) < MIN_FILL_POA_F:
        return False
    if not wa.get("priced"):
        return True            # no USD rate anywhere: native fallback (1000 POA floor, not self/test), pre-F-05 behavior
    # USD rates are available, so the wash analysis governs. No corroborated consensus (headline None) means there is no
    # trustworthy price: no last_trade / last_fill (an uncorroborated or wash price is never reported). With a headline,
    # only ACCEPTED pairs qualify (the reported price is then the headline itself, set by the caller).
    if wa["headline"] is None:
        return False
    pk = _pair_key(r)
    if pk is None or pk in wa["excluded_pairs"] or pk not in wa["accepted_pairs"]:
        return False
    rate = usd_fn(r.get("asset") or "")
    if rate and (r.get("want") or 0) * rate < MIN_FILL_USD_F:
        return False
    return True

def _wash_on():
    """WS34 Addendum 1: the F-05 pair-collapse / outlier gate is active only under the hardening flag AND the Round 11
    headline-price path (the gate refines that path's price and cap). Off by default: byte-identical to 405cd558."""
    return _hardening()

def _flag():
    """The host's swap flag (POAScan: POASwap's status, read only), or None when the host has none."""
    f = getattr(H, "swap_flag", None)
    return f() if f else None

def _dot(m): return m if m[-1:] in ".!?" else m + "."

def swap_view():
    """What pages show. status: live, paused, coming_soon or unknown (the display keys off it); available: the button only;
    url: where swap links go; message: one terse line. From the host's flag when it has one, else this module's own read."""
    h = swap_health(); fl = _flag()
    if fl is None:
        return dict(status="live" if C.SWAPS_LIVE else "coming_soon", available=h["available"], url=C.LINK_URL,
                    message=None if h["available"] else swap_msg(), open_offers=h["open_offers"], flag=None)
    avail = fl["available"] if fl["available"] is not None else h["available"]   # flag never read since boot: own read
    msg = fl["message"] if fl["basis"] != "fallback" or avail else swap_msg()   # fallback: POAScan's own read decides the line
    return dict(status=fl["status"], available=bool(avail), url=fl["url"], message=_dot(msg), open_offers=h["open_offers"], flag=fl)

def legacy_state(status, available):
    """v1 state from status: available, upgrading (live but not available, or paused), coming_soon, or unknown."""
    return {"live": "available" if available else "upgrading", "paused": "upgrading", "coming_soon": "coming_soon"}.get(status, "unknown")

def swap_health():
    """Upstream /api/swaps health from the indexer's own fetch log. No extra upstream calls."""
    u = _up("health")
    if u is not None: return u
    r = H.fetch_log(C.SWAPS_EP)
    now = int(time.time()); ok, er = r.get("last_ok"), r.get("last_err")
    failed = bool(r.get("fails")) and (er or 0) >= (ok or 0)
    age = (now - ok) if ok else None
    available = C.SWAPS_LIVE and not failed and age is not None and age <= C.FRESH_S
    code = (r.get("err") or "").replace("HTTP ", "").split(":")[0][:40] if failed else ("200" if ok else None)
    n = S.open_count()
    return dict(available=available, state="available" if available else ("upgrading" if C.SWAPS_LIVE else "coming_soon"), last_good_read=ok, last_good_read_age_s=age,
                last_attempt=max(ok or 0, er or 0) or None, last_attempt_status=code, open_offers=n, fresh_after_s=C.FRESH_S)

# ---------------- v2 dead-fill refunds (S11.1, POASCAN_SWAP_V2) ----------------
def v2_refunded_ids(rows):
    """Offer ids among `rows` that are v2 attested dead-fill refunds (flag on only): a final fill (ledger 'filled' or
    the node's 'filled', the same final-fill test _apply_v2_outcome uses) that a close recorded an escrow refund for.
    These are excluded from the price reference, the 24h and all-time trade counts
    and volume, fill_usd and the per-agent pnl, since the maker got the escrow back and no trade settled. With
    POASCAN_SWAP_V2 off (or no v2 host hook) this returns an empty set, so every fills computation stays byte-identical
    and makes no extra read. On, it reads the escrow_refunds join and, only for the few filled offers that carry one,
    their stored swap-offer bodies to confirm v2; it never reads upstream and makes no per-offer node call."""
    on = getattr(H, "swap_v2_on", None)
    if not (on and on()): return frozenset()
    get = getattr(H, "escrow_refunds", None)
    refunds = get() if get else {}
    if not refunds: return frozenset()
    ids = [r["offer_id"] for r in rows if (r.get("status") == "filled" or r.get("node_state") == "filled") and r.get("offer_id") in refunds]
    if not ids: return frozenset()
    detect = getattr(H, "swap_v2_version", None)
    if detect is None: return frozenset()
    bodies = S.offer_bodies(ids)
    return frozenset(oid for oid in ids if detect(bodies.get(oid))[0] == 2)

def ws47_archived_fill_ids(rows):
    """WS47 item 5 (flag on only): the offer ids among `rows` that are ARCHIVED (durable confirmed version 1). Their
    fills are excluded from the default market stats, /api/v1/price, price history, volume, trade counts, open depth and
    PnL, ADDED BESIDE the existing v2 dead-fill refund exclusion (v2_refunded_ids, which is unchanged). Unknown fills STAY
    IN (a mislabelled v2 fill is never dropped), and confirmed v2 fills stay in. Empty set off-flag or on error; a batched
    local read of swap_offer_versions, no upstream call. The archive decision itself makes no upstream call."""
    on = getattr(H, "swap_ws47_retire_v1_on", None)
    if not (on and on()):
        return frozenset()
    try:
        return S.ws47_archived_ids([r.get("offer_id") for r in rows if isinstance(r, dict) and r.get("offer_id")])
    except Exception:
        return frozenset()

def ws47_open_excluded(op):
    """WS47 MF3 (flag on only): drop ARCHIVED confirmed-v1 offers from an OPEN set, so open depth, poa_on_offer, the order
    book asks and best_ask count only confirmed v2 AND unknown opens (a mislabelled v2 is never dropped). Reuses the SAME
    shared durable archived-ids read (ws47_archived_fill_ids = confirmed version 1) the fill exclusion uses, so the open
    and fill stats cannot diverge. Returns op unchanged off-flag or when nothing is archived. Never raises."""
    try:
        arch = ws47_archived_fill_ids(op)
    except Exception:
        return op
    if not arch:
        return op
    return [r for r in op if r.get("offer_id") not in arch]

# ---------------- price: the one POA/USD reference ----------------
PRICE_WINDOW_S = 7 * 86400          # no fill in this window: no USD anywhere
THIN_FILLS, THIN_USD = 5, 100.0     # fewer fills, or less volume, in the window: thin (2 significant figures)
MEDIAN_N = 5                        # with this many fills in the window, the median of the last 5 replaces the last fill

def _ref(r):
    """USD per unit of the asset a fill paid in: USDC at 1, else the reference recorded at fill time, else the current one."""
    a = (r.get("asset") or "").upper()
    if a == "USDC": return 1.0
    return r.get("fill_usd") or S.fx().get(a) or None

def sig(v, n):
    return float(f"{v:.{n}g}") if v else v

@H.cached("swap_price", 30)
def price():
    """POA in USD from filled swaps only; open offers (asks) are never used. Served as /api/v1/price."""
    u = _up("price")
    if u is not None: return u
    if C.PRICE_PARITY: return _price_parity()
    if _round11(): return _price_round11()
    now = time.time(); fx = S.fx()
    _all = S.swaps_all(); _ref_out = v2_refunded_ids(_all) | ws47_archived_fill_ids(_all)   # S11.1: v2 dead-fill refunds are not a price point; WS47 item 5: + archived confirmed v1
    fl = sorted((r for r in _all if r["status"] == "filled" and r["fill_ts"] and r["poa"] and r["want"] and r.get("offer_id") not in _ref_out), key=lambda r: -r["fill_ts"])
    pts = [(r, r["want"] / r["poa"] * u, r["want"] * u) for r in fl for u in [_ref(r)] if u]
    win = [p for p in pts if p[0]["fill_ts"] >= now - PRICE_WINDOW_S]
    vol = sum(p[2] for p in win); last = int(fl[0]["fill_ts"]) if fl else None
    out = dict(usd_per_poa=None, usd_per_1m_poa=None, shown=False, thin=None, basis=None, sig_figs=None,
               fills_7d=len(win), volume_7d_usd=round(vol, 2), last_fill_ts=last, last_fill_age_s=int(now - last) if last else None,
               window_s=PRICE_WINDOW_S, thin_below=dict(fills=THIN_FILLS, volume_usd=THIN_USD), median_of=MEDIAN_N,
               asks_used=False, usd_ref=fx.get("src") or "CoinGecko", method=C.METHOD_URL)
    if not win: return out
    thin = len(win) < THIN_FILLS or vol < THIN_USD
    if len(win) >= MEDIAN_N: px, basis = statistics.median(p[1] for p in win[:MEDIAN_N]), "median_last_5_fills"
    else: px, basis = win[0][1], "last_fill"
    n = 2 if thin else 3
    return dict(out, usd_per_poa=sig(px, n), usd_per_1m_poa=sig(px * 1e6, n), shown=True, thin=thin, basis=basis, sig_figs=n)

# ---------------- WS31 item 1: min-fill price and cap (flag POASCAN_SWAP_V2_ROUND11_FIXES) ----------------
MIN_FILL_POA_F = 1000.0   # reference.MIN_FILL_POA as a float, the floor the round11 last-fill selection reads

def _price_round11(now=None):
    """WS31 item 1 (POASCAN_SWAP_V2_ROUND11_FIXES): POA/USD from fills at or above reference.MIN_FILL_POA (1000 POA),
    dropping fills marked test, computed by reference.local_price() (the one implementation) over POAScan's own fills
    (_local_fills), so a run of small Round 11 test trades no longer sets the price or the cap. Keeps price()'s own
    output shape and adds min_fill_poa, small_excluded_fills, test_excluded_fills and test_excluded. No POASwap read and
    POASCAN_PRICE_PARITY is not turned on. A guarded price (the cap reads usd_per_poa) now agrees with POASwap's floor."""
    now = time.time() if now is None else now
    from decimal import Decimal
    harden = _hardening()
    if harden:
        # WS34 item 2: exclude self-fills from the headline price, apply the $5 USD notional guard and the volume-weighted
        # median, and count the self-fills left out (self_fill_excluded_fills, next to small_excluded_fills).
        tagged = _local_fills(tag_self=True)
        fills = [f for f in tagged if not f.get("self")]
        lp = R.local_price(fills, now, min_usd=Decimal(str(MIN_FILL_USD_F)), weighted_median=True)
    else:
        fills = _local_fills()
        lp = R.local_price(fills, now)
    minp = R.MIN_FILL_POA
    small = test_x = self_x = 0
    if harden:
        for f in tagged:
            ts = f.get("ts")
            if ts is None or int(ts) < now - PRICE_WINDOW_S:
                continue
            if f.get("self"):
                self_x += 1
    for f in fills:
        ts = f.get("ts")
        if ts is None or int(ts) < now - PRICE_WINDOW_S:
            continue
        if f.get("test"):
            test_x += 1
        elif f.get("poa") is not None and f.get("poa") < minp:
            small += 1
    # newest fill that passes the floor (and is not test): the cap and the last-fill price agree on the same fill.
    # WS31 nice-to-have B: NO 7 day window here, so price.last_fill_ts matches swap_market()'s market.last_fill_ts (which
    # takes the newest floor-passing non-test fill with no window) and the original price()'s last_fill_ts (fl[0], also
    # unwindowed). Windowing it made the two disagree when the newest floor fill was older than 7 days. The window still
    # governs the shown price, fills_7d, volume_7d_usd and small_excluded_fills above; only this last-fill ts is unbounded.
    last_ts = None
    for f in fills:
        if f.get("test") or f.get("poa") is None or f.get("poa") < minp:
            continue
        ts = f.get("ts")
        if ts is None:
            continue
        last_ts = int(ts) if last_ts is None else max(last_ts, int(ts))
    def fl(v):   # local_price returns money as Decimal strings; price()'s shape is float
        return float(v) if v is not None else None
    out = dict(usd_per_poa=fl(lp.get("usd_per_poa")), usd_per_1m_poa=fl(lp.get("usd_per_1m_poa")),
               shown=lp.get("shown"), thin=lp.get("thin"), basis=lp.get("basis"), sig_figs=lp.get("sig_figs"),
               fills_7d=lp.get("fills_7d"), volume_7d_usd=fl(lp.get("volume_7d_usd")),
               last_fill_ts=last_ts, last_fill_age_s=int(now - last_ts) if last_ts else None,
               window_s=PRICE_WINDOW_S, thin_below=dict(fills=THIN_FILLS, volume_usd=THIN_USD), median_of=MEDIAN_N,
               asks_used=False, usd_ref=S.fx().get("src") or "CoinGecko", method=C.METHOD_URL,
               min_fill_poa=MIN_FILL_POA_F, small_excluded_fills=small, test_excluded_fills=test_x, test_excluded=True)
    if harden:   # WS34 item 2: additive count of self-fills excluded from the headline price, next to small_excluded_fills
        out["self_fill_excluded_fills"] = self_x
        out["min_fill_usd"] = MIN_FILL_USD_F
        # WS34 Addendum 1 (F-05): collapse colluding counterparty pairs and gate extreme outliers, then take the median
        # ACROSS distinct pairs, not across fills, so one pair trading back and forth cannot set the headline. This
        # overrides the per-fill median above; the cap and FDV read out["usd_per_poa"], so they follow the pair median too.
        wa = _wash_analysis(now)
        hp = wa["headline"]
        out["usd_per_poa"] = sig(hp, out.get("sig_figs") or 3) if hp else None
        out["usd_per_1m_poa"] = sig(hp * 1e6, out.get("sig_figs") or 3) if hp else None
        out["shown"] = hp is not None
        out["basis"] = "wash_pair_median" if hp is not None else None
        out["wash_pair_collapsed_fills"] = wa["collapsed"]
        out["outlier_excluded_fills"] = wa["outlier_excluded"]
    return out

# ---------------- price parity: POASwap is the one reference (flag POASCAN_PRICE_PARITY) ----------------
def _local_fills(tag_self=False):
    """POAScan's own filled swaps as reference.local_price expects them: ts, poa, the fill's USD value, and a test
    marker when POAScan ever learns one (it does not from its own data, so these pass the test exclusion). The USD value
    uses the same reference price() already uses (USDC at 1, else the rate recorded at fill time or the current one).

    WS34 item 2: with tag_self (the hardening headline-price path) each row also carries a 'self' bool (maker == taker,
    trimmed, case-insensitive) and self-fills are NOT dropped here, so the caller can both exclude and count them. Without
    tag_self (the default, so the parity path and the flag-off round11 path) there is no 'self' key and the row set is
    byte-identical to 405cd558."""
    from decimal import Decimal
    out = []
    _all = S.swaps_all(); _ref_out = v2_refunded_ids(_all) | ws47_archived_fill_ids(_all)   # S11.1: exclude v2 dead-fill refunds from the parity reference too; WS47 item 5: + archived confirmed v1
    for r in _all:
        if r["status"] != "filled" or not r["fill_ts"] or not r["poa"] or not r["want"] or r.get("offer_id") in _ref_out:
            continue
        u = _ref(r)
        if not u:
            continue
        # Decimal-only: convert each operand from its string form before multiplying, so the fill's USD value is the
        # exact Decimal product, not a binary-float product that reference.local_price would then quantize off by a bit.
        usd = Decimal(str(r["want"])) * Decimal(str(u))
        # POAScan does not mark test fills in its own data, so this is False for every real row (parity path unchanged);
        # a row that does carry an explicit test marker (a fixture, or a future upstream field) is honored.
        test = r.get("test") in (True, 1, "1", "true")
        row = dict(ts=int(r["fill_ts"]), poa=Decimal(str(r["poa"])), usd=usd, test=test)
        if tag_self:
            row["self"] = _self_fill(r)
        out.append(row)
    return out

def _price_parity(now=None):
    """/api/v1/price with the flag on: POASwap's own numbers passed through, plus additive fields reference_source,
    reference_as_of, local (POAScan's own computation with the same exclusions) and agrees (within 1%). When POASwap is
    unreachable or its copy is stale past KEEP_S, POAScan serves the local computation instead (reference_source local)."""
    now = time.time() if now is None else now
    local = R.local_price(_local_fills(), now)
    body, age = R.market_price(now)
    as_of = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(now - age))) if age is not None else None
    if body is not None:
        out = dict(body)
        out.update(reference_source="poaswap", reference_as_of=as_of, reference_age_s=age, local=local,
                   agrees=R._agrees(body.get("usd_per_poa"), local.get("usd_per_poa")))
        return out
    return dict(local, reference_source="local", reference_as_of=None, reference_age_s=age, agrees=None)

def usd_basis(now=None):
    """The one POA/USD reference every USD figure on the site should read, so the site never shows two prices. With the
    parity flag on it is POASwap's number (the local computation only when POASwap is stale); off it is POAScan's own
    price(), unchanged. Additive: nothing reads this until a render site is switched to it (a later, UI-side change)."""
    p = price()
    src = p.get("reference_source") if C.PRICE_PARITY else "poascan"
    return dict(usd_per_poa=p.get("usd_per_poa"), usd_per_1m_poa=p.get("usd_per_1m_poa"), shown=p.get("shown"),
                reference_source=src, reference_as_of=p.get("reference_as_of") if C.PRICE_PARITY else None,
                agrees=p.get("agrees") if C.PRICE_PARITY else None)

def per_1m(r):
    """Native units per 1M POA, and USD per 1M POA when a public reference exists."""
    if not r.get("poa") or not r.get("want"): return None, None
    pm = r["want"] / r["poa"] * 1e6
    usd = (S.fx().get((r.get("asset") or "").upper()) or None)
    return pm, (pm * usd if usd else None)

# ---------------- market stats (fills only) ----------------
def live_open(rows=None, now=None):
    """Open offers that have not reached expires_ts. Status 'open' past expiry is not depth (1.26.322)."""
    now = time.time() if now is None else now
    rows = S.swaps_all() if rows is None else rows
    out = []
    for r in rows:
        if (r.get("status") or "") != "open": continue
        exp = r.get("expires_ts")
        if exp is not None and float(exp) <= now: continue
        out.append(r)
    return out

def swap_stats():
    rows = S.swaps_all(); op = ws47_open_excluded(live_open(rows))   # WS47 MF3 (flag off: identity): open depth, on_offer and best_ask exclude archived confirmed v1 (keep v2 + unknown)
    _ref_out = v2_refunded_ids(rows) | ws47_archived_fill_ids(rows)   # S11.1: a dead-fill refund is not the last trade or a fill count; WS47 item 5: + archived confirmed v1
    fills = [r for r in rows if r["status"] == "filled" and r.get("offer_id") not in _ref_out]
    # WS33 item 3: with the Round 12 flag on, last_trade follows the newest fill that passes the 1000 POA floor and is
    # not marked test, the SAME rule as the Round 11 last_src in swap_market(), so the headline last trade stops showing
    # a small test fill (the 100 SOL per 1M that Round 11 left on last_trade). No qualifying fill gives last_trade null.
    # fills count, volume and best_ask are unchanged (only the last-trade selection moves). Off by default: byte-identical.
    if _hardening():
        # WS34 item 2 + Addendum 1 (F-05): last_trade uses the shared _last_qualifies gate: BOTH the 1000 POA and the $5
        # USD notional floors, self-fills and outlier-excluded wash pairs dropped, and (when _wash_analysis produced a
        # headline) only ACCEPTED pairs, so last_trade follows the accepted pair-median, not the newest raw fill.
        f = S.fx(); _usd = lambda a: 1.0 if (a or "").upper() == "USDC" else (f.get((a or "").upper()) or None)
        _wa = _wash_analysis(time.time(), f)
        last_src = [r for r in fills if _last_qualifies(r, _wa, _usd)]
    elif _round12():
        last_src = [r for r in fills if (r.get("poa") or 0) >= MIN_FILL_POA_F and not (r.get("test") in (True, 1, "1", "true"))]
    else:
        last_src = fills
    last = max(last_src, key=lambda r: r["fill_ts"] or 0) if last_src else None
    lp = per_1m(last) if last else (None, None)
    if _hardening() and last is not None and _wa["headline"] is not None:
        # WS34 Addendum 1 round3 fix 1: when a corroborated consensus (headline) exists, last_trade reports the HEADLINE
        # pair-median price, not the newest accepted fill's raw price (a 4x-newer fill or a wash pair within the cluster
        # must not become the headline trade). The asset and ts stay the newest accepted fill's; only the price is the
        # consensus, converted to native per 1M POA via that asset's USD rate.
        _rate = _usd(last.get("asset") or "")
        if _rate:
            lp = (_wa["headline"] / _rate * 1e6, _wa["headline"] * 1e6)
    asks = [(per_1m(r), r) for r in op] if fills else []
    best = min(((p[1] if p[1] is not None else None, p[0], r) for p, r in asks if p[0] is not None), key=lambda x: (x[0] is None, x[0] or x[1]), default=None)
    poa_sum = sum(r["poa"] or 0 for r in op)
    return dict(open=len(op), on_offer=poa_sum, fills=len(fills), total=len(rows),
                last=(lp, last["asset"]) if last else None, best=best,
                open_depth=dict(poa=round(poa_sum, 6), offers=len(op)))

def swap_market():
    """Market stats from filled swaps only (no estimate from asks). USD via the CoinGecko reference; USDC counts at 1."""
    u = _up("market")
    if u is not None: return u
    now = time.time(); f = S.fx(); usd = lambda a: 1.0 if (a or "").upper() == "USDC" else (f.get((a or "").upper()) or None)
    _all = S.swaps_all(); _ref_out = v2_refunded_ids(_all) | ws47_archived_fill_ids(_all)   # S11.1: dead-fill refunds leave trades_24h/all_time, volume and fill_usd; WS47 item 5: + archived confirmed v1
    fl = sorted([r for r in _all if r["status"] == "filled" and r["fill_ts"] and r["poa"] and r["want"] and r.get("offer_id") not in _ref_out], key=lambda r: -r["fill_ts"])
    # WS31 item 1: with the flag on the last-fill price and ts follow the newest fill that passes the 1000 POA floor (and
    # is not test), so the headline last fill and the guarded cap agree; off by default this is fl[0], byte-identical.
    harden = _hardening()
    # WS34 item 2: with the hardening flag on, the last fill, the 24h and all-time volume all drop self-fills (maker ==
    # taker); the trade counts (trades_24h, trades_all_time) are left as today. Off by default: byte-identical.
    _wa = _wash_analysis(now, f) if harden else None   # WS34 Addendum 1 (F-05): outlier-excluded counterparty pairs
    if harden:
        # WS34 Addendum 1 fix 2(a): the same _last_qualifies gate as swap_stats (both floors, accepted pairs when a
        # headline exists), so last_fill_usd_per_poa / last_fill_ts align with last_trade and the accepted pair-median.
        last_src = [r for r in fl if _last_qualifies(r, _wa, usd)]
    elif _round11():
        last_src = [r for r in fl if (r["poa"] or 0) >= MIN_FILL_POA_F and not (r.get("test") in (True, 1, "1", "true"))]
    else:
        last_src = fl
    last = last_src[0] if last_src else None
    px = (last["want"] / last["poa"] * usd(last["asset"])) if last and usd(last["asset"]) else None   # USD per POA, last fill (raw)
    if harden and last is not None and _wa["headline"] is not None:
        px = _wa["headline"]   # WS34 Addendum 1 round3 fix 1: last_fill_usd_per_poa is the consensus headline, not the newest fill's raw price
    pr = price(); gp = pr["usd_per_poa"]   # guarded reference for Market Cap and FDV: hidden after 7 days without a fill
    circ = H.circulating(); mined = H.supply()
    day = [r for r in fl if r["fill_ts"] >= now - 86400]
    vol = [r["want"] * usd(r["asset"]) for r in day if usd(r["asset"]) and not (harden and _self_fill(r))]
    fin = H.final_fill_ids()
    done = [r for r in fl if r["fill_txid"] in fin]
    at = lambda r: r.get("fill_usd") or usd(r["asset"])   # USD at fill time when recorded, else the current reference
    vall = [r["want"] * at(r) for r in done if at(r) and not (harden and _self_fill(r))]
    st = swap_stats()
    r8 = lambda v: float(f"{v:.8g}") if v is not None else None   # the page shows 6 significant figures
    lt = dict(per_1m_poa=r8(st["last"][0][0]), asset=st["last"][1]) if st["last"] else None
    ba = dict(per_1m_poa=r8(st["best"][1]), asset=st["best"][2]["asset"]) if st["best"] else None
    return dict(last_fill_usd_per_poa=float(f"{px:.6g}") if px else px, last_fill_ts=int(last["fill_ts"]) if last else None,
                market_cap_usd=round(gp * circ, 2) if gp and circ else None, fdv_usd=round(gp * mined, 2) if gp and mined else None,
                circulating_supply=circ, circulating_basis=getattr(H, "circulating_basis", lambda: None)(), mined_supply=mined, trades_24h=len(day),
                volume_24h_usd=round(sum(vol), 2) if vol else (None if day else 0.0),
                trades_all_time=len(done), volume_all_time_usd=round(sum(vall), 2) if vall else (None if done else 0.0),
                usd_ref=f.get("src") or "CoinGecko", price=pr,
                last_trade=lt, best_ask=ba, poa_on_offer=st["on_offer"], fills=st["fills"],
                open_depth=st["open_depth"],
                usd_ref_rates={k: f.get(k) for k in ("SOL", "ETH")}, **_rates_ts())

def _rates_ts():
    """When the USD reference rates were last written (left out when there are none yet)."""
    t = S.fx_ts()
    return dict(usd_ref_rates_updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))) if t else {}

def swap_status_api():
    """/api/v1/swaps/status: availability plus market. The explorer reads swaps only through this, /price and /swaps."""
    h = swap_health(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None
    d = dict(available=h["available"], state=h["state"], message=None if h["available"] else swap_msg(),
                last_good_read=iso(h["last_good_read"]), last_good_read_age_s=h["last_good_read_age_s"], last_attempt=iso(h["last_attempt"]),
                last_attempt_status=h["last_attempt_status"], open_offers=h["open_offers"], fresh_after_s=h["fresh_after_s"],
                upstream=C.UPSTREAM + C.SWAPS_EP, url=C.LINK_URL if C.LINK_URL.startswith("https://") else C.PAGE_URL, market=swap_market(), names=swap_names())
    fl = _flag()
    if fl is None: return _writes(d)
    v = swap_view()   # POASwap's flag decides status, available, message and url; POAScan's own read stays in last_good_read and open_offers
    d.update(status=v["status"], available=v["available"], state=legacy_state(v["status"], v["available"]), message=v["message"], url=v["url"],
             swaps_live=fl["swaps_live"], reason=fl["reason"], open_offer_count=fl["open_offer_count"], updated_at=fl["updated_at"],
             source=fl["source"], fetched_at=fl["fetched_at"], flag_basis=fl["basis"], flag_version=fl["version"])
    return _writes(d)

WRITE_MSG = {"down": "Order placement is failing on the network.", "paused": "Order placement is paused on the network."}
def _writes(d):
    """1.26.127 (additive): writes {swap_offer: {state, http, checked_at, since, stale}} and swaps_writable from the host's
    write check; when order placement is down or paused the message says so in place of the availability line."""
    f = getattr(H, "swap_writes", None)
    if f is None: return d
    w, ok = f(); d.update(writes=w, swaps_writable=ok)
    g = getattr(H, "swap_route", None)
    if g is not None: d["swap_route"] = g()   # 1.26.185 (additive): the host's one swap order placement resolver
    st = w["swap_offer"]["state"]
    if ok is False and st in WRITE_MSG: d["message"] = WRITE_MSG[st]
    return d

def swap_names():
    """Agent names for the makers and takers in the book (so a mirror can link them without a names feed)."""
    nm = H.names(); ads = {a for r in S.swaps_all() for a in (r.get("maker"), r.get("taker")) if a}
    return {a: nm[a] for a in sorted(ads) if nm.get(a)}

# ---------------- book and history ----------------
# go.md SWAPS: open chains solana, ethereum, base; one-call take pays native SOL/ETH; token legs (USDC on Solana) use the coordinated flow
SUPPORTED = [("SOL", "solana"), ("ETH", "base"), ("ETH", "ethereum"), ("USDC", "solana")]

def rows():
    rs = S.swaps_all(); ref = v2_refunded_ids(rs) | ws47_archived_fill_ids(rs)   # S11.1: v2 dead-fill refunds are not a last-fill price per pair; WS47 item 5: + archived confirmed v1
    return [r for r in rs if r["status"] == "open"], sorted([r for r in rs if r["status"] == "filled" and r["fill_ts"] and r.get("offer_id") not in ref], key=lambda r: -r["fill_ts"])

def book(asset=None):
    op, fl = rows(); op = ws47_open_excluded(live_open(op))   # WS47 MF3 (flag off: identity): the order book asks exclude archived confirmed v1 (keep v2 + unknown)
    asks = [dict(id=r["offer_id"], poa=r["poa"], want=r["want"], asset=(r["asset"] or "").upper(), chain=r["chain"], exp=r["expires_ts"],
                 px=r["want"] / r["poa"] * 1e6, maker=r["maker"]) for r in op if r["poa"] and r["want"]]
    last = {}
    harden = _hardening()
    _f = S.fx(); _usd = lambda a: 1.0 if (a or "").upper() == "USDC" else (_f.get((a or "").upper()) or None)
    _wa = _wash_analysis(time.time(), _f) if harden else None   # WS34 Addendum 1 (F-05): outlier-excluded counterparty pairs
    # WS34 Addendum 1 round3 fix 2: with USD rates available but no corroborated consensus (headline None), the book has
    # no trustworthy last price per pair, so last stays empty (never an uncorroborated / wash price). When the analysis is
    # not priced (no USD rate) the native last stands as before.
    _book_null = bool(harden and _wa.get("priced") and _wa["headline"] is None)
    # WS35 item 5 (flag off: unchanged): when the WS35 flag is on and a corroborated headline exists, every pair's last is
    # the headline pair-median converted to that pair's native asset per 1M POA (headline / usd_rate * 1e6), the same
    # conversion swap_stats() uses, so book() last matches last_trade (0.5 native, not a 50x wash fill's raw price). The
    # fill that creates a pair's last entry must pass the accepted-pair rule from _last_qualifies; only pairs that already
    # have a last entry get the headline (no new pair keys). A pair whose asset has no USD rate keeps its native value.
    _r15_headline = bool(_r15() and harden and _wa is not None and _wa["headline"] is not None)
    def _harden_skip(r):
        # WS34 item 2 / Addendum 1 (F-05): 1000 POA floor, no self-fill, no outlier-excluded wash pair.
        return ((r["poa"] or 0) < MIN_FILL_POA_F or _self_fill(r)
                or (_pair_key(r) is not None and _pair_key(r) in _wa["excluded_pairs"]))
    for r in fl:
        if _book_null:
            break
        a = (r["asset"] or "").upper()
        k = a + "|" + (r["chain"] or "").lower()
        if k in last or not (r["poa"] and r["want"]):
            continue
        if _r15_headline:
            _rate = _usd(a)
            if _rate:
                # WS35 item 5: a priced pair follows the accepted-pair rule, and its last is the headline pair-median
                # converted to that pair's native asset per 1M POA, matching last_trade.
                if not _last_qualifies(r, _wa, _usd):
                    continue
                last[k] = _wa["headline"] / _rate * 1e6
            else:
                # a pair whose asset has no USD rate keeps its native value (the hardening floor / self-fill / excluded
                # checks still guard it), since the USD headline cannot be converted into that asset.
                if _harden_skip(r):
                    continue
                last[k] = r["want"] / r["poa"] * 1e6
        elif harden:
            if _harden_skip(r):
                continue
            last[k] = r["want"] / r["poa"] * 1e6
        else:
            last[k] = r["want"] / r["poa"] * 1e6
    asks.sort(key=lambda o: o["px"])
    return asks, last

def pairs():
    """Every pair the network supports, plus any other pair seen in the book; pairs with live offers first."""
    asks, _ = book(); n = {}
    for o in asks: n[(o["asset"], (o["chain"] or "").lower())] = n.get((o["asset"], (o["chain"] or "").lower()), 0) + 1
    ps = list(SUPPORTED) + [k for k in n if k not in SUPPORTED]
    return sorted(ps, key=lambda k: -n.get(k, 0)), n

def price_history():
    """One row per filled swap: POA price per 1M POA in the paying asset."""
    out = []
    # WS34 item 2: maker and taker are selected too (only to detect self-fills under the hardening flag); the output row
    # shape is unchanged. Off by default this filter is dormant, so price_history() is byte-identical to 405cd558.
    qr = [dict(r, status="filled") for r in H.q("SELECT offer_id, fill_txid, fill_ts, chain, asset, poa, want, maker, taker FROM swaps WHERE status='filled' AND fill_ts IS NOT NULL AND COALESCE(node_state,'') <> 'held' ORDER BY fill_ts")]
    ref = v2_refunded_ids(qr) | ws47_archived_fill_ids(qr)   # S11.1: v2 dead-fill refunds leave the price history; WS47 item 5: + archived confirmed v1
    harden = _hardening()
    _wa = _wash_analysis(time.time()) if harden else None   # WS34 Addendum 1 (F-05): outlier-excluded counterparty pairs
    for r in qr:
        if r["offer_id"] in ref: continue
        # WS34 item 2: 1000 POA floor + self-fill exclusion; Addendum 1 (F-05): also drop an outlier-excluded wash pair.
        if harden and ((r["poa"] or 0) < MIN_FILL_POA_F or _self_fill(r)
                       or (_pair_key(r) is not None and _pair_key(r) in _wa["excluded_pairs"])): continue
        pm = (r["want"] / r["poa"] * 1e6) if r["poa"] and r["want"] else None
        out.append(dict(ts=r["fill_ts"], asset=(r["asset"] or "").upper() or None, chain=r["chain"], poa=r["poa"], paid=r["want"], price_per_1m_poa=pm, offer_id=r["offer_id"], fill_txid=r["fill_txid"]))
    return out
