"""WS39 Round 19 (spec jakegallen/poascan PR 323, items 1 to 6): the self-custody signed fill for the v2 take and
self-custody routes. Pure, offline: no network, no keys, no money. Mirrors sdk/js/test/ws39-signed-fill.test.js."""
import unittest

from poascan import (validate_v2_signed_fill, validate_v2_fill, build_v2_fill_envelope, sign_tx, build_v2_take,
                     read_v2_take, build_v2_self_custody_take, plan_v2_self_custody_take,
                     read_v2_self_custody_take, read_v2_fee_check, SwapValidationError)

OFFER = "a" * 64
FROM = "poa1" + "1" * 30
PROOF = {"chain": "solana", "ref": "5" * 64, "raw": "QQ=="}
SIGNED = {"type": "swap-fill", "offer": OFFER, "v": 2, "proof": PROOF, "from": FROM, "nonce": 7, "parents": [],
          "ts": 1700000000, "cid": "poa-mainnet-1", "sig": "3" * 88}
BARE = {"type": "swap-fill", "offer": OFFER, "v": 2, "proof": PROOF}


def codes(fill):
    return [i["code"] for i in validate_v2_signed_fill(fill)["issues"]]


class ReadOnlyMinepoa:
    """A read-only minepoa stub for build_v2_fill_envelope (next nonce, chain id). No network."""

    def read(self, path, **_kw):
        if path.startswith("/api/nonce/"):
            return {"next_nonce": 9}
        if path == "/api/params":
            return {"chain_id": "poa-mainnet-1"}
        raise AssertionError(path)


class TestValidate(unittest.TestCase):
    def test_full_passes_and_validate_v2_fill_unchanged(self):
        self.assertTrue(validate_v2_signed_fill(SIGNED)["ok"])
        self.assertTrue(validate_v2_fill(SIGNED)["ok"])
        self.assertTrue(validate_v2_fill(BARE)["ok"])  # unchanged: still accepts the bare shape

    def test_each_missing_field_fails_by_name(self):
        self.assertFalse(validate_v2_signed_fill(BARE)["ok"])
        self.assertEqual(len(codes(BARE)), 6)
        for f in ("from", "nonce", "parents", "ts", "cid", "sig"):
            rest = {k: v for k, v in SIGNED.items() if k != f}
            r = validate_v2_signed_fill(rest)
            self.assertFalse(r["ok"], f)
            self.assertTrue(any(f in i["msg"] for i in r["issues"]), f)

    def test_bad_types_rejected(self):
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "nonce": 0})["ok"])
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "nonce": True})["ok"])
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "ts": "1700000000"})["ok"])
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "parents": {}})["ok"])
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "cid": ""})["ok"])
        self.assertFalse(validate_v2_signed_fill({**SIGNED, "sig": "0OIl"})["ok"])
        self.assertEqual(codes("not a dict"), ["v2_bad_request"])


class TestFillEnvelope(unittest.TestCase):
    def test_offline_build_then_sign(self):
        built = build_v2_fill_envelope(ReadOnlyMinepoa(), offer=OFFER, from_=FROM, proof=PROOF)
        self.assertTrue(built["ok"])
        self.assertEqual(built["submit"]["path"], "/api/v1/v2/self-custody")
        self.assertEqual(built["unsigned"], {"type": "swap-fill", "offer": OFFER, "v": 2, "proof": PROOF,
                                             "from": FROM, "nonce": 9, "parents": [], "ts": built["unsigned"]["ts"],
                                             "cid": "poa-mainnet-1"})
        signer = {"address": FROM, "sign": lambda payload: "4" * 88}  # python sign_tx does not verify
        signed = sign_tx(built, signer)
        self.assertEqual(signed["status"], "signed")
        self.assertTrue(validate_v2_signed_fill(signed["signed"])["ok"])


class TestSelfCustodyTake(unittest.TestCase):
    def test_throw_optout_full(self):
        with self.assertRaises(SwapValidationError):
            build_v2_self_custody_take(fill=BARE)
        self.assertEqual(build_v2_self_custody_take(fill=BARE, allow_unsigned_envelope=True)["path"], "/api/v1/v2/self-custody")
        ok = build_v2_self_custody_take(fill=SIGNED, idempotency_key=OFFER)
        self.assertEqual(ok["path"], "/api/v1/v2/self-custody")
        self.assertEqual(ok["fallback"]["path"], "/api/swap-v2-intent")
        self.assertEqual(ok["body"], {"fill": SIGNED})
        with self.assertRaises(TypeError):
            build_v2_self_custody_take()


class TestTake(unittest.TestCase):
    def test_no_fill_byte_identical(self):
        r = build_v2_take(offer=OFFER, signed_tx="QQ==", idempotency_key=OFFER)
        self.assertEqual(r["body"], {"offer": OFFER, "signed_tx": "QQ=="})
        self.assertEqual(r["path"], "/api/v1/v2/take")
        self.assertEqual(r["headers"]["Idempotency-Key"], OFFER)
        pc = build_v2_take(offer=OFFER, signed_tx="QQ==", payer="P", chain="solana", idempotency_key=OFFER)
        self.assertEqual(pc["body"], {"offer": OFFER, "signed_tx": "QQ==", "payer": "P", "chain": "solana"})
        with self.assertRaises(TypeError):
            build_v2_take(offer=OFFER, idempotency_key=OFFER)

    def test_fill_modes(self):
        self.assertEqual(build_v2_take(offer=OFFER, fill=SIGNED, idempotency_key=OFFER)["body"], {"offer": OFFER, "fill": SIGNED})
        both = build_v2_take(offer=OFFER, fill=SIGNED, signed_tx="QQ==", idempotency_key=OFFER)
        self.assertEqual(both["body"], {"offer": OFFER, "fill": SIGNED, "signed_tx": "QQ=="})
        with self.assertRaises(TypeError):
            build_v2_take(offer=OFFER, fill=SIGNED, signed_tx="ZZ==", idempotency_key=OFFER)
        with self.assertRaises(TypeError):
            build_v2_take(offer="b" * 64, fill=SIGNED, idempotency_key=OFFER)
        with self.assertRaises(SwapValidationError):
            build_v2_take(offer=OFFER, fill=BARE, idempotency_key=OFFER)
        self.assertEqual(build_v2_take(offer=OFFER, fill=BARE, idempotency_key=OFFER, allow_unsigned_envelope=True)["body"], {"offer": OFFER, "fill": BARE})


class TestReadTake(unittest.TestCase):
    def test_status_mapping(self):
        scr = read_v2_take({"ok": False, "code": "self_custody_required", "sent": False}, status=401)
        self.assertTrue(scr["self_custody_required"])
        self.assertFalse(scr["sent"])
        self.assertIn("self_custody_required", scr["guidance"])
        self.assertIn("outcome unknown", read_v2_take({"ok": False, "code": "upstream"}, status=502)["guidance"])
        self.assertIn("never resend", read_v2_take({"ok": False, "code": "node_timeout"}, status=504)["guidance"])
        self.assertEqual(read_v2_take({"ok": False, "code": "rate_limited", "retry_after": 5}, status=429)["retry_after"], 5)
        self.assertIn("bad_fill", read_v2_take({"ok": False, "code": "bad_fill"}, status=400)["guidance"])
        landed = read_v2_take({"ok": True, "ref": "r1", "state": "landed", "idempotent_replay": True})
        self.assertTrue(landed["paid"])
        self.assertTrue(landed["idempotent_replay"])
        self.assertTrue(read_v2_take({"code": "not_found"}, status=404)["gated"])


class TestPlanner(unittest.TestCase):
    def test_route_checks_fee(self):
        sc = plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, idempotency_key=OFFER, maker="poa1" + "2" * 30, node_time=1700000050)
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["route"], "self-custody")
        self.assertEqual(sc["request"]["path"], "/api/v1/v2/self-custody")
        self.assertEqual(sc["poll_paths"]["intent"], "/api/swap-v2-intents/" + OFFER)
        self.assertEqual(sc["poll_paths"]["offer"], "/api/swaps/" + OFFER)
        self.assertEqual(sc["fee"]["next"], "bundled_fee")  # addendum 1 item 4: confirmed bundled fee step, no open question
        self.assertNotIn("open_question", sc["fee"])
        self.assertIn('chain="solana"', sc["fee"]["verify"])
        self.assertIsNone(sc["fallback"])
        self.assertTrue(sc["checks"]["maker_distinct"]["ok"])
        self.assertIsNone(sc["checks"]["payer_verified"]["ok"])
        self.assertTrue(sc["checks"]["ts_fresh"]["ok"])
        # addendum 1 item 1: route "take" records the fee-due row from payer, so a "take" plan needs a payer.
        take_no_payer = plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, idempotency_key=OFFER, route="take")
        self.assertFalse(take_no_payer["ok"])
        self.assertIsNone(take_no_payer["request"])
        take_payer = plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, idempotency_key=OFFER, route="take", payer="PayerSol")
        self.assertTrue(take_payer["ok"])
        self.assertEqual(take_payer["request"]["path"], "/api/v1/v2/take")
        self.assertEqual(take_payer["request"]["body"]["payer"], "PayerSol")
        # Nit: maker equals taker is a hard block (ok False, request None), not just an advisory check.
        maker_eq = plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, maker=FROM)
        self.assertFalse(maker_eq["checks"]["maker_distinct"]["ok"])
        self.assertFalse(maker_eq["ok"])
        self.assertIsNone(maker_eq["request"])
        self.assertFalse(plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, payer="A", verified_payer="B")["checks"]["payer_verified"]["ok"])
        self.assertFalse(plan_v2_self_custody_take(offer=OFFER, fill=SIGNED, node_time=1700000200)["checks"]["ts_fresh"]["ok"])
        bare = plan_v2_self_custody_take(offer=OFFER, fill=BARE, idempotency_key=OFFER)
        self.assertFalse(bare["ok"])
        self.assertIsNone(bare["request"])


class TestKeylikeAndGuidance(unittest.TestCase):
    def test_nested_keylike_rejected(self):
        with_seed = {**SIGNED, "proof": {**PROOF, "seed": "nope"}}
        self.assertFalse(validate_v2_signed_fill(with_seed)["ok"])  # addendum 1 item 2: nested proof.seed
        self.assertIn("v2_keylike_field", codes(with_seed))
        with self.assertRaises(TypeError):
            build_v2_self_custody_take(fill=with_seed, idempotency_key=OFFER)
        with self.assertRaises(TypeError):
            build_v2_take(offer=OFFER, fill=with_seed, idempotency_key=OFFER)
        # even the knowingly-bare opt-out never carries a key: the keylike scan runs regardless of allow_unsigned_envelope.
        with self.assertRaises(TypeError):
            build_v2_take(offer=OFFER, fill={**BARE, "private_key": "x"}, idempotency_key=OFFER, allow_unsigned_envelope=True)
        # a public-key field name is allowed (not a secret).
        self.assertTrue(validate_v2_signed_fill({**SIGNED, "proof": {**PROOF, "pubkey": "ok"}})["ok"])
        # the error never echoes the value, only the field name.
        try:
            build_v2_self_custody_take(fill=with_seed, idempotency_key=OFFER)
        except TypeError as e:
            self.assertNotIn("nope", str(e))

    def test_one_route_guidance_and_502(self):
        scr = read_v2_take({"ok": False, "code": "self_custody_required", "sent": False}, status=401)
        self.assertNotIn("use the self-custody route", scr["guidance"])
        self.assertIn("one route", scr["guidance"].lower())
        self.assertIn("never retry", scr["guidance"].lower())
        sc502 = read_v2_self_custody_take({"code": "upstream"}, status=502)
        self.assertFalse(sc502["ok"])
        self.assertFalse(sc502["use_fallback"])
        self.assertIn("OUTCOME UNKNOWN", sc502["guidance"])
        self.assertIn("never retry", sc502["guidance"].lower())

    def test_fee_check_unresolved_never_pays(self):
        r503 = read_v2_fee_check({}, status=503)
        self.assertFalse(r503["ok"])
        self.assertTrue(r503["unresolved"])
        self.assertFalse(r503["paid"])
        stateless = read_v2_fee_check({"ok": True})
        self.assertFalse(stateless["ok"])
        self.assertTrue(stateless["unresolved"])
        self.assertTrue(read_v2_fee_check({"state": "huh"})["unresolved"])
        self.assertTrue(read_v2_fee_check({"state": "pending"})["pending"])
        self.assertTrue(read_v2_fee_check({"state": "pending"})["ok"])
        self.assertTrue(read_v2_fee_check({"state": "paid"})["paid"])


if __name__ == "__main__":
    unittest.main()
