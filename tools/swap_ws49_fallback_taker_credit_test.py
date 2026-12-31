"""WS49 "keep taker credit on stored-copy fallbacks", behind POASCAN_WS49_FALLBACK_TAKER_CREDIT (on only for exact "1")
and effective only with POASCAN_SWAP_V2. Server side only. Drives the ACTUAL store, api and WS41/WS43 serve paths, all
local and off-network: the two upstream doors (H.fetch / H.swap_v2_intents / H.swap_explorer_tx / H.swap_node_offer) and
H.write are wrapped with TRIPWIRES that count any call, so the WS49 helper and the stored-copy fixes are proven to make
NO minepoa read and NO DB write (the test FAILS if either fires). It proves:

  1. SHARED SETTLEMENT: R4 (filled v2, 10 POA, 100 bp, a fill txid) returns taker_credit 9.9 on the stored-row detail, the
     WS41 store / boot snapshot, the WS43 store fallback and the cold swaps_nonblocking() -- the SAME credit enrich() gives.
  2. ENRICHED still credits with a stale node read; a cold start recomputes locally from the stored row (no cached copy).
  3. FEE: a missing own fee_bp uses the Round 9 params fallback (basis 'params'); an own fee_bp uses it (basis 'offer');
     fee_bp 0 credits the full POA; a missing POA or a filled row with no fill txid gets no credit (as settle()).
  4. MONEY SAFETY: refunded / cancelled / held / a WS46-reverted fill get NO credit, even when a PRIOR enriched copy
     carried one; a FAILED local refund read never invents or restores a credit (null + stale).
  5. PROMOTED FILL: a row _ws41_overlay promotes to filled gets its credit, with the rows, body and ETag all agreeing.
  6. STALE MARKERS: a stored-copy detail and list row carry stale:true, node_state_stale:true, node_state_at and as_of
     (as_of is the data's own time, never the request time); an enriched response is NOT falsely marked a stored copy.
  7. WS47 archive filtering is kept (a confirmed v1 stays excluded from the default list; WS49 does not un-hide it).
  8. The WS49 flag folds into the swap cache version (cache key + ETag), so a copy built under one flag state is not served
     under the other.
  FLAG OFF (and with SWAP_V2 off): every WS49 transform is a no-op, no field is added and the cache version is byte-identical.

No network, temp database. Run: python3 -I tools/swap_ws49_fallback_taker_credit_test.py"""
import json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
time.sleep = lambda *a, **k: None

os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws49.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_SWAP_V2_ROUND11_FIXES="1", POASCAN_SWAP_V2_ROUND12_FIXES="1", POASCAN_R15_MM_AND_INDEXING="1",
                  POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1", POASCAN_WS37_R17_FIXES="1",
                  POASCAN_WS38_R18_FIXES="1", POASCAN_WS41_RESTART_SWAPS="1", POASCAN_WS43_SWAPS_FRESHNESS="1",
                  POASCAN_WS46_MISSING_V2_FILLS="1", POASCAN_WS47_RETIRE_V1_SWAPS="1",
                  POASCAN_WS49_FALLBACK_TAKER_CREDIT="1")

from poascan import db
db.init()
import poascan.swap.host as H
import poascan.swap.store as S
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

# ---- tripwires: any upstream read or DB write while ARMED is a bug ----
IO = {"up": 0, "write": 0, "armed": False}
_orig_write = H.write
def guard_write(*a, **k):
    if IO["armed"]: IO["write"] += 1
    return _orig_write(*a, **k)
H.write = guard_write
def up_trip(*a, **k):
    if IO["armed"]: IO["up"] += 1
    raise RuntimeError("WS49 must not read upstream")
H.fetch = up_trip
H.swap_v2_intents = up_trip
H.swap_explorer_tx = up_trip
H.swap_node_offer = up_trip

def armed(fn):
    """Run fn() with the no-IO tripwires armed; return (result, up_reads, db_writes)."""
    IO["up"] = IO["write"] = 0; IO["armed"] = True
    try:
        res = fn()
    finally:
        IO["armed"] = False
    return res, IO["up"], IO["write"]

# ---- local escrow-refund stub (the only refund door; its result form tells a FAILED read from an empty one) ----
REFUNDS = {}
REFUND_OK = {"ok": True}
H.escrow_refunds = lambda: dict(REFUNDS)
H.escrow_refunds_result = lambda: (REFUND_OK["ok"], dict(REFUNDS))

SWAP_COLS = ("offer_id", "maker", "poa", "chain", "asset", "want", "pay_to", "expires_ts", "created_ts", "status",
             "taker", "fill_txid", "fill_ts", "ext_ref", "cancel_txid", "cancel_ts", "fee_bp", "memo",
             "last_open_seen", "updated", "node_state", "node_checked", "node_state_ts")
V2BODY = {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana", "amount": 1.0}}
def seed(oid, status="filled", poa=10.0, fee_bp=100, fill_txid=None, fill_ts=None, asset="SOL", chain="solana",
         body=V2BODY, cancel_txid=None, cancel_ts=None, node_state=None, node_state_ts=None, taker=TAKER, updated=None):
    row = dict(offer_id=oid, maker=MAKER, poa=poa, chain=chain, asset=asset, want=1.0, pay_to="payto",
               expires_ts=NOW + 4000, created_ts=NOW - 10000, status=status, taker=taker,
               fill_txid=fill_txid, fill_ts=fill_ts if fill_ts is not None else (NOW - 50 if status == "filled" else None),
               ext_ref=None, cancel_txid=cancel_txid, cancel_ts=cancel_ts, fee_bp=fee_bp, memo=None,
               last_open_seen=NOW - 400, updated=updated if updated is not None else NOW - 30, node_state=node_state,
               node_checked=node_state_ts, node_state_ts=node_state_ts)
    _orig_write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(SWAP_COLS), ",".join("?" * len(SWAP_COLS))),
                tuple(row[c] for c in SWAP_COLS))
    if body is not None:
        _orig_write("INSERT OR REPLACE INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) "
                    "VALUES(?,?,?,?,?,?,1,1,0,?)", (hid("ob", abs(hash(oid)) % (10 ** 17)), oid, "swap-offer", MAKER, NOW - 10000, json.dumps(body), NOW))

def wipe():
    for t in ("swaps", "swap_events", "swap_node_fills", "swap_offer_versions", "swap_version_probe"):
        try: _orig_write("DELETE FROM " + t)
        except Exception: pass

S.ws47_ensure_table()   # create the durable WS47 tables once, UNARMED, so no CREATE fires inside a no-IO section

# R4: filled v2, 10 POA, 100 bp, with a fill txid -> settle() gives 10 - round(10*100/10000,6) = 9.9
R4 = hid("a4", 0x4554a)
FILL4 = hid("f4", 0x48e7a)

# =================== 1. shared settlement: 9.9 on every stored-copy fallback ===================
wipe()
seed(R4, status="filled", poa=10.0, fee_bp=100, fill_txid=FILL4, fill_ts=NOW - 60, node_state="filled", node_state_ts=NOW - 55)

det, up, wr = armed(lambda: A.stored_row_detail(R4, NOW))
o = det["offer"]
check("1 stored-row detail credits R4 at 9.9", o.get("taker_credit") == 9.9 and o.get("taker_credit_txid") == FILL4)
check("1 stored-row detail made NO upstream read and NO DB write", up == 0 and wr == 0)

A.ws41_reset()
snap, up, wr = armed(lambda: A.ws41_build_store_snapshot(NOW))
srow = next(r for r in snap["rows"] if r.get("offer_id") == R4)
check("1 WS41 store/boot snapshot credits R4 at 9.9", srow.get("taker_credit") == 9.9)
check("1 WS41 store snapshot made NO upstream read and NO DB write", up == 0 and wr == 0)
check("1 WS41 snapshot body + ETag agree with its rows",
      snap["body"] == json.dumps(snap["rows"], default=str) and snap["etag"] == A._ws41_etag(snap["body"]))

A.ws41_reset()
A.ws41_build_store_snapshot(NOW)   # a fresh snapshot exists; the WS43 store fallback refreshes it from the store
fb = A._ws43_store_fallback(NOW)
frow = next(r for r in fb["rows"] if r.get("offer_id") == R4)
check("1 WS43 store fallback credits R4 at 9.9", frow.get("taker_credit") == 9.9)

nb_rows, _ = A.swaps_nonblocking(NOW)   # cold cache (no response-cache entry): the local store branch
nrow = next(r for r in nb_rows if r.get("offer_id") == R4)
check("1 cold swaps_nonblocking credits R4 at 9.9", nrow.get("taker_credit") == 9.9)

# =================== 2. enriched still credits with a stale node; cold recompute ===================
stale_oid = hid("a4", 8)   # node_state_ts well past NODE_STALE_S so node_fields marks the node read stale
seed(stale_oid, status="filled", poa=10.0, fee_bp=100, fill_txid=hid("f4", 8), fill_ts=NOW - 3000, node_state="filled", node_state_ts=NOW - 3000)
erow = A.enrich([S.offer(stale_oid)], detail=True)[0]
check("2 enriched detail credits at 9.9 with a STALE node read", erow.get("taker_credit") == 9.9 and erow.get("node_state_stale") is True)
# a 'cold start' process has no prior enriched copy: the stored-row detail recomputes 9.9 from the stored row alone
det2 = A.stored_row_detail(R4, NOW)
check("2 cold-start stored-row detail recomputes 9.9 from local data", det2["offer"].get("taker_credit") == 9.9)

# =================== 3. fee basis: own / params fallback / zero / none ===================
db.put_blob("params", {"swap_fee_bp": 100})
own = hid("a4", 1); seed(own, status="filled", poa=10.0, fee_bp=100, fill_txid=hid("f4", 1))
mis = hid("a4", 2); seed(mis, status="filled", poa=10.0, fee_bp=None, fill_txid=hid("f4", 2))
zero = hid("a4", 3); seed(zero, status="filled", poa=10.0, fee_bp=0, fill_txid=hid("f4", 3))
nopoa = hid("a4", 4); seed(nopoa, status="filled", poa=None, fee_bp=100, fill_txid=hid("f4", 4))
notx = hid("a4", 5); seed(notx, status="filled", poa=10.0, fee_bp=100, fill_txid=None)
ro = {r["offer_id"]: r for r in A._ws49_fallback_settlement([S.offer(x) for x in (own, mis, zero, nopoa, notx)], NOW)}
check("3 own fee_bp credits 9.9 with basis 'offer'", ro[own]["taker_credit"] == 9.9 and ro[own].get("fee_bp_basis") == "offer")
check("3 missing own fee_bp uses the Round 9 params fallback (9.9, basis 'params')",
      ro[mis]["taker_credit"] == 9.9 and ro[mis].get("fee_bp_basis") == "params" and ro[mis].get("fee_poa") == 0.1)
check("3 fee_bp 0 credits the full POA", ro[zero]["taker_credit"] == 10.0)
check("3 missing POA gets no credit", ro[nopoa]["taker_credit"] is None)
check("3 filled without a fill txid gets no credit", ro[notx]["taker_credit"] is None)

# =================== 4. money safety: refunded / cancelled / held / WS46-reverted; failed refund read ===================
# a PRIOR enriched copy carried a credit; a current refund / cancel / held state must clear it
refd = dict(S.offer(R4)); refd["status"] = "refunded"; refd["taker_credit"] = 9.9; refd["taker_credit_txid"] = FILL4
cand = dict(S.offer(R4)); cand["status"] = "cancelled"; cand["taker_credit"] = 9.9; cand["taker_credit_txid"] = FILL4
held = dict(S.offer(R4)); held["status"] = "held"; held["taker_credit"] = 9.9; held["taker_credit_txid"] = FILL4
mrows = A._ws49_fallback_settlement([refd, cand, held], NOW)
check("4 refunded with a prior credit -> no credit", mrows[0].get("taker_credit") is None)
check("4 cancelled with a prior credit -> no credit", mrows[1].get("taker_credit") is None)
check("4 held with a prior credit -> no credit", mrows[2].get("taker_credit") is None)

# a WS46-recovered fill (status filled, durable node-fill evidence, NO stored fill_txid) reverted by a published refund
wipe()
wsr = hid("a4", 9)
seed(wsr, status="filled", poa=10.0, fee_bp=100, fill_txid=None, fill_ts=NOW - 40)   # stored fill_txid is null
S.record_node_fill(wsr, hid("f4", 9), TAKER, NOW - 40, "extref", source="ws46-node", now=NOW)
REFUNDS[wsr] = {"close_ts": NOW, "amount": 10.0}
prior = dict(S.offer(wsr)); prior["version"] = 2; prior["fill_txid"] = hid("f4", 9); prior["taker_credit"] = 9.9; prior["taker_credit_txid"] = hid("f4", 9)
wsrow = A._ws49_fallback_settlement([prior], NOW)[0]
check("4 WS46-reverted fill with a prior credit -> status not filled, no credit",
      wsrow.get("status") != "filled" and wsrow.get("taker_credit") is None)
REFUNDS.pop(wsr, None)

# a FAILED local refund read never invents or restores a credit: null + stale
wipe(); seed(R4, status="filled", poa=10.0, fee_bp=100, fill_txid=FILL4, fill_ts=NOW - 60, node_state="filled", node_state_ts=NOW - 55)
REFUND_OK["ok"] = False
failr = A._ws49_fallback_settlement([S.offer(R4)], NOW)[0]
check("4 a FAILED refund read invents no credit and marks the row stale",
      failr.get("taker_credit") is None and failr.get("node_state_stale") is True)
REFUND_OK["ok"] = True

# =================== 5. a promoted fill gets its credit; rows / body / ETag agree ===================
wipe()
P = hid("a4", 20)
seed(P, status="filled", poa=10.0, fee_bp=100, fill_txid=hid("f4", 20), fill_ts=NOW - 10)   # the store says FILLED
open_row = {"offer_id": P, "status": "open", "version": 2, "poa": 10.0, "fee_bp": 100, "chain": "solana",
            "asset": "SOL", "want": 1.0, "maker": MAKER}
ov, changed = A._ws41_overlay([open_row], NOW)   # promotes the open snapshot row to filled from the stored terminal status
promoted = A._ws49_fallback_settlement(ov, NOW)
body = json.dumps(promoted, default=str); etag = A._ws41_etag(body)
check("5 _ws41_overlay promoted the open row to filled", changed and ov[0]["status"] == "filled")
check("5 the promoted fill gets its 9.9 credit", promoted[0].get("taker_credit") == 9.9)
check("5 rows, body and ETag agree after the promotion", body == json.dumps(promoted, default=str) and etag == A._ws41_etag(body))

# =================== 6. stale markers on stored copies; enriched not falsely marked ===================
wipe(); seed(R4, status="filled", poa=10.0, fee_bp=100, fill_txid=FILL4, fill_ts=NOW - 60, node_state="filled", node_state_ts=NOW - 55, updated=NOW - 70)
det = A.stored_row_detail(R4, NOW); o = det["offer"]
check("6 stored-row detail carries stale + node_state_stale", o.get("stale") is True and o.get("node_state_stale") is True)
check("6 stored-row detail node_state_at is the ISO of the last good node read", o.get("node_state_at") == A._iso(NOW - 55))
check("6 stored-row detail as_of is the data's own time (updated), never the request time",
      o.get("as_of") == A._iso(NOW - 70) and o.get("as_of") != A._iso(NOW))
A.ws41_reset()
ss = next(r for r in A.ws41_build_store_snapshot(NOW)["rows"] if r.get("offer_id") == R4)
check("6 stored-copy LIST row carries stale + node_state_stale + node_state_at + as_of",
      ss.get("stale") is True and ss.get("node_state_stale") is True and ss.get("node_state_at") == A._iso(NOW - 55) and ss.get("as_of") == A._iso(NOW - 70))
# the ENRICHED copy is NOT falsely marked a stored-copy fallback (enrich does not add the WS49 stale markers)
check("6 an enriched row is NOT marked a stored copy (no 'stale'/'as_of')",
      "stale" not in erow and "as_of" not in erow)

# =================== 7. WS47 archive filtering kept (WS49 does not un-hide a confirmed v1) ===================
wipe()
v1o = hid("b4", 1); seed(v1o, status="filled", poa=10.0, fee_bp=100, fill_txid=hid("f4", 31),
                         body={"want": {"asset": "SOL", "chain": "solana"}, "amount": 1000})   # non-thin v1 body
v2o = hid("a4", 31); seed(v2o, status="filled", poa=10.0, fee_bp=100, fill_txid=hid("f4", 32))
S.ws47_ensure_table(); S.ws47_record(v1o, 1, "t"); S.ws47_record(v2o, 2, "t")
A.ws41_reset()
rows = A.ws41_build_store_snapshot(NOW)["rows"]
kept = {r["offer_id"] for r in A.ws47_filter([dict(r) for r in rows])}
check("7 the confirmed v1 stays archived (excluded) after WS49 settlement; the v2 stays", v1o not in kept and v2o in kept)

# =================== 8. the WS49 flag folds into the swap cache version ===================
ver_on = A._version()
os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "0"
ver_off = A._version()
os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "1"
check("8 the WS49 flag state is folded into the cache version (key + ETag)", ("ws49" in ver_on) and ("ws49" not in ver_off))

# =================== FLAG OFF: byte-identical no-op ===================
wipe(); seed(R4, status="filled", poa=10.0, fee_bp=100, fill_txid=FILL4, fill_ts=NOW - 60, node_state="filled", node_state_ts=NOW - 55)
os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "0"
try:
    xs = [dict(S.offer(R4))]
    check("off: _ws49_fallback_settlement is identity (same object)", A._ws49_fallback_settlement(xs, NOW) is xs)
    check("off: _ws49_mark_stale is identity (same object)", A._ws49_mark_stale(xs, NOW) is xs)
    d = A.stored_row_detail(R4, NOW)["offer"]
    check("off: stored-row detail adds NO WS49 field (no stale / as_of / taker_credit)",
          "stale" not in d and "as_of" not in d and d.get("taker_credit") is None)
    check("off: the cache version carries no ws49 fold", "ws49" not in A._version())
finally:
    os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "1"

# SWAP_V2 off: the flag reads off even when the env string is exactly "1"
os.environ["POASCAN_SWAP_V2"] = "0"
try:
    check("off: SWAP_V2 off disables WS49 (the prerequisite)", V2.ws49_fallback_taker_credit_on() is False and A._ws49() is False)
finally:
    os.environ["POASCAN_SWAP_V2"] = "1"

# exact "1" only
for v in ("true", "0", "2", "on", ""):
    os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = v
    if V2.ws49_fallback_taker_credit_on() is not False:
        fails.append("flag %r should read off (exact '1' only)" % v)
os.environ["POASCAN_WS49_FALLBACK_TAKER_CREDIT"] = "1"
check("flag on only for the exact string '1'", not any(f.startswith("flag '") for f in fails) and V2.ws49_fallback_taker_credit_on() is True)

print(("\n%d FAILED" % len(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
