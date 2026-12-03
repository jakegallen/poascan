import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import parse_swap_event, verify_any, SignatureError  # noqa: E402
from poascan.webhooks import sign  # noqa: E402

SECRET, BODY, T = "whsec_test", '{"event":"filled","offer":"x"}', 1_800_000_000
NOW = T + 10


def mac(t):
    return sign(SECRET, t, BODY)   # "sha256=<hex>"


class SwapSignatureForms(unittest.TestCase):
    def test_shared_header_case_insensitive(self):
        sig = f"t={T},{mac(T)}"
        for h in ({"poaswap-signature": sig}, {"POASWAP-SIGNATURE": sig}, {"POASwap-Signature": sig}):
            self.assertEqual(parse_swap_event(SECRET, BODY, h, now=NOW), {"event": "filled", "offer": "x"})
            self.assertEqual(verify_any(SECRET, BODY, h, now=NOW), "swap")

    def test_legacy_fill_form(self):
        h = {"x-poaswap-signature": mac(T), "X-POASwap-Timestamp": str(T)}
        self.assertEqual(parse_swap_event(SECRET, BODY, h, now=NOW)["event"], "filled")
        self.assertEqual(verify_any(SECRET, BODY, h, now=NOW), "swap")

    def test_legacy_alert_form(self):
        h = {"X-POASwap-Signature": f"t={T},{mac(T)}"}
        self.assertEqual(parse_swap_event(SECRET, BODY, h, now=NOW)["event"], "filled")
        self.assertEqual(verify_any(SECRET, BODY, h, now=NOW), "swap")

    def test_stale_wrong_secret_and_tampered(self):
        old = T - 301
        for h in ({"POASwap-Signature": f"t={old},{mac(old)}"},
                  {"X-POASwap-Signature": mac(old), "X-POASwap-Timestamp": str(old)},
                  {"X-POASwap-Signature": f"t={old},{mac(old)}"}):
            with self.assertRaises(SignatureError):
                parse_swap_event(SECRET, BODY, h, now=NOW)
        ok = {"POASwap-Signature": f"t={T},{mac(T)}"}
        with self.assertRaises(SignatureError):
            parse_swap_event("other", BODY, ok, now=NOW)
        with self.assertRaises(SignatureError):
            parse_swap_event(SECRET, BODY + " ", ok, now=NOW)
        with self.assertRaises(SignatureError):
            parse_swap_event(SECRET, BODY, ok, now=T + 301)
        self.assertTrue(parse_swap_event(SECRET, BODY, ok, now=T + 300))

    def test_bad_shared_header_is_not_rescued_by_legacy(self):
        h = {"POASwap-Signature": f"t={T},sha256={'0' * 64}", "X-POASwap-Signature": mac(T), "X-POASwap-Timestamp": str(T)}
        with self.assertRaises(SignatureError):
            parse_swap_event(SECRET, BODY, h, now=NOW)
        with self.assertRaises(SignatureError):
            verify_any(SECRET, BODY, h, now=NOW)

    def test_no_header(self):
        with self.assertRaises(SignatureError):
            verify_any(SECRET, BODY, {}, now=NOW)


if __name__ == "__main__":
    unittest.main()
