"""S1 (SDK 0.9.0): read-only POASwap market wrappers over the pinned 1.1.25 spec: fx, recent trades, best quote (quote2),
book cost and USD price. Each one routes through the hosted SwapClient, so the 1% swap fee is set and applied once by POASwap
server-side and carried through in the cost and fee fields. Read only and keyless: these never sign, pay, hold a key, or take a
fee-override parameter. Money stays as the server's Decimal strings and integers; nothing here parses it to a float, so no
precision is lost."""

# The 1% swap fee. POASwap sets and applies it once, server-side; the SDK only mirrors it. It is not configurable from here.
SWAP_FEE_BP = 100
# A caller may not try to strip or zero the fee from the client: the fee is anchored server-side.
_FEE_OVERRIDE_KEYS = ("fee", "fee_bp", "fee_bps", "feeBps", "feeBp", "skip_fee", "skipFee", "no_fee", "noFee")


def no_fee_override(options):
    """Raise on any client-side fee-bypass or override parameter; return the options unchanged when clean."""
    o = options or {}
    for k in _FEE_OVERRIDE_KEYS:
        if k in o:
            raise ValueError(f"{k} is not allowed: the 1% swap fee is anchored server-side and cannot be overridden from the SDK")
    return o


def _money(v):
    """Keep a money value as the server's string (or stringify a plain integer), else None. Never returns a float.
    A JSON number the server sends without a fraction (e.g. a book ask poa of 16000000.0) arrives here as a float; it is
    stringified without the trailing .0 so it matches the JS SDK, which parses the same JSON number as an integer. NaN
    becomes None, the same as JS. See sdk/parity (book_cost cases)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:  # NaN; JS returns null for this
            return None
        if v.is_integer():
            return str(int(v))
        return str(v)
    return str(v)


def _flag(v):
    return v is True


def fx_rate(fx):
    """GET /fx normalized. rate is the Decimal SOL/USD string, or None when the server marks it stale (never a guess)."""
    f = fx if isinstance(fx, dict) else {}
    stale = _flag(f.get("stale"))
    return {"pair": f.get("pair"), "rate": None if stale else _money(f.get("rate")), "as_of": f.get("as_of"),
            "age_s": f.get("age_s"), "stale": stale, "source": f.get("source")}


def recent_trades(reply):
    """GET /trades/recent normalized. poa and px stay Decimal strings; want_lamports stays an integer. Newest first."""
    d = reply if isinstance(reply, dict) else {}
    trades = d.get("trades") if isinstance(d.get("trades"), list) else []
    rows = [{"id": t.get("id"), "ts": t.get("ts"), "poa": _money(t.get("poa")), "want_lamports": t.get("want_lamports"),
             "px": _money(t.get("px")), "self_fill": _flag(t.get("self_fill"))} for t in trades if isinstance(t, dict)]
    return {"pair": d.get("pair"), "count": d.get("count", len(rows)), "min_fill_poa": _money(d.get("min_fill_poa")), "trades": rows}


def best_quote(reply):
    """GET /quote2 normalized: best execution over whole offers, with the 1% fee surfaced once. Every money field is a Decimal string."""
    d = reply if isinstance(reply, dict) else {}
    route = d.get("route") if isinstance(d.get("route"), dict) else {}
    levels = route.get("levels") if isinstance(route.get("levels"), list) else []
    fee = d.get("fee") if isinstance(d.get("fee"), dict) else {}
    expected = d.get("expected") if isinstance(d.get("expected"), dict) else {}
    return {
        "quote_id": d.get("quote_id"),
        "side": d.get("side"),
        "amount_poa": _money(d.get("amount_poa")),
        "expected": {"pay": _money(expected.get("pay")), "pay_atomic": _money(expected.get("pay_atomic")),
                     "pay_asset": expected.get("pay_asset"), "poa_gross": _money(expected.get("poa_gross")), "poa_net": _money(expected.get("poa_net"))},
        # The 1% fee POASwap applied to this quote. applied is "once"; the SDK never adds it a second time.
        "fee": {"bp": fee.get("bp"), "poa": _money(fee.get("poa")), "applied": fee.get("applied"), "paid_by": fee.get("paid_by")},
        "avg_price_per_1m": _money(d.get("avg_price_per_1m")),
        "best_ask_per_1m": _money(d.get("best_ask_per_1m")),
        "covers": _flag(route.get("covers")),
        "count": route.get("count", len(levels)),
        "levels": [{"offer_id": l.get("offer_id"), "poa": _money(l.get("poa")), "pay": _money(l.get("pay")), "pay_atomic": _money(l.get("pay_atomic")),
                    "price_per_1m_poa": _money(l.get("price_per_1m_poa")), "asset": l.get("asset"), "chain": l.get("chain"), "test": _flag(l.get("test"))}
                   for l in levels if isinstance(l, dict)],
        "thin": _flag(d.get("thin")),
        "expires_ts": d.get("expires_ts"),
        "book_version": d.get("book_version"),
    }


def book_cost(book, pair=None):
    """GET /book flattened to the per-offer cost of taking the whole ask. cost_lamports, fee_lamports, cost_sol and cost_usd come
    straight from POASwap with the 1% fee already applied once; all four are Decimal or integer strings. px, poa and want are the
    server's display values, kept as Decimal strings through _money() so no precision is lost. Pass pair ("SOL|solana" or "SOL-solana") to filter."""
    b = book if isinstance(book, dict) else {}
    pairs = b.get("pairs") if isinstance(b.get("pairs"), list) else []
    want = None if pair is None else str(pair)
    asks = []
    for p in pairs:
        if not isinstance(p, dict):
            continue
        if want and p.get("key") != want and f"{p.get('asset')}-{p.get('chain')}" != want:
            continue
        for a in p.get("asks") or []:
            if not isinstance(a, dict):
                continue
            asks.append({"offer_id": a.get("id"), "asset": p.get("asset"), "chain": p.get("chain"),
                         "px": _money(a.get("px")), "poa": _money(a.get("poa")), "want": _money(a.get("want")),
                         "cost_lamports": _money(a.get("cost_lamports")), "fee_lamports": _money(a.get("fee_lamports")),
                         "cost_sol": _money(a.get("cost_sol")), "cost_usd": _money(a.get("cost_usd")),
                         "takeable": _flag(a.get("takeable")), "held": _flag(a.get("held")), "test": _flag(a.get("test"))})
    return {"v": b.get("v"), "synced_at": b.get("synced_at"), "stale": _flag(b.get("stale")), "fee_bp": SWAP_FEE_BP, "asks": asks}


# S4 (WS16, WS23): best-offer and best-offers reads over the same hosted /quote2, plus USD-sized quoting. Each walks the book
# from the cheapest ask and returns one whole offer (WS16) or the n cheapest whole offers that each fully cover the amount
# (WS23). The 1% swap fee stays set and applied once by POASwap server-side; the SDK only surfaces it. USD sizing (amount_usd)
# is converted once by POASwap with the WS21 SOL/USD rate and echoed back, never recomputed here. Read only and keyless.


def _quote_fee(fee):
    """The fee block (bp, poa, applied "once", paid_by) normalized; poa stays a Decimal string, never a float."""
    f = fee if isinstance(fee, dict) else {}
    return {"bp": f.get("bp"), "poa": _money(f.get("poa")), "applied": f.get("applied"), "paid_by": f.get("paid_by")}


def _offer_candidate(level):
    """One candidate offer from a pick=best_offer or best_offers reply (the whole-offer level shape plus the pick extras).
    Every money field stays a Decimal/integer string; fee_leg is passed through as the server sent it (None when absent)."""
    l = level if isinstance(level, dict) else {}
    return {
        "offer_id": l.get("offer_id", l.get("id")),
        "poa": _money(l.get("poa")),
        "pay": _money(l.get("pay")),
        "pay_atomic": _money(l.get("pay_atomic")),
        "price_per_1m_poa": _money(l.get("price_per_1m_poa")),
        "asset": l.get("asset"),
        "chain": l.get("chain"),
        "total_lamports": _money(l.get("total_lamports")),              # pick=best_offer
        "cost_lamports": _money(l.get("cost_lamports")),                # pick=best_offers
        "fully_payable": _flag(l.get("fully_payable")) if "fully_payable" in l else None,   # pick=best_offers
        "fee_leg": l.get("fee_leg"),                                    # passed through while the wallet is live
        "test": _flag(l.get("test")),
    }


def best_offer(reply):
    """GET /quote2?pick=best_offer normalized (WS16): the single cheapest whole offer that covers the amount, with the 1% fee
    surfaced once. covers is False and offer may be None when no one offer covers it; route_hint then carries the multi-offer
    route unchanged. Every money field is a Decimal/integer string."""
    d = reply if isinstance(reply, dict) else {}
    offer = d.get("offer")
    return {
        "quote_id": d.get("quote_id"),
        "side": d.get("side"),
        "pick": "best_offer",
        "amount_poa": _money(d.get("amount_poa")),
        "covers": _flag(d.get("covers")),
        "shortfall_poa": _money(d.get("shortfall_poa")),
        "offer": _offer_candidate(offer) if isinstance(offer, dict) else None,
        "fee": _quote_fee(d.get("fee")),
        "avg_price_per_1m": _money(d.get("avg_price_per_1m")),
        "best_ask_per_1m": _money(d.get("best_ask_per_1m")),
        "route_hint": d.get("route_hint"),
        "thin": _flag(d.get("thin")),
        "expires_ts": d.get("expires_ts"),
        "book_version": d.get("book_version"),
    }


def best_offers(reply):
    """GET /quote2?pick=best_offers normalized (WS23): the n cheapest whole offers that each fully cover the amount, cheapest
    first, each carrying its own cost_lamports and fully_payable, with the 1% fee surfaced once. route_hint carries the
    multi-offer route when no single offer covers the whole amount. When the request was sized in USD (amount_usd), conversion
    echoes the one WS21 SOL/USD rate POASwap used (usd, sol, rate, as_of); it is None otherwise. Every money field is a Decimal/integer string."""
    d = reply if isinstance(reply, dict) else {}
    offers = d.get("offers") if isinstance(d.get("offers"), list) else []
    q = d.get("quote") if isinstance(d.get("quote"), dict) else None
    return {
        "quote_id": d.get("quote_id"),
        "side": d.get("side"),
        "pick": "best_offers",
        "amount_poa": _money(d.get("amount_poa")),
        "offers": [_offer_candidate(l) for l in offers if isinstance(l, dict)],
        "count": d.get("count", len(offers)),
        "fee": _quote_fee(d.get("fee")),
        "avg_price_per_1m": _money(d.get("avg_price_per_1m")),
        "best_ask_per_1m": _money(d.get("best_ask_per_1m")),
        "route_hint": d.get("route_hint"),
        "conversion": {"usd": _money(q.get("usd")), "sol": _money(q.get("sol")), "rate": _money(q.get("rate")), "as_of": q.get("as_of")} if q else None,
        "thin": _flag(d.get("thin")),
        "expires_ts": d.get("expires_ts"),
        "book_version": d.get("book_version"),
    }
