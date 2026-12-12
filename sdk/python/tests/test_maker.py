import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from poascan import (ladder_plan, parse_ladder, split_micros, rung_prices, LADDER_CURVES, LADDER_MAX_STEPS)  # noqa: E402

ADDR = "5xMySolAddressWhichIsVerified1111111111111"


class SplitTests(unittest.TestCase):
    def test_split_sums_exactly_and_is_even(self):
        parts = split_micros(1000000 * 7 + 3, 4)   # 7000003 micros over 4 rungs
        self.assertEqual(sum(parts), 7000003)
        self.assertEqual(max(parts) - min(parts), 1)   # never jumps by more than one base unit
        self.assertEqual(len(parts), 4)

    def test_split_bad_inputs(self):
        self.assertIsNone(split_micros(3, 4))              # too small to give each rung a unit
        self.assertIsNone(split_micros(1000000, 0))        # steps below 1
        self.assertIsNone(split_micros(1000000, LADDER_MAX_STEPS + 1))
        self.assertIsNone(split_micros(1000000, True))     # bool is not a step count


class PriceTests(unittest.TestCase):
    def test_linear_ends_pinned(self):
        p = rung_prices("1.80", "2.40", 4, "linear")
        self.assertEqual([p[0], p[-1]], [Decimal("1.80"), Decimal("2.40")])
        self.assertTrue(all(p[i] <= p[i + 1] for i in range(len(p) - 1)))

    def test_geometric_monotone(self):
        p = rung_prices("1", "8", 4, "geometric")
        self.assertEqual([p[0], p[-1]], [Decimal("1"), Decimal("8")])
        self.assertTrue(all(p[i] < p[i + 1] for i in range(len(p) - 1)))

    def test_one_step_and_bad_band(self):
        self.assertEqual(rung_prices("2", "2", 1, "linear"), [Decimal("2")])
        self.assertIsNone(rung_prices("3", "2", 4, "linear"))   # high below low
        self.assertIsNone(rung_prices("0", "2", 4, "linear"))   # non-positive
        self.assertIsNone(rung_prices("1", "2", 4, "spline"))   # unknown curve
        self.assertIn("linear", LADDER_CURVES)


class LadderPlanTests(unittest.TestCase):
    def test_rungs_sum_to_total_and_carry_prices(self):
        p = ladder_plan("SOL-solana", "1000000", 4, low_price_per_1m="1.80", high_price_per_1m="2.40", verified_address=ADDR)
        self.assertTrue(p["ok"], p["reasons"])
        self.assertEqual(len(p["rungs"]), 4)
        total = sum(int(Decimal(r["poa"]) * 1000000) for r in p["rungs"])
        self.assertEqual(total, 1000000 * 1000000)       # exact split back to the total
        self.assertEqual(p["total_poa"], "1000000.000000")
        self.assertEqual([p["price_low"], p["price_high"]], ["1.80", "2.40"])
        self.assertEqual([r["price_per_1m"] for r in p["rungs"]][0], "1.80")

    def test_per_rung_idempotency_keys(self):
        p = ladder_plan("SOL-solana", "100", 3, low_price_per_1m="1", high_price_per_1m="2", verified_address=ADDR,
                        idempotency_key="abc")
        keys = [r.get("idempotency_key") for r in p["rungs"]]
        self.assertEqual(keys, ["abc-0", "abc-1", "abc-2"])

    def test_fails_closed(self):
        bad = ladder_plan("SOL-solana", "-5", 4, low_price_per_1m="1", high_price_per_1m="2")
        self.assertFalse(bad["ok"])
        self.assertTrue(any(r["code"] == "bad_size" for r in bad["reasons"]))
        self.assertEqual(bad["rungs"], [])
        steps = ladder_plan("SOL-solana", "1000", 999, low_price_per_1m="1", high_price_per_1m="2")
        self.assertTrue(any(r["code"] == "bad_steps" for r in steps["reasons"]))
        curve = ladder_plan("SOL-solana", "1000", 4, low_price_per_1m="1", high_price_per_1m="2", curve="zigzag")
        self.assertTrue(any(r["code"] == "bad_curve" for r in curve["reasons"]))

    def test_too_many_decimals_rejected(self):
        p = ladder_plan("SOL-solana", "1.1234567", 2, low_price_per_1m="1", high_price_per_1m="2")
        self.assertFalse(p["ok"])
        self.assertTrue(any(r["code"] == "bad_size" for r in p["reasons"]))


class ParseLadderTests(unittest.TestCase):
    def test_reads_rung_list_from_known_keys(self):
        out = parse_ladder({"total_poa": "1000000", "rungs": [{"poa": "250000"}, {"poa": "250000"}]})
        self.assertEqual(len(out["rungs"]), 2)
        self.assertEqual(out["total_poa"], "1000000")
        self.assertIs(out["raw"]["rungs"][0]["poa"], "250000")

    def test_defensive_on_junk(self):
        self.assertEqual(parse_ladder(None)["rungs"], [])
        self.assertEqual(parse_ladder("nope")["rungs"], [])
        self.assertEqual(parse_ladder([{"poa": "1"}, 7])["rungs"], [{"poa": "1"}])


if __name__ == "__main__":
    unittest.main()
