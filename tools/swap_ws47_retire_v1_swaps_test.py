"""WS47 "retire and archive v1 swaps, serve v2 only", behind POASCAN_WS47_RETIRE_V1_SWAPS (on only for exact "1") and
effective only with POASCAN_SWAP_V2. Server side only. Drives the ACTUAL store, api, market, pnl and indexer paths, all
local and off-network except the two bounded resolver doors (H.swap_explorer_tx / H.swap_node_offer), which are stubbed
with counters so no minepoa read ever happens, proving:

  1. DURABLE VERSION + stickiness: a clear v2 body, a thin body + v2 fill, WS46 node-fill evidence on a thin body, and the
     v2-seen memory each confirm v2; a present non-thin no-v2-marker v1 body confirms v1; a thin/missing body, a
     version_confirmed:false and a v==2-on-a-non-native-pair / attested-without-v2 body all stay UNKNOWN (never v1).
     Confirmed v2 is never downgraded; a confirmed v1 upgrades to v2 and leaves the archive; no creation date archives.
  2. BULK LOCAL BACKFILL (one pass, > 3 rows, zero upstream, resumable) + the BOUNDED resolver (<= 3 upstream/cycle,
     prefers open unknown, leaves a still-thin offer unknown, a locally-settleable row consumes no budget, a final unknown
     gets <= 3 attempts with backoff then no further reads even after a restart, a Busy stops the cycle).
  3. ARCHIVE EXCLUSION: a confirmed v1 is omitted from the default list / ?version=2 / quote open / stats / price / price
     history / PnL; unknown and confirmed v2 remain; ?version=1 returns the archived confirmed v1 only; a store-copy row
     served v1 with a durable v2 stays in the default list and ?version=2 (incl. after a restart) with NO upstream read.
  4. DIRECT DETAIL of an archived confirmed v1 stays 200 with archived:true; unknown and v2 details gain no archived field.
  5. STATS/PRICE/PNL exclude ONLY confirmed v1 fills BESIDE the existing v2 refund exclusion; unknown fills stay in.
  1(cache). A new classification and a v1 -> v2 upgrade bump the durable generation (folded into the cache version + ETag).
  FLAG OFF: every WS47 transform is a no-op and makes no extra read (byte-identical to origin/main).

No network, temp database. Run: python3 -I tools/swap_ws47_retire_v1_swaps_test.py"""
import json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
time.sleep = lambda *a, **k: None

os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws47.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND10_FIXES="1", POASCAN_SWAP_V2_ROUND11_FIXES="1",
                  POASCAN_SWAP_V2_ROUND12_FIXES="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
                  POASCAN_WS36_R16_ITEM2_FILLS="1", POASCAN_WS37_R17_FIXES="1", POASCAN_WS38_R18_FIXES="1",
                  POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1")

from poascan import db
db.init()
import poascan.swap.host as H
import poascan.swap.store as S
import poascan.swap.indexer as I
import poascan.swap.market as M
import poascan.swap.pnl as PNL
import poascan.swapv2 as V2
import importlib
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38

def hid(p, i): return (p + "%062x" % i)[:64]

# ---- stubbed upstream resolver doors, with counters ----
EXPLORER = {}   # oid -> dict tx body, or an Exception class to raise (shed)
NODEB = {}      # oid -> dict node body, or an Exception class to raise
READS = {"explorer": 0, "node": 0}
def fake_explorer(oid):
    READS["explorer"] += 1
    v = EXPLORER.get(oid)
    if isinstance(v, type) and issubclass(v, Exception): raise v("shed")
    return v
def fake_node(oid):
    READS["node"] += 1
    v = NODEB.get(oid)
    if isinstance(v, type) and issubclass(v, Exception): raise v("shed")
    return v
H.swap_explorer_tx = fake_explorer
H.swap_node_offer = fake_node

def put_offer(oid, status="open", body=None, fill_body=None, poa=None, want=None, asset="SOL", chain="solana",
              fill_ts=None, created_ts=None, fill_usd=None, maker=MAKER, taker=None):
    H.write("INSERT OR REPLACE INTO swaps(offer_id, maker, poa, chain, asset, want, status, taker, fill_ts, created_ts, "
            "fill_usd, last_open_seen, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, maker, poa, chain, asset, want, status, taker, fill_ts, created_ts or NOW, fill_usd, NOW, NOW))
    if body is not None:
        tx = hid("f", abs(hash(("off", oid))) % (10 ** 18))
        H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
                "VALUES(?,?,?,?,?,?,1,1,0,?)", (tx, oid, "swap-offer", maker, NOW, json.dumps(body), NOW))
    if fill_body is not None:
        tx = hid("c", abs(hash(("fil", oid))) % (10 ** 18))
        H.write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
                "VALUES(?,?,?,?,?,?,1,1,0,?)", (tx, oid, "swap-fill", taker or TAKER, fill_ts or NOW, json.dumps(fill_body), fill_ts or NOW))

V2BODY = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": 1.0}, "amount": 1000}
V1BODY = {"want": {"asset": "SOL", "chain": "solana"}, "amount": 1000}            # non-thin, no "v": reads v1
THIN = {"epoch": None}                                                            # thin placeholder: unknown
NONNATIVE_V2 = {"v": 2, "release": "attested", "want": {"asset": "BTC", "chain": "bitcoin"}, "amount": 1000}  # v2 marker, non-native pair
ATTEST_NO_V = {"release": "attested", "want": {"asset": "SOL", "chain": "solana"}, "amount": 1000}            # attested, no v==2
V2FILL = {"v": 2, "proof": {"chain": "solana", "ref": "abc"}}

# ---------- item 1: the pure classifier ----------
check("classify clear v2 body -> v2", V2.ws47_classify(V2BODY)[0] == 2)
check("classify non-thin v1 body -> v1", V2.ws47_classify(V1BODY) == (1, "offer_body"))
check("classify thin/missing body -> unknown", V2.ws47_classify(THIN)[0] is None and V2.ws47_classify(None)[0] is None)
check("classify thin body + v2 fill -> v2", V2.ws47_classify(THIN, V2FILL)[0] == 2)
check("classify thin body + node-fill evidence -> v2", V2.ws47_classify(THIN, None, has_node_fill=True)[0] == 2)
check("classify thin body + v2_seen -> v2", V2.ws47_classify(THIN, None, v2_seen=True)[0] == 2)
check("classify v2-marker on non-native pair -> never v1", V2.ws47_classify(NONNATIVE_V2) == (None, None))
check("classify attested-without-v2 -> never v1", V2.ws47_classify(ATTEST_NO_V) == (None, None))

# ---------- item 1: durable table stickiness ----------
S.ws47_ensure_table()
o_v2, o_v1, o_unk = hid("a", 1), hid("b", 1), hid("e", 1)
check("record v2 then v1 ignored (v2 sticky)", S.ws47_record(o_v2, 2, "t") and not S.ws47_record(o_v2, 1, "t") and S.ws47_version(o_v2) == 2)
check("record v1 then v1 no-op", S.ws47_record(o_v1, 1, "t") and not S.ws47_record(o_v1, 1, "t") and S.ws47_version(o_v1) == 1)
_gen0 = S.ws47_gen()
check("record v1 -> v2 upgrade bumps gen + leaves archive", S.ws47_record(o_v1, 2, "t") and S.ws47_version(o_v1) == 2 and S.ws47_gen() > _gen0)
check("archived_ids = confirmed v1 only", S.ws47_archived_ids([o_v2, o_v1]) == frozenset())
S.ws47_record(o_v1, 1, "reset-for-later-tests") if False else None   # keep o_v1 as v2 (upgraded)

# ---------- item 2: bulk local backfill ----------
S.ws47_set_backfill_cursor("", False)
for oid in (o_v2, o_v1, o_unk):
    H.write("DELETE FROM swap_offer_versions WHERE offer_id=?", (oid,))
put_offer(hid("a", 10), "open", V2BODY)
put_offer(hid("a", 11), "open", V2BODY)
put_offer(hid("b", 10), "open", V1BODY)       # confirmed v1 -> archived
put_offer(hid("b", 11), "filled", V1BODY, poa=1000, want=5.0, fill_ts=NOW - 100, fill_usd=100.0)   # confirmed v1 FILLED
put_offer(hid("a", 12), "open", THIN, fill_body=V2FILL)   # thin + v2 fill -> v2
put_offer(hid("e", 10), "open", THIN)         # thin, no evidence -> unknown
put_offer(hid("d", 10), "open", NONNATIVE_V2) # v2 marker non-native -> unknown
READS["explorer"] = READS["node"] = 0
n = I._ws47_backfill(NOW)
dv = S.ws47_versions([hid("a", 10), hid("a", 11), hid("b", 10), hid("b", 11), hid("a", 12), hid("e", 10), hid("d", 10)])
check("backfill classified > 3 rows in one pass", n >= 7)
check("backfill made NO upstream read", READS["explorer"] == 0 and READS["node"] == 0)
check("backfill v2 body -> v2", dv.get(hid("a", 10)) == 2 and dv.get(hid("a", 11)) == 2)
check("backfill v1 body -> v1 (open + filled)", dv.get(hid("b", 10)) == 1 and dv.get(hid("b", 11)) == 1)
check("backfill thin + v2 fill -> v2", dv.get(hid("a", 12)) == 2)
check("backfill thin no-evidence -> unknown", hid("e", 10) not in dv)
check("backfill v2-marker non-native -> unknown (never v1)", hid("d", 10) not in dv)

# resumable: a partial pass (low cap) advances the cursor, a second pass finishes
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions")
S.ws47_set_backfill_cursor("", False)
for i in range(20, 26): put_offer(hid("a", i), "open", V2BODY)
_capmax, _capbat = I.WS47_BACKFILL_MAX, I.WS47_BACKFILL_BATCH
I.WS47_BACKFILL_BATCH, I.WS47_BACKFILL_MAX = 2, 2
I._ws47_backfill(NOW)
mid = len(S.ws47_versions([hid("a", i) for i in range(20, 26)]))
I.WS47_BACKFILL_MAX = 1000; I._ws47_backfill(NOW); I._ws47_backfill(NOW); I._ws47_backfill(NOW)
done = len(S.ws47_versions([hid("a", i) for i in range(20, 26)]))
I.WS47_BACKFILL_MAX, I.WS47_BACKFILL_BATCH = _capmax, _capbat
check("backfill resumes after interruption (partial then complete)", 0 < mid < 6 and done == 6)

# ---------- item 2: bounded resolver ----------
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
S.ws47_set_backfill_cursor("", True)
# one locally-settleable v2 (no read) + several thin unknown opens
put_offer(hid("a", 30), "open", V2BODY)
thin_ids = [hid("e", i) for i in range(30, 36)]
for oid in thin_ids:
    put_offer(oid, "open", THIN); EXPLORER[oid] = THIN; NODEB[oid] = THIN   # upstream also thin: never settles
READS["explorer"] = READS["node"] = 0
used = I._ws47_resolver(NOW)
check("resolver confirms the locally-settleable v2 with NO upstream read for it", S.ws47_version(hid("a", 30)) == 2)
check("resolver <= 3 upstream reads/cycle", used <= 3 and (READS["explorer"] + READS["node"]) == used and used == 3)
check("resolver leaves a still-thin offer unknown", all(S.ws47_version(o) is None for o in thin_ids))
check("resolver recorded probe attempts (backoff) for the thin offers it read", any(S.ws47_probe(o) for o in thin_ids))

# resolver settles v2 from one explorer read (counts 1, no node read)
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
o_res = hid("e", 40); put_offer(o_res, "open", THIN); EXPLORER[o_res] = {"body": V2BODY}; NODEB.pop(o_res, None)
READS["explorer"] = READS["node"] = 0
I._ws47_resolver(NOW)
check("resolver confirms v2 from explorer offer tx (1 read, node not needed)", S.ws47_version(o_res) == 2 and READS["explorer"] == 1 and READS["node"] == 0)

# a Busy on the explorer read stops the resolver for the cycle (no read counted, offer stays unknown)
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
o_busy = hid("e", 50); put_offer(o_busy, "open", THIN); EXPLORER[o_busy] = H.Busy
READS["explorer"] = READS["node"] = 0
used = I._ws47_resolver(NOW)
check("resolver Busy/429 stops the cycle", used == 0 and S.ws47_version(o_busy) is None)

# final unknown: <= 3 attempts with backoff, then no further reads even across a restart
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
o_fin = hid("e", 60); put_offer(o_fin, "expired", THIN); EXPLORER[o_fin] = THIN; NODEB[o_fin] = THIN
EXPLORER.pop(o_busy, None)
t = NOW; attempts_seen = []
for _ in range(5):
    I._ws47_resolver(t)
    attempts_seen.append((S.ws47_probe(o_fin) or {}).get("attempts", 0))
    t += 10 * 3600   # advance well past any backoff so the only limiter is the attempt cap
S._WS47_TABLE[0] = False; S._WS47_TABLE[0] = True   # simulate a restart (ledger is durable, re-ensure the table flag)
READS["explorer"] = READS["node"] = 0
I._ws47_resolver(t + 10 * 3600)
check("final unknown capped at 3 resolver attempts", max(attempts_seen) == 3)
check("final unknown: no further reads after the cap, even post-restart", READS["explorer"] == 0 and READS["node"] == 0 and S.ws47_version(o_fin) is None)

# ---------- item 3: archive exclusion + ?version semantics via the shared predicate ----------
rows = [{"offer_id": o_v2, "status": "open", "version": 2}, {"offer_id": o_v1, "status": "filled", "version": 1},
        {"offer_id": o_unk, "status": "open", "version": 1}]
H.write("DELETE FROM swap_offer_versions")
S.ws47_record(o_v2, 2, "t"); S.ws47_record(o_v1, 1, "t")   # o_unk stays unknown
default = [r["offer_id"] for r in A.ws47_filter([dict(r) for r in rows])]
only1 = [r["offer_id"] for r in A.ws47_filter([dict(r) for r in rows], "1")]
only2 = [r["offer_id"] for r in A.ws47_filter([dict(r) for r in rows], "2")]
check("default list drops archived confirmed v1, keeps v2 + unknown", set(default) == {o_v2, o_unk})
check("?version=1 returns archived confirmed v1 only (not unknown)", only1 == [o_v1])
check("?version=2 returns confirmed v2 + unknown (drops archived v1)", set(only2) == {o_v2, o_unk})

# store-copy served v1 but durable v2: stays visible on default + ?version=2, relabelled 2, and the eight 4:06 PM ids
store_v1 = [{"offer_id": h, "status": "open", "version": 1} for h in
            ("512da81c", "3a7076a8", "a034ade1", "327d47d2", "6e9dc8bf", "20e1aeba", "42d2f29c", "0ef1d8a9")]
for r in store_v1: S.ws47_record(r["offer_id"], 2, "durable")
kept = A.ws47_filter([dict(r) for r in store_v1])
check("store-copy v1 with durable v2 stays in default list, relabelled 2",
      len(kept) == 8 and all(r["version"] == 2 for r in kept))
check("store-copy v1 with durable v2 stays in ?version=2",
      len(A.ws47_filter([dict(r) for r in store_v1], "2")) == 8)
check("42d2f29c served v1 on a fresh list stays visible when durable v2",
      [r for r in A.ws47_filter([{"offer_id": "42d2f29c", "status": "open", "version": 1}])][0]["version"] == 2)

# ---------- item 4: direct detail ----------
det_v1 = A.ws47_mark_archived_detail({"offer": {"offer_id": o_v1, "version": 1, "v": 1}, "events": []})
det_v2 = A.ws47_mark_archived_detail({"offer": {"offer_id": o_v2, "version": 2, "v": 2}, "events": []})
det_unk = A.ws47_mark_archived_detail({"offer": {"offer_id": o_unk, "version": 1, "v": 1, "version_confirmed": False}, "events": []})
check("archived confirmed-v1 detail -> archived:true", det_v1["offer"].get("archived") is True)
check("confirmed v2 detail gains no archived field", "archived" not in det_v2["offer"] and det_v2["offer"]["version"] == 2)
check("unknown detail unchanged (no archived field)", "archived" not in det_unk["offer"])

# ---------- item 5: stats / price / pnl exclude ONLY confirmed v1 fills ----------
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
db.put_blob("fx", {"SOL": 100.0, "ETH": 2000.0, "src": "test"})
f_v1, f_v2, f_unk = hid("b", 70), hid("a", 70), hid("e", 70)
put_offer(f_v1, "filled", V1BODY, poa=1000, want=5.0, asset="SOL", fill_ts=NOW - 50, fill_usd=100.0, taker=TAKER)
put_offer(f_v2, "filled", V2BODY, poa=1000, want=5.0, asset="SOL", fill_ts=NOW - 40, fill_usd=100.0, taker=TAKER)
put_offer(f_unk, "filled", THIN, poa=1000, want=5.0, asset="SOL", fill_ts=NOW - 30, fill_usd=100.0, taker=TAKER)
S.ws47_record(f_v1, 1, "t"); S.ws47_record(f_v2, 2, "t")   # f_unk stays unknown
excl = M.ws47_archived_fill_ids(S.swaps_all())
check("ws47_archived_fill_ids = confirmed v1 fills only (unknown + v2 stay in)", excl == frozenset({f_v1}))
mkt = M.swap_market()
check("swap_market counts v2 + unknown fills, excludes confirmed v1", (mkt.get("trades_all_time") or mkt.get("fills") or 0) == 2
      if isinstance(mkt, dict) else False)
pr = M.price()
check("price() excludes the confirmed v1 fill from its window", isinstance(pr, dict) and pr.get("fills_7d") == 2)
pnl_ids = {r.get("offer_id") for r in PNL.rows_for(TAKER)}
check("pnl excludes the confirmed v1 fill, keeps v2 + unknown", f_v1 not in pnl_ids and f_v2 in pnl_ids and f_unk in pnl_ids)

# ---------- item 3: maker aggregation (store.addr_rows / addr_count, the local agent-page maker record) ----------
# f_v1 (confirmed v1), f_v2 (confirmed v2) and f_unk (unknown) all have maker=MAKER, taker=TAKER.
addr_ids = {r.get("offer_id") for r in S.addr_rows(MAKER, limit=50)}
check("maker aggregation (addr_rows) excludes archived confirmed v1, keeps v2 + unknown",
      f_v1 not in addr_ids and f_v2 in addr_ids and f_unk in addr_ids)
check("maker aggregation total (addr_count) filters BEFORE counting", S.addr_count(MAKER) == 2)
check("taker aggregation excludes archived confirmed v1 too",
      f_v1 not in {r.get("offer_id") for r in S.addr_rows(TAKER, limit=50)})

# ---------- item 1: v1 -> v2 upgrade unarchives + bumps generation ----------
g1 = S.ws47_gen()
S.ws47_record(f_v1, 2, "later-v2-evidence")
check("v1 -> v2 upgrade leaves the archive (no longer archived)", S.ws47_archived_ids([f_v1]) == frozenset())
check("v1 -> v2 upgrade bumps the durable generation", S.ws47_gen() > g1)

# ---------- FLAG OFF: every WS47 transform is a no-op, no extra read ----------
os.environ["POASCAN_WS47_RETIRE_V1_SWAPS"] = "0"
try:
    off_rows = [dict(r) for r in rows]
    check("flag off: ws47_filter is identity", A.ws47_filter(off_rows) is off_rows)
    check("flag off: ws47_versions empty", S.ws47_versions([o_v1, o_v2]) == {})
    check("flag off: archived_fill_ids empty", M.ws47_archived_fill_ids(S.swaps_all()) == frozenset())
    det = {"offer": {"offer_id": o_v1, "version": 1, "v": 1}, "events": []}
    check("flag off: detail marker is identity", A.ws47_mark_archived_detail(det) is det)
    check("flag off: maker aggregation includes the (no-longer-archived) v1 offer again",
          f_v1 in {r.get("offer_id") for r in S.addr_rows(MAKER, limit=50)} and S.addr_count(MAKER) == 3)
    READS["explorer"] = READS["node"] = 0
    check("flag off: backfill + resolver no-op, no read", I._ws47_backfill(NOW) == 0 and I._ws47_resolver(NOW) == 0
          and READS["explorer"] == 0 and READS["node"] == 0)
finally:
    os.environ["POASCAN_WS47_RETIRE_V1_SWAPS"] = "1"

# ================= MF1: durable versions read on the FIRST request after a restart (no indexer ensure) =================
# A fresh process: the durable table already exists on disk, but the in-process _WS47_TABLE flag is not set and NO indexer
# cycle (ws47_ensure_table from job_swaps) has run yet. The read path must still serve durable v2 and exclude durable v1.
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
mf1_v1, mf1_v2 = hid("b", 80), hid("a", 80)
put_offer(mf1_v1, "filled", V1BODY, poa=1000, want=5.0, asset="SOL", fill_ts=NOW - 20, fill_usd=100.0, maker=MAKER, taker=TAKER)
put_offer(mf1_v2, "filled", V2BODY, poa=1000, want=5.0, asset="SOL", fill_ts=NOW - 10, fill_usd=100.0, maker=MAKER, taker=TAKER)
S.ws47_record(mf1_v1, 1, "t"); S.ws47_record(mf1_v2, 2, "t")
mf1_rows = [{"offer_id": mf1_v1, "status": "filled", "version": 1}, {"offer_id": mf1_v2, "status": "filled", "version": 2}]
S._WS47_TABLE[0] = False   # simulate the restart: durable rows persist, but the in-process ensure flag is cleared, no indexer cycle
mf1_default = {r["offer_id"] for r in A.ws47_filter([dict(r) for r in mf1_rows])}
check("MF1: default filter excludes durable v1 + keeps durable v2 on the FIRST read (no indexer ensure)", mf1_default == {mf1_v2})
S._WS47_TABLE[0] = False   # clear again: each store reader must lazily ensure the table on its own first read
check("MF1: addr_rows returns the durable v2 fill only on the first read after a restart",
      {r.get("offer_id") for r in S.addr_rows(MAKER, limit=50)} == {mf1_v2})
S._WS47_TABLE[0] = False
check("MF1: addr_count returns 1 (v2 only) on the first read after a restart", S.addr_count(MAKER) == 1)

# ================= MF2: the server-rendered /swaps page (fills_card) uses the SHARED archive exclusion =================
import poascan.swaprefund as SR
import poascan.swapclient as SC
mf2_v1, mf2_v2, mf2_unk = hid("b", 90), hid("a", 90), hid("e", 90)
H.write("DELETE FROM swap_offer_versions")
S.ws47_record(mf2_v1, 1, "t"); S.ws47_record(mf2_v2, 2, "t")   # mf2_unk stays unknown
mf2_offers = [{"offer_id": mf2_v1, "status": "filled", "version": 1, "maker": MAKER, "poa": 1000.0, "fill_ts": NOW - 5},
              {"offer_id": mf2_v2, "status": "filled", "version": 2, "maker": MAKER, "poa": 1000.0, "fill_ts": NOW - 4},
              {"offer_id": mf2_unk, "status": "filled", "version": 1, "maker": MAKER, "poa": 1000.0, "fill_ts": NOW - 3}]
_orig_offers = SC.offers
SC.offers = lambda status=None: [dict(r) for r in mf2_offers if not status or r.get("status") == status]
try:
    frows = {r.get("offer_id") for r in SR.fills()[0]}
    check("MF2: /swaps fills() excludes archived confirmed v1, keeps v2 + unknown",
          mf2_v1 not in frows and mf2_v2 in frows and mf2_unk in frows)
    html = SR.fills_card()
    check("MF2: fills_card HTML omits the confirmed v1 offer, shows v2 + unknown (matches the API)",
          mf2_v1[:10] not in html and mf2_v2[:10] in html and mf2_unk[:10] in html)
finally:
    SC.offers = _orig_offers

# ================= MF3: open depth / order book / best_ask / poa_on_offer exclude confirmed v1 opens =================
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_offer_versions"); H.write("DELETE FROM swap_version_probe")
db.put_blob("fx", {"SOL": 100.0, "ETH": 2000.0, "src": "test"})
op_v1, op_v2, op_fill = hid("b", 95), hid("a", 95), hid("a", 96)
put_offer(op_v1, "open", V1BODY, poa=2000, want=3.0, asset="SOL", chain="solana")
put_offer(op_v2, "open", V2BODY, poa=1000, want=2.0, asset="SOL", chain="solana")
put_offer(op_fill, "filled", V2BODY, poa=1000, want=2.0, asset="SOL", chain="solana", fill_ts=NOW - 10, fill_usd=100.0)   # a fill so asks/best are computed
S.ws47_record(op_v1, 1, "t"); S.ws47_record(op_v2, 2, "t"); S.ws47_record(op_fill, 2, "t")
st = M.swap_stats()
check("MF3: swap_stats open counts only the confirmed v2 open (v1 excluded)", st["open"] == 1)
check("MF3: open_depth POA is the v2 open's POA only (1000, not 3000)",
      st["open_depth"]["poa"] == 1000.0 and st["open_depth"]["offers"] == 1 and st["on_offer"] == 1000)
mk = M.swap_market()
check("MF3: market poa_on_offer + open_depth match swap_stats (v1 excluded)",
      mk["poa_on_offer"] == 1000 and mk["open_depth"]["poa"] == 1000.0 and mk["open_depth"]["offers"] == 1)
bk_asks, _ = M.book()
ask_ids = {a["id"] for a in bk_asks}
check("MF3: order book asks exclude the confirmed v1 open ask (keep v2)", op_v1 not in ask_ids and op_v2 in ask_ids)
check("MF3: best_ask is from the v2 set (the v1 open is not the best ask)",
      st["best"] is not None and st["best"][2].get("offer_id") == op_v2)

print("\n%d checks, %d FAILED" % (0, len(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
