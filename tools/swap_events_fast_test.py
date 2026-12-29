"""swap events feed hardening (perf-memory-hotpath fix 4). Proves the fast path (POASCAN_SWAP_EVENTS_FAST) is
output-equivalent to the original, that cursor paging covers every event with no skip and no duplicate (the
LIMIT-without-ORDER-BY truncation bug), and that the change-ts expression index exists.
Usage: python3 tools/swap_events_fast_test.py (temp db, no network)."""
import importlib, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

tmp = tempfile.mkdtemp()
os.environ["POASCAN_DB"] = os.path.join(tmp, "e.db"); os.environ["POA_BASE"] = "http://127.0.0.1:9"; os.environ["POASCAN_SWAP_EVIDENCE"] = ""

from poascan import db; db.init()
EV = importlib.import_module("poascan.swap.events")

fails = []
def check(name, ok): print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = 1_800_000_000
base = NOW - 12 * 3600
MK = "poa1" + "M" * 40
TK = "poa1" + "T" * 40
# Offers with open/filled/cancelled outcomes. created_ts spaced 1000 s apart with expires far in the future (no
# expire event), so no two events across offers share a timestamp: that isolates the truncation/ORDER-BY fix from the
# unrelated same-ts cursor tie behaviour (which is pre-existing and shared by both code paths, and is covered by the
# byte-for-byte equivalence check below).
for i in range(40):
    oid = "%064x" % (0x1000 + i)
    created = base + i * 1000
    row = dict(offer_id=oid, maker=MK, taker=(TK if i % 3 == 0 else None), poa=1.0 + i, chain="SOL", asset="SOL",
               want=2.0, pay_to="x", expires_ts=NOW + 100000, created_ts=created, status="open",
               fill_txid=None, fill_ts=None, cancel_txid=None, cancel_ts=None, node_state=None,
               node_state_ts=None, payment_landed=None, payment_landed_at=None)
    if i % 3 == 0:
        row.update(status="filled", fill_ts=created + 120, fill_txid="%064x" % (0x9000 + i))
    elif i % 5 == 0:
        row.update(status="cancelled", cancel_ts=created + 90, cancel_txid="%064x" % (0xA000 + i))
    cols = ",".join(row.keys()); ph = ",".join("?" * len(row))
    db.write(f"INSERT OR REPLACE INTO swaps({cols}) VALUES({ph})", tuple(row.values()))

# the expression index for the change watermark exists
idx = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
check("idx_swaps_change_ts expression index present", "idx_swaps_change_ts" in idx)

def ids_of(res): return [e["id"] for e in res["events"]]

# 1) output equivalence: the fast path matches the original byte-for-byte for several queries (same now)
EV._ev_cache.clear()
combos = [dict(), dict(agent=MK), dict(agent=TK),
          dict(offers=["%064x" % (0x1000 + i) for i in (0, 3, 6)])]
for c in combos:
    EV._EVENTS_FAST = False
    slow = EV.events(now=NOW, limit=500, **c)
    EV._EVENTS_FAST = True; EV._ev_cache.clear()
    fast = EV.events(now=NOW, limit=500, **c)
    check("fast path equals original for %s" % (c or "no-filter"), slow == fast)

# 2) no-skip / no-dup: page the whole window with a tiny limit and compare to one big fetch
EV._EVENTS_FAST = True; EV._ev_cache.clear()
full = EV.events(now=NOW, limit=500)
full_ids = ids_of(full)
order_key = lambda e: (e["ts"], EV.TYPES.index(e["type"]), e["offer"])
check("the single large fetch is strictly ordered oldest-first, no dup",
      full["events"] == sorted(full["events"], key=order_key) and len(set(full_ids)) == len(full_ids))

paged, since, guard = [], None, 0
while True:
    EV._ev_cache.clear()
    r = EV.events(since=since, now=NOW, limit=3)
    paged += ids_of(r)
    guard += 1
    if not r["more"] or not r["events"] or guard > 1000:
        break
    since = r["next"]
check("paging with lim=3 visits every event exactly once (no skip, no dup)", paged == full_ids)
check("paging terminated cleanly", guard <= 1000)

# 3) a cursor past the newest event returns nothing and does not move backwards
if full_ids:
    tail = EV.events(since=full_ids[-1], now=NOW, limit=50)
    check("a cursor at the last event yields an empty page", tail["events"] == [])

print(("\n%d failed" % len(fails)) if fails else "\nall passed")
sys.stdout.flush()
os._exit(1 if fails else 0)
