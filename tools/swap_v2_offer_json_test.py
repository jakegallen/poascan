"""Swap v2 per-offer detail, end to end through offer_json, flag on and off (docs/specs/emblem-build-proposal.md
workstream 9, POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database: the swap store, host and state modules are replaced with small
in-memory fakes so offer_json runs over a synthetic archive. This is the integration test the per-helper tests
(swap_v2_rows_test, swap_v2_fill_test, swap_v2_release_test) do not cover: it drives the real
poascan.swap.api.offer_json and proves the whole detail, not one helper.

Covers:
  * flag off: offer_json carries none of version, release_mode, proof, payer or release; the detail is byte-identical
    to the pre-WS9 output (the on detail minus the WS9 keys equals the off detail, and the events list is unchanged).
  * flag on, an attested v2 fill: version 2, release_mode attested, proof {chain, ref, raw} and payer bound from the
    taker's verified chains map, and a release block (external_final_k, deadlines) with no release_eligible until a
    qualifying count is known.
  * flag on, a v1 offer whose archived fill body still carries a proof dict: version 1, release_mode receipt, and no
    proof, payer or release (the version gate holds, so a v1 detail is not enriched up).
  * flag on, an offer with no stored swap-offer body: version 1 (never guessed up to v2).

Run: python3 tools/swap_v2_offer_json_test.py"""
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

import importlib
from poascan import swapv2 as V2
API = importlib.import_module("poascan.swap.api")   # the module object (poascan.swap.api names the api() function)

# WS9 keys the flag adds to the offer dict; everything else must match the flag-off detail byte for byte.
WS9_KEYS = {"version", "release_mode", "proof", "payer", "release"}

# A v2 attested native-SOL offer, filled, with a swap-fill body carrying an on-chain proof. The taker's verified
# chains map has a solana address, so payer binds; the maker's does not.
V2_OID = "a" * 64
V1_OID = "b" * 64
NOBODY_OID = "c" * 64
TAKER = "poa1taker"
MAKER = "poa1maker"
TAKER_SOL = "SoLTaKeRaddr1111111111111111111111111111111"

FILL_TS = 1797020000
EXPIRES_TS = 1797024600
PARAMS = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1800, "swap_v2_att_skew_s": 300}

OFFERS = {
    V2_OID: dict(offer_id=V2_OID, maker=MAKER, taker=TAKER, status="filled", poa=100.0, fee_bp=100,
                 fill_txid="filltx_v2", fill_ts=FILL_TS, expires_ts=EXPIRES_TS),
    V1_OID: dict(offer_id=V1_OID, maker=MAKER, taker=TAKER, status="filled", poa=50.0, fee_bp=100,
                 fill_txid="filltx_v1", fill_ts=FILL_TS, expires_ts=EXPIRES_TS),
    NOBODY_OID: dict(offer_id=NOBODY_OID, maker=MAKER, taker=TAKER, status="open", expires_ts=EXPIRES_TS),
}

# Archived swap-offer bodies: V2 is an attested native-SOL offer; V1 is a plain receipt offer; NOBODY has no body.
OFFER_BODIES = {
    V2_OID: {"v": 2, "release": "attested", "want": {"asset": "SOL", "chain": "solana"}},
    V1_OID: {"want": {"asset": "SOL", "chain": "solana"}},
}

# Archived swap-fill bodies: both carry a proof dict. Only the v2 offer's proof is surfaced (the version gate drops
# the v1 one), which is exactly what proves the gate.
FILL_BODIES = {
    V2_OID: {"proof": {"chain": "solana", "ref": "5xProofRefV2", "raw": "5xProofRefV2"}},
    V1_OID: {"proof": {"chain": "solana", "ref": "5xProofRefV1", "raw": "5xProofRefV1"}},
}

EVENTS = {
    V2_OID: [dict(offer_id=V2_OID, txid="offertx_v2", kind="swap-offer", addr=MAKER, ts=FILL_TS - 100, final=1, dropped=0),
             dict(offer_id=V2_OID, txid="filltx_v2", kind="swap-fill", addr=TAKER, ts=FILL_TS, final=1, dropped=0)],
    V1_OID: [dict(offer_id=V1_OID, txid="offertx_v1", kind="swap-offer", addr=MAKER, ts=FILL_TS - 100, final=1, dropped=0),
             dict(offer_id=V1_OID, txid="filltx_v1", kind="swap-fill", addr=TAKER, ts=FILL_TS, final=1, dropped=0)],
    NOBODY_OID: [dict(offer_id=NOBODY_OID, txid="offertx_c", kind="swap-offer", addr=MAKER, ts=FILL_TS - 100, final=1, dropped=0)],
}

CHAINS = {TAKER: {"solana": {"verified": True, "addr": TAKER_SOL}}}


class FakeStore:
    def offer(self, oid):
        r = OFFERS.get(oid)
        return dict(r) if r else None
    def events(self, oid):
        return [dict(e) for e in EVENTS.get(oid, [])]
    def events_all(self):
        return {oid: [dict(e) for e in evs] for oid, evs in EVENTS.items()}
    def chains(self):
        return CHAINS
    def receipt_signed(self):
        return set()
    def fill_submitted(self):
        return set()
    def offer_bodies(self, oids):
        return {o: OFFER_BODIES[o] for o in oids if o in OFFER_BODIES}
    def fill_body(self, oid):
        return FILL_BODIES.get(oid)


class FakeHost:
    # The real host hooks delegate straight to swapv2; mirror that so the flag and the detectors are the real ones.
    swap_v2_on = staticmethod(V2.swap_v2_on)
    swap_v2_version = staticmethod(V2.detect_version)
    swap_v2_parse_fill = staticmethod(V2.parse_fill)
    swap_v2_release_view = staticmethod(V2.release_view)
    def params(self):
        return dict(PARAMS)
    def tx_marks(self, txids):
        return {}
    def escrow_refunds(self):
        return {}


class FakeState:
    # The real correct() applies segment-boundary fixes via optional host hooks; with none it is a no-op over the row,
    # which is faithful for a synthetic, already-correct offer. The test is about the WS9 detail, not correction.
    def correct(self, rows):
        return rows


API.S = FakeStore()
API.H = FakeHost()
API.ST = FakeState()


def detail(oid, flag):
    if flag:
        os.environ["POASCAN_SWAP_V2"] = "1"
    else:
        os.environ.pop("POASCAN_SWAP_V2", None)
    try:
        return API.offer_json(oid)
    finally:
        os.environ.pop("POASCAN_SWAP_V2", None)


# --- flag off: no WS9 keys, and the detail is byte-identical to the on detail minus those keys ---
off = detail(V2_OID, False)
on = detail(V2_OID, True)
check("off: detail is a dict with offer and events", isinstance(off, dict) and "offer" in off and "events" in off)
check("off: no WS9 keys on the offer", not (WS9_KEYS & set(off["offer"])))
check("on: events identical to off", on["events"] == off["events"])
check("on minus WS9 keys equals the off offer (byte-identical off)",
      {k: v for k, v in on["offer"].items() if k not in WS9_KEYS} == off["offer"])

# --- flag on, attested v2 fill: version, release_mode, proof, payer, release ---
o = on["offer"]
check("on v2: version 2", o.get("version") == 2)
check("on v2: release_mode attested", o.get("release_mode") == "attested")
check("on v2: proof chain/ref/raw", o.get("proof") == {"chain": "solana", "ref": "5xProofRefV2", "raw": "5xProofRefV2"})
check("on v2: payer bound from taker chains", o.get("payer") == TAKER_SOL)
rel = o.get("release") or {}
check("on v2: release.external_final_k is 3", rel.get("external_final_k") == 3)
check("on v2: release.deadlines present", isinstance(rel.get("deadlines"), dict) and rel["deadlines"].get("fill_deadline_ts") == EXPIRES_TS + 600)
check("on v2: no release_eligible until a qualifying count is known", "release_eligible" not in rel)

# --- flag on, a v1 offer whose fill body carries a proof: version 1, no proof/payer/release (the version gate holds) ---
on_v1 = detail(V1_OID, True)["offer"]
off_v1 = detail(V1_OID, False)["offer"]
check("on v1: version 1", on_v1.get("version") == 1)
check("on v1: release_mode receipt", on_v1.get("release_mode") == "receipt")
check("on v1: no proof (version gate holds even with a proof body)", "proof" not in on_v1)
check("on v1: no payer", "payer" not in on_v1)
check("on v1: no release block", "release" not in on_v1)
check("off v1: no WS9 keys", not (WS9_KEYS & set(off_v1)))
check("v1 on minus WS9 equals v1 off", {k: v for k, v in on_v1.items() if k not in WS9_KEYS} == off_v1)

# --- flag on, no stored swap-offer body: version 1, never guessed up ---
on_nobody = detail(NOBODY_OID, True)["offer"]
check("on no-body: version 1 (never guessed up to v2)", on_nobody.get("version") == 1)
check("on no-body: no proof or release", "proof" not in on_nobody and "release" not in on_nobody)

print()
if fails:
    print("FAILED %d check(s): %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("all swap_v2 offer_json checks passed")
