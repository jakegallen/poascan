"""WS34 (pre-mainnet hardening) item 3: bounded reservation staleness (fail closed) and fair, non-dust-first,
round-robin intent reads, behind POASCAN_PRE_MAINNET_HARDENING. No network: the indexer fetch and the host hooks are
monkeypatched. Models tools/swap_v2_intents_fetch_test.py and tools/swap_v2_reservation_test.py.

Tests (spec jakegallen/poascan#323):
  1. Flag on: a failed intents refresh with a last-good copy older than V2_INTENTS_TTL_S returns the stale sentinel
     (not the old rows); a NOT_MODIFIED refresh keeps the copy fresh; flag off returns the last good copy as today.
  2. Flag on: _apply_v2_reservation sets reservation_stale true and takeable false on a stale read (fail closed).
  3. Flag on: 25 dust open v2 offers do not starve a non-dust offer (non-dust are read first); round-robin reaches
     offers skipped in an earlier build. Flag off: list order, no reservation_stale field.
Usage: python3 tools/pre_mainnet_reservation_test.py"""
import os, sys, tempfile, time

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_SWAP_V2"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

import importlib   # noqa: E402
from poascan import db   # noqa: E402
db.init()
from poascan import indexer as I   # noqa: E402
from poascan.swap import host_poascan as HP   # noqa: E402
API = importlib.import_module("poascan.swap.api")        # the submodule (the package __init__ binds `api` to the function)
APIHOST = importlib.import_module("poascan.swap.host")   # the host door api reads through (mirrors host_poascan)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

OID = "a" * 64
NOW = time.time()

# ---------- host_poascan.swap_v2_intents stale sentinel (hardening reads the env flag directly) ----------
def _seed_old(age):
    HP._V2_INTENTS.clear()
    HP._v2_intents_store(OID, NOW - age, [])   # an empty "free" copy, age seconds old

_orig_fetch = I.fetch
def _boom(*a, **k):
    raise I.Busy("busy") if hasattr(I, "Busy") else Exception("busy")

try:
    I.fetch = _boom
    # flag OFF: a failed read returns the last good (empty) copy, byte-identical to 405cd558
    os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "0"
    _seed_old(300)
    off = HP.swap_v2_intents(OID)
    check("flag off: failed read returns the last good copy (an empty list), not the stale sentinel",
          off == [] and off is not HP.V2_INTENTS_STALE)
    # flag ON: a failed read with a copy older than the TTL returns the stale sentinel
    os.environ["POASCAN_PRE_MAINNET_HARDENING"] = "1"
    _seed_old(300)
    on = HP.swap_v2_intents(OID)
    check("flag on: failed read with a past-TTL copy returns V2_INTENTS_STALE (fail closed)",
          on is HP.V2_INTENTS_STALE)
    # flag ON: a copy within the TTL is served before the fetch (fresh), unchanged
    _seed_old(5)
    fresh = HP.swap_v2_intents(OID)
    check("flag on: a copy within the TTL is served as current (no stale sentinel)",
          fresh == [])
    # flag ON: no copy at all and a failed read also gives the stale sentinel
    HP._V2_INTENTS.clear()
    none = HP.swap_v2_intents(OID)
    check("flag on: a failed read with no copy at all gives V2_INTENTS_STALE", none is HP.V2_INTENTS_STALE)
    # flag ON: a NOT_MODIFIED refresh of a past-TTL copy keeps it fresh (not stale)
    def _nm(*a, **k):
        return I.NOT_MODIFIED
    I.fetch = _nm
    _seed_old(300)
    nm = HP.swap_v2_intents(OID)
    check("flag on: NOT_MODIFIED refresh keeps the copy current (returns the rows, not stale)", nm == [])
finally:
    I.fetch = _orig_fetch

# ---------- api._apply_v2_reservation: stale fail-closed + fair order ----------
_STALE = object()
APIHOST.V2_INTENTS_STALE = _STALE
_h = {"on": True}
APIHOST.swap_pre_mainnet_hardening_on = lambda: _h["on"]
# the pure reservation fields: a free (empty) read is takeable past the cutoff
APIHOST.swap_v2_reservation_fields = lambda intents, chain, exp, now: {"takeable": True}

def _open_v2(oid, poa, created):
    return {"offer_id": oid, "version": 2, "status": "open", "poa": poa, "chain": "solana",
            "expires_ts": int(NOW) + 100000, "created_ts": created}

# stale read for every offer: reservation_stale true, takeable false
APIHOST.swap_v2_intents = lambda oid: _STALE
rows = [_open_v2("x" * 64, 5000.0, int(NOW))]
API._apply_v2_reservation(rows, now=NOW)
check("flag on: a stale intents read sets reservation_stale true and takeable false (fail closed)",
      rows[0].get("reservation_stale") is True and rows[0].get("takeable") is False)

# fair order: 25 dust + 5 non-dust; the 5 non-dust must be read within the V2_INTENTS_MAX budget
read_order = []
APIHOST.swap_v2_intents = lambda oid: (read_order.append(oid) or [])   # a free read, records the id
dust = [_open_v2(f"d{i:062d}"[:64], 10.0, int(NOW) - i) for i in range(25)]
nondust = [_open_v2(f"n{i:062d}"[:64], 5000.0, int(NOW) - i) for i in range(5)]
API._V2_RESV_ROT[0] = 0
rows2 = dust + nondust
read_order.clear()
API._apply_v2_reservation(rows2, now=NOW)
nd_ids = {r["offer_id"] for r in nondust}
check("flag on: all 5 non-dust offers are read within the budget (dust does not starve them)",
      nd_ids.issubset(set(read_order)))
check("flag on: the non-dust offers are read before any dust offer",
      [o for o in read_order if o in nd_ids] == read_order[:5])

# round-robin: build 1 reads the first 25 of (nondust+dust); a later build reaches dust it skipped.
API._V2_RESV_ROT[0] = 0
many_dust = [_open_v2(f"m{i:062d}"[:64], 10.0, int(NOW) - i) for i in range(40)]
b1 = []
APIHOST.swap_v2_intents = lambda oid: (b1.append(oid) or [])
API._apply_v2_reservation([dict(r) for r in many_dust], now=NOW)
b2 = []
APIHOST.swap_v2_intents = lambda oid: (b2.append(oid) or [])
API._apply_v2_reservation([dict(r) for r in many_dust], now=NOW)
check("flag on: round-robin reaches offers skipped in the first build",
      bool(set(b2) - set(b1)))

# flag off: list order, no reservation_stale field
_h["on"] = False
APIHOST.swap_v2_intents = lambda oid: _STALE   # off path: a sentinel is treated as None (left as-is)
rows3 = [_open_v2("y" * 64, 5000.0, int(NOW))]
API._apply_v2_reservation(rows3, now=NOW)
check("flag off: a sentinel read leaves the row unchanged (no reservation_stale field)",
      "reservation_stale" not in rows3[0])

print("\nall ok" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
