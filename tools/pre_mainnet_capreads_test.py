"""WS34 Addendum 1 C1 (bound request-path upstream reads while holding a heavy slot) and C6 (short SQLite busy timeout
on request-path reads), behind POASCAN_PRE_MAINNET_HARDENING. No network; a temp database.

Tests (spec jakegallen/poascan#323 addendum 1):
  15 (C1) a request-path read whose upstream fn sleeps 10 s is capped: cap_upstream returns CAP_TIMEOUT within the cap,
     the orphan worker does not block the caller; a fast fn returns its value; an exception within the cap is re-raised.
  16 (C1) views.tx with a tx read that sleeps: returns promptly (a tuple, 503 unavailable) under the flag, serving the
     archive/busy path instead of holding the slot.
  21 (C6) db.q1_fast returns the row normally, and returns the default (not a 30 s block) when the database is locked by
     a writer past the short busy timeout.
Run: python3 tools/pre_mainnet_capreads_test.py"""
import os, sys, tempfile, time, sqlite3

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "cap.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db
db.init()
from poascan import indexer as I
from poascan import views as V

# ---------- 15 (C1): cap_upstream ----------
I.ONDEMAND_TIMEOUT = 3.0   # the default cap
t0 = time.time()
r = I.cap_upstream(lambda: (time.sleep(10) or "late"), cap=0.4)
dt = time.time() - t0
check("15: a 10 s read is capped (CAP_TIMEOUT) and returns within the cap", r is I.CAP_TIMEOUT and dt < 3.0)
check("15: a fast read returns its value", I.cap_upstream(lambda: "quick", cap=0.4) == "quick")
try:
    I.cap_upstream(lambda: (_ for _ in ()).throw(ValueError("boom")), cap=0.4)
    check("15: an exception within the cap is re-raised", False)
except ValueError:
    check("15: an exception within the cap is re-raised", True)

# ---------- 16 (C1): views.tx caps the request-path tx read ----------
_orig_get = I.get_tx_detail
_orig_halted = I.halted
_orig_route = I.route_open
TID = "c" * 64
def _slow_get(tid, allow_fetch=True, bg=None, node=True):
    if allow_fetch:
        time.sleep(10)   # a hung upstream read on the request path
        return {}
    return None          # allow_fetch=False (the archive/stored fallback): nothing stored
I.get_tx_detail = _slow_get
I.halted = lambda tpl: None
I.route_open = lambda r: True
try:
    os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
    I.ONDEMAND_TIMEOUT = 0.4
    t0 = time.time(); out = V.tx(TID); dt = time.time() - t0
    # no stored row + capped read -> busy -> tx_unavailable, returned as a (503, html) tuple under the flag, promptly
    check("16: views.tx returns promptly under the cap (not a 10 s block)", dt < 3.0)
    check("16: views.tx serves the unavailable/busy page (503 tuple) instead of hanging",
          isinstance(out, tuple) and out[0] == 503)
finally:
    I.get_tx_detail = _orig_get; I.halted = _orig_halted; I.route_open = _orig_route
    I.ONDEMAND_TIMEOUT = 3.0

# ---------- 21 (C6): db.q1_fast ----------
# normal read
db.write("CREATE TABLE IF NOT EXISTS captest(id TEXT PRIMARY KEY, v INTEGER)")
db.write("INSERT OR REPLACE INTO captest VALUES(?,?)", ("a", 7))
row = db.q1_fast("SELECT v FROM captest WHERE id=?", ("a",))
check("21: q1_fast returns the row normally", row and row.get("v") == 7)
check("21: q1_fast returns the default on an error (bad SQL)", db.q1_fast("SELECT nope FROM nothere", default={"d": 1}) == {"d": 1})

# locked database: a rollback-journal writer holding BEGIN EXCLUSIVE blocks readers; q1_fast returns the default within
# the short busy timeout instead of waiting 30 s.
lockpath = os.path.join(tmp, "locked.db")
w = sqlite3.connect(lockpath, timeout=30, isolation_level=None)
w.execute("PRAGMA journal_mode=DELETE")
w.execute("CREATE TABLE t(x)")
w.execute("BEGIN EXCLUSIVE")
w.execute("INSERT INTO t VALUES(1)")
_orig_path = db.DB_PATH
try:
    db.DB_PATH = lockpath
    t0 = time.time()
    got = db.q1_fast("SELECT x FROM t", default={"fallback": True}, busy_ms=500)
    dt = time.time() - t0
    check("21: q1_fast returns the default when the DB is locked (not a long block)", got == {"fallback": True} and dt < 5.0)
finally:
    db.DB_PATH = _orig_path
    try: w.rollback(); w.close()
    except Exception: pass
    os.environ.pop("POASCAN_PRE_MAINNET_HARDENING", None)

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
