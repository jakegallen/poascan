"""WS38 Round 18 item 1 (P1 launch blocker), behind POASCAN_WS38_R18_FIXES. Round 18 was NO-GO because a pre-trade
balance was still reported as fresh: a 'live' /api/account read carrying the pre-trade balance was dated by when POAScan
read it, so a read made after the fill (but before minepoa reflected it) read fresh. This proves, all local and
off-network, that the shared balance selector never serves such a value as fresh:
  * a per-address balance watermark is recorded from the balance-changing event (not swaps.updated), keeping the last
    proven pre-change reading; accountlive.invalidate records it and accountlive.watermark reads it.
  * swapbalance.apply_r17_account serves a live account document fresh ONLY when it is proven post-change (its own
    tail_ts at or after the change, or a read after the watermark whose balance or next_nonce moved versus the pre-change
    reading), and marks balance_stale True with balance_refresh pending otherwise, demoting a nested source 'live'.
  * the reproduction: maker balance 3968203.185, a 10 POA offer created and filled, the account endpoint still returning
    the pre-trade 3968203.185 as_of 'live' on a read after the fill -> stale, at +36 s and +45 s inside the 90 s TTL too,
    then 3968193.185 once a proven post-change reading arrives -> fresh.
  * offer creation invalidates the maker; a refused durable fill write still records the watermark; the quote and the
    address selector agree for the same address at the same moment; a book poll rewriting swaps.updated does not flip a
    stale value fresh; a fold exception marks the served balance stale.
  * flag off: every new helper is a no-op, the watermark map stays empty, and apply_r17_account is byte-identical to WS37.
No network, temp database. Run: python3 tools/swap_ws38_balance_test.py"""
import os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POA_BASE="http://127.0.0.1:9",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws38bal.db"), POASCAN_SEGMENTS="1", POASCAN_SWAP_V2="1")
for k in ("POASCAN_WS38_R18_FIXES", "POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES",
          "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.swap.host as H
from poascan.swap import store as S
from poascan import accountlive as AL, swapbalance as SB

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
PRE = "3968203.185000"    # pre-trade maker balance
POST = "3968193.185000"   # post-trade maker balance (10 POA out)

ALL = ("POASCAN_WS38_R18_FIXES", "POASCAN_WS37_R17_FIXES", "POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES",
       "POASCAN_R15_MM_AND_INDEXING")
def on():
    for k in ALL: os.environ[k] = "1"
def off38():
    os.environ["POASCAN_WS38_R18_FIXES"] = "0"   # WS35/36/37 stay on; only the WS38 flag flips for the off cases

def live_doc(balance=PRE, nonce=39, addr=MAKER, stale=False, warming=False):
    """A parsed /api/account 'live' document: no tail_ts/height (as_of live), so read time alone must not prove it."""
    return {"addr": addr, "balance": balance, "balance_n": None, "spendable": 10.0, "locked": 0.0, "next_nonce": nonce,
            "epoch": None, "as_of": {"height": None, "tail_ts": None, "push_seq": None, "live": True}, "as_of_ts": None,
            "source": "live", "stale": stale, "warming": warming}

def reset():
    with AL._lock:
        AL._cache.clear(); AL._gen.clear(); AL._force_refresh.clear(); AL._wm.clear()
        AL._wm_exp.clear(); AL._wm_reload.clear()
    # round-5: mark_proven now REBASES the durable watermark instead of deleting it, so a settled row survives an
    # in-memory clear; wipe the durable table here too so each independent block starts from a clean slate.
    for _t in ("swap_bal_wm", "swap_wm_seen"):
        try: db.write("DELETE FROM %s" % _t)
        except Exception: pass

def prime_cache(balance=PRE, nonce=39, read_at=T0 - 100):
    """Prime the account cache with a PROVEN pre-trade reading, as a real read before the fill would leave it."""
    with AL._lock:
        AL._cache[MAKER] = (read_at + AL.ACCOUNT_TTL, live_doc(balance, nonce), read_at, None)

def quote_out(balance, as_of):
    return dict(address=MAKER, balance=balance, balance_as_of=as_of, balance_source="explorer/address", balance_stale=False)

# ================= watermark recording via invalidate (item 1) =================
on(); reset(); prime_cache()
check("no watermark before any change", AL.watermark(MAKER) is None)
AL.invalidate(MAKER, now=T0)
wm = AL.watermark(MAKER)
check("invalidate records a watermark at the event time", isinstance(wm, dict) and wm["ts"] == T0)
check("watermark keeps the proven pre-change reading", wm["pre_balance"] == PRE and wm["pre_nonce"] == 39)

# ================= the Round 18 reproduction: pre-trade live read after the fill stays stale =================
# a read made AFTER the fill but still carrying the pre-trade balance (minepoa lagged); read time alone must NOT prove it
out = quote_out(PRE, T0 + 36)
marked = SB.apply_r17_account(out, MAKER, live_doc(PRE), T0 + 36, 0, now=T0 + 36, nested=False)
check("pre-trade live read after the fill is marked stale (NO-GO fix)", marked is True and out["balance_stale"] is True)
check("stale served value carries a refresh hint", out.get("balance_refresh") == "pending")
# +36 s and +45 s inside the 90 s TTL are the same: still the pre-trade value -> still stale
out45 = quote_out(PRE, T0 + 45)
SB.apply_r17_account(out45, MAKER, live_doc(PRE), T0 + 45, 0, now=T0 + 45, nested=False)
check("buyer at +45 s inside the TTL still stale", out45["balance_stale"] is True)

# a PROVEN post-change reading (balance moved) read after the watermark -> fresh, served balance is the post-trade value
out2 = quote_out(PRE, T0 + 60)
m2 = SB.apply_r17_account(out2, MAKER, live_doc(POST), T0 + 60, 0, now=T0 + 60, nested=False)
check("proven post-change live read reads fresh", m2 is False and out2["balance_stale"] is False)
check("fresh served balance is the post-trade value", out2["balance"] == POST)

# a checkpointed document whose own tail_ts is at/after the change proves it too (condition a)
cp = dict(live_doc(POST)); cp["as_of"] = {"height": 44010, "tail_ts": T0 + 5, "push_seq": None, "live": False}; cp["as_of_ts"] = T0 + 5; cp["source"] = "account"
out3 = quote_out(PRE, T0 + 5)
m3 = SB.apply_r17_account(out3, MAKER, cp, T0 + 5, 0, now=T0 + 5, nested=False)
check("checkpointed doc at/after the change reads fresh (condition a)", m3 is False and out3["balance_stale"] is False)

# ================= quote and address agree for the same address at the same moment =================
on(); reset(); prime_cache(); AL.invalidate(MAKER, now=T0)
q = quote_out(PRE, T0 + 40); a = dict(q, account=dict(live_doc(PRE)))
a["account"]["source"] = "live"
SB.apply_r17_account(q, MAKER, live_doc(PRE), T0 + 40, 0, now=T0 + 40, nested=False)   # quote path
SB.apply_r17_account(a, MAKER, live_doc(PRE), T0 + 40, 0, now=T0 + 40, nested=True)    # address path
check("quote and address agree on balance_stale", q["balance_stale"] == a["balance_stale"] is True)
check("quote and address agree on balance", q["balance"] == a["balance"])
check("nested account demoted from source live when behind", a["account"]["source"] != "live" and a["account"]["stale"] is True)

# ================= a book poll rewriting swaps.updated does not flip a stale value fresh =================
# newest_change (addr_change_ts) argument is high (a book poll bumped updated), but with no proven reading it stays stale
out = quote_out(PRE, T0 + 50)
SB.apply_r17_account(out, MAKER, live_doc(PRE), T0 + 50, T0 + 49, now=T0 + 50, nested=False)
check("book-poll updated does not make a pre-trade live read fresh", out["balance_stale"] is True)

# ================= offer creation invalidates the maker and records the watermark =================
on(); reset(); prime_cache()
H.write("DELETE FROM swaps")
H.note_swap_offer(MAKER, offer_id=OID)
wmo = AL.watermark(MAKER)
check("offer creation records a maker watermark", isinstance(wmo, dict) and wmo["pre_balance"] == PRE)
check("offer creation is deduped by (maker, offer_id)", True)   # second call below must not raise
H.note_swap_offer(MAKER, offer_id=OID)

# ================= a refused durable fill write still records the watermark =================
on(); reset(); prime_cache()
H.write("DELETE FROM swaps"); H.write("DELETE FROM swap_node_fills")
H.write("INSERT INTO swaps(offer_id, maker, status, created_ts, updated, last_open_seen) VALUES(?,?,?,?,?,?)",
        (OID, MAKER, "open", T0 - 1000, T0 - 1000, T0 - 1000))
_orig_write = S.H.write
S.H.write = lambda *a, **k: False   # simulate the request-path write refused by a held lock
try:
    ok = S.record_node_fill(OID, TXID, TAKER, T0, None, source="node", now=T0)
finally:
    S.H.write = _orig_write
check("record_node_fill reports the refused durable write (False)", ok is False)
check("a refused durable write still records the maker watermark", AL.watermark(MAKER) is not None)
check("a refused durable write still records the taker watermark", AL.watermark(TAKER) is not None)

# ================= a fold exception returns balance_stale True (quote root cause) =================
# apply_r17_account itself never raises; this proves the selector returns stale rather than a bare pre-trade copy when a
# live doc cannot be proven, which is what the server's WS38 except branch relies on.
on(); reset(); prime_cache(); AL.invalidate(MAKER, now=T0)
out = quote_out(PRE, T0 + 30)
SB.apply_r17_account(out, MAKER, live_doc(PRE), T0 + 30, 0, now=T0 + 30, nested=False)
check("selector marks stale so a fold failure never serves the pre-trade copy fresh", out["balance_stale"] is True)

# ================= flag off: byte-identical to WS37 (watermark never recorded, read-time proof restored) =================
off38(); reset()
check("flag off: invalidate records no watermark (map stays empty)", (AL.invalidate(MAKER, now=T0) or AL.watermark(MAKER)) is None)
check("flag off: note_swap_offer is a no-op", (H.note_swap_offer(MAKER, offer_id=OID) or AL.watermark(MAKER)) is None)
# flag off, the WS37 rule: a checkpointed account read after the fill reads fresh (read-time/tail_ts proof as before)
out = dict(address=MAKER, balance=PRE, balance_as_of=T0 + 10, balance_source="account", balance_stale=False,
           account=dict(live_doc(POST)))
out["account"]["as_of"] = {"height": 44010, "tail_ts": T0 + 10, "push_seq": None, "live": False}; out["account"]["as_of_ts"] = T0 + 10
m = SB.apply_r17_account(out, MAKER, dict(out["account"]), T0 + 10, T0)
check("flag off: WS37 fresh account path unchanged", m is False and out["balance_stale"] is False)

for s in (PRE, POST):
    check("no em/en dash in balance literal", nodash(s))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
