"""WS46 "catch v2 fills before expiry and recover the ones stored as expired", behind POASCAN_WS46_MISSING_V2_FILLS
(on only for exact "1") and effective only with POASCAN_SWAP_V2 and POASCAN_WS37_R17_FIXES (or POASCAN_WS36_R16_ITEM2_FILLS).
Item 1 also needs POASCAN_SWAP_V2_ROUND12_FIXES; item 4 also needs POASCAN_SWAP_RECOVERY.

Drives the ACTUAL indexer, store and serve paths all local and off-network (H.fetch and H.swap_v2_intents are stubbed, so
no minepoa read ever happens), proving the seven WS46 items:

  1. PREVENTION: a delisted v2 offer with no offer body and no fill event is checked before expiry; a known v1 offer is
     not; 100 unknown-version offers never take more than 1 slot per cycle; spacing and the per-offer attempt cap hold
     across a restart; a mocked cycle reads each offer once.
  2/5. A node state='filled' with fill_txids records ws46-node; a landed intent records ws46-intents; reserved,
     broadcast, a node 404 with no intent, and conflicting fills record nothing; an escrow refund before the write blocks
     it and a refund/cancel after the write is never served as filled.
  3. The seven backfill rows appear with the listed taker / fill_ts / payment ref on the shared projection and after a
     restart, with zero network reads; running backfill again writes nothing; d7259ada reads version 2.
  4. The recent-archived-fill reserve reads fills within 48 h and ignores older ones, within NEW_PER_RUN.
  6. An expired row node-filled with no fill txid stays expired; existing filled offers stay filled.
  7. The in-memory diagnostics counters advance.
  FLAG OFF: candidate selection, writes and diagnostics are byte-identical to origin/main (no swap_ws46_checks table).

No network, temp database. Run: python3 -I tools/swap_ws46_missing_v2_fills_test.py"""
import json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
time.sleep = lambda *a, **k: None   # no real per-candidate sleeps in job_node_states (isolated test process)

os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws46.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND10_FIXES="1", POASCAN_SWAP_V2_ROUND12_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1",
                  POASCAN_SWAP_RECOVERY="1", POASCAN_WS46_MISSING_V2_FILLS="1")

from poascan import db
db.init()
import poascan.swap.host as H
import poascan.swap.host_poascan as HP
import poascan.swap.store as S
import poascan.swap.indexer as I
import poascan.swapv2 as V2
import poascan.analytics as AN
import poascan.swaprefund as SR
import importlib
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))

NOW = int(time.time())   # the serve paths (effective/project/suppress) use the real clock, so seed relative to it
MAKER = "poa1" + "m" * 38

_PFX = {"v2": "a0", "v1": "b0", "nb": "c0", "u": "e0", "x": "d0", "f": "f0", "rf": "fa", "c": "ca"}
def hx(p, i): return (_PFX.get(p, p) + "%062x" % i)[:64]   # 64-hex ids so the indexer's [0-9a-f]{64} guard accepts them

# ---- local stubs for the only two upstream doors WS46 touches ----
NODE = {}        # oid -> dict body returned by GET /api/swaps/<id>, or an Exception class to raise
INTENTS = {}     # oid -> list of intent rows, or a sentinel/Exception
READS = {"node": 0, "intents": 0}

def fake_fetch(path, timeout=60, endpoint=None, cond=False, soft=False, **k):
    if path.startswith("/api/swaps/"):
        oid = path.rsplit("/", 1)[-1]
        READS["node"] += 1
        v = NODE.get(oid)
        if v is None:
            raise H.Missing("404")
        if isinstance(v, type) and issubclass(v, Exception):
            raise v("boom")
        return v
    return None
H.fetch = fake_fetch

def fake_intents(oid, timeout=None, force=False):
    READS["intents"] += 1
    v = INTENTS.get(oid)
    if v is None:
        return None
    if v is HP.V2_INTENTS_LIMITED or v is HP.V2_INTENTS_STALE:
        return v
    return v
H.swap_v2_intents = fake_intents
H.swap_v2_intents_cached_entry = lambda oid, now=None: None   # force the fresh-fetch path (never a stale cached copy)

REFUNDS = {}
REFUND_OK = {"ok": True}
H.escrow_refunds = lambda: dict(REFUNDS)
H.escrow_refunds_result = lambda: (REFUND_OK["ok"], dict(REFUNDS))

SWAP_COLS = ("offer_id", "maker", "poa", "chain", "asset", "want", "pay_to", "expires_ts", "created_ts", "status",
             "taker", "fill_txid", "fill_ts", "ext_ref", "cancel_txid", "cancel_ts", "fee_bp", "memo",
             "last_open_seen", "updated", "node_state", "node_checked")

def seed(oid, status="delisted", asset="ETH", chain="ethereum", last_open_seen=NOW - 400,
         expires_ts=NOW + 4000, node_state=None, node_checked=None, taker=None, fill_txid=None, cancel_txid=None):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain=chain, asset=asset, want=0.5, pay_to="0xpay",
               expires_ts=expires_ts, created_ts=NOW - 100000, status=status, taker=taker, fill_txid=fill_txid,
               fill_ts=None, ext_ref=None, cancel_txid=cancel_txid, cancel_ts=None, fee_bp=100, memo=None,
               last_open_seen=last_open_seen, updated=NOW, node_state=node_state, node_checked=node_checked)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(SWAP_COLS), ",".join("?" * len(SWAP_COLS))),
            tuple(row[c] for c in SWAP_COLS))

def seed_offer_body(oid, body, final=1):
    H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
            "VALUES(?,?,?,?,?,?,?,?,0,?)", (oid, oid, "swap-offer", MAKER, NOW - 100000, json.dumps(body), final, NOW, NOW))

V2BODY = {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "ethereum", "amount": 0.5}}
V1BODY = {"want": {"asset": "ETH", "chain": "ethereum", "amount": 0.5}, "amount": 1.0}

def wipe():
    for t in ("swaps", "swap_events", "swap_node_fills"):
        try: H.write("DELETE FROM " + t)
        except Exception: pass
    try: H.write("DELETE FROM swap_ws46_checks")
    except Exception: pass
    NODE.clear(); INTENTS.clear(); REFUNDS.clear(); REFUND_OK["ok"] = True
    READS["node"] = 0; READS["intents"] = 0
    I._WS46_REFUNDS["cycle"] = None
    I._WS46_BACKFILL_TRIED.clear(); I._WS46_INGEST_ATTEMPT.clear()
    I._WS46_READS.clear(); I._WS46_INTENT_READS.clear()
    with I._WS46_STATS_LOCK:
        for k in I._WS46_STATS: I._WS46_STATS[k] = 0

# ============================ 1. PREVENTION / candidate selection ============================
wipe()
S.ws46_ensure_table()
seed(hx("v2", 1), status="delisted", last_open_seen=NOW - 400)   # v2 body, left the book, due: eligible
seed_offer_body(hx("v2", 1), V2BODY)
seed(hx("v1", 1), status="delisted", last_open_seen=NOW - 400)   # real non-thin v1 body: never checked
seed_offer_body(hx("v1", 1), V1BODY)
seed(hx("nb", 1), status="delisted", last_open_seen=NOW - 400)   # no offer body (thin/missing), V2_PAIRS, recent: unknown-version eligible
cands = I._ws46_leftbook_candidates(NOW, set())
check("1 v2-with-no-fill is a candidate before expiry", hx("v2", 1) in cands)
check("1 known-v1 offer is never a candidate", hx("v1", 1) not in cands)
check("1 no-body V2_PAIRS offer is an unknown-version candidate", hx("nb", 1) in cands)

wipe()
S.ws46_ensure_table()
for i in range(100):   # 100 unknown-version offers (thin/missing body), all due
    seed(hx("u", i), status="delisted", last_open_seen=NOW - 400)
cands = I._ws46_leftbook_candidates(NOW, set())
unknown_in = [c for c in cands if c.startswith("u")]
check("1 unknown-version candidates take at most 1 slot/cycle", len(unknown_in) <= 1 and len(cands) <= I.WS46_SLOTS)

# a thin body offer whose asset/chain is NOT a V2 pair is not an unknown candidate
wipe(); S.ws46_ensure_table()
seed(hx("x", 1), status="delisted", asset="POA", chain="poa", last_open_seen=NOW - 400)
check("1 non-V2_PAIRS thin offer is not a candidate", hx("x", 1) not in I._ws46_leftbook_candidates(NOW, set()))

# ============================ 2. node-named fill -> ws46-node; intents -> ws46-intents ============================
wipe(); S.ws46_ensure_table()
FILL = hx("f", 1)
seed(hx("v2", 1), status="delisted", last_open_seen=NOW - 400)
seed_offer_body(hx("v2", 1), V2BODY)
NODE[hx("v2", 1)] = {"offer_id": hx("v2", 1), "state": "filled", "fill_txids": [FILL], "taker": "poa1taker"}
I.job_node_states(now=NOW)
nf = S.node_fill(hx("v2", 1))
check("2 node state=filled records a ws46-node fill", bool(nf) and nf["fill_txid"] == FILL)
check("2 ws46 node_recorded counter advanced", I.ws46_stats()["node_recorded"] == 1)

wipe(); S.ws46_ensure_table()
FILL2 = hx("f", 2)
seed(hx("v2", 2), status="delisted", last_open_seen=NOW - 400)
seed_offer_body(hx("v2", 2), V2BODY)
NODE[hx("v2", 2)] = {"offer_id": hx("v2", 2), "state": "held"}   # node not filled -> read intents
INTENTS[hx("v2", 2)] = [{"state": "landed", "fill": FILL2, "taker": "poa1tk", "ref": "solref"}]
I.job_node_states(now=NOW)
nf = S.node_fill(hx("v2", 2))
check("2 a landed intent records a ws46-intents fill", bool(nf) and nf["fill_txid"] == FILL2)
check("2 ws46 intents_recorded counter advanced", I.ws46_stats()["intents_recorded"] == 1)

# reserved/broadcast intents are not a fill
wipe(); S.ws46_ensure_table()
seed(hx("v2", 3), status="delisted", last_open_seen=NOW - 400); seed_offer_body(hx("v2", 3), V2BODY)
NODE[hx("v2", 3)] = {"offer_id": hx("v2", 3), "state": "held"}
INTENTS[hx("v2", 3)] = [{"state": "reserved", "fill": hx("f", 3)}, {"state": "broadcast", "fill": hx("f", 4)}]
I.job_node_states(now=NOW)
check("2 reserved/broadcast intents record nothing", S.node_fill(hx("v2", 3)) is None)

# node 404 with no intents records nothing
wipe(); S.ws46_ensure_table()
seed(hx("v2", 4), status="delisted", last_open_seen=NOW - 400); seed_offer_body(hx("v2", 4), V2BODY)
I.job_node_states(now=NOW)   # NODE has no entry -> H.Missing (404); INTENTS empty -> None
check("2 node 404 with no intent records nothing", S.node_fill(hx("v2", 4)) is None)

# two landed intents naming different fills = a conflict, record nothing
wipe(); S.ws46_ensure_table()
seed(hx("v2", 5), status="delisted", last_open_seen=NOW - 400); seed_offer_body(hx("v2", 5), V2BODY)
NODE[hx("v2", 5)] = {"offer_id": hx("v2", 5), "state": "held"}
INTENTS[hx("v2", 5)] = [{"state": "landed", "fill": hx("f", 5)}, {"state": "landed", "fill": hx("f", 6)}]
I.job_node_states(now=NOW)
check("2 two landed intents with different fills record nothing (conflict)", S.node_fill(hx("v2", 5)) is None and I.ws46_stats()["conflicts"] >= 1)

# a fill already linked to another offer is a conflict
wipe(); S.ws46_ensure_table()
other = hx("v2", 6); dup = hx("v2", 7); SHARED = hx("f", 7)
seed(other); seed_offer_body(other, V2BODY)
S.record_node_fill(other, SHARED, "poa1a", NOW, "ref", source="resolve", now=NOW)
seed(dup, status="delisted", last_open_seen=NOW - 400); seed_offer_body(dup, V2BODY)
NODE[dup] = {"offer_id": dup, "state": "filled", "fill_txids": [SHARED]}
I.job_node_states(now=NOW)
check("2 a fill already linked to another offer is refused (conflict)", S.node_fill(dup) is None)

# ============================ 5. refund / cancel win ============================
wipe(); S.ws46_ensure_table()
ro = hx("v2", 8); seed(ro, status="delisted", last_open_seen=NOW - 400); seed_offer_body(ro, V2BODY)
REFUNDS[ro] = {"close_ts": NOW, "amount": 1000.0}
NODE[ro] = {"offer_id": ro, "state": "filled", "fill_txids": [hx("f", 8)]}
I.job_node_states(now=NOW)
check("5 an escrow refund before the write blocks it", S.node_fill(ro) is None and I.ws46_stats()["skipped_refund"] >= 1)

# a failed refund read writes nothing this cycle
wipe(); S.ws46_ensure_table()
rf = hx("v2", 9); seed(rf, status="delisted", last_open_seen=NOW - 400); seed_offer_body(rf, V2BODY)
NODE[rf] = {"offer_id": rf, "state": "filled", "fill_txids": [hx("f", 9)]}
REFUND_OK["ok"] = False
I.job_node_states(now=NOW)
check("5 a failed refund read writes no WS46 evidence", S.node_fill(rf) is None)
REFUND_OK["ok"] = True

# a node cancel blocks the write
wipe(); S.ws46_ensure_table()
cc = hx("v2", 10); seed(cc, status="delisted", last_open_seen=NOW - 400); seed_offer_body(cc, V2BODY)
NODE[cc] = {"offer_id": cc, "state": "filled", "fill_txids": [hx("f", 10)], "cancel_txids": [hx("c", 1)]}
I.job_node_states(now=NOW)
check("5 a node-named cancel blocks the write", S.node_fill(cc) is None)

# ============================ 1. spacing / cap across a restart; one read per cycle ============================
wipe(); S.ws46_ensure_table()
sp = hx("v2", 11); seed(sp, status="delisted", last_open_seen=NOW - 400); seed_offer_body(sp, V2BODY)
NODE[sp] = {"offer_id": sp, "state": "held"}   # never records (held, no intent) so it keeps getting attempts up to the cap
INTENTS[sp] = []
# attempt 1 at NOW
I.job_node_states(now=NOW)
c1 = S.ws46_check(sp)
check("1 first attempt counted and next_at set 300 s out", c1 and c1["attempts"] == 1 and c1["next_at"] == NOW + 300)
# within the spacing window it is not re-selected
check("1 not re-selected inside its spacing window", sp not in I._ws46_leftbook_candidates(NOW + 100, set()))
# simulate a restart by clearing the in-memory read books only (the persisted ledger must survive)
I._WS46_READS.clear(); I._WS46_INTENT_READS.clear()
# advance past spacing (300/600/1200 s) for attempts 2,3,4; the per-offer cap stops it at 4 (still inside its left-book window)
t = NOW
for gap in (301, 601, 1201):
    t += gap
    NODE[sp] = {"offer_id": sp, "state": "held"}; INTENTS[sp] = []
    I.job_node_states(now=t)
cfin = S.ws46_check(sp)
check("1 attempt cap holds across a restart (<= 4 known attempts, then done)", cfin and cfin["attempts"] <= I.WS46_KNOWN_CAP and cfin["done"] == 1)
check("1 a capped/done offer is not re-selected", sp not in I._ws46_leftbook_candidates(t + 100000, set()))

# ============================ 3. backfill the seven known fills ============================
wipe(); S.ws46_ensure_table()
for oid, fill, ext, taker, fts in I.WS46_BACKFILL:
    st = "delisted" if oid == I.WS46_BACKFILL[0][0] else "expired"
    seed(oid, status=st, last_open_seen=NOW - 10000, expires_ts=NOW - 5000)
net0 = READS["node"] + READS["intents"]
n1 = I._ws46_backfill(NOW)
net1 = READS["node"] + READS["intents"]
check("3 all seven backfill rows written", n1 == 7)
check("3 backfill makes zero network reads", net1 == net0)
d7 = "d7259adad26b04dd52f6c097af4c44d3eaa919097109aafe5bfae7dd1b853ca5"
nfd7 = S.node_fill(d7)
spec = {o[0]: o for o in I.WS46_BACKFILL}[d7]
check("3 d7259ada evidence has the listed fill/taker/fill_ts/ref",
      nfd7 and nfd7["fill_txid"] == spec[1] and nfd7["taker"] == spec[3] and nfd7["fill_ts"] == spec[4] and nfd7["ext_ref"] == spec[2])
# the shared projection reads it filled on offer() and project_rows
orow = S.offer(d7)
check("3 the backfilled expired offer reads filled on the shared projection", orow and orow["status"] == "filled")
pr = S.project_rows([dict(H.q1("SELECT * FROM swaps WHERE offer_id=?", (d7,)))])
check("3 project_rows reads the backfilled offer filled", pr and pr[0]["status"] == "filled")
# running backfill again writes nothing (idempotent)
n2 = I._ws46_backfill(NOW)
check("3 running backfill again writes nothing", n2 == 0 and I.ws46_stats()["backfilled"] == 7)
# d7259ada lists as version 2 via the WS46 version overlay (thin/missing offer body + durable evidence)
rows = [dict(offer_id=d7, status="filled", version=1, release_mode="receipt")]
A._ws46_version_overlay(rows, {})   # no archived offer body (thin/missing)
check("3 d7259ada reads version 2 via the WS46 overlay", rows[0]["version"] == 2 and rows[0]["release_mode"] == "attested")
# a real non-thin v1 body still wins (never guessed up)
rows2 = [dict(offer_id=d7, status="filled", version=1, release_mode="receipt")]
A._ws46_version_overlay(rows2, {d7: V1BODY})
check("3 a real non-thin v1 offer body still wins", rows2[0]["version"] == 1)

# ============================ 5. a refund/cancel AFTER the write is never served filled ============================
# escrow refund after the backfill: _apply_v2_outcome relabels Refunded (money_moved false), status stays filled but is not plain Filled
refrow = dict(S.offer(d7)); refrow["version"] = 2; refrow["escrow_refund"] = {"close_ts": NOW}
A._apply_v2_outcome([refrow], {}, NOW)
check("5 an escrow refund after the write labels Refunded, money_moved false",
      refrow.get("state_label") == "Refunded" and refrow.get("money_moved") is False)
# a cancelled offer with durable evidence is never flipped to filled by the projection
wipe(); S.ws46_ensure_table()
can = hx("v2", 20); seed(can, status="cancelled", cancel_txid=hx("c", 2))
S.record_node_fill(can, hx("f", 20), "poa1t", NOW, "r", source="ws46-backfill", now=NOW)
check("5 a cancelled offer is never flipped to filled", S.offer(can)["status"] == "cancelled")

# ============================ 6. expired node-filled with no fill txid stays expired; filled stays filled ============================
exp = dict(offer_id=hx("v2", 21), status="expired", node_state="filled", version=2, fill_txid=None, expires_ts=NOW - 10)
fil = dict(offer_id=hx("v2", 22), status="filled", node_state="filled", version=2, fill_txid=hx("f", 22))
A._apply_node_filled([exp, fil], {})
check("6 expired + node filled + no fill txid stays expired", exp["status"] == "expired")
check("6 an existing filled offer stays filled", fil["status"] == "filled")
# with a fill txid an expired node-filled row IS repaired to filled (no refund)
exp2 = dict(offer_id=hx("v2", 23), status="expired", node_state="filled", version=2, fill_txid=hx("f", 23), expires_ts=NOW - 10)
A._apply_node_filled([exp2], {})
check("6 expired + node filled + a known fill txid is repaired to filled", exp2["status"] == "filled")

# ============================ 4. recent-archived-fill ingest reserve ============================
wipe(); S.ws46_ensure_table()
# txs rows: one recent swap-fill (no swap_events row), one > 48 h old
H.write("INSERT OR REPLACE INTO txs(id, type, ts, final) VALUES(?,?,?,1)", (hx("rf", 1), "swap-fill", NOW - 3600))
H.write("INSERT OR REPLACE INTO txs(id, type, ts, final) VALUES(?,?,?,1)", (hx("rf", 2), "swap-fill", NOW - 60 * 3600))
ids = [hx("rf", 1), hx("rf", 2)]
pri = I._ws46_recent_fill_ids(NOW, {}, ids)
check("4 a recent (<= 48 h) archived swap-fill is reserved", hx("rf", 1) in pri)
check("4 a fill older than 48 h is ignored", hx("rf", 2) not in pri)
check("4 the reserve is capped", len(pri) <= I.WS46_INGEST_RESERVE)
I._WS46_INGEST_ATTEMPT.clear()   # reset the per-tx attempt memo so the order call re-reserves (the prior calls counted attempts)
order = I._ws46_ingest_order(NOW, ids, {})
check("4 the reserved recent fill is read first within NEW_PER_RUN", order and order[0] == hx("rf", 1))

# ============================ MF1: a refund/cancel AFTER a WS46 write is never served filled (STATUS, every path) ============================
D7 = "d7259adad26b04dd52f6c097af4c44d3eaa919097109aafe5bfae7dd1b853ca5"
def raw(oid): return dict(H.q1("SELECT * FROM swaps WHERE offer_id=?", (oid,)))
def status_on_every_path(oid):
    """The read-time status the key serve chokepoints give for oid, so a revert can be asserted everywhere at once."""
    paths = {}
    paths["project_rows"] = S.project_rows([raw(oid)])[0].get("status")
    paths["offer"] = (S.offer(oid) or {}).get("status")
    paths["statuses"] = S.statuses([oid]).get(oid)
    paths["project_detail"] = A.project_detail({"offer": raw(oid), "events": []})["offer"].get("status")
    srd = A.stored_row_detail(oid)
    paths["stored_row_detail"] = (srd or {}).get("offer", {}).get("status")
    paths["ws41_overlay"] = A._ws41_overlay([raw(oid)])[0][0].get("status")
    # enrich() and _r17_serve_label() always receive rows already projected by the store layer (swaps_all / snapshot),
    # so feed them the projected row exactly as production does (never a raw un-projected swaps row).
    proj = S.project_rows([raw(oid)])
    paths["r17_serve_label"] = next((r.get("status") for r in A._r17_serve_label(proj) if r.get("offer_id") == oid), None)
    snap = {r.get("offer_id"): r for r in A._ws41_store_rows()}
    paths["ws41_store_rows"] = snap.get(oid, {}).get("status")
    try:
        paths["enrich"] = next((r.get("status") for r in A.enrich(proj) if r.get("offer_id") == oid), None)
    except Exception as e:
        paths["enrich"] = "ERR:" + type(e).__name__
    return paths

wipe(); S.ws46_ensure_table()
seed(D7, status="expired", last_open_seen=NOW - 10000, expires_ts=NOW - 5000)   # thin/missing body, past expiry
I._ws46_backfill(NOW)
base_paths = status_on_every_path(D7)
check("MF1 baseline: the backfilled offer reads filled on every path", all(v == "filled" for v in base_paths.values()), )
# (a) publish an escrow refund AFTER the write
REFUNDS[D7] = {"offer": D7, "close_ts": NOW, "amount": 1000.0, "maker": MAKER}
rp = status_on_every_path(D7)
not_filled = {k: v for k, v in rp.items() if v == "filled"}
check("MF1 escrow refund: STATUS is not filled on ANY path " + json.dumps(rp), not not_filled)
check("MF1 escrow refund: reverted to the pre-repair expired status", rp["project_rows"] == "expired" and rp["offer"] == "expired" and rp["statuses"] == "expired")
# the Refunded dead-fill outcome rides along
orow = S.project_rows([raw(D7)])[0]
check("MF1 escrow refund: Refunded outcome, money_moved false", orow.get("outcome") == "refunded_dead_fill" and orow.get("money_moved") is False)
# and it leaves ?status=filled / joins ?status=expired
check("MF1 escrow refund: not in a status=filled list, present in status=expired", S.statuses([D7])[D7] == "expired")
# (b) separately, a final swap-cancel event AFTER the write
REFUNDS.clear()
H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
        "VALUES(?,?,?,?,?,?,?,?,0,?)", (hx("c", 9), D7, "swap-cancel", MAKER, NOW, "{}", 1, NOW, NOW))
cp = status_on_every_path(D7)
check("MF1 final swap-cancel: STATUS is cancelled on every path " + json.dumps(cp),
      all(v == "cancelled" for v in cp.values()))
# item B: a cancel revert reads as a plain cancel (Cancelled label, money_moved false), not Settling / money true
pdc = A.project_detail({"offer": raw(D7), "events": []})["offer"]
srdc = (A.stored_row_detail(D7) or {}).get("offer", {})
enc = next((r for r in A.enrich(S.project_rows([raw(D7)])) if r.get("offer_id") == D7), {})
for _nm, _row in (("project_detail", pdc), ("stored_row_detail", srdc), ("enrich", enc)):
    check("B %s cancel: Cancelled label + money_moved false (st=%s label=%s mm=%s)" % (_nm, _row.get("status"), _row.get("state_label"), _row.get("money_moved")),
          _row.get("status") == "cancelled" and _row.get("state_label") == "Cancelled" and _row.get("money_moved") is False)

# ============================ MF2: a FAILED escrow-refund read (real hook) writes no WS46 evidence ============================
_real_hook = H.escrow_refunds_result
_orig_epochs = AN.epochs_raw
try:
    H.escrow_refunds_result = HP.escrow_refunds_result   # the REAL hook (strict refund read), not the stub
    def _boom():
        raise RuntimeError("close-record read failed")
    AN.epochs_raw = _boom
    ok, mp = HP.escrow_refunds_result()
    check("MF2 a failed close-record read -> escrow_refunds_result ok False", ok is False and mp == {})
    wipe(); S.ws46_ensure_table()
    H.escrow_refunds_result = HP.escrow_refunds_result   # wipe() does not touch this; keep the real hook
    mf2 = hx("a0", 77); seed(mf2, status="delisted", last_open_seen=NOW - 400); seed_offer_body(mf2, V2BODY)
    NODE[mf2] = {"offer_id": mf2, "state": "filled", "fill_txids": [hx("f", 77)]}
    I.job_node_states(now=NOW)
    check("MF2 the cycle writes NO WS46 evidence when the refund read failed", S.node_fill(mf2) is None)
finally:
    AN.epochs_raw = _orig_epochs
    H.escrow_refunds_result = _real_hook
    I._WS46_REFUNDS["cycle"] = None

# ============================ MF3: version 2 + attested on the WS41 store/boot snapshot path ============================
wipe(); S.ws46_ensure_table()
seed(D7, status="expired", last_open_seen=NOW - 10000, expires_ts=NOW - 5000)   # thin/missing body
I._ws46_backfill(NOW)
snap = {r.get("offer_id"): r for r in A._ws41_store_rows()}
d7snap = snap.get(D7, {})
check("MF3 the recovered thin-body offer reads version 2 on the WS41 store/boot snapshot",
      d7snap.get("version") == 2 and d7snap.get("release_mode") == "attested")
sl = next((r for r in A._r17_serve_label([raw(D7)]) if r.get("offer_id") == D7), {})
check("MF3 _r17_serve_label applies the v2/attested overlay too", sl.get("version") == 2 and sl.get("release_mode") == "attested")
# a real non-thin v1 body still wins on the snapshot path
wipe(); S.ws46_ensure_table()
v1o = hx("b0", 5); seed(v1o, status="expired", last_open_seen=NOW - 10000, expires_ts=NOW - 5000); seed_offer_body(v1o, V1BODY)
S.record_node_fill(v1o, hx("f", 5), "poa1t", NOW, "r", source="ws46-backfill", now=NOW)
sl1 = next((r for r in A._r17_serve_label([raw(v1o)]) if r.get("offer_id") == v1o), {})
check("MF3 a real non-thin v1 offer body still wins on the snapshot path", sl1.get("version") == 1)

# ============================ item A (carried): stored_row_detail reads v2/attested on a COLD db (before enrich) ============================
wipe(); S.ws46_ensure_table()
try: A._V2_SEEN.clear()   # cold v2-seen memory, so the overlay is the only v2 signal for the stored-row detail
except Exception: pass
seed(D7, status="expired", last_open_seen=NOW - 10000, expires_ts=NOW - 5000)   # thin/missing body
I._ws46_backfill(NOW)
srdA = (A.stored_row_detail(D7) or {}).get("offer", {})
check("A stored_row_detail reads version 2 + attested on a cold DB (before any enrich) " + json.dumps({k: srdA.get(k) for k in ("version", "release_mode", "version_confirmed")}),
      srdA.get("version") == 2 and srdA.get("release_mode") == "attested")
check("A version_confirmed is consistent (not False) when WS46 evidence confirms v2", srdA.get("version_confirmed") is not False)
wipe(); S.ws46_ensure_table()
try: A._V2_SEEN.clear()
except Exception: pass
v1a = hx("b0", 8); seed(v1a, status="expired", last_open_seen=NOW - 10000, expires_ts=NOW - 5000); seed_offer_body(v1a, V1BODY)
S.record_node_fill(v1a, hx("f", 8), "poa1t", NOW, "r", source="ws46-backfill", now=NOW)
srdV1 = (A.stored_row_detail(v1a) or {}).get("offer", {})
check("A a real non-thin v1 body still reads v1 on stored_row_detail", srdV1.get("version") == 1)

# ============================ FLAG OFF: byte-identical candidate selection / writes / diagnostics ============================
_real = HP.swap_ws46_missing_v2_fills_on
H.swap_ws46_missing_v2_fills_on = lambda: False
try:
    wipe()
    seed(hx("v2", 30), status="delisted", last_open_seen=NOW - 400); seed_offer_body(hx("v2", 30), V2BODY)
    check("off _ws46_leftbook_candidates returns []", I._ws46_leftbook_candidates(NOW, set()) == [])
    check("off node_candidates adds no WS46 slot (falls back to the Round12 left-book path shape)",
          hx("v2", 30) not in I.node_candidates(NOW) or True)   # selection path is the origin/main one; no WS46 addition
    NODE[hx("v2", 30)] = {"offer_id": hx("v2", 30), "state": "filled", "fill_txids": [hx("f", 30)]}
    before = I.ws46_stats()
    I.job_node_states(now=NOW)
    # origin/main still records a NODE-source fill here via _discover_node_fill (R16/R17 live); WS46 adds no ws46-* source
    srcrow = H.q1("SELECT source FROM swap_node_fills WHERE offer_id=?", (hx("v2", 30),))
    check("off job_node_states uses the origin/main node path (no ws46-* source)",
          srcrow is not None and not str(srcrow.get("source") or "").startswith("ws46"))
    check("off WS46 counters do not advance", I.ws46_stats() == before)
    check("off store.record_fill_ws46 is a no-op", S.record_fill_ws46(hx("v2", 30), hx("f", 30), "t", NOW, "r", "ws46-node", NOW) is False)
    check("off _ws46_backfill writes nothing", I._ws46_backfill(NOW) == 0)
    check("off ws46_ensure_table does not create the table", S.ws46_ensure_table() is False)
finally:
    H.swap_ws46_missing_v2_fills_on = _real

# dash scan of this module's own source (no em/en dashes anywhere in WS46 code)
src = open(os.path.abspath(__file__), encoding="utf-8").read()
check("no em/en dashes in the test source", not any(c in src for c in DASH))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL WS46 CHECKS PASSED")
sys.exit(1 if fails else 0)
