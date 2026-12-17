"""Swap v2 fill outcome: refunded dead-fill vs settling vs released (docs/specs/emblem-build-proposal.md workstream 9
S11.1, POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers three things the flag turns on:
  * swapv2.fill_outcome: the refunded_dead_fill / released / settling decision over synthetic inputs, including a
    refund that wins over a node-filled release and a missing param that never trivially releases.
  * api._apply_v2_outcome: a v2 filled row's money-facing fields (state_label, money_moved, taker_credit, refund_at,
    outcome). A v1 row and a non-filled row are left untouched, so /api/v1/swaps is byte-identical with the flag off.
  * market.v2_refunded_ids: which filled rows drop out of price, volume, trade counts and pnl. With the flag off it is
    the empty set (every fills computation byte-identical); on, only v2 offers that carry an escrow refund are dropped.

Uses the two live dead-fill ids from the S11 audit as fixtures (a9d68e89..., 0af4de6a...). Route-shape parity with the
flag off is already proven by tools/swap_v2_route_test.py.

Run: python3 tools/swap_v2_outcome_test.py"""
import os
import sys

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
import poascan.swap.api  # noqa: F401  (the package re-exports the api() function under the same name, so fetch the module from sys.modules)
A = sys.modules["poascan.swap.api"]
from poascan.swap import market as M
import poascan.swap.host as H
import poascan.swap.store as ST

A_ID = "a9d68e89200b458af88ee40bef1480fb735349bdf14e264e18ac4651ae03e98f"
B_ID = "0af4de6a013b6bb0548c19460a52a98e02d065a36846002d798f22d35eb041c2"

# Params with the real v2 cutoffs so deadlines() resolves a finite D.
PARAMS = {"swap_v2_settle_grace_s": 3600, "swap_v2_attest_window_s": 3600, "swap_v2_att_skew_s": 600, "external_final_k": 3}
EXP = 1_000_000                              # an offer's expires_ts
D = EXP + 3600 + 3600                        # attest deadline D = expires + grace + window

# ---------------- swapv2.fill_outcome ----------------
check("refund wins even when node filled", V2.fill_outcome(True, True, D + 10, EXP, PARAMS) == "refunded_dead_fill")
check("refund wins before the deadline", V2.fill_outcome(True, True, EXP, EXP, PARAMS) == "refunded_dead_fill")
check("node filled, deadline passed -> released", V2.fill_outcome(False, True, D + 1, EXP, PARAMS) == "released")
check("node filled, k attesters -> released", V2.fill_outcome(False, True, EXP, EXP, PARAMS, 3) == "released")
check("node filled, below k, pre-deadline -> settling", V2.fill_outcome(False, True, EXP, EXP, PARAMS, 2) is None)
check("node not filled, no refund -> settling", V2.fill_outcome(False, False, D + 1, EXP, PARAMS) is None)
check("missing params: deadline alone never releases", V2.fill_outcome(False, True, D + 999, EXP, {}) is None)
check("missing params: a real count still releases", V2.fill_outcome(False, True, EXP, EXP, {}, 3) == "released")
check("bool now is not a number", V2.fill_outcome(False, True, True, EXP, PARAMS) is None)

# ---------------- api._apply_v2_outcome ----------------
def row(**kw):
    base = dict(state_label="Released", money_moved=True, taker_credit=24.75, taker_credit_at="2026-01-01T00:00:00Z",
                taker_credit_txid="tx", status="filled", node_state="filled", expires_ts=EXP, version=2)
    base.update(kw); return base

# refunded dead fill: escrow_refund join present, node still reads filled
r_ref = row(offer_id=A_ID, escrow_refund={"offer": A_ID, "amount": 24.75, "close_ts": "2026-02-02T02:02:02Z"})
# a true release: no escrow_refund and the deadline has passed (now defaults to time.time() >> D here)
r_rel = row(offer_id="rel")
# settling: node filled, no refund, before the deadline, and no qualifying count -> Settling
r_set = row(offer_id="set", expires_ts=2_000_000_000)   # far-future expiry so D is in the future
# a v1 filled row must be untouched
r_v1 = row(offer_id="v1", version=1)
# a non-filled v2 row must be untouched
r_open = row(offer_id="open", status="open", node_state=None, state_label="Open", money_moved=False, taker_credit=None)

rows = [r_ref, r_rel, r_set, r_v1, r_open]
A._apply_v2_outcome(rows, PARAMS)

check("refunded: state_label Refunded", r_ref["state_label"] == "Refunded")
check("refunded: outcome refunded_dead_fill", r_ref.get("outcome") == "refunded_dead_fill")
check("refunded: money_moved false", r_ref["money_moved"] is False)
check("refunded: taker_credit null", r_ref["taker_credit"] is None and r_ref["taker_credit_at"] is None and r_ref["taker_credit_txid"] is None)
check("refunded: refund_at is the close time", r_ref.get("refund_at") == "2026-02-02T02:02:02Z")
check("released: state_label Released", r_rel["state_label"] == "Released")
check("released: outcome released", r_rel.get("outcome") == "released")
check("released: money_moved and taker_credit kept", r_rel["money_moved"] is True and r_rel["taker_credit"] == 24.75)
check("settling: state_label Settling", r_set["state_label"] == "Settling")
check("settling: no outcome field", "outcome" not in r_set)
check("v1 filled row untouched", r_v1["state_label"] == "Released" and "outcome" not in r_v1 and r_v1["money_moved"] is True)
check("non-filled v2 row untouched", r_open["state_label"] == "Open" and "outcome" not in r_open)

# ---------------- market.v2_refunded_ids ----------------
_orig_er = getattr(H, "escrow_refunds", None)
_orig_ob = ST.offer_bodies
# NODE_ID: a dead fill the node reads 'filled' while the ledger status has not caught up to 'filled' yet. The refund
# set must use the same final-fill test _apply_v2_outcome uses (status 'filled' OR node_state 'filled'), so this row
# drops out of price/volume/counts/pnl too, not just the status-'filled' rows.
NODE_ID = "bdeef1227c6a4d6f9e2d3b4a5c6d7e8f90112233445566778899aabbccddeeff0"
REFUNDS = {A_ID: {"offer": A_ID, "close_ts": "x"}, B_ID: {"offer": B_ID, "close_ts": "y"},
           NODE_ID: {"offer": NODE_ID, "close_ts": "z"}, "v1off": {"offer": "v1off"}}
BODIES = {
    A_ID: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    B_ID: {"v": 2, "release": "attested", "want": {"asset": "ETH", "chain": "ethereum"}},
    NODE_ID: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    "v1off": {"want": {"asset": "SOL", "chain": "solana"}},   # a receipt offer that also got an escrow refund: not v2, kept
}
H.escrow_refunds = lambda: REFUNDS
ST.offer_bodies = lambda ids: {k: BODIES[k] for k in ids if k in BODIES}

mrows = [
    {"offer_id": A_ID, "status": "filled"},
    {"offer_id": B_ID, "status": "filled"},
    {"offer_id": NODE_ID, "status": "settling", "node_state": "filled"},  # node filled, ledger not yet: still a dead fill
    {"offer_id": "v1off", "status": "filled"},   # v1 + refund: kept (not a v2 dead fill)
    {"offer_id": "plain", "status": "filled"},    # no refund: kept
    {"offer_id": A_ID + "x", "status": "open"},    # not filled: ignored
]
try:
    os.environ.pop("POASCAN_SWAP_V2", None)
    check("flag off: v2_refunded_ids empty despite refunds", M.v2_refunded_ids(mrows) == frozenset())
    os.environ["POASCAN_SWAP_V2"] = "1"
    got = M.v2_refunded_ids(mrows)
    check("flag on: both status-filled v2 dead-fill ids excluded", {A_ID, B_ID} <= got)
    check("flag on: node_state filled (status not filled) dead fill excluded", NODE_ID in got)
    check("flag on: full set is the three v2 dead fills", got == frozenset({A_ID, B_ID, NODE_ID}))
    check("flag on: v1 refund kept", "v1off" not in got)
    check("flag on: unrefunded fill kept", "plain" not in got)
    os.environ["POASCAN_SWAP_V2"] = "true"
    check("flag on (true): same set", M.v2_refunded_ids(mrows) == frozenset({A_ID, B_ID, NODE_ID}))
    H.escrow_refunds = lambda: {}
    check("no refunds published: empty set", M.v2_refunded_ids(mrows) == frozenset())
finally:
    os.environ.pop("POASCAN_SWAP_V2", None)
    if _orig_er is not None:
        H.escrow_refunds = _orig_er
    ST.offer_bodies = _orig_ob

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
