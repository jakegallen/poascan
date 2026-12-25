"""0.7.4 taker auto-pay, risk limits and kill switch, scoped pending receipts, fill beats book, auto-sign fast poll. Offline: mock minepoa."""
import json
import os
import tempfile
import unittest

from poascan import autopay as P, autosign as A
from poascan.risk import risk_limits, RISK_DEFAULTS, KILL_SWITCH_ENV
from poascan.intents import scope_pending_receipts, fill_beats_book

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "fixtures", "selfcustody_vectors.json")) as fh:
    R = json.load(fh)["receipt"]
OFFER = R["offerId"]
NOW = 1796500000_000


def offer_row(**extra):
    return {"offer_id": OFFER, "state": "held", **R["offer"], **extra}


def intent(**extra):
    return {"ref": R["ref"], "taker": R["taker"], "receipt_ready": True, "broadcast": False, "created": 1796404907, "recv_sig": R["recvSig"], **extra}


class MockMinepoa:
    def __init__(self, intents=None, offer=None):
        self.intents, self.offer, self.seen = intents, offer, []

    def read(self, path, **kw):
        self.seen.append(path)
        r = self.intents if path.startswith("/api/swap-intents/") else self.offer
        return r() if callable(r) else r


class Payer:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def pay(self, p):
        self.calls.append(p)
        if self.fail:
            raise RuntimeError("rpc timeout")
        return {"txid": "SIG1"}


def run(mp, **kw):
    o = dict(offer=OFFER, terms=R["offer"], ref=R["ref"], taker=R["taker"], receipt=R["recvSig"], sleep=lambda s: None, now=lambda: NOW, max_polls=3,
             risk=risk_limits(env={}), background=False)
    o.update(kw)
    h = P.auto_pay_receipts(mp, **o)
    return h.wait(5)


class AutoPay(unittest.TestCase):
    def setUp(self):
        P.reset_auto_pay_dedupe()

    def test_on_and_live_with_payer_pays_once(self):
        py = Payer()
        s = run(MockMinepoa([intent()], offer_row()), payer=py)
        self.assertEqual(s["reason"], "paid")
        self.assertEqual(len(py.calls), 1)
        p = py.calls[0]
        self.assertEqual(p["pay_to"] if "pay_to" in p else p["payTo"], R["offer"]["want"]["to"])
        self.assertTrue(p.get("receipt_verified", p.get("receiptVerified")))

    def test_opt_out_and_no_payer(self):
        for kw in ({"auto_pay": False}, {"enabled": False}):
            py, mp = Payer(), MockMinepoa([intent()], offer_row())
            self.assertEqual(run(mp, payer=py, **kw)["reason"], "disabled")
            self.assertEqual(py.calls, [])
            self.assertEqual(mp.seen, [])
        self.assertEqual(run(MockMinepoa([intent()], offer_row()))["reason"], "no_payer")

    def test_dry_run_wins(self):
        py = Payer()
        run(MockMinepoa([intent()], offer_row()), payer=py, dry_run=True)
        self.assertEqual(py.calls, [])

    def test_never_pays_without_verifying_receipt(self):
        bad = R["recvSig"][:-2] + ("22" if R["recvSig"].endswith("1") else "11")
        py, skips = Payer(), []
        run(MockMinepoa([intent(recv_sig=bad)], offer_row()), payer=py, receipt=bad, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(py.calls, [])
        self.assertIn("receipt_not_verified", skips)

    def test_terms_mismatch_and_not_ready(self):
        for st, why in (((lambda: [intent(receipt_ready=False)]), "not_ready"),):
            py, skips = Payer(), []
            run(MockMinepoa(st, offer_row()), payer=py, max_polls=1, on_skip=lambda e: skips.append(e["reason"]))
            self.assertEqual(py.calls, [])
            self.assertIn(why, skips)
        py, skips = Payer(), []
        run(MockMinepoa([intent()], offer_row(want=dict(R["offer"]["want"], amount="0.020000000"))), payer=py, max_polls=1, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(py.calls, [])
        self.assertIn("terms_mismatch", skips)

    def test_one_payment_per_ref_journal_survives_restart(self):
        rows = []

        class J:
            def append(self, r): rows.append(r)
            def entries(self): return rows
        py = Payer()
        run(MockMinepoa([intent()], offer_row()), payer=py, journal=J())
        run(MockMinepoa([intent()], offer_row()), payer=py, journal=J())
        P.reset_auto_pay_dedupe()
        run(MockMinepoa([intent()], offer_row()), payer=py, journal=J())
        self.assertEqual(len(py.calls), 1)

    def test_throwing_payer_is_never_repaid(self):
        py = Payer(fail=True)
        run(MockMinepoa([intent()], offer_row()), payer=py, max_polls=5)
        run(MockMinepoa([intent()], offer_row()), payer=py, max_polls=5)
        self.assertEqual(len(py.calls), 1)

    def test_refuses_key_carrying_payer(self):
        class Bad:
            secret_key = "x"
            def pay(self, p): pass
        with self.assertRaises(ValueError):
            P.check_payer_hook(Bad())

    def test_kill_switch_and_caps_block(self):
        py, skips = Payer(), []
        run(MockMinepoa([intent()], offer_row()), payer=py, risk=risk_limits(env={KILL_SWITCH_ENV: "1"}), max_polls=1, on_skip=lambda e: skips.append(e["reason"]))
        self.assertIn("kill_switch", skips)
        P.reset_auto_pay_dedupe()
        run(MockMinepoa([intent()], offer_row()), payer=py, risk=risk_limits(env={}, limits={"per_trade_native": {"SOL": 0.001}}), max_polls=1,
            on_skip=lambda e: skips.append(e["reason"]))
        self.assertIn("risk_limit", skips)
        self.assertEqual(py.calls, [])


class Risk(unittest.TestCase):
    def test_defaults_on(self):
        g = risk_limits(env={})
        self.assertEqual(RISK_DEFAULTS["per_trade_usd"], 25.0)
        self.assertTrue(g.check({"kind": "payment", "usd": 10})["ok"])
        self.assertEqual(g.check({"kind": "payment", "usd": 30})["reasons"][0]["code"], "per_trade_cap")
        self.assertTrue(g.check({"kind": "payment", "asset": "SOL", "amount": 0.00003})["ok"])
        self.assertEqual(g.check({"kind": "payment"})["reasons"][0]["code"], "usd_unknown")
        for _ in range(4):
            g.record({"kind": "payment", "asset": "SOL", "amount": 0.25})
        self.assertEqual(g.check({"kind": "payment", "asset": "SOL", "amount": 0.1})["reasons"][0]["code"], "daily_cap")
        self.assertTrue(risk_limits(env={}, limits=False).check({"kind": "payment", "usd": 1e9})["ok"])

    def test_kill_switch(self):
        d = tempfile.mkdtemp()
        f = os.path.join(d, "KILL")
        g = risk_limits(env={}, kill_file=f)
        self.assertTrue(g.check({"kind": "take", "usd": 1})["ok"])
        open(f, "w").close()
        self.assertTrue(g.check({"kind": "take", "usd": 1})["killed"])
        h = risk_limits(env={})
        h.kill("t")
        self.assertFalse(h.check({"kind": "offer", "usd": 1})["ok"])
        h.resume()
        self.assertTrue(h.check({"kind": "offer", "usd": 1})["ok"])
        self.assertTrue(risk_limits(env={KILL_SWITCH_ENV: "1"}, kill_switch=False).check({"kind": "offer", "usd": 1})["ok"])


class ScopeAndFill(unittest.TestCase):
    def test_scope_pending(self):
        other = "a" * 64
        checkin = {"pending": [{"offer": OFFER, "ref": "r1"}, {"offer": OFFER, "ref": "r2"}, {"offer": other, "ref": "r3"}]}
        s = scope_pending_receipts(checkin=checkin, offer=OFFER, intents=[{"ref": "r1", "receipt_ready": True}, {"ref": "r2", "receipt_ready": False}])
        self.assertEqual([e["ref"] for e in s["to_sign"]], ["r2"])
        self.assertEqual(s["already_signed_count"], 1)
        self.assertEqual(s["other_offers_count"], 1)
        self.assertFalse(s["sent"])

    def test_fill_beats_book(self):
        book = {"pairs": [{"asks": [{"id": OFFER, "state": "open"}]}]}
        a = fill_beats_book(offer=OFFER, fill_response={"http_status": 200, "body": {"ok": True}}, book=book)
        self.assertTrue(a["filled"])
        self.assertTrue(a["book_stale"])
        self.assertFalse(fill_beats_book(offer=OFFER, fill_response={"http_status": 503}, book=book)["filled"])


class FastPoll(unittest.TestCase):
    def test_fast_poll_after_intent(self):
        A.reset_auto_sign_dedupe()
        delays = []
        mp = MockMinepoa([dict(intent(receipt_ready=False)), dict(intent(ref="r2", taker="poa1Other", receipt_ready=False))], dict(offer_row(), state="open"))
        h = A.auto_sign_receipts(mp, offer=OFFER, terms=R["offer"], sleep=delays.append, now=lambda: NOW, max_polls=3, fast_poll_s=1.5, dry_run=True, background=False)
        h.wait(5)
        self.assertTrue(delays)
        self.assertTrue(all(d == 1.5 for d in delays), delays)

    def test_notify_wakes(self):
        A.reset_auto_sign_dedupe()
        mp = MockMinepoa([], dict(offer_row(), state="open"))
        h = A.auto_sign_receipts(mp, offer=OFFER, terms=R["offer"], now=lambda: NOW, max_polls=2, dry_run=True, poll_s=60)
        import time
        time.sleep(0.2)
        h.notify({"type": "intent"})
        s = h.wait(5)
        self.assertIsNotNone(s)
        self.assertEqual(s["reason"], "max_polls")

    # WS32 test 5 (item 1): a do_not_pay on the read_receipt result blocks the payer even when a receipt sig is already known on the receipt
    # option and the intent row (the documented probe: receipt is the recv_sig string, the intent row carries recv_sig, read_receipt reports do_not_pay).
    def test_ws32_do_not_pay_from_read_receipt(self):
        P.reset_auto_pay_dedupe()
        py = Payer()
        skips = []
        mp = MockMinepoa([intent(recv_sig=R["recvSig"])], offer_row())
        s = run(mp, payer=py, receipt=R["recvSig"], read_receipt=lambda q: {"recv_sig": R["recvSig"], "do_not_pay": True}, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(py.calls), 0)
        self.assertEqual(len(s["paid_refs"]), 0)
        self.assertIn("do_not_pay", skips)

    # WS32 test 5 (item 2): a passed hold_until on the receipt source blocks the payer, offer far from expiry (hold_until can pass while more than 900 s remain).
    def test_ws32_hold_until_passed(self):
        P.reset_auto_pay_dedupe()
        py = Payer()
        skips = []
        mp = MockMinepoa([intent()], offer_row())
        now_s = NOW // 1000   # NOW is 1796500000 s, offer expires_ts 1796600000: far from the 900 s cutoff
        s = run(mp, payer=py, receipt={"recv_sig": R["recvSig"], "hold_until": now_s - 100}, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(py.calls), 0)
        self.assertEqual(len(s["paid_refs"]), 0)
        self.assertIn("hold_passed", skips)

    # WS32 test 5: inside the v1 900 s cutoff auto-pay skips offer_expiring and stops.
    def test_ws32_offer_expiring_cutoff(self):
        P.reset_auto_pay_dedupe()
        py = Payer()
        skips = []
        late = (1796600000 - 800) * 1000
        mp = MockMinepoa([intent()], offer_row())
        s = run(mp, payer=py, now=lambda: late, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(py.calls), 0)
        self.assertEqual(s["reason"], "offer_expiring")
        self.assertIn("offer_expiring", skips)

    # WS32 test 5: the re-read right before paying also fails closed when do_not_pay appears only on the second read_receipt.
    def test_ws32_reread_do_not_pay(self):
        P.reset_auto_pay_dedupe()
        py = Payer()
        skips = []
        mp = MockMinepoa([intent(recv_sig=R["recvSig"])], offer_row())
        state = {"n": 0}

        def rr(q):
            state["n"] += 1
            return {"recv_sig": R["recvSig"]} if state["n"] <= 1 else {"recv_sig": R["recvSig"], "do_not_pay": True}
        s = run(mp, payer=py, receipt=None, read_receipt=rr, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(py.calls), 0)
        self.assertEqual(len(s["paid_refs"]), 0)
        self.assertIn("do_not_pay", skips)

    # WS32 r2 (item 1, fail closed): a read_receipt hook that RAISES while a recv_sig is already present on both the receipt option and the
    # intent row must never let the payer run. A raised read hook means the receipt is unreadable, so auto-pay fails closed with receipt_unreadable.
    def test_ws32_read_receipt_throws_with_known_sig_fails_closed(self):
        P.reset_auto_pay_dedupe()
        py = Payer()
        skips = []
        mp = MockMinepoa([intent(recv_sig=R["recvSig"])], offer_row())

        def rr(q):
            raise RuntimeError("receipt store down")
        s = run(mp, payer=py, receipt=R["recvSig"], read_receipt=rr, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(py.calls), 0)
        self.assertEqual(len(s["paid_refs"]), 0)
        self.assertIn("receipt_unreadable", skips)
        self.assertNotIn("paid", skips)
        self.assertNotEqual(s["reason"], "paid")
        self.assertIn("receipt_unreadable", P.AUTO_PAY_SKIP_REASONS)


if __name__ == "__main__":
    unittest.main()
