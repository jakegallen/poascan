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

    def test_min_want_number_is_string(self):
        r = v2_error_of({"code": "v2_want_below_min", "min_want": 0.001, "chain": "base"})
        self.assertEqual(r["fields"]["min_want"], "0.001")
        self.assertIsInstance(r["fields"]["min_want"], str)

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

    def test_junk_input(self):
        for x in (None, 123, "", "x", {}):
            r = v2_error_of(x)
            self.assertFalse(r["known"])
            self.assertEqual(r["kind"], "hard")
            self.assertEqual(r["fields"], {})


if __name__ == "__main__":
    unittest.main()
