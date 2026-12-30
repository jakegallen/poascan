"""sec-abuse-hardening: signup check-ins (poascan/checkin.py). Flag on: counts are buffered in memory and flushed in one
transaction (not one db.write per request on the shared write lock), a global check-in rate cap applies, and a joined
address is stored only when it has a real on-chain join tx (so fabricated addresses cannot fill DAY_ADDR_CAP and evict real
ones). Flag off: every count is written immediately, as before. Temp DB."""
import os, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
for k in [k for k in os.environ if k.startswith("POASCAN_")] + ["POA_BASE"]: os.environ.pop(k, None)
TMP = tempfile.mkdtemp(); os.environ["POASCAN_DB"] = os.path.join(TMP, "u.db"); os.environ["POASCAN_INDEXER"] = "0"
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

from poascan import db
db.init()
from poascan import checkin as CK, clientip as CIP
NOW = 1_700_000_000
REAL = "poa1" + "a" * 40      # has a join tx below
FAKE = "poa1" + "b" * 40      # no join tx: fabricated
db.write("INSERT INTO txs(id, type, from_addr, ts) VALUES(?,?,?,?)", ("tx_real", "join", REAL, NOW - 100))
def on(): os.environ["POASCAN_ABUSE_HARDENING"] = "on"
def off(): os.environ.pop("POASCAN_ABUSE_HARDENING", None)
def count(step): return (db.q1("SELECT COALESCE(SUM(n),0) AS n FROM checkin_counts WHERE step=?", (step,)) or {})["n"]
def addrs(): return db.q1("SELECT COUNT(*) AS n FROM checkin_addrs", ())["n"]

# ---------------- flag OFF: a count is written immediately ----------------
off()
CK.record("v2.3", "none", "start", None, now=NOW)
check("flag off: a start check-in is written to the DB on the request path", count("start") == 1)

# ---------------- flag ON: counts are buffered, then flushed ----------------
on()
CK._cbuf["counts"].clear(); CK._cbuf["probes"].clear(); CK._cbuf["rates"].clear(); CK._cbuf_n[0] = 0
CK._grate[0] = float(CK.GLOBAL_BURST); CK._grate[1] = 0.0
base = count("start")
CK.record("v2.3", "none", "start", None, now=NOW)
check("flag on: a start check-in is buffered, not written yet", count("start") == base and CK._cbuf_n[0] == 1)
CK._flush_counts()
check("flag on: the flush writes the buffered count in one transaction", count("start") == base + 1 and CK._cbuf_n[0] == 0)

# ---------------- flag ON: a joined address needs a real join tx ----------------
on()
CK._grate[0] = float(CK.GLOBAL_BURST); CK._grate[1] = 0.0
before = addrs()
CK.record("v2.3", "none", "joined", FAKE, now=NOW)   # fabricated: rejected, not stored or counted
check("flag on: a fabricated joined address is not stored", addrs() == before)
CK._flush_counts()
check("flag on: a fabricated joined check-in is not counted either", count("joined") == 0)
CK.record("v2.3", "none", "joined", REAL, now=NOW)   # real join tx: stored
check("flag on: a joined address with a real join tx is stored", addrs() == before + 1)

# ---------------- flag ON: global check-in rate cap ----------------
on()
CK.GLOBAL_PER_S = 0.0   # no refill during the test
CK._grate[0] = 3.0; CK._grate[1] = time.time()
allowed = sum(1 for _ in range(10) if CK._global_allow(time.time()))
check("flag on: the global rate cap admits only the burst then refuses", allowed == 3)

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
