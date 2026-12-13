"""S3 (WS14, POASwap #219): live book and trade deltas, the polling fallback over GET /book/deltas, on the pinned 1.1.25 spec.
Offline: constructed POASwap #219 deltas_json replies. Money stays a string (px exact, poa 6-decimal); want_lamports an integer."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import SwapClient, book_deltas, BOOK_DELTA_TYPES  # noqa: E402
from poascan.errors import PoascanError  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


EV, RS = fx("s3_book_deltas_events"), fx("s3_book_deltas_resync")


class MarketDeltas(unittest.TestCase):
    def test_events_normalized(self):
        r = book_deltas(EV)
        self.assertEqual(r["v"], 42)
        self.assertFalse(r["resync"])
        self.assertIsNone(r["snapshot"])
        self.assertEqual(len(r["events"]), 4)
        added, changed, removed, trade = r["events"]
        self.assertEqual(added["type"], "offer_added")
        self.assertIsInstance(added["px"], str)
        self.assertIsInstance(added["poa"], str)
        self.assertEqual(added["want_lamports"], 57730)
        self.assertEqual(added["created"], 1765390000)
        self.assertEqual(changed["type"], "offer_changed")
        self.assertEqual(changed["px"], "0.058000")
        self.assertNotIn("exp", changed)       # offer_changed carries only what moved; an absent field stays absent
        self.assertNotIn("created", changed)
        self.assertEqual(removed["type"], "offer_removed")
        self.assertEqual(removed["reason"], "taken")
        self.assertNotIn("px", removed)
        self.assertEqual(trade["type"], "trade")
        self.assertEqual(trade["ts"], 1765399999)
        self.assertFalse(trade["self_fill"])
        self.assertIsInstance(trade["px"], str)

    def test_resync_snapshot(self):
        r = book_deltas(RS)
        self.assertTrue(r["resync"])
        self.assertEqual(r["events"], [])
        self.assertEqual(r["snapshot"]["pair"], "SOL-solana")
        self.assertEqual(len(r["snapshot"]["asks"]), 2)
        self.assertIsInstance(r["snapshot"]["asks"][0]["px"], str)
        self.assertEqual(r["snapshot"]["asks"][0]["want_lamports"], 57730)
        self.assertEqual(len(r["snapshot"]["trades"]), 1)
        self.assertIsInstance(r["snapshot"]["trades"][0]["poa"], str)

    def test_non_dict_is_empty(self):
        self.assertEqual(book_deltas(None), {"v": None, "resync": False, "events": [], "snapshot": None})
        self.assertEqual(book_deltas({"events": "nope"}), {"v": None, "resync": False, "events": [], "snapshot": None})

    def test_types_constant(self):
        self.assertEqual(BOOK_DELTA_TYPES, ("offer_added", "offer_removed", "offer_changed", "trade"))

    def test_client_routes_and_normalizes(self):
        log = []

        def fn(n, req):
            log.append(req.full_url)
            return 200, EV

        swap = SwapClient(update_check=False)
        swap._opener = FakeOpener(fn)
        swap._sleep = lambda s: None
        r = swap.book_deltas(since=40, pair="SOL-solana")
        self.assertEqual(len(r["events"]), 4)
        self.assertTrue(any("/book/deltas" in u and "since=40" in u and "pair=SOL-solana" in u for u in log))

    def test_client_refuses_fee_override(self):
        calls = []
        swap = SwapClient(update_check=False)
        swap._opener = FakeOpener(lambda n, req: (calls.append(1), (200, EV))[1])
        swap._sleep = lambda s: None
        with self.assertRaises(ValueError):
            swap.book_deltas(since=1, skipFee=True)
        self.assertEqual(calls, [])

    def test_client_unsupported_and_raise(self):
        for status in (400, 404):
            swap = SwapClient(update_check=False)
            swap._opener = FakeOpener(lambda n, req, s=status: (s, {"error": "no_route"}))
            swap._sleep = lambda s: None
            self.assertEqual(swap.book_deltas(since=1), {"unsupported": True})
        swap = SwapClient(update_check=False)
        swap._opener = FakeOpener(lambda n, req: (500, {"error": "boom"}))
        swap._sleep = lambda s: None
        with self.assertRaises(PoascanError):
            swap.book_deltas(since=1)


if __name__ == "__main__":
    unittest.main()
