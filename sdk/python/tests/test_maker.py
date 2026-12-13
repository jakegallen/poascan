import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from poascan import (ladder_plan, parse_ladder, split_micros, rung_prices, LADDER_CURVES, LADDER_MAX_STEPS)  # noqa: E402
import json  # noqa: E402
from poascan import SwapClient, parse_maker_overview, parse_maker_tools  # noqa: E402
from poascan.client import SWAP_BASE  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402

ADDR = "5xMySolAddressWhichIsVerified1111111111111"

HERE = os.path.dirname(os.path.abspath(__file__))


def _fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


MAKERS, MAKER_TOOLS = _fx("f093_makers"), _fx("f093_maker_tools")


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
    def test_linear_ends_pinned_in_micros(self):
        p = rung_prices("1.80", "2.40", 4, "linear")
        self.assertEqual([p[0], p[-1]], [1800000, 2400000])   # integer micros, not a float
        self.assertTrue(all(p[i] <= p[i + 1] for i in range(len(p) - 1)))

    def test_geometric_monotone_in_micros(self):
        p = rung_prices("1", "8", 4, "geometric")
        self.assertEqual(p, [1000000, 2000000, 4000000, 8000000])
        self.assertTrue(all(p[i] < p[i + 1] for i in range(len(p) - 1)))

    def test_one_step_and_bad_band(self):
        self.assertEqual(rung_prices("2", "2", 1, "linear"), [2000000])
        self.assertIsNone(rung_prices("3", "2", 4, "linear"))   # high below low
        self.assertIsNone(rung_prices("0", "2", 4, "linear"))   # non-positive
        self.assertIsNone(rung_prices("1", "2", 4, "spline"))   # unknown curve
        self.assertIn("linear", LADDER_CURVES)

    def test_matches_js_reference_on_parity_repros(self):
        # reviewer repro 1: linear, 7 steps, 47.637 to 77.80528699999999; rung 3 is 62.721143 in both languages, not 62.721144
        self.assertEqual(rung_prices("47.637", "77.80528699999999", 7, "linear")[3], 62721143)
        # reviewer repro 2: low 0.0000014999999999 rounds to 1 micro (0.000001), not 2 (no toFixed double rounding)
        self.assertEqual(rung_prices("0.0000014999999999", "1", 2, "linear")[0], 1)


class LadderPlanTests(unittest.TestCase):
    def test_rungs_sum_to_total_and_carry_prices(self):
        p = ladder_plan("SOL-solana", "1000000", 4, low_price_per_1m="1.80", high_price_per_1m="2.40", verified_address=ADDR)
        self.assertTrue(p["ok"], p["reasons"])
        self.assertEqual(len(p["rungs"]), 4)
        total = sum(int(Decimal(r["poa"]) * 1000000) for r in p["rungs"])
        self.assertEqual(total, 1000000 * 1000000)       # exact split back to the total
        self.assertEqual(p["total_poa"], "1000000.000000")
        self.assertEqual([p["price_low"], p["price_high"]], ["1.8", "2.4"])   # canonical six-decimal strings, trailing zeros trimmed
        self.assertEqual([r["price_per_1m"] for r in p["rungs"]][0], "1.8")

    def test_want_amount_exact_and_matches_rounded_price(self):
        # linear 1.8 to 2.4 over four 250000-POA rungs: want is 0.25 times the rounded price, exact, no float
        p = ladder_plan("SOL-solana", "1000000", 4, low_price_per_1m="1.80", high_price_per_1m="2.40", verified_address=ADDR)
        self.assertEqual([r["price_per_1m"] for r in p["rungs"]], ["1.8", "2", "2.2", "2.4"])
        wants = [r["params"]["want_amount"] for r in p["rungs"]]
        self.assertEqual(wants, ["0.45", "0.5", "0.55", "0.6"])
        amounts = [r["params"]["amount"] for r in p["rungs"]]
        self.assertEqual(amounts, ["250000.000000"] * 4)   # the signed size is the exact six-decimal string, not a float
        self.assertEqual(sum(Decimal(w) for w in wants), Decimal("2.1"))   # the signed wants sum back exactly

    def test_geometric_middle_rung_rounds_to_six_decimals(self):
        # reviewer repro: 0.1 to 0.3 geometric, middle rung is 0.1 times sqrt(3), rounded to six decimals, same as JS
        p = ladder_plan("SOL-solana", "1000000.000001", 3, low_price_per_1m="0.1", high_price_per_1m="0.3", curve="geometric",
                        verified_address=ADDR)
        self.assertTrue(p["ok"], p["reasons"])
        self.assertEqual(p["rungs"][1]["price_per_1m"], "0.173205")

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

    def test_zero_price_rung_is_bad_price(self):
        # reviewer repro: lo == hi == 0.0000004 rounds to 0 micros; a signable offer with want_amount 0 gives POA away for nothing
        lin = ladder_plan("SOL-solana", "1000", 2, low_price_per_1m="0.0000004", high_price_per_1m="0.0000004", verified_address=ADDR)
        self.assertFalse(lin["ok"])
        self.assertTrue(any(r["code"] == "bad_price" for r in lin["reasons"]))
        # reviewer repro: geometric 0.0000001 to 0.0000009 rounds the low end to 0 micros too
        geo = ladder_plan("SOL-solana", "1000", 2, low_price_per_1m="0.0000001", high_price_per_1m="0.0000009",
                          curve="geometric", verified_address=ADDR)
        self.assertFalse(geo["ok"])
        self.assertTrue(any(r["code"] == "bad_price" for r in geo["reasons"]))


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


class MakerSuiteTests(unittest.TestCase):
    def test_overview_counts_integers_rate_string(self):
        ov = parse_maker_overview(MAKERS)
        self.assertEqual(ov["address"], MAKERS["address"])
        self.assertTrue(ov["found"])
        self.assertEqual(ov["last_10_closes"]["released"], 7)
        self.assertEqual(ov["last_10_closes"]["takes_resolved"], 9)
        self.assertIsInstance(ov["last_10_closes"]["released"], int)
        self.assertEqual(ov["released_all_time"], 42)
        # a ratio stays a string, never a float
        self.assertEqual(ov["release_rate_10c"], "0.7777")
        self.assertIsInstance(ov["release_rate_10c"], str)

    def test_overview_defensive_and_found_inferred(self):
        self.assertFalse(parse_maker_overview(None)["found"])
        self.assertFalse(parse_maker_overview("nope")["found"])
        self.assertTrue(parse_maker_overview({"addr": "poa1x"})["found"])
        # a boolean or float is not a count
        bad = parse_maker_overview({"addr": "poa1x", "released_10c": True, "takes_resolved_10c": 1.5})
        self.assertIsNone(bad["last_10_closes"]["released"])
        self.assertIsNone(bad["last_10_closes"]["takes_resolved"])

    def test_tools_money_strings_and_cursor(self):
        mt = parse_maker_tools(MAKER_TOOLS)
        self.assertEqual(mt["agent"], MAKER_TOOLS["agent"])
        self.assertEqual(mt["fee_bp"], 100)
        self.assertEqual(mt["relist_next"], "cursor-2")
        self.assertEqual(len(mt["relist"]), 2)
        for row in mt["relist"]:
            for k in ("poa", "price_per_1m", "want"):
                self.assertIsInstance(row[k], str, f"{k} must be a string")
                self.assertNotIsInstance(row[k], float)
        # a JSON-number price (1.8) is stringified, not left a float
        self.assertEqual(mt["relist"][0]["price_per_1m"], "1.8")
        self.assertEqual(mt["defaults"]["price_per_1m"], "1.8")
        self.assertIsInstance(mt["defaults"]["min_poa"], str)
        # non-money fields pass through unchanged
        self.assertEqual(mt["relist"][0]["id"], "sugg1")
        self.assertEqual(mt["defaults"]["ttl_seconds"], 86400)

    def test_tools_defensive_on_junk(self):
        self.assertEqual(parse_maker_tools(None)["relist"], [])
        self.assertIsNone(parse_maker_tools({})["relist_next"])
        self.assertIsNone(parse_maker_tools({})["defaults"])

    def test_client_methods_route_normalize_and_feature_detect(self):
        log = []

        def fn(n, req):
            p = req.full_url.split("?")[0]
            log.append(req.full_url)
            if p.endswith("/makers"):
                return 200, MAKERS
            if p.endswith("/maker/tools"):
                return 200, MAKER_TOOLS
            return 404, {"error": "nope"}

        swap = SwapClient(update_check=False)
        swap._opener = FakeOpener(fn)
        swap._sleep = lambda s: None
        self.assertEqual(swap.maker_overview(agent="poa1x")["last_10_closes"]["released"], 7)
        self.assertEqual(swap.maker_toolkit(agent="poa1x", rl="cursor-1")["relist_next"], "cursor-2")
        self.assertTrue(any("agent=poa1x" in u for u in log))

        def fn404(n, req):
            return 404, {"error": "no route"}

        old = SwapClient(update_check=False)
        old._opener = FakeOpener(fn404)
        old._sleep = lambda s: None
        self.assertEqual(old.maker_overview(agent="poa1x"), {"unsupported": True})
        self.assertEqual(old.maker_toolkit(agent="poa1x"), {"unsupported": True})

    def test_no_fee_override_on_client(self):
        swap = SwapClient(update_check=False)
        for k in ("fee_bp", "skipFee", "no_fee"):
            with self.assertRaises(ValueError):
                swap.maker_overview(**{k: 0})
            with self.assertRaises(ValueError):
                swap.maker_toolkit(agent="poa1x", **{k: 0})


if __name__ == "__main__":
    unittest.main()
