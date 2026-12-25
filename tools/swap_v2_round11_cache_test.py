"""WS31 (swap v2 Round 11 fixes) item 2a and 2c at the swap cache layer (poascan/swap/api.py, poascan/swapflag.py),
behind POASCAN_SWAP_V2_ROUND11_FIXES (with POASCAN_SWAP_V2). No network; a temp database.

Tests (spec jakegallen/poascan#323):
  3. Flag on: a POASwap status poll that moves swapflag.version() does not evict a fresh cached detail copy (the swap
     cache version folds the stable flag CONTENT version, not the per-read poll identity). With the flag off (Round 10
     only) the same poll move DOES change the version, proving the fix.
  6. Flag on: a detail that changes state_label or taker_credit with the SAME status invalidates the cached list, so
     /api/swaps shows the new value on the next read. With the flag off that same-status change does not move the
     overlay signature (the list lag this fixes).
Usage: python3 tools/swap_v2_round11_cache_test.py"""
import os, sys, tempfile, time

tmp = tempfile.mkdtemp()
os.environ.update(POASCAN_DB=os.path.join(tmp, "r11c.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND8_FIXES", "POASCAN_SWAP_V2_ROUND9_FIXES",
          "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
    os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

from poascan import db   # noqa: E402
db.init()
import importlib   # noqa: E402
SW = importlib.import_module("poascan.swap.api")   # the module (poascan.swap.api) not the __init__ re-export
from poascan import swapflag as SF   # noqa: E402

def flags(round11):
    os.environ["POASCAN_SWAP_V2"] = "1"
    os.environ["POASCAN_SWAP_V2_ROUND10_FIXES"] = "1"   # Round 10 is on in prod; the overlay feature lives in Round 10
    if round11:
        os.environ["POASCAN_SWAP_V2_ROUND11_FIXES"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2_ROUND11_FIXES", None)

def clear_flags():
    for k in ("POASCAN_SWAP_V2", "POASCAN_SWAP_V2_ROUND10_FIXES", "POASCAN_SWAP_V2_ROUND11_FIXES"):
        os.environ.pop(k, None)

# Seed the swapflag with a good body (a 200 copy). content_version reads status/swaps_live/v2_write_ok/v2_take_ok.
def seed_flag(status="live", swaps_live=True, v2_write_ok=True, v2_take_ok=True, body_id_token="A"):
    body = {"status": status, "available": True, "swaps_live": swaps_live, "v2_write_ok": v2_write_ok,
            "v2_take_ok": v2_take_ok, "_tok": body_id_token}
    with SF._lock:
        SF._state.update(body=body, etag="e" + body_id_token, ok_ts=time.time(), err=None)

# ===================================================== test 3: a poll move does not evict a fresh detail copy =========
seed_flag(body_id_token="A")
flags(True)
v_before = SW._version()
# A new POASwap poll: a fresh body object (version() moves on id(body)) and a new ok_ts, but the SAME content fields.
time.sleep(0.01)
seed_flag(body_id_token="B")   # different object + ok_ts; identical status/swaps_live/v2_write_ok/v2_take_ok
v_after = SW._version()
check("3: flag on, a poll move (new body, new ok_ts, same content) leaves _version unchanged", v_before == v_after)
check("3: swapflag.version() really did move on the poll", SF.version()[2] != id({}) and SF.content_version() == ("live", True, True, True))

# a warmed detail copy stays fresh across the poll move: cached_fresh still returns it
DET = "/api/swaps/" + "a" * 64
with SW._rc_lock:
    SW._rc[DET] = (time.time(), SW._version(), ({"offer_id": "a" * 64, "status": "open"}, False, 'W/"d"'))
seed_flag(body_id_token="C")   # another poll move, same content
got = SW.cached_fresh(DET)
check("3: a fresh detail copy survives a poll move (cached_fresh hits)", got is not None and got[0]["offer_id"] == "a" * 64)

# content actually changing (status live -> paused) DOES move the version (the cache must rebuild then)
v_live = SW._version()
seed_flag(status="paused", body_id_token="D")
check("3: a real content change (status live -> paused) does move _version", SW._version() != v_live)
with SW._rc_lock: SW._rc.pop(DET, None)

# contrast: with Round 11 OFF, the same poll move changes the version (the bug this fixes)
seed_flag(status="live", body_id_token="E")
flags(False)
vo_before = SW._version()
time.sleep(0.01)
seed_flag(status="live", body_id_token="F")   # same content, new object + ok_ts
vo_after = SW._version()
check("3: flag off (Round 10 only), a poll move DOES change _version (folds swap_flag_version)", vo_before != vo_after)
clear_flags()

# ===================================================== test 6: same-status detail change invalidates the list ========
flags(True)
with SW._OVERLAY_LOCK:
    SW._OVERLAY.clear()
OID = "b" * 64
moved1 = SW._overlay_remember({"offer_id": OID, "status": "filled", "state_label": "Settling", "taker_credit": None})
sig1 = SW._overlay_sig()
# same status, but state_label and taker_credit changed (a release landed): must report a change and move the signature
moved2 = SW._overlay_remember({"offer_id": OID, "status": "filled", "state_label": "Released", "taker_credit": 12.5})
sig2 = SW._overlay_sig()
check("6: flag on, a same-status field change is reported (drops the /swaps pins)", moved2 is True)
check("6: flag on, the overlay signature moves on a same-status field change (list rebuilds)", sig1 != sig2)
# the overlay then carries the new value onto a stale list row
rows = [{"offer_id": OID, "status": "filled", "state_label": "Settling", "taker_credit": None}]
SW._apply_overlay(rows)
check("6: the new taker_credit is overlaid onto the stale list row", rows[0]["taker_credit"] == 12.5)

# contrast: with Round 11 OFF (Round 10 only), a same-status state_label/credit change does NOT move the signature
flags(False)
with SW._OVERLAY_LOCK:
    SW._OVERLAY.clear()
SW._overlay_remember({"offer_id": OID, "status": "filled", "state_label": "Settling", "taker_credit": None})
so1 = SW._overlay_sig()
SW._overlay_remember({"offer_id": OID, "status": "filled", "state_label": "Released", "taker_credit": 12.5})
so2 = SW._overlay_sig()
check("6: flag off, a same-status field change does NOT move the signature (the lag this fixes)", so1 == so2)
with SW._OVERLAY_LOCK:
    SW._OVERLAY.clear()
clear_flags()

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
