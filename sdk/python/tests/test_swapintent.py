"""S9 part 2: the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
the builders only shape a request from inputs the caller already signed, and the readers normalize a reply dict. Mirrors
sdk/js/test/swapintent.test.js."""
import unittest

from poascan import (V2_INTENT, V2_RESERVE_CODES, is_v2_paused, v2_min_want, v2_min_give, validate_v2_offer, v2_cancel_guard, validate_v2_fill,
                     build_v2_intent_reserve, build_hosted_v2_intent_reserve, v2_intent_status_path, hosted_v2_intent_status_path,
                     read_v2_intent, read_v2_intent_list, classify_v2_fill_error, SwapValidationError,
                     V2_LATE_PAYMENT_WINDOW_S, v2_reservation_ttl, v2_cutoff_guard, v2_reservation_life,
                     v2_pre_sign_guard, v2_ref_spent_guard,
                     HOSTED_V2, HOSTED_V2_ROUTES, HOSTED_V2_CODES, hosted_v2_decision, classify_hosted_v2_reply,
                     build_hosted_v2_swap_take, read_hosted_v2_swap_take, v2_outcome,
                     V2_MAX_TX_AGE_S, V2_MAX_TX_AGE_PARAM, V2_PAUSED_PARAM, v2_max_tx_age_s, v2_reserve_pause_guard,
                     v2_pause_held_decision)

PAR = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1200, "swap_v2_att_skew_s": 300}
OFFER_A = "a9d68e89" + "0" * 56  # dead-fill audit offer shape
OFFER_B = "0af4de6a" + "0" * 56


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

    def test_v2_reservation_ttl(self):
        self.assertEqual(v2_reservation_ttl("solana", {"ttl_s": 600}), {"ttl_s": 600, "source": "reply"})
        self.assertEqual(v2_reservation_ttl("solana", {}), {"ttl_s": 900, "source": "default"})
        self.assertEqual(v2_reservation_ttl("ethereum", None), {"ttl_s": 3600, "source": "default"})
        self.assertEqual(v2_reservation_ttl("bitcoin", {}), {"ttl_s": None, "source": None})
        self.assertEqual(v2_reservation_ttl("base", {"ttl_s": -5})["source"], "default")
        # a FRACTIONAL ttl_s is rejected (parity with JS Number.isInteger): falls back to the default
        self.assertEqual(v2_reservation_ttl("solana", {"ttl_s": 600.5}), {"ttl_s": 900, "source": "default"})
        # an array reply is not a status dict (parity with JS isPlainObject): no reply ttl, default only
        self.assertEqual(v2_reservation_ttl("solana", [{"ttl_s": 600}]), {"ttl_s": 900, "source": "default"})

    def test_v2_cutoff_guard(self):
        far = v2_cutoff_guard(expires_ts=10000, now_ts=1000, chain="solana")
        self.assertTrue(far["ok"])
        self.assertIsNone(far["code"])
        self.assertEqual(far["cutoff_s"], 900)
        self.assertEqual(far["takeable_until_ts"], 9100)
        near = v2_cutoff_guard(expires_ts=1800, now_ts=1000, chain="solana")
        self.assertFalse(near["ok"])
        self.assertEqual(near["code"], "v2_cutoff")
        self.assertEqual(near["remaining_s"], 800)
        # exactly at the cutoff is still a block (needs strictly more than the cutoff)
        self.assertFalse(v2_cutoff_guard(expires_ts=1900, now_ts=1000, chain="solana")["ok"])
        self.assertTrue(v2_cutoff_guard(expires_ts=5000, now_ts=1000, chain="ethereum")["ok"])
        self.assertFalse(v2_cutoff_guard(expires_ts=4000, now_ts=1000, chain="ethereum")["ok"])
        self.assertIsNone(v2_cutoff_guard(expires_ts=5000, now_ts=1000, chain="bitcoin")["ok"])
        self.assertEqual(v2_cutoff_guard(expires_ts=5000, now_ts=1000, chain="bitcoin")["code"], "chain_unsupported")
        self.assertIsNone(v2_cutoff_guard(now_ts=1000, chain="solana")["ok"])
        self.assertIsNone(v2_cutoff_guard(expires_ts=5000, chain="solana")["ok"])
        # a bool is not a valid timestamp (True is 1 in Python; guard rejects it)
        self.assertIsNone(v2_cutoff_guard(expires_ts=True, now_ts=1000, chain="solana")["ok"])

    def test_v2_reservation_life(self):
        held = v2_reservation_life(reply={"state": "reserved", "created": 1000, "ttl_s": 900}, chain="solana", now_ts=1500)
        self.assertTrue(held["holds_offer"])
        self.assertFalse(held["freed"])
        self.assertEqual(held["reserved_until_ts"], 1900)
        self.assertEqual(held["remaining_s"], 400)
        self.assertFalse(held["expired"])
        self.assertEqual(held["ttl_source"], "reply")
        self.assertEqual(held["late_fill_window_s"], V2_LATE_PAYMENT_WINDOW_S)
        lapsed = v2_reservation_life(reply={"state": "reserved", "created": 1000}, chain="solana", now_ts=2000)
        self.assertEqual(lapsed["ttl_source"], "default")
        self.assertEqual(lapsed["reserved_until_ts"], 1900)
        self.assertTrue(lapsed["expired"])
        self.assertFalse(lapsed["holds_offer"])
        self.assertTrue(lapsed["freed"])
        self.assertTrue(lapsed["late_fill_possible"])
        self.assertIn("nothing paid", lapsed["guidance"])
        self.assertIn("72 h", lapsed["guidance"])
        dead = v2_reservation_life(reply={"state": "dead"}, chain="ethereum")
        self.assertTrue(dead["freed"])
        self.assertFalse(dead["holds_offer"])
        self.assertIn("offer released", dead["guidance"])
        bc = v2_reservation_life(reply={"state": "broadcast", "created": 1000, "ttl_s": 900}, chain="solana", now_ts=5000)
        self.assertTrue(bc["expired"])
        self.assertTrue(bc["holds_offer"])
        self.assertFalse(bc["freed"])
        self.assertIn("never re-sign", bc["guidance"])
        override = v2_reservation_life(reply={"state": "reserved", "created": 1000, "ttl_s": 900}, created_ts=5000, chain="solana", now_ts=5100)
        self.assertEqual(override["created_ts"], 5000)
        self.assertEqual(override["reserved_until_ts"], 5900)
        self.assertTrue(override["holds_offer"])
        unknown = v2_reservation_life(reply={"state": "weird"}, chain="solana", now_ts=1)
        self.assertTrue(unknown["freed"])
        self.assertFalse(v2_reservation_life(reply=None, chain="solana")["ok"])
        # an ARRAY reply is not a status dict (parity with JS isPlainObject): ok False, never a freed re-sign invite
        arr = v2_reservation_life(reply=[{"state": "reserved"}], chain="solana", now_ts=1)
        self.assertFalse(arr["ok"])
        self.assertIsNone(arr["state"])
        self.assertFalse(arr["freed"])
        # a FRACTIONAL ttl_s is rejected, so the per-chain default applies and the verdict does not flip to freed on a bad float
        frac = v2_reservation_life(reply={"state": "reserved", "created": 1000, "ttl_s": 100.5}, chain="solana", now_ts=1200)
        self.assertEqual(frac["ttl_source"], "default")
        self.assertEqual(frac["reserved_until_ts"], 1900)
        self.assertTrue(frac["holds_offer"])
        self.assertFalse(frac["freed"])
        # a FRACTIONAL created is rejected too: no created_ts, no reserved_until, offer not freed by a bad float
        frac_created = v2_reservation_life(reply={"state": "reserved", "created": 1000.5, "ttl_s": 900}, chain="solana", now_ts=1200)
        self.assertIsNone(frac_created["created_ts"])
        self.assertIsNone(frac_created["reserved_until_ts"])
        self.assertFalse(frac_created["freed"])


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


class TestPreSignGuard(unittest.TestCase):
    def test_v2_pre_sign_guard(self):
        # free: only a dead row, nothing holds it -> ok True, safe to sign
        free = v2_pre_sign_guard([{"ref": "R0", "taker": "poaX", "state": "dead"}], taker="poaMe")
        self.assertTrue(free["ok"])
        self.assertFalse(free["spoken_for"])
        self.assertIsNone(free["code"])
        self.assertEqual(free["active_count"], 0)

        # another taker holds it -> ok False, v2_offer_reserved, held ref surfaced
        other = v2_pre_sign_guard([{"ref": "R1", "taker": "poaOther", "state": "reserved", "created": 10}], taker="poaMe")
        self.assertFalse(other["ok"])
        self.assertEqual(other["code"], "v2_offer_reserved")
        self.assertFalse(other["by_you"])
        self.assertEqual(other["held_refs"], ["R1"])

        # the active hold is yours by taker -> v2_intent_yours
        mine_by_taker = v2_pre_sign_guard([{"ref": "R2", "taker": "poaMe", "state": "broadcast"}], taker="poaMe")
        self.assertEqual(mine_by_taker["code"], "v2_intent_yours")
        self.assertTrue(mine_by_taker["by_you"])

        # yours by ref even when the taker string is unknown to us
        mine_by_ref = v2_pre_sign_guard([{"ref": "R3", "taker": "poaOther", "state": "landed"}], ref="R3")
        self.assertEqual(mine_by_ref["code"], "v2_intent_yours")
        self.assertTrue(mine_by_ref["by_you"])

        # a dead row does not hold; a landed row by another does
        mixed = v2_pre_sign_guard([{"ref": "D", "state": "dead"}, {"ref": "R4", "taker": "poaOther", "state": "landed"}], taker="poaMe")
        self.assertFalse(mixed["ok"])
        self.assertEqual(mixed["code"], "v2_offer_reserved")
        self.assertEqual(mixed["active_count"], 1)

        # unreadable list -> ok None, never a false pass, spoken_for None
        bad = v2_pre_sign_guard(None, taker="poaMe")
        self.assertIsNone(bad["ok"])
        self.assertIsNone(bad["spoken_for"])
        self.assertIsNone(bad["code"])

        # accepts an already-normalized read_v2_intent_list result
        norm = read_v2_intent_list([{"ref": "R5", "taker": "poaOther", "state": "reserved"}])
        self.assertEqual(v2_pre_sign_guard(norm, taker="poaMe")["code"], "v2_offer_reserved")

        # no taker and no ref: another active row still blocks (reserved, not yours)
        self.assertEqual(v2_pre_sign_guard([{"ref": "R6", "taker": "poaOther", "state": "reserved"}])["code"], "v2_offer_reserved")

        # fail closed on any row the SDK cannot classify: a false pass here signs a wasted v2 payment
        missing = v2_pre_sign_guard([{"ref": "a"}], taker="poaMe")  # missing state
        self.assertIsNone(missing["ok"])
        self.assertIsNone(missing["spoken_for"])
        self.assertIsNone(missing["code"])
        self.assertIsNone(v2_pre_sign_guard([{"state": "Reserved", "ref": "a", "taker": "t"}], taker="poaMe")["ok"])  # wrong case
        self.assertIsNone(v2_pre_sign_guard([{"state": "pending"}], taker="poaMe")["ok"])  # unknown state
        self.assertIsNone(v2_pre_sign_guard({"intents": [None, "x"]}, taker="poaMe")["ok"])  # non-object rows dropped
        # one unknown row poisons an otherwise readable list
        self.assertIsNone(v2_pre_sign_guard([{"ref": "R", "taker": "poaOther", "state": "reserved"}, {"ref": "U", "state": "pending"}], taker="poaMe")["ok"])

    def test_v2_ref_spent_guard(self):
        # the ref holds a live reservation on another offer -> spent, sign a NEW payment
        held = v2_ref_spent_guard([{"ref": "REFX", "taker": "poaOther", "state": "reserved", "created": 1}], ref="REFX")
        self.assertFalse(held["ok"])
        self.assertEqual(held["code"], "v2_ref_spent")
        self.assertTrue(held["spent"])
        self.assertTrue(held["new_ref"])
        self.assertEqual(held["match_count"], 1)
        # a refused take reserves nothing: the guard is pure and returns no intent/reservation object
        self.assertNotIn("intent", held)

        # the ref was spent by a completed fill (landed with a fill present) -> spent
        by_fill = v2_ref_spent_guard([{"ref": "REFY", "taker": "poaMe", "state": "landed", "fill": {"secret": 1}}], ref="REFY")
        self.assertEqual(by_fill["code"], "v2_ref_spent")
        self.assertTrue(by_fill["spent"])

        # the ref appears only on a dead row (no active hold, no fill) -> not spent, safe to use
        free = v2_ref_spent_guard([{"ref": "REFZ", "taker": "poaOther", "state": "dead"}], ref="REFZ")
        self.assertTrue(free["ok"])
        self.assertFalse(free["spent"])
        self.assertEqual(free["match_count"], 1)

        # the ref is nowhere in the view -> not spent (zero matches)
        absent = v2_ref_spent_guard([{"ref": "OTHER", "taker": "poaOther", "state": "reserved"}], ref="MINE")
        self.assertTrue(absent["ok"])
        self.assertEqual(absent["match_count"], 0)

        # a missing ref cannot be checked -> ok None, fail closed, never a pass
        no_ref = v2_ref_spent_guard([{"ref": "REFX", "state": "reserved"}])
        self.assertIsNone(no_ref["ok"])
        self.assertIsNone(no_ref["spent"])

        # an unreadable list -> ok None, fail closed
        bad = v2_ref_spent_guard(None, ref="REFX")
        self.assertIsNone(bad["ok"])

        # accepts an already-normalized read_v2_intent_list result
        norm = read_v2_intent_list([{"ref": "REFN", "taker": "poaOther", "state": "broadcast"}])
        self.assertEqual(v2_ref_spent_guard(norm, ref="REFN")["code"], "v2_ref_spent")

        # fail closed on any row the SDK cannot classify, even when the ref itself is not matched
        self.assertIsNone(v2_ref_spent_guard([{"state": "PENDING", "ref": "r"}], ref="r")["ok"])
        self.assertIsNone(v2_ref_spent_guard([{"ref": "r", "taker": "t"}], ref="r")["ok"])  # missing state
        self.assertIsNone(v2_ref_spent_guard([{"ref": "r", "state": "Reserved"}], ref="r")["ok"])  # wrong case
        self.assertIsNone(v2_ref_spent_guard({"intents": [None, "x"]}, ref="r")["ok"])  # non-object row

        # the reserve-code string is published for callers
        self.assertIsInstance(V2_RESERVE_CODES["v2_ref_spent"], str)


class TestV2Outcome(unittest.TestCase):
    # S11.5 extension item 10: dead-fill outcome reader. Mirrors swapintent.test.js.
    def test_close_refund_is_dead_fill_wins_over_filled(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000},
                       refunds={"refunds": [{"offer": OFFER_A, "source": "close_record"}]}, params=PAR, now_ts=999999)
        self.assertEqual(r["outcome"], "refunded_dead_fill")
        self.assertTrue(r["refunded"])
        self.assertFalse(r["released"])
        self.assertFalse(r["settling"])
        self.assertEqual(r["source"], "close_record")

    def test_swaps_row_escrow_refund(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled"}, refunds={"offer": OFFER_A, "escrow_refund": {"maker": "m"}})
        self.assertEqual(r["outcome"], "refunded_dead_fill")

    def test_refund_wins_over_release(self):
        r = v2_outcome(offer=OFFER_B, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 5},
                       refunds={"refunds": [{"offer": OFFER_B, "source": "close_record"}]}, params=PAR, now_ts=2805)
        self.assertEqual(r["outcome"], "refunded_dead_fill")

    def test_cancel_refund_not_dead_fill(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 3},
                       refunds={"refunds": [{"offer": OFFER_A, "source": "status_refund", "refund_txid": "0xcancel"}]}, params=PAR, now_ts=1500)
        self.assertEqual(r["outcome"], "released")
        self.assertFalse(r["refunded"])

    def test_released_past_deadline(self):
        # D = 2800, D + swap_v2_att_skew_s (300) = 3100; a checked refund source (empty) is supplied
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, refunds=[], params=PAR, now_ts=3200)
        self.assertEqual(r["outcome"], "released")
        self.assertTrue(r["released"])
        self.assertEqual(r["deadline_ts"], 2800)
        self.assertEqual(r["source"], "deadline")

    def test_deadline_without_refund_source_is_refunds_unknown(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, params=PAR, now_ts=3200)
        self.assertEqual(r["outcome"], "settling")
        self.assertFalse(r["released"])
        self.assertEqual(r["source"], "refunds")
        self.assertTrue(r["reason"].startswith("refunds_unknown"))

    def test_past_deadline_but_before_skew_is_settling(self):
        # now 2900 is past D (2800) but before D + skew (3100): a pending dead-fill refund can still land
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, refunds=[], params=PAR, now_ts=2900)
        self.assertEqual(r["outcome"], "settling")
        self.assertFalse(r["released"])

    def test_missing_skew_keeps_deadline_path_settling(self):
        p = {"external_final_k": 3, "swap_v2_settle_grace_s": 600, "swap_v2_attest_window_s": 1200}  # no skew
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, refunds=[], params=p, now_ts=999999)
        self.assertEqual(r["outcome"], "settling")
        self.assertFalse(r["released"])

    def test_released_via_quorum_before_deadline(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 3}, params=PAR, now_ts=1500)
        self.assertEqual(r["outcome"], "released")
        self.assertEqual(r["source"], "attestations")

    def test_settling_too_few_attesters(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 1}, params=PAR, now_ts=1500)
        self.assertEqual(r["outcome"], "settling")
        self.assertFalse(r["released"])

    def test_missing_params_settling_null_deadline(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, params={}, now_ts=999999)
        self.assertEqual(r["outcome"], "settling")
        self.assertIsNone(r["deadline_ts"])

    def test_stale_no_fill_txids_never_released(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": [], "expires_ts": 1000}, params=PAR, now_ts=999999)
        self.assertEqual(r["outcome"], "settling")

    def test_not_filled_is_settling(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "reserved", "expires_ts": 1000}, params=PAR, now_ts=1100)
        self.assertEqual(r["outcome"], "settling")

    def test_v1_reply_unknown_not_v2(self):
        r = v2_outcome(intent={"state": "filled", "release": "broadcast", "broadcast_sig": "sig"})
        self.assertEqual(r["outcome"], "unknown")
        self.assertEqual(r["reason"], "not_v2")
        self.assertEqual(r["source"], "version")

    def test_explicit_v1(self):
        self.assertEqual(v2_outcome(intent={"state": "filled", "v": 1, "fill_txids": ["t1"]})["reason"], "not_v2")

    def test_no_intent_unknown(self):
        r = v2_outcome(intent=None, refunds=None)
        self.assertEqual(r["outcome"], "unknown")
        self.assertEqual(r["source"], "no_intent")

    def test_release_of_shaped_result(self):
        r = v2_outcome(offer=OFFER_A, intent={"released": True, "state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 3}, params=PAR, now_ts=1500)
        self.assertEqual(r["outcome"], "released")

    def test_fractional_k_rejected(self):
        p = dict(PAR, external_final_k=2.5)
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000, "qualified_attestations": 2}, params=p, now_ts=1500)
        self.assertEqual(r["outcome"], "settling")

    def test_balances_never_override(self):
        r = v2_outcome(offer=OFFER_A, intent={"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000},
                       refunds={"refunds": [{"offer": OFFER_A, "source": "close_record"}]}, balances={"maker_delta": "+1000000"}, params=PAR, now_ts=2805)
        self.assertEqual(r["outcome"], "refunded_dead_fill")

    def test_never_raises_on_junk(self):
        for bad in [{}, {"intent": 5}, {"refunds": "x"}, {"params": []},
                    {"intent": {"state": "filled", "fill_txids": ["t1"], "expires_ts": 1000}, "now_ts": "nope", "params": PAR}]:
            try:
                v2_outcome(**bad)
            except Exception as e:  # noqa: BLE001
                self.fail("v2_outcome raised on %r: %r" % (bad, e))



class TestOperatorPause(unittest.TestCase):
    def test_v2_max_tx_age_s(self):
        self.assertEqual(V2_MAX_TX_AGE_S, 1800)
        self.assertEqual(V2_MAX_TX_AGE_PARAM, "max_tx_age_s")
        self.assertEqual(v2_max_tx_age_s(None), 1800)
        self.assertEqual(v2_max_tx_age_s({}), 1800)
        self.assertEqual(v2_max_tx_age_s({"max_tx_age_s": 600}), 600)
        self.assertEqual(v2_max_tx_age_s({"max_tx_age_s": "900"}), 900)
        self.assertEqual(v2_max_tx_age_s({"max_tx_age_s": 0}), 1800)
        self.assertEqual(v2_max_tx_age_s({"max_tx_age_s": -5}), 1800)
        self.assertEqual(v2_max_tx_age_s({"max_tx_age_s": True}), 1800)

    def test_v2_reserve_pause_guard(self):
        self.assertEqual(V2_PAUSED_PARAM, "swap_v2_paused")
        self.assertTrue(v2_reserve_pause_guard()["ok"])
        self.assertTrue(v2_reserve_pause_guard(state={})["ok"])
        self.assertFalse(v2_reserve_pause_guard(state={"code": "v2_paused"})["ok"])
        self.assertFalse(v2_reserve_pause_guard(state="v2_paused")["ok"])
        self.assertFalse(v2_reserve_pause_guard(params={"swap_v2_paused": True})["ok"])
        self.assertFalse(v2_reserve_pause_guard(params={"swap_v2_paused": "true"})["ok"])
        self.assertFalse(v2_reserve_pause_guard(params={"swap_v2_paused": "1"})["ok"])
        self.assertTrue(v2_reserve_pause_guard(params={"swap_v2_paused": False})["ok"])
        blocked = v2_reserve_pause_guard(state={"code": "v2_paused"})
        self.assertEqual(blocked["code"], "v2_paused")
        self.assertTrue(blocked["paused"])

    def test_v2_pause_held_decision(self):
        not_paused = v2_pause_held_decision(state={}, fill_ts=1000, now_ts=2000)
        self.assertFalse(not_paused["paused"])
        self.assertFalse(not_paused["resign"])
        self.assertFalse(not_paused["retry"])
        fresh = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=1500)
        self.assertTrue(fresh["paused"])
        self.assertEqual(fresh["age_s"], 500)
        self.assertFalse(fresh["stale"])
        self.assertTrue(fresh["retry"])
        self.assertFalse(fresh["resign"])
        stale = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=1000 + 1800, offer_expires_ts=9999999999)
        self.assertTrue(stale["stale"])
        self.assertTrue(stale["resign"])
        self.assertFalse(stale["retry"])
        self.assertTrue(stale["offer_open"])
        closed = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=5000, offer_expires_ts=4000)
        self.assertTrue(closed["stale"])
        self.assertFalse(closed["offer_open"])
        self.assertFalse(closed["resign"])
        self.assertFalse(closed["retry"])
        unknown = v2_pause_held_decision(state={"code": "v2_paused"})
        self.assertTrue(unknown["paused"])
        self.assertIsNone(unknown["age_s"])
        self.assertIsNone(unknown["stale"])
        self.assertTrue(unknown["retry"])
        self.assertFalse(unknown["resign"])
        tuned = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=1700, offer_expires_ts=9999999999, params={"max_tx_age_s": 600})
        self.assertEqual(tuned["max_tx_age_s"], 600)
        self.assertTrue(tuned["stale"])
        self.assertTrue(tuned["resign"])

    def test_v2_pause_held_decision_params_only_pause(self):
        # a stale held fill, offer open, pause reported only by the GET /api/params flag: re-sign (same as a reply-reported pause)
        via_params = v2_pause_held_decision(state={}, fill_ts=1000, now_ts=1000 + 1800, offer_expires_ts=9999999999, params={"swap_v2_paused": True})
        self.assertTrue(via_params["paused"])
        self.assertTrue(via_params["stale"])
        self.assertTrue(via_params["resign"])
        # "1" string form also reads as paused; a fresh held fill keeps polling
        fresh_params = v2_pause_held_decision(fill_ts=1000, now_ts=1500, params={"swap_v2_paused": "1"})
        self.assertTrue(fresh_params["paused"])
        self.assertTrue(fresh_params["retry"])
        self.assertFalse(fresh_params["resign"])
        # a falsey flag leaves the decision un-paused
        off = v2_pause_held_decision(fill_ts=1000, now_ts=1500, params={"swap_v2_paused": False})
        self.assertFalse(off["paused"])

    def test_v2_pause_held_decision_fail_closed_unknown_offer_open(self):
        # stale (age known, >= max) but no offer_expires_ts: offer_open is unknown, so do NOT re-sign blind
        no_expiry = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=1000 + 1800)
        self.assertTrue(no_expiry["stale"])
        self.assertIsNone(no_expiry["offer_open"])
        self.assertFalse(no_expiry["resign"])
        self.assertFalse(no_expiry["retry"])
        # an invalid offer_expires_ts reads the same as omitted (offer_open unknown, fail closed)
        bad_expiry = v2_pause_held_decision(state={"code": "v2_paused"}, fill_ts=1000, now_ts=2800, offer_expires_ts="soon")
        self.assertTrue(bad_expiry["stale"])
        self.assertIsNone(bad_expiry["offer_open"])
        self.assertFalse(bad_expiry["resign"])
        self.assertFalse(bad_expiry["retry"])

if __name__ == "__main__":
    unittest.main()


class HostedV2SplitTest(unittest.TestCase):
    """S11.5 item 3 (revived from #376): the hosted take split. Pure, offline. Mirrors swapintent.test.js."""

    def test_decision_routes(self):
        offer = {"id": "OFR", "v": 2, "chain": "solana"}
        vault = hosted_v2_decision(offer, account={"vault": True, "auth": "bearer"})
        self.assertTrue(vault["ok"])
        self.assertEqual(vault["route"], HOSTED_V2_ROUTES["vault_take"])
        self.assertEqual(vault["path"], HOSTED_V2["take_path"])
        self.assertEqual(vault["body"], {"offer": "OFR"})
        pk = hosted_v2_decision(offer, account={"vault": True, "auth": "pk"})
        self.assertFalse(pk["ok"])
        self.assertEqual(pk["reason_code"], "hosted_vault_required")
        self.assertEqual(pk["guidance"], HOSTED_V2["link_auto_path"])

    def test_decision_byo_unknown_nonv2_chain(self):
        offer = {"id": "OFR", "release": "attested", "want": {"chain": "solana"}}
        byo = hosted_v2_decision(offer, account={"verifiedWantLink": True})
        self.assertTrue(byo["ok"])
        self.assertEqual(byo["route"], HOSTED_V2_ROUTES["byo_intent"])
        self.assertTrue(byo["needs_signed_tx"])
        self.assertEqual(hosted_v2_decision(offer, account={})["reason_code"], "hosted_vault_required")
        self.assertEqual(hosted_v2_decision("OFR", account={"vault": True})["reason_code"], "swap_v2_unverified")
        # poascan #323 item 3: the hint points at the live /api/explorer/tx route, never the paused /api/tx one
        self.assertIn("/api/explorer/tx/", HOSTED_V2_CODES["swap_v2_unverified"])
        self.assertNotIn("/api/tx/", HOSTED_V2_CODES["swap_v2_unverified"])
        self.assertEqual(hosted_v2_decision({"id": "OFR", "v": 1})["route"], HOSTED_V2_ROUTES["v1_hosted"])
        self.assertEqual(hosted_v2_decision({"id": "OFR", "v": 2, "chain": "tron"})["reason_code"], "chain_unsupported")

    def test_classify_reply(self):
        self.assertTrue(classify_hosted_v2_reply({"idempotent_replay": True})["idempotent_replay"])
        refused = classify_hosted_v2_reply({"ok": False, "stage": "reserve", "code": "v2_offer_reserved"})
        self.assertTrue(refused["nothing_paid"])
        self.assertFalse(refused["dead"])
        dead = classify_hosted_v2_reply({"code": "blockhash_expired"})
        self.assertTrue(dead["dead"])
        self.assertTrue(dead["resign"])
        self.assertTrue(dead["nothing_paid"])
        self.assertFalse(classify_hosted_v2_reply({"stage": "landed", "state": "landed"})["nothing_paid"])


class HostedV2SwapTakeTest(unittest.TestCase):
    """S11.5 extension item 8: hosted vault v2 swap-take builder and reply reader. Mirrors swapintent.test.js."""

    def test_build(self):
        req = build_hosted_v2_swap_take("OFR")
        self.assertEqual(req, {"ok": True, "method": "POST", "path": "/api/hosted/swap-take", "body": {"offer": "OFR"}, "auth": "bearer"})
        self.assertEqual(build_hosted_v2_swap_take({"id": "OFR2"})["body"]["offer"], "OFR2")
        pk = build_hosted_v2_swap_take("OFR", account={"auth": "pk"})
        self.assertFalse(pk["ok"])
        self.assertEqual(pk["auth"], "bearer")
        self.assertEqual(pk["reason_code"], "hosted_vault_required")
        self.assertIsNone(pk["path"])
        # an own verified-address account (no vault) does NOT use this bearer-only take: typed refusal pointing at the intent path
        byo = build_hosted_v2_swap_take("OFR", account={"verifiedWantLink": True})
        self.assertFalse(byo["ok"])
        self.assertEqual(byo["auth"], "bearer")
        self.assertEqual(byo["reason_code"], "own_verified_use_byo_intent")
        self.assertIsNone(byo["path"])
        self.assertIsNone(byo["body"])
        self.assertEqual(byo["guidance"], "/api/hosted/swap-v2-intent")
        with self.assertRaises(SwapValidationError):
            build_hosted_v2_swap_take("")
        with self.assertRaises(SwapValidationError):
            build_hosted_v2_swap_take(None)

    def test_read_version(self):
        v2 = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "offer": "OFR", "ref": "SIG", "state": "reserved", "release": "attested", "note": "held", "next": "poll the intent"})
        self.assertEqual(v2["version"], "v2")
        self.assertEqual(v2["stage"], "reserved")
        self.assertEqual(v2["note"], "held")
        self.assertFalse(v2["paid"])
        self.assertIsNone(v2["refusal"])
        v1 = read_hosted_v2_swap_take({"stage": "pending_receipt", "ref": "SIG"})
        self.assertEqual(v1["version"], "v1")
        self.assertTrue(v1["paid"])
        v1f = read_hosted_v2_swap_take({"stage": "filled", "broadcast_sig": "BSIG", "fill_txid": "TX"})
        self.assertEqual(v1f["version"], "v1")
        self.assertEqual(v1f["fill_txid"], "TX")

    def test_read_refusals_and_dead(self):
        idem = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "reserved", "release": "attested", "idempotent_replay": True})
        self.assertTrue(idem["idempotent_replay"])
        reserve = read_hosted_v2_swap_take({"status": 409, "body": {"ok": False, "stage": "reserve", "code": "v2_offer_reserved"}})
        self.assertFalse(reserve["paid"])
        self.assertFalse(reserve["ok"])
        self.assertEqual(reserve["refusal"]["kind"], "reserved")
        for code in ("take_in_progress", "v2_payer_changed", "vault_sign_failed"):
            r = read_hosted_v2_swap_take({"ok": False, "stage": "sign", "code": code})
            self.assertFalse(r["paid"], code)
            self.assertEqual(r["refusal"]["code"], code)
        dead = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "dead", "release": "attested"})
        self.assertFalse(dead["paid"])
        self.assertIn("new take is allowed", dead["guidance"])
        nocode = read_hosted_v2_swap_take({"ok": False}, status=400)
        self.assertFalse(nocode["ok"])
        self.assertFalse(nocode["refusal"]["known"])
        self.assertTrue(read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "broadcast", "release": "attested"})["paid"])
        with_fill = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "reserved", "release": "attested", "fill": {"type": "swap-fill"}})
        self.assertEqual(with_fill["fill"], {"type": "swap-fill"})

    def test_read_401_and_dead_spent_elsewhere(self):
        # a pk_ key on the bearer-only take route 401s: map it to the hosted_vault_required refusal with the vault opt-in guidance
        unauth = read_hosted_v2_swap_take({"ok": False}, status=401)
        self.assertFalse(unauth["ok"])
        self.assertEqual(unauth["refusal"]["code"], "hosted_vault_required")
        self.assertEqual(unauth["refusal"]["kind"], "reauth")
        self.assertIn("vault", unauth["guidance"])
        # FUNDS: a dead intent whose why says the single-use ref was spent by a fill on ANOTHER offer: never claim nothing was paid
        spent = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "dead", "release": "attested", "why": "ref spent by a fill on another offer"})
        self.assertFalse(spent["paid"])
        self.assertEqual(spent["why"], "ref spent by a fill on another offer")
        self.assertNotIn("nothing was paid", spent["guidance"])
        self.assertIn("went to the other offer", spent["guidance"])
        self.assertIn("NEW payment", spent["guidance"])
        # a plain dead (no spent-elsewhere why) still reads nothing paid
        plain_dead = read_hosted_v2_swap_take({"ok": True, "stage": "reserved", "state": "dead", "release": "attested", "why": "blockhash expired before landing"})
        self.assertEqual(plain_dead["why"], "blockhash expired before landing")
        self.assertIn("nothing was paid", plain_dead["guidance"])
