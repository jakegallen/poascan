"""WS50 "serve tx lookups from the local index when upstream is paused" (POASCAN_WS50_TX_LOCAL_FALLBACK, exact "1").

ONE shared READ-ONLY helper, used by server.tx_api(), views.tx(), the heavy-pool page shed path, the API shed path and
agentapi.t_tx(). It matches only the exact normalized 64-hex id and reads local sources in the spec order, merging copies
of the same id WITHOUT mutating any cached object. It makes NO upstream read (no minepoa, alternate host or fast index),
NO DB write and NO lazy table creation, and never raises out: with the flag off it is never consulted, so every response,
header, status, ETag, cache entry and page HTML is byte-identical to origin/main.

Local sources, in order (the first found is the PRIMARY copy, which names local_source and sets as_of):
  1. tx_detail (also holds fast-index rows persisted earlier), including a stale non-final copy -- a full stored body;
  2. txs (incl rows written from explorer/address), body enriched from swap_events.json as archived_tx() does;
  3. swap_events by txid -- the stored swap tx body;
  4. swaps by offer_id / fill_txid / cancel_txid, swap_node_fills by fill_txid, a published escrow refund by its refund
     txid (all via the swap package's read-only ws50_swap_for_txid, which also attaches the WS49 credit when on);
  5. views._addr_cache via a bounded reverse map maintained ONLY with WS50 on (never address_read()/_addr_load()).

Finality is never over-claimed: final is 1 ONLY when a local record for THIS exact txid explicitly records it final, or
valid local swap evidence records that same fill final; otherwise 0 and confirmation 'unconfirmed' / 'unknown'. Finality
is never inferred from an address row or a payment reference. The swap OUTCOME (status / state_label) is reported
distinctly from tx finality.
"""
import json, re, time

from . import db

HEX64 = re.compile(r"[0-9a-f]{64}")


def _iso(ts):
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts > 0 else None


def _json_load(s):
    if isinstance(s, dict):
        return s
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


# Top-level tx fields a public tx answer may carry; unknown ones are left null (never invented).
_TX_FIELDS = ("type", "from_addr", "to_addr", "amount", "epoch", "ts", "atts", "k")


def _addr_reverse(tid):
    """views._addr_cache reverse lookup (WS50 only), with NO address read triggered. Returns (addr, txdict, read_at) or
    None. Imported lazily so txlocal has no import-time dependency on views."""
    try:
        from . import views as V
        return V.ws50_addr_tx(tid)
    except Exception:
        return None


def _refund_for_txid(tid):
    """A published escrow refund whose refund txid is exactly tid, as (offer_id, refund). Read only; {} / None safe."""
    try:
        from . import swaprefund as SR
        m = SR.refund_by_offer()
        if not isinstance(m, dict):
            return None
        for oid, r in m.items():
            if isinstance(r, dict) and (r.get("refund_txid") or r.get("txid")) == tid:
                return oid, r
    except Exception:
        return None
    return None


def local_tx(tid):
    """The merged local projection of one exact tx id, or None when no local source knows it. Read only, never raises.
    The returned dict carries the existing public tx fields (unknown ones null) plus the WS50 additive fields
    source:'local', stale:true, as_of, local_source, partial, confirmation and, when the id is a swap, a reconstructed
    `swap` object. body is left as an actually-stored body, or {} when none exists (never a synthesized offer body)."""
    if not isinstance(tid, str):
        return None
    tid = tid.lower()
    if not HEX64.fullmatch(tid):
        return None   # malformed: no local scan (caller keeps today's behavior)

    fields = {}            # merged top-level tx fields
    body = None            # the richest actually-stored body
    local_source = None    # the PRIMARY copy's source name
    as_of_ts = None        # the PRIMARY copy's stored/read time
    typ = None
    explicit_final = False
    dropped = False
    invalid = False
    partial = True
    swap_obj = None
    archived = False
    found_any = False

    def _absorb(d):
        for k in _TX_FIELDS:
            if fields.get(k) is None and d.get(k) is not None:
                fields[k] = d.get(k)

    def _set_primary(name, ts):
        nonlocal local_source, as_of_ts
        if local_source is None:
            local_source = name
            as_of_ts = ts

    # 1) tx_detail (a full stored copy, incl a stale non-final one)
    try:
        r = db.q1("SELECT json, fetched, final FROM tx_detail WHERE id=?", (tid,))
    except Exception:
        r = None
    if r:
        d = _json_load(r["json"])
        if isinstance(d, dict) and d.get("id") == tid:
            found_any = True
            _set_primary("tx_detail", r["fetched"])
            _absorb(d)
            typ = typ or d.get("type")
            if isinstance(d.get("body"), dict):
                body = d["body"]; partial = False
            if r["final"] or d.get("final"):
                explicit_final = True

    # 2) txs (incl explorer/address rows); body enriched from swap_events.json like archived_tx()
    try:
        row = db.q1("SELECT * FROM txs WHERE id=?", (tid,))
    except Exception:
        row = None
    if row:
        found_any = True
        _set_primary("txs", row["last_seen"] or row["first_seen"])
        _absorb(row)
        typ = typ or row["type"]
        if row["final"]:
            explicit_final = True
        if body is None:
            # the archive body is thin (epoch only), as archived_tx builds it; a real body may be recovered from the
            # indexed swap event, but a recovered-from-swap-event body is still an actually-stored body (never synthesized)
            tb = {}
            if row["epoch"] is not None:
                tb["epoch"] = row["epoch"]
            try:
                a = db.q1("SELECT text FROM answers WHERE id=?", (tid,))
                if a and a["text"]:
                    tb["answer"] = a["text"]
            except Exception:
                pass
            body = tb   # partial stays True: this is the archive shell, not the full tx body

    # 3) swap_events by txid (the stored swap tx body). Read through the swap package: a host module never reads a swap
    # table directly (swap module boundary); the helper is read only and returns None off-flag.
    ev = None
    try:
        from . import swap as SW
        ev = SW.ws50_event_for_txid(tid)
    except Exception:
        ev = None
    if ev:
        found_any = True
        _set_primary("swap_events", ev.get("as_of_ts"))
        typ = typ or ev.get("kind")
        if ev.get("dropped"):
            dropped = True
        if ev.get("final") and not ev.get("dropped"):
            explicit_final = True
        eb = ev.get("body")
        if isinstance(eb, dict) and eb and (body is None or body == {} or not body):
            body = eb; partial = False   # a real stored swap tx body
        if fields.get("ts") is None and ev.get("ts"):
            fields["ts"] = ev.get("ts")

    # 4) swaps / swap_node_fills / escrow refund (via the swap package's read-only helper)
    try:
        from . import swap as SW
        sw = SW.ws50_swap_for_txid(tid)
    except Exception:
        sw = None
    if sw:
        found_any = True
        role = sw.get("role")
        src = "swap_node_fills" if sw.get("src") == "swap_node_fills" else "swaps"
        _set_primary(src, sw.get("as_of_ts"))
        archived = bool(sw.get("archived"))
        if sw.get("conflict"):
            partial = True   # WS50 review fix 1: 2+ offers claim this fill; common fields only, no credit (the swap evidence carries none)
        if role == "fill":
            typ = typ or "swap-fill"
            if fields.get("from_addr") is None and sw.get("taker"):
                fields["from_addr"] = sw.get("taker")   # the taker signs the fill
            if fields.get("ts") is None and sw.get("fill_ts"):
                fields["ts"] = sw.get("fill_ts")
            if sw.get("fill_final"):
                explicit_final = True
        elif role == "cancel":
            typ = typ or "swap-cancel"
            if fields.get("ts") is None and sw.get("cancel_ts"):
                fields["ts"] = sw.get("cancel_ts")
        else:
            typ = typ or "swap-offer"
            if fields.get("from_addr") is None and sw.get("maker"):
                fields["from_addr"] = sw.get("maker")
            if fields.get("ts") is None and sw.get("created_ts"):
                fields["ts"] = sw.get("created_ts")
        swap_obj = {
            "offer_id": sw.get("offer_id"), "version": sw.get("version"), "status": sw.get("status"),
            "state_label": sw.get("state_label"), "maker": sw.get("maker"), "taker": sw.get("taker"),
            "poa": sw.get("poa"), "asset": sw.get("asset"),
        }
        if role == "fill":
            swap_obj["fill_txid"] = sw.get("fill_txid") or tid
        elif role == "cancel":
            swap_obj["cancel_txid"] = sw.get("cancel_txid") or tid
        for k in ("fee_poa", "taker_credit", "taker_credit_at", "taker_credit_txid",
                  "money_moved", "receipt_state", "refund_txid", "refund_at"):
            if k in sw:
                swap_obj[k] = sw.get(k)

    # 4b) a published escrow refund keyed by its refund txid
    if not found_any or (swap_obj is None):
        rf = _refund_for_txid(tid)
        if rf:
            found_any = True
            oid, rr = rf
            _set_primary("refund", rr.get("epoch"))
            typ = typ or "swap-refund"
            swap_obj = dict(swap_obj or {}, offer_id=oid, refund_txid=tid,
                            maker=rr.get("maker"), poa=rr.get("amount") or rr.get("poa"))

    # 5) the in-memory address cache reverse map (WS50 only), as a last resort partial copy
    if not found_any:
        hit = _addr_reverse(tid)
        if hit:
            addr, txd, read_at = hit
            if isinstance(txd, dict):
                found_any = True
                _set_primary("address_cache", read_at)
                _absorb(txd)
                typ = typ or txd.get("type")
                # NEVER treat an address row as finality evidence (spec): explicit_final stays False here

    # invalid_txs (host table): a tx the node refused is a KNOWN, definitive state, not an absence. Serve it as a found
    # local record marked invalid, never final, and strip any settlement credit / settled-looking swap outcome (the fill
    # tx did not land). Read only (same host-table access as tx_detail/txs above); a bare invalid id is found, not
    # not-yet-indexed.
    try:
        iv = db.q1("SELECT error, first_seen FROM invalid_txs WHERE txid=?", (tid,))
    except Exception:
        iv = None
    if iv:
        found_any = True
        invalid = True
        explicit_final = False
        dropped = False
        _set_primary("invalid_txs", iv.get("first_seen"))
        if typ is None:
            typ = "invalid"
        if swap_obj is not None:
            for _k in ("fee_poa", "taker_credit", "taker_credit_at", "taker_credit_txid",
                       "money_moved", "receipt_state", "refund_txid", "refund_at"):
                swap_obj.pop(_k, None)
            swap_obj["state_label"] = None
            swap_obj["status"] = None

    if not found_any:
        return None

    out = {
        "id": tid, "found": True,
        "type": typ,
        "from_addr": fields.get("from_addr"), "to_addr": fields.get("to_addr"),
        "amount": fields.get("amount"), "epoch": fields.get("epoch"), "ts": fields.get("ts"),
        "atts": fields.get("atts"), "k": fields.get("k"),
        "final": 1 if explicit_final else 0,
        "body": body if isinstance(body, dict) else {},
        "source": "local", "stale": True,
        "local_source": local_source,
        "as_of": _iso(as_of_ts) or _iso(fields.get("ts")),
        "partial": bool(partial),
        "confirmation": "final" if explicit_final else ("unconfirmed" if local_source != "address_cache" else "unconfirmed"),
    }
    if dropped:
        out["dropped"] = True; out["final"] = 0; out["confirmation"] = "unconfirmed"
    if invalid:
        out["invalid"] = True; out["final"] = 0; out["confirmation"] = "invalid"
    if swap_obj is not None:
        out["swap"] = {k: v for k, v in swap_obj.items() if v is not None or k in ("taker_credit", "taker_credit_at", "taker_credit_txid", "money_moved", "receipt_state", "refund_txid", "refund_at", "fee_poa")}
    if archived:
        out["archived"] = True
    return out


def related_address(tid):
    """WS50 fix 2: an address a NOT-yet-indexed tx is related to, from a LOCAL record that identifies an address but is
    not enough to serve the tx (a swap intent/offer, or the address-cache reverse map). Read only; None when unknown.
    Validated poa1 shape only; never triggers an address read."""
    if not isinstance(tid, str) or not HEX64.fullmatch(tid.lower()):
        return None
    tid = tid.lower()
    try:
        from . import swap as SW
        sw = SW.ws50_swap_for_txid(tid)
        if sw:
            for a in (sw.get("taker"), sw.get("maker")):
                if _valid_addr(a):
                    return a
    except Exception:
        pass
    hit = _addr_reverse(tid)
    if hit and _valid_addr(hit[0]):
        return hit[0]
    return None


_ADDR_RX = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")


def _valid_addr(a):
    return bool(isinstance(a, str) and _ADDR_RX.match(a))
