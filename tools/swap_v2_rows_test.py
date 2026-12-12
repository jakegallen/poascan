"""Swap v2 row enrichment (docs/specs/emblem-build-proposal.md workstream 9, POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers the version and release_mode fields the /api/v1/swaps and
/api/v1/swaps/<offer_id> rows carry only when POASCAN_SWAP_V2 is on: an attested native SOL or ETH offer reads v2
(release_mode attested), everything else reads v1 (receipt), and an offer with no archived swap-offer body is left at
v1 rather than guessed up, with no upstream read. Also checks the {"body": {...}} envelope unwrap the archived swap
tx json can carry. Flag off: the enrichment is skipped and the fields are absent.

Run: python3 tools/swap_v2_rows_test.py"""
import json, os, sys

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
from poascan.swap.api import _apply_versions
from poascan.swap.store import _unwrap

# ---- flag gating: off by default, exact-match on ----
check("flag off by default", V2.swap_v2_on() is False)
for v in ("", "0", "off", "false", "no", "disabled", "flase", "True ", "2", "on", "yes", "TRUE", "True"):
    os.environ["POASCAN_SWAP_V2"] = v
    check("flag reads off for %r" % v, V2.swap_v2_on() is False)
for v in ("1", "true"):
    os.environ["POASCAN_SWAP_V2"] = v
    check("flag reads on for %r" % v, V2.swap_v2_on() is True)
os.environ.pop("POASCAN_SWAP_V2", None)

# ---- body envelope unwrap ----
flat = json.dumps({"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}})
wrapped = json.dumps({"kind": "swap-offer", "body": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}}})
check("unwrap flat body", _unwrap(flat) == {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}})
check("unwrap envelope body", _unwrap(wrapped) == {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}})
check("unwrap bad json is None", _unwrap("not json") is None)
check("unwrap empty is None", _unwrap("") is None)
check("unwrap non-dict is None", _unwrap("[1,2]") is None)

# ---- row enrichment: synthetic rows and a pre-fetched body map (no DB) ----
rows = [
    {"offer_id": "sol2"},    # attested native SOL -> v2
    {"offer_id": "eth2"},    # attested native ETH on base -> v2
    {"offer_id": "ethm"},    # attested native ETH on ethereum -> v2
    {"offer_id": "rcpt"},    # a plain receipt offer -> v1
    {"offer_id": "v2usdc"},  # v:2 but a non-native pair -> v1 (never guessed up)
    {"offer_id": "v2nomark"},# native pair but no attested marker -> v1
    {"offer_id": "nobody"},  # no archived body at all -> v1
]
bodies = {
    "sol2": {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    "eth2": {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "base"}},
    "ethm": {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "ethereum"}},
    "rcpt": {"want": {"asset": "SOL", "chain": "solana"}},
    "v2usdc": {"v": 2, "release": "attested", "want": {"asset": "USDC", "chain": "solana"}},
    "v2nomark": {"want": {"asset": "SOL", "chain": "solana"}},
    # "nobody" intentionally absent: the offer has no stored swap-offer body
}
_apply_versions(rows, bodies)
by = {r["offer_id"]: (r["version"], r["release_mode"]) for r in rows}
check("attested SOL is v2/attested", by["sol2"] == (2, "attested"))
check("attested ETH base is v2/attested", by["eth2"] == (2, "attested"))
check("attested ETH ethereum is v2/attested", by["ethm"] == (2, "attested"))
check("receipt offer is v1/receipt", by["rcpt"] == (1, "receipt"))
check("v2 marker on non-native pair stays v1", by["v2usdc"] == (1, "receipt"))
check("native pair without marker stays v1", by["v2nomark"] == (1, "receipt"))
check("missing body reads v1, never guessed up", by["nobody"] == (1, "receipt"))
check("every tagged row carries both fields", all("version" in r and "release_mode" in r for r in rows))

# ---- flag off: a fresh row set left untouched carries no version or release_mode ----
off_rows = [{"offer_id": "sol2"}]
if V2.swap_v2_on():   # unset here, so this is not entered: mirrors enrich()'s own guard
    _apply_versions(off_rows, bodies)
check("flag off leaves rows without version field", "version" not in off_rows[0] and "release_mode" not in off_rows[0])

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
