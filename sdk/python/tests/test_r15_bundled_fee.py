"""WS35 (poascan #323) Addendum 2: the SDK side of the atomic Solana bundled-fee alignment, plus the item 3 quote
builder and the item 4 upgrade-notice fix. Pure and keyless: the SDK signs nothing, sends nothing and opens no socket.
Mirrors sdk/js/test/r15-bundled-fee.test.js. Builds its own signed-shape bytes (no solana dependency). Run:
PYTHONPATH=sdk/python python3 sdk/python/tests/test_r15_bundled_fee.py"""
import base64
import unittest

import poascan as P
from poascan.selfcustody import base58_encode, base58_decode

SYSTEM = base58_encode(bytes(32))
MEMO = P.MEMO_PROGRAM_ID
OID = "a" * 64


def key(seed):
    b = bytearray(32); b[0] = seed; b[31] = seed
    return base58_encode(bytes(b))


def shortvec(n):
    out = []; v = n
    while True:
        b = v & 0x7F; v >>= 7
        if v: b |= 0x80
        out.append(b)
        if not v: break
    return out


def transfer_data(lamports):
    return [2, 0, 0, 0] + list(int(lamports).to_bytes(8, "little"))


TAKER, WANT_TO, FEE_TO = key(10), key(20), key(30)
WANT_LAMPORTS = 1000000
FEE_LAMPORTS = int(P.expected_v2_fee_lamports(WANT_LAMPORTS))   # 10000


def build_bundled(ixs, keys=None, num_signatures=1, versioned=False, lookups=0, trailing=False):
    """Build legacy (or v0) signed-shape bytes for an ordered instruction list. Each ix is
    {"prog": key, "accts": [key...], "data": [bytes]}. keys defaults to [TAKER, WANT_TO, FEE_TO, SYSTEM, MEMO]."""
    keys = keys or [TAKER, WANT_TO, FEE_TO, SYSTEM, MEMO]
    idx = lambda k: keys.index(k)
    out = []
    out += shortvec(num_signatures)
    out += [0] * (num_signatures * 64)
    if versioned:
        out.append(0x80)
    out += [1, 0, 1]
    out += shortvec(len(keys))
    for k in keys:
        out += list(base58_decode(k))
    out += [7] * 32
    out += shortvec(len(ixs))
    for ix in ixs:
        out += [idx(ix["prog"])] + shortvec(len(ix["accts"])) + [idx(a) for a in ix["accts"]] + shortvec(len(ix["data"])) + list(ix["data"])
    if versioned:
        out += shortvec(lookups)
    if trailing:
        out += [0, 0]
    return base64.b64encode(bytes(out)).decode()


def memo_ix(text):
    return {"prog": MEMO, "accts": [], "data": list(text.encode("utf-8"))}


def good_ixs(memo=None):
    return [
        {"prog": SYSTEM, "accts": [TAKER, WANT_TO], "data": transfer_data(WANT_LAMPORTS)},
        {"prog": SYSTEM, "accts": [TAKER, FEE_TO], "data": transfer_data(FEE_LAMPORTS)},
        memo_ix(memo if memo is not None else "poaswap-fee:v2:" + OID),
    ]


def reply(**over):
    r = {"offer": {"offer_id": OID, "want": {"to": WANT_TO, "lamports": WANT_LAMPORTS}}, "chain": "solana",
         "fee": {"to": FEE_TO, "lamports": FEE_LAMPORTS}, "method": "bundled", "fee_after_take": True,
         "take_plan": {"x": 1}, "funds": {"payer": "Payer1"}, "intent": None, "never": None,
         "bundled_fee": {"supported": True, "default": False, "chain": "solana", "tx_version": "legacy", "signer": "payer",
                         "instructions": [
                             {"program": "system", "type": "transfer", "from": "payer", "to": WANT_TO, "lamports": WANT_LAMPORTS},
                             {"program": "system", "type": "transfer", "from": "payer", "to": FEE_TO, "lamports": FEE_LAMPORTS},
                             {"program": "spl-memo", "program_id": MEMO, "memo": "poaswap-fee:v2:" + OID}],
                         "fee_check": {"route": "POST /api/wallet/v2/fee-check", "txid": "bundled payment signature"}}}
    r.update(over)
    return r


class PrepareTake(unittest.TestCase):
    def test_build_never_sends_bundled_fee_and_default_wallet_live(self):
        b = P.build_v2_prepare_take(offer=OID, taker="poa1" + "t" * 38)
        self.assertEqual(b["body"], {"offer": OID, "taker": "poa1" + "t" * 38})
        self.assertNotIn("bundled_fee", b["body"])
        self.assertTrue(b["path"].endswith("?wallet=live"))

    def test_build_with_payer(self):
        b = P.build_v2_prepare_take(offer=OID, taker="poa1" + "t" * 38, payer="Payer1")
        self.assertEqual(b["body"]["payer"], "Payer1")

    def test_build_bad_offer_and_missing_taker_raise(self):
        self.assertRaises(TypeError, P.build_v2_prepare_take, offer="nope", taker="poa1" + "t" * 38)
        self.assertRaises(TypeError, P.build_v2_prepare_take, offer=OID, taker="")

    def test_read_contract_descriptor(self):
        r = P.read_v2_prepare_take(reply())
        self.assertTrue(r["ok"] and r["bundled_fee_supported"] and r["method"] == "bundled")
        self.assertIsInstance(r["bundled_fee"], dict)

    def test_read_no_key_is_false_not_error(self):
        r = P.read_v2_prepare_take(reply(bundled_fee=None))
        self.assertFalse(r["bundled_fee_supported"])
        self.assertIsNone(r["bundled_fee"])

    def test_read_eth_base_no_bundling(self):
        self.assertFalse(P.read_v2_prepare_take(reply(chain="base", bundled_fee=None))["bundled_fee_supported"])

    def test_read_404_gated_409_503(self):
        self.assertTrue(P.read_v2_prepare_take({"code": "not_found"})["gated"])
        self.assertFalse(P.read_v2_prepare_take({"code": "offer_cancelled"})["ok"])
        self.assertEqual(P.read_v2_prepare_take({"code": "offer_filled"})["code"], "offer_filled")
        self.assertFalse(P.read_v2_prepare_take({}, status=503)["ok"])


class Descriptor(unittest.TestCase):
    def test_contract_descriptor_supported(self):
        d = P.read_v2_bundled_fee(reply())
        self.assertTrue(d["supported"] and d["reason"] is None)
        self.assertEqual(d["want_to"], WANT_TO)
        self.assertEqual(d["fee_vault"], FEE_TO)
        self.assertEqual(d["memo"], "poaswap-fee:v2:" + OID)

    def test_mismatches_fail_closed(self):
        r = reply(); r["bundled_fee"]["instructions"][1]["lamports"] = 999999
        self.assertFalse(P.read_v2_bundled_fee(r)["supported"])
        r = reply(); r["bundled_fee"]["instructions"][1]["to"] = key(99)
        self.assertFalse(P.read_v2_bundled_fee(r)["supported"])
        r = reply(); r["bundled_fee"]["instructions"] = list(reversed(r["bundled_fee"]["instructions"]))
        self.assertFalse(P.read_v2_bundled_fee(r)["supported"])
        r = reply(); r["bundled_fee"]["instructions"][2]["memo"] = "poaswap-fee:v2:" + ("b" * 64)
        self.assertFalse(P.read_v2_bundled_fee(r)["supported"])
        r = reply(); r["bundled_fee"]["instructions"][2]["program_id"] = "WrongMemoProgram1111111111111111111111111111"
        self.assertFalse(P.read_v2_bundled_fee(r)["supported"])

    def test_default_never_an_optin(self):
        r = reply(); r["bundled_fee"]["default"] = True
        d = P.read_v2_bundled_fee(r)
        self.assertEqual(d["default"], True)   # surfaced, but the planner still needs an explicit opt-in


def reply_amount(amount, want_lamports, fee_lamports=None):
    """WS36 Round 16 item 1: a reply whose offer.want.amount is `amount` (SOL) and whose instruction/fee lamports match
    `want_lamports`, so a correct SOL to lamports conversion keeps the descriptor supported."""
    fee = fee_lamports if fee_lamports is not None else int(P.expected_v2_fee_lamports(want_lamports))
    return {"offer": {"offer_id": OID, "want": {"to": WANT_TO, "amount": amount}}, "chain": "solana",
            "fee": {"to": FEE_TO, "lamports": fee}, "method": "bundled", "fee_after_take": True,
            "bundled_fee": {"supported": True, "default": False, "chain": "solana", "tx_version": "legacy", "signer": "payer",
                            "instructions": [
                                {"program": "system", "type": "transfer", "from": "payer", "to": WANT_TO, "lamports": want_lamports},
                                {"program": "system", "type": "transfer", "from": "payer", "to": FEE_TO, "lamports": fee},
                                {"program": "spl-memo", "program_id": MEMO, "memo": "poaswap-fee:v2:" + OID}],
                            "fee_check": {"route": "POST /api/wallet/v2/fee-check", "txid": "bundled payment signature"}}}


class SolToLamports(unittest.TestCase):
    def test_want_amount_is_sol_converted_exactly(self):
        cases = [("0.012", 12000000), ("0.001", 1000000), ("1.23456789", 1234567890),
                 ("1.234567891", 1234567891), ("0.000000001", 1), ("1", 1000000000), ("0.0120000000", 12000000)]
        for amount, lam in cases:
            d = P.read_v2_bundled_fee(reply_amount(amount, lam))
            self.assertTrue(d["supported"], f"{amount}: {d['reason']}")
            self.assertEqual(d["want_lamports"], str(lam))
            self.assertEqual(P.plan_v2_take_payment(reply_amount(amount, lam), bundled_fee=True)["mode"], "bundled_fee")
        # numeric (JSON number) amounts, including an exponent-form small number
        self.assertEqual(P.read_v2_bundled_fee(reply_amount(1, 1000000000))["want_lamports"], "1000000000")
        self.assertEqual(P.read_v2_bundled_fee(reply_amount(0.012, 12000000))["want_lamports"], "12000000")
        self.assertEqual(P.read_v2_bundled_fee(reply_amount(0.0000001, 100))["want_lamports"], "100")

    def test_explicit_lamports_conflicts_and_fail_closed(self):
        # explicit want.lamports (amount absent) works
        wl = reply_amount("0.001", 1000000); wl["offer"]["want"] = {"to": WANT_TO, "lamports": 1000000}
        self.assertTrue(P.read_v2_bundled_fee(wl)["supported"])
        # both present and equal is fine
        both = reply_amount("0.001", 1000000); both["offer"]["want"]["lamports"] = 1000000
        self.assertTrue(P.read_v2_bundled_fee(both)["supported"])
        # conflicting amount and lamports fail
        conflict = reply_amount("0.001", 1000000); conflict["offer"]["want"]["lamports"] = 2000000
        self.assertFalse(P.read_v2_bundled_fee(conflict)["supported"])
        # a lamport-valued amount ("12000000" means 12000000 SOL) against a SOL-sized instruction fails
        self.assertFalse(P.read_v2_bundled_fee(reply_amount("12000000", 12000000))["supported"])
        # sub-lamport precision, zero, malformed strings, booleans, non-finite, overflow -> False, no raise
        for bad in ["1.2345678915", "0", ".5", "1.", "", " 12", "1e3", "0x10", "12,0", True, None, {}, [],
                    float("nan"), float("inf"), -1, "99999999999999999999"]:
            r = reply_amount("0.001", 1000000); r["offer"]["want"] = {"to": WANT_TO, "amount": bad}
            self.assertFalse(P.read_v2_bundled_fee(r)["supported"], f"bad amount {bad!r} should fail")
        # non-Solana want.chain / want.asset fail even when the lamports match
        bad_chain = reply_amount("0.001", 1000000); bad_chain["offer"]["want"]["chain"] = "ethereum"
        self.assertFalse(P.read_v2_bundled_fee(bad_chain)["supported"])
        bad_asset = reply_amount("0.001", 1000000); bad_asset["offer"]["want"]["asset"] = "USDC"
        self.assertFalse(P.read_v2_bundled_fee(bad_asset)["supported"])
        # the default planner without opt-in stays separate_fee
        self.assertEqual(P.plan_v2_take_payment(reply_amount("0.012", 12000000))["mode"], "separate_fee")


class Planner(unittest.TestCase):
    def test_default_separate(self):
        p = P.plan_v2_take_payment(reply())
        self.assertEqual(p["mode"], "separate_fee")
        self.assertIsNone(p["instructions"])

    def test_optin_bundled(self):
        p = P.plan_v2_take_payment(reply(), bundled_fee=True)
        self.assertEqual(p["mode"], "bundled_fee")
        self.assertEqual(p["fee_step"], "none: do not call v2/fee")
        self.assertEqual(p["fee_check"]["chain"], "solana")
        self.assertEqual(len(p["instructions"]), 3)

    def test_optin_unsupported_falls_back(self):
        p = P.plan_v2_take_payment(reply(bundled_fee=None), bundled_fee=True)
        self.assertEqual(p["mode"], "separate_fee")
        self.assertTrue(p["bundled_fee_requested"] and p["bundled_fee_supported"] is False and p["reason"])


class ShapeCheck(unittest.TestCase):
    WANT = {"chain": "solana", "asset": "SOL", "to": WANT_TO, "lamports": str(WANT_LAMPORTS)}
    FEE = {"to": FEE_TO, "lamports": str(FEE_LAMPORTS)}

    def chk(self, b64):
        return P.check_v2_bundled_fee_shape(payment_b64=b64, want=self.WANT, fee_leg=self.FEE, taker=TAKER, offer=OID)

    def test_accepts_exact_three_instructions(self):
        v = self.chk(build_bundled(good_ixs()))
        self.assertTrue(v["ok"], v["detail"])
        self.assertEqual(v["want"]["lamports"], str(WANT_LAMPORTS))
        self.assertEqual(v["fee"]["lamports"], str(FEE_LAMPORTS))

    def test_rejects_fee_only(self):
        v = self.chk(build_bundled([
            {"prog": SYSTEM, "accts": [TAKER, FEE_TO], "data": transfer_data(FEE_LAMPORTS)},
            memo_ix("poaswap-fee:v2:" + OID)]))
        self.assertFalse(v["ok"])

    def test_rejects_wrong_order(self):
        ins = good_ixs(); ins[0], ins[1] = ins[1], ins[0]
        self.assertFalse(self.chk(build_bundled(ins))["ok"])

    def test_rejects_extra_instruction(self):
        ins = good_ixs() + [{"prog": SYSTEM, "accts": [TAKER, WANT_TO], "data": transfer_data(1)}]
        self.assertFalse(self.chk(build_bundled(ins))["ok"])

    def test_rejects_trailing_bytes(self):
        self.assertFalse(self.chk(build_bundled(good_ixs(), trailing=True))["ok"])

    def test_rejects_v0_with_lookups(self):
        self.assertFalse(self.chk(build_bundled(good_ixs(), versioned=True, lookups=1))["ok"])

    def test_rejects_wrong_fee_amount(self):
        ins = good_ixs(); ins[1]["data"] = transfer_data(FEE_LAMPORTS + 1)
        self.assertFalse(self.chk(build_bundled(ins))["ok"])

    def test_rejects_wrong_memo(self):
        self.assertFalse(self.chk(build_bundled(good_ixs(memo="poaswap-fee:v2:" + ("b" * 64))))["ok"])

    def test_payment_shape_default_still_refuses_bundled(self):
        # the existing check_v2_payment_shape default must still refuse a same-tx fee (unchanged)
        v = P.check_v2_payment_shape(payment_b64=build_bundled([
            {"prog": SYSTEM, "accts": [TAKER, WANT_TO], "data": transfer_data(WANT_LAMPORTS)},
            {"prog": SYSTEM, "accts": [TAKER, FEE_TO], "data": transfer_data(FEE_LAMPORTS)}]),
            want=self.WANT, fee_leg=self.FEE, taker=TAKER)
        self.assertFalse(v["ok"])


class FeeStepAndUnlock(unittest.TestCase):
    def test_next_step_cases(self):
        pl = P.plan_v2_take_payment(reply(), bundled_fee=True)
        self.assertEqual(P.v2_fee_next_step(pl, None, None)["next"], "wait")
        self.assertEqual(P.v2_fee_next_step(pl, None, True)["next"], "fee_check")
        self.assertEqual(P.v2_fee_next_step(pl, {"paid": True}, True)["next"], "done")
        self.assertEqual(P.v2_fee_next_step(pl, {"pending": True}, True)["next"], "wait")
        self.assertEqual(P.v2_fee_next_step(pl, {"unpaid": True}, True)["next"], "stop")
        self.assertEqual(P.v2_fee_next_step(pl, {"stop": True, "reused": True}, True)["next"], "stop")
        self.assertEqual(P.v2_fee_next_step(P.plan_v2_take_payment(reply()), None, None)["next"], "separate_fee")

    def test_fee_paid_still_reads_already_paid(self):
        r = P.read_v2_fee({"code": "fee_paid"}, status=409)
        self.assertTrue(r["paid"] and r["recovered"] and r["fee_due"] is False)

    def test_unlock_bundled_evidence(self):
        ev = {"take_ref": {"readable": True, "successful": True, "is_fee_tx": True, "bundled_fee": True,
                           "paid_to": "MakerX", "paid_amount": "1000000"}, "want": {"to": "MakerX", "amount": "1000000"}}
        out = P.v2_fee_unlock(ev)
        self.assertTrue(out["unlock"] and out["basis"] == "take_ref")

    def test_unlock_fee_only_still_refused(self):
        # a fee-only tx (no valid want transfer): paid_to differs from want.to -> refused even with bundled_fee True
        ev = {"take_ref": {"readable": True, "successful": True, "is_fee_tx": True, "bundled_fee": True,
                           "paid_to": "Vault", "paid_amount": "10000"}, "want": {"to": "MakerX", "amount": "1000000"}}
        self.assertFalse(P.v2_fee_unlock(ev)["unlock"])


class QuoteAndNotice(unittest.TestCase):
    def test_swaps_quote_builder(self):
        self.assertEqual(P.build_swaps_quote()["path"], "/api/v1/swaps/quote")
        b = P.build_swaps_quote(maker="poa1" + "m" * 38, limit=5, asset="sol")
        self.assertIn("maker=poa1", b["path"])
        self.assertIn("asset=SOL", b["path"])
        self.assertRaises(ValueError, P.build_swaps_quote, limit=0)
        self.assertRaises(ValueError, P.build_swaps_quote, asset="DOGE")
        self.assertRaises(ValueError, P.build_swaps_quote, maker="nope")

    def test_upgrade_notice_item4(self):
        from poascan import update as U
        self.assertIsNone(U.upgrade_available_notice("0.10.2", "0.10.2"))
        self.assertIsNone(U.upgrade_available_notice("0.10.1", "0.10.2"))
        self.assertIsNone(U.upgrade_available_notice("nope", "0.10.2"))
        self.assertIsNotNone(U.upgrade_available_notice("0.10.3", "0.10.2"))


if __name__ == "__main__":
    unittest.main()
