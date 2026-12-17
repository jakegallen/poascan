"""S11.5 extension item 9 (poascan #323): maker_offer_plan(v2=True) builds a swap v2 (attested release) maker offer. v2 False is
byte-identical to before; a v2 plan adds the version, the attested marker, the node minimums it checked and a ready-to-send hosted or
self-custody request. Pure: nothing here signs, holds a key or pays. Mirrors sdk/js/test/makerv2.test.js."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import maker_offer_plan, OFFER_TTL  # noqa: E402

ADDR = "5xMySolAddr"


class MakerV2(unittest.TestCase):
    def test_v1_byte_identical(self):
        a = maker_offer_plan("SOL-solana", 1000, want_amount=0.5, verified_address=ADDR)
        self.assertTrue(a["ok"])
        for k in ("version", "release", "request", "min_want", "min_give", "custody_mode"):
            self.assertNotIn(k, a, f"v1 plan leaked {k}")
        self.assertEqual(a["ttl_seconds"], OFFER_TTL["default"])
        below = maker_offer_plan("SOL-solana", 0.5, want_amount=0.5, verified_address=ADDR, min_give=1)
        self.assertFalse(below["ok"])
        self.assertTrue(any(r["code"] == "v2_give_below_min" for r in below["reasons"]))

    def test_v2_hosted(self):
        p = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True)
        self.assertTrue(p["ok"])
        self.assertEqual(p["version"], 2)
        self.assertEqual(p["release"], "attested")
        self.assertEqual(p["custody_mode"], "hosted")
        self.assertEqual(p["ttl_seconds"], 3600)
        self.assertEqual(p["request"], {
            "custody": "hosted", "method": "GET", "path": "/api/hosted/swap-offer",
            "query": {"amount": "1000", "chain": "solana", "asset": "SOL", "want_amount": "0.5", "to": ADDR, "ttl": 3600, "v": 2},
            "headers": {"Idempotency-Key": None},
        })
        self.assertIsInstance(p["request"]["query"]["amount"], str)
        self.assertIsInstance(p["request"]["query"]["want_amount"], str)
        self.assertEqual(p["min_give"], {"asset": "POA", "amount": "1", "source": "default"})
        self.assertEqual(p["min_want"]["amount"], "0.001")
        self.assertIn("api/explorer/tx", p["steps"][3]["note"])
        self.assertIn("v: 2 and release: attested", p["steps"][3]["note"])

    def test_v2_hosted_idempotency_header(self):
        p = maker_offer_plan("ETH-base", "5", want_amount="0.001", verified_address="0xabc", v2=True, idempotency_key="offer-1")
        self.assertTrue(p["ok"])
        self.assertEqual(p["request"]["headers"]["Idempotency-Key"], "offer-1")
        self.assertEqual(p["request"]["query"]["chain"], "base")
        self.assertEqual(p["request"]["query"]["asset"], "ETH")

    def test_v2_self_custody(self):
        miss = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True, custody="self_custody")
        self.assertFalse(miss["ok"])
        self.assertTrue(any(r["code"] == "no_offer_ts" for r in miss["reasons"]))
        self.assertIsNone(miss["request"])
        p = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True, custody="self_custody", now_ts=1000, ttl_seconds=3600)
        self.assertTrue(p["ok"])
        self.assertEqual(p["request"], {
            "custody": "self_custody",
            "body": {"type": "swap-offer", "amount": "1000", "chain": "solana", "asset": "SOL", "want_amount": "0.5", "to": ADDR, "expires_ts": 4600, "v": 2, "release": "attested"},
        })

    def test_v2_refusals(self):
        give = maker_offer_plan("SOL-solana", "0.5", want_amount="0.5", verified_address=ADDR, v2=True)
        self.assertFalse(give["ok"])
        self.assertTrue(any(r["code"] == "v2_give_below_min" for r in give["reasons"]))
        self.assertIsNone(give["request"])
        non_native = maker_offer_plan("USDC-solana", "1000", want_amount="5", verified_address=ADDR, v2=True)
        self.assertFalse(non_native["ok"])
        self.assertTrue(any(r["code"] == "v2_non_native_want" for r in non_native["reasons"]))
        want_min = maker_offer_plan("SOL-solana", "1000", want_amount="0.0005", verified_address=ADDR, v2=True)
        self.assertFalse(want_min["ok"])
        self.assertTrue(any(r["code"] == "v2_want_below_min" for r in want_min["reasons"]))

    def test_v2_give_must_be_string(self):
        frac = maker_offer_plan("SOL-solana", 1000.5, want_amount="0.5", verified_address=ADDR, v2=True)
        self.assertFalse(frac["ok"])
        self.assertTrue(any(r["code"] == "v2_give_must_be_string" for r in frac["reasons"]))
        whole = maker_offer_plan("SOL-solana", 1000, want_amount="0.5", verified_address=ADDR, v2=True)
        self.assertTrue(whole["ok"])
        self.assertEqual(whole["request"]["query"]["amount"], "1000")

    def test_v2_ttl_bounds_and_cutoff(self):
        cutoff = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True, ttl_seconds=800)
        self.assertTrue(cutoff["ok"])
        self.assertTrue(any(w["code"] == "v2_cutoff_unreachable" for w in cutoff["warnings"]))
        self.assertFalse(any(w["code"] in ("short_expiry", "under_24h") for w in cutoff["warnings"]))
        over = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True, ttl_seconds=90000)
        self.assertFalse(over["ok"])
        self.assertTrue(any(r["code"] == "bad_ttl" for r in over["reasons"]))
        long_self = maker_offer_plan("SOL-solana", "1000", want_amount="0.5", verified_address=ADDR, v2=True, custody="self_custody", now_ts=1000, ttl_seconds=90000)
        self.assertTrue(long_self["ok"])

    def test_v2_params_minimum(self):
        p = maker_offer_plan("SOL-solana", "1", want_amount="0.5", verified_address=ADDR, v2=True, params={"swap_v2_min_give": "2"})
        self.assertFalse(p["ok"])
        self.assertTrue(any(r["code"] == "v2_give_below_min" for r in p["reasons"]))
        self.assertEqual(p["min_give"]["amount"], "2")
        self.assertEqual(p["min_give"]["source"], "params")


if __name__ == "__main__":
    unittest.main()
