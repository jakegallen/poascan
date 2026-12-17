"""S10 item 5 (spec jakegallen/poascan#323): my_swaps_pending (POST /my/swaps/pending) read-only batched pending-state lookup.
Offline: a fake opener records method, path and body. Read only and keyless: no session, no key, nothing in a URL; poa stays a
Decimal string; more than 20, a bad shape or a key-shaped field raise before the request leaves."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import SwapClient, pending_swaps, clean_pending_takes, MY_SWAPS_PENDING_MAX, MY_SWAPS_PENDING_PATH  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402

OFFER_A = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
OFFER_B = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
SIG = "5xM8cQe2n2wq5qv9r9f6tQ2d3a4b5c6d7e8f9g2h3j4k5m6n7p8q9r1s2t3u4v5w6x7y8z9ABCDEFGH"


def fixture(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


PENDING = fixture("s10_my_swaps_pending")


def net(reply=None, status=200):
    if reply is None:
        reply = PENDING
    log = []

    def fn(n, req):
        body = json.loads(req.data) if req.data else None
        log.append({"method": req.get_method(), "path": req.full_url.split("?")[0], "full": req.full_url, "body": body})
        return status, reply

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


class PendingSwapsNormalize(unittest.TestCase):
    def test_rows_in_input_order_poa_string_flags_bool_payment_passthrough(self):
        r = pending_swaps(PENDING)
        self.assertEqual(len(r["rows"]), 3)
        self.assertEqual(r["rows"][0]["offer_id"], OFFER_A)
        self.assertEqual(r["rows"][0]["offer_state"], "open")
        self.assertIs(r["rows"][0]["pending"], True)
        self.assertIs(r["rows"][0]["filled"], False)
        self.assertEqual(r["rows"][0]["poa"], "1980000.000000")
        self.assertIsInstance(r["rows"][0]["poa"], str)
        self.assertEqual(r["rows"][0]["payment"], {"ref": SIG, "asset": "SOL"})
        # legacy "state" key read; numeric poa stringified without a float; no payment key
        self.assertEqual(r["rows"][1]["offer_state"], "filled")
        self.assertEqual(r["rows"][1]["poa"], "500000")
        self.assertIs(r["rows"][1]["filled"], True)
        self.assertNotIn("payment", r["rows"][1])
        # null poa stays None, refunded true
        self.assertIsNone(r["rows"][2]["poa"])
        self.assertIs(r["rows"][2]["refunded"], True)

    def test_no_float_anywhere(self):
        r = pending_swaps(PENDING)
        for row in r["rows"]:
            self.assertTrue(row["poa"] is None or isinstance(row["poa"], str))

    def test_non_boolean_flag_reads_none_not_silent_false(self):
        r = pending_swaps({"rows": [
            {"offer_id": OFFER_A, "filled": "yes", "refunded": 1, "pending": None, "poa": "1"},
            {"offer_id": OFFER_B, "poa": "2"},
            {"offer_id": OFFER_A, "filled": False, "refunded": True, "pending": False, "poa": "3"},
        ]})
        self.assertIsNone(r["rows"][0]["filled"])
        self.assertIsNone(r["rows"][0]["refunded"])
        self.assertIsNone(r["rows"][0]["pending"])
        self.assertIsNone(r["rows"][1]["filled"])
        self.assertIsNone(r["rows"][1]["pending"])
        self.assertEqual(r["rows"][2]["filled"], False)
        self.assertEqual(r["rows"][2]["refunded"], True)
        self.assertEqual(r["rows"][2]["pending"], False)


class MySwapsPendingRoute(unittest.TestCase):
    def test_posts_takes_no_session_or_key_in_url_body_only(self):
        swap, log = net()
        r = swap.my_swaps_pending([{"offer": OFFER_A, "ref": SIG}, {"offer": OFFER_B}])
        self.assertEqual(len(r["rows"]), 3)
        self.assertEqual(log[0]["method"], "POST")
        self.assertTrue(log[0]["path"].endswith("/my/swaps/pending"))
        self.assertNotIn("?", log[0]["full"])  # nothing travels in the URL
        self.assertEqual(log[0]["body"], {"takes": [{"offer": OFFER_A, "ref": SIG}, {"offer": OFFER_B}]})

    def test_404_resolves_unsupported(self):
        swap, _ = net({"error": "no_route"}, 404)
        self.assertEqual(swap.my_swaps_pending([{"offer": OFFER_A}]), {"unsupported": True})

    def test_key_shaped_field_raises_and_sends_nothing(self):
        swap, log = net()
        with self.assertRaises(ValueError):
            swap.my_swaps_pending([{"offer": OFFER_A, "secret": "leak"}])
        self.assertEqual(len(log), 0)


class CleanPendingTakes(unittest.TestCase):
    def test_empty_overcap_bad_offer_bad_ref_and_key_shapes_raise(self):
        with self.assertRaises(ValueError):
            clean_pending_takes([])
        with self.assertRaises(ValueError):
            clean_pending_takes("nope")
        with self.assertRaises(ValueError):
            clean_pending_takes([{"offer": OFFER_A}] * (MY_SWAPS_PENDING_MAX + 1))
        with self.assertRaises(ValueError):
            clean_pending_takes([{"offer": "xyz"}])
        with self.assertRaises(ValueError):
            clean_pending_takes([{"offer": OFFER_A, "ref": "not a sig!"}])
        for k in ("key", "secret", "seed", "mnemonic", "privkey", "private_key", "token", "session"):
            with self.assertRaises(ValueError):
                clean_pending_takes([{"offer": OFFER_A, k: "leak"}])

    def test_valid_takes_reduce_to_offer_and_ref_in_order(self):
        out = clean_pending_takes([{"offer": OFFER_A, "ref": SIG, "label": "ignored"}, {"offer_id": OFFER_B}])
        self.assertEqual(out, [{"offer": OFFER_A, "ref": SIG}, {"offer": OFFER_B}])

    def test_path_constant(self):
        self.assertEqual(MY_SWAPS_PENDING_PATH, "/my/swaps/pending")


if __name__ == "__main__":
    unittest.main()
