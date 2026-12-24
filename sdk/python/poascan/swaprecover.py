"""WS30 item 4 (WS26 items 2 and 3, spec jakegallen/poascan#323): recovery readers that never let the SDK sign a second payment.

  item 2: a placeholder swap-fill / swap-cancel body (for example {"epoch": None} with no offer) is re-read from minepoa
          GET /api/explorer/tx/<id>, bounded and cached; a final swap-cancel reads cancelled, never expired-by-guess.
  item 3: before re-signing a take that hung past settling, read GET /api/swap-v2-intents/<offer> (and the stored take:<offer>
          record); if this taker already holds an intent or a fill, adopt it and never sign a second payment.

PURE helpers do no I/O; the one client helper reads minepoa once (bounded) and caches. The SDK never signs or broadcasts."""

from .swapintent import read_v2_intent_list


def _lc(v):
    return v.strip().lower() if isinstance(v, str) else ""


def _str(v):
    return v.strip() if isinstance(v, str) else ""


def swap_tx_placeholder(body):
    """True when a swap-fill / swap-cancel tx body is a placeholder with no real content: not a dict, or an {"epoch": None} (or
    epoch-absent) body with no offer id, state, kind or cancelled/filled signal. A placeholder must be re-read from the explorer. PURE."""
    if not isinstance(body, dict):
        return True
    has_offer = bool(_str(body.get("offer")) or _str(body.get("offer_id")))
    has_state = bool(_lc(body.get("state")) or _lc(body.get("kind")) or _lc(body.get("type")) or body.get("cancelled") is True or body.get("filled") is True or body.get("refunded") is True)
    epoch_missing = body.get("epoch") is None
    return epoch_missing and not has_offer and not has_state


def read_swap_tx(body):
    """Normalize a swap-fill / swap-cancel tx body. Returns {kind, state, offer, epoch, placeholder, final}. A swap-cancel reads state
    "cancelled" (never "expired" by guess); a swap-fill reads "filled". An unrecognized body is state None (unknown), never expired. PURE."""
    r = body if isinstance(body, dict) else {}
    kind = _lc(r.get("kind") or r.get("type")) or None
    offer = _str(r.get("offer")) or _str(r.get("offer_id")) or None
    epoch = r.get("epoch") if isinstance(r.get("epoch"), (int, float)) and not isinstance(r.get("epoch"), bool) else None
    state = _lc(r.get("state")) or None
    if not state:
        if r.get("cancelled") is True or (kind and "cancel" in kind):
            state = "cancelled"
        elif r.get("filled") is True or (kind and "fill" in kind):
            state = "filled"
        elif r.get("refunded") is True:
            state = "refunded"
    final = r.get("final") is True or state in ("cancelled", "filled", "refunded")
    return {"kind": kind, "state": state, "offer": offer, "epoch": epoch, "placeholder": swap_tx_placeholder(r), "final": final}


def resolve_swap_tx(minepoa, tx_id, body, cache=None, signal=None):
    """WS26 item 2: resolve a placeholder swap-fill / swap-cancel body. When the body is NOT a placeholder, returns read_swap_tx(body)
    with resolved=False. When it IS a placeholder, reads minepoa GET /api/explorer/tx/<id> once (bounded), caches it in `cache` by id,
    and returns the resolved reading. A failed or missing explorer read leaves state unknown (never expired-by-guess). Never raises.
    Returns read_swap_tx(...) plus {resolved, cached, unreadable}."""
    if cache is None:
        cache = {}
    read = read_swap_tx(body)
    if not read["placeholder"]:
        return {**read, "resolved": False, "cached": False, "unreadable": False}
    key = _str(tx_id)
    if key and key in cache:
        return {**read_swap_tx(cache[key]), "resolved": True, "cached": True, "unreadable": False}
    fetched = None
    try:
        if key and minepoa is not None and hasattr(minepoa, "read"):
            fetched = minepoa.read(f"/api/explorer/tx/{key}")
    except Exception:
        fetched = None
    if isinstance(fetched, dict):
        if key:
            cache[key] = fetched
        return {**read_swap_tx(fetched), "resolved": True, "cached": False, "unreadable": False}
    return {**read, "resolved": False, "cached": False, "unreadable": True}


def v2_hung_take_recovery(intent_list=None, stored=None, taker=None):
    """WS26 item 3: decide whether a hung take may be re-signed, or whether this taker already holds an intent or a fill to adopt. PURE:
    no network; pass the GET /api/swap-v2-intents/<offer> reply and the stored take:<offer> record you already read. A stored fill or a
    stored ref matching an active row, or an active row by this taker, means adopt (never re-sign); an active row by another taker means
    do not re-sign; no active intent and nothing stored means a re-sign is safe. Returns {adopt, resign, reason, ref, state, by_you}."""
    lst = read_v2_intent_list(intent_list)
    me = _str(taker)
    st = stored if isinstance(stored, dict) else {}
    stored_ref = _str(st.get("ref") or st.get("payment_ref") or st.get("paymentRef"))
    stored_fill = bool(_str(st.get("fill_txid") or st.get("fillTxid")) or st.get("fill") is not None)

    if stored_fill:
        return {"adopt": True, "resign": False, "reason": "a fill is already stored for this take: adopt it, never sign a second payment", "ref": stored_ref or None, "state": "fill_stored", "by_you": True}

    mine_row = next((r for r in lst["rows"] if r["active"] and _str(r["taker"]) == me), None) if me else None
    if mine_row:
        return {"adopt": True, "resign": False, "reason": "this taker already holds an active intent for the offer: adopt it, never re-sign", "ref": mine_row["ref"] or stored_ref or None, "state": mine_row["state"], "by_you": True}

    ref_row = next((r for r in lst["rows"] if r["active"] and _str(r["ref"]) == stored_ref), None) if stored_ref else None
    if ref_row:
        return {"adopt": True, "resign": False, "reason": "an active intent matches the stored take ref: adopt it, never re-sign", "ref": stored_ref, "state": ref_row["state"], "by_you": True}

    if lst["active_count"] > 0:
        return {"adopt": False, "resign": False, "reason": "an active intent is held by another taker: do not re-sign", "ref": None, "state": "spoken_for", "by_you": False}

    return {"adopt": False, "resign": True, "reason": "no active intent and nothing stored: nothing was paid, a re-sign is safe", "ref": None, "state": "free", "by_you": False}
