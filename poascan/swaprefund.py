"""Read-only auto-refund view. Rows come from basis.escrow_refunds on close records (offer, maker, amount;
txid or refund_txid when present). Cap 20, then Next. Parses unknown shapes without failing."""
import contextlib
from . import analytics as A
from . import swapv2 as _SV2
from .ui import E, addr_link, poa, table, utc, na, card, flag, rel, lt

def _round10():
    """WS29: POASCAN_SWAP_V2_ROUND10_FIXES on (with POASCAN_SWAP_V2). Off by default, so the Fills stale banner is
    byte-identical to 5950071d."""
    try:
        return _SV2.round10_on()
    except Exception:
        return False

def _round11():
    """WS31: POASCAN_SWAP_V2_ROUND11_FIXES on (with POASCAN_SWAP_V2). Off by default, so the per-row Stale tag is
    byte-identical to 8864e027."""
    try:
        return _SV2.round11_on()
    except Exception:
        return False

# Named field on a public close (basis.escrow_refunds, or the same key at the top of the record).
CLOSE_FIELD = "escrow_refunds"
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

def _amt(v):
    """A published amount: number or numeric string. Garbage is None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        t = v.strip()
        if not t:
            return None
        try:
            return float(t)
        except ValueError:
            return None
    return None

def _rows_from_close(rec, field):
    """Offer rows under one close's named field. Accepts a list of dicts; unknown shapes are skipped, not guessed.
    Real published shape is {offer, maker, amount}. Also accepts offer_id, id, txid, refund_txid, qty, poa."""
    if not isinstance(rec, dict):
        return []
    blob = rec.get(field)
    if blob is None and isinstance(rec.get("basis"), dict):
        blob = rec["basis"].get(field)
    if not isinstance(blob, list):
        return []
    epoch = rec.get("epoch")
    height = rec.get("height") or rec.get("close_height") or rec.get("checkpoint_height")
    segment = rec.get("segment")
    out = []
    for r in blob:
        if not isinstance(r, dict):
            continue
        offer = r.get("offer_id") or r.get("offer") or r.get("id")
        if isinstance(offer, bool) or offer is None:
            offer = None
        else:
            offer = str(offer).strip() or None
        maker = r.get("maker") or r.get("addr") or r.get("address")
        if isinstance(maker, bool) or not maker:
            maker = None
        amount = _amt(r.get("amount") if "amount" in r else r.get("poa") if "poa" in r else r.get("qty"))
        txid = r.get("refund_txid") or r.get("txid")
        if isinstance(txid, bool) or not txid:
            txid = None
        else:
            txid = str(txid).strip() or None
        h = r.get("close_height") or r.get("height") or height
        if not offer and not maker:
            continue
        out.append(dict(offer=offer, maker=maker, amount=amount, close_height=h, refund_txid=txid, epoch=epoch,
                        close_ts=rec.get("close_ts") or rec.get("ts"), segment=segment))
    return out

def _close_records():
    """Slim close records across segments, oldest first. basis.escrow_refunds stays on the slim record (only pending is split out)."""
    out = []
    try:
        from . import segments as SG
        nums = list(getattr(SG, "NUMBERS", None) or [None])
    except Exception:
        nums = [None]
    for n in nums:
        try:
            ctx = SG.use(n) if n is not None else contextlib.nullcontext()
            with ctx:
                for rec in (A.epochs_raw() or []):
                    if isinstance(rec, dict):
                        row = dict(rec)
                        if n is not None and "segment" not in row:
                            row["segment"] = n
                        out.append(row)
        except Exception:
            continue
    out.sort(key=lambda r: (int(r.get("ts") or r.get("close_ts") or 0), int(r.get("epoch") or 0)))
    return out

def _all_refunds():
    if not CLOSE_FIELD:
        return []
    out = []
    for rec in reversed(_close_records()):
        out.extend(_rows_from_close(rec, CLOSE_FIELD))
    return out

def refunds(limit=PAGE, offset=0):
    """Up to `limit` auto-refund rows, newest close first, after `offset`. Empty when no close carries escrow_refunds."""
    rows = _all_refunds()
    off = max(0, int(offset or 0))
    if limit is None:
        return rows[off:]
    return rows[off:off + int(limit)]

def _close_records_strict():
    """WS46 item 5: like _close_records but PROPAGATES a close-record read error (A.epochs_raw or a segment context
    raising) instead of swallowing it per segment, so a WS46-only caller can tell an EMPTY published set apart from a
    FAILED read. Never used by any existing caller (refund_by_offer keeps _close_records' swallow-and-continue contract)."""
    out = []
    try:
        from . import segments as SG
        nums = list(getattr(SG, "NUMBERS", None) or [None])
    except Exception:
        nums = [None]
    for n in nums:
        ctx = SG.use(n) if n is not None else contextlib.nullcontext()
        with ctx:
            for rec in (A.epochs_raw() or []):
                if isinstance(rec, dict):
                    row = dict(rec)
                    if n is not None and "segment" not in row:
                        row["segment"] = n
                    out.append(row)
    out.sort(key=lambda r: (int(r.get("ts") or r.get("close_ts") or 0), int(r.get("epoch") or 0)))
    return out

def refund_by_offer_strict():
    """WS46 item 5: refund_by_offer that PROPAGATES a close-record read failure instead of swallowing it to {}, so the
    WS46 write path can fail closed and record NO evidence that cycle. Returns the SAME map refund_by_offer returns on a
    clean read (an empty {} when no close carries escrow_refunds, or CLOSE_FIELD is unset); RAISES when the underlying
    close-record read raises. refund_by_offer and every other caller keep the existing {}-on-error contract unchanged."""
    if not CLOSE_FIELD:
        return {}
    rows = []
    for rec in reversed(_close_records_strict()):
        rows.extend(_rows_from_close(rec, CLOSE_FIELD))
    return _by_offer(rows)

def _by_offer(rows):
    """{offer_id: escrow_refund API object}, first (newest) close wins. Pure over the pre-read rows."""
    out = {}
    for r in rows:
        oid = r.get("offer")
        if not oid or oid in out:
            continue
        item = {}
        if r.get("offer"):
            item["offer"] = r["offer"]
        if r.get("amount") is not None:
            item["amount"] = r["amount"]
        if r.get("maker"):
            item["maker"] = r["maker"]
        if r.get("epoch") is not None:
            try:
                item["epoch"] = int(r["epoch"])
            except (TypeError, ValueError):
                pass
        ts = r.get("close_ts")
        if ts:
            try:
                item["close_ts"] = time_iso(int(ts))
            except (TypeError, ValueError):
                pass
        if r.get("refund_txid"):
            item["refund_txid"] = r["refund_txid"]
        if r.get("close_height") is not None:
            item["close_height"] = r["close_height"]
        if item:
            out[oid] = item
    return out

def refund_by_offer():
    """{offer_id: escrow_refund API object} for offers named in close escrow_refunds. First (newest) close wins. Keeps
    the {}-on-error contract (_close_records swallows a read error per segment); every existing caller is unchanged."""
    return _by_offer(_all_refunds())

def time_iso(ts):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))

def fee_text(p=None):
    """The swap fee, once, from swap_fee_bp (100 is 1%)."""
    if p is None: p = A.params()
    bp = (p or {}).get("swap_fee_bp") if isinstance(p, dict) else None
    try: bp = int(bp)
    except (TypeError, ValueError): return None
    if bp % 100 == 0: return f"{bp // 100}%"
    return f"{bp / 100:g}%"

def _landed_true(o):
    if o.get("payment_landed") is True:
        return True
    if o.get("payment_landed_at"):
        return True
    return False

def _is_v2_row(o):
    return bool(_SV2.swap_v2_on() and isinstance(o, dict) and o.get("version") == 2)

def _attest_pair(o):
    ap = o.get("attestation_progress") if isinstance(o, dict) else None
    if not isinstance(ap, dict):
        return None
    q, req = ap.get("qualified"), ap.get("required")
    if (isinstance(q, int) and not isinstance(q, bool) and q >= 0
            and isinstance(req, int) and not isinstance(req, bool) and req > 0):
        return q, req
    return None

def _parse_ts(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    if isinstance(v, str) and v.strip():
        try:
            n = int(v.strip())
            return n if n > 0 else None
        except ValueError:
            from .ui import iso_ts
            return iso_ts(v)
    return None

def state_html(o, counts=True, stale=True):
    """1.26.448: one state cell for a swap offer row (from /api/v1/swaps fields, nothing inferred). Pending (node held)
    carries the one warning, Payment not landed, unless payment_landed is true (then Landed). Released only when the
    node says filled. A node read older than its stale window gets a Stale tag. On Pending, a published payment
    attestations count shows when present (the older qualified_attestations or a fill_attestations integer is used
    if the new count is missing). An older phase, if still published, shows as Awaiting landing or Awaiting quorum.
    When POASCAN_SWAP_V2 is on and the row is v2, renders the v2 badge, v2 outcome/reservation tags and attestation
    progress pair; flag off or v1 stays byte-identical. A v2 Settling row reads Filled, settling in the UI; the JSON
    state_label stays Settling. stale=False omits the per-row Stale tag (the Fills card shows one notice instead)."""
    v2 = _is_v2_row(o)
    lab = o.get("state_label") or (o.get("status") or "").capitalize() or "···"
    cls = o.get("status") or ""
    if v2:
        if o.get("outcome") == "refunded_dead_fill" or lab == "Refunded":
            cls = "refunded"
        elif lab == "Settling":
            cls = "settling"
        elif o.get("outcome") == "released" or lab == "Released":
            cls = "released"
    disp = "Filled, settling" if (v2 and lab == "Settling") else lab
    out = f'<span class="swst swst-{E(cls)}">{E(disp)}</span>'
    if v2:
        out += ' <span class="tag v2">v2</span>'
        if o.get("outcome") == "refunded_dead_fill":
            out += ' <span class="tag warn">Dead fill</span>'
        if o.get("status") == "open":
            rs = o.get("reservation_state")
            if rs in _SV2.HOLD_STATES:
                out += f' <span class="tag warn">{E(rs.capitalize())}</span>'
                from .takesview import PATH_LABEL
                tp = o.get("reservation_take_path")
                if tp in PATH_LABEL:
                    out += f' <span class="tag">{E(PATH_LABEL[tp])}</span>'
            elif o.get("takeable") is True:
                out += ' <span class="tag ok">Takeable</span>'
            elif o.get("takeable") is False:
                out += ' <span class="tag">Cutoff</span>'
    if o.get("warning"):
        out += f' <span class="tag warn">{E(o["warning"])}</span>'
    if counts and (o.get("status") == "held" or o.get("state_label") == "Pending" or (v2 and lab == "Settling")):
        if _landed_true(o):
            out += ' <span class="tag">Landed</span>'
        pl = PHASE_LABEL.get(o.get("phase")) if isinstance(o.get("phase"), str) else None
        if pl:
            out += f' <span class="tag">{E(pl)}</span>'
        # WS9 item 4 (POASCAN_SWAP_V2 + a v2 offer only): qualified_attestations is the qualifying external-final count;
        # payment_attestations is NOT it (go.md: it counts every attester whatever the check), so for a v2 offer it is
        # never read as progress toward k. Flag off OR a v1 offer keeps the original payment_attestations-first order, so
        # flag-off live behavior is byte-identical.
        if v2:
            ap = _attest_pair(o)
            if ap is not None:
                q, req = ap
                tcls = "tag ok" if q >= req else "tag"
                out += f' <span class="{tcls}">{q}/{req} attested</span>'
            else:
                qa = o.get("qualified_attestations")
                if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
                    fa = o.get("fill_attestations")
                    qa = fa if isinstance(fa, int) and not isinstance(fa, bool) and fa >= 0 else None
                if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
                    out += f' <span class="tag">{E("1 attestation" if qa == 1 else str(qa) + " attestations")}</span>'
        else:
            qa = o.get("payment_attestations")
            if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
                qa = o.get("qualified_attestations")
            if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
                fa = o.get("fill_attestations")
                qa = fa if isinstance(fa, int) and not isinstance(fa, bool) and fa >= 0 else None
            if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
                out += f' <span class="tag">{E("1 attestation" if qa == 1 else str(qa) + " attestations")}</span>'
    # WS31 item 2d: with the flag on, a settled row (the node says filled, or a final fill is linked) is not a saved copy
    # of an unknown state, so the per-row "Stale" tag is suppressed here too (covering the History card via takes_card,
    # the Open v2 card and the /tx offer detail, all of which render through state_html with the default stale=True). The
    # tag still prints for a genuinely-unknown-and-old row. The JSON node_state_stale field is untouched. Flag off this
    # is any(node_state_stale), byte-identical to 8864e027.
    if stale and o.get("node_state_stale") and not (_round11() and (o.get("node_state") == "filled" or o.get("fill_txid"))):
        out += " " + flag("Stale", "Last node read " + (o.get("node_state_at") or "unknown") + ". Showing a saved copy.")
    return out

def held_detail_rows(o):
    """Terse kv rows for a held offer on the /tx swap detail: Payment landed, and attestation counts. Absent fields are omitted."""
    if not o or not (o.get("status") == "held" or o.get("state_label") == "Pending"):
        return []
    rows = []
    ts = _parse_ts(o.get("payment_landed_at"))
    if ts:
        rows.append(("Payment landed", lt(ts)))
    elif o.get("payment_landed") is True:
        rows.append(("Payment landed", "Yes"))
    elif o.get("payment_landed") is False:
        rows.append(("Payment landed", "No"))
    # WS9 item 4: a v2 offer with the flag on shows the qualifying external-final count (Qualified attestations); flag off
    # OR a v1 offer keeps the original Payment attestations label and payment_attestations-first order (byte-identical).
    if _is_v2_row(o):
        ap = _attest_pair(o)
        if ap is not None:
            rows.append(("Qualified attestations", f"{ap[0]} / {ap[1]}"))
        else:
            qa = o.get("qualified_attestations")
            if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
                rows.append(("Qualified attestations", str(qa)))
    else:
        qa = o.get("payment_attestations")
        if not (isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0):
            qa = o.get("qualified_attestations")
        if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
            rows.append(("Payment attestations", str(qa)))
    fa = o.get("fill_attestations")
    if isinstance(fa, int) and not isinstance(fa, bool) and fa >= 0:
        rows.append(("Fill attestations", str(fa)))
    elif isinstance(fa, list):
        rows.append(("Fill attestations", str(len(fa))))
    return rows

def v2_detail_rows(o, intents=None, held=False):
    """Terse kv rows for a v2 attested offer on /tx detail: release mode/threshold/eligibility, attestation progress
    (when not already in held_detail_rows), dead-fill refund time, deadlines, reservation expiry and intents.
    Returns [] when POASCAN_SWAP_V2 is off or the offer is not v2."""
    if not _is_v2_row(o):
        return []
    rows = []
    rel_block = o.get("release") if isinstance(o.get("release"), dict) else None
    rel_parts = []
    if o.get("release_mode") == "attested":
        rel_parts.append("Attested")
    k = rel_block.get("external_final_k") if rel_block else None
    if isinstance(k, int) and not isinstance(k, bool) and k > 0:
        rel_parts.append(f"k = {k}")
    elig = rel_block.get("release_eligible") if rel_block else None
    if elig is True:
        rel_parts.append('<span class="tag ok">Eligible</span>')
    elif elig is False:
        rel_parts.append('<span class="tag">Pending quorum</span>')
    if rel_parts:
        txt = " · ".join(p for p in rel_parts if not p.startswith("<"))
        tags = " ".join(p for p in rel_parts if p.startswith("<"))
        rows.append(("Release", (txt + (" " + tags if tags else "")) if txt else tags))
    if not held:
        ap = _attest_pair(o)
        if ap is not None:
            rows.append(("Qualified attestations", f"{ap[0]} / {ap[1]}"))
    if o.get("outcome") == "refunded_dead_fill":
        rts = _parse_ts(o.get("refund_at"))
        rows.append(("Refund", lt(rts) if rts else "Escrow returned"))
    dls = rel_block.get("deadlines") if rel_block and isinstance(rel_block.get("deadlines"), dict) else None
    if dls:
        for key, label in (("fill_deadline_ts", "Fill deadline"),
                           ("attest_deadline_ts", "Attest deadline"),
                           ("deadfill_refund_after_ts", "Refund after")):
            ts = _parse_ts(dls.get(key))
            if ts:
                rows.append((label, lt(ts)))
    ru = _parse_ts(o.get("reserved_until"))
    if ru:
        rows.append(("Reserved until", lt(ru)))
    if isinstance(intents, list) and intents:
        from .takesview import PATH_LABEL
        chips = []
        shown = 0
        for item in intents:
            if not isinstance(item, dict):
                continue
            if shown >= 10:
                break
            st = str(item.get("state") or "intent").strip()
            tcls = "tag warn" if st in _SV2.HOLD_STATES else "tag"
            chip = f'<span class="{tcls}">{E(st.capitalize())}</span>'
            tp = item.get("take_path")
            if tp in PATH_LABEL:
                chip += f' <span class="tag">{E(PATH_LABEL[tp])}</span>'
            cts = _parse_ts(item.get("created"))
            if cts:
                chip += f' <span class="dim">{rel(cts)}</span>'
            chips.append(f'<span>{chip}</span>')
            shown += 1
        extra = sum(1 for x in intents if isinstance(x, dict)) - shown
        if extra > 0:
            chips.append(f'<span class="dim">+{extra} more</span>')
        if chips:
            rows.append(("Intents", f'<div class="v2-intents">{" ".join(chips)}</div>'))
    return rows

def _ws47_offers(rows):
    """WS47 MF2 (flag off: identity, byte-identical): route the server-rendered /swaps offer rows through the SAME shared
    durable archive-exclusion predicate the API uses, via the swapclient door (swaprefund must not import the swap package
    directly - the top-level boundary), so a filled or open confirmed-v1 offer is dropped from the page's Open v2, Fills and
    Takes cards BEFORE counting and pagination, matching the API (and a store-mislabelled durable v2 is relabelled 2 and
    kept). Reuses the shared predicate, not a parallel check. Never raises."""
    try:
        from . import swapclient as SC
        return SC.ws47_filter(rows)
    except Exception:
        return rows

def fills(offset=0):
    """Offers with a fill: Pending (node held) first, then fills newest first. 20 a page."""
    from . import swapclient as SC
    rows = _ws47_offers([r for r in (SC.offers() or []) if r.get("status") in ("held", "filled")])   # WS47 MF2: drop archived confirmed v1 BEFORE counting/pagination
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
    from . import takesview as TV, makerrec as MR
    def _stale_shown(r):
        # WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 2: a node_state_stale row whose settlement is already known (the node
        # says filled, or a final fill is linked) is not a saved copy of an unknown state, so it must not trigger the
        # banner. Off by default this is any(node_state_stale), byte-identical to 5950071d.
        if not r.get("node_state_stale"):
            return False
        if _round10() and (r.get("node_state") == "filled" or r.get("fill_txid")):
            return False
        return True
    notice = '<p class="cov dim small swapstale">Stale. Showing a saved copy.</p>' if any(_stale_shown(r) for r in rows) else ""
    body = table(["Offer", "Maker", "POA", "State", "Takes", "Path", "Record", "When"],
                 [[offer(r), addr_link(r.get("maker"), names, (6, 4)) if r.get("maker") else "···",
                   poa(r["poa"]) if r.get("poa") is not None else "···", state_html(r, stale=False), TV.chips(r.get("takes")),
                   TV.path_html(r.get("take_path")), MR.html(r["maker"], "rate") if r.get("maker") else "···", when(r)] for r in rows],
                 cls="wrapt", pri=[0, 2, 3], usd=(2,))
    pg = pager(total, off, lambda o: "/swaps" + (f"?offset={o}" if o else "") + "#fills")
    return card("Fills", notice + body + pg, id="fills")

def _epoch_href(epoch, segment=None):
    try:
        from . import segments as SG
        cur = getattr(SG, "CURRENT", None)
    except Exception:
        cur = None
    if epoch is None:
        return None
    q = ""
    if segment is not None and cur is not None and segment != cur:
        q = f"?segment={int(segment)}"
    return f"/epoch/{int(epoch)}{q}"

def _ws47_refunds(rows):
    """WS48 fix 2 (flag off: identity, byte-identical): route the Escrow refunds rows through the SAME shared durable
    confirmed-v1 exclusion (swapclient.ws47_archived_ids) BEFORE grouping, counting and pagination, so an archived
    confirmed-v1 offer is dropped from the card exactly as the API list / quote / stats drop it. Unknown and confirmed v2
    refunds stay; a direct /tx link to an archived offer still resolves (the detail stays 200 archived:true). Refund
    RECORDS are never deleted. Reuses the shared predicate, not a parallel check. Never raises."""
    try:
        from . import swapclient as SC
        arch = SC.ws47_archived_ids([r.get("offer") for r in rows if isinstance(r, dict)])
        if not arch:
            return rows
        return [r for r in rows if not (isinstance(r, dict) and r.get("offer") in arch)]
    except Exception:
        return rows

def refunds_card(offset=0):
    """Escrow refunds grouped per close. Offer links to /tx; a refund txid links to the explorer when present."""
    from .govhub import pager
    all_rows = _ws47_refunds(_all_refunds())   # WS48 fix 2 (flag off: identity): drop archived confirmed v1 BEFORE counting/grouping/pagination
    total = len(all_rows)
    off = max(0, int(offset or 0))
    if total and off >= total:
        off = (total - 1) // PAGE * PAGE
    rows = all_rows[off:off + PAGE]
    if not rows:
        return card("Escrow refunds", na("No escrow refunds yet."), id="refunds")
    have_tx = any(r.get("refund_txid") for r in rows)
    heads = ["Offer", "Amount"] + (["Tx"] if have_tx else [])
    chunks = []
    i = 0
    while i < len(rows):
        key = (rows[i].get("epoch"), rows[i].get("segment"), rows[i].get("close_ts"))
        j = i + 1
        while j < len(rows) and (rows[j].get("epoch"), rows[j].get("segment"), rows[j].get("close_ts")) == key:
            j += 1
        group = rows[i:j]
        ep = group[0].get("epoch")
        href = _epoch_href(ep, group[0].get("segment"))
        label = f"E{int(ep)}" if ep is not None else "Close"
        title = f'<a href="{E(href)}">{E(label)}</a>' if href else E(label)
        ts = group[0].get("close_ts")
        if ts:
            try:
                title += " " + rel(int(ts))
            except (TypeError, ValueError):
                pass
        def offer(r):
            o = r.get("offer") or ""
            return f'<a class="mono" href="/tx/{E(o)}">{E(str(o)[:10])}</a>' if o else "···"
        def tx(r):
            t = r.get("refund_txid")
            return f'<a class="mono" href="/tx/{E(t)}">{E(str(t)[:10])}</a>' if t else "···"
        body_rows = []
        for r in group:
            cells = [offer(r), poa(r["amount"]) if r.get("amount") is not None else "···"]
            if have_tx:
                cells.append(tx(r))
            body_rows.append(cells)
        chunks.append(f'<p class="escrow-ep">{title}</p>' + table(heads, body_rows, cls="wrapt", pri=list(range(len(heads))), usd=(1,)))
        i = j
    pg = pager(total, off, lambda o: "/swaps" + (f"?roffset={o}" if o else "") + "#refunds")
    return card("Escrow refunds", "".join(chunks) + pg, id="refunds")

_FILL_LABELS = {"Settling", "Released", "Filled"}

def _open_v2_row(r):
    """True for an open v2 row that has not already signaled a fill. A list row can still read status open while
    node_state, fill_txid or state_label already show the fill; those stay out of Open v2."""
    if not (isinstance(r, dict) and r.get("status") == "open" and r.get("version") == 2):
        return False
    if r.get("node_state") == "filled":
        return False
    if r.get("fill_txid"):
        return False
    if r.get("state_label") in _FILL_LABELS:
        return False
    return True

def open_v2_card(offers, offset=0, names=None):
    """Open v2 attested offers with reservation state and takeability. Empty string when POASCAN_SWAP_V2 is off or
    when no open v2 offers exist, keeping /swaps byte-identical with the flag off. Rows that already signal a fill
    are left out even if status still reads open."""
    if not _SV2.swap_v2_on():
        return ""
    rs = [r for r in (offers or []) if _open_v2_row(r)]
    if not rs:
        return ""
    rs.sort(key=lambda r: (-int(r.get("created_ts") or 0), r.get("offer_id") or ""))
    total = len(rs); off = max(0, int(offset or 0))
    if total and off >= total: off = (total - 1) // PAGE * PAGE
    rows = rs[off:off + PAGE]
    from .govhub import pager
    from .ui import plain
    def offer_link(r):
        o = r.get("offer_id") or ""
        return f'<a class="mono" href="/tx/{E(o)}">{E(o[:10])}</a>' if o else "···"
    def want_cell(r):
        w = r.get("want"); a = r.get("asset") or ""
        if w is None: return '<span class="na">···</span>'
        return f'<span class="num">{plain(w, 6)}</span> <span class="unit">{E(a)}</span>'
    def res_until(r):
        ts = _parse_ts(r.get("reserved_until"))
        return lt(ts) if ts else '<span class="na">···</span>'
    def exp_cell(r):
        ts = _parse_ts(r.get("expires_ts"))
        return lt(ts) if ts else '<span class="na">···</span>'
    body = table(["Offer", "Maker", "POA", "For", "State", "Reserved until", "Expires"],
                 [[offer_link(r), addr_link(r.get("maker"), names, (6, 4)) if r.get("maker") else "···",
                   poa(r["poa"]) if r.get("poa") is not None else "···", want_cell(r),
                   state_html(r), res_until(r), exp_cell(r)] for r in rows],
                 cls="wrapt", pri=[0, 2, 4], usd=(2,))
    pg = pager(total, off, lambda o: "/swaps" + (f"?v2offset={o}" if o else "") + "#open-v2")
    return card("Open v2", body + pg, id="open-v2")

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
    names = A.forum_names()
    try:
        off = max(0, int(((qs or {}).get("offset") or ["0"])[0]))
    except (TypeError, ValueError):
        off = 0
    try:
        roff = max(0, int(((qs or {}).get("roffset") or ["0"])[0]))
    except (TypeError, ValueError):
        roff = 0
    try:
        toff = max(0, int(((qs or {}).get("toffset") or ["0"])[0]))
    except (TypeError, ValueError):
        toff = 0
    try:
        v2off = max(0, int(((qs or {}).get("v2offset") or ["0"])[0]))
    except (TypeError, ValueError):
        v2off = 0
    from . import takesview as TV, swapclient as SC
    offers = _ws47_offers(SC.offers() or [])   # WS47 MF2 (flag off: identity): the Open v2 and Takes cards read the archive-excluded offers, matching the API and fills_card
    return head + open_v2_card(offers, v2off, names) + fills_card(off, names) + TV.takes_card(offers, toff, names) + refunds_card(roff)

def page(qs=None):
    from . import views as V
    from . import takesview as TV
    return V.page("Swaps", '<div class="sechead swaphead"><h1>Swaps</h1>' + X_POASWAP + '</div>' + page_html(qs), "/network", head=TV.HEAD())


# POASwap's X account (Jake, Dec 10 2026): icon only, named by its aria-label and title.
X_POASWAP = ('<a class="app-icon-btn swapx" data-kind="x" href="https://x.com/POAswap" target="_blank" rel="noopener noreferrer" '
             'aria-label="POASwap on X, @POAswap" title="POASwap on X, @POAswap">'
             '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 '
             '21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg></a>')
