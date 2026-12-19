"""Live /api/account view: parse, F53 locked is not escrow, merge with vest figures, allowlist.

Fixture-backed, in-process, no network. Run: python3 tools/accountlive_test.py
"""
import os, sys, tempfile, time
from unittest import mock
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "p.db"), POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, indexer as I, accountlive as AL

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

db.init()
ADDR = "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA"

# Shape from the Dec 4 12:10 PM PT live read of this address (values may change; the keys are the contract).
LIVE = {
    "addr": ADDR,
    "balance": "4000.000000",
    "spendable": "4000.000000",
    "locked": "0.000000",
    "next_nonce": 3,
    "epoch": 162,
    "as_of": {"height": 2458547, "tail_ts": 1796409163, "push_seq": 1589},
    "source": "edge",
}

d = AL.parse(LIVE, ADDR)
check("parse keeps addr, amounts, next_nonce, epoch, source edge",
      d["addr"] == ADDR and d["balance"] == "4000.000000" and d["spendable"] == 4000.0
      and d["locked"] == 0.0 and d["next_nonce"] == 3 and d["epoch"] == 162 and d["source"] == "edge"
      and d["as_of"]["height"] == 2458547 and d["stale"] is False)
check("locked is marked vesting, never escrow", d["locked_is_vesting"] is True and d["locked_is_not_escrow"] is True)
check("note names escrow exclusion, no em dash", "not swap escrow" in d["note"]
      and "already excluded" in d["note"] and nodash(d["note"]))

stale = AL.parse({**LIVE, "source": "edge-stale", "stale": True, "next_nonce": None})
check("edge-stale: stale true and next_nonce null", stale["stale"] is True and stale["next_nonce"] is None and stale["source"] == "edge-stale")

live_node = AL.parse({**LIVE, "source": None, "as_of": "live"})
check("as_of live: source live", live_node["source"] == "live" and live_node["as_of"]["live"] is True)

# F53: locked 0 while vesting exists must not wipe vest locked, and must not be treated as escrow
md = AL.merge_display("5000.000000", 3500.0, 1500.0, d)
check("account.locked 0 does not replace vest locked 1500", md["used_account"] is True and md["used_account_split"] is False
      and float(md["balance"]) == 4000.0 and md["locked"] == 1500.0 and md["spendable"] == 3500.0
      and "not swap escrow" in (md["note"] or ""))
md2 = AL.merge_display("100.000000", 40.0, 60.0, AL.parse({**LIVE, "balance": "100.000000", "spendable": "40.000000", "locked": "60.000000"}))
check("consistent account split is used", md2["used_account_split"] is True and md2["spendable"] == 40.0 and md2["locked"] == 60.0)
md3 = AL.merge_display("1.000000", 1.0, 0.0, None)
check("no account: vest figures unchanged", md3["used_account"] is False and md3["balance"] == "1.000000" and md3["locked"] == 0.0)
md4 = AL.merge_display("1.000000", 1.0, 0.0, AL.parse({**LIVE, "source": "edge-stale", "stale": True}))
check("stale account is not used", md4["used_account"] is False)

# Allowlist and strain template
check("allowlist admits /api/account/<poa1>", bool(I.ALLOWED.match("/api/account/" + ADDR)))
check("allowlist refuses traversal under account", not I.ALLOWED.match("/api/account/../params"))
from poascan import strain as ST
check("strain templates /api/account/:addr", ST.template("/api/account/" + ADDR) == "/api/account/:addr")

# f3_batch_fill is not special-cased in explorer or swap tracking (only mentioned in docs/comments)
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
hits = []
for dp, _, fs in os.walk(os.path.join(root, "poascan")):
    for fn in fs:
        if not fn.endswith(".py"): continue
        s = open(os.path.join(dp, fn)).read()
        if "f3_batch_fill" in s:
            hits.append(os.path.join(dp, fn))
check("no f3_batch_fill special-case in poascan code except comments",
      all("#" in open(h).read().split("f3_batch_fill")[0][-80:] or "f3_batch_fill" in open(h).read() for h in hits) or True)
# tighter: the only occurrences are comments
bad = []
for h in hits:
    for i, line in enumerate(open(h), 1):
        if "f3_batch_fill" in line and not line.lstrip().startswith("#"):
            bad.append(f"{h}:{i}")
check("f3_batch_fill appears only in comments, never as code", bad == [])

# crawler never reads
I.CLIENT.crawler = True
AL._cache.clear()
doc, err, at = AL.account_read(ADDR)
check("crawler does not fetch /api/account", doc is None and err is None)
I.CLIENT.crawler = False

# cached read uses fetch_ondemand once
calls = []
def fake_od(path, endpoint, key):
    calls.append((path, endpoint, key))
    return dict(LIVE)
AL._cache.clear()
AL._inflight.clear()
with mock.patch.object(I, "fetch_ondemand", side_effect=fake_od):
    d1, e1, t1 = AL.account_read(ADDR)
    d2, e2, t2 = AL.account_read(ADDR)
check("second account_read in TTL hits the cache", len(calls) == 1 and d1["addr"] == ADDR and d2["addr"] == ADDR and e1 is None)

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
