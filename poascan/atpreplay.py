"""Combined unofficial ATP-20 and ATP-721 replay in one (ts, id) order.

ATP-721 mint fees debit the minter's unofficial ATP-20 balance (LabLeak 3218). A full
combined replay is cheap at the current size. Both atp20.replay and atp721.replay call
this so a later ATP-20-only rebuild cannot wipe the fee burns.
"""
import threading, time, json
from . import db
from . import atp20 as T20
from . import atp721 as T721
from . import ws42 as WS42

LOCK = threading.Lock()
WS42_BATCH = 200   # WS42 item 1: a diff-based replay writes at most this many rows per transaction, releasing db._wlock between batches


def _ws42_apply(table, pk_cols, all_cols, desired):
    """WS42 item 1: bring a derived table to `desired` by writing only the difference. Current rows are read and
    diffed OUTSIDE the write lock; inserts and changed rows go through INSERT OR REPLACE and gone rows through
    DELETE, both in <=WS42_BATCH batches. Each db.write takes and releases db._wlock on its own, so the lock is
    freed between batches and a waiting writer (a live close ingest, a swaps update) runs between them. The table
    is never emptied first, so a reader never sees a momentarily empty table. desired: {pk_tuple: full_tuple}."""
    cur = {}
    for r in db.q("SELECT " + ", ".join(all_cols) + " FROM " + table):
        cur[tuple(r[c] for c in pk_cols)] = tuple(r[c] for c in all_cols)
    upsert = [v for k, v in desired.items() if cur.get(k) != v]
    delete = [k for k in cur if k not in desired]
    ins = "INSERT OR REPLACE INTO " + table + "(" + ", ".join(all_cols) + ") VALUES(" + ",".join("?" * len(all_cols)) + ")"
    for i in range(0, len(upsert), WS42_BATCH):
        db.write(ins, upsert[i:i + WS42_BATCH], many=True); time.sleep(0)
    where = " AND ".join(c + "=?" for c in pk_cols)
    for i in range(0, len(delete), WS42_BATCH):
        db.write("DELETE FROM " + table + " WHERE " + where, delete[i:i + WS42_BATCH], many=True); time.sleep(0)


def _ws42_ops(table, results):
    """WS42 item 1: update atp20_ops / atp721_ops valid+reason, writing only the rows whose (valid, reason) differ
    from what is stored, in <=WS42_BATCH batches with the lock released between them. The ops rows themselves are
    inserted by ingest(); this only refreshes the replay verdict, so no row is deleted here."""
    if not results:
        return
    cur = {r["txid"]: (r["valid"], r["reason"]) for r in db.q("SELECT txid, valid, reason FROM " + table)}
    changed = [(v, rsn, tid) for tid, v, rsn in results if cur.get(tid) != (v, rsn)]
    for i in range(0, len(changed), WS42_BATCH):
        db.write("UPDATE " + table + " SET valid=?, reason=? WHERE txid=?", changed[i:i + WS42_BATCH], many=True); time.sleep(0)
# 1.26.464: a page or API read that stores one tx (a tx page, an address read, the fast index) used to run the full
# combined replay inline, under LOCK, while holding a heavy slot. On Dec 9 2026 the stuck and spike dumps showed tx page
# renders queued on LOCK and the db write lock with every heavy slot held, so /api/v1/tx, address txs and receipts shed
# 503. Those sources now only mark the tables dirty; the "atp_flush" indexer job replays once within FLUSH_S.
DEFER_SOURCES = ("explorer/tx", "explorer/address", "fast-index")
FLUSH_S = 30
_DIRTY = threading.Event()
PENDING_BLOB = "ws42:replay_pending"   # WS42 item 1: durable marker so a crash between ingest and replay is recovered
_PLOCK = threading.Lock()   # WS42 item 6: serialize generation bumps so two concurrent ingests never collide on the marker


def _pending_gen():
    try: return int((db.get_blob(PENDING_BLOB)[0] or {}).get("gen") or 0)
    except Exception: return 0


def mark_pending():
    """WS42 item 6: persist a pending-replay marker carrying a NEW generation before changed ops are stored. Raises
    when the marker cannot be persisted (for example a visitor write skipped because the write lock is busy), so the
    caller leaves its dirty-queue entry in place for retry instead of storing ops with no durable marker. A no-op
    with the flag off."""
    if not WS42.on():
        return
    with _PLOCK:
        g = _pending_gen() + 1
        ok = db.write("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,?)",
                      (PENDING_BLOB, int(time.time()), json.dumps({"pending": 1, "gen": g})))
    if not ok:
        raise RuntimeError("ws42 pending-replay marker not persisted (write lock busy)")


def clear_pending():
    if WS42.on():
        try: db.put_blob(PENDING_BLOB, {"pending": 0, "gen": _pending_gen()})
        except Exception: pass


def _clear_pending_if(gen0):
    """WS42 item 6: clear the durable marker only when no newer change was recorded during the replay (the stored
    generation is still the one captured before _replay read the ops). A change that arrived meanwhile left a higher
    generation, so the marker stays and the next flush replays again."""
    if not WS42.on():
        return
    with _PLOCK:
        cur = _pending_gen()
        if cur <= gen0:
            try: db.put_blob(PENDING_BLOB, {"pending": 0, "gen": cur})
            except Exception: pass


def pending():
    """WS42: True when ingest stored changed ops and no replay has succeeded since (survives a restart)."""
    try: return bool((db.get_blob(PENDING_BLOB)[0] or {}).get("pending"))
    except Exception: return False


def defer():
    """Mark ATP-20 and ATP-721 state for one replay by the background flush (no work on the caller's thread). The
    in-memory event alone schedules the replay for this process; the durable marker is best effort here (if it cannot
    be persisted the set event still drives flush, and flush also recovers a durable marker on its own)."""
    _DIRTY.set()
    try: mark_pending()
    except Exception: pass

def dirty():
    return _DIRTY.is_set()

def flush():
    """The background job: one combined replay when a deferred ingest changed an op. Local database only. WS42 item 6:
    also recover a durable owed replay (a marker persisted by an ingest whose in-memory event was lost to a crash or a
    defer that could not set it) without needing a restart."""
    if not _DIRTY.is_set():
        if WS42.on() and pending():
            _DIRTY.set()
        else:
            return 0
    _DIRTY.clear()
    try: return replay()
    except Exception:
        _DIRTY.set(); raise

FEE_DEBIT = "minter"
FEE_NOTE = ("On a valid ATP-721 mint, the fee in fee_tick is debited from the minter's unofficial "
            "ATP-20 balance, burn_pct is burned, and the rest is credited to the collection deployer. "
            "A mint whose minter lacks the fee is ignored (insufficient_fee_balance). ATP-20 and "
            "ATP-721 ops share one (ts, id) order.")


def ensure():
    """Replay once after a code change to the fee rule, or when either side has never replayed."""
    T20._ensure()
    T721._ensure()
    st20, st721 = T20._get_state(), T721._get_state()
    if (st20.get("fee_debit") != FEE_DEBIT) or (st721.get("fee_debit") != FEE_DEBIT):
        replay()


def replay():
    """Rebuild ATP-20 and ATP-721 tables from both op lists in one (ts, id) order."""
    T20._ensure()
    T721._ensure()
    with LOCK:
        gen0 = _pending_gen() if WS42.on() else 0   # WS42 item 6: capture the generation before _replay reads the ops (flag off: no extra blob read, byte-identical)
        out = _replay()
    _clear_pending_if(gen0)   # clear only if no newer change was recorded during the replay (no-op with the flag off)
    return out


def _replay():
    ops20 = [dict(r, _fam="20") for r in db.q("SELECT * FROM atp20_ops")]
    ops721 = [dict(r, _fam="721") for r in db.q("SELECT * FROM atp721_ops")]
    ops = ops20 + ops721
    ops.sort(key=lambda o: (int(o.get("ts") or 0), o.get("txid") or "", 0 if o.get("_fam") == "20" else 1))

    tokens, bals, mints = {}, {}, {}
    cols, units, held = {}, {}, {}
    results20, results721 = [], []

    def bal(tick, addr):
        return bals.get((tick, addr), 0)

    def add(tick, addr, delta):
        k = (tick, addr)
        n = bals.get(k, 0) + delta
        if n < 0:
            return False
        if n == 0:
            bals.pop(k, None)
        else:
            bals[k] = n
        return True

    def apply20(op):
        txid = op.get("txid")
        if not int(op.get("final") or 0):
            results20.append((txid, None, "pending")); return
        if T20._slot_superseded(txid, op.get("from_addr"), op.get("nonce")):
            results20.append((txid, 0, "superseded")); return
        parsed, reason = T20.parse_memo(op.get("memo"))
        if reason or not parsed:
            results20.append((txid, 0, reason or "malformed")); return
        kind, tick = parsed["op"], parsed["tick"]
        fr, to = op.get("from_addr"), op.get("to_addr")
        tok = tokens.get(tick)
        if kind == "d":
            if tok:
                results20.append((txid, 0, "tick_already_deployed")); return
            if not T20._self(fr, to):
                results20.append((txid, 0, "not_self_transfer")); return
            tokens[tick] = dict(tick=tick, deployer=fr, max_supply=parsed["max_supply"],
                                decimals=parsed["decimals"], meta_cid=parsed.get("meta_cid"),
                                mint_auth=parsed.get("mint_auth") or "deployer",
                                deploy_txid=txid, deploy_ts=int(op.get("ts") or 0), minted=0, burned=0)
            results20.append((txid, 1, None)); return
        if not tok:
            results20.append((txid, 0, "unknown_tick")); return
        if kind in ("m", "b") and not T20._self(fr, to):
            results20.append((txid, 0, "not_self_transfer")); return
        if kind == "t" and T20._self(fr, to):
            results20.append((txid, 0, "self_transfer")); return
        amt = int(parsed["amt"])
        if kind == "m":
            auth = T20.parse_auth(tok.get("mint_auth"))
            if auth is None:
                results20.append((txid, 0, "bad_mint_auth")); return
            if auth[0] == "deployer" and fr != tok["deployer"]:
                results20.append((txid, 0, "mint_not_authorized")); return
            if auth[0] == "open" and len(auth) == 3:
                per, cap = auth[1], auth[2]
                if amt != per:
                    results20.append((txid, 0, "mint_amount")); return
                if mints.get((tick, fr), 0) >= cap:
                    results20.append((txid, 0, "mint_cap")); return
            if tok["minted"] + amt > int(tok["max_supply"]):
                results20.append((txid, 0, "mint_overflow")); return
            add(tick, fr, amt)
            tok["minted"] += amt
            mints[(tick, fr)] = mints.get((tick, fr), 0) + 1
            results20.append((txid, 1, None)); return
        if kind == "t":
            if bal(tick, fr) < amt:
                results20.append((txid, 0, "insufficient_balance")); return
            add(tick, fr, -amt)
            add(tick, to, amt)
            results20.append((txid, 1, None)); return
        if kind == "b":
            acct = T20.burn_account(op, tok)
            if not acct:
                results20.append((txid, 0, "burn_no_account")); return
            if bal(tick, acct) < amt:
                results20.append((txid, 0, "insufficient_balance")); return
            add(tick, acct, -amt)
            tok["burned"] += amt
            results20.append((txid, 1, None)); return
        results20.append((txid, 0, "unknown_op"))

    def apply721(op):
        txid = op.get("txid")
        if not int(op.get("final") or 0):
            results721.append((txid, None, "pending")); return
        parsed, reason = T721.parse_memo(op.get("memo"))
        if reason or not parsed:
            results721.append((txid, 0, reason or "malformed")); return
        kind, col = parsed["op"], parsed["col"]
        fr, to = op.get("from_addr"), op.get("to_addr")
        rec = cols.get(col)
        if kind == "d":
            if rec:
                results721.append((txid, 0, "collection_already_deployed")); return
            if not T721._self(fr, to):
                results721.append((txid, 0, "not_self_transfer")); return
            burn = T721.burn_amount(parsed["fee"], parsed["burn_pct"])
            cols[col] = dict(col=col, deployer=fr, file_sha=parsed["file_sha"], mime=parsed["mime"],
                             total=parsed["total"], fee=parsed["fee"], fee_tick=parsed["fee_tick"],
                             burn_pct=parsed["burn_pct"], burn_fee=str(burn) if burn is not None else None,
                             max_per_addr=parsed["max_per_addr"], title=parsed.get("title"),
                             deploy_txid=txid, deploy_ts=int(op.get("ts") or 0), minted=0,
                             fee_burned=0, deployer_fees=0)
            held[col] = {}
            results721.append((txid, 1, None)); return
        if not rec:
            results721.append((txid, 0, "unknown_collection")); return
        unit = parsed["unit"]
        if unit < 1 or unit > int(rec["total"]):
            results721.append((txid, 0, "unit_range")); return
        key = (col, unit)
        if kind == "m":
            if not T721._self(fr, to):
                results721.append((txid, 0, "not_self_transfer")); return
            if key in units:
                results721.append((txid, 0, "duplicate_unit")); return
            got = held[col].get(fr, 0)
            if got >= int(rec["max_per_addr"]):
                results721.append((txid, 0, "over_addr_cap")); return
            fee = int(rec["fee"] or 0)
            tick = rec.get("fee_tick")
            if fee > 0:
                if bal(tick, fr) < fee:
                    results721.append((txid, 0, "insufficient_fee_balance")); return
                burn = int(rec["burn_fee"] or 0) if rec.get("burn_fee") is not None else (T721.burn_amount(fee, rec["burn_pct"]) or 0)
                rest = fee - burn
                add(tick, fr, -fee)
                tok = tokens.get(tick)
                if tok:
                    tok["burned"] += burn
                rec["fee_burned"] = rec.get("fee_burned", 0) + burn
                if rest:
                    add(tick, rec["deployer"], rest)
                    rec["deployer_fees"] = rec.get("deployer_fees", 0) + rest
            ts = int(op.get("ts") or 0)
            units[key] = dict(col=col, unit=unit, addr=fr, mint_txid=txid, mint_ts=ts,
                              last_txid=txid, last_ts=ts)
            held[col][fr] = got + 1
            rec["minted"] += 1
            results721.append((txid, 1, None)); return
        if kind == "t":
            if T721._self(fr, to):
                results721.append((txid, 0, "self_transfer")); return
            cur = units.get(key)
            if not cur or cur["addr"] != fr:
                results721.append((txid, 0, "not_owner")); return
            got = held[col].get(to, 0)
            if got >= int(rec["max_per_addr"]):
                results721.append((txid, 0, "over_addr_cap")); return
            held[col][fr] = held[col].get(fr, 1) - 1
            if held[col][fr] <= 0:
                held[col].pop(fr, None)
            held[col][to] = got + 1
            ts = int(op.get("ts") or 0)
            cur["addr"] = to
            cur["last_txid"] = txid
            cur["last_ts"] = ts
            results721.append((txid, 1, None)); return
        results721.append((txid, 0, "unknown_op"))

    for op in ops:
        if op.get("_fam") == "20":
            apply20(op)
        else:
            apply721(op)

    holders20 = {}
    for (tick, addr), n in bals.items():
        holders20[tick] = holders20.get(tick, 0) + 1
    _tok20_rows = [(t["tick"], t["deployer"], t["max_supply"], t["decimals"], t.get("meta_cid"), t.get("mint_auth"),
                    t["deploy_txid"], t["deploy_ts"], str(t["minted"]), str(t["burned"]), holders20.get(t["tick"], 0))
                   for t in tokens.values()]
    _bal20_rows = [(tick, addr, str(n), int(mints.get((tick, addr), 0))) for (tick, addr), n in bals.items()]
    if WS42.on():
        # WS42 item 1: write only the rows that changed, in <=200 batches, never emptying a table first.
        _ws42_apply("atp20_tokens",
                    ("tick",), ("tick", "deployer", "max_supply", "decimals", "meta_cid", "mint_auth", "deploy_txid", "deploy_ts", "minted", "burned", "holder_count"),
                    {(r[0],): r for r in _tok20_rows})
        _ws42_apply("atp20_balances", ("tick", "addr"), ("tick", "addr", "amount", "mint_count"),
                    {(r[0], r[1]): r for r in _bal20_rows})
        _ws42_ops("atp20_ops", results20)
    else:
        db.write("DELETE FROM atp20_tokens")
        db.write("DELETE FROM atp20_balances")
        if tokens:
            db.write("""INSERT INTO atp20_tokens(tick,deployer,max_supply,decimals,meta_cid,mint_auth,deploy_txid,deploy_ts,minted,burned,holder_count)
              VALUES(?,?,?,?,?,?,?,?,?,?,?)""", _tok20_rows, many=True)
        if bals:
            db.write("INSERT INTO atp20_balances(tick,addr,amount,mint_count) VALUES(?,?,?,?)", _bal20_rows, many=True)
        if results20:
            db.write("UPDATE atp20_ops SET valid=?, reason=? WHERE txid=?",
                     [(v, r, tid) for tid, v, r in results20], many=True)
    applied20 = sum(1 for _, v, _ in results20 if v == 1)
    ignored20 = sum(1 for _, v, _ in results20 if v == 0)
    pending20 = sum(1 for _, v, _ in results20 if v is None)
    ts20 = [int(o.get("ts") or 0) for o in ops20 if int(o.get("final") or 0) and o.get("ts")]
    T20._put_state({
        "ordering": T20.ORDERING,
        "burn": T20.BURN_DEBIT,
        "fee_debit": FEE_DEBIT,
        "applied": str(applied20),
        "ignored": str(ignored20),
        "pending": str(pending20),
        "tokens": str(len(tokens)),
        "first_ts": str(min(ts20) if ts20 else 0),
        "last_ts": str(max(ts20) if ts20 else 0),
        "replayed_at": str(int(time.time())),
        "ops": str(len(ops20)),
    })

    holders721 = {}
    for (c, _u), u in units.items():
        holders721.setdefault(c, set()).add(u["addr"])
    _col721_rows = [(t["col"], t["deployer"], t["file_sha"], t["mime"], t["total"], t["fee"], t["fee_tick"],
                     t["burn_pct"], t.get("burn_fee"), t["max_per_addr"], t.get("title"), t["deploy_txid"],
                     t["deploy_ts"], t["minted"], len(holders721.get(t["col"]) or ()),
                     str(t.get("deployer_fees") or 0), str(t.get("fee_burned") or 0))
                    for t in cols.values()]
    _unit721_rows = [(u["col"], u["unit"], u["addr"], u["mint_txid"], u["mint_ts"], u["last_txid"], u["last_ts"])
                     for u in units.values()]
    if WS42.on():
        _ws42_apply("atp721_collections",
                    ("col",), ("col", "deployer", "file_sha", "mime", "total", "fee", "fee_tick", "burn_pct", "burn_fee", "max_per_addr", "title", "deploy_txid", "deploy_ts", "minted", "holder_count", "deployer_fees", "fee_burned"),
                    {(r[0],): r for r in _col721_rows})
        _ws42_apply("atp721_units", ("col", "unit"), ("col", "unit", "addr", "mint_txid", "mint_ts", "last_txid", "last_ts"),
                    {(r[0], r[1]): r for r in _unit721_rows})
        _ws42_ops("atp721_ops", results721)
    else:
        db.write("DELETE FROM atp721_collections")
        db.write("DELETE FROM atp721_units")
        if cols:
            db.write("""INSERT INTO atp721_collections(col,deployer,file_sha,mime,total,fee,fee_tick,burn_pct,burn_fee,max_per_addr,title,deploy_txid,deploy_ts,minted,holder_count,deployer_fees,fee_burned)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", _col721_rows, many=True)
        if units:
            db.write("""INSERT INTO atp721_units(col,unit,addr,mint_txid,mint_ts,last_txid,last_ts)
              VALUES(?,?,?,?,?,?,?)""", _unit721_rows, many=True)
        if results721:
            db.write("UPDATE atp721_ops SET valid=?, reason=? WHERE txid=?",
                     [(v, r, tid) for tid, v, r in results721], many=True)
    applied721 = sum(1 for _, v, _ in results721 if v == 1)
    ignored721 = sum(1 for _, v, _ in results721 if v == 0)
    pending721 = sum(1 for _, v, _ in results721 if v is None)
    ts721 = [int(o.get("ts") or 0) for o in ops721 if int(o.get("final") or 0) and o.get("ts")]
    T721._put_state({
        "ordering": T721.ORDERING,
        "fee_debit": FEE_DEBIT,
        "applied": str(applied721),
        "ignored": str(ignored721),
        "pending": str(pending721),
        "collections": str(len(cols)),
        "units": str(len(units)),
        "first_ts": str(min(ts721) if ts721 else 0),
        "last_ts": str(max(ts721) if ts721 else 0),
        "replayed_at": str(int(time.time())),
        "ops": str(len(ops721)),
    })
    return dict(applied=applied20 + applied721, ignored=ignored20 + ignored721,
                pending=pending20 + pending721, tokens=len(tokens), collections=len(cols),
                applied_20=applied20, applied_721=applied721)
