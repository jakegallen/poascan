"""WS37 Round 17 round-2 review fixes, behind POASCAN_WS37_R17_FIXES. Drives the ACTUAL read paths (server.api, the
store projection, the swap package exports and the server ETag/filter helpers), not helpers in isolation, so it would
catch the same class of bug the reviews found (an unexported function silently never reached). Proves, all local and
off-network:
  * item 1 (P1 funds): a stale explorer balance is NEVER served fresh when a fill is known and no verified fresh account
    read proves the post-trade value, including when a newer-but-stale account read exists.
  * item 2: views.invalidate_addr expires the in-memory explorer copy (it is not served fresh) and bumps a generation.
  * items 7/8: poascan.swap exports swaps_nonblocking, it projects a stale cached snapshot (a newly filled offer reads
    filled), and server.api("/api/swaps", status=filled) reaches it.
  * item 10 (funds): a refunded dead fill (outcome refunded_dead_fill / state_label Refunded) is never relabeled Filled
    by the monotonic projection, even when re-projected from a last-good copy.
  * item 11: ext_ref resolved on the write path is served on the FIRST /api/swaps response (not null until a later cycle).
  * item 12/13: a halted tx lookup serves a tx stored only in tx_detail (not 404), and the pre-gate negative serve fires
    only when there is genuinely no local copy.
  * item 14: the /api/swaps ETag and the default-last-good gate key on every filter param and the v1 launch state.
No network, temp database. Run: python3 tools/swap_ws37_round2_test.py"""
import importlib, json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37r2.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND9_FIXES="1", POASCAN_SWAP_V2_ROUND10_FIXES="1",
                  POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1", POASCAN_WS36_R16_ITEM2_FILLS="1",
                  POASCAN_WS37_R17_FIXES="1")

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H
from poascan import swap as SW, accountlive as AL, swapbalance as SB, views as V
from poascan.swap import store as S
IX = importlib.import_module("poascan.swap.indexer")

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
FTS = 1_900_000_000

def seed(oid, **k):
    row = dict(offer_id=oid, maker=MAKER, poa=1000.0, chain="ethereum", asset="ETH", want=0.5, pay_to="0xpay",
               expires_ts=FTS + 10_000, created_ts=FTS - 100, status="open", taker=None, fill_txid=None,
               fill_ts=None, ext_ref=None, last_open_seen=int(time.time()), updated=FTS)
    row.update(k)
    H.write("INSERT OR REPLACE INTO swaps(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))), tuple(row.values()))

# ================= item 1 (P1 funds): a stale explorer is never served fresh =================
# A fill is known (chg > 0) but no verified fresh account read proves the post-trade value: stale.
out = dict(address=MAKER, balance="100.000000", balance_as_of=FTS + 100, balance_source="explorer/address",
           balance_stale=False, account={"source": "live"})
acc_behind = {"addr": MAKER, "balance": "100.000000", "spendable": 5.0, "locked": 0.0, "next_nonce": 37,
              "as_of": {"height": 44000, "tail_ts": FTS - 50}, "as_of_ts": FTS - 50, "source": "live", "stale": False}
marked = SB.apply_r17_account(out, MAKER, acc_behind, FTS - 50, FTS)
check("item1: explorer re-read after a fill but account behind it -> stale, not fresh",
      marked is True and out["balance_stale"] is True and out["balance_source"] == "explorer/address")
check("item1: nested account demoted from live and marked stale", out["account"].get("source") != "live" and out["account"].get("stale") is True)

# a newer but STALE (invalidated) account read exists: the older explorer copy still must not read fresh
out2 = dict(address=MAKER, balance="100.000000", balance_as_of=FTS, balance_source="explorer/address", balance_stale=False)
acc_stale_newer = dict(acc_behind, as_of_ts=FTS + 200, as_of={"height": 44100, "tail_ts": FTS + 200}, stale=True)
check("item1: a newer-but-stale account read never lets the explorer read fresh",
      SB.apply_r17_account(out2, MAKER, acc_stale_newer, FTS + 200, FTS) is True and out2["balance_stale"] is True)

# a verified fresh account (post-fill, not stale) IS served fresh, for all four fields together
out3 = dict(address=MAKER, balance="100.000000", balance_as_of=FTS + 100, balance_source="explorer/address", balance_stale=False,
            account={"source": "live"})
acc_fresh = {"addr": MAKER, "balance": "120.000000", "spendable": 120.0, "locked": 0.0, "next_nonce": 39,
             "as_of": {"height": 44100, "tail_ts": FTS + 10}, "as_of_ts": FTS + 10, "source": "account", "stale": False}
fresh = SB.apply_r17_account(out3, MAKER, acc_fresh, FTS + 10, FTS)
check("item1: a verified fresh post-fill account is served for ALL four fields, fresh",
      fresh is False and out3["balance"] == "120.000000" and out3["balance_stale"] is False
      and out3["next_nonce"] == 39 and out3["spendable"] == 120.0 and out3["balance_source"] == "account")

# ================= item 2: invalidate_addr expires the explorer copy, bumps a generation =================
now = time.time()
V._addr_cache[MAKER] = (now, {"balance": "100.000000"}, now)   # a fresh in-memory explorer copy
g0 = V._addr_generation(MAKER)
V.invalidate_addr(MAKER)
hit = V._addr_cache.get(MAKER)
check("item2: invalidate_addr bumps the generation", V._addr_generation(MAKER) == g0 + 1)
check("item2: invalidate_addr expires freshness (age >= ADDR_TTL), keeps the copy as a stale fallback",
      hit is not None and (time.time() - hit[0]) >= V.ADDR_TTL and hit[1] is not None)

# ================= item 5: addr_change_ts via swap_events.addr (taker known only from the event) =================
seed("5" + "f" * 63, status="open", maker=MAKER, updated=FTS - 1000, last_open_seen=FTS - 1000)
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, dropped) VALUES(?,?,?,?,?,0)",
        ("e" * 64, "5" + "f" * 63, "swap-fill", TAKER, FTS + 7))
check("item5: a taker known only from swap_events.addr advances addr_change_ts", S.addr_change_ts(TAKER) >= FTS + 7)

# ================= item 10 (funds): a refunded dead fill is never relabeled Filled =================
refunded = {"offer_id": "a" * 64, "status": "filled", "state_label": "Refunded", "outcome": "refunded_dead_fill",
            "version": 2, "node_state": "filled"}
proj = S.project_fill(dict(refunded), None)
check("item10: project_fill keeps a refunded dead fill labelled Refunded (not Filled)",
      proj.get("state_label") == "Refunded" and proj.get("outcome") == "refunded_dead_fill")
projl = S.project_rows([dict(refunded)])
check("item10: project_rows keeps the refunded label too", projl[0].get("state_label") == "Refunded")
# a plain node-filled row still gets the monotonic Filled label
plain = S.project_fill({"offer_id": "b" * 64, "status": "filled", "node_state": "filled"}, None)
check("item10: a plain filled row still reads Filled", plain.get("state_label") == "Filled")

# ================= item 11: ext_ref on the FIRST /api/swaps response =================
EXT = "ext_payment_ref_value_round2_0001"
O11 = "c" * 64
F11 = "d" * 64
seed(O11, status="open", maker=MAKER)
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, json, final, checked, dropped, first_seen) VALUES(?,?,?,?,?,?,1,?,0,?)",
        (F11, O11, "swap-fill", TAKER, FTS, json.dumps({"offer": O11, "proof": {"ref": EXT}}), FTS, FTS))
IX.resolve(O11, FTS + 5)
row11 = H.q1("SELECT status, ext_ref, fill_txid FROM swaps WHERE offer_id=?", (O11,))
check("item11: resolve marks the row filled with a non-null ext_ref", row11 and row11.get("status") == "filled" and row11.get("ext_ref") == EXT)
rows, _ = SV.api("/api/swaps", {})
served = next((r for r in rows if r.get("offer_id") == O11), None)
check("item11: the FIRST /api/swaps response carries ext_ref (not null)", served is not None and served.get("ext_ref") == EXT)

# ================= items 7/8: swaps_nonblocking exported, projects a stale snapshot, reached by status=filled =================
check("item7: poascan.swap exports swaps_nonblocking", hasattr(SW, "swaps_nonblocking"))
O78 = "7" * 64
seed(O78, status="open", maker=MAKER)
A = importlib.import_module("poascan.swap.api")
A._cached("/api/swaps")   # prime the cache while the offer is open
S.record_node_fill(O78, "f1" + "e" * 62, TAKER, FTS, EXT, source="node")   # now durable evidence says filled
H.write("UPDATE swaps SET status='filled', fill_txid=?, taker=?, fill_ts=?, ext_ref=? WHERE offer_id=?", ("f1" + "e" * 62, TAKER, FTS, EXT, O78))
nb_rows, nb_list = SW.swaps_nonblocking()
nb = next((r for r in nb_rows if r.get("offer_id") == O78), None)
check("item8: swaps_nonblocking projects a stale snapshot (the newly filled offer reads filled)", nb is not None and nb.get("status") == "filled")
frows, _ = SV.api("/api/swaps", {"status": ["filled"]})
check("item8: server.api status=filled reaches the non-blocking filled list", any(r.get("offer_id") == O78 for r in frows))

# ================= item 14: ETag + default-last-good gate key on all filters and the v1 launch state =================
base = 'W/"abcdef0123456789abcd"'
t_v1 = SV._swap_etag_fold(base, "/api/swaps", {"version": ["1"]})
t_v2 = SV._swap_etag_fold(base, "/api/swaps", {"version": ["2"]})
t_none = SV._swap_etag_fold(base, "/api/swaps", {})
check("item14: version=1 and version=2 get different ETags", t_v1 != t_v2 and t_v1 != base)
check("item14: chain / max_price / takeable / maker all fold into the ETag", len({
    SV._swap_etag_fold(base, "/api/swaps", {"chain": ["ethereum"]}),
    SV._swap_etag_fold(base, "/api/swaps", {"max_price": ["1"]}),
    SV._swap_etag_fold(base, "/api/swaps", {"takeable": ["1"]}),
    SV._swap_etag_fold(base, "/api/swaps", {"maker": [MAKER]}),
    t_none}) == 5)
check("item14: a request carrying only a new filter is NOT the default body", SV._swap_is_filtered("/api/swaps", {"version": ["2"]}) is True
      and SV._swap_is_filtered("/api/swaps", {}) is False)

# ================= item 12/13: halted tx lookup serves a tx_detail-only tx; pre-gate only on a true miss =================
TID = "f2" + "a" * 62
H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,1)", (TID, json.dumps({"id": TID, "type": "send", "final": True}), FTS))
check("item12: _tx_local_present finds a tx stored only in tx_detail", SV._tx_local_present(TID) is True)
check("item12: _tx_local_present is False for an unknown tx", SV._tx_local_present("b" * 64) is False)
_orig_route = SV.I.route_open
SV.I.route_open = lambda rid="tx_lookup": False   # simulate the tx lookup halted
try:
    d = SV.tx_api(TID)   # a locally stored tx is served, not 404
    check("item12: a halted lookup serves the tx_detail-only tx (found)", isinstance(d, dict) and d.get("found") is True)
    raised = False
    try:
        SV.tx_api("c" * 64)   # no local copy: a local negative 404
    except SV.NotFound:
        raised = True
    check("item13: a halted lookup with no local copy raises the local-negative 404", raised is True)
finally:
    SV.I.route_open = _orig_route

# ================= flag off: the new server helpers are byte-identical (R16 fold only, no new-filter keying) =================
os.environ["POASCAN_WS37_R17_FIXES"] = "0"
check("off: _swap_etag_fold ignores a WS37-only filter (version), byte-identical base", SV._swap_etag_fold(base, "/api/swaps", {"version": ["2"]}) == base)
check("off: _swap_is_filtered ignores a WS37-only filter", SV._swap_is_filtered("/api/swaps", {"version": ["2"]}) is False)
check("off: apply_r17_account is a no-op", SB.apply_r17_account(dict(balance="1", balance_stale=False), MAKER, None, None, FTS) is False)
os.environ["POASCAN_WS37_R17_FIXES"] = "1"

check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws37_round2_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS37 round-2 checks passed")
sys.exit(1 if fails else 0)
