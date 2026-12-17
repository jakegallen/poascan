"""S1 (SDK 0.9.0): read-only POASwap market wrappers over the pinned 1.1.25 spec: fx, recent trades, best quote (quote2),
book cost and USD price. Each one routes through the hosted SwapClient, so the 1% swap fee is set and applied once by POASwap
server-side and carried through in the cost and fee fields. Read only and keyless: these never sign, pay, hold a key, or take a
fee-override parameter. Money stays as the server's Decimal strings and integers; nothing here parses it to a float, so no
precision is lost."""
import re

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


def _tri_flag(v):
    """A strict bool passes through; any non-bool the server sent (str, int, missing) reads as None, not a silent False."""
    return v if isinstance(v, bool) else None


def _net_poa(expected):
    """S10 item 1: the net POA a quote2 buyer receives after the 1% fee. POASwap sends it under one of three keys across spec
    versions: poa_net (newest), receive_poa, or poa_out. Return the first present, preferring poa_net then receive_poa when more
    than one is sent and they disagree; a present key with a null value is skipped. Kept as a Decimal string through _money(),
    never recomputed from poa_gross and the fee, never a float. None when none of the three is present."""
    e = expected if isinstance(expected, dict) else {}
    for k in ("poa_net", "receive_poa", "poa_out"):
        v = e.get(k)
        if v is not None:
            return _money(v)
    return None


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
                     "pay_asset": expected.get("pay_asset"), "poa_gross": _money(expected.get("poa_gross")), "poa_net": _net_poa(expected)},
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


# S3 (WS14, POASwap #219): read-only live book and trade deltas. The polling fallback GET /book/deltas?since=<v>[&pair=]
# returns {v, events[], resync} (plus a snapshot when resync), small events instead of a fresh ~263 KB book on every change,
# so an agent keeps a local book in step cheaply. Feature-detected: a host without POASWAP_BOOK_DELTAS answers 404 and the
# client returns {"unsupported": True}. Read only and keyless; money stays Decimal strings (px exact, poa 6-decimal) and
# want_lamports an integer, never a float.

# The event types the polling feed carries in events[]. snapshot, resync and hb ride the SSE stream or the resync snapshot, not events[].
BOOK_DELTA_TYPES = ("offer_added", "offer_removed", "offer_changed", "trade")


def _delta_ask(a):
    """One compact ask row (snapshot asks[]): id, px (asset per 1M POA, exact string), poa (6-decimal string), want_lamports (integer) and exp."""
    o = a if isinstance(a, dict) else {}
    return {"id": o.get("id"), "px": _money(o.get("px")), "poa": _money(o.get("poa")), "want_lamports": o.get("want_lamports"), "exp": o.get("exp")}


def _delta_trade(t):
    """One trade row (trade events and snapshot trades[]): the recent-trades shape, money kept as Decimal strings, want_lamports an integer."""
    o = t if isinstance(t, dict) else {}
    return {"id": o.get("id"), "ts": o.get("ts"), "poa": _money(o.get("poa")), "want_lamports": o.get("want_lamports"), "px": _money(o.get("px")), "self_fill": _flag(o.get("self_fill"))}


def _delta_event(ev):
    """One event normalized by its type. A field the server omits (offer_changed carries only what moved) stays absent, never a guess."""
    e = ev if isinstance(ev, dict) else {}
    t = e.get("type")
    out = {"type": t, "v": e.get("v"), "id": e.get("id")}
    if t == "offer_removed":
        out["reason"] = e.get("reason")
        return out
    if t == "trade":
        row = _delta_trade(e)
        row["type"] = t
        row["v"] = e.get("v")
        return row
    # offer_added carries the full ask row; offer_changed only the fields that moved (price, size or expiry).
    if "px" in e:
        out["px"] = _money(e.get("px"))
    if "poa" in e:
        out["poa"] = _money(e.get("poa"))
    if "want_lamports" in e:
        out["want_lamports"] = e.get("want_lamports")
    if "exp" in e:
        out["exp"] = e.get("exp")
    if "created" in e:
        out["created"] = e.get("created")
    return out


def _compact_book(snap):
    """The whole compact book a snapshot or resync carries ({v, pair, asks[], trades[]}), each row normalized by the S3 shapes
    (money a Decimal string, want_lamports an integer). A non-dict or missing list reads as empty, never a guess."""
    s = snap if isinstance(snap, dict) else {}
    return {
        "v": s.get("v"),
        "pair": s.get("pair"),
        "asks": [_delta_ask(a) for a in (s.get("asks") if isinstance(s.get("asks"), list) else []) if isinstance(a, dict)],
        "trades": [_delta_trade(t) for t in (s.get("trades") if isinstance(s.get("trades"), list) else []) if isinstance(t, dict)],
    }


def book_deltas(reply):
    """GET /book/deltas?since=<v>[&pair=] normalized (S3, POASwap #219): the polling fallback for live book and trade deltas.
    Returns {v, resync, events[], snapshot}. events[] are offer_added / offer_removed / offer_changed / trade, each money field
    a Decimal string and want_lamports an integer; offer_removed carries a reason (expired, cancelled, delisted, taken, pending).
    resync is True when the client was too far behind the ring to replay; snapshot then carries the whole compact book
    ({v, pair, asks[], trades[]}) to reload from, else None. Pass the last v you saw as since to get only what changed."""
    d = reply if isinstance(reply, dict) else {}
    events = d.get("events") if isinstance(d.get("events"), list) else []
    snap = d.get("snapshot") if isinstance(d.get("snapshot"), dict) else None
    return {
        "v": d.get("v"),
        "resync": _flag(d.get("resync")),
        "events": [_delta_event(e) for e in events if isinstance(e, dict)],
        "snapshot": _compact_book(snap) if snap else None,
    }


# S10 item 4 (POASwap #219): the live book-deltas SSE route. Feature-detected: a host without POASWAP_BOOK_DELTAS answers 404.
BOOK_DELTAS_STREAM_PATH = "/book/deltas/stream"


def _parse_delta_id(sid):
    """Parse the SSE id POASwap stamps on each book-deltas frame: "v" or "v.<seq>". Returns (v, seq) ints, or (None, None)."""
    if sid is None or sid == "":
        return None, None
    parts = str(sid).split(".")
    v = int(parts[0]) if parts[0].isdigit() else None
    seq = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    return v, seq


def delta_stream_event(frame):
    """Normalize one book-deltas SSE frame ({"event", "id", "data"} from the stream reader) into the S3 delta shapes. snapshot and
    resync carry the whole compact book under "snapshot"; offer_added / offer_removed / offer_changed / trade carry the normalized
    event fields; hb is a heartbeat with no body. v and seq come from the frame id (data["v"] wins for the version when present)."""
    f = frame if isinstance(frame, dict) else {}
    name = f.get("event") or "message"
    data = f.get("data") if isinstance(f.get("data"), dict) else {}
    id_v, seq = _parse_delta_id(f.get("id"))
    if name == "hb":
        return {"event": "hb", "v": id_v, "seq": seq}
    if name in ("snapshot", "resync"):
        return {"event": name, "v": data.get("v", id_v), "seq": seq, "snapshot": _compact_book(data)}
    if name in BOOK_DELTA_TYPES:
        norm = _delta_event({**data, "type": name})
        out = {"event": name, "seq": seq}
        out.update(norm)
        out["v"] = norm.get("v") if norm.get("v") is not None else id_v
        return out
    return {"event": name, "v": id_v, "seq": seq, "data": f.get("data")}


# S10 item 5: the batched pending-state read for a set of takes. POST /my/swaps/pending with {"takes": [{"offer", "ref"?}]}, at
# most 20, each offer a 64-hex id and each ref (when given) a base58 Solana signature. Read only and keyless: no session, no key,
# nothing in a URL; a key-shaped field anywhere in a take is refused before the request leaves. Feature-detected: a host without
# POASWAP_MY_SWAPS_PENDING answers 404 and the client returns {"unsupported": True}.
# The POST route for the batched pending-state read.
MY_SWAPS_PENDING_PATH = "/my/swaps/pending"
# The per-call cap: at most 20 takes in one read.
MY_SWAPS_PENDING_MAX = 20
_PENDING_HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)
# A base58 Solana tx signature (no 0, O, I or l); 64 bytes encodes to about 86 to 88 chars, kept loose on both ends.
_PENDING_SIG_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{64,100}$")
# Any field that looks like key material is refused: this route takes no session and no key, so none should ever be here.
_PENDING_SECRET_KEYS = ("privkey", "private_key", "privateKey", "secret", "secretKey", "secret_key", "seed", "mnemonic", "sk",
                        "keypair", "key", "token", "authorization", "password", "session")


def clean_pending_takes(takes):
    """Validate and reduce caller takes to the wire shape [{"offer", "ref"?}]. Raises ValueError on an empty list, more than 20,
    a bad offer or ref, or any key-shaped field. Returns a fresh list carrying only offer and ref, in input order."""
    if not isinstance(takes, (list, tuple)):
        raise ValueError("takes must be a list of {offer, ref?}")
    if len(takes) == 0:
        raise ValueError("takes must have at least one {offer, ref?}")
    if len(takes) > MY_SWAPS_PENDING_MAX:
        raise ValueError(f"takes is limited to {MY_SWAPS_PENDING_MAX} per call, got {len(takes)}")
    out = []
    for i, t in enumerate(takes):
        row = t if isinstance(t, dict) else {}
        leak = [k for k in _PENDING_SECRET_KEYS if k in row]
        if leak:
            raise ValueError(f"takes[{i}] must not carry key material ({', '.join(leak)}); pass only {{offer, ref?}}")
        offer = row.get("offer") if isinstance(row.get("offer"), str) else (row.get("offer_id") if isinstance(row.get("offer_id"), str) else None)
        if not offer or not _PENDING_HEX64.match(offer):
            raise ValueError(f"takes[{i}].offer must be a 64-hex offer id")
        one = {"offer": offer}
        ref = row.get("ref")
        if ref is not None:
            if not isinstance(ref, str) or not _PENDING_SIG_RE.match(ref):
                raise ValueError(f"takes[{i}].ref must be a base58 Solana signature when given")
            one["ref"] = ref
        out.append(one)
    return out


def _pending_row(r):
    """Normalize one /my/swaps/pending row. Money (poa) stays a Decimal string; the three state flags are strict booleans when the
    server sent a bool and None otherwise (a non-bool is unknown, not False); payment is passed through only when the server sent it."""
    o = r if isinstance(r, dict) else {}
    out = {
        "offer_id": o.get("offer_id", o.get("offer")),
        "offer_state": o.get("offer_state", o.get("state")),
        "label": o.get("label"),
        "filled": _tri_flag(o.get("filled")),
        "refunded": _tri_flag(o.get("refunded")),
        "pending": _tri_flag(o.get("pending")),
        "poa": _money(o.get("poa")),
    }
    if "payment" in o:
        out["payment"] = o["payment"]
    return out


def pending_swaps(reply):
    """POST /my/swaps/pending normalized: the per-take pending state in input order under "rows". The server echoes rows under
    rows, swaps or takes (or a bare list); each is normalized, poa kept as a Decimal string. Nothing here signs, pays or holds a key."""
    d = reply if isinstance(reply, dict) else {}
    if isinstance(reply, list):
        rows = reply
    elif isinstance(d.get("rows"), list):
        rows = d["rows"]
    elif isinstance(d.get("swaps"), list):
        rows = d["swaps"]
    elif isinstance(d.get("takes"), list):
        rows = d["takes"]
    else:
        rows = []
    return {"rows": [_pending_row(r) for r in rows]}
