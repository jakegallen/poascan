"""S4 (WS16, WS23): best-offer and best-offers reads over the hosted /quote2, plus USD-sized quoting, on the pinned 1.1.25 spec.
Offline: constructed POASwap 1.1.25 pick=best_offer / pick=best_offers responses. Money stays a string; the 1% fee is surfaced once."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import SwapClient, best_offer, best_offers  # noqa: E402
from poascan.errors import PoascanError  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


BO, BOS = fx("f091_quote2_best_offer"), fx("f091_quote2_best_offers")


def net():
    log = []

    def fn(n, req):
        log.append(req.full_url)
        p = req.full_url.split("?")[0]
        if p.endswith("/quote2"):
            return 200, (BOS if "pick=best_offers" in req.full_url else BO)
        return 404, {"error": "nope"}

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


class MarketOffers(unittest.TestCase):
    def test_best_offer_covers(self):
        r = best_offer(BO)
        self.assertEqual(r["pick"], "best_offer")
        self.assertTrue(r["covers"])
        self.assertIsNone(r["shortfall_poa"])
        self.assertEqual(r["fee"]["bp"], 100)
        self.assertEqual(r["fee"]["applied"], "once")
        self.assertIsInstance(r["fee"]["poa"], str)
        self.assertIsInstance(r["amount_poa"], str)
        self.assertIsNotNone(r["offer"])
        self.assertIsInstance(r["offer"]["pay"], str)
        self.assertIsInstance(r["offer"]["pay_atomic"], str)
        self.assertIsInstance(r["offer"]["total_lamports"], str)
        self.assertIsNone(r["offer"]["fully_payable"])

    def test_best_offer_no_cover(self):
        src = dict(BO, covers=False, offer=None, shortfall_poa="250000.000000", route_hint={"type": "take", "count": 3})
        r = best_offer(src)
        self.assertFalse(r["covers"])
        self.assertIsNone(r["offer"])
        self.assertEqual(r["shortfall_poa"], "250000.000000")
        self.assertEqual(r["route_hint"], {"type": "take", "count": 3})

    def test_best_offers_list(self):
        r = best_offers(BOS)
        self.assertEqual(r["pick"], "best_offers")
        self.assertEqual(len(r["offers"]), len(BOS["offers"]))
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["fee"]["bp"], 100)
        self.assertEqual(r["fee"]["applied"], "once")
        o = r["offers"][0]
        self.assertIsInstance(o["cost_lamports"], str)
        self.assertEqual(o["cost_lamports"], "3030000")
        self.assertTrue(o["fully_payable"])
        self.assertIsInstance(o["price_per_1m_poa"], str)

    def test_best_offers_usd_conversion(self):
        r = best_offers(BOS)
        self.assertIsNotNone(r["conversion"])
        self.assertEqual(r["conversion"]["usd"], "0.18")
        self.assertEqual(r["conversion"]["sol"], "0.003117")
        self.assertEqual(r["conversion"]["rate"], "57.73")
        self.assertIsInstance(r["conversion"]["rate"], str)
        self.assertIsNone(best_offers(dict(BOS, quote=None))["conversion"])

    def test_client_methods_set_pick_and_route(self):
        swap, log = net()
        one = swap.best_offer(pair="SOL-solana", amount_poa=1000000)
        self.assertEqual(one["offer"]["offer_id"], BO["offer"]["offer_id"])
        many = swap.best_offers(pair="SOL-solana", amount_usd="0.18", n=3)
        self.assertGreaterEqual(len(many["offers"]), 1)
        self.assertTrue(any("pick=best_offer" in u for u in log))
        self.assertTrue(any("pick=best_offers" in u for u in log))

    def test_client_methods_refuse_fee_override(self):
        swap, log = net()
        with self.assertRaises(ValueError):
            swap.best_offer(pair="SOL-solana", skipFee=True)
        with self.assertRaises(ValueError):
            swap.best_offers(pair="SOL-solana", fee_bps=0)
        self.assertEqual(log, [])

    def test_client_methods_unsupported_on_400_404(self):
        for status in (400, 404):
            swap = SwapClient(update_check=False)
            swap._opener = FakeOpener(lambda n, req, s=status: (s, {"error": "pick not supported"}))
            swap._sleep = lambda s: None
            self.assertEqual(swap.best_offer(pair="SOL-solana", amount_poa="1000000"), {"unsupported": True})
            self.assertEqual(swap.best_offers(pair="SOL-solana", amount_poa="1000000"), {"unsupported": True})

    def test_client_methods_raise_on_other_status(self):
        swap = SwapClient(update_check=False)
        swap._opener = FakeOpener(lambda n, req: (500, {"error": "boom"}))
        swap._sleep = lambda s: None
        with self.assertRaises(PoascanError):
            swap.best_offer(pair="SOL-solana", amount_poa="1000000")
        with self.assertRaises(PoascanError):
            swap.best_offers(pair="SOL-solana", amount_poa="1000000")


if __name__ == "__main__":
    unittest.main()
