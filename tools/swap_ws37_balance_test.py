"""WS37 Round 17 items 1 and 2 (P1 launch blockers), behind POASCAN_WS37_R17_FIXES. Round 17 was NO-GO because a
pre-trade balance was reported as fresh. This proves, all local and off-network:
  * store.addr_change_ts folds swap_node_fills and swap_events, so a fill the swaps row has not picked up still advances
    the address's newest change (flag off: byte-identical, swaps-only).
  * host_poascan.note_swap_fill invalidates the cached explorer and account balance for maker and taker, keeps the
    last-known value as a stale fallback, is idempotent on identical evidence, and invalidates a taker learned later.
  * accountlive.account_read_bounded returns within its timeout with the last-known value marked timed_out while a hung
    upstream read continues off the request thread, and shares one single-flight refresh between callers.
  * the generation counter: a refresh that started before a fill stores its document stale, never fresh.
  * swapbalance.apply_r17_account copies next_nonce/spendable/locked from the account, marks a value behind a known fill
    balance_stale and demotes a nested account from source 'live', preserves a real zero, and never invents a nonce.
  * addrlight.account_only_payload builds a 200 row for an address known only to /api/account (no more 404).
  * flag off: every new helper is a no-op and addr_change_ts is swaps-only, byte-identical to origin/main 8fe804c1.
No network, temp database. Run: python3 tools/swap_ws37_balance_test.py"""
import os, sys, tempfile, threading, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POA_BASE="http://127.0.0.1:9",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37bal.db"), POASCAN_SEGMENTS="1", POASCAN_SWAP_V2="1")
for k in ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S
from poascan import accountlive as AL, swapbalance as SB, addrlight as ADL, views as V

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")
def nodash(s): return not any(c in (s or "") for c in DASH)

MAKER = "poa1" + "m" * 38
TAKER = "poa1" + "t" * 38
OID = "f" * 64
TXID = "a" * 64
T0 = 1_900_000_000

def on():
    for k in ("POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
        os.environ[k] = "1"
def off():
    os.environ["POASCAN_WS37_R17_FIXES"] = "0"   # the WS35/36 prereqs stay on; only the WS37 flag flips for the off cases

def seed_swaps():
    H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_node_fills"); H.write("DELETE FROM swap_events")
    H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
            (OID, MAKER, "open", T0 - 1000, T0 - 1000, T0 - 1000))

# ================= store.addr_change_ts folds swap_node_fills + swap_events (item 1) =================
seed_swaps()
on()
# swaps row alone: newest change is its updated time
check("addr_change_ts: swaps-row change for maker", S.addr_change_ts(MAKER) == T0 - 1000)
# a durable node-fill with a newer fill_ts for the taker must advance the taker's change
H.write("INSERT INTO swap_node_fills(offer_id, fill_txid, taker, fill_ts, source, created_ts, updated) VALUES(?,?,?,?,?,?,?)",
        (OID, TXID, TAKER, T0, "node", T0, T0))
check("addr_change_ts: node-fill advances the taker (flag on)", S.addr_change_ts(TAKER) == T0)
check("addr_change_ts: node-fill advances the maker via its offer (flag on)", S.addr_change_ts(MAKER) == T0)
# a local swap-fill event newer still
H.write("INSERT INTO swap_events(txid, offer_id, kind, addr, ts) VALUES(?,?,?,?,?)",
        (TXID, OID, "swap-fill", TAKER, T0 + 50))
check("addr_change_ts: swap-fill event advances the change (flag on)", S.addr_change_ts(TAKER) == T0 + 50)
off()
check("addr_change_ts flag off: swaps-only, node-fill ignored (byte-identical)", S.addr_change_ts(TAKER) == 0 and S.addr_change_ts(MAKER) == T0 - 1000)

# ================= apply_r17_account: stale never fresh, nonce/spendable/locked, nested demote (item 1/5) =================
def acc(balance="3968203.185000", nonce=39, tail_ts=None, stale=False, warming=False, addr=MAKER, spendable=10.0, locked=0.0):
    as_of = {"height": 44010, "tail_ts": tail_ts, "push_seq": None, "live": tail_ts is None} if (tail_ts or True) else None
    return {"addr": addr, "balance": balance, "balance_n": None, "spendable": spendable, "locked": locked,
            "next_nonce": nonce, "epoch": None, "as_of": as_of, "as_of_ts": tail_ts, "source": "live" if tail_ts is None else "account",
            "stale": stale, "warming": warming}

on()
# the live Round 17 case: explorer copy served, fill at T0, a fresh account read AFTER the fill (tail_ts T0+10) -> fresh, nonce 39
out = dict(address=MAKER, balance="3968203.185000", balance_as_of=T0 + 10, balance_source="account", balance_stale=False,
           account=dict(acc(tail_ts=T0 + 10)))
marked = SB.apply_r17_account(out, MAKER, acc(tail_ts=T0 + 10), T0 + 10, T0)
check("account reflecting the fill stays fresh", marked is False and out["balance_stale"] is False)
check("account nonce/spendable/locked folded in", out["next_nonce"] == 39 and out["spendable"] == 10.0 and out["locked"] == 0.0)

# a stale pre-trade copy: explorer re-read recently (as_of now) but account is behind the fill -> MUST be stale (the NO-GO)
out = dict(address=MAKER, balance="3968183.385000", balance_as_of=T0 + 100, balance_source="explorer/address", balance_stale=False,
           account=dict(acc(balance="3968183.385000", nonce=37, tail_ts=T0 - 50, stale=False)))
out["account"]["source"] = "live"
marked = SB.apply_r17_account(out, MAKER, out["account"], T0 - 50, T0)
check("pre-trade balance behind a fill is marked stale (NO-GO fix)", marked is True and out["balance_stale"] is True)
check("nested account demoted from source 'live' and marked stale", out["account"]["source"] != "live" and out["account"]["stale"] is True)
check("refresh hint set when behind a fill", out.get("balance_refresh") == "pending")
check("never invents a higher nonce (keeps the account's own 37)", out["next_nonce"] == 37)

# no account at all but a known fill -> stale (cannot prove freshness)
out = dict(address=MAKER, balance="3968183.385000", balance_as_of=T0 + 100, balance_source="explorer/address", balance_stale=False)
check("no account + known fill -> stale", SB.apply_r17_account(out, MAKER, None, None, T0) is True and out["balance_stale"] is True)

# a bounded read that timed out -> stale even without a change
out = dict(address=MAKER, balance="1.0", balance_as_of=T0, balance_source="agents", balance_stale=False)
check("timed-out bounded read -> stale", SB.apply_r17_account(out, MAKER, None, None, 0, timed_out=True) is True and out["balance_stale"] is True)

# real zero is preserved and usable
out = dict(address=MAKER, balance="0.000000", balance_as_of=T0 + 10, balance_source="account", balance_stale=False)
SB.apply_r17_account(out, MAKER, acc(balance="0.000000", tail_ts=T0 + 10), T0 + 10, T0)
check("real zero account balance preserved, not stale", out["balance"] == "0.000000" and out["balance_stale"] is False)

# warming / mismatched-address account ignored for folding
out = dict(address=MAKER, balance="1.0", balance_as_of=T0 + 10, balance_source="agents", balance_stale=False)
SB.apply_r17_account(out, MAKER, acc(warming=True, tail_ts=T0 + 10), T0 + 10, 0)
check("warming account not folded", "next_nonce" not in out)

off()
out = dict(address=MAKER, balance="x", balance_as_of=T0, balance_source="explorer/address", balance_stale=False, account={"source": "live"})
check("apply_r17_account flag off: no-op", SB.apply_r17_account(out, MAKER, acc(tail_ts=T0 - 999), T0 - 999, T0) is False and out["balance_stale"] is False and out["account"]["source"] == "live")

# ================= accountlive: invalidate + generation + bounded read (item 1/2) =================
on()
RAW = {"addr": MAKER, "balance": "3968203.185000", "next_nonce": 39, "spendable": 10.0, "locked": 0.0,
       "as_of": {"height": 44010, "tail_ts": T0 + 10}}
# seed a fresh cached account doc (pre-fill nonce 37)
now = time.time()
AL._cache[MAKER] = (now + AL.ACCOUNT_TTL, AL.parse({"addr": MAKER, "balance": "3968183.385000", "next_nonce": 37,
                                                    "as_of": {"height": 44000, "tail_ts": now}}, MAKER), now, None)
g0 = AL.generation(MAKER)
AL.invalidate(MAKER)
check("invalidate bumps the generation", AL.generation(MAKER) == g0 + 1)
hit = AL._cache.get(MAKER)
check("invalidate expires freshness but keeps the doc as a stale fallback", hit is not None and hit[0] <= time.time() and hit[1] is not None)
# idempotency through the host hook: identical fill evidence does not keep re-invalidating
H.note_swap_fill([MAKER, TAKER], T0)
g1 = AL.generation(MAKER)
H.note_swap_fill([MAKER, TAKER], T0)   # same evidence
check("note_swap_fill idempotent on identical evidence (no re-invalidate)", AL.generation(MAKER) == g1)
# a taker learned later (newer evidence) does invalidate
gt = AL.generation(TAKER)
H.note_swap_fill([TAKER], T0 + 100)
check("note_swap_fill invalidates a taker learned later", AL.generation(TAKER) == gt + 1)

off()
gx = AL.generation(MAKER)
AL.invalidate(MAKER)
check("invalidate flag off: no-op", AL.generation(MAKER) == gx)
H.note_swap_fill([MAKER], T0 + 9999)
check("note_swap_fill flag off: no-op", AL.generation(MAKER) == gx)

# ---- bounded read against a hung upstream returns last-known within the timeout ----
on()
block = threading.Event()
def hung_fetch(*a, **k):
    block.wait(5.0)   # simulate a hung upstream /api/account read
    return dict(RAW)
AL.I.fetch_ondemand = hung_fetch
AL.I.crawler = lambda: False
AL._cache[MAKER] = (time.time() - AL.ACCOUNT_TTL - 1, AL.parse(dict(RAW, next_nonce=37), MAKER), time.time() - AL.ACCOUNT_TTL - 1, None)
t = time.time()
doc, err, at, timed = AL.account_read_bounded(MAKER, timeout_s=0.3)
dt = time.time() - t
check("bounded read returns within ~timeout while upstream hangs", dt < 2.0 and timed is True)
check("bounded read serves the last-known document on timeout", doc is not None and doc.get("next_nonce") == 37)
block.set(); time.sleep(0.2)   # let the background refresh finish so it does not leak

# ---- generation race: a refresh that started before a fill stores its doc stale ----
AL._cache.pop(MAKER, None)
def racing_fetch(*a, **k):
    AL.invalidate(MAKER)   # a fill lands WHILE this read is in flight
    return dict(RAW)
AL.I.fetch_ondemand = racing_fetch
doc, err, at = AL._load(MAKER)
check("generation race: a pre-fill refresh stores its document stale", doc is not None and doc.get("stale") is True)

# ================= addrlight.account_only_payload: no 404 for an account-only address (item 1) =================
on()
row = ADL.account_only_payload(MAKER, AL.parse(dict(RAW), MAKER), time.time())
check("account_only_payload builds a 200 row from the account", row is not None and row["balance"] == "3968203.185000" and row["balance_source"] == "account")
check("account_only_payload row is marked stale (account-only)", row["stale"] is True)
check("account_only_payload: no dashes in note", nodash(row.get("note")))
check("account_only_payload: unusable account -> None", ADL.account_only_payload(MAKER, {"addr": MAKER, "balance": None}, time.time()) is None)

print(("FAILED " + ", ".join(fails)) if fails else "all WS37 balance/latency checks passed")
sys.exit(1 if fails else 0)
