"""WS37 Round 17 item 13 narrowing (regression fix), behind POASCAN_WS37_R17_FIXES.

The round-3 fix let the /api/tx pre-gate bypass the heavy slot (case (b)) for ANY row present in txs or tx_detail.
But with the route open, tx_api calls get_tx_detail(node=True), and indexer.get_tx_detail serves a stored row with no
upstream read ONLY when it is final, or fetched within TX_REFRESH_S. A non-final stale tx_detail row, and a txs-only
row (no tx_detail), both fall through to fetch_ondemand (one minepoa read). So the old pre-gate bypassed the slot yet
still made a minepoa call. This proves the two failing cases now go through the slot (pre-gate False), and that the
positive cases get_tx_detail serves with no fetch (final, or fetched within TX_REFRESH_S) still bypass. All local and
off-network: temp database, fetch_ondemand and the fast index stubbed, a socketless handler. Run:
python3 tools/swap_ws37_r17_item13_test.py"""
import email.message, json, os, sys, tempfile, time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_MAX_WORKERS="1", POASCAN_HEAVY_WAIT="1.0",
                  POASCAN_DB=os.path.join(tempfile.mkdtemp(), "ws37r17item13.db"), POA_BASE="http://127.0.0.1:9",
                  POASCAN_SWAP_V2="1", POASCAN_WS37_R17_FIXES="1")
for k in ("POASCAN_WS36_R16_ITEM2_FILLS", "POASCAN_WS36_R16_FIXES", "POASCAN_R15_MM_AND_INDEXING"):
    os.environ.pop(k, None)

from poascan import db
db.init()
import poascan.server as SV
import poascan.swap.host as H

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
DASH = (chr(0x2014), chr(0x2013))
def nodash(s): return not any(c in (s or "") for c in DASH)

def on():  os.environ["POASCAN_WS37_R17_FIXES"] = "1"
def off(): os.environ["POASCAN_WS37_R17_FIXES"] = "0"

def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m

class TH(SV.H):
    def __init__(self, path):
        self.sent = []; self._t0 = None; self.path = path; self.command = "GET"
        self.client_address = ("172.16.5.2", 1); self.headers = hdrs({"User-Agent": "t", "Host": "poascan.io"})
    def send(self, code, body=b"", ctype="application/json", extra=None, pre=None):
        self.sent.append((code, body, dict(extra or {}))); return None

NOW = time.time()
REF = SV.I.TX_REFRESH_S

# id helpers (64 hex)
TSTALE = "a0" + "a" * 62   # tx_detail present but non-final AND stale (fetched older than TX_REFRESH_S)
TTXS   = "b0" + "b" * 62   # txs archive only, NO tx_detail row
TFINAL = "c0" + "c" * 62   # tx_detail present and final
TFRESH = "d0" + "d" * 62   # tx_detail present, non-final, fetched within TX_REFRESH_S

# seed the four rows
H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,0)",
        (TSTALE, json.dumps({"id": TSTALE, "final": False}), NOW - (REF + 1000)))
H.write("INSERT OR REPLACE INTO txs(id, type, from_addr, to_addr, amount, epoch, ts, atts, final, first_seen, last_seen, source) "
        "VALUES(?,?,?,?,?,?,?,?,1,?,?,?)",
        (TTXS, "send", "poa1" + "m" * 38, "poa1" + "t" * 38, "1", 1, int(NOW), 1, int(NOW), int(NOW), "test"))
H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,1)",
        (TFINAL, json.dumps({"id": TFINAL, "final": True}), NOW - (REF + 1000)))
H.write("INSERT OR REPLACE INTO tx_detail(id, json, fetched, final) VALUES(?,?,?,0)",
        (TFRESH, json.dumps({"id": TFRESH, "final": False}), NOW - 10))

on()
# ---- the two failing cases: route open, flag on, pre-gate must NOT bypass the slot ----
check("item13: a non-final STALE tx_detail row does NOT bypass the slot (route open)",
      TH("/api/tx/" + TSTALE)._tx_pregate_negative() is False)
check("item13: a txs-only row (no tx_detail) does NOT bypass the slot (route open)",
      TH("/api/tx/" + TTXS)._tx_pregate_negative() is False)
# helper agreement: _tx_detail_serves_local is False for both
check("item13: _tx_detail_serves_local is False for the stale non-final row", SV._tx_detail_serves_local(TSTALE) is False)
check("item13: _tx_detail_serves_local is False for the txs-only row", SV._tx_detail_serves_local(TTXS) is False)

# ---- positive controls: a row get_tx_detail serves with no fetch still bypasses ----
check("item13: a FINAL tx_detail row still bypasses the slot (route open)",
      TH("/api/tx/" + TFINAL)._tx_pregate_negative() is True)
check("item13: a FRESH non-final tx_detail row (within TX_REFRESH_S) bypasses the slot",
      TH("/api/tx/" + TFRESH)._tx_pregate_negative() is True)
check("item13: _tx_detail_serves_local is True for the final row", SV._tx_detail_serves_local(TFINAL) is True)
check("item13: _tx_detail_serves_local is True for the fresh non-final row", SV._tx_detail_serves_local(TFRESH) is True)

# ---- prove the two failing rows really would make a minepoa call, and the positive ones do not ----
# Stub the fast index to miss and count fetch_ondemand (the minepoa read). With the pre-gate returning False for the
# two failing rows, this read now happens only inside the gated fn() under a held slot, never ungated.
calls = {"n": 0}
_orig_fo = SV.I.fetch_ondemand
_orig_fx = SV.I._FX.tx_detail
def _count_fo(path, endpoint, key, addr_min_s=None):
    calls["n"] += 1
    raise SV.I.Missing("stubbed: no network in test")
SV.I.fetch_ondemand = _count_fo
SV.I._FX.tx_detail = lambda tid, visitor=True: None
try:
    calls["n"] = 0
    try: SV.I.get_tx_detail(TSTALE, node=True)
    except Exception: pass
    check("item13: the stale non-final row reaches fetch_ondemand (a minepoa read, so it must be gated)", calls["n"] == 1)
    calls["n"] = 0
    try: SV.I.get_tx_detail(TTXS, node=True)
    except Exception: pass
    check("item13: the txs-only row reaches fetch_ondemand (a minepoa read, so it must be gated)", calls["n"] == 1)
    calls["n"] = 0
    try: SV.I.get_tx_detail(TFINAL, node=True)
    except Exception: pass
    check("item13: the final row makes NO minepoa read (served from the stored copy)", calls["n"] == 0)
    calls["n"] = 0
    try: SV.I.get_tx_detail(TFRESH, node=True)
    except Exception: pass
    check("item13: the fresh non-final row makes NO minepoa read (served from the stored copy)", calls["n"] == 0)
finally:
    SV.I.fetch_ondemand = _orig_fo
    SV.I._FX.tx_detail = _orig_fx

# ---- flag off: the pre-gate is a no-op for every id (byte-identical to origin/main) ----
off()
for tid in (TSTALE, TTXS, TFINAL, TFRESH):
    check("item13 flag off: the pre-gate is a no-op (byte-identical) for " + tid[:4],
          TH("/api/tx/" + tid)._tx_pregate_negative() is False)
on()

check("no em or en dash in this test", nodash(open(os.path.join(ROOT, "tools/swap_ws37_r17_item13_test.py"), encoding="utf-8").read()))

print(("FAILED: " + ", ".join(fails)) if fails else "all WS37 R17 item 13 checks passed")
sys.exit(1 if fails else 0)
