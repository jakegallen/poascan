#!/usr/bin/env python3
"""Agent page Locked tooltip (vest_note / LOCKED_NOTE) and Spendable display when Balance is missing.

Fixture-backed, in-process, no network. Run: python3 tools/ui_locked_note_test.py
"""
import os, re, sys, tempfile, time
from unittest import mock
os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "p.db"), POASCAN_INDEXER="0", POASCAN_HTML_CACHE="1",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, analytics as A, segments as SG, accountlive as ALV, views as V

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)

DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

db.init()
NOW = int(time.time())
ADDR = "poa1GdA8AZaWVRSJQsPKe8u4ieKArwoAdquEBvrZ6caiNRpf"
OTHER = "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA"
db.put_blob("params", {"auto_epoch_seconds": 21600, "vesting_epochs": 100})
db.put_blob("status", {"epochs_closed": 10, "supply": "100000", "txs": 10})
# Seed one transfer tx so the address is known in the archive without an accounts row or mining rewards.
db.write(
    "INSERT INTO txs(id, type, from_addr, to_addr, amount, ts, segment) VALUES(?,?,?,?,?,?,?)",
    ("a" * 64, "transfer", OTHER, ADDR, "5009.6", NOW - 300, SG.CURRENT),
)
A._cache.clear()

def stat_cards(html):
    m = re.search(r'<div class="stats eight">(.*?)</div><nav', html, re.S)
    assert m, "stats eight block not found"
    raw = re.findall(r'<div class="stat"><div class="sl">(.*?)</div><div class="sv[^"]*">(.*?)</div></div>', m.group(1), re.S)
    names = ("Balance", "Total rewards", "Spendable", "Locked")
    assert len(raw) == 4, f"expected 4 stat cards, got {len(raw)}"
    return dict(zip(names, raw))

# Case 1: Live explorer read failed AND live /api/account failed (no balance, no live split).
# Balance is placeholder, Spendable must also be placeholder (never misleading 0), Locked carries tooltip with no sub-line.
ALV._cache.clear()
with mock.patch.object(V, "address_read", return_value=(None, "timeout", None)), \
     mock.patch.object(ALV, "account_read", return_value=(None, "timeout", None)):
    html1 = V.address(ADDR)
    html1 = html1 if isinstance(html1, str) else str(html1)

c1 = stat_cards(html1)
check("case 1: four stat cards rendered", len(c1) == 4)
check("case 1: Balance is placeholder", c1["Balance"][1] == "···")
check("case 1: Spendable is placeholder (not 0)", c1["Spendable"][1] == "···")
check("case 1: Locked has LOCKED_NOTE tooltip on label",
      'title="' in c1["Locked"][0] and "Locked is vesting rewards, not swap escrow" in c1["Locked"][0])
check("case 1: Locked tooltip has no raw HTML tags", "&lt;b&gt;" not in c1["Locked"][0] and "<b>" not in c1["Locked"][0])
check("case 1: no stat sub-line added", 'class="ss"' not in html1 and 'class="asof"' not in html1)
check("case 1: no em or en dashes in Locked tooltip", nodash(c1["Locked"][0]))

# Case 2: Live explorer read failed, /api/account returned balance=None with live spendable=5009.6 and locked=0.0.
# Balance stays placeholder, Spendable must render the real live spendable (5.01K / 5,009.6), never 0.
LIVE_PARTIAL = ALV.parse({
    "addr": ADDR,
    "balance": None,
    "spendable": "5009.600000",
    "locked": "0.000000",
    "source": "edge",
    "as_of": {"height": 2500000, "tail_ts": NOW - 30, "push_seq": 10},
}, ADDR)
with mock.patch.object(V, "address_read", return_value=(None, "timeout", None)), \
     mock.patch.object(ALV, "account_read", return_value=(LIVE_PARTIAL, None, NOW)):
    html2 = V.address(ADDR)
    html2 = html2 if isinstance(html2, str) else str(html2)

c2 = stat_cards(html2)
check("case 2: Balance stays placeholder when account balance is null", c2["Balance"][1] == "···")
check("case 2: Spendable shows live 5009.6 (5.01K) instead of 0",
      "5,009.6" in c2["Spendable"][1] or "5.01K" in c2["Spendable"][1])
check("case 2: Locked shows LOCKED_NOTE tooltip",
      "Locked is vesting rewards, not swap escrow" in c2["Locked"][0])

# Case 3: Live explorer read failed, /api/account returned full live balance + spendable + locked.
LIVE_FULL = ALV.parse({
    "addr": ADDR,
    "balance": "5009.600000",
    "spendable": "5009.600000",
    "locked": "0.000000",
    "source": "edge",
    "as_of": {"height": 2500000, "tail_ts": NOW - 30, "push_seq": 10},
}, ADDR)
with mock.patch.object(V, "address_read", return_value=(None, "timeout", None)), \
     mock.patch.object(ALV, "account_read", return_value=(LIVE_FULL, None, NOW)):
    html3 = V.address(ADDR)
    html3 = html3 if isinstance(html3, str) else str(html3)

c3 = stat_cards(html3)
check("case 3: Balance shows live 5009.6", "5,009.6" in c3["Balance"][1] or "5.01K" in c3["Balance"][1])
check("case 3: Spendable shows live 5009.6", "5,009.6" in c3["Spendable"][1] or "5.01K" in c3["Spendable"][1])
check("case 3: Locked tooltip has LOCKED_NOTE without stale vest-derived prefix",
      "Locked is vesting rewards, not swap escrow" in c3["Locked"][0]
      and "Derived from per-epoch rewards" not in c3["Locked"][0])

# Case 4: Stored accounts row with balance differing from reward sum (no live /api/account).
# Locked tooltip stays plain text (no <b> tags) and includes both LOCKED_NOTE and balance-differs explanation.
db.write(
    "INSERT INTO accounts(addr, balance, balance_s, last_seen, first_seen) VALUES(?,?,?,?,?)",
    (ADDR, 5009.6, "5009.600000", NOW - 60, NOW - 600),
)
A._cache.clear()
with mock.patch.object(V, "address_read", return_value=(None, None, None)), \
     mock.patch.object(ALV, "account_read", return_value=(None, None, None)):
    html4 = V.address(ADDR)
    html4 = html4 if isinstance(html4, str) else str(html4)

c4 = stat_cards(html4)
check("case 4: Spendable shows stored balance when accounts row present",
      "5,009.6" in c4["Spendable"][1] or "5.01K" in c4["Spendable"][1])
check("case 4: Locked tooltip includes LOCKED_NOTE and plain-text diff note without <b>",
      "Locked is vesting rewards, not swap escrow" in c4["Locked"][0]
      and "Balance differs from reward sum" in c4["Locked"][0]
      and "&lt;b&gt;" not in c4["Locked"][0] and "<b>" not in c4["Locked"][0])

print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
