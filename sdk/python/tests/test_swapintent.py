"""S9 part 2 (unreleased): the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
the builders only shape a request from inputs the caller already signed, and the readers normalize a reply dict. Mirrors
sdk/js/test/swapintent.test.js."""
import unittest

from poascan import (V2_INTENT, V2_RESERVE_CODES, is_v2_paused, v2_min_want, v2_min_give, validate_v2_offer, v2_cancel_guard,
                     validate_v2_fill, build_v2_intent_reserve, build_hosted_v2_intent_reserve, v2_intent_status_path,
                     hosted_v2_intent_status_path, read_v2_intent, read_v2_intent_list, classify_v2_fill_error, SwapValidationError)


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

    def test_v2_min_want_bad_params_falls_back(self):
        bad = v2_min_want("solana", {"swap_v2_min_want": "abc"})
        self.assertEqual(bad["amount"], "0.001")
        self.assertEqual(bad["source"], "default")
        self.assertEqual(bad["units"], 1000000)  # the floor stays in force, not None
        bad_map = v2_min_want("solana", {"swap_v2_min_want": {"solana": "not-a-number"}})
        self.assertEqual(bad_map["source"], "default")
        self.assertEqual(bad_map["units"], 1000000)

    def test_v2_min_give(self):
        d = v2_min_give()
        self.assertEqual(d["asset"], "POA")
        self.assertEqual(d["amount"], "1")
        self.assertEqual(d["source"], "default")
        self.assertEqual(d["units"], 1000000)  # 1 POA at 6 decimals
        p = v2_min_give({"swap_v2_min_give": "2.5"})
        self.assertEqual(p["amount"], "2.5")
        self.assertEqual(p["source"], "params")
        self.assertEqual(p["units"], 2500000)
        bad = v2_min_give({"swap_v2_min_give": "nope"})
        self.assertEqual(bad["source"], "default")  # unparseable value falls back, floor never disabled
        self.assertEqual(bad["units"], 1000000)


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

    def test_validate_v2_offer_missing_asset(self):
        no_asset = validate_v2_offer(amount="10.000000", want={"chain": "solana", "amount": "1"}, expires_ts=2000, ts=1000)
        self.assertIn("v2_non_native_want", codes(no_asset))
        # the earlier fail-open probe: tiny want under an unparseable params floor is still caught
        tiny = validate_v2_offer(amount="10.000000", want={"chain": "solana", "asset": "SOL", "amount": "0.0000001"},
                                 expires_ts=2000, ts=1000, params={"swap_v2_min_want": "abc"})
        self.assertIn("v2_want_below_min", codes(tiny))

    def test_validate_v2_offer_min_give(self):
        below = validate_v2_offer(amount="0.5", want={"chain": "solana", "asset": "SOL", "amount": "0.5"}, expires_ts=2000, ts=1000)
        self.assertIn("v2_give_below_min", codes(below))
        self.assertEqual(below["min_give"]["amount"], "1")
        at_floor = validate_v2_offer(amount="1.000000", want={"chain": "solana", "asset": "SOL", "amount": "0.5"}, expires_ts=2000, ts=1000)
        self.assertNotIn("v2_give_below_min", codes(at_floor))
        tuned_up = validate_v2_offer(amount="1.000000", want={"chain": "solana", "asset": "SOL", "amount": "0.5"},
                                     expires_ts=2000, ts=1000, params={"swap_v2_min_give": "2"})
        self.assertIn("v2_give_below_min", codes(tuned_up))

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


class TestRefSpent(unittest.TestCase):
    # R1 (minepoa v0.159.0-ceiling-2283, POASCAN ask on #323): a v2 payment ref is single-use across ALL offers. A take
    # refused with v2_ref_spent registers no intent: nothing is reserved or broadcast, so the refused take must leave no
    # reservation state, and the only safe retry is a NEW payment with a fresh ref (never a resend of the spent ref).
    def test_refused_take_leaves_no_reservation_state(self):
        refused = read_v2_intent({"ok": False, "code": "v2_ref_spent", "why": "ref spent on another offer"})
        self.assertFalse(refused["active"])  # no reservation state after the refusal
        self.assertIsNone(refused["state"])
        self.assertIsNone(refused["release"])
        self.assertIsNone(refused["fill"])  # nothing broadcast, no fill written
        lst = read_v2_intent_list([{"ref": "OTHERREF", "taker": "poa1other", "state": "reserved", "created": 1000}])
        self.assertFalse(any(r["ref"] == "MYSPENTREF" for r in lst["rows"]))
        self.assertIn("single-use across ALL offers", V2_RESERVE_CODES["v2_ref_spent"])
        self.assertIn("Nothing was reserved or broadcast", V2_RESERVE_CODES["v2_ref_spent"])
        self.assertIn("sign a NEW payment", V2_RESERVE_CODES["v2_ref_spent"])
        self.assertIn("never reuse this ref", V2_RESERVE_CODES["v2_ref_spent"])


if __name__ == "__main__":
    unittest.main()
