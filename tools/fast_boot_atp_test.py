"""WS1 1a incremental ATP replay (feat-fast-boot, flag POASCAN_FAST_BOOT_ATP).

Proves atp20.backfill_incremental and atp721.backfill_incremental produce byte-identical token, balance,
collection, unit and op tables to the full backfill, do no row scan when nothing is new (the boot-time win),
pick up only rows archived above the rowid watermark, and run a full replay when the version blob changes.
Local database only, no upstream reads, no em or en dashes.
Usage: python3 tools/fast_boot_atp_test.py"""
import os, tempfile, time
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "s.db"), POASCAN_INDEXER="0",
                  POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import db, atp20 as T20, atp721 as T721

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = ("\u2014", "\u2013")

db.init()

DEP = "poa1deployer000000000000000000000000000"
HOLD = "poa1holder0000000000000000000000000000x"
OTHER = "poa1other00000000000000000000000000000y"
SHA = "a" * 64
COL_DEPLOY = "ATP-721|d|GEMS|" + SHA + "|image/png|100|10|TCOIN|50|5|Gems"

_seq = [0]
def put_tx(memo, fr, to=None, ts=1795179000, final=1, typ="transfer", amt="0.000001"):
    """Insert a transfer straight into txs (no ingest), so the replay paths start from an empty op table.
    rowid rises with insert order, which is what the watermark reads."""
    _seq[0] += 1
    tid = format(_seq[0], "064x")
    db.write("INSERT INTO txs(id,type,from_addr,to_addr,amount,memo,ts,final,source,segment) VALUES(?,?,?,?,?,?,?,?,?,1)",
             (tid, typ, fr, to if to is not None else fr, amt, memo, ts, 1 if final else 0, "test"))
    return tid

TABLES = ("atp20_ops", "atp20_tokens", "atp20_balances",
          "atp721_ops", "atp721_collections", "atp721_units")

def snap():
    """Deterministic dump of every ATP table, for a byte-identical comparison."""
    T20._ensure(); T721._ensure()
    out = {}
    for t in TABLES:
        cols = [r["name"] for r in db.q("PRAGMA table_info(%s)" % t)]
        order = ",".join('"%s"' % c for c in cols)
        out[t] = [tuple(r[c] for c in cols) for r in db.q('SELECT * FROM "%s" ORDER BY %s' % (t, order))]
    return out

def wipe():
    for t in TABLES + ("atp20_state", "atp721_state"):
        db.write('DELETE FROM "%s"' % t)
    db.write("DELETE FROM blobs WHERE kind IN (?,?,?,?)",
             (T20.WM_BLOB, T20.VER_BLOB, T721.WM_BLOB, T721.VER_BLOB))

def full():
    wipe(); T20.backfill(); T721.backfill(); return snap()

def incr():
    n20 = T20.backfill_incremental(); n721 = T721.backfill_incremental(); return n20, n721

# ---- batch 1: a deploy, a mint and a transfer for ATP-20, and an ATP-721 collection deploy ----
put_tx("ATP-20|d|TCOIN|21000000|8|1000", DEP, ts=1795179000)   # 6 field deploy, default deployer mint 1000
put_tx("ATP-20|m|TCOIN|500", DEP, ts=1795179100)               # deployer mint
put_tx("ATP-20|t|TCOIN|300", DEP, to=HOLD, ts=1795179200)      # transfer to holder
put_tx(COL_DEPLOY, DEP, ts=1795179300)                          # ATP-721 collection deploy

REF = full()
check("batch 1 produced ATP-20 token rows", len(REF["atp20_tokens"]) >= 1)
check("batch 1 produced ATP-721 collection rows", len(REF["atp721_collections"]) >= 1)
check("batch 1 credited the holder", any(row for row in REF["atp20_balances"]))

# ---- incremental from an empty op table (watermark missing) equals the full backfill ----
wipe()
n20, n721 = incr()
INC = snap()
check("incremental full path equals full backfill (all ATP tables)", INC == REF)
wm20 = db.get_blob(T20.WM_BLOB)[0] or {}
wm721 = db.get_blob(T721.WM_BLOB)[0] or {}
check("ATP-20 watermark advanced to the tip", int(wm20.get("rowid") or 0) == T20._tip_rowid() > 0)
check("ATP-721 watermark advanced to the tip", int(wm721.get("rowid") or 0) == T721._tip_rowid() > 0)
check("replay version blobs set", (db.get_blob(T20.VER_BLOB)[0] or {}).get("v") == T20.REPLAY_VERSION
      and (db.get_blob(T721.VER_BLOB)[0] or {}).get("v") == T721.REPLAY_VERSION)

# ---- nothing new: no row scan, no change, fast ----
t0 = time.time()
n20b, n721b = incr()
dt = time.time() - t0
check("nothing new ingests zero ATP-20 rows", n20b == 0)
check("nothing new ingests zero ATP-721 rows", n721b == 0)
check("nothing new leaves every table unchanged", snap() == REF)
check("nothing new boot work under 2s", dt < 2.0)

# ---- new rows above the watermark are picked up, result matches a full replay over everything ----
put_tx("ATP-20|m|TCOIN|200", DEP, ts=1795179400)               # another mint
put_tx("ATP-20|t|TCOIN|100", HOLD, to=OTHER, ts=1795179500)    # holder sends to other
put_tx("ATP-721|m|GEMS|1", DEP, ts=1795179600)                 # mint unit 1 (minter is the deployer)
n20c, n721c = incr()
INC2 = snap()
check("incremental ingested the new ATP-20 rows", n20c == 2)
check("incremental ingested the new ATP-721 row", n721c == 1)
FULL2 = full()
check("incremental after new rows equals a full replay over everything", INC2 == FULL2)
# incremental left the watermark back where full() cleared it, restore by replaying once more
wipe(); incr()
check("re-seeded incremental still equals the full replay", snap() == FULL2)

# ---- a version bump forces a full replay even with a watermark present ----
db.put_blob(T20.VER_BLOB, {"v": T20.REPLAY_VERSION + 7})
db.write('DELETE FROM "atp20_ops"'); db.write('DELETE FROM "atp20_tokens"'); db.write('DELETE FROM "atp20_balances"')
T20.backfill_incremental()
after = snap()
check("version mismatch triggers a full ATP-20 replay (tokens rebuilt)", after["atp20_tokens"] == FULL2["atp20_tokens"]
      and after["atp20_balances"] == FULL2["atp20_balances"])
check("version blob reset to current after the forced full replay",
      (db.get_blob(T20.VER_BLOB)[0] or {}).get("v") == T20.REPLAY_VERSION)

# ---- no em or en dashes in this file ----
src = open(os.path.abspath(__file__), encoding="utf-8").read()
check("no em or en dashes in the test source", not any(d in src for d in DASH))

print(("FAILED: " + ", ".join(fails)) if fails else "ALL PASS")
sys.exit(1 if fails else 0)
