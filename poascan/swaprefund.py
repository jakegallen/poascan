"""Read-only auto-refund view (1.26.409). Rows come from a named field on close records once that field exists.
CLOSE_FIELD stays unset until the field is named on a public close; this module does not guess it. Cap 20."""
from . import analytics as A
from .ui import E, addr_link, intc, poa, table, utc, na, card, flag, rel

# Set to the close-record field name when a public close names refunds. None: show the empty state, never invent rows.
CLOSE_FIELD = None
PAGE = 20
PHASE_LABEL = {"awaiting-landing": "Awaiting landing", "landed-awaiting-quorum": "Awaiting quorum"}

def swap_v2_state(p=None, now=None):
    """'Shipped, not active' until /api/params carries swap_v2_from_ts. Never reports the feature as on before that key exists.
    After the key appears, 'Active from <time>' once the timestamp has passed, else still 'Shipped, not active'."""
    import time
    if p is None: p = A.params()
    ts = (p or {}).get("swap_v2_from_ts") if isinstance(p, dict) else None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return dict(state="shipped", label="Shipped, not active", from_ts=None)
    now = now if now is not None else time.time()
    if now < ts:
        return dict(state="shipped", label="Shipped, not active", from_ts=int(ts))
    return dict(state="active", label="Active from " + utc(ts, "%b %d %H:%M"), from_ts=int(ts))

def _rows_from_close(rec, field):
    """Offer rows under one close's named field. Accepts a list of dicts; unknown shapes are skipped, not guessed."""
    blob = rec.get(field) if isinstance(rec, dict) else None
    if blob is None and isinstance(rec.get("basis"), dict):
        blob = rec["basis"].get(field)
    if not isinstance(blob, list):
        return []
    epoch = rec.get("epoch")
    height = rec.get("height") or rec.get("close_height") or rec.get("checkpoint_height")
    out = []
    for r in blob:
        if not isinstance(r, dict):
            continue
        offer = r.get("offer_id") or r.get("offer") or r.get("id")
        maker = r.get("maker") or r.get("addr") or r.get("address")
        amount = r.get("amount") or r.get("poa") or r.get("qty")
        txid = r.get("refund_txid") or r.get("txid")
        h = r.get("close_height") or r.get("height") or height
        if not offer and not maker:
            continue
        out.append(dict(offer=offer, maker=maker, amount=amount, close_height=h, refund_txid=txid, epoch=epoch,
                        close_ts=rec.get("close_ts") or rec.get("ts")))
    return out

def refunds(limit=PAGE):
    """Up to `limit` auto-refund rows, newest close first. Empty while CLOSE_FIELD is unset or no close carries it."""
    if not CLOSE_FIELD:
        return []
    out = []
    for rec in reversed(list(A.epoch_rows() or [])):
        out.extend(_rows_from_close(rec, CLOSE_FIELD))
        if len(out) >= limit:
            break
    return out[:limit]

def fee_text(p=None):
    """The swap fee, once, from swap_fee_bp (100 is 1%)."""
    if p is None: p = A.params()
    bp = (p or {}).get("swap_fee_bp") if isinstance(p, dict) else None
    try: bp = int(bp)
    except (TypeError, ValueError): return None
    if bp % 100 == 0: return f"{bp // 100}%"
    return f"{bp / 100:g}%"

def state_html(o):
    """1.26.448: one state cell for a swap offer row (from /api/v1/swaps fields, nothing inferred). Pending (node held)
    carries the one warning, Payment not landed, unless payment_landed is true (then Landed). Released only when the
    node says filled. A node read older than its stale window gets a Stale tag. On Pending, a published payment
    attestations count shows when present (the older qualified_attestations or a fill_attestations integer is used
    if the new count is missing). An older phase, if still published, shows as Awaiting landing or Awaiting quorum."""
    lab = o.get("state_label") or (o.get("status") or "").capitalize() or "···"
    out = f'<span class="swst swst-{E(o.get("status") or "")}">{E(lab)}</span>'
    if o.get("warning"):
        out += f' <span class="tag warn">{E(o["warning"])}</span>'
    if (o.get("status") == "held" or o.get("state_label") == "Pending"):
        if o.get("payment_landed") is True:
            out += ' <span class="tag">Landed</span>'
        pl = PHASE_LABEL.get(o.get("phase")) if isinstance(o.get("phase"), str) else None
        if pl:
            out += f' <span class="tag">{E(pl)}</span>'
        qa = o.get("payment_attestations")
        if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
            qa = o.get("qualified_attestations")
        if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
            fa = o.get("fill_attestations")
            qa = fa if isinstance(fa, int) and not isinstance(fa, bool) and fa >= 0 else None
        if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
            out += f' <span class="tag">{E("1 attestation" if qa == 1 else str(qa) + " attestations")}</span>'
    if o.get("node_state_stale"):
        out += " " + flag("Stale", "Last node read " + (o.get("node_state_at") or "unknown") + ". Showing a saved copy.")
    return out

def fills(offset=0):
    """Offers with a fill: Pending (node held) first, then fills newest first. 20 a page."""
    from . import swapclient as SC
    rows = [r for r in (SC.offers() or []) if r.get("status") in ("held", "filled")]
    rows.sort(key=lambda r: (r.get("status") != "held", -int(r.get("fill_ts") or r.get("created_ts") or 0)))
    total = len(rows); off = max(0, int(offset or 0))
    if total and off >= total: off = (total - 1) // PAGE * PAGE
    return rows[off:off + PAGE], total, off

def fills_card(offset=0, names=None):
    from .govhub import pager
    rows, total, off = fills(offset)
    if not rows:
        return card("Fills", na("No fills yet."), id="fills")
    def offer(r):
        o = r.get("offer_id") or ""
        return f'<a class="mono" href="/tx/{E(o)}">{E(o[:10])}</a>' if o else "···"
    def when(r):
        t = r.get("fill_ts") or r.get("created_ts")
        return rel(int(t)) if t else "···"
    body = table(["Offer", "Maker", "POA", "State", "When"],
                 [[offer(r), addr_link(r.get("maker"), names, (6, 4)) if r.get("maker") else "···",
                   poa(r["poa"]) if r.get("poa") is not None else "···", state_html(r), when(r)] for r in rows], cls="wrapt")
    pg = pager(total, off, lambda o: "/swaps" + (f"?offset={o}" if o else "") + "#fills")
    return card("Fills", body + pg, id="fills")

def page_html(qs=None):
    """/swaps explorer body: fee, swap v2 state, auto-refund rows or the empty state. Trading stays on POASwap."""
    p = A.params()
    v2 = swap_v2_state(p)
    fee = fee_text(p)
    ev = p.get("escrow_autorefund_from_epoch") if isinstance(p, dict) else None
    per = p.get("escrow_autorefund_per_close") if isinstance(p, dict) else None
    figs = []
    if fee: figs.append(("Fee", fee))
    figs.append(("v2", v2["label"]))
    if isinstance(ev, int): figs.append(("From", f"E{ev}"))
    if isinstance(per, int): figs.append(("Per close", f"{per:,}"))
    from . import kit as KIT
    head = KIT.figs(figs) if figs else ""
    rows = refunds()
    names = A.forum_names()
    if not rows:
        body = na("No close has named refunds yet.")
    else:
        def maker(r):
            a = r.get("maker")
            return addr_link(a, names, (8, 6)) if a else "···"
        def offer(r):
            o = r.get("offer")
            return f'<span class="mono">{E(str(o)[:16])}</span>' if o else "···"
        def tx(r):
            t = r.get("refund_txid")
            return f'<a class="mono" href="/tx/{E(t)}">{E(str(t)[:10])}...</a>' if t else "···"
        body = table(["Offer", "Maker", "Amount", "Close height", "Refund tx"],
                     [[offer(r), maker(r), poa(r["amount"]) if r.get("amount") is not None else "···",
                       intc(r["close_height"]) if r.get("close_height") is not None else "···", tx(r)]
                      for r in rows], cls="wrapt")
    try:
        off = max(0, int(((qs or {}).get("offset") or ["0"])[0]))
    except (TypeError, ValueError):
        off = 0
    return head + fills_card(off, names) + card("Refunds", body)

def page(qs=None):
    from . import views as V
    return V.page("Swaps", '<div class="sechead"><h1>Swaps</h1></div>' + page_html(qs), "/network")
