#!/usr/bin/env python3
"""1.26.439: spendable_est matches /api/hosted/me (balance less locked), so spendable_est + locked_est = balance.
Before, spendable_est was the held rewards less locked, so POA that left outside the rewards (a transfer out, a swap,
a fee) stayed counted: an Agent 30,191 POA under its reward sum read 30,191 too much spendable."""
import os, sys, tempfile, time
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, analytics as A, segments as SG, server as S, agentapi as AG, addrlight as AL, views as V
db.init()
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)

check("helper: balance less locked", abs(A.spendable_of(970000.0, 60000.0 + 30191.0, 910000.0) - 60000.0) < 1e-9)
check("helper: kept as held while behind", A.spendable_of(2000000.0, 60000.0, 940000.0, True) == 60000.0)
check("helper: kept with no balance", A.spendable_of(None, 60000.0, 940000.0) == 60000.0)
check("helper: never below 0", A.spendable_of(100.0, 5.0, 900.0) == 0.0)

NOW = int(time.time()); P = 21600; seg = SG.CURRENT
a = "poa15VA8Smq8kAt8jzx9N9B4cp11zj4QZ2cQv2oMtYmey8em"
t15 = NOW - 600   # E15 closed 10 min ago: nothing due, POAScan is current
closes = [dict(epoch=k, ts=t15 - (15 - k) * P, rewards={}, basis={}) for k in range(16)]
closes[6]["rewards"] = {a: "1000000"}
db.put_blob(SG.blob_kind(seg), closes)
db.put_blob("params", {"auto_epoch_seconds": P, "vesting_epochs": 100})
db.put_blob("status", {"epochs_closed": 16, "supply": "1", "txs": 1})
BAL = 1000000 - 30191.0   # 30,191 POA sent out after the rewards
db.write("INSERT INTO accounts(addr, balance, balance_s, last_seen, first_seen, api_ts) VALUES(?,?,?,?,?,?)", (a, BAL, f"{BAL:.6f}", NOW - 60, NOW - 9 * P, NOW - 60))
A._cache.clear()

sp0, lk0 = A.vest_split({SG.gkey(6, seg): 1000000.0}, A.open_gkey())
r = S.api("/api/address/" + a, {})[0]
check(f"API: locked_est unchanged ({r['locked_est']} vs {lk0})", abs(r["locked_est"] - lk0) < 1e-3)
check(f"API: spendable_est = balance - locked_est ({r['spendable_est']})", abs(r["spendable_est"] - (BAL - lk0)) < 1e-3)
check("API: spendable_est + locked_est = balance", abs(r["spendable_est"] + r["locked_est"] - float(r["balance"])) < 1e-3)
check("API: the 30,191 overcount is gone", abs((sp0 - r["spendable_est"]) - 30191.0) < 1e-3)
m = AG.t_address({"address": a, "tx_limit": 0})
check("MCP get_address: spendable_est + locked_est = balance", abs(m["spendable_est"] + m["locked_est"] - m["balance"]) < 1e-3)
A._cache.clear()
lt = AL.payload(a)
check(f"light payload: spendable_est + locked_est = balance ({lt and lt.get('spendable_est')})",
      lt and lt["spendable_est"] is not None and abs(lt["spendable_est"] + lt["locked_est"] - float(lt["balance"])) < 1e-3)
html = V.address(a); html = html if isinstance(html, str) else str(html)
check("page renders", "Spendable" in html)
# The balance predates a held close that paid this address (the agent list not yet refreshed after a close):
# the balance does not hold that close, so the held split is kept until a newer balance is read.
closes.append(dict(epoch=16, ts=NOW - 30, rewards={a: "50000"}, basis={})); db.put_blob(SG.blob_kind(seg), closes)
db.put_blob("status", {"epochs_closed": 17, "supply": "1", "txs": 1})
db.write("UPDATE accounts SET api_ts=?, last_seen=? WHERE addr=?", (NOW - 300, NOW - 300, a)); A._cache.clear()
rb2 = {SG.gkey(6, seg): 1000000.0, SG.gkey(16, seg): 50000.0}
sp2, lk2 = A.vest_split(rb2, A.open_gkey())
check("helper: balance older than a close that paid it keeps the held split", A.spendable_of(BAL, sp2, lk2, False, NOW - 300, rb2) == sp2)
check("helper: a close that did not pay it does not hold the fix back", abs(A.spendable_of(BAL, sp2, lk2, False, NOW - 300, {SG.gkey(6, seg): 1000000.0}) - (BAL - lk2)) < 1e-6)
check("helper: a balance read after that close is used", abs(A.spendable_of(BAL, sp2, lk2, False, NOW, rb2) - (BAL - lk2)) < 1e-6)
# The agent list row's api_ts is the Agent's own ts, not when POAScan read the balance (last_seen): a fresh read after
# the close is used even when api_ts is older than the close (MCP and the light copy).
db.write("UPDATE accounts SET api_ts=?, last_seen=? WHERE addr=?", (NOW - 9000, NOW, a)); A._cache.clear()
m = AG.t_address({"address": a, "tx_limit": 0})
check("MCP: balance read after the close (last_seen) is used though api_ts is older", abs(m["spendable_est"] + m["locked_est"] - m["balance"]) < 1e-3)
lt = AL.payload(a)
check("light: balance read after the close (last_seen) is used though api_ts is older", abs(lt["spendable_est"] + lt["locked_est"] - float(lt["balance"])) < 1e-3)
print("FAILED: %d" % len(fails) if fails else "all ok"); sys.exit(1 if fails else 0)
