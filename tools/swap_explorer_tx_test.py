"""WS25 swap v2 status polish: the bounded, cached minepoa GET /api/explorer/tx/<id> host read
(poascan.swap.host_poascan.swap_explorer_tx, POASCAN_SWAP_V2, off by default).

Drives the real host hook with indexer.fetch stubbed, so the allowlist, the cache TTL, the LRU bound, the
negative-cache on a 404 and the last-good-copy on a transient failure are all exercised without network or a real
upstream. Temp database, no network. Usage: python3 tools/swap_explorer_tx_test.py"""
import os
import sys
import tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "xtx.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import db
db.init()
from poascan import indexer as I
import poascan.swap.host as H
import poascan.swap.host_poascan as HP

OID = "a" * 64

# ---------------- indexer allowlist: the explorer tx path is allowlisted, bad ids are not ----------------
check("ALLOWED matches /api/explorer/tx/<64 hex>", bool(I.ALLOWED.match("/api/explorer/tx/" + OID)))
check("ALLOWED rejects a short id", not I.ALLOWED.match("/api/explorer/tx/" + "a" * 63))
check("ALLOWED rejects a non-hex id", not I.ALLOWED.match("/api/explorer/tx/" + "g" * 64))

# ---------------- stub indexer.fetch to control each outcome ----------------
calls = []
_result = {"mode": "ok"}
DETAIL = {"id": OID, "type": "swap-offer", "final": True, "body": {"v": 2, "release": "attested"}}
def fake_fetch(path, timeout=None, endpoint=None, cond=False, soft=False, **k):
    calls.append((path, endpoint, soft))
    m = _result["mode"]
    if m == "ok":
        return dict(DETAIL)
    if m == "notmod":
        return I.NOT_MODIFIED
    if m == "missing":
        raise I.Missing("not found")
    if m == "busy":
        raise I.Busy("HTTP 503", 30)
    raise RuntimeError("boom")
I.fetch = fake_fetch

HP._EXPLORER_TX.clear()

# good read: returns the detail, soft, correct path and endpoint key
_result["mode"] = "ok"
d = H.swap_explorer_tx(OID)
check("good read: returns the tx detail", d == DETAIL)
check("good read: soft single-id read on the explorer path", calls[-1][0] == "/api/explorer/tx/" + OID and calls[-1][2] is True)
check("good read: its own endpoint backoff key", calls[-1][1] == HP.EXPLORER_TX_EP)
n = len(calls)
check("good read: a second call within TTL is served from cache (no fetch)", H.swap_explorer_tx(OID) == DETAIL and len(calls) == n)

# uppercase id maps to the same cached lowercase entry (ids are normalized), still no fetch
check("uppercase id normalized to the cached entry (no fetch)", H.swap_explorer_tx(OID.upper()) == DETAIL and len(calls) == n)

# NOT_MODIFIED: keep the last good copy
HP._EXPLORER_TX.clear(); calls.clear()
_result["mode"] = "ok"; H.swap_explorer_tx(OID)
HP._EXPLORER_TX[OID] = (0, DETAIL)   # force a stale entry so the next call refetches
_result["mode"] = "notmod"
check("304: returns the last good copy", H.swap_explorer_tx(OID) == DETAIL)

# Missing (404): negative-cache None, and a repeat within TTL does not refetch
HP._EXPLORER_TX.clear(); calls.clear()
_result["mode"] = "missing"
check("404: reads None", H.swap_explorer_tx(OID) is None)
check("404: negative-cached, no refetch within the window", H.swap_explorer_tx(OID) is None and len(calls) == 1)

# transient failure (Busy): last good copy if any, else None
HP._EXPLORER_TX.clear(); calls.clear()
_result["mode"] = "busy"
check("503 with no prior copy: reads None", H.swap_explorer_tx(OID) is None)
HP._EXPLORER_TX[OID] = (0, DETAIL)   # a stale good copy exists
check("503 with a prior copy: keeps the last good copy", H.swap_explorer_tx(OID) == DETAIL)

# any other exception is swallowed to None (never raises)
HP._EXPLORER_TX.clear(); calls.clear()
_result["mode"] = "err"
try:
    r = H.swap_explorer_tx(OID)
    check("an unexpected error is swallowed (never raises), reads None", r is None)
except Exception:
    check("an unexpected error is swallowed (never raises), reads None", False)

# bad ids are refused before any fetch
HP._EXPLORER_TX.clear(); calls.clear()
_result["mode"] = "ok"
check("short id refused before any fetch", H.swap_explorer_tx("a" * 63) is None and not calls)
check("non-hex id refused before any fetch", H.swap_explorer_tx("g" * 64) is None and not calls)
check("traversal id refused before any fetch", H.swap_explorer_tx("../etc/passwd") is None and not calls)
check("non-string id refused before any fetch", H.swap_explorer_tx(None) is None and not calls)

# flag off: no read at all
os.environ.pop("POASCAN_SWAP_V2", None)
HP._EXPLORER_TX.clear(); calls.clear()
check("flag off: no fetch, reads None", H.swap_explorer_tx(OID) is None and not calls)
os.environ["POASCAN_SWAP_V2"] = "1"

# ---------------- cache is LRU-bounded: evicts the oldest id, never a full flush ----------------
HP._EXPLORER_TX.clear()
MAX = HP._EXPLORER_TX_MAX
ids = ["%064x" % i for i in range(MAX + 5)]
for i, t in enumerate(ids):
    HP._explorer_tx_store(t, 1000 + i, {"id": t})
check("cache bounded at the max", len(HP._EXPLORER_TX) == MAX)
check("the oldest five ids were evicted", all(t not in HP._EXPLORER_TX for t in ids[:5]))
check("a middle id survives (not a full flush)", ids[len(ids) // 2] in HP._EXPLORER_TX)
check("the newest id is present", ids[-1] in HP._EXPLORER_TX)
# a not-found (None) copy is cacheable too, and bounded the same way
HP._EXPLORER_TX.clear()
HP._explorer_tx_store(OID, 1000, None)
check("a negative (not-found) copy is stored", OID in HP._EXPLORER_TX and HP._EXPLORER_TX[OID][1] is None)
HP._EXPLORER_TX.clear()

# ---------------- cache-peek predicate (budget: a hit is free) ----------------
os.environ["POASCAN_SWAP_V2"] = "1"
HP._EXPLORER_TX.clear(); calls.clear(); _result["mode"] = "ok"
check("peek: not cached before any read", HP.swap_explorer_tx_cached(OID) is False)
H.swap_explorer_tx(OID)
check("peek: cached after a read", HP.swap_explorer_tx_cached(OID) is True)
check("peek: bad id reads False", HP.swap_explorer_tx_cached("zzz") is False)
HP._EXPLORER_TX.clear()
os.environ.pop("POASCAN_SWAP_V2", None)

# ---------------- node per-offer read GET /api/swaps/<id>: same bounded/cached contract ----------------
os.environ["POASCAN_SWAP_V2"] = "1"
NODE_BODY = {"offer_id": OID, "state": "filled", "fill_txids": [OID], "maker": "poa1m", "expires_ts": 1, "as_of": 2, "checkpoint_height": 3, "stale_age_s": 4}
ncalls = []
_nmode = {"mode": "ok"}
def fake_node_fetch(path, timeout=None, endpoint=None, cond=False, soft=False, **k):
    ncalls.append((path, endpoint, soft))
    m = _nmode["mode"]
    if m == "ok": return dict(NODE_BODY)
    if m == "missing": raise I.Missing("not found")
    if m == "busy": raise I.Busy("HTTP 503", 30)
    return I.NOT_MODIFIED
_base_fetch = fake_fetch
def router(path, **k):   # swap_node_offer and swap_explorer_tx share indexer.fetch; route by path
    if path.startswith("/api/swaps/"):
        return fake_node_fetch(path, **k)
    return _base_fetch(path, **k)
I.fetch = router

HP._NODE_OFFER.clear()
_nmode["mode"] = "ok"
nb = H.swap_node_offer(OID)
check("node read: returns the per-offer body", nb == NODE_BODY)
check("node read: soft read on /api/swaps/<id> with its own endpoint key", ncalls[-1][0] == "/api/swaps/" + OID and ncalls[-1][2] is True and ncalls[-1][1] == HP.NODE_OFFER_EP)
nn = len(ncalls)
check("node read: a second call within TTL is cached (no fetch)", H.swap_node_offer(OID) == NODE_BODY and len(ncalls) == nn)
check("node peek: cached is True", HP.swap_node_offer_cached(OID) is True)
HP._NODE_OFFER.clear(); ncalls.clear(); _nmode["mode"] = "missing"
check("node read: 404 reads None and is negative-cached", H.swap_node_offer(OID) is None and H.swap_node_offer(OID) is None and len(ncalls) == 1)
HP._NODE_OFFER.clear(); ncalls.clear(); _nmode["mode"] = "busy"
check("node read: 503 with no prior copy reads None", H.swap_node_offer(OID) is None)
HP._NODE_OFFER[OID] = (0, NODE_BODY)
check("node read: 503 keeps the last good copy", H.swap_node_offer(OID) == NODE_BODY)
HP._NODE_OFFER.clear(); ncalls.clear()
check("node read: bad id refused before any fetch", H.swap_node_offer("a" * 63) is None and not ncalls)
os.environ.pop("POASCAN_SWAP_V2", None)
check("node read: flag off reads None", H.swap_node_offer(OID) is None)
os.environ["POASCAN_SWAP_V2"] = "1"
HP._NODE_OFFER.clear()
for i in range(HP._NODE_OFFER_MAX + 3):
    HP._node_offer_store("%064x" % i, 1000 + i, {"n": i})
check("node cache bounded at the max", len(HP._NODE_OFFER) == HP._NODE_OFFER_MAX)
HP._NODE_OFFER.clear()
os.environ.pop("POASCAN_SWAP_V2", None)

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
