"""S9 part 2 (unreleased): the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
the builders only shape a request from inputs the caller already signed, and the readers normalize a reply dict. Mirrors
sdk/js/test/swapintent.test.js."""
import unittest

from poascan import (V2_INTENT, V2_RESERVE_CODES, is_v2_paused, v2_min_want, validate_v2_offer, v2_cancel_guard, validate_v2_fill,
                     build_v2_intent_reserve, build_hosted_v2_intent_reserve, v2_intent_status_path, hosted_v2_intent_status_path,
                     read_v2_intent, read_v2_intent_list, classify_v2_fill_error, SwapValidationError,
                     HOSTED_V2, HOSTED_V2_ROUTES, HOSTED_V2_CODES, hosted_v2_decision, classify_hosted_v2_reply)


def good_fill():
    return {"type": "swap-fill", "offer": "OFFER1", "v": 2, "proof": {"chain": "solana", "ref": "SIG1", "raw": "YmFzZTY0"}}


def codes(r):
    return [i["code"] for i in r["issues"]]


class TestV2IntentConstants(unittest.TestCase):
    def test_paths_and_minimums(self):
        self.assertEqual(V2_INTENT["self_custody_path"], "/api/swap-v2-intent")
        self.assertEqual(V2_INTENT["hosted_reserve_path"], "/api/hosted/swap-v2-intent")
        self.assertEqual(V2_INTENT["public_status_base"], "/api/swap-v2-intents")
        self.assertEqual(V2_INTENT["min_want"]["solana"], "0.001")
        self.assertEqual(V2_INTENT["min_want"]["ethereum"], "0.0001")
        self.assertEqual(V2_INTENT["min_want"]["base"], "0.00001")
        self.assertEqual(V2_INTENT["max_signed_tx_chars"], 12000)
        self.assertIsInstance(V2_RESERVE_CODES["v2_offer_reserved"], str)


class TestPauseAndMinWant(unittest.TestCase):
    def test_is_v2_paused(self):
        self.assertTrue(is_v2_paused({"code": "v2_paused"}))
        self.assertTrue(is_v2_paused({"body": {"code": "v2_paused"}}))
        self.assertTrue(is_v2_paused("v2_paused"))
        self.assertFalse(is_v2_paused({"code": "v2_cutoff"}))
        self.assertFalse(is_v2_paused(None))

    def test_v2_min_want(self):
        d = v2_min_want("solana")
        self.assertEqual(d["amount"], "0.001")
        self.assertEqual(d["asset"], "SOL")
        self.assertEqual(d["source"], "default")
        self.assertEqual(d["units"], 1000000)  # 0.001 SOL in lamports
        p = v2_min_want("solana", {"swap_v2_min_want": {"solana": "0.002"}})
        self.assertEqual(p["amount"], "0.002")
        self.assertEqual(p["source"], "params")
        self.assertEqual(p["units"], 2000000)
        self.assertIsNone(v2_min_want("dogecoin")["asset"])
        self.assertEqual(v2_min_want("ethereum")["asset"], "ETH")


class TestOfferAndCancelGuards(unittest.TestCase):
    def test_validate_v2_offer(self):
        ok = validate_v2_offer(amount="10.000000", want={"chain": "solana", "asset": "SOL", "amount": "0.5"}, expires_ts=2000, ts=1000)
        self.assertTrue(ok["ok"])
        below = validate_v2_offer(amount="10.000000", want={"chain": "solana", "asset": "SOL", "amount": "0.0005"}, expires_ts=2000, ts=1000)
        self.assertIn("v2_want_below_min", codes(below))
        wrong = validate_v2_offer(amount="10.000000", want={"chain": "solana", "asset": "USDC", "amount": "0.5"}, expires_ts=2000, ts=1000)
        self.assertIn("v2_non_native_want", codes(wrong))
        badchain = validate_v2_offer(amount="10.000000", want={"chain": "bitcoin", "asset": "BTC", "amount": "0.5"}, expires_ts=2000, ts=1000)
        self.assertIn("chain_unsupported", codes(badchain))

    def test_v2_cancel_guard(self):
        unknown = v2_cancel_guard(expires_ts=1000, now_ts=5000, params={})
        self.assertIsNone(unknown["ok"])
        self.assertIn("grace_unknown", unknown["reason"])
        in_grace = v2_cancel_guard(expires_ts=1000, now_ts=1100, params={"swap_v2_settle_grace_s": 600})
        self.assertFalse(in_grace["ok"])
        self.assertEqual(in_grace["code"], "v2_cancel_in_grace")
        self.assertEqual(in_grace["cancel_after_ts"], 1600)
        past = v2_cancel_guard(expires_ts=1000, now_ts=2000, params={"swap_v2_settle_grace_s": 600})
        self.assertTrue(past["ok"])
        self.assertEqual(past["cancel_after_ts"], 1600)


class TestFillAndBuilders(unittest.TestCase):
    def test_validate_and_build(self):
        self.assertTrue(validate_v2_fill(good_fill())["ok"])
        bad_v = dict(good_fill(), v=1)
        self.assertIn("v2_unknown_version", codes(validate_v2_fill(bad_v)))
        bad_type = dict(good_fill(), type="swap-offer")
        self.assertIn("v2_bad_request", codes(validate_v2_fill(bad_type)))
        no_raw = dict(good_fill(), proof={"chain": "solana", "ref": "x"})
        self.assertIn("v2_bad_request", codes(validate_v2_fill(no_raw)))
        bad_chain = dict(good_fill(), proof={"chain": "bitcoin", "ref": "x", "raw": "y"})
        self.assertIn("chain_unsupported", codes(validate_v2_fill(bad_chain)))
        req = build_v2_intent_reserve(good_fill())
        self.assertEqual(req, {"method": "POST", "path": "/api/swap-v2-intent", "body": {"fill": good_fill()}})
        with self.assertRaises(SwapValidationError):
            build_v2_intent_reserve({"type": "swap-fill", "v": 1})

    def test_hosted_builder(self):
        req = build_hosted_v2_intent_reserve(offer="OFFER1", signed_tx="AQID")
        self.assertEqual(req, {"method": "POST", "path": "/api/hosted/swap-v2-intent", "body": {"offer": "OFFER1", "signed_tx": "AQID"}})
        with self.assertRaises(SwapValidationError):
            build_hosted_v2_intent_reserve(offer="", signed_tx="AQID")
        with self.assertRaises(SwapValidationError):
            build_hosted_v2_intent_reserve(offer="O", signed_tx="")
        with self.assertRaises(SwapValidationError):
            build_hosted_v2_intent_reserve(offer="O", signed_tx="A" * 12001)


class TestPathsAndReaders(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(v2_intent_status_path("OFFER 1"), "/api/swap-v2-intents/OFFER%201")
        self.assertEqual(hosted_v2_intent_status_path(offer="O1", ref="R1"), "/api/hosted/swap-v2-intent?offer=O1&ref=R1")
        self.assertEqual(hosted_v2_intent_status_path(), "/api/hosted/swap-v2-intent")

    def test_read_v2_intent(self):
        r = read_v2_intent({"ok": True, "offer": "O1", "ref": "R1", "state": "landed", "release": "attested",
                             "fill": {"secret": 1}, "fill_txid": "TX1", "ttl_s": 900, "idempotent_replay": True,
                             "attestations": {"external_final_signers": 3, "k": 5, "deadline_ts": 2000, "escrow_open": True}})
        self.assertEqual(r["state"], "landed")
        self.assertTrue(r["active"])
        self.assertTrue(r["idempotent_replay"])
        self.assertEqual(r["ttl_s"], 900)
        self.assertEqual(r["fill"], {"secret": 1})  # untouched
        self.assertEqual(r["attestations"]["external_final_signers"], 3)
        self.assertEqual(r["attestations"]["k"], 5)
        self.assertFalse(read_v2_intent({"state": "dead", "why": "no landing"})["active"])
        self.assertTrue(read_v2_intent({"state": "reserved"})["active"])

    def test_read_v2_intent_list(self):
        lst = read_v2_intent_list([{"ref": "R1", "taker": "poa1a", "state": "broadcast", "created": 1000},
                                    {"ref": "R2", "taker": "poa1b", "state": "dead"}])
        self.assertTrue(lst["ok"])
        self.assertEqual(len(lst["rows"]), 2)
        self.assertEqual(lst["active_count"], 1)
        self.assertTrue(lst["spoken_for"])
        self.assertFalse(lst["rows"][0]["has_fill"])
        self.assertFalse(read_v2_intent_list([{"state": "dead"}])["spoken_for"])
        self.assertFalse(read_v2_intent_list(None)["ok"])


class TestClassify(unittest.TestCase):
    def test_classify_v2_fill_error(self):
        temp = classify_v2_fill_error({"fill_error_kind": "temporary"})
        self.assertTrue(temp["retry"])
        self.assertFalse(temp["resign"])
        perm = classify_v2_fill_error({"fill_error_kind": "permanent"})
        self.assertFalse(perm["retry"])
        self.assertTrue(perm["resign"])
        paused = classify_v2_fill_error({"code": "v2_paused"})
        self.assertEqual(paused["kind"], "temporary")
        self.assertTrue(paused["paused"])
        self.assertFalse(paused["resign"])
        paused_perm = classify_v2_fill_error({"code": "v2_paused", "fill_error_kind": "permanent"})
        self.assertTrue(paused_perm["resign"])
        self.assertIsNone(classify_v2_fill_error({})["kind"])


class TestHostedV2Split(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(HOSTED_V2["take_path"], "/api/hosted/swap-take")
        self.assertEqual(HOSTED_V2["intent_path"], "/api/hosted/swap-v2-intent")
        self.assertEqual(HOSTED_V2["intent_path"], V2_INTENT["hosted_reserve_path"])
        self.assertEqual(HOSTED_V2["link_auto_path"], "/api/link-auto")
        self.assertEqual(HOSTED_V2_ROUTES["vault_take"], "hosted_vault_take")
        self.assertIsInstance(HOSTED_V2_CODES["hosted_vault_required"], str)

    def test_vault_route(self):
        d = hosted_v2_decision(offer={"id": "OF1", "v": 2, "chain": "solana"}, account={"vault": True, "auth": "bearer"})
        self.assertTrue(d["ok"])
        self.assertEqual(d["route"], HOSTED_V2_ROUTES["vault_take"])
        self.assertEqual(d["method"], "POST")
        self.assertEqual(d["path"], "/api/hosted/swap-take")
        self.assertEqual(d["body"], {"offer": "OF1"})
        self.assertFalse(d["needs_signed_tx"])
        self.assertEqual(d["poll_path"], "/api/swap-v2-intents/OF1")
        self.assertIsNone(d["reason_code"])

    def test_byo_route(self):
        d = hosted_v2_decision(offer={"id": "OF2", "release": "on_quorum", "chain": "base"}, account={"verifiedWantLink": True, "auth": "pk"})
        self.assertTrue(d["ok"])
        self.assertEqual(d["route"], HOSTED_V2_ROUTES["byo_intent"])
        self.assertEqual(d["path"], "/api/hosted/swap-v2-intent")
        self.assertTrue(d["needs_signed_tx"])
        self.assertIsNone(d["body"])
        self.assertEqual(d["poll_path"], "/api/hosted/swap-v2-intent?offer=OF2")

    def test_pk_only_refused(self):
        d = hosted_v2_decision(offer={"id": "OF3", "v": 2}, account={"auth": "pk"})
        self.assertFalse(d["ok"])
        self.assertIsNone(d["route"])
        self.assertEqual(d["reason_code"], "hosted_vault_required")
        self.assertEqual(d["guidance"], "/api/link-auto")
        self.assertIn("link-auto", d["reason"])
        self.assertNotRegex(d["reason"], r"\bpk_[A-Za-z0-9]")

    def test_pk_auth_never_a_vault(self):
        d = hosted_v2_decision(offer={"id": "OF3b", "v": 2}, account={"vault": True, "auth": "pk"})
        self.assertEqual(d["reason_code"], "hosted_vault_required")

    def test_unknown_and_v1(self):
        unknown = hosted_v2_decision(offer="BAREID", account={"vault": True, "auth": "bearer"})
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["reason_code"], "swap_v2_unverified")
        self.assertIsNone(unknown["is_v2"])
        v1 = hosted_v2_decision(offer={"id": "OF4", "v": 1}, account={"vault": True, "auth": "bearer"})
        self.assertFalse(v1["ok"])
        self.assertEqual(v1["route"], HOSTED_V2_ROUTES["v1_hosted"])
        self.assertEqual(v1["reason_code"], "not_v2_offer")

    def test_chain_unsupported(self):
        d = hosted_v2_decision(offer={"id": "OF5", "v": 2, "want": {"chain": "bitcoin"}}, account={"vault": True, "auth": "bearer"})
        self.assertEqual(d["reason_code"], "chain_unsupported")
        self.assertFalse(d["ok"])

    def test_classify_idempotent_replay(self):
        c = classify_hosted_v2_reply({"ok": True, "idempotent_replay": True, "state": "reserved"})
        self.assertTrue(c["idempotent_replay"])
        self.assertFalse(c["blockhash_expired"])
        self.assertIn("not a second payment", c["reason"])

    def test_classify_reserve_refusal(self):
        by_code = classify_hosted_v2_reply({"code": "v2_offer_reserved"})
        self.assertTrue(by_code["nothing_paid"])
        self.assertFalse(by_code["dead"])
        by_stage = classify_hosted_v2_reply({"ok": False, "stage": "reserve"})
        self.assertTrue(by_stage["nothing_paid"])

    def test_classify_blockhash_expiry(self):
        c = classify_hosted_v2_reply({"code": "blockhash_expired"})
        self.assertTrue(c["blockhash_expired"])
        self.assertTrue(c["dead"])
        self.assertTrue(c["nothing_paid"])
        self.assertTrue(c["resign"])
        none = classify_hosted_v2_reply({"ok": True, "state": "broadcast"})
        self.assertFalse(none["nothing_paid"])
        self.assertFalse(none["resign"])


if __name__ == "__main__":
    unittest.main()
