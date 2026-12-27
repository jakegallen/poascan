"""0.6.8: multi-intent helpers for one offer (b85acc2c: two takers registered intents on one offer).

Read only. Nothing here signs, holds a key or sends payment. Stdlib only."""
import json
import re
import time
from datetime import datetime, timezone

from . import errors as E

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")

ORPHAN_REFUND_PATH = ("The refund is a request to the maker or the minepoa operator, citing the offer id, your payment ref and the fill txid. "
                      "The SDK never moves funds, and minepoa documents no refund route for a taker's external payment.")

SCOPED_RECEIPT_ROUTE = {
    "detected": False,
    "route": None,
    "checked": ["minepoa openapi.yaml", "go.md", "skill.md"],
    "description": ("minepoa has no route that signs the receipt of one named intent on one named offer. The only hosted signer, GET /api/hosted/swap-pending-receipts, "
                    "takes no offer or ref parameter and signs every pending receipt on every offer the maker owns. GET /api/hosted/swap-receipt?offer&ref is scoped to one "
                    "intent but only reads its receipt state. A scoped signer would take offer and ref (intent id), sign only that intent, and refuse when the ref is not an "
                    "intent on that offer, when the caller is not the maker, or when an earlier intent on the same offer is already signed."),
}


def _list_of(r):
    if isinstance(r, list):
        return r
    if isinstance(r, dict) and isinstance(r.get("intents"), list):
        return r["intents"]
    return []


def _s(v):
    return v if isinstance(v, str) and v else None


def _addr(v):
    if isinstance(v, str) and v:
        return v
    if isinstance(v, dict):
        return _s(v.get("addr") or v.get("address"))
    return None


def ts_seconds(v):
    """Seconds since epoch from unix seconds, unix ms or an ISO string; None when absent or unreadable."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return (v / 1000.0 if v >= 1e11 else float(v)) if v > 0 else None
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"\d+(\.\d+)?", s):
            n = float(s)
            return (n / 1000.0 if n >= 1e11 else n) if n > 0 else None
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.timestamp()
        except ValueError:
            return None
    return None


def _iso(s):
    return None if s is None else datetime.fromtimestamp(s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def normalize_intent(it, position=0):
    """One minepoa intent row, normalized. position is its index in the minepoa list (tie-break when no create time is known)."""
    o = it if isinstance(it, dict) else {}
    created = ts_seconds(_first(o.get("created"), o.get("created_ts"), o.get("created_at"), o.get("createdTs"), o.get("createdAt"), o.get("intent_ts"), o.get("ts")))
    rr = o.get("receipt_ready") is True or o.get("receiptReady") is True or o.get("receipt_seen") is True
    bc = o.get("broadcast") is True or o.get("broadcasted") is True
    return {"ref": str(o.get("ref") or o.get("payment_ref") or o.get("paymentRef") or ""), "taker": _addr(_first(o.get("taker"), o.get("taker_addr"), o.get("takerAddr"))),
            "created": created, "created_at": _iso(created), "receipt_ready": rr, "broadcast": bc, "signed": rr, "position": position}


def _normalized(x, i):
    return x if isinstance(x, dict) and "receipt_ready" in x and "position" in x else normalize_intent(x, i)


def order_intents(intents):
    """Order the intents on one offer by first taker: earliest create time (created, unix seconds on minepoa /api/swap-intents/<offer>), then list
    position. Intents without a create time go after those with one, in list order. Returns candidates with rank (1 = first)."""
    lst = [_normalized(x, i) for i, x in enumerate(intents or []) if isinstance(x, dict)]

    def key(pair):
        i, x = pair
        c = x.get("created")
        return (0, c, x.get("position", 0), i) if c is not None else (1, 0, x.get("position", 0), i)
    out = []
    for rank, (_, x) in enumerate(sorted(enumerate(lst), key=key), start=1):
        out.append({"rank": rank, "ref": x["ref"], "taker": x["taker"], "created": x["created"], "created_at": x["created_at"], "receipt_ready": x["receipt_ready"],
                    "broadcast": x["broadcast"], "position": x["position"]})
    return out


def _warm(body, err=None):
    w = E.parse_warming(err) if err is not None else {}
    if not w:
        w = E.parse_warming(body) or {}
    warming = bool(w.get("warming") or (isinstance(body, dict) and body.get("warming") is True) or getattr(err, "status", None) == 503)
    retry = w.get("retry_after_seconds")
    if retry is None:
        retry = w.get("ready_eta_seconds")
    if retry is None and isinstance(body, dict) and isinstance(body.get("retry_after_seconds"), (int, float)):
        retry = body.get("retry_after_seconds")
    return warming, retry


def _read_json(client, path):
    if client is None or not callable(getattr(client, "read", None)):
        return {"ok": False, "body": None, "warming": False, "retry_after_seconds": None, "status": None, "reason": "no client"}
    try:
        try:
            body = client.read(path, max_retries=0, timeout=8.0, failover=False)
        except TypeError:
            body = client.read(path)
        warming, retry = _warm(body)
        return {"ok": not warming, "body": body, "warming": warming, "retry_after_seconds": retry, "status": 200, "reason": "warming" if warming else None}
    except Exception as e:  # never throws
        warming, retry = _warm(getattr(e, "body", None), e)
        not_found = getattr(e, "status", None) == 404
        return {"ok": not_found, "body": [] if not_found else getattr(e, "body", None), "not_found": not_found, "warming": warming, "retry_after_seconds": retry, "status": getattr(e, "status", None),
                "reason": "not_found" if not_found else "warming" if warming else E.clean_text(str(e), 100)}


def read_offer_intents(minepoa, offer):
    """Read minepoa GET /api/swap-intents/<offer> once (no retries, no failover). Never raises."""
    r = _read_json(minepoa, f"/api/swap-intents/{offer}")
    raw = _list_of(r["body"]) if not r["warming"] else []
    return {"read": r["ok"], "intents": [normalize_intent(x, i) for i, x in enumerate(raw) if isinstance(x, dict)], "warming": r["warming"],
            "retry_after_seconds": r["retry_after_seconds"], "reason": r["reason"], "not_found": bool(r.get("not_found"))}


def multi_intent_view(read):
    """The multi-intent view of one offer. candidates ordered by first taker (earliest create time). multi_intent is True for 2+ intents, False
    for 0 or 1, None when the intents read failed or was warming."""
    candidates = order_intents((read or {}).get("intents") or [])
    multi = (len(candidates) >= 2) if (read or {}).get("read") else None
    first = candidates[0] if candidates else None
    recommend = None
    if first:
        recommend = {"action": "sign_first_only", "ref": first["ref"], "taker": first["taker"], "created": first["created"], "created_at": first["created_at"],
                     "reason": "several intents are on this offer: sign only the first taker's intent (earliest create time)" if multi else "one intent: it is the first taker"}
    return {"multi_intent": multi, "intent_count": len(candidates) if (read or {}).get("read") else None, "candidates": candidates, "first_taker": first,
            "signed_count": len([c for c in candidates if c["receipt_ready"]]), "recommend": recommend,
            "order_basis": "created" if any(c["created"] is not None for c in candidates) else ("list_order" if candidates else None)}


def other_taker_intent_check(intents, ref=None, taker=None, read=True, warming=False, offer_state=None):
    """Pure check. Blocks (hint other_taker_intent) when another taker's intent is signed (receipt_ready) or broadcast. When ours (ref / taker) is
    unknown, a single intent is taken as ours; with 2 or more intents and no identity the check fails closed."""
    if not read:
        return {"ok": False, "checked": False, "hint": "intents_warming" if warming else "intents_unreadable", "others": [], "contested": None, "intent_count": None,
                "detail": "minepoa intents read is warming; retry later, do not broadcast" if warming else "could not read minepoa intents; do not broadcast until they are read"}
    lst = [_normalized(x, i) for i, x in enumerate(intents or []) if isinstance(x, dict)]

    def is_ours(it):
        return bool((ref and it["ref"] == ref) or (taker and it["taker"] and it["taker"] == taker))
    known = bool(ref or taker)
    hot = [it for it in lst if it["receipt_ready"] or it["broadcast"]]
    if known:
        others = [it for it in hot if not is_ours(it)]
    elif len(lst) <= 1:
        others = []
    else:
        others = hot
    slim = lambda it: {"ref": it["ref"], "taker": it["taker"], "receipt_ready": it["receipt_ready"], "broadcast": it["broadcast"], "created": it["created"]}
    # 0.6.8 (round 2 d): the same check also requires the offer to still be open (or unknown) and that no other intent has broadcast.
    st = str(offer_state).lower() if offer_state not in (None, "") else None
    offer_closed = offer_open_of(st) is False
    n = len(lst)
    contested = n >= 2
    base = {"contested": contested, "intent_count": n, "offer_state": st, "identity_known": known,
            "contested_warning": f"contested: {n} intents are registered on this offer; only one can fill it" if contested else None}
    if others or offer_closed:
        parts = []
        if others:
            parts.append("another taker's intent on this offer is signed or broadcast" if known else
                         "the offer has several intents and one is signed or broadcast, and your own intent is not identified (pass payment_ref or taker)")
        if offer_closed:
            parts.append(f"the offer is {st}, not open")
        return dict(base, ok=False, checked=True, hint="other_taker_intent", others=[slim(x) for x in others],
                    detail=f"other_taker_intent: {'; '.join(parts)}; do not broadcast your payment")
    return dict(base, ok=True, checked=True, hint=None, others=[],
                detail="no intents on this offer" if n == 0 else f"no other taker's intent is signed or broadcast ({n} intent{'' if n == 1 else 's'})")


def _fill_ids(o):
    ids = []
    if not isinstance(o, dict):
        return ids
    for k in ("fill_txids", "fillTxids", "fills"):
        for f in (o.get(k) if isinstance(o.get(k), list) else []):
            v = f if isinstance(f, str) else (f.get("fill_txid") or f.get("txid") or f.get("id")) if isinstance(f, dict) else None
            if isinstance(v, str) and _HEX64.fullmatch(v) and v not in ids:
                ids.append(v)
    for k in ("fill_txid", "fillTxid"):
        v = o.get(k)
        if isinstance(v, str) and _HEX64.fullmatch(v) and v not in ids:
            ids.append(v)
    return ids


def _fill_refs_from(row):
    out = []
    if not isinstance(row, dict):
        return out
    o = dict(row)
    if isinstance(row.get("offer"), dict):
        o.update(row["offer"])
    for f in (o.get("fills") if isinstance(o.get("fills"), list) else []):
        if isinstance(f, dict):
            proof = f.get("proof") if isinstance(f.get("proof"), dict) else {}
            ref = proof.get("ref") or f.get("ref") or f.get("ext_ref") or f.get("payment_ref")
            if isinstance(ref, str) and ref:
                fid = f.get("fill_txid") or f.get("txid") or f.get("id")
                out.append({"ref": ref, "source": "minepoa_fills", "fill_txid": fid if isinstance(fid, str) and fid else None})
    proof = o.get("proof") if isinstance(o.get("proof"), dict) else {}
    if isinstance(proof.get("ref"), str) and proof.get("ref"):
        out.append({"ref": proof["ref"], "source": "minepoa_proof", "fill_txid": None})
    return out


def orphan_payment(swap, offer, payment_ref=None, ref=None, intent_id=None, intent=None, taker=None, broadcast=None, record=None, minepoa=None, scan=None):
    """Orphan-payment detection (read only). An orphan payment is a taker's payment that was broadcast against an offer whose fill went to another
    intent (another ref). Evidence: minepoa /api/swap-intents/<offer> (your intent's broadcast flag), minepoa /api/swaps/<offer> (fill ids, and a fill's
    proof.ref when listed), the minepoa fill tx GET /api/explorer/tx/<fill> (body.proof.ref), and POAScan's swaps row (ext_ref) when available.
    orphan is True / False, or None when unknown (no fill yet, your broadcast unknown, or the fill's ref not readable).
    The refund path is a request to the maker or operator; the SDK never moves funds."""
    if not (isinstance(offer, str) and _HEX64.fullmatch(offer)):
        raise ValueError("offer must be a 64-hex offer id")
    mp = minepoa or getattr(swap, "minepoa", None) or swap
    sc = scan or getattr(swap, "scan_client", None) or getattr(swap, "_scan", None) or getattr(swap, "scan", None)
    rec = record if isinstance(record, dict) else None
    my_ref = _s(payment_ref) or _s(ref) or _s(intent_id) or (_s(intent.get("ref")) if isinstance(intent, dict) else _s(intent)) or (_s(rec.get("payment_ref") or rec.get("paymentRef")) if rec else None)
    taker = _s(taker) or (_s(rec.get("taker")) if rec else None)
    evidence = []
    ir = read_offer_intents(mp, offer)
    intents = ir["intents"]
    mine = None
    if my_ref:
        mine = next((x for x in intents if x["ref"] == my_ref), None)
    elif taker:
        hits = [x for x in intents if x["taker"] == taker]
        if len(hits) == 1:
            mine, my_ref = hits[0], hits[0]["ref"]
    my_bc = broadcast if isinstance(broadcast, bool) else (mine["broadcast"] if mine else None)
    if my_bc is None and rec and isinstance(rec.get("broadcast"), bool):
        my_bc = rec["broadcast"]
    slim = lambda x: {"ref": x["ref"], "taker": x["taker"], "receipt_ready": x["receipt_ready"], "broadcast": x["broadcast"], "created": x["created"]}
    evidence.append({"source": "minepoa_intents", "read": ir["read"], "warming": ir["warming"], "retry_after_seconds": ir["retry_after_seconds"], "intents": [slim(x) for x in intents]})

    fill_refs, fill_ids = [], []
    sr = _read_json(mp, f"/api/swaps/{offer}")
    body = sr["body"]
    srow = body if isinstance(body, dict) else next((x for x in body if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == offer), None) if isinstance(body, list) else None
    if srow:
        fill_ids += [i for i in _fill_ids(srow) if i not in fill_ids]
        fill_refs += _fill_refs_from(srow)
    evidence.append({"source": "minepoa_swaps", "read": sr["ok"], "warming": sr["warming"], "state": (srow or {}).get("state"), "fill_txids": list(fill_ids)})

    for fid in fill_ids[:3]:
        if any(f.get("fill_txid") == fid for f in fill_refs):
            continue
        tx = _read_json(mp, f"/api/explorer/tx/{fid}")
        tb = tx["body"] if isinstance(tx["body"], dict) else {}
        b = tb.get("body") if isinstance(tb.get("body"), dict) else tb
        proof = b.get("proof") if isinstance(b.get("proof"), dict) else {}
        pref = _s(proof.get("ref"))
        if pref:
            fill_refs.append({"ref": pref, "source": "minepoa_fill_tx", "fill_txid": fid})
        evidence.append({"source": "minepoa_fill_tx", "fill_txid": fid, "read": tx["ok"], "proof_ref": pref})
    if sc is not None and callable(getattr(sc, "request", None)) and not fill_refs:
        try:
            row = sc.request("GET", f"/api/v1/swaps/{offer}")
            o = row.get("offer") if isinstance(row, dict) and isinstance(row.get("offer"), dict) else row
            o = o if isinstance(o, dict) else {}
            ext = _s(o.get("ext_ref"))
            fill_ids += [i for i in _fill_ids(o) if i not in fill_ids]
            if ext:
                fill_refs.append({"ref": ext, "source": "poascan_swaps_row", "fill_txid": _s(o.get("fill_txid"))})
            evidence.append({"source": "poascan_swaps_row", "read": True, "ext_ref": ext, "taker": _addr(o.get("taker"))})
        except Exception as e:
            evidence.append({"source": "poascan_swaps_row", "read": False, "reason": E.clean_text(str(e), 80)})
    uniq = []
    for f in fill_refs:
        if f["ref"] not in uniq:
            uniq.append(f["ref"])
    orphan, reasons = None, []
    if not my_ref:
        reasons.append("your payment ref is not known: pass payment_ref (or a store record that saved it)")
    elif not fill_ids and not uniq:
        reasons.append("minepoa is warming: no fill evidence yet" if sr["warming"] else "no fill on this offer yet: not an orphan (yet)")
    elif not uniq:
        reasons.append("the offer has a fill but the fill's payment ref is not readable from minepoa or POAScan")
    elif my_bc is not True:
        if my_ref in uniq:
            orphan = False
            reasons.append("the fill cites your ref")
        else:
            if my_bc is False:
                orphan = False
                reasons.append("your payment is not broadcast: nothing was paid, so it is not an orphan")
            else:
                reasons.append("your payment's broadcast state is unknown")
    elif my_ref in uniq:
        orphan = False
        reasons.append("the fill cites your payment ref: your payment is the one that filled the offer")
    else:
        orphan = True
        reasons.append("your payment was broadcast, but the fill cites another intent's ref")
    fill_ref = uniq[0] if len(uniq) == 1 else None
    return {
        "offer": offer, "payment_ref": my_ref, "taker": taker, "my_broadcast": my_bc, "orphan": orphan,
        "fill_txids": fill_ids, "fill_refs": fill_refs, "fill_ref": fill_ref, "intents": [slim(x) for x in intents],
        "evidence": evidence, "reasons": reasons,
        "refund_path": {"kind": "request", "to": ["maker", "minepoa operator"], "sdk_moves_funds": False, "text": ORPHAN_REFUND_PATH,
                        "cite": {"offer": offer, "payment_ref": my_ref, "fill_txids": fill_ids, "fill_ref": fill_ref}},
    }


def read_offer_state(minepoa, offer):
    """Read minepoa GET /api/swaps/<offer> once and return its state string (open, held, filled, ...) or None. Never raises."""
    r = _read_json(minepoa, f"/api/swaps/{offer}")
    return offer_state_of_row(r["body"], offer)


def offer_state_of_row(b, offer=None):
    """Offer state from a minepoa /api/swaps/<offer> row (pure). A held row that lists fills is reported as filled."""
    row = next((x for x in b if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == offer), None) if isinstance(b, list) else b
    o = {**row, **row["offer"]} if isinstance(row, dict) and isinstance(row.get("offer"), dict) else row
    if not isinstance(o, dict):
        return None
    st = o.get("state") or o.get("status")
    # "held" is a take in progress, but a held row that lists fills (b85acc2c after 5c446d2e) is settled by a fill: report it as filled.
    if _fill_ids(o) and not (isinstance(st, str) and re.search(r"filled|settled|attested", st, re.I)):
        return "filled"
    return st if isinstance(st, str) and st else None


OFFER_OPEN_STATES = {"open", "live", "held", "taken", "pending_receipt", "receipt_ready", "payment_held", "payment_held_awaiting_receipt"}


def offer_open_of(st):
    return None if st in (None, "") else str(st).lower() in OFFER_OPEN_STATES


# ---------- receipt signed reconciliation (W18) ----------
W18_OBSERVED_LAG_S = 25


def _signed_flag(x):
    if not isinstance(x, dict):
        return None
    for k in ("signed", "receipt_ready", "receiptReady", "receipt_signed", "receiptSigned"):
        if isinstance(x.get(k), bool):
            return x[k]
    return None


def _checkin_list(checkin):
    if checkin is None:
        return None
    b = checkin.get("response") if isinstance(checkin, dict) and isinstance(checkin.get("response"), dict) else checkin
    if isinstance(b, list):
        return b
    if isinstance(b, dict):
        for k in ("receipts_signed", "receiptsSigned", "signed", "receipts", "pending"):
            if isinstance(b.get(k), list):
                return b[k]
    return None


def reconcile_receipt_signed(offer=None, intents=None, checkin=None, intents_read_at=None, checkin_read_at=None):
    """W18: reconcile the signed state of each intent on one offer from two sources: minepoa GET /api/swap-intents/<offer> (receipt_ready) and a
    check-in reply the caller already has ({receipts_signed: [{offer, ref, signed}]}). Never calls any route; the SDK never calls the unscoped
    signer swap-pending-receipts.
    signed = True when either source says signed. receipt_lag_seconds is set when the sources disagree: the absolute gap between the two read
    times when both are given, else the observed W18 figure (25 s) as an estimate."""
    by_ref = {}
    for i, x in enumerate(intents or []):
        it = _normalized(x, i)
        if it.get("ref"):
            by_ref[it["ref"]] = {"ref": it["ref"], "intents_signed": _signed_flag(x), "checkin_signed": None}
    cl = _checkin_list(checkin)
    for x in cl or []:
        if not isinstance(x, dict):
            continue
        if offer and x.get("offer") and x["offer"] != offer:
            continue
        ref = x.get("ref") or x.get("payment_ref") or x.get("intent_id")
        if not isinstance(ref, str) or not ref:
            continue
        e = by_ref.setdefault(ref, {"ref": ref, "intents_signed": None, "checkin_signed": None})
        e["checkin_signed"] = _signed_flag(x)
    a, b_ = ts_seconds(intents_read_at), ts_seconds(checkin_read_at)
    measured = int(round(abs(a - b_))) if a is not None and b_ is not None else None
    rows = []
    for e in by_ref.values():
        i_s, c_s = e["intents_signed"], e["checkin_signed"]
        signed = True if (i_s is True or c_s is True) else False if (i_s is False or c_s is False) else None
        both = i_s is not None and c_s is not None
        lag = both and i_s != c_s
        ahead = ("checkin" if c_s else "swap_intents") if lag else None
        rows.append(dict(e, signed=signed, lag=bool(lag), ahead=ahead,
                         receipt_lag_seconds=(measured if measured is not None else W18_OBSERVED_LAG_S) if lag else (0 if both else None),
                         lag_estimated=(measured is None) if lag else False,
                         note=(f"{'the check-in reply' if ahead == 'checkin' else 'swap-intents'} shows signed while {'swap-intents' if ahead == 'checkin' else 'the check-in reply'} does not yet "
                               f"(W18 lag{', about 25 s observed' if measured is None else ''}); treated as signed") if lag else None))
    any_lag = any(r["lag"] for r in rows)
    all_signed = [r["signed"] for r in rows]
    return {"offer": offer, "intents": rows,
            "signed": True if True in all_signed else False if rows and all(s is False for s in all_signed) else None,
            "lag": any_lag, "receipt_lag_seconds": (measured if measured is not None else W18_OBSERVED_LAG_S) if any_lag else (0 if cl is not None else None),
            "checkin_supplied": cl is not None,
            "note": ("the two sources disagree on signed for at least one intent; signed from either source counts as signed" if any_lag else
                     "the sources agree" if cl is not None else "no check-in reply supplied: signed comes from swap-intents only")}


# ---------- check-in timeout and fill evidence (Plus1 finding, b85acc2c) ----------
_FILL_STAGE_RE = re.compile(r"^(filled|attesting|settled|fill_pending)$", re.I)


def _ids_from(o, keys):
    ids = []
    if not isinstance(o, dict):
        return ids
    for k in keys:
        v = o.get(k)
        if isinstance(v, str) and _HEX64.fullmatch(v) and v not in ids:
            ids.append(v)
        if isinstance(v, list):
            for f in v:
                x = f if isinstance(f, str) else (f.get("fill_txid") or f.get("txid") or f.get("id")) if isinstance(f, dict) else None
                if isinstance(x, str) and _HEX64.fullmatch(x) and x not in ids:
                    ids.append(x)
    return ids


def fill_evidence(sources=None):
    """Fill evidence from every source the caller has (Plus1 finding, b85acc2c: minepoa /api/swaps/<id> fill_txids stayed null while settlement, and later the
    row's fills array, carried 5c446d2e). Sources (any subset): minepoa_swaps (minepoa GET /api/swaps/<offer>), settlement (the SDK settlement result),
    poaswap_status (POASwap /status/<offer>), scan_row (POAScan /api/v1/swaps/<offer>), store (the saved take record).
    filled is True when ANY source carries a fill. first_source is the source with the earliest seen_at among those that carry a fill when seen_at is given,
    else the first in the order above. Pure; no route is called."""
    sources = sources or {}
    rows = []
    for name in ("minepoa_swaps", "settlement", "poaswap_status", "scan_row", "store"):
        src = sources.get(name)
        if src is None:
            continue
        seen = ts_seconds(src.get("seen_at", src.get("seenAt"))) if isinstance(src, dict) else None
        body = src.get("body") if isinstance(src, dict) and "body" in src else src
        o = {**body, **body["offer"]} if isinstance(body, dict) and isinstance(body.get("offer"), dict) else body
        ids = _ids_from(o, ("fill_txids", "fillTxids", "fills", "fill_txid", "fillTxid", "fill_id"))
        via = "fill_fields" if ids else None
        if not ids and isinstance(o, dict) and _FILL_STAGE_RE.match(str(o.get("stage") or "")):
            via = "stage"
        rows.append({"source": name, "filled": bool(ids) or via == "stage", "fill_txids": ids, "via": via, "seen_at": seen})
    with_fill = [r for r in rows if r["filled"]]
    timed = sorted([r for r in with_fill if r["seen_at"] is not None], key=lambda r: r["seen_at"])
    first = timed[0] if timed else (with_fill[0] if with_fill else None)
    all_ids = []
    for r in with_fill:
        for x in r["fill_txids"]:
            if x not in all_ids:
                all_ids.append(x)
    return {"filled": bool(with_fill), "fill_txid": all_ids[0] if all_ids else None, "fill_txids": all_ids,
            "sources": rows, "sources_with_fill": [r["source"] for r in with_fill],
            "first_source": first["source"] if first else None, "first_source_basis": ("seen_at" if timed else "source_order") if first else None,
            "note": ("fill evidence from " + ", ".join(r["source"] for r in with_fill) + "; fill evidence from any source wins") if with_fill else "no source carries a fill"}


def checkin_outcome(offer=None, reply=None, error=None, timed_out=None, intents=None):
    """Maker-side result of a check-in (the unscoped GET /api/hosted/swap-pending-receipts) that the caller already sent. Pure; never sends or resends.
    Plus1 finding, b85acc2c: the check-in timed out at 90 s with no body, yet the server applied both signatures about 1.5 min later.
    A timeout, an abort, or a missing body is status "unknown, poll" (never "failed"): poll receipt state (minepoa swap-intents) instead of resending.
    Pass intents (minepoa /api/swap-intents/<offer> rows, already read) to reconcile: signed from the reply or from swap-intents counts as signed."""
    body = reply.get("response") if isinstance(reply, dict) and isinstance(reply.get("response"), dict) else reply
    body = body if isinstance(body, dict) else None
    status = reply.get("status") if isinstance(reply, dict) and isinstance(reply.get("status"), int) and not isinstance(reply.get("status"), bool) else reply if isinstance(reply, int) and not isinstance(reply, bool) else getattr(error, "status", None)
    text = f"{type(error).__name__ if error is not None else ''} {error if error is not None else ''}"
    is_timeout = timed_out is True or (status is None and re.search(r"timeout|timed out|abort", text, re.I) is not None)
    has_body = bool(body) and not (isinstance(reply, dict) and "response" in reply and reply["response"] is None)
    signed_list = _checkin_list(body) or []
    signed_refs = [x.get("ref") or x.get("payment_ref") for x in signed_list
                   if isinstance(x, dict) and (not offer or not x.get("offer") or x.get("offer") == offer) and _signed_flag(x) is True and (x.get("ref") or x.get("payment_ref"))]
    rec = reconcile_receipt_signed(offer=offer, intents=intents or [], checkin=body) if (intents is not None or signed_list) else None
    intent_signed = bool(rec) and any(r["intents_signed"] is True for r in rec["intents"])
    if signed_refs or intent_signed:
        outcome = "signed"
        reason = "the check-in reply lists signed receipts" if signed_refs else "swap-intents shows receipt_ready true (the server applied the signature)"
    elif is_timeout or not has_body:
        outcome = "unknown, poll"
        reason = ("the check-in timed out with no usable reply; the server may still apply the signatures: poll receipt state, do not resend" if is_timeout
                  else "the check-in returned no body; the result is unknown: poll receipt state, do not resend")
    elif status is not None and status >= 400:
        outcome = "unknown, poll"
        reason = f"the check-in answered HTTP {status}; whether it signed is unknown: poll receipt state, do not resend"
    else:
        outcome = "not_signed_yet"
        reason = "the reply lists no signed receipt for this offer; poll receipt state"
    return {"offer": offer, "outcome": outcome, "status": outcome, "http_status": status, "timed_out": is_timeout, "signed_refs": signed_refs, "signed_reconcile": rec,
            "resend": False, "poll": outcome != "signed",
            "next": None if outcome == "signed" else "poll receipt state: read minepoa GET /api/swap-intents/<offer> (receipt_ready) or the scoped GET /api/hosted/swap-receipt?offer&ref; never resend the check-in",
            "reason": reason, "sent": False}


def poll_checkin_outcome(minepoa, offer, reply=None, error=None, timed_out=None):
    """After a check-in, read minepoa GET /api/swap-intents/<offer> ONCE (read only) and classify the check-in with checkin_outcome.
    Never sends or resends the check-in. When the outcome is "unknown, poll", the caller polls this read later; the SDK does not loop."""
    ir = read_offer_intents(minepoa, offer)
    out = checkin_outcome(offer=offer, reply=reply, error=error, timed_out=timed_out, intents=ir["intents"] if ir.get("read") else None)
    out["intents_read"] = {"read": ir.get("read"), "warming": ir.get("warming"), "retry_after_seconds": ir.get("retry_after_seconds")}
    out["intents"] = [{"ref": x["ref"], "taker": x["taker"], "receipt_ready": x["receipt_ready"], "broadcast": x["broadcast"], "created": x["created"]} for x in ir["intents"]]
    return out



def fill_owner_of(intents, ref=None, taker=None):
    """Split a fill on a multi-intent offer by who it belongs to (pure). "mine": our intent (by ref or taker) is broadcast, so the fill is ours.
    "other": the offer has a fill, our intent is not broadcast, and another intent is broadcast (b85acc2c: 2MnWP1WY broadcast and filled, WPUxLXqZ not).
    None: cannot tell (single intent, identity unknown, broadcast flags unknown)."""
    lst = [_normalized(x, i) for i, x in enumerate(intents or []) if isinstance(x, dict)]
    ours = next((it for it in lst if (ref and it["ref"] == ref) or (taker and it["taker"] and it["taker"] == taker)), None)
    if ours is None or len(lst) < 2:
        return None
    if ours["broadcast"] is True:
        return "mine"
    if ours["broadcast"] is False and any(it is not ours and it["broadcast"] is True for it in lst):
        return "other"
    return None


# ---------- 0.6.9: receipt age (W19) ----------
_RAW_SIGNED_AT_KEYS = ("receipt_signed_at", "receiptSignedAt", "signed_at", "signedAt", "receipt_ready_at", "receiptReadyAt", "receipt_at", "receiptAt")


def _pick_key(o, keys):
    if not isinstance(o, dict):
        return None
    for k in keys:
        v = o.get(k)
        if v is not None and v != "":
            return v
    return None


def _fmt_dur(s):
    s = int(round(s))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    if h:
        return f"{h} h {m:02d} min"
    if m:
        return f"{m} min {sec:02d} s"
    return f"{sec} s"


def _now_s(now):
    """now as unix seconds: None (wall clock), a callable, unix seconds or unix ms."""
    if now is None:
        return time.time()
    v = now() if callable(now) else now
    t = ts_seconds(v)
    return t if t is not None else time.time()


def receipt_age(intents, ref=None, taker=None, signed_at=None, now=None, offer=None):
    """W19: a receipt that was signed but never broadcast keeps the offer spoken for, and minepoa publishes no receipt expires_at on the
    intent row. Pure. intents: minepoa GET /api/swap-intents/<offer> rows. ref / taker pick one intent; without them the first signed,
    unbroadcast intent is used. signed_at: when the receipt was signed, if known (minepoa rows carry only created).
    receipt_age_seconds is now minus the signed time; when no signed time is known it is now minus the intent created (the take), an upper
    bound (age_basis "intent_created_upper_bound"). warning is set when a signed receipt is not broadcast. now: unix seconds."""
    raw = [x for x in (intents or []) if isinstance(x, dict)]
    lst = []
    for i, x in enumerate(raw):
        n = _normalized(x, i)
        signed = n["receipt_ready"] is True or _signed_flag(x) is True
        lst.append({"ref": n["ref"], "taker": n["taker"], "created": n["created"], "receipt_ready": signed, "broadcast": n["broadcast"] is True,
                    "row_signed_at": ts_seconds(_pick_key(x, _RAW_SIGNED_AT_KEYS))})
    if ref or taker:
        picked = next((it for it in lst if (ref and it["ref"] == ref) or (taker and it["taker"] and it["taker"] == taker)), None)
    else:
        picked = next((it for it in lst if it["receipt_ready"] and not it["broadcast"]), lst[0] if lst else None)
    now_s = _now_s(now)
    caller = ts_seconds(signed_at)
    rows = [{"ref": it["ref"], "taker": it["taker"]} for it in lst if it["receipt_ready"] and not it["broadcast"]]
    base = {"offer": offer, "ref": (picked or {}).get("ref") or ref, "taker": (picked or {}).get("taker") or taker, "signed_not_broadcast_intents": rows,
            "receipt_expires_at": None,
            "expires_note": "minepoa publishes no receipt expires_at on the intent row; a signed receipt that is never broadcast keeps the offer spoken for until a fill lands or the offer closes"}
    if not picked:
        return dict(base, signed=None, broadcast=None, signed_not_broadcast=None, receipt_age_seconds=None, age_basis=None, signed_at=None, signed_at_iso=None, warning=None)
    signed, bc = picked["receipt_ready"] is True, picked["broadcast"] is True
    s_at = caller if caller is not None else picked["row_signed_at"]
    start = s_at if s_at is not None else (picked["created"] if signed else None)
    age = max(0, int(round(now_s - start))) if start is not None else None
    basis = ("signed_at" if caller is not None else "row_signed_at") if s_at is not None else ("intent_created_upper_bound" if start is not None else None)
    stale = signed and not bc
    warn = None
    if stale:
        age_txt = ""
        if age is not None:
            age_txt = f" (receipt age {_fmt_dur(age)}{', upper bound from the intent create time' if basis == 'intent_created_upper_bound' else ''})"
        warn = {"code": "receipt_signed_not_broadcast",
                "msg": f"receipt_signed_not_broadcast: the receipt is signed but the payment is not broadcast{age_txt}; the offer stays spoken for and no receipt expiry is published"}
    return dict(base, signed=signed, broadcast=bc, signed_not_broadcast=stale, receipt_age_seconds=age if signed else None, age_basis=basis if signed else None,
                signed_at=s_at, signed_at_iso=_iso(s_at), intent_created=picked["created"], intent_created_iso=_iso(picked["created"]), warning=warn)


# ---------- 0.6.9: POASwap 1.1.21 spoken_for / reason_code ----------
def spoken_for_of(row):
    """POASwap 1.1.21 (additive) shows spoken_for and reason_code on /api/v1/status/<offer> and on /book asks (2cea5ed3: spoken_for True,
    reason_code receipt_held_by_other). Pure. present is False when the fields are absent (older POASwap): spoken_for is then None."""
    o = row if isinstance(row, dict) else None
    if o is not None and isinstance(o.get("offer"), dict):
        o = {**o, **o["offer"]}
    if o is None:
        return {"present": False, "spoken_for": None, "reason_code": None, "reason": None}
    sf = o.get("spoken_for") if isinstance(o.get("spoken_for"), bool) else o.get("spokenFor") if isinstance(o.get("spokenFor"), bool) else None
    rc = _s(o.get("reason_code") or o.get("reasonCode"))
    present = sf is not None or rc is not None
    return {"present": present, "spoken_for": sf, "reason_code": rc, "reason": _s(o.get("reason")) if present else None}


# ---------- 0.6.9: dedupe the unscoped pending-receipts reply (W24) ----------
def dedupe_pending_receipts(checkin=None, intents=None, intents_by_offer=None):
    """W24: the unscoped GET /api/hosted/swap-pending-receipts reply can re-list intents that were already signed (6b8ca645's reply listed the
    already receipt_ready 2cea5ed3 / 4Wun1gtp). Pure: pass the reply the caller already has, plus minepoa swap-intents rows per offer if read.
    Returns entries deduped by offer + ref, split into to_sign (not signed anywhere) and already_signed (signed in the reply or in
    swap-intents), and duplicates (listed more than once). Nothing is called, signed or sent."""
    cl = _checkin_list(checkin) or []
    known = {}

    def add_known(offer, rows):
        for i, x in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(x, dict):
                continue
            it = normalize_intent(x, i)
            if it["ref"]:
                known[f"{offer or ''}|{it['ref']}"] = it["receipt_ready"] is True or _signed_flag(x) is True
    if isinstance(intents_by_offer, dict):
        for offer, rows in intents_by_offer.items():
            add_known(offer, rows)
    if isinstance(intents, list):
        for x in intents:
            add_known((x.get("offer") or x.get("offer_id")) if isinstance(x, dict) else None, [x])
    by_key, listed = {}, 0
    for x in cl:
        if not isinstance(x, dict):
            continue
        ref = _s(x.get("ref") or x.get("payment_ref") or x.get("intent_id"))
        if not ref:
            continue
        listed += 1
        offer = _s(x.get("offer") or x.get("offer_id"))
        key = f"{offer or ''}|{ref}"
        if key not in by_key:
            ks = known.get(key) if key in known else known.get(f"|{ref}")
            by_key[key] = {"offer": offer, "ref": ref, "listed_times": 0, "checkin_signed": None, "intents_signed": ks}
        e = by_key[key]
        e["listed_times"] += 1
        s = _signed_flag(x)
        if s is True:
            e["checkin_signed"] = True
        elif s is False and e["checkin_signed"] is None:
            e["checkin_signed"] = False
    entries = []
    for e in by_key.values():
        c_s, i_s = e["checkin_signed"], e["intents_signed"]
        signed = True if (c_s is True or i_s is True) else False if (c_s is False or i_s is False) else None
        entries.append(dict(e, signed=signed))
    already = [e for e in entries if e["signed"] is True]
    to_sign = [e for e in entries if e["signed"] is not True]
    dups = [{"offer": e["offer"], "ref": e["ref"], "listed_times": e["listed_times"]} for e in entries if e["listed_times"] > 1]
    n = len(already)
    note = (f"{n} listed intent{' is' if n == 1 else 's are'} already signed: skip {'it' if n == 1 else 'them'} before signing; the unscoped route re-lists already-signed intents (W24)"
            if n else "no listed intent is already signed")
    return {"checkin_supplied": _checkin_list(checkin) is not None, "listed": listed, "unique": len(entries), "entries": entries, "to_sign": to_sign,
            "already_signed": already, "already_signed_count": n, "to_sign_count": len(to_sign), "duplicates": dups, "note": note}


# ---------- 0.6.9: durable nonce slot, next take ready (W12) ----------
#: W12: one durable nonce slot per taker. BUILD_TTL_S is 15 min from the take; observed gaps between one taker's takes were 18 min 41 s and 20 min 13 s.
DURABLE_SLOT_TTL_S = 900
DURABLE_SLOT_OBSERVED_MAX_S = 1200
_DURABLE_RE = re.compile(r"durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single", re.I)


def _durable_from_error(e):
    if e is None:
        return None
    body = e
    if isinstance(e, dict):
        body = e.get("body") or ((e.get("lastTakeError") or {}).get("body") if isinstance(e.get("lastTakeError"), dict) else None) or e
    text = (body if isinstance(body, str) else json.dumps(body, default=str)) + " " + (str(e.get("message") or "") if isinstance(e, dict) else "")
    if not _DURABLE_RE.search(text):
        return None
    rb = body if isinstance(body, dict) else {}
    m = re.search(r"open durable build \(?([0-9a-zA-Z_-]{6,})", text, re.I)
    bid = rb.get("build_id") if isinstance(rb.get("build_id"), str) and rb.get("build_id") else (m.group(1).rstrip(".") if m else None)
    exp = _first(rb.get("expires_at"), rb.get("expiresAt"), rb.get("build_expires_at"), rb.get("free_at"))
    return {"build_id": bid, "expires_at": exp}


def next_take_ready(last_take_at=None, last_take_error=None, durable_build=None, now=None):
    """W12: when can this taker take again? Pure. Inputs the caller already has: last_take_at (the taker's previous take), last_take_error
    (a saved 409 durable-in-flight), durable_build ({expires_at}). next_take_ready_at is the build's expires_at when known, else
    last_take_at + 900 s (BUILD_TTL_S). latest_ready_at uses the observed 20 min upper bound. durable_in_flight is True while now is before
    next_take_ready_at, or when a saved 409 durable-in-flight has no time. minepoa exposes no read of the open build; nothing is sent."""
    now_s = _now_s(now)
    take = ts_seconds(last_take_at)
    db = durable_build if isinstance(durable_build, dict) else _durable_from_error(last_take_error)
    exp = ts_seconds(_first(db.get("expires_at"), db.get("expiresAt"))) if db else None
    nxt = latest = basis = None
    if exp is not None:
        nxt = latest = exp
        basis = "build_expires_at"
    elif take is not None:
        nxt, latest, basis = take + DURABLE_SLOT_TTL_S, take + DURABLE_SLOT_OBSERVED_MAX_S, "last_take_plus_build_ttl"
    in_flight = (now_s < nxt) if nxt is not None else (True if db else None)
    warn = None
    if in_flight is True:
        when = f"; next take ready at {_iso(nxt)} (BUILD_TTL_S 15 min), at the latest {_iso(latest)} (observed 20 min)" if nxt is not None else ""
        warn = {"code": "durable_in_flight", "msg": f"durable_in_flight: this taker's durable nonce slot is held by the previous take{when}; wait, do not retry the take in a loop"}
    return {"next_take_ready_at": nxt, "next_take_ready_at_iso": _iso(nxt), "latest_ready_at": latest, "latest_ready_at_iso": _iso(latest),
            "wait_seconds": max(0, int(round(nxt - now_s))) if nxt is not None else None, "durable_in_flight": in_flight, "basis": basis,
            "last_take_at": take, "durable_build": db, "ttl_seconds": DURABLE_SLOT_TTL_S, "observed_max_seconds": DURABLE_SLOT_OBSERVED_MAX_S,
            "warning": warn,
            "note": "per-taker throughput is about 1 take per 15 to 20 min (single durable nonce slot, W12). minepoa exposes no read of the open build and no cancel route."}


# ---------- 0.6.9: self-custody take path (W23) ----------
SELF_CUSTODY_TAKE_UNSUPPORTED = "self_custody_take_unsupported"


def take_path(custody=None, hosted_bearer=None, offer=None):
    """W23: which take path does this wallet have? Pure; describes calls, never sends, signs or builds a payment.
    custody: "hosted" (a vault / hosted Agent with a bearer) or "self_custody" (a locally held key). hosted_bearer=False marks no hosted bearer.
    Self-custody returns status "unsupported", reason_code self_custody_take_unsupported: minepoa's take routes are under /api/hosted."""
    c = re.sub(r"[\s-]+", "_", str(custody or "").lower())
    self_ = bool(re.match(r"^(self_custody|selfcustody|local|local_key)$", c)) or (hosted_bearer is False and not re.search(r"hosted|vault", c))
    hosted = {"method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": offer or "<offer id>"},
              "headers": {"Authorization": "Bearer <your hosted credential; the SDK does not attach it>", "Idempotency-Key": "<one key per take>"}}
    if self_:
        return {"status": "unsupported", "supported": False, "custody": "self_custody", "reason_code": SELF_CUSTODY_TAKE_UNSUPPORTED,
                "message": "hosted only for now",
                "reason": "no take path for a self-custody wallet: minepoa's take routes (POST /api/hosted/swap-take, and the coordinated POST /api/hosted/swap-intent) are hosted routes that need a hosted bearer, and no self-custody swap command is documented. Use a hosted Agent for takes until minepoa documents a self-custody take.",
                "hosted_call": hosted, "would_send": False, "sent": False,
                "experimental": True,
                "experimental_path": "team #120 (minepoa operator, Dec 4 09:03 and 09:14 PT): a self-custody taker pays on the other chain itself, only after holding a maker receipt that verifies against the want.to key (self_custody_broadcast_gate), then submits a swap-fill through POST /api/submit with proof.recv_sig (build_self_custody_fill). The Round 17 live buys confirmed this path; the returned experimental flag stays for compatibility.",
                "note": "the SDK never signs, holds keys, builds a payment or sends payment"}
    if re.match(r"^(hosted|vault)$", c) or hosted_bearer is True:
        return {"status": "hosted", "supported": True, "custody": "hosted", "reason_code": None, "reason": None, "hosted_call": hosted, "would_send": False, "sent": False,
                "note": "describe only: your hosted Agent makes the call with its bearer; the SDK never sends it"}
    return {"status": "unknown", "supported": None, "custody": None, "reason_code": None,
            "reason": 'pass custody="hosted" or custody="self_custody" (or hosted_bearer True/False) to tell which take path applies',
            "hosted_call": hosted, "would_send": False, "sent": False, "note": "describe only"}


# ---------- 0.7.4: hosted sign scoped to one offer, and fill beats book ----------
def scope_pending_receipts(checkin=None, offer=None, intents=None, intents_by_offer=None):
    """0.7.4 (POASwap W24): scope an unscoped GET /api/hosted/swap-pending-receipts reply to ONE offer and drop receipts already signed.
    Pure: pass the reply the caller already has (the SDK never calls the unscoped signer) plus minepoa swap-intents rows for the offer.
    to_sign (this offer, not signed anywhere), already_signed (skip), other_offers (listed entries for other offers, out of scope)."""
    d = dedupe_pending_receipts(checkin=checkin, intents=intents, intents_by_offer=intents_by_offer)
    want = offer.lower() if isinstance(offer, str) and offer else None
    same = lambda o: want is not None and isinstance(o, str) and o.lower() == want
    mine = [e for e in d["entries"] if same(e.get("offer"))] if want else []
    other = [e for e in d["entries"] if not same(e.get("offer"))] if want else list(d["entries"])
    to_sign = [e for e in mine if e.get("signed") is not True]
    already = [e for e in mine if e.get("signed") is True]
    return {"offer": offer, "scoped": want is not None, "listed": d["listed"], "on_offer": len(mine), "to_sign": to_sign, "to_sign_count": len(to_sign),
            "already_signed": already, "already_signed_count": len(already), "other_offers": other, "other_offers_count": len(other),
            "would_send": False, "sent": False,
            "note": "pass offer (the 64-hex offer id) to scope the pending-receipts reply to one offer" if want is None
            else f"{len(to_sign)} to sign on this offer; {len(already)} already signed (skipped); {len(other)} on other offers (out of scope)"}


def _book_asks(book):
    out = []
    b = book.get("body") if isinstance(book, dict) and isinstance(book.get("body"), dict) else book
    if isinstance(b, list):
        return [x for x in b if isinstance(x, dict)]
    if not isinstance(b, dict):
        return out
    for p in b.get("pairs") or []:
        if isinstance(p, dict):
            out.extend(a for a in p.get("asks") or [] if isinstance(a, dict))
    for k in ("asks", "offers", "items"):
        if isinstance(b.get(k), list):
            out.extend(a for a in b[k] if isinstance(a, dict))
    return out


def fill_beats_book(offer=None, fill_response=None, book=None):
    """0.7.4 (POASwap W15): after a 200 fill response, the offer is filled even if the book still lists it open. Pure.
    fill_response: the fill call result you already have (submit_signed_tx result for a swap-fill, a hosted complete reply, or
    {"http_status", "body"}). book: a POASwap /book body (pairs[].asks[]) or a list of asks."""
    fr = fill_response if isinstance(fill_response, dict) else {}
    http = next((v for v in (fr.get("http_status"), fr.get("httpStatus"), fr.get("status_code"), fr.get("status") if isinstance(fr.get("status"), int) and not isinstance(fr.get("status"), bool) else None)
                 if isinstance(v, int) and not isinstance(v, bool)), None)
    st = fr["status"].lower() if isinstance(fr.get("status"), str) else None
    body = fr.get("reply", fr.get("body", fr.get("data")))
    body_err = isinstance(body, dict) and bool(body.get("error") or body.get("ok") is False)
    if http is not None:
        fill_ok = 200 <= http < 300 and not body_err
    elif st:
        fill_ok = st in ("accepted", "queued", "duplicate", "filled", "sent", "ok") and not body_err
    elif fr.get("ok") is True or (isinstance(body, dict) and body.get("ok") is True):
        fill_ok = not body_err
    else:
        fill_ok = False
    asks = _book_asks(book)
    hit = next((a for a in asks if (a.get("id") or a.get("offer_id") or a.get("offerId") or a.get("offer")) == offer), None) if offer else None
    listed = hit is not None
    book_state = str(hit.get("state") or hit.get("status") or "open").lower() if listed else None
    listed_open = listed and (book_state is None or book_state in ("open", "live") or hit.get("held") is False)
    state = "filled" if fill_ok else (book_state or "open") if listed else None
    return {"offer": offer, "filled": fill_ok, "state": state, "source": "fill_response" if fill_ok else "book" if listed else None,
            "fill_http_status": http, "fill_status": st, "book_listed": listed, "book_state": book_state, "book_stale": bool(fill_ok and listed_open),
            "note": ("fill beats book: the fill response was 200 but the book still lists the offer; treat it as filled" if listed_open
                     else "the fill response was a success: filled") if fill_ok else "no successful fill response: the book listing stands"}


# ---------- 0.7.6: release detection (minepoa 5th-attestation release, 12:00 PM PT Sat Dec 5 2026) ----------
def _is_close_record(b):
    return isinstance(b, dict) and ("escrow_refunds" in b or "escrowRefunds" in b
                                    or (("rewards" in b or "closes" in b) and "epoch" in b and "offer_id" not in b and "state" not in b))


def release_of(reply, offer=None):
    """0.7.6: is the offer released? Reads only a minepoa GET /api/swaps/<id> reply. A release shows there as state filled with its fill txids
    (keyless; the offer also leaves the open list within about 30 s). Epoch close records carry no release field (only escrow_refunds), so a
    close record is refused: released is None with source close_record. A held row reports its payment attestations; a fill that reached 5
    before activation releases at the next re-derive or checkpoint bake, so keep re-reading. Filled rows can lag about 25 min after a node restart. Pure."""
    b = reply
    if isinstance(reply, dict) and isinstance(reply.get("body"), dict) and "state" not in reply:
        b = reply["body"]
    if _is_close_record(b):
        return {"offer": offer, "released": None, "state": None, "fill_txids": [], "attestations": None, "source": "close_record", "confirmed": False,
                "note": "close records carry no release field (only escrow_refunds); read minepoa /api/swaps/<id>"}
    if not isinstance(b, (dict, list)):
        return {"offer": offer, "released": None, "state": None, "fill_txids": [], "attestations": None, "source": None, "confirmed": False, "note": "no /api/swaps/<id> reply"}
    if isinstance(b, list):
        row = next((x for x in b if isinstance(x, dict) and (x.get("offer_id") or x.get("id")) == offer), None)
    else:
        row = {**b, **b["offer"]} if isinstance(b.get("offer"), dict) else b
    state = offer_state_of_row(b, offer)
    fill_ids = _fill_ids(row) if isinstance(row, dict) else []
    n = None
    for k in ("payment_attestations", "paymentAttestations", "attestation_count", "qualified_attestations"):
        v = (row or {}).get(k) if isinstance(row, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            n = v
            break
    released = None if state is None else str(state).lower() == "filled"
    oid = offer or ((row or {}).get("offer_id") or (row or {}).get("id") if isinstance(row, dict) else None)
    note = (("released: filled with fill txids" if fill_ids else "filled; fill txids not listed yet") if released
            else "no state on the row" if state is None else f"not released: state {state}")
    return {"offer": oid, "released": released, "state": state, "fill_txids": fill_ids, "attestations": n, "source": "minepoa_swaps",
            "confirmed": bool(released) and len(fill_ids) > 0, "note": note}
