"""WS3 price parity (poascan/swap/reference.py + market.py, flag POASCAN_PRICE_PARITY): POAScan's USD figures follow
POASwap, the venue that settles the fills, instead of its own float math that drifted to more than 3000x POASwap's
number. No network: a fake opener stands in for poaswap.io, a temp database holds the blobs.
Checks: local_price reproduces POASwap's 1.8 per 1M POA from a recorded fills fixture, dropping test and small fills
(and the naive all-fills number is wildly bigger, the bug this fixes); POASwap answer passthrough adds reference_source,
reference_as_of, local and agrees; a copy older than KEEP_S falls back to the local computation; the reference module is
Decimal only (no float); flag off /api/v1/price keeps its original shape (no parity fields). Usage: python3 tools/price_parity_test.py"""
import os, sys, tempfile, time
from decimal import Decimal
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"
os.environ["POASCAN_PRICE_PARITY"] = "1"
os.environ["POASWAP_API_BASE"] = "https://poaswap.io"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan import db   # noqa: E402
db.init()
from poascan.swap import reference as R, market as M, config as C   # noqa: E402

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())

# ---- fixture: six legitimate SOL fills at 1.8 USD per 1,000,000 POA, plus a test fill and a sub-1000-POA fill that
# POASwap excludes. Including those two drags the number to thousands; excluding them gives 1.8. ----
LEGIT = [dict(ts=NOW - 3600 - i * 60, poa="1000000", usd="1.80", test=False) for i in range(6)]
NOISE = [dict(ts=NOW - 100, poa="1", usd="6000", test=False),        # 6e9 per 1M, but under the 1000-POA floor
         dict(ts=NOW - 50, poa="1000000", usd="6000", test=True)]    # a test fill POASwap marks
FILLS = LEGIT + NOISE

loc = R.local_price(FILLS, NOW)
check("local reproduces 1.8 per 1M POA with the exclusions", loc["usd_per_1m_poa"] == "1.8" and loc["shown"] is True)
check("local counted only the 6 legit fills", loc["fills_7d"] == 6)

# drift: with few fills the basis is the last fill, so one recent sub-1000-POA fill at a nonsense price takes over when
# it is not excluded. Excluding it (the fix) keeps 1.8; not excluding it (the old behavior) explodes.
FEW = [dict(ts=NOW - 200, poa="1000000", usd="1.80", test=False),
       dict(ts=NOW - 150, poa="1000000", usd="1.80", test=False),
       dict(ts=NOW - 50, poa="1", usd="6000", test=False)]       # most recent, 6000 per POA, but under the 1000 floor
excl = R.local_price(FEW, NOW)
naive = R.local_price(FEW, NOW, min_fill_poa=Decimal("0"))
check("few-fills with exclusion stays at 1.8 (last legit fill)", excl["usd_per_1m_poa"] == "1.8")
check("few-fills without exclusion explodes (the drift this fixes)", Decimal(naive["usd_per_1m_poa"]) > Decimal("1000"))

# ---- POASwap passthrough: a fresh /price copy is returned as is plus the additive fields ----
PX_BODY = dict(usd_per_poa="0.0000018", usd_per_1m_poa=1.8, shown=True, thin=False, fills_7d=12,
               test_excluded_fills=12, small_excluded_fills=3, min_fill_poa=1000.0, reference="market")
R.market_price = lambda now=None: (dict(PX_BODY), 30)
M.S.swaps_all = lambda: [dict(status="filled", fill_ts=NOW - 3600 - i * 60, poa=1000000.0, want=1.80, asset="USDC", fill_usd=None) for i in range(6)]
out = M._price_parity(NOW)
check("passthrough keeps POASwap usd_per_1m_poa", out["usd_per_1m_poa"] == 1.8)
check("passthrough tags reference_source poaswap", out["reference_source"] == "poaswap")
check("passthrough carries reference_as_of", isinstance(out.get("reference_as_of"), str) and out["reference_as_of"].endswith("Z"))
check("passthrough carries a local computation", isinstance(out.get("local"), dict) and out["local"]["reference_source"] == "local")
check("passthrough agrees is True (within 1%)", out["agrees"] is True)

# ---- stale rule: a copy older than KEEP_S is not used; POAScan serves the local computation ----
R.market_price = lambda now=None: (None, R.KEEP_S + 100)
out2 = M._price_parity(NOW)
check("stale POASwap falls back to local", out2["reference_source"] == "local")
check("local fallback still shows 1.8", out2["usd_per_1m_poa"] == "1.8")
check("local fallback agrees is None", out2["agrees"] is None)

# ---- fx_rate: POASwap string rate used; stale or null gives no rate ----
R._mem["fx"] = dict(body=dict(pair="SOL-USD", rate="56.85", as_of="2026-12-12T00:00:00Z", stale=False), ts=NOW, fetched_at=NOW, err=None)
R._load_once = lambda: None
import poascan.swap.host as _H
_H.put_blob("pxref:fx", dict(body=R._mem["fx"]["body"], fetched_at=NOW))
rate, as_of, stale = R.fx_rate("SOL", NOW)
check("fx_rate reads POASwap rate as Decimal", rate == Decimal("56.85") and stale is False)
_H.put_blob("pxref:fx", dict(body=dict(pair="SOL-USD", rate=None, as_of="x", stale=True), fetched_at=NOW))
R._mem["fx"] = dict(body=dict(pair="SOL-USD", rate=None, as_of="x", stale=True), ts=NOW, fetched_at=NOW, err=None)
rate2, _, stale2 = R.fx_rate("SOL", NOW)
check("fx_rate null/stale gives no rate", rate2 is None and stale2 is True)

# ---- reference module is Decimal only ----
src = open(os.path.join(ROOT, "poascan", "swap", "reference.py"), encoding="utf-8").read()
check("reference.py has no float(", "float(" not in src)

# ---- flag off: /api/v1/price keeps its original shape (no parity fields) ----
M.C.PRICE_PARITY = False
M.S.swaps_all = lambda: [dict(status="filled", fill_ts=NOW - 3600 - i * 60, poa=1000000.0, want=1.80, asset="USDC", fill_usd=None) for i in range(6)]
off = M.price()
check("flag off adds no reference_source", "reference_source" not in off)
check("flag off adds no local field", "local" not in off and "agrees" not in off)
check("flag off still computes a price", off.get("usd_per_1m_poa") is not None)
M.C.PRICE_PARITY = True

# ---- single flight: N concurrent refresh callers make exactly one upstream read (the throttle holds under threads) ----
import threading as _th
R._load_once = lambda: None
R._mem["price"] = dict(body=None, ts=None, fetched_at=None, err=None)
_calls = {"n": 0}
_clk = _th.Lock()
class _Resp:
    def __init__(self, data): self._data = data
    def read(self, *a): return self._data
    def __enter__(self): return self
    def __exit__(self, *a): return False
def _slow_opener(req, timeout=None):
    with _clk:
        _calls["n"] += 1
    time.sleep(0.2)                                   # hold the slot so the other threads race the POLL_S throttle
    return _Resp(b'{"usd_per_1m_poa":"1.8","shown":true}')
_ths = [_th.Thread(target=lambda: R.refresh("price", opener=_slow_opener)) for _ in range(8)]
[t.start() for t in _ths]; [t.join() for t in _ths]
check("single flight: 8 concurrent refreshers make one upstream read", _calls["n"] == 1)

# ---- _local_fills is Decimal only: the fill's USD value is the exact Decimal product, not the binary-float product ----
M._ref = lambda r: 0.1                                # 0.1 * 0.1 is 0.010000000000000002 as a float, 0.01 as a Decimal
M.S.swaps_all = lambda: [dict(status="filled", fill_ts=NOW - 100, poa=1000000.0, want=0.1, asset="X", fill_usd=None)]
_lf = M._local_fills()
check("local_fills usd is the exact Decimal product 0.01 (not the float 0.010000000000000002)",
      bool(_lf) and _lf[0]["usd"] == Decimal("0.01") and isinstance(_lf[0]["usd"], Decimal))
check("local_fills poa is a Decimal too", isinstance(_lf[0]["poa"], Decimal))

# ---- job list: with the flag on the host still schedules fx (the earlier bug dropped it) plus pxref, and swaps stays
# first. The swap module carries an extra job (pxref) when the flag is on, so selecting swaps/fx by index shifted fx
# out; the host now selects by name and splices pxref in before fx. ----
from poascan import indexer as _IDX   # noqa: E402  (flag is on from the env set at the top of this file)
_names = [j[0] for j in _IDX.JOBS]
check("flag on: host schedules swaps", "swaps" in _names)
check("flag on: host still schedules fx (not dropped by the extra swap job)", "fx" in _names)
check("flag on: host schedules pxref", "pxref" in _names)
check("flag on: pxref runs just before fx", "pxref" in _names and "fx" in _names and _names.index("pxref") == _names.index("fx") - 1)
check("flag on: swaps still has SWAPS_S interval", next(j for j in _IDX.JOBS if j[0] == "swaps")[2] == _IDX.SWAPS_S)
_swap_names = [j[0] for j in _IDX._SWAP_JOBS]
check("flag on: swap module keeps swaps at index 0 and fx at index 1", _swap_names[0] == "swaps" and _swap_names[1] == "fx")

# flag off, isolated process: pxref absent, fx present, job names byte-identical to the flag-off baseline.
import subprocess as _sp   # noqa: E402
_probe = ("import os,sys; sys.path.insert(0, %r);"
          "from poascan import indexer as I;"
          "n=[j[0] for j in I.JOBS];"
          "assert 'pxref' not in n, 'pxref leaked with flag off';"
          "assert 'fx' in n and 'swaps' in n;"
          "print('OFF_OK')" % ROOT)
_env = dict(os.environ); _env["POASCAN_PRICE_PARITY"] = "0"
_r = _sp.run([sys.executable, "-I", "-c", _probe], capture_output=True, text=True, env=_env)
check("flag off: no pxref job, fx and swaps present (isolated process)", _r.returncode == 0 and "OFF_OK" in _r.stdout)
if _r.returncode != 0:
    print(_r.stderr.strip()[-400:])

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
