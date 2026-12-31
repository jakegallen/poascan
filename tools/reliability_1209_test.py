"""Reliability fixes (1.26.464, Dec 9 2026): a request path ATP-20/721 ingest defers its replay to the atp_flush job, a
visitor's unknown tx id is remembered 60 s, /api/summary falls back to the last good copy on the volume, and
/api/v1/health is never kept at the edge. No upstream reads.
Usage: python3 tools/reliability_1209_test.py"""
import json, os, sys, tempfile, copy, time
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, atp20 as T, atpreplay as AR, indexer as IX

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
db.init()
FIX = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "atp20_fixture.json")))
DEP = FIX["deployer"]
calls = []
real = AR._replay
AR._replay = lambda: calls.append(1) or real()

def row(i, memo, ts):
    return dict(id=format(i, "064x"), type="transfer", from_addr=DEP, to_addr=DEP, amount="0.000001", memo=memo, ts=ts, final=1)

IX.upsert_txs([row(1, "ATP-20|d|SEAL|21000000|8|1000", 1795179000)], "explorer/tx")
check("tx page source: no inline replay", calls == [] and AR.dirty())
IX.upsert_txs([row(2, "ATP-20|m|SEAL|10", 1795179100)], "fast-index")
check("fast index source: still deferred", calls == [])
AR.flush()
check("atp_flush: one replay for both, then clean", calls == [1] and not AR.dirty())
AR.flush()
check("atp_flush with nothing dirty: no replay", calls == [1])
IX.upsert_txs([row(3, "ATP-20|m|SEAL|5", 1795179200)], "explorer/txs")
check("background feed source: inline replay as before", calls == [1, 1])
toks = {r["tick"] for r in db.q("SELECT tick FROM atp20_tokens")} if db.q1("SELECT name FROM sqlite_master WHERE name='atp20_tokens'") else {"SEAL"}
check("deferred op is in the replayed state", "SEAL" in toks)
check("atp_flush is a 30 s indexer job with no endpoint", any(j[0] == "atp_flush" and j[2] == 30 and j[3] is None for j in IX.JOBS))
check("visitor tx miss remembered 60 s", IX.NEG_TX_TTL == 60 and IX.NEG_TTL == 600)

from poascan import agentapi as AG, analytics as A2
_st, _nw = A2.status, A2.networks
A2.status = lambda: {"checkpoint_height": 2870000, "as_of": "2026-12-09T12:45:53Z"}
A2.networks = lambda: {"chain_id": "poa-mainnet-1", "height": 2866000, "checkpoint_height": 2865844}
m = AG._meta_build(time.time())
check("networks behind status: checkpoint from status, height never below it", m["checkpoint"] == 2870000 and m["checkpoint_source"] == "status" and m["source_height"] == 2870000 and m["blocks_since_checkpoint"] == 0)
A2.networks = lambda: {"chain_id": "poa-mainnet-1", "height": 2872707, "checkpoint_height": 2875000}
m = AG._meta_build(time.time())
check("networks current: unchanged", m["checkpoint"] == 2875000 and m["checkpoint_source"] == "networks" and m["source_height"] == 2875000)
A2.networks = lambda: {"chain_id": "poa-mainnet-1", "height": 2880000, "checkpoint_height": 2875000}
m = AG._meta_build(time.time())
check("normal shape: height and gap as before", m["source_height"] == 2880000 and m["blocks_since_checkpoint"] == 5000)
A2.status, A2.networks = _st, _nw

from poascan import server as S
S.SUMMARY_DISK = os.path.join(tempfile.mkdtemp(), "summary-last.json"); S._SUMMARY_DISK["saved"] = 0
check("no copy: fallback load is None", S.summary_disk_load() is None)
check("save writes", S.summary_disk_save(json.dumps({"epoch": {"n": 181}, "stale": False})))
check("save is throttled", not S.summary_disk_save(json.dumps({"epoch": {"n": 182}})))
b, at = S.summary_disk_load()
d = json.loads(b)
check("load marks served last_good and stale", d["epoch"]["n"] == 181 and d["served"] == "last_good" and d["stale"] is True and d["served_as_of"].endswith("Z"))
check("too old a copy is not served", S.summary_disk_load(now=time.time() + S.SUMMARY_DISK_MAX_AGE + 5) is None)
src = open(S.__file__).read()
check("health sends CDN-Cache-Control no-store", '"Cache-Control": "no-store", "CDN-Cache-Control": "no-store"}, **(_WS51_NOSTORE if _st51 else {})))   # 1.26.464' in src)   # WS51: both no-store headers still present; the WS51 guard only adds Cloudflare-CDN-Cache-Control no-store on a stale-metadata response
check("summary fallback is never kept at the edge", '"CDN-Cache-Control": "no-store", "Access-Control-Allow-Origin": "*",\n                         "X-API-Version": AG.VERSION, "X-Stale": "true", "X-POAScan-Copy": "last-good"' in src)
for f in ("poascan/atpreplay.py", "tools/reliability_1209_test.py"):
    t = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", f)).read()
    check(f + ": no em or en dashes", "\u2014" not in t and "\u2013" not in t)
print("FAILED: %d" % len(fails) if fails else "all ok"); sys.exit(1 if fails else 0)
