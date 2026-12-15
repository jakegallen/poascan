"""S9 part 1 (unreleased): the swap guards fail closed on a bad ask, a bad TTL and every swap v2 flow. Offline and hermetic: the pure
validators touch nothing, and the builder cases pass nonce and cid in and use a minepoa stub whose read raises, so a test that
reaches the network fails. Nothing is signed, sent or submitted. Mirrors sdk/js/test/swapguard.test.js."""
import json
import os
import unittest
from decimal import Decimal

import poascan as P
from poascan import (SWAP_LIMITS, SWAP_V2_FIELDS, validate_swap_ask, validate_swap_ttl, validate_swap_offer, is_swap_v2_offer,
                     SwapValidationError, SwapV2UnsupportedError, is_swap_v2_unsupported, PoascanError, build_unsigned_tx, build_self_custody_fill)

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "..", "..", "js", "test", "fixtures", "selfcustody_vectors.json")) as f:
    V = json.load(f)


class NoNet:
    """A minepoa stub that raises on any read: proves the guards run offline, before any network call."""

    def read(self, *a, **k):
        raise AssertionError("network must not be touched in a guard test")

    def account(self, *a, **k):
        raise AssertionError("no net")


def codes(r):
    return [i["code"] for i in r["issues"]]


def ask(asset, amount):
    return validate_swap_ask(chain="solana", asset=asset, amount=amount)


class TestSwapGuard(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(SWAP_LIMITS["ttl_min"], 61)
        self.assertEqual(SWAP_LIMITS["ttl_max"], 2592000)
        self.assertEqual(SWAP_LIMITS["decimals"]["SOL"], 9)
        self.assertEqual(SWAP_LIMITS["decimals"]["ETH"], 18)
        self.assertTrue("v" in SWAP_V2_FIELDS and "raw" in SWAP_V2_FIELDS and "proof" in SWAP_V2_FIELDS)

    def test_ask_plain_decimal_kept(self):
        r = ask("SOL", "0.010000000")
        self.assertTrue(r["ok"])
        self.assertEqual(r["canonical"], "0.010000000")  # trailing zeros kept: signed content
        self.assertEqual(r["units"], 10000000)
        self.assertEqual(r["decimals"], 9)
        self.assertTrue(ask("SOL", "0.000000001")["ok"])      # one lamport
        self.assertFalse(ask("SOL", "0.0000000001")["ok"])    # sub-lamport

    def test_ask_rejects_malformed(self):
        for bad in ["0", "0.0", "0.000000000", "-1", "+1", ".5", "1.", "1e-3", "1E3", "0x10", " 1", "1_0", "١", "", "abc"]:
            self.assertFalse(ask("SOL", bad)["ok"], f"ask {bad!r} should be refused")
        self.assertFalse(ask("SOL", None)["ok"])

    def test_ask_numbers_floats_decimals_bool(self):
        self.assertTrue(validate_swap_ask(asset="SOL", amount=0.5)["ok"])
        noise = validate_swap_ask(asset="SOL", amount=0.1 + 0.2)
        self.assertFalse(noise["ok"])
        self.assertIn("bad_ask_number", codes(noise))
        self.assertFalse(validate_swap_ask(asset="SOL", amount=1e-7)["ok"])
        self.assertFalse(validate_swap_ask(asset="SOL", amount=1e21)["ok"])
        self.assertFalse(validate_swap_ask(asset="SOL", amount=float("nan"))["ok"])
        self.assertFalse(validate_swap_ask(asset="SOL", amount=float("inf"))["ok"])
        self.assertFalse(validate_swap_ask(asset="SOL", amount=True)["ok"])   # bool is not an ask
        self.assertTrue(validate_swap_ask(asset="SOL", amount=2)["ok"])        # int = whole asset units (scaled by decimals), not lamports
        self.assertTrue(validate_swap_ask(asset="SOL", amount=Decimal("0.5"))["ok"])
        self.assertFalse(validate_swap_ask(asset="SOL", amount=Decimal("1E-10"))["ok"])  # sub-lamport Decimal

    def test_ask_upper_bounds(self):
        self.assertTrue(ask("SOL", "1000000000")["ok"])                    # exactly the SDK whole-asset cap
        self.assertIn("ask_over_max", codes(ask("SOL", "1000000001")))
        # the 2^64 ceiling is lamports, so it is SOL only
        self.assertIn("ask_over_u64", codes(ask("SOL", "18446744073.709551616")))  # 2^64 lamports exactly
        # ETH has 18 decimals; an 18.45+ ETH ask (base units above 2^64) is NOT a u64 error, only max_ask bounds it
        self.assertTrue(ask("ETH", "18")["ok"])
        self.assertTrue(ask("ETH", "19")["ok"])                            # was wrongly refused as ask_over_u64 before S9 part 1
        self.assertTrue(ask("ETH", "100.5")["ok"])
        self.assertNotIn("ask_over_u64", codes(ask("ETH", "19")))
        self.assertFalse(ask("ETH", "0.0000000000000000001")["ok"])        # 19 decimals

    def test_ask_max_override_parses_decimals(self):
        # a fractional cap of 0.5 ETH must not truncate to 0 and reject every ask
        self.assertTrue(validate_swap_ask(asset="ETH", amount="0.4", max_ask="0.5")["ok"])
        self.assertIn("ask_over_max", codes(validate_swap_ask(asset="ETH", amount="0.6", max_ask="0.5")))
        self.assertTrue(validate_swap_ask(asset="ETH", amount="0.5", max_ask=Decimal("0.5"))["ok"])

    def test_ask_unknown_asset(self):
        r = validate_swap_ask(asset="FOO", amount="1.5")
        self.assertTrue(r["ok"])
        self.assertIn("unknown_asset_precision", codes(r))
        self.assertEqual(r["decimals"], 18)

    def test_ttl(self):
        self.assertFalse(validate_swap_ttl(60)["ok"])
        self.assertTrue(validate_swap_ttl(61)["ok"])
        self.assertTrue(validate_swap_ttl(2592000)["ok"])
        self.assertFalse(validate_swap_ttl(2592001)["ok"])
        self.assertFalse(validate_swap_ttl(61.5)["ok"])
        self.assertFalse(validate_swap_ttl("61")["ok"])
        self.assertFalse(validate_swap_ttl(None)["ok"])
        self.assertFalse(validate_swap_ttl(True)["ok"])

    def test_offer(self):
        base = {"amount": "1000.000000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.01"}}
        self.assertTrue(validate_swap_offer(ts=1796500000, expires_ts=1796600000, **base)["ok"])
        self.assertFalse(validate_swap_offer(ts=1796500000, expires_ts=1796500000, **base)["ok"])  # equal
        self.assertFalse(validate_swap_offer(ts=1796500000, expires_ts=1796400000, **base)["ok"])  # past
        self.assertIn("bad_expiry_ms", codes(validate_swap_offer(ts=1796500000, expires_ts=1796500000000, **base)))
        self.assertIn("poa_amount_not_positive", codes(validate_swap_offer(amount="0", want=base["want"], ts=0, expires_ts=100)))

    def test_is_v2(self):
        self.assertTrue(is_swap_v2_offer({"v": 2}))
        self.assertTrue(is_swap_v2_offer({"v": "2"}))
        self.assertTrue(is_swap_v2_offer({"release": "attested"}))
        self.assertTrue(is_swap_v2_offer({"offer": {"v": 2}}))
        self.assertFalse(is_swap_v2_offer({"v": 1}))
        self.assertFalse(is_swap_v2_offer({"release": "immediate"}))
        self.assertFalse(is_swap_v2_offer(None))

    def test_build_unsigned_tx_guards(self):
        o = V["offer"]["body"]
        args = dict(from_=V["maker"], nonce=1, cid="poa-mainnet-1", chains_check=False, want=o["want"], expires_ts=o["expires_ts"], memo="", ts=o["ts"])
        good = build_unsigned_tx(NoNet(), "swap-offer", amount=o["amount"], **args)
        self.assertTrue(good["ok"])
        for extra in [{"v": 2}, {"release": "attested"}, {"raw": "AA=="}, {"proof": {"chain": "solana", "ref": "x"}}]:
            with self.assertRaises(SwapV2UnsupportedError):
                build_unsigned_tx(NoNet(), "swap-offer", amount=o["amount"], **dict(args, **extra))
        try:
            build_unsigned_tx(NoNet(), "swap-offer", amount=o["amount"], **dict(args, v=3))
            self.fail("v=3 should raise")
        except SwapV2UnsupportedError as e:
            self.assertEqual(getattr(e, "reason", None), "v2_unknown_version")
        for bad in ["0", "1e-3"]:
            w = dict(o["want"], amount=bad)
            with self.assertRaises(SwapValidationError):
                build_unsigned_tx(NoNet(), "swap-offer", amount=o["amount"], **dict(args, want=w))

    def test_build_self_custody_fill_guards(self):
        base = dict(from_=V["maker"], offer=V.get("receipt", {}).get("offerId", "a" * 64), chain="solana", ref="r" * 40,
                    recv_sig=V.get("fillWithReceipt", {}).get("body", {}).get("proof", {}).get("recv_sig", "11111111"))
        v2 = build_self_custody_fill(NoNet(), offer_row={"v": 2, "release": "attested"}, **base)
        self.assertFalse(v2["ok"])
        self.assertEqual(v2["reason"], "swap_v2_unsupported")
        with self.assertRaises(SwapV2UnsupportedError):
            build_self_custody_fill(NoNet(), raw="AA==", **base)
        with self.assertRaises(SwapV2UnsupportedError):
            build_self_custody_fill(NoNet(), v=2, **base)

    def test_error_class_compat(self):
        self.assertIsInstance(SwapValidationError("x"), ValueError)
        self.assertIsInstance(SwapV2UnsupportedError(), PoascanError)
        self.assertTrue(is_swap_v2_unsupported(SwapV2UnsupportedError()))
        self.assertFalse(is_swap_v2_unsupported(Exception("nope")))


if __name__ == "__main__":
    unittest.main()
