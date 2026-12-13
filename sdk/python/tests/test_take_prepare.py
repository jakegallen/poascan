"""S5 (spec jakegallen/poascan#323, POASwap items 15 and 20): idempotent Quick Buy prepare and concurrent-buy slots. Offline: a fake
opener records method, path, body and headers. Unsigned and keyless: the builder carries no amount and no key, money stays strings."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import (SwapClient, NotFound, Conflict, RateLimited, build_buy_prepare, parse_buy_prepare, prepare_refused,  # noqa: E402
                     unsupported_buy_prepare, BUY_PREPARE_PATH, PREPARE_TX_KINDS, PREPARE_REFUSAL_CODES)
from test_hardening import FakeOpener  # noqa: E402

OFFER = "a2ce090e1f4b6d8c3e5a7b9d0f2c4e6a8b0d1f3a5c7e9b1d3f5a7c9e0b2d4f6a"
TAKER = "poa1" + "q" * 38
PAYER = "Payer" + "2" * 33
PREP = {
    "prepare_id": "bp_7f3a2c1904e8",
    "offer": {"offer_id": OFFER, "poa": "1000000.000000", "pay": "0.003", "pay_atomic": "3000000", "price_per_1m_poa": "0.003000", "asset": "SOL", "chain": "solana", "expires_ts": 1797024600},
    "lamports": 3000000,
    "fee": {"bp": 100, "lamports": 30000, "poa": None, "applied": "once", "paid_by": "buyer"},
    "total_lamports": 3030000,
    "txs": [{"kind": "setup", "tx": "AQABB..."}, {"kind": "payment", "tx": "AgADC..."}],
    "nonce": {"slot": 0, "pubkey": "NonceAcct1111111111111111111111111111111111"},
    "expires_at": 1797024480,
    "slot": 0,
    "slots": [{"slot": 0, "address": "NonceAcct1111111111111111111111111111111111", "ready": False, "busy_ref": None},
              {"slot": 1, "address": "NonceAcct2222222222222222222222222222222222", "ready": True, "busy_ref": "tk_prev0001"}],
    "flow": {"approvals": 1, "setup_sol": "0.0015"},
    "never": "the SDK never signs or holds a key",
}


def net(reply=None, status=200):
    if reply is None:
        reply = PREP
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


class BuyPrepare(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(BUY_PREPARE_PATH, "/buy/prepare")
        self.assertEqual(list(PREPARE_TX_KINDS), ["setup", "payment"])
        self.assertIn("slots_full", PREPARE_REFUSAL_CODES)

    def test_build_pure(self):
        req = build_buy_prepare(offer=OFFER, taker=TAKER, payer=PAYER, idempotency_key="qb.2026-12-13:abc-1")
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/buy/prepare")
        self.assertEqual(req["body"], {"offer": OFFER, "taker": TAKER, "payer": PAYER})
        self.assertEqual(req["headers"]["Idempotency-Key"], "qb.2026-12-13:abc-1")

    def test_build_slot(self):
        self.assertEqual(build_buy_prepare(offer=OFFER, taker=TAKER, payer=PAYER, slot=1)["body"]["slot"], 1)
        with self.assertRaises(TypeError):
            build_buy_prepare(offer=OFFER, taker=TAKER, payer=PAYER, slot=-1)

    def test_build_refuses_amount_and_keys(self):
        for bad in ({"amount_poa": "1"}, {"lamports": 3000000}, {"secret": "x"}, {"private_key": "x"}, {"payment_b64": "x"}, {"foo": 1}):
            with self.assertRaises(TypeError):
                build_buy_prepare(offer=OFFER, taker=TAKER, payer=PAYER, **bad)

    def test_build_validates(self):
        with self.assertRaises(TypeError):
            build_buy_prepare(offer="short", taker=TAKER, payer=PAYER)
        with self.assertRaises(TypeError):
            build_buy_prepare(offer=OFFER, taker="nope", payer=PAYER)
        with self.assertRaises(TypeError):
            build_buy_prepare(offer=OFFER, taker=TAKER, payer="0OIl")
        with self.assertRaises(TypeError):
            build_buy_prepare(offer=OFFER, taker=TAKER, payer=PAYER, idempotency_key="has space")

    def test_parse_money_strings_slots_txs(self):
        r = parse_buy_prepare(PREP)
        self.assertEqual(r["prepare_id"], "bp_7f3a2c1904e8")
        self.assertEqual(r["lamports"], "3000000")
        self.assertIsInstance(r["lamports"], str)
        self.assertEqual(r["total_lamports"], "3030000")
        self.assertEqual(r["fee"]["bp"], 100)
        self.assertEqual(r["fee"]["applied"], "once")
        self.assertEqual(r["fee"]["lamports"], "30000")
        self.assertEqual(r["offer"]["poa"], "1000000.000000")
        self.assertEqual([t["kind"] for t in r["txs"]], ["setup", "payment"])
        self.assertEqual(r["slot"], 0)
        self.assertEqual(len(r["slots"]), 2)
        self.assertEqual(r["slots"][1], {"slot": 1, "address": "NonceAcct2222222222222222222222222222222222", "ready": True, "busy_ref": "tk_prev0001"})
        self.assertIsNone(r["slots"][0]["busy_ref"])

    def test_parse_unknown_tx_kind_is_none(self):
        r = parse_buy_prepare({**PREP, "txs": [{"kind": "teleport", "tx": "x"}]})
        self.assertIsNone(r["txs"][0]["kind"])
        self.assertEqual(r["txs"][0]["tx"], "x")

    def test_prepare_buy_posts_idempotency_in_header_not_body(self):
        swap, log = net()
        r = swap.prepare_buy(offer=OFFER, taker=TAKER, payer=PAYER, idempotency_key="qb-1")
        self.assertEqual(r["prepare_id"], "bp_7f3a2c1904e8")
        self.assertEqual(r["lamports"], "3000000")
        call = [c for c in log if c["path"].endswith("/buy/prepare")][0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"].get("Idempotency-key"), "qb-1")
        self.assertNotIn("amount", call["body"])
        self.assertNotIn("idempotency_key", call["body"])

    def test_slots_full_conflict_read_by_prepare_refused(self):
        swap, _ = net({"error": "both slots busy", "code": "slots_full", "busy_until": 1797024999}, status=409)
        with self.assertRaises(Conflict) as cm:
            swap.prepare_buy(offer=OFFER, taker=TAKER, payer=PAYER)
        ref = prepare_refused(cm.exception)
        self.assertEqual(ref["code"], "slots_full")
        self.assertEqual(ref["busy_until"], 1797024999)

    def test_rate_limited_read_by_prepare_refused(self):
        swap, _ = net({"error": "slow down", "code": "rate_limited", "retry_after_s": 12}, status=429)
        with self.assertRaises(RateLimited) as cm:
            swap.prepare_buy(offer=OFFER, taker=TAKER, payer=PAYER)
        ref = prepare_refused(cm.exception)
        self.assertEqual(ref["code"], "rate_limited")
        self.assertEqual(ref["retry_after_s"], 12)

    def test_prepare_refused_none_for_non_refusal(self):
        self.assertIsNone(prepare_refused(NotFound("gone", status=404, code="not_found")))
        self.assertIsNone(prepare_refused(Conflict("dup", status=409, code="something_else")))
        self.assertIsNone(prepare_refused({}))

    def test_feature_detected_unsupported(self):
        swap, _ = routed({"paths": {"/book": {}, "/quote2": {}}}, {"error": "no such route"}, 404)
        r = swap.prepare_buy(offer=OFFER, taker=TAKER, payer=PAYER)
        self.assertTrue(r["unsupported"])
        self.assertEqual(r["txs"], [])
        self.assertEqual(r["slots"], [])
        self.assertEqual(r, unsupported_buy_prepare())

    def test_404_with_route_stays_notfound(self):
        swap, _ = routed({"paths": {"/buy/prepare": {}}}, {"error": "offer gone", "code": "not_open"}, 404)
        with self.assertRaises(NotFound):
            swap.prepare_buy(offer=OFFER, taker=TAKER, payer=PAYER)


if __name__ == "__main__":
    unittest.main()
