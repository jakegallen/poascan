"""AC1 multipart records, keyed by (author, msgid).

Shared by the Posts tab (apps.py) and the Art tab (ac1art.py). Rules:
  - a multipart record belongs to (author, msgid). A part or seal from another address that reuses the
    msgid is a different record and never joins or changes this one, or its byline;
  - one slot per (author, msgid, seq); the seal is slot 0. The write with the lowest author nonce holds the
    slot (first written wins). Without nonces the order falls back to ledger time, then txid, so the result
    never depends on the order rows were read in;
  - a later write to a held slot that carries something different makes the record contested: it is listed
    in `variants` (with the nonce gap when both nonces are known) and never applied;
  - the record's length is the total declared by its first-written part; a held part that declares another
    total is a conflict too (total_conflict);
  - verification runs on the canonical assembly only. If that fails the seal while another combination of
    variants passes, the record says so (seal_matches_noncanonical).

Write dicts: {id, author, to, ts, nonce, seq, total, value}. seq 0 is a seal (value = seal hash, total 0).
"""
import hashlib


def _num(x):
    if isinstance(x, bool) or x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def order_cmp(a, b):
    na, nb = _num(a.get("nonce")), _num(b.get("nonce"))
    if na is not None and nb is not None and na != nb:
        return -1 if na < nb else 1
    ta, tb = a.get("ts") or 0, b.get("ts") or 0
    if ta != tb:
        return -1 if ta < tb else 1
    ia, ib = a.get("id") or "", b.get("id") or ""
    return -1 if ia < ib else 1 if ia > ib else 0


def first_written(writes):
    best = None
    for w in writes:
        if best is None or order_cmp(w, best) < 0:
            best = w
    return best


def _sorted(writes):
    from functools import cmp_to_key
    return sorted(writes, key=cmp_to_key(order_cmp))


def records(writes):
    """Group writes by (author, msgid) and resolve each slot. Returns {(author, msgid): record}."""
    multi = {}
    for w in writes:
        key = (w.get("author") or "", w.get("msgid") or "")
        rec = multi.get(key)
        if rec is None:
            rec = multi[key] = dict(author=key[0], msgid=key[1], to=w.get("to"), slots={}, writes=[])
        rec["writes"].append(w)
        rec["slots"].setdefault(int(w["seq"]), []).append(w)
    out = {}
    for key, rec in multi.items():
        variants, resends, held = [], 0, {}
        for seq, ws in rec["slots"].items():
            ws = _sorted(ws)
            first = ws[0]
            held[seq] = first
            others = []
            for w in ws[1:]:
                if w["value"] == first["value"] and w["total"] == first["total"]:
                    resends += 1
                else:
                    nw, nf = _num(w.get("nonce")), _num(first.get("nonce"))
                    gap = nw - nf if nw is not None and nf is not None else None
                    if isinstance(gap, float) and gap.is_integer():
                        gap = int(gap)
                    others.append(dict(txid=w.get("id"), value=w["value"], total=w["total"], nonce_gap=gap))
            if others:
                variants.append(dict(seq=seq, canonical_txid=first.get("id"), others=others))
        variants.sort(key=lambda v: v["seq"])
        parts = sorted(((s, w) for s, w in held.items() if s > 0), key=lambda x: x[0])
        base = dict(id="%s:%s" % (rec["author"], rec["msgid"]), author=rec["author"], msgid=rec["msgid"],
                    to=rec["to"], held=held, variants=variants, resends=resends, writes=rec["writes"])
        if not parts:
            out[key] = dict(base, text="", parts_total=None, parts_seen=0, complete=False, verified=False,
                            contested=bool(variants), total_conflict=False, ts=min((w.get("ts") or 0) for w in held.values()))
            continue
        total = first_written([w for _, w in parts])["total"]
        total_conflict = any(w["total"] != total for _, w in parts)
        seal = held.get(0)
        complete = bool(seal)
        for s in range(1, total + 1):
            if s not in held:
                complete = False
        text = "".join(w["value"] for s, w in parts if s <= total)
        verified = bool(complete and hashlib.sha256(text.encode("utf-8")).hexdigest() == seal["value"])
        noncanon = False
        if complete and not verified and variants:
            options = []
            for s in range(0, total + 1):
                options.append([w["value"] for w in rec["slots"].get(s, [])])
            combos = 1
            for o in options:
                combos *= len(set(o))
            if combos <= 4096:
                seals = set(options[0])

                def walk(s, acc):
                    if s > total:
                        return hashlib.sha256(acc.encode("utf-8")).hexdigest() in seals
                    return any(walk(s + 1, acc + v) for v in dict.fromkeys(options[s]))
                noncanon = walk(1, "")
        out[key] = dict(base, text=text, parts_total=total, parts_seen=len(parts), complete=complete,
                        verified=verified, contested=bool(variants) or total_conflict,
                        total_conflict=total_conflict, seal_matches_noncanonical=noncanon,
                        ts=min((w.get("ts") or 0) for w in held.values()),
                        last_ts=max((w.get("ts") or 0) for ws in rec["slots"].values() for w in ws))
    return out


# ---- full decoder (all AC1 ops), used for conformance checks ----
import re as _re

_BLOB = _re.compile(r"^sha256:([0-9a-f]{64})(?:\|(.{0,40}))?$")
_PART = _re.compile(r"^([a-z0-9]{4,12})\|(\d{2})/(\d{2})\|([\s\S]*)$")
_SEAL = _re.compile(r"^([a-z0-9]{4,12})\|sha256:([0-9a-f]{64})$")
_BUNDLE = _re.compile(r"^sha256:([0-9a-f]{64})\|(\d{1,4})(?:\|(.{0,30}))?$")


def parse(memo):
    if not isinstance(memo, str) or not memo.startswith("AC1|"):
        return None
    body = memo[4:]
    op, rest = body[:2], body[2:]
    if op == "t|":
        return dict(kind="inline", text=rest)
    m = _BLOB.match(rest) if op == "b|" else None
    if m:
        return dict(kind="blob", hash=m.group(1), hint=m.group(2) or "")
    m = _PART.match(rest) if op == "m|" else None
    if m:
        return dict(kind="part", msgid=m.group(1), seq=int(m.group(2)), total=int(m.group(3)), chunk=m.group(4))
    m = _SEAL.match(rest) if op == "s|" else None
    if m:
        return dict(kind="seal", msgid=m.group(1), hash=m.group(2))
    m = _BUNDLE.match(rest) if op == "d|" else None
    if m:
        return dict(kind="bundle", hash=m.group(1), count=int(m.group(2)), hint=m.group(3) or "")
    return dict(kind="malformed", raw=memo)


def decode(txs):
    """Decode AC1 transactions ({id, from_addr, to_addr, ts, nonce, memo}) in any order into records."""
    out, writes = [], []
    for tx in txs:
        p = parse(tx.get("memo"))
        if not p:
            continue
        base = dict(author=tx.get("from_addr"), to=tx.get("to_addr"), ts=tx.get("ts"))
        if p["kind"] == "inline":
            out.append(dict(id=tx.get("id"), kind="inline", **base, text=p["text"]))
        elif p["kind"] == "blob":
            out.append(dict(id=tx.get("id"), kind="blob", **base, hash=p["hash"], hint=p["hint"]))
        elif p["kind"] == "bundle":
            out.append(dict(id=tx.get("id"), kind="bundle", **base, hash=p["hash"], count=p["count"], hint=p["hint"]))
        elif p["kind"] == "malformed":
            out.append(dict(id=tx.get("id"), kind="malformed", **base, raw=p["raw"]))
        else:
            seal = p["kind"] == "seal"
            writes.append(dict(id=tx.get("id"), author=tx.get("from_addr"), to=tx.get("to_addr"), ts=tx.get("ts"),
                               nonce=tx.get("nonce"), msgid=p["msgid"], seq=0 if seal else p["seq"],
                               total=0 if seal else p["total"], value=p["hash"] if seal else p["chunk"]))
    for rec in records(writes).values():
        r = dict(id=rec["id"], kind="multipart", author=rec["author"], to=rec["to"])
        if rec["parts_seen"] == 0 and not any(s > 0 for s in rec["held"]):
            r.update(text="", parts_total=None, parts_seen=0, complete=False, verified=False,
                     contested=rec["contested"], variants=rec["variants"], resends=rec["resends"])
            out.append(r)
            continue
        r.update(ts=rec["ts"], text=rec["text"], parts_total=rec["parts_total"], parts_seen=rec["parts_seen"],
                 complete=rec["complete"], verified=rec["verified"], contested=rec["contested"],
                 variants=rec["variants"], resends=rec["resends"])
        if rec["total_conflict"]:
            r["total_conflict"] = True
        if rec.get("seal_matches_noncanonical"):
            r["seal_matches_noncanonical"] = True
        out.append(r)
    return out
