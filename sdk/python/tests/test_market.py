"""S1: read-only POASwap market wrappers (fx, recent trades, best quote, book cost, usd price) over the pinned 1.1.25 spec.
Offline: recorded POASwap 1.1.25 responses (/fx, /price, /trades/recent, /quote2, /book). Money stays a string; the 1% fee is surfaced once."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import SwapClient, SWAP_FEE_BP, no_fee_override, fx_rate, recent_trades, best_quote, book_cost  # noqa: E402
from poascan.client import SWAP_BASE  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


FX, PRICE, TRADES, QUOTE2, BOOK = fx("f090_fx"), fx("f090_price"), fx("f090_trades_recent"), fx("f090_quote2_sol_buy"), fx("f090_book")


def net():
    log = []

    def fn(n, req):
        p = req.full_url.split("?")[0]
        log.append(req.full_url)
        if p.endswith("/fx"):
            return 200, FX
        if p.endswith("/price"):
            return 200, PRICE
        if p.endswith("/trades/recent"):
            return 200, TRADES
        if p.endswith("/quote2"):
            return 200, QUOTE2
        if p.endswith("/book"):
            return 200, BOOK
        return 404, {"error": "nope"}

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


class Market(unittest.TestCase):
    def test_spec_pinned_1125(self):
        self.assertEqual(poascan.SwapClient.SPEC_VERSION, "1.1.25")

    def test_fee_constant_and_no_override(self):
        self.assertEqual(SWAP_FEE_BP, 100)
        for k in ("fee", "fee_bps", "fee_bp", "feeBps", "skip_fee", "skipFee", "no_fee", "noFee"):
            with self.assertRaises(ValueError):
                no_fee_override({k: 0})
        self.assertEqual(no_fee_override({"pair": "SOL-solana"}), {"pair": "SOL-solana"})

    def test_fx_rate(self):
        r = fx_rate(FX)
        self.assertEqual(r["rate"], "57.73")
        self.assertIsInstance(r["rate"], str)
        self.assertFalse(r["stale"])
        self.assertIsNone(fx_rate(dict(FX, stale=True))["rate"])

    def test_recent_trades(self):
        r = recent_trades(TRADES)
        self.assertEqual(len(r["trades"]), len(TRADES["trades"]))
        t = r["trades"][0]
        self.assertIsInstance(t["poa"], str)
        self.assertIsInstance(t["px"], str)
        self.assertIsInstance(t["want_lamports"], int)
        self.assertFalse(t["self_fill"])

    def test_best_quote_fee_once(self):
        q = best_quote(QUOTE2)
        self.assertEqual(q["fee"]["bp"], 100)
        self.assertEqual(q["fee"]["applied"], "once")
        self.assertIsInstance(q["fee"]["poa"], str)
        self.assertIsInstance(q["amount_poa"], str)
        self.assertIsInstance(q["expected"]["pay"], str)
        self.assertIsInstance(q["expected"]["pay_atomic"], str)
        self.assertGreaterEqual(len(q["levels"]), 1)
        self.assertIsInstance(q["levels"][0]["pay"], str)

    def test_best_quote_net_poa_fallback(self):
        # S10 item 1: poa_net was read only from expected.poa_net, which live 1.1.25 /quote2 does not send (receive_poa / poa_out).
        self.assertNotIn("poa_net", QUOTE2["expected"])
        self.assertEqual(best_quote(QUOTE2)["expected"]["poa_net"], "1980000.000000")
        self.assertEqual(best_quote({"expected": {"receive_poa": "1980000.000000"}})["expected"]["poa_net"], "1980000.000000")
        self.assertEqual(best_quote({"expected": {"poa_out": "1980000.000000"}})["expected"]["poa_net"], "1980000.000000")
        # poa_net present wins over the others when they disagree; no raise.
        self.assertEqual(best_quote({"expected": {"poa_net": "999", "receive_poa": "111", "poa_out": "222"}})["expected"]["poa_net"], "999")
        # receive_poa null with poa_out present: the null key is skipped, poa_out is used.
        self.assertEqual(best_quote({"expected": {"poa_net": None, "receive_poa": None, "poa_out": "222"}})["expected"]["poa_net"], "222")
        # a numeric receive_poa (older bodies) is stringified by _money, never a float.
        n = best_quote({"expected": {"receive_poa": 1980000}})["expected"]["poa_net"]
        self.assertEqual(n, "1980000")
        self.assertIsInstance(n, str)
        # none present: None. expected missing or not a dict: None, no raise.
        self.assertIsNone(best_quote({"expected": {"pay": "0.006"}})["expected"]["poa_net"])
        self.assertIsNone(best_quote({})["expected"]["poa_net"])
        self.assertIsNone(best_quote({"expected": "nope"})["expected"]["poa_net"])

    def test_book_cost_strings(self):
        b = book_cost(BOOK)
        self.assertEqual(b["fee_bp"], 100)
        self.assertGreaterEqual(len(b["asks"]), 1)
        a = b["asks"][0]
        self.assertEqual(a["fee_lamports"], "448000")
        self.assertEqual(a["cost_lamports"], "44800000")
        self.assertIsInstance(a["cost_sol"], str)
        self.assertIsInstance(a["cost_usd"], str)

    def test_book_cost_px_poa_want_are_strings(self):
        # spec rule 4: display values stay Decimal strings, never floats
        a = book_cost(BOOK)["asks"][0]
        for k in ("px", "poa", "want"):
            self.assertIsInstance(a[k], str, f"{k} must be a string")
            self.assertNotIsInstance(a[k], float)
        withnull = {"pairs": [{"key": "SOL-solana", "asset": "SOL", "chain": "solana",
                               "asks": [{"id": "x", "cost_lamports": "1", "fee_lamports": "0", "cost_sol": "0", "cost_usd": "0"}]}]}
        n = book_cost(withnull)["asks"][0]
        self.assertIsNone(n["px"])
        self.assertIsNone(n["poa"])
        self.assertIsNone(n["want"])

    def test_book_cost_pair_filter(self):
        key = BOOK["pairs"][0]["key"]
        alt = f'{BOOK["pairs"][0]["asset"]}-{BOOK["pairs"][0]["chain"]}'
        self.assertGreaterEqual(len(book_cost(BOOK, pair=key)["asks"]), 1)
        self.assertGreaterEqual(len(book_cost(BOOK, pair=alt)["asks"]), 1)
        self.assertEqual(len(book_cost(BOOK, pair="NOPE-chain")["asks"]), 0)

    def test_client_methods_route_and_normalize(self):
        swap, log = net()
        self.assertEqual(swap.market_fx()["rate"], "57.73")
        self.assertGreaterEqual(len(swap.market_trades(pair="SOL-solana", limit=3)["trades"]), 1)
        self.assertEqual(swap.best_quote(pair="SOL-solana", side="buy", amount_poa=1000000)["fee"]["bp"], 100)
        self.assertEqual(swap.book_cost()["fee_bp"], 100)
        self.assertIn("usd_per_poa", swap.usd_price())
        self.assertTrue(any("/fx" in u for u in log) and any("/quote2" in u for u in log) and any("/book" in u for u in log))

    def test_client_methods_refuse_fee_override(self):
        swap, log = net()
        with self.assertRaises(ValueError):
            swap.best_quote(pair="SOL-solana", skipFee=True)
        with self.assertRaises(ValueError):
            swap.book_cost(feeBps=0)
        self.assertEqual(log, [])


if __name__ == "__main__":
    unittest.main()
