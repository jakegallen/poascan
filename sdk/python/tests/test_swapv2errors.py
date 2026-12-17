"""S11.5 item 1: the swap v2 node error map. Pure and offline: it reads an error, it never touches the network, a key or
money. One case per known code, plus field extraction, the unknown-code pass-through, and the three input shapes
(PoascanError, a parsed body dict, a bare code string). Mirrors sdk/js/test/swapv2errors.test.js."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import v2_error_of, is_v2_error_code, V2_ERROR_CODES, V2_ERROR_KINDS, BadRequest  # noqa: E402


class V2ErrorMapTests(unittest.TestCase):
    def test_table_shape(self):
        for code, spec in V2_ERROR_CODES.items():
            self.assertIn(spec["kind"], V2_ERROR_KINDS, code)
            self.assertIsInstance(spec["retry"], bool)
            self.assertIsInstance(spec["fields"], tuple)
            self.assertTrue(spec["guidance"])
            for bad in ("http://", "https://", "](", "www."):
                self.assertNotIn(bad, spec["guidance"], code)

    def test_retry_only_vault_sign_failed(self):
        for code, spec in V2_ERROR_CODES.items():
            self.assertEqual(spec["retry"], code == "vault_sign_failed", code)

    def test_every_known_code_resolves(self):
        for code, spec in V2_ERROR_CODES.items():
            r = v2_error_of(code)
            self.assertTrue(r["known"], code)
            self.assertEqual(r["code"], code)
            self.assertEqual(r["kind"], spec["kind"], code)
            self.assertEqual(r["retry"], spec["retry"], code)
            self.assertEqual(r["guidance"], spec["guidance"], code)
            self.assertTrue(is_v2_error_code(code))

    def test_want_below_min_fields(self):
        r = v2_error_of({"code": "v2_want_below_min", "min_want": "0.001", "chain": "solana", "status": 400, "extra": "ignored"})
        self.assertEqual(r["kind"], "hard")
        self.assertEqual(r["fields"], {"min_want": "0.001", "chain": "solana"})

    def test_money_number_shapes(self):
        # an integer-valued number is written as plain digits, never a float field
        r = v2_error_of({"code": "v2_want_below_min", "min_want": 1000, "chain": "base"})
        self.assertEqual(r["fields"]["min_want"], "1000")
        self.assertIsInstance(r["fields"]["min_want"], str)
        # a large but safe-range integer-valued float is plain digits, never exponential (parity with JS String/BigInt)
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": 9007199254740991.0})["fields"]["min_give"], "9007199254740991")
        # above the safe integer range a numeric amount is dropped, never lossy (see test_money_safe_range)
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": 1e16})["fields"], {})
        # money must arrive as a string: a fractional float is dropped, never a lossy or rounded field
        self.assertEqual(v2_error_of({"code": "v2_want_below_min", "min_want": 0.001})["fields"], {})
        # non-finite is dropped, never "nan" or "inf"
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": float("nan")})["fields"], {})
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": float("inf")})["fields"], {})

    def test_cancel_after_ts_int(self):
        self.assertEqual(v2_error_of({"code": "v2_cancel_in_grace", "cancel_after_ts": 1796000000})["fields"]["cancel_after_ts"], 1796000000)
        self.assertEqual(v2_error_of({"code": "v2_cancel_in_grace", "cancel_after_ts": "1796000000"})["fields"]["cancel_after_ts"], 1796000000)
        self.assertEqual(v2_error_of({"code": "v2_cancel_in_grace"})["kind"], "conflict")

    def test_resign_codes(self):
        n = v2_error_of({"code": "bad_nonce", "next_nonce": 42})
        self.assertEqual(n["kind"], "resign")
        self.assertEqual(n["fields"]["next_nonce"], 42)
        for c in ("stale_ts", "bad_sig"):
            r = v2_error_of(c)
            self.assertEqual(r["kind"], "resign")
            self.assertEqual(r["fields"], {})

    def test_malformed_field_absent(self):
        self.assertEqual(v2_error_of({"code": "v2_want_below_min", "min_want": {}, "chain": 5})["fields"], {})
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": 1.5})["fields"], {})

    def test_poascan_error_instance(self):
        e = BadRequest("want too low", code="v2_want_below_min", status=400,
                       body={"code": "v2_want_below_min", "min_want": "0.0001", "chain": "ethereum"})
        r = v2_error_of(e)
        self.assertTrue(r["known"])
        self.assertEqual(r["status"], 400)
        self.assertEqual(r["fields"], {"min_want": "0.0001", "chain": "ethereum"})

    def test_code_shaped_error_field(self):
        r = v2_error_of({"error": "v2_paused"})
        self.assertTrue(r["known"])
        self.assertEqual(r["code"], "v2_paused")
        self.assertEqual(r["kind"], "paused")

    def test_free_text_error_not_a_code(self):
        r = v2_error_of({"error": "the offer want is below the minimum"})
        self.assertFalse(r["known"])
        self.assertIsNone(r["code"])

    def test_unknown_code_status_kind(self):
        self.assertEqual(v2_error_of({"code": "something_new", "status": 409})["kind"], "conflict")
        self.assertEqual(v2_error_of({"code": "something_new", "status": 503})["kind"], "retryable")
        self.assertTrue(v2_error_of({"code": "something_new", "status": 503})["retry"])
        self.assertEqual(v2_error_of({"code": "something_new", "status": 401})["kind"], "reauth")
        self.assertEqual(v2_error_of({"code": "something_new", "status": 500})["kind"], "retryable")
        r = v2_error_of({"code": "something_new", "status": 400})
        self.assertFalse(r["known"])
        self.assertEqual(r["kind"], "hard")
        self.assertFalse(r["retry"])
        self.assertEqual(r["fields"], {})
        self.assertFalse(is_v2_error_code("something_new"))

    def test_second_taker(self):
        self.assertEqual(v2_error_of("v2_offer_reserved")["kind"], "reserved")
        self.assertFalse(v2_error_of("v2_offer_reserved")["retry"])
        self.assertEqual(v2_error_of("v2_intent_yours")["kind"], "mine")

    def test_ref_spent(self):
        r = v2_error_of({"code": "v2_ref_spent", "status": 409})
        self.assertTrue(r["known"])
        self.assertEqual(r["kind"], "hard")
        self.assertFalse(r["retry"])
        self.assertEqual(r["fields"], {})
        self.assertIn("new payment", r["guidance"])

    def test_give_below_min(self):
        r = v2_error_of({"code": "v2_give_below_min", "min_give": "1.000000", "status": 400, "extra": "ignored"})
        self.assertEqual(r["kind"], "hard")
        self.assertFalse(r["retry"])
        self.assertEqual(r["fields"], {"min_give": "1.000000"})
        n = v2_error_of({"code": "v2_give_below_min", "min_give": 1})
        self.assertEqual(n["fields"]["min_give"], "1")
        self.assertIsInstance(n["fields"]["min_give"], str)
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": {}})["fields"], {})

    def test_nested_body_parity(self):
        # a parsed error may carry its code and fields under a nested "body"; read it (JS parity, was None before)
        r = v2_error_of({"status": 409, "body": {"code": "v2_offer_reserved"}})
        self.assertTrue(r["known"])
        self.assertEqual(r["code"], "v2_offer_reserved")
        self.assertEqual(r["kind"], "reserved")
        self.assertEqual(r["status"], 409)
        r2 = v2_error_of({"status": 400, "body": {"code": "v2_want_below_min", "min_want": "0.5", "chain": "solana"}})
        self.assertEqual(r2["fields"], {"min_want": "0.5", "chain": "solana"})

    def test_next_nonce_safe_range(self):
        # a nonce beyond the JS-safe integer range is dropped on both sides so the two SDKs never disagree
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": "9007199254740993"})["fields"], {})
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": 9007199254740993})["fields"], {})
        # the largest exactly-representable value is kept
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": 9007199254740991})["fields"]["next_nonce"], 9007199254740991)

    def test_resign_int_ascii_parity(self):
        # a resign int parses on ASCII digits with a fixed ASCII trim set only, so Python and JS never disagree.
        # Unicode digits, the BOM and C0 whitespace are all rejected (dropped) on both sides.
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": "٣"})["fields"], {})          # Arabic-Indic 3
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": "﻿5"})["fields"], {})          # leading BOM
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": "5\x1c"})["fields"], {})            # trailing FS
        self.assertEqual(v2_error_of({"code": "v2_cancel_in_grace", "cancel_after_ts": "٣"})["fields"], {})
        self.assertEqual(v2_error_of({"code": "v2_cancel_in_grace", "cancel_after_ts": "5\x1c"})["fields"], {})
        # an ASCII-space-padded value is still accepted (the shared trim set keeps the common case working)
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": " 5\t"})["fields"]["next_nonce"], 5)
        self.assertEqual(v2_error_of({"code": "bad_nonce", "next_nonce": "\r\n42\n"})["fields"]["next_nonce"], 42)

    def test_money_safe_range(self):
        # a money amount above the JS-safe integer range is dropped on both sides: a JSON number that large is already
        # rounded at parse in JS, so only a string can carry it without loss. Must-fix S11.5 item 1.
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": 1152921504606847000})["fields"], {})
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": 1e19})["fields"], {})
        # the largest exactly-representable integer is still kept as digits
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": 9007199254740991})["fields"]["min_give"], "9007199254740991")
        # a large amount survives only as a string
        self.assertEqual(v2_error_of({"code": "v2_give_below_min", "min_give": "1152921504606847000"})["fields"]["min_give"], "1152921504606847000")

    def test_code_trailing_newline(self):
        # Python re.match with "$" accepts a trailing newline where JS returns null; fullmatch keeps the two in parity.
        r = v2_error_of({"code": "v2_offer_reserved\n", "status": 409})
        self.assertFalse(r["known"])
        self.assertIsNone(r["code"])
        self.assertEqual(r["kind"], "conflict")
        self.assertIsNone(v2_error_of("v2_offer_reserved\n")["code"])
        self.assertIsNone(v2_error_of({"error": "v2_fill_node_only\n", "status": 400})["code"])

    def test_oversized_code_is_dropped(self):
        # an unbounded or mis-shaped code from the untrusted body is never echoed; route by status instead
        r = v2_error_of({"code": "x" * 500, "status": 409})
        self.assertFalse(r["known"])
        self.assertIsNone(r["code"])
        self.assertEqual(r["kind"], "conflict")

    def test_go_md_v2_door_codes_known(self):
        # S11.5 item 11: the go.md "SWAPS v2" door codes 0.9.1 passed through as unknown. Each must now be a known v2
        # error code (the regression guard) with the kind and no field the spec pins, and none of them retries.
        go_md_v2_door_codes = {
            "not_v2_offer": "hard", "taker_no_verified_link": "hard", "payment_mismatch": "hard",
            "chain_unsupported": "hard", "v2_offer_has_fill": "conflict", "v2_ref_known": "hard",
            "v2_cutoff": "conflict", "v2_no_intent": "hard", "v2_unknown_version": "hard", "v2_inactive": "hard",
            "v2_unregistered_ref": "hard", "v2_ref_other_taker": "hard", "v2_not_landed": "hard",
        }
        for code, kind in go_md_v2_door_codes.items():
            self.assertTrue(is_v2_error_code(code), code)
            r = v2_error_of({"code": code, "status": 400})
            self.assertTrue(r["known"], code)
            self.assertEqual(r["kind"], kind, code)
            self.assertFalse(r["retry"], code)
            self.assertEqual(r["fields"], {}, code)

    def test_junk_input(self):
        for x in (None, 123, "", "x", {}):
            r = v2_error_of(x)
            self.assertFalse(r["known"])
            self.assertEqual(r["kind"], "hard")
            self.assertEqual(r["fields"], {})


if __name__ == "__main__":
    unittest.main()
