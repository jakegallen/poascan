"""WS29 swap v2 Round 10 item 5 (poascan issue 323 workstream 29): /api/chains freshness and 503s. Flag
POASCAN_SWAP_V2_ROUND10_FIXES (with POASCAN_SWAP_V2). No network: indexer.fetch is stubbed; a temp SQLite database holds
the txs and the chains blob.

Covers (poascan #323 comment 2026-12-24 "Tests"):
  16  a new finalized chains-update archived: one conditional /api/chains read scheduled, not more than once per 5 min
  17  /api/chains under a full heavy pool: 200 from the blob (slot-exempt), chains_as_of present
  18 (partial)  a direct-origin / key-shaped / ?segment= request falls through to the normal gated path (the no-slot path declines)
  flag off: /api/chains is the inline blob read, no chains_as_of/chains_age_s and no slot exemption (byte-identical).

Run: python3 tools/swap_v2_round10_chains_test.py"""
import email.message, importlib, os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r10ch.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_CF_ONLY"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)

from poascan import db
db.init()
from poascan import indexer as IX
from poascan import server as SRV

def _r10(on):
    if on:
        os.environ["POASCAN_SWAP_V2"] = "1"; os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"
    else:
        for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"): os.environ.pop(k, None)
def _clear():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES"): os.environ.pop(k, None)

NOW = [int(time.time())]
def _set_last(ok):
    db.write("INSERT INTO fetch_log(endpoint,last_ok,fails,next_at) VALUES(?,?,0,0) "
             "ON CONFLICT(endpoint) DO UPDATE SET last_ok=excluded.last_ok, fails=0, next_at=0", (IX.CHAINS_EP, ok))

# ============================================================ test 16: the chains nudge cadence ====================
calls = []
_orig_fetch = IX.fetch
def fake_fetch(path, cond=False, **kw):
    calls.append((path, NOW[0]))
    _set_last(NOW[0])           # mirror the real fetch: a 200 records last_ok
    return {"poa1x": {}}        # a chains map (not NOT_MODIFIED)
IX.fetch = fake_fetch

# no chains-update archived yet -> no read
n = IX.job_chains_nudge(NOW[0])
check("16: no chains-update archived -> no read", n == 0 and not calls)

# archive a finalized chains-update, newer than the (absent) last read -> exactly one read
db.write("INSERT INTO txs(id, type, ts, final) VALUES(?,?,?,?)", ("u1" + "0" * 62, "chains-update", NOW[0] - 30, 1))
n = IX.job_chains_nudge(NOW[0])
check("16: a new finalized chains-update triggers one read", n == 1 and len(calls) == 1)

# a second nudge inside the 5 min floor does nothing, even if another chains-update lands
db.write("INSERT INTO txs(id, type, ts, final) VALUES(?,?,?,?)", ("u2" + "0" * 62, "chains-update", NOW[0] + 1, 1))
n = IX.job_chains_nudge(NOW[0] + 100)   # 100 s < 300 s floor
check("16: a burst inside the 5 min floor schedules no extra read", n == 0 and len(calls) == 1)

# past the floor, with a chains-update newer than the last read -> one more read
NOW[0] = NOW[0] + 400
n = IX.job_chains_nudge(NOW[0])
check("16: past the 5 min floor a newer chains-update triggers one more read", n == 1 and len(calls) == 2)

# nothing newer than the last read -> no read (self-limiting)
n = IX.job_chains_nudge(NOW[0] + 400)
check("16: nothing newer than the last read -> no read", n == 0 and len(calls) == 2)
IX.fetch = _orig_fetch

# ============================================================ test 17: /api/chains body + slot exemption ===========
db.put_blob("chains", {"poa1alice": {"solana": {"addr": "SoL1", "verified": True}}})
_set_last(int(time.time()))

_r10(True)
body = SRV._chains_body()
check("17: _chains_body carries the chains map", "poa1alice" in body)
check("17: chains_as_of is an ISO string", isinstance(body.get("chains_as_of"), str) and body["chains_as_of"].endswith("Z"))
check("17: chains_age_s is a non-negative int", isinstance(body.get("chains_age_s"), int) and body["chains_age_s"] >= 0)

# a locked / empty blob read falls back to the in-memory last-good copy (never blank)
_orig_blob = db.get_blob
db.get_blob = lambda k: (None, None) if k == "chains" else _orig_blob(k)
body2 = SRV._chains_body()
check("17: an empty blob read falls back to the last-good chains map (never blank)", "poa1alice" in body2)
db.get_blob = _orig_blob

# the api() dispatch returns the chains body with chains_as_of under the flag
d, is_list = SRV.api("/api/chains", {})
check("17: api('/api/chains') returns the enriched body under the flag", is_list is False and d.get("chains_as_of"))
_clear()
# flag off: api('/api/chains') is the inline blob read with no chains_as_of / chains_age_s
d_off, _ = SRV.api("/api/chains", {})
check("flag off: /api/chains has no chains_as_of (byte-identical inline read)", "chains_as_of" not in d_off and "chains_age_s" not in d_off)
check("flag off: /api/chains still carries the address map", "poa1alice" in d_off)

# ============================================================ test 17/18: _is_chains slot exemption + guards ========
def _hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        if v is not None: m[k] = v
    return m
class TH(SRV.H):
    def __init__(self, path, headers=None):
        self.path = path; self.command = "GET"; self.headers = _hdrs(headers or {"User-Agent": "r10"})

_r10(True)
check("17: _is_chains True for /api/v1/chains under the flag (no heavy slot)", TH("/api/v1/chains")._is_chains() is True)
check("17: _is_chains True for /api/chains under the flag", TH("/api/chains")._is_chains() is True)
# 18: a ?segment= read declines the no-slot path (falls through to the normal gated path)
check("18: ?segment= declines the no-slot chains path", TH("/api/chains?segment=1")._is_chains() is False)
# 18: a key-shaped query declines
check("18: a key-shaped query declines the no-slot chains path", TH("/api/chains?token=abc")._is_chains() is False)
# 18: a direct-origin hit (CF-only on, public non-Cloudflare Fly-Client-IP) declines
os.environ["POASCAN_CF_ONLY"] = "on"
check("18: a blocked direct-origin hit declines the no-slot chains path",
      TH("/api/chains", {"User-Agent": "r10", "Fly-Client-IP": "8.8.8.8"})._is_chains() is False)
os.environ.pop("POASCAN_CF_ONLY", None)
_clear()
check("flag off: _is_chains is False (keeps the slot-gated path)", TH("/api/v1/chains")._is_chains() is False)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap v2 Round 10 item 5 (chains) checks passed")
