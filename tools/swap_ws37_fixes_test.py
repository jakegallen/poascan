"""WS37 Round 17 items 3 to 6 (P2), behind POASCAN_WS37_R17_FIXES. All local and off-network:
  * item 3: the shared monotonic projection sets state_label 'Filled' and node_state 'filled' for a filled row, even one
    with no separate durable evidence; a terminal cancel or refund is preserved; open rows are untouched.
  * item 4: a missing tx while the upstream lookup is halted returns a 404 local negative result (not a 200), retaining
    available:false and node:'paused', with no call to the halted route and no heavy slot.
  * item 5: the version, chain, max_price, takeable and maker filters on /api/swaps, combined with AND, with 400 on an
    invalid value; include_names validation.
  * item 6: hoststatus top-level stale is computed from swap data (live swaps with a stale join read -> stale:false,
    join_stale:true; a stale swap write -> stale:true); fill_value_usd = paid amount times USD per unit, null when no
    price.
  * flag off: every one of these is byte-identical to origin/main 8fe804c1.
No network, temp database. Run: python3 tools/swap_ws37_fixes_test.py"""
import importlib, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37fix.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1")
for k in ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan.swap import store as S, hoststatus as SS
import poascan.swapv2 as V2
A = importlib.import_module("poascan.swap.api")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

def on():
    for k in ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
        os.environ[k] = "1"
def off():
    os.environ["POASCAN_WS37_R17_FIXES"] = "0"

MAKER = "poa1" + "m" * 38
OTHER = "poa1" + "n" * 38

# ================= item 3: the monotonic Filled label (no durable evidence needed) =================
on()
out = S.project_fill({"offer_id": "x", "status": "filled"}, None)
check("item3: filled row gets state_label Filled and node_state filled", out.get("state_label") == "Filled" and out.get("node_state") == "filled" and out.get("status") == "filled")
out = S.project_fill({"offer_id": "z", "status": "open", "fill_final": True}, None)
check("item3: fill_final True forces filled + Filled label", out.get("status") == "filled" and out.get("state_label") == "Filled")
out = S.project_fill({"offer_id": "c", "status": "cancelled", "fill_final": True}, None)
check("item3: a terminal cancel is preserved", out.get("status") == "cancelled" and out.get("state_label") is None)
out = S.project_fill({"offer_id": "r", "status": "refunded"}, None)
check("item3: a terminal refund is preserved", out.get("status") == "refunded")
rows = S.project_rows([{"offer_id": "o", "status": "open"}, {"offer_id": "f", "status": "filled"}])
check("item3: project_rows labels filled, leaves open untouched", rows[0].get("state_label") is None and rows[1].get("state_label") == "Filled")
off()
out = S.project_fill({"offer_id": "x", "status": "filled"}, None)
check("item3 flag off: no Filled label added (byte-identical)", out.get("state_label") is None and out.get("node_state") is None)

# ================= item 5: open-swap filters =================
ROWS = [
    {"offer_id": "o1", "status": "open", "version": 2, "chain": "solana", "asset": "SOL", "poa": 1000.0, "want": 2.0, "takeable": True, "maker": MAKER},
    {"offer_id": "o2", "status": "open", "version": 1, "chain": "base", "asset": "ETH", "poa": 1000.0, "want": 5.0, "takeable": False, "maker": OTHER},
    {"offer_id": "o3", "status": "open", "version": 2, "chain": "Solana", "asset": "SOL", "poa": 1000.0, "want": 1.0, "takeable": True, "maker": OTHER},
]
def flt(**params):
    qs = {k: [v] for k, v in params.items()}
    return [r["offer_id"] for r in SV.swap_filter([dict(r) for r in ROWS], qs)]
on()
# NIT 1: the ?version filter is flag-aware. WS47 redefines ?version on the DURABLE classification (not the served label):
# ?version=2 => confirmed v2 + unknown, ?version=1 => confirmed v1 only. These three rows have NO durable classification
# recorded (all unknown), so with WS47 ON version=2 keeps all three and version=1 returns none; with WS47 OFF the WS37
# served-label filter stands (version=2 keeps v2, version=v1 keeps v1). Do not weaken the off-flag assertions.
_WS47 = V2.ws47_retire_v1_swaps_on()
if _WS47:
    check("item5 (WS47 on): version=2 keeps confirmed v2 + unknown (all here unknown)", set(flt(version="2")) == {"o1", "o2", "o3"})
    check("item5 (WS47 on): version=1 returns confirmed v1 only (none here)", set(flt(version="v1")) == set())
else:
    check("item5: version=2 keeps only v2", set(flt(version="2")) == {"o1", "o3"})
    check("item5: version=v1 alias keeps only v1", set(flt(version="v1")) == {"o2"})
check("item5: chain is case-insensitive", set(flt(chain="solana")) == {"o1", "o3"})
check("item5: max_price filters by want/poa inclusive", set(flt(max_price="0.0015")) == {"o3"})
check("item5: takeable=1 keeps only takeable", set(flt(takeable="1")) == {"o1", "o3"})
check("item5: takeable=0 keeps only non-takeable", set(flt(takeable="0")) == {"o2"})
check("item5: maker is exact", set(flt(maker=MAKER)) == {"o1"})
check("item5: filters combine with AND", set(flt(version="2", chain="solana", takeable="1", maker=OTHER)) == {"o3"})
def badreq(fn):
    try: fn(); return False
    except SV.BadRequest: return True
check("item5: invalid version -> 400", badreq(lambda: flt(version="3")))
check("item5: invalid max_price -> 400", badreq(lambda: flt(max_price="abc")))
check("item5: negative max_price -> 400", badreq(lambda: flt(max_price="-1")))
check("item5: invalid takeable -> 400", badreq(lambda: flt(takeable="maybe")))
check("item5: invalid maker -> 400", badreq(lambda: flt(maker="not-an-addr")))
off()
check("item5 flag off: new filters ignored (byte-identical)", set(flt(version="2", maker=MAKER)) == {"o1", "o2", "o3"})

# ================= item 6: fill_value_usd + status stale from swap data =================
on()
check("item6: fill_value_usd = want * fill_usd (recorded price)", A._fill_value_usd({"asset": "SOL", "want": 2.0, "fill_usd": 150.0}, {"SOL": 999.0}) == 300.0)
check("item6: falls back to cached FX when no fill_usd", A._fill_value_usd({"asset": "SOL", "want": 2.0}, {"SOL": 150.0}) == 300.0)
check("item6: USDC is 1 per unit", A._fill_value_usd({"asset": "USDC", "want": 12.5}, {}) == 12.5)
check("item6: null when no price", A._fill_value_usd({"asset": "SOL", "want": 2.0}, {}) is None)
check("item6: null when want missing", A._fill_value_usd({"asset": "SOL"}, {"SOL": 150.0}) is None)

def facts(join_ts, write_ts):
    return {"join_route": {"kind": "OK", "ts": join_ts}, "notices": {"kind": "OK", "ts": join_ts},
            "maintenance": {"kind": "OK", "ts": NOW - 10}, "writes": {"swap_offer": {"kind": "OK", "ts": write_ts}},
            "flag_status": None}
NOW = 2_000_000_000
# live swaps (write fresh, pin fresh) but a stale join read (join older than JOIN_STALE_S)
body = SS.render(facts(NOW - SS.JOIN_STALE_S - 50, NOW - 10), {}, NOW - 10, NOW)
check("item6: live swaps + stale join -> stale False", body["stale"] is False and body["join_stale"] is True)
# stale swap write -> stale True even with a fresh join
body2 = SS.render(facts(NOW - 10, NOW - SS.STALE_AFTER_S - 50), {}, NOW - 10, NOW)
check("item6: stale swap write -> stale True", body2["stale"] is True)
off()
body3 = SS.render(facts(NOW - SS.JOIN_STALE_S - 50, NOW - 10), {}, NOW - 10, NOW)
check("item6 flag off: stale reflects join too (byte-identical)", body3["stale"] is True)

# ================= item 4: tx 404 while the upstream lookup is halted =================
import poascan.indexer as IDX
TID = "a" * 64
_orig_route_open, _orig_halt = IDX.route_open, IDX.halt_notice
IDX.route_open = lambda name: False                 # upstream tx lookup halted
IDX.halt_notice = lambda *a, **k: {"state": "halted"}   # a non-null upstream notice
on()
raised = None
try:
    SV.tx_api(TID)   # no local copy, lookup halted -> WS37 404 local negative
except SV.NotFound as e:
    raised = e
check("item4: missing tx while halted -> 404 (NotFound) under WS37", raised is not None)
check("item4: 404 body keeps available:false and node:paused", raised is not None and raised.extra.get("available") is False and raised.extra.get("node") == "paused")
off()
res = SV.tx_api(TID)
check("item4 flag off: same case is a 200 dict found:false node:paused (byte-identical)", isinstance(res, dict) and res.get("found") is False and res.get("node") == "paused")
IDX.route_open, IDX.halt_notice = _orig_route_open, _orig_halt

# ================= item 2b: non-blocking filled-list serve =================
on()
check("item2b: status_filled_only true only for exactly filled", SV._status_filled_only({"status": ["filled"]}) is True and SV._status_filled_only({"status": ["open,filled"]}) is False and SV._status_filled_only({"status": ["live"]}) is False)
# with no cache snapshot, swaps_nonblocking falls back to the local store (projected), no upstream read
H.write("DELETE FROM swaps")
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)", ("nb1", MAKER, "filled", 1, 2, 1))
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)", ("nb2", MAKER, "open", 1, 2, 1))
rows, lst = A.swaps_nonblocking()
check("item2b: swaps_nonblocking returns the local store rows (is_list)", lst is True and {r.get("offer_id") for r in rows} == {"nb1", "nb2"})
check("item2b: the filled row is projected with the Filled label", any(r.get("offer_id") == "nb1" and r.get("state_label") == "Filled" for r in rows))

print(("FAILED " + ", ".join(fails)) if fails else "all WS37 items 3-6 checks passed")
sys.exit(1 if fails else 0)
