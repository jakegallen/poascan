"""0.8.1: POA Tools F13 (below_min "1e+06"), F14 (Stuck offer), F15 (contested offer). Offline: recorded POASwap responses from
7:57 AM PT, 9 December 2026 (book expiry moved 10 years out so the time checks do not depend on the date)."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import MinepoaClient, SwapClient, quote_result, offer_status_verdict  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"f081_{n}.json")) as f:
        return json.load(f)


BOOK, SWAPS_STATUS, QUOTE_BELOW = fx("book"), fx("swaps_status"), fx("quote_below_min_ca24dccb")
STATUS = {"21aeb74d": fx("status_21aeb74d"), "a2ce090e": fx("status_a2ce090e"), "e72ddce3": fx("status_e72ddce3")}
ROUTE_QUOTE = {"quote_id": "q_pinned", "route": {"type": "single", "count": 1}, "guard": {"flags": []}}


def full(prefix):
    for pair in BOOK["pairs"]:
        for a in pair.get("asks") or []:
            if a["id"].startswith(prefix):
                return a["id"]
    raise KeyError(prefix)


STUCK, CONTESTED, CLEAN = full("21aeb74d"), full("a2ce090e"), full("e72ddce3")


def net(status_for=lambda i: STATUS.get(i[:8])):
    def fn(n, req):
        p = req.full_url.split("?")[0]
        if p.endswith("/swaps/status"):
            return 200, SWAPS_STATUS
        if p.endswith("/book"):
            return 200, BOOK
        if p.endswith("/quote"):
            return 200, ROUTE_QUOTE
        if p.endswith("/compose"):
            return 200, {"ready": True, "summary": {"funding": {"need": 0.003}, "sol_needed": {"nonce_rent": 0.00106}}}
        if "/status/" in p:
            s = status_for(p.rsplit("/", 1)[1])
            return (200, s) if s else (404, {"error": "not found"})
        if "/api/swap-intents/" in p:
            return 200, []
        if "/api/swaps/" in p:
            return 200, {"state": "open"}
        return 404, {"error": "nope"}
    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    mp = MinepoaClient()
    mp._opener = FakeOpener(fn)
    return swap, mp


def codes(lst):
    return [r.split(":")[0] if isinstance(r, str) else r.get("code") for r in (lst or [])]


class Release081(unittest.TestCase):
    def test_f13_quote_result_min_poa_and_exponent(self):
        r = quote_result(QUOTE_BELOW)
        self.assertEqual((r["kind"], r["smallest"], r["unit"]), ("below_minimum", 1000000.0, "POA"))
        self.assertIn("1e+06 POA", r["message"])
        msg_only = quote_result({"route": {"type": "none", "count": 0}, "pair": {"asset": "SOL"},
                                 "guard": {"flags": [{"code": "below_min", "msg": "Smallest offer is 1e+06 POA listed; offers fill whole"}]}})
        self.assertEqual((msg_only["smallest"], msg_only["unit"]), (1000000.0, "POA"))
        dec = quote_result({"route": {"type": "none", "count": 0}, "guard": {"flags": [{"code": "below_min", "msg": "Smallest offer is 2.5E6 POA"}]}})
        self.assertEqual(dec["smallest"], 2500000.0)
        plain = quote_result({"route": {"type": "none", "count": 0}, "pair": {"asset": "SOL"},
                              "guard": {"flags": [{"code": "below_min", "msg": "Smallest offer is 1 SOL; offers fill whole"}]}})
        self.assertEqual((plain["smallest"], plain["unit"]), (1.0, "SOL"))

    def test_status_verdict(self):
        s = offer_status_verdict(STATUS["21aeb74d"])
        self.assertTrue(s["stuck"])
        self.assertEqual(s["label"], "Stuck")
        self.assertEqual(codes(s["blockers"]), ["stuck"])
        self.assertIn("Don't take it", s["blockers"][0]["msg"])
        c = offer_status_verdict(STATUS["a2ce090e"])
        self.assertTrue(c["contested"])
        self.assertEqual(c["pending_intents"], 2)
        self.assertEqual(codes(c["blockers"]), ["contested"])
        ok = offer_status_verdict(STATUS["e72ddce3"])
        self.assertEqual((ok["stuck"], ok["contested"], ok["blockers"]), (False, False, []))
        unread = offer_status_verdict(None)
        self.assertFalse(unread["read"])
        self.assertIsNone(unread["stuck"])
        self.assertEqual(codes(unread["warnings"]), ["status_unreadable"])

    def test_f14_stuck_blocks(self):
        swap, mp = net()
        q = swap.quote_to_take(STUCK)
        self.assertFalse(q["ok"])
        self.assertTrue(q["blocked"])
        self.assertIn("stuck", codes(q["reasons"]))
        self.assertEqual(q["steps"], [])
        pf = swap.preflight(offer_id=STUCK, minepoa=mp)
        self.assertFalse(pf["ok"])
        self.assertTrue(any(b.startswith("not_stuck:") for b in pf["blockers"]), pf["blockers"])
        self.assertIn("stuck", pf["hints"])

    def test_f15_contested_blocks(self):
        swap, mp = net()
        q = swap.quote_to_take(CONTESTED)
        self.assertFalse(q["ok"])
        self.assertIn("contested", codes(q["reasons"]))
        pf = swap.preflight(offer_id=CONTESTED, minepoa=mp)
        self.assertFalse(pf["ok"])
        self.assertTrue(any(b.startswith("not_contested:") for b in pf["blockers"]), pf["blockers"])

    def test_clean_ok_and_unreadable_status_warns(self):
        swap, mp = net()
        q = swap.quote_to_take(CLEAN)
        self.assertTrue(q["ok"], q["reasons"])
        pf = swap.preflight(offer_id=CLEAN, minepoa=mp)
        self.assertTrue(pf["ok"], pf["blockers"])
        u, _ = net(status_for=lambda i: None)
        q2 = u.quote_to_take(CLEAN)
        self.assertTrue(q2["ok"], q2["reasons"])
        self.assertIn("status_unreadable", codes(q2["warnings"]))
        q3 = u.quote_to_take(CONTESTED)
        self.assertFalse(q3["ok"])
        self.assertIn("contested", codes(q3["reasons"]))


if __name__ == "__main__":
    unittest.main()
