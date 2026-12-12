"""S5 (spec jakegallen/poascan#323): wallet-take stash helpers. Offline: a fake opener records method, path and body. Nothing signs."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import (SwapClient, NotFound, build_take_stash, parse_take_stash, unsupported_stash, is_stash_terminal,  # noqa: E402
                     TAKE_STASH_PATH, TAKE_STASH_STATES, TAKE_STASH_TERMINAL)
from test_hardening import FakeOpener  # noqa: E402

OFFER = "a" * 64
REF = "take:ref:abc123"
PAY = "AQIDBAUGBwg="  # base64 of some already-signed bytes; the SDK never makes or signs these


def net(reply=None, status=200):
    if reply is None:
        reply = {"ref": REF, "status": "waiting_seller", "hold_until": 1797000000, "expires_ts": 1797003600}
    log = []

    def fn(n, req):
        body = json.loads(req.data) if req.data else None
        log.append({"method": req.get_method(), "path": req.full_url.split("?")[0], "body": body})
        return status, reply

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


def routed(spec, reply, status):
    """A fake opener that answers /openapi.json from `spec` (or a 500 when spec is None) and every other path with reply/status."""
    log = []

    def fn(n, req):
        path = req.full_url.split("?")[0]
        log.append({"method": req.get_method(), "path": path})
        if path.endswith("/openapi.json"):
            return (200, spec) if spec is not None else (500, {"error": "boom"})
        return status, reply

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


class TakeStash(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(TAKE_STASH_PATH, "/take/stash")
        self.assertEqual(list(TAKE_STASH_STATES), ["waiting_seller", "receipt_ready", "broadcast", "claim_ready", "filled", "expired", "revoked"])
        self.assertEqual(list(TAKE_STASH_TERMINAL), ["filled", "expired", "revoked"])
        self.assertTrue(is_stash_terminal("filled"))
        self.assertTrue(is_stash_terminal("revoked"))
        self.assertFalse(is_stash_terminal("waiting_seller"))
        self.assertFalse(is_stash_terminal("nope"))

    def test_build_take_stash_pure(self):
        r = build_take_stash(offer=OFFER, taker="poa1maker", ref=REF, payment_b64=PAY)
        self.assertEqual(r, {"method": "POST", "path": "/take/stash", "body": {"offer": OFFER, "taker": "poa1maker", "ref": REF, "payment_b64": PAY}})
        r2 = build_take_stash(offer=OFFER, taker="poa1maker", ref=REF, payment_b64=PAY, intent="intent-7")
        self.assertEqual(r2["body"]["intent"], "intent-7")

    def test_build_take_stash_validates(self):
        with self.assertRaisesRegex(TypeError, "64 hex"):
            build_take_stash(offer="short", taker="poa1m", ref=REF, payment_b64=PAY)
        with self.assertRaisesRegex(TypeError, "base64"):
            build_take_stash(offer=OFFER, taker="poa1m", ref=REF, payment_b64="not base64!!")
        with self.assertRaisesRegex(TypeError, "taker is required"):
            build_take_stash(offer=OFFER, taker="", ref=REF, payment_b64=PAY)
        with self.assertRaisesRegex(TypeError, "ref is required"):
            build_take_stash(offer=OFFER, taker="poa1m", ref="", payment_b64=PAY)
        with self.assertRaisesRegex(TypeError, "payment_b64 is required"):
            build_take_stash(offer=OFFER, taker="poa1m", ref=REF, payment_b64="")

    def test_parse_take_stash(self):
        p = parse_take_stash({"ref": REF, "status": "waiting_seller", "hold_until": 10, "expires_ts": 20})
        self.assertEqual(p["status"], "waiting_seller")
        self.assertEqual(p["hold_until"], 10)
        self.assertEqual(p["expires_ts"], 20)
        self.assertFalse(p["terminal"])
        self.assertIsNone(parse_take_stash({"status": "weird"})["status"])
        self.assertTrue(parse_take_stash({"status": "filled"})["terminal"])
        self.assertIsNone(parse_take_stash({"hold_until": -1})["hold_until"])
        self.assertEqual(parse_take_stash(None), {"ref": None, "status": None, "hold_until": None, "expires_ts": None, "terminal": False, "raw": {}})

    def test_stash_take_posts(self):
        swap, log = net()
        r = swap.stash_take(offer=OFFER, taker="poa1maker", ref=REF, payment_b64=PAY)
        self.assertEqual(r["status"], "waiting_seller")
        self.assertEqual(r["ref"], REF)
        self.assertEqual(r["hold_until"], 1797000000)
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["method"], "POST")
        self.assertEqual(log[0]["path"], "https://poaswap.io/api/v1/take/stash")
        self.assertEqual(log[0]["body"], {"offer": OFFER, "taker": "poa1maker", "ref": REF, "payment_b64": PAY})

    def test_take_stash_status_gets(self):
        swap, log = net({"ref": REF, "status": "receipt_ready"})
        r = swap.take_stash_status(REF)
        self.assertEqual(r["status"], "receipt_ready")
        self.assertEqual(log[0]["method"], "GET")
        self.assertTrue(log[0]["path"].endswith("/take/stash/take%3Aref%3Aabc123"))
        self.assertIsNone(log[0]["body"])
        with self.assertRaisesRegex(TypeError, "ref is required"):
            swap.take_stash_status("")

    def test_cancel_take_stash_deletes(self):
        swap, log = net({"ref": REF, "status": "revoked"})
        r = swap.cancel_take_stash(REF)
        self.assertEqual(r["status"], "revoked")
        self.assertTrue(r["terminal"])
        self.assertEqual(log[0]["method"], "DELETE")
        self.assertTrue(log[0]["path"].endswith("/take/stash/take%3Aref%3Aabc123"))
        with self.assertRaisesRegex(TypeError, "ref is required"):
            swap.cancel_take_stash("")

    def test_feature_off_404_unsupported(self):
        swap, log = routed({"paths": {"/quote": {}, "/compose": {}}}, {"error": "not found"}, 404)
        r = swap.take_stash_status(REF)
        self.assertTrue(r["unsupported"])
        self.assertEqual(r["ref"], REF)
        self.assertIsNone(r["status"])
        self.assertFalse(r["terminal"])
        r2 = swap.stash_take(offer=OFFER, taker="poa1m", ref=REF, payment_b64=PAY)
        self.assertTrue(r2["unsupported"])
        r3 = swap.cancel_take_stash(REF)
        self.assertTrue(r3["unsupported"])
        # the live spec is read at most once per client, on the error path only
        self.assertEqual(len([e for e in log if e["path"].endswith("/openapi.json")]), 1)

    def test_feature_on_404_notfound(self):
        swap, _ = routed({"paths": {"/take/stash": {}, "/take/stash/{ref}": {}}}, {"error": "unknown ref"}, 404)
        with self.assertRaises(NotFound):
            swap.take_stash_status(REF)
        swap2, _ = routed({"paths": {"/take/stash": {}}}, {"error": "unknown ref"}, 404)
        with self.assertRaises(NotFound):
            swap2.stash_take(offer=OFFER, taker="poa1m", ref=REF, payment_b64=PAY)

    def test_feature_unknown_spec_unreadable_404_notfound(self):
        swap, _ = routed(None, {"error": "not found"}, 404)
        with self.assertRaises(NotFound):
            swap.take_stash_status(REF)

    def test_failure_never_leaks_payment(self):
        for status in (422, 409):
            swap, _ = net({"error": "bad", "echo": "no payment here"}, status)
            with self.assertRaises(Exception) as cm:
                swap.stash_take(offer=OFFER, taker="poa1m", ref=REF, payment_b64=PAY)
            self.assertNotIn(PAY, str(cm.exception))
            self.assertNotIn(PAY, json.dumps(getattr(cm.exception, "body", {}) or {}))

    def test_unsupported_stash_helper(self):
        self.assertEqual(unsupported_stash(REF), {"ref": REF, "status": None, "hold_until": None,
                         "expires_ts": None, "terminal": False, "unsupported": True, "raw": {}})
        self.assertIsNone(unsupported_stash(None)["ref"])
        self.assertIsNone(unsupported_stash("")["ref"])


if __name__ == "__main__":
    unittest.main()
