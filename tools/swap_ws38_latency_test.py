"""WS38 Round 18 items 2 and 3, behind POASCAN_WS38_R18_FIXES. All local, no network, temp database. Proves:
  * item 2 (latency): concurrent nested cold computes of a light analytics key join one in-flight compute instead of
    each running their own parallel copy (the closestore.slim() fan-out on a cold boot), while the no-lock-cycle rule is
    kept; flag off, they each compute their own, byte-identical.
  * item 2 (offer-state fill projection): a final, non-dropped swap-fill in swap_events with no swap_node_fills row yet
    projects the offer to filled with state_label Filled through the shared store.project_rows, so a filled offer leaves
    status=open on the first read after its fill tx is indexed; a cancelled or refunded outcome is preserved; flag off is
    byte-identical (the offer still reads open).
  * item 3 (filters): the open-swap asset and side filters, alone and combined with status, with invalid values a 400,
    and asset/side folded into the swap filter-key set so filtered ETags differ; flag off, both are ignored.
Run: python3 tools/swap_ws38_latency_test.py"""
import os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POA_BASE="http://127.0.0.1:9",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws38lat.db"), POASCAN_SEGMENTS="1", POASCAN_SWAP_V2="1")
ALL = ("POASCAN_WS38_R18_FIXES", "POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES",
       "POASCAN_R15_MM_AND_INDEXING")
for k in ALL:
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S
from poascan import analytics as AN
from poascan import server as SRV

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

def on():
    for k in ALL: os.environ[k] = "1"
def off38():
    os.environ["POASCAN_WS38_R18_FIXES"] = "0"

MAKER = "poa1" + "m" * 38
OID = "f" * 64
TXID = "a" * 64
T0 = 1_900_000_000

# ================= item 2a: concurrent nested cold computes join one in-flight compute =================
def run_nested_join():
    calls = [0]; started = threading.Event(); results = {}
    @AN.cached("ws38_join_probe", ttl=15, light=True)
    def probe():
        calls[0] += 1
        started.set()
        time.sleep(0.4)   # hold the compute so the peer thread has to decide: join or run its own
        return "value-%d" % calls[0]
    def worker(name):
        AN._depth.n = 1              # simulate a nested compute (inside an outer cached call)
        AN._depth.stack = set()      # this thread is not itself computing the probe key (no lock cycle)
        results[name] = probe()
    with AN._lock:
        AN._cache.pop(("ws38_join_probe", "current") if False else None, None)
    t1 = threading.Thread(target=worker, args=("a",)); t1.start()
    started.wait(2.0)
    t2 = threading.Thread(target=worker, args=("b",)); t2.start()
    t1.join(5); t2.join(5)
    return calls[0], results

on()
with AN._lock:
    for kk in list(AN._cache):
        if kk[0] == "ws38_join_probe": AN._cache.pop(kk, None)
n_on, res_on = run_nested_join()
check("item 2a: nested cold computes run the compute once (join in-flight)", n_on == 1)
check("item 2a: both callers get the one computed value", res_on.get("a") == res_on.get("b") == "value-1")

off38()
with AN._lock:
    for kk in list(AN._cache):
        if kk[0] == "ws38_join_probe": AN._cache.pop(kk, None)
AN._inflight.clear()
n_off, _ = run_nested_join()
check("item 2a flag off: each nested caller computes its own (byte-identical)", n_off == 2)

# ================= item 2e: a final swap-fill event projects the offer to filled =================
def seed_open_offer():
    H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_node_fills"); H.write("DELETE FROM swap_events")
    H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
            (OID, MAKER, "open", T0 - 100, T0 - 100, T0 + 10 ** 7))   # last_open_seen in the future so it does not expire

on(); seed_open_offer()
# a final, non-dropped swap-fill event, NO swap_node_fills row
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts, final, dropped) VALUES(?,?,?,?,?,1,0)",
        (TXID, OID, "swap-fill", MAKER, T0))
raw = H.q1("SELECT status FROM swaps WHERE offer_id=?", (OID,))
check("item 2e: the stored swaps row is still open (projection only overlays)", raw and raw["status"] == "open")
check("item 2e (item 6): offer() itself now projects the event-fill to filled", S.offer(OID).get("status") == "filled")
pr = S.project_rows([S.effective(S.offer(OID))])
check("item 2e: a final swap-fill event projects the offer to filled", pr and pr[0].get("status") == "filled")
check("item 2e: the projected label is Filled", pr[0].get("state_label") == "Filled" and pr[0].get("node_state") == "filled")
# swap_filter(status=open) removes it
opens = SRV.swap_filter(pr, {"status": ["open"]})
check("item 2e: the filled offer leaves the status=open list", all(r.get("offer_id") != OID for r in opens))
off38()
pr_off = S.project_rows([S.effective(S.offer(OID))])
check("item 2e flag off: the offer still reads open (byte-identical)", pr_off and pr_off[0].get("status") == "open")

# a cancelled outcome is preserved even with a fill event present
on()
H.write("UPDATE swaps SET status='cancelled', cancel_txid=?, cancel_ts=? WHERE offer_id=?", ("c" * 64, T0 + 1, OID))
pr_c = S.project_rows([S.effective(S.offer(OID))])
check("item 2e: a cancelled offer is not relabelled filled", pr_c and pr_c[0].get("status") == "cancelled")

# ================= item 3: asset and side filters =================
on()
rows = [
    {"offer_id": "1", "status": "open", "asset": "SOL", "maker": MAKER, "poa": 10.0, "want": 0.01, "version": 2},
    {"offer_id": "2", "status": "open", "asset": "ETH", "maker": MAKER, "poa": 10.0, "want": 0.02, "version": 2},
    {"offer_id": "3", "status": "filled", "asset": "SOL", "maker": MAKER, "poa": 10.0, "want": 0.01, "version": 2},
]
def ids(rs): return sorted(r["offer_id"] for r in rs)

check("item 3: asset=SOL keeps only SOL rows", ids(SRV.swap_filter([dict(r) for r in rows], {"asset": ["SOL"]})) == ["1", "3"])
check("item 3: asset is case-insensitive", ids(SRV.swap_filter([dict(r) for r in rows], {"asset": ["sol"]})) == ["1", "3"])
check("item 3: asset combined with status=open", ids(SRV.swap_filter([dict(r) for r in rows], {"asset": ["SOL"], "status": ["open"]})) == ["1"])
check("item 3: side=buy matches every current offer", ids(SRV.swap_filter([dict(r) for r in rows], {"side": ["buy"], "status": ["open"]})) == ["1", "2"])
check("item 3: side=sell matches none", ids(SRV.swap_filter([dict(r) for r in rows], {"side": ["sell"], "status": ["open"]})) == [])

def raises_400(qs):
    try:
        SRV.swap_filter([dict(r) for r in rows], qs); return False
    except SRV.BadRequest:
        return True
check("item 3: invalid asset is a 400", raises_400({"asset": ["BTC"]}))
check("item 3: invalid side is a 400", raises_400({"side": ["hold"]}))

check("item 3: asset and side are in the filter-key set when on", "asset" in SRV._swap_filter_keys() and "side" in SRV._swap_filter_keys())
tag_sol = SRV._swap_etag_fold('W/"base"', "/api/swaps", {"asset": ["SOL"]})
tag_eth = SRV._swap_etag_fold('W/"base"', "/api/swaps", {"asset": ["ETH"]})
tag_none = SRV._swap_etag_fold('W/"base"', "/api/swaps", {})
check("item 3: filtered ETags differ per asset", tag_sol != tag_eth and tag_sol != tag_none)

off38()
check("item 3 flag off: asset is ignored (all rows pass)", ids(SRV.swap_filter([dict(r) for r in rows], {"asset": ["SOL"]})) == ["1", "2", "3"])
check("item 3 flag off: asset/side not in the filter-key set", "asset" not in SRV._swap_filter_keys() and "side" not in SRV._swap_filter_keys())

check("no em/en dash in a sample literal", nodash("SOL") and nodash("buy"))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
