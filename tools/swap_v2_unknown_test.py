"""Swap v2 unknown tx type classifier (docs/specs/emblem-build-proposal.md workstream 9, POASCAN_SWAP_V2, off by
default).

Pure, in-process, no network and no database. Covers the unknown-tx-type helpers a later wiring commit will read into
/api/health indexer.unknown_types and /api/protocol engine_strings: is_known_type, unknown_type_rows and
engine_strings, over tx_counts()-style [{"type", "n"}] rows. The indexer already stores every tx under its own type, so
these only classify a stored type against the recognized vocabulary (ENGINE_TYPES, or a caller set) so a new minepoa
v0.158 type is surfaced generically rather than silently ignored. The module stays unwired, so 146 OpenAPI paths and 63
MCP tools are unchanged whether POASCAN_SWAP_V2 is off or on.

Run: python3 tools/swap_v2_unknown_test.py"""
import os, sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
os.environ.pop("POASCAN_SWAP_V2", None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import swapv2 as V2

# ---- is_known_type: recognized vocabulary, fails safe to unknown ----
check("a recognized type is known (join)", V2.is_known_type("join") is True)
check("swap-offer is known", V2.is_known_type("swap-offer") is True)
check("swap-fill is known", V2.is_known_type("swap-fill") is True)
check("attest-batch is known", V2.is_known_type("attest-batch") is True)
check("an unseen type is unknown (swap-settle)", V2.is_known_type("swap-settle") is False)
check("whitespace-insensitive (' join' is known)", V2.is_known_type(" join") is True)
check("blank type is unknown", V2.is_known_type("   ") is False)
check("empty type is unknown", V2.is_known_type("") is False)
check("non-string type is unknown (None)", V2.is_known_type(None) is False)
check("non-string type is unknown (int)", V2.is_known_type(7) is False)
check("a caller known set overrides the default (only foo known)", V2.is_known_type("foo", known={"foo"}) is True and V2.is_known_type("join", known={"foo"}) is False)
check("a bare-string known set names one type, not its characters", V2.is_known_type("join", known="join") is True and V2.is_known_type("jo", known="join") is False)
check("a dict known set names its keys", V2.is_known_type("foo", known={"foo": 1, "bar": 2}) is True and V2.is_known_type("join", known={"foo": 1}) is False)
check("a generator known set is materialized, not dropped to the default", V2.is_known_type("foo", known=(t for t in ["foo", "bar"])) is True and V2.is_known_type("join", known=(t for t in ["foo"])) is False)
check("a set view (dict.keys()) is a known set", V2.is_known_type("foo", known={"foo": 1}.keys()) is True)
check("a non-iterable known falls back to the default (join stays known)", V2.is_known_type("join", known=7) is True)
check("a bytes known falls back to the default (not its byte values)", V2.is_known_type("join", known=b"foo") is True)
check("a dict-keyed known set reclassifies rows", V2.unknown_type_rows([{"type": "join", "n": 2}], known={"foo": 1}) == [{"type": "join", "n": 2}])

# ---- drift guard: every type the rest of the code already names reads known (ENGINE_TYPES cannot fall behind) ----
from poascan.htmlcache import TX_TYPES as _TXT
from poascan.swap.api import EVENT as _EVT
check("every /chain/txs filter type (htmlcache.TX_TYPES) is known", all(V2.is_known_type(t) for t in _TXT))
check("every swap lifecycle key (swap/api.py EVENT) is known", all(V2.is_known_type(t) for t in _EVT))
check("swap-cancel (a real indexed ledger type) is known", V2.is_known_type("swap-cancel") is True)

# ---- unknown_type_rows: the /api/health indexer.unknown_types rows ----
ROWS = [
    {"type": "join", "n": 1200},            # known, dropped
    {"type": "swap-offer", "n": 40},        # known, dropped
    {"type": "swap-settle", "n": 7},        # unknown
    {"type": "mystery", "n": 3},            # unknown
]
check("only unknown types are returned", V2.unknown_type_rows(ROWS) == [{"type": "swap-settle", "n": 7}, {"type": "mystery", "n": 3}])
check("sorted by count desc then type asc", V2.unknown_type_rows([{"type": "bbb", "n": 2}, {"type": "aaa", "n": 2}, {"type": "ccc", "n": 9}]) == [{"type": "ccc", "n": 9}, {"type": "aaa", "n": 2}, {"type": "bbb", "n": 2}])
check("repeats of the same unknown type sum", V2.unknown_type_rows([{"type": "zz", "n": 2}, {"type": "zz", "n": 5}]) == [{"type": "zz", "n": 7}])
check("all-known rows read []", V2.unknown_type_rows([{"type": "join", "n": 1}, {"type": "grade", "n": 2}]) == [])
check("empty rows read []", V2.unknown_type_rows([]) == [])
check("non-list input reads []", V2.unknown_type_rows("x") == [])
check("None input reads []", V2.unknown_type_rows(None) == [])
check("a blank type row is dropped", V2.unknown_type_rows([{"type": "   ", "n": 9}, {"type": "zz", "n": 1}]) == [{"type": "zz", "n": 1}])
check("a non-string type row is dropped", V2.unknown_type_rows([{"type": 5, "n": 9}, {"type": "zz", "n": 1}]) == [{"type": "zz", "n": 1}])
check("a non-dict row is dropped", V2.unknown_type_rows(["x", {"type": "zz", "n": 1}]) == [{"type": "zz", "n": 1}])
check("a bool count reads 0", V2.unknown_type_rows([{"type": "zz", "n": True}]) == [{"type": "zz", "n": 0}])
check("a float count reads 0", V2.unknown_type_rows([{"type": "zz", "n": 2.5}]) == [{"type": "zz", "n": 0}])
check("a negative count reads 0", V2.unknown_type_rows([{"type": "zz", "n": -4}]) == [{"type": "zz", "n": 0}])
check("a missing count reads 0", V2.unknown_type_rows([{"type": "zz"}]) == [{"type": "zz", "n": 0}])
check("whitespace is stripped so ' zz' and 'zz' merge", V2.unknown_type_rows([{"type": " zz", "n": 2}, {"type": "zz", "n": 3}]) == [{"type": "zz", "n": 5}])
check("a caller known set reclassifies (join unknown when only foo known)", V2.unknown_type_rows([{"type": "join", "n": 2}], known={"foo"}) == [{"type": "join", "n": 2}])
check("a generator known set is materialized once, not consumed by the first row", V2.unknown_type_rows([{"type": "foo", "n": 1}, {"type": "foo", "n": 2}], known=(t for t in ["foo"])) == [])
check("a generator known set leaves genuine unknowns surfaced across rows", V2.unknown_type_rows([{"type": "foo", "n": 1}, {"type": "bar", "n": 2}, {"type": "bar", "n": 3}], known=(t for t in ["foo"])) == [{"type": "bar", "n": 5}])

# ---- engine_strings: the /api/protocol summary ----
es = V2.engine_strings(ROWS)
check("engine_strings known is the recognized vocabulary sorted", es["known"] == sorted(V2.ENGINE_TYPES))
check("engine_strings seen is the distinct types seen sorted", es["seen"] == ["join", "mystery", "swap-offer", "swap-settle"])
check("engine_strings unknown is seen minus recognized sorted", es["unknown"] == ["mystery", "swap-settle"])
no_rows = V2.engine_strings()
check("engine_strings with no rows: seen and unknown empty", no_rows["seen"] == [] and no_rows["unknown"] == [] and no_rows["known"] == sorted(V2.ENGINE_TYPES))
check("engine_strings drops blank and non-string seen types", V2.engine_strings([{"type": "  "}, {"type": 3}, {"type": "zz"}])["seen"] == ["zz"])
check("engine_strings whitespace is stripped in seen", V2.engine_strings([{"type": " join"}])["seen"] == ["join"])
check("engine_strings non-list input: seen empty", V2.engine_strings("x")["seen"] == [])
es2 = V2.engine_strings(ROWS, known={"join"})
check("engine_strings honours a caller known set", es2["known"] == ["join"] and es2["unknown"] == ["mystery", "swap-offer", "swap-settle"])

# ---- flag parity: the module is unwired, so the flag does not change this pure surface ----
os.environ["POASCAN_SWAP_V2"] = "1"
import importlib
importlib.reload(V2)
check("unknown_type_rows is identical with the flag on (unwired module)", V2.unknown_type_rows(ROWS) == [{"type": "swap-settle", "n": 7}, {"type": "mystery", "n": 3}])
os.environ.pop("POASCAN_SWAP_V2", None)

if fails:
    print("\n%d FAILED" % len(fails))
    sys.exit(1)
print("\nall ok")
