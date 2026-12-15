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
        log.append({"method": req.get_method(), "path": req.full_url.split("?")[0], "body": body, "headers": dict(req.header_items())})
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

    def test_cancel_take_stash_revokes(self):
        # S10 item 2: cancel is the orders revoke (POST /orders/<ref>/revoke), not a DELETE; it returns an unsigned nonce_advance.
        swap, log = net({"ref": REF, "order": "receipt_ready", "nonce_advance": "BASE64_UNSIGNED_ADVANCE"})
        r = swap.cancel_take_stash(REF, session="orders-session-token")
        self.assertEqual(r["ref"], REF)
        self.assertEqual(r["order"], "receipt_ready")
        self.assertEqual(r["nonce_advance"], "BASE64_UNSIGNED_ADVANCE")
        self.assertEqual(log[0]["method"], "POST")
        self.assertTrue(log[0]["path"].endswith("/orders/take%3Aref%3Aabc123/revoke"))
        self.assertEqual(log[0]["headers"].get("Authorization"), "Bearer orders-session-token")
        self.assertNotIn("session", log[0]["path"])
        with self.assertRaisesRegex(TypeError, "ref is required"):
            swap.cancel_take_stash("")

    def test_cancel_never_deletes(self):
        swap, log = net({"ref": REF, "order": "revoked"})
        swap.cancel_take_stash(REF, session="s")
        self.assertFalse(any(e["method"] == "DELETE" for e in log))
        self.assertFalse(any("/take/stash" in e["path"] for e in log))

    def test_submit_take_stash_cancel(self):
        swap, log = net({"ref": REF, "order": "revoked"})
        r = swap.submit_take_stash_cancel(REF, "WALLET_SIGNED_ADVANCE", session="s2")
        self.assertEqual(r["ref"], REF)
        self.assertEqual(r["order"], "revoked")
        self.assertEqual(log[0]["method"], "POST")
        self.assertTrue(log[0]["path"].endswith("/orders/take%3Aref%3Aabc123/revoke/submit"))
        self.assertEqual(log[0]["body"], {"signed_tx": "WALLET_SIGNED_ADVANCE"})
        self.assertEqual(log[0]["headers"].get("Authorization"), "Bearer s2")
        with self.assertRaisesRegex(TypeError, "signed_tx is required"):
            swap.submit_take_stash_cancel(REF, "")
        with self.assertRaisesRegex(TypeError, "ref is required"):
            swap.submit_take_stash_cancel("", "tx")

    def test_revoke_caller_max_retries_forced_to_zero(self):
        # S10 part 2: a caller passing max_retries must not collide with the forced 0 (was TypeError in Python, silent in JS).
        swap, log = net({"ref": REF, "order": "receipt_ready", "nonce_advance": "ADV"})
        r = swap.cancel_take_stash(REF, session="s", max_retries=5)
        self.assertEqual(r["ref"], REF)
        self.assertTrue(log[0]["path"].endswith("/orders/take%3Aref%3Aabc123/revoke"))
        swap2, log2 = net({"ref": REF, "order": "revoked"})
        r2 = swap2.submit_take_stash_cancel(REF, "SIGNED", session="s", max_retries=5)
        self.assertEqual(r2["ref"], REF)
        self.assertTrue(log2[0]["path"].endswith("/orders/take%3Aref%3Aabc123/revoke/submit"))

    def test_orders_revoke_401_names_signin(self):
        from poascan import Unauthorized
        swap, _ = net({"error": "login required", "code": "login_required"}, 401)
        with self.assertRaises(Unauthorized) as cm:
            swap.cancel_take_stash(REF, session="secret-session")
        self.assertIn("poaswap-orders-auth-v1", str(cm.exception))
        self.assertNotIn("secret-session", str(cm.exception))

    def test_orders_revoke_idempotent_and_too_late(self):
        from poascan import Conflict
        swap, _ = net({"ref": REF, "order": "revoked", "code": "already_revoked"}, 409)
        r = swap.cancel_take_stash(REF, session="s")
        self.assertEqual(r["order"], "revoked")
        self.assertEqual(r["ref"], REF)
        late, _ = net({"error": "too late", "code": "too_late"}, 409)
        with self.assertRaises(Conflict):
            late.cancel_take_stash(REF, session="s")

    def test_orders_revoke_every_pinned_code_idempotent(self):
        from poascan import Conflict
        for code in ("already_revoked", "order_revoked", "already_done", "ALREADY_REVOKED", "Order_Revoked"):
            swap, _ = net({"ref": REF, "order": "revoked", "code": code}, 409)
            r = swap.cancel_take_stash(REF, session="s")
            self.assertEqual(r["order"], "revoked", code)
            self.assertEqual(r["ref"], REF)
        other, _ = net({"error": "conflict", "code": "held_elsewhere"}, 409)
        with self.assertRaises(Conflict):
            other.cancel_take_stash(REF, session="s")

    def test_pure_orders_revoke_parsers(self):
        from poascan import (ORDERS_PATH, ORDERS_REVOKABLE_STATES, parse_orders_revoke, parse_orders_revoke_submit,
                             unsupported_revoke, unsupported_revoke_submit)
        self.assertEqual(ORDERS_PATH, "/orders")
        self.assertEqual(list(ORDERS_REVOKABLE_STATES), ["checked", "registered", "receipt_ready"])
        self.assertEqual(parse_orders_revoke({"ref": REF, "order": "checked", "nonce_advance": "tx"}),
                         {"ref": REF, "order": "checked", "nonce_advance": "tx", "raw": {"ref": REF, "order": "checked", "nonce_advance": "tx"}})
        self.assertEqual(parse_orders_revoke({"tx": "advance"})["nonce_advance"], "advance")
        self.assertIsNone(parse_orders_revoke({"poa_out": "x"})["nonce_advance"])
        self.assertEqual(parse_orders_revoke(None), {"ref": None, "order": None, "nonce_advance": None, "raw": {}})
        self.assertEqual(parse_orders_revoke_submit({"ref": REF, "order": "revoked"}),
                         {"ref": REF, "order": "revoked", "raw": {"ref": REF, "order": "revoked"}})
        self.assertEqual(unsupported_revoke(REF), {"ref": REF, "order": None, "nonce_advance": None, "unsupported": True, "raw": {}})
        self.assertEqual(unsupported_revoke_submit(REF), {"ref": REF, "order": None, "unsupported": True, "raw": {}})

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
        # the live spec is read at most once per client, on the error path only (stash and orders detection share one read)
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
