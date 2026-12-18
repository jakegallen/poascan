"""Swap v2 reservation intents, the REAL host read through indexer.fetch (docs/specs/emblem-build-proposal.md
workstream 9 S11.3, POASCAN_SWAP_V2, off by default).

The sibling reservation test stubs H.swap_v2_intents, so it never exercised indexer.ALLOWED and a missing allowlist
entry left S11.3 a no-op with the flag on. This test drives the real host.swap_v2_intents through the real
indexer.fetch with only the network opener stubbed, so a valid GET /api/swap-v2-intents/<id> reaches the opener (ALLOWED
matches) and a bad id is refused before any read. Temp database, no network. Usage: python3 tools/swap_v2_intents_fetch_test.py"""
import json
import os
import sys
import tempfile

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "v2i.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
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
from poascan import swapv2 as V2

# ---------------- indexer allowlist (the gap S11.3 slipped through) ----------------
OID = "a" * 64
check("ALLOWED matches /api/swap-v2-intents/<64 hex>", bool(I.ALLOWED.match("/api/swap-v2-intents/" + OID)))
check("ALLOWED rejects a short id", not I.ALLOWED.match("/api/swap-v2-intents/" + "a" * 63))
check("ALLOWED rejects a non-hex id", not I.ALLOWED.match("/api/swap-v2-intents/" + "g" * 64))
check("ALLOWED rejects a traversal id", not I.ALLOWED.match("/api/swap-v2-intents/../etc/passwd"))

# ---------------- real host read through indexer.fetch, opener stubbed ----------------
SENT = []
class _R:
    def __init__(s, body, h): s.b, s.headers = body, h
    def read(s): return s.b
    def __enter__(s): return s
    def __exit__(s, *a): return False

BODY = [json.dumps([{"state": "reserved", "ref": "r1", "created": 100, "ttl_s": 300}]).encode()]
def _open(req, timeout=None):
    SENT.append(req.full_url)
    return _R(BODY[0], {})
I._NOREDIR.open = _open   # swap_v2_intents is a soft read: it goes through _NOREDIR.open, not urlopen

H._V2_INTENTS.clear()
rows = H.swap_v2_intents(OID)
check("valid id: opener reached (ALLOWED passed), swap-v2-intents path", len(SENT) == 1 and SENT[-1].endswith("/api/swap-v2-intents/" + OID))
check("valid id: rows parsed from the opener body", rows == [{"state": "reserved", "ref": "r1", "created": 100, "ttl_s": 300}])
check("valid id: a good read is cached (no second opener call)", H.swap_v2_intents(OID) == rows and len(SENT) == 1)

# a bad id must be refused in the host before any read reaches the opener
n = len(SENT)
check("bad id (traversal) refused before any read", H.swap_v2_intents("../etc/passwd") is None and len(SENT) == n)
check("bad id (short) refused before any read", H.swap_v2_intents("a" * 63) is None and len(SENT) == n)
check("bad id (uppercase) refused before any read", H.swap_v2_intents("A" * 64) is None and len(SENT) == n)
check("non-string id refused before any read", H.swap_v2_intents(None) is None and len(SENT) == n)

# flag off: no read at all
os.environ.pop("POASCAN_SWAP_V2", None)
n = len(SENT)
check("flag off: no read, returns None", H.swap_v2_intents(OID) is None and len(SENT) == n)

# ---------------- nice-to-have 5: the cache evicts the OLDEST offer, it does not flush the whole thing ----------------
import poascan.swap.host_poascan as HP
HP._V2_INTENTS.clear()
MAX = HP._V2_INTENTS_MAX
ids = ["%064x" % i for i in range(MAX + 5)]   # five more than the bound
for i, oid in enumerate(ids):
    HP._v2_intents_store(oid, 1000 + i, [{"ref": oid}])
check("cache is bounded, never grows past the max", len(HP._V2_INTENTS) == MAX)
check("the oldest five offers were evicted", all(o not in HP._V2_INTENTS for o in ids[:5]))
check("a middle offer survives (not a full flush)", ids[len(ids) // 2] in HP._V2_INTENTS)
check("the newest offer is present", ids[-1] in HP._V2_INTENTS and HP._V2_INTENTS[ids[-1]][1] == [{"ref": ids[-1]}])
# re-storing a would-be-evicted-soon offer moves it to the most-recent end, so it survives the next evictions
survivor = ids[6]   # would be near the old end after the above
HP._v2_intents_store(survivor, 9999, [{"ref": survivor, "fresh": 1}])
for j in range(3):
    HP._v2_intents_store("f%063x" % j, 10000 + j, [{"ref": "flood"}])
check("re-stored offer kept (recency bump, not evicted by a flood)", survivor in HP._V2_INTENTS)
check("cache still bounded after the flood", len(HP._V2_INTENTS) == MAX)
HP._V2_INTENTS.clear()

# ---------------- nice-to-have: a cache READ also bumps recency (LRU on read, not only on store) ----------------
import time as _t
os.environ["POASCAN_SWAP_V2"] = "1"
HP._V2_INTENTS.clear()
base = _t.time()                                   # fresh timestamps so the read is a within-TTL cache hit, not a fetch
read_ids = ["%064x" % (0xbb00 + i) for i in range(MAX)]
for oid in read_ids:
    HP._v2_intents_store(oid, base, [{"ref": oid}])   # oldest-stored first
oldest = read_ids[0]
sent_before = len(SENT)
got = H.swap_v2_intents(oldest)                    # a within-TTL hit: must move the offer to the most-recent end
check("read hit served from cache (no opener call)", got == [{"ref": oldest}] and len(SENT) == sent_before)
HP._v2_intents_store("%064x" % 0xcc00, base, [{"ref": "new"}])   # a NEW id, cache full: one eviction of the current oldest
check("read bumps recency: the just-read offer survives the next eviction", oldest in HP._V2_INTENTS)
check("the now-oldest UNREAD offer was evicted instead", read_ids[1] not in HP._V2_INTENTS)
HP._V2_INTENTS.clear()
os.environ.pop("POASCAN_SWAP_V2", None)

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
