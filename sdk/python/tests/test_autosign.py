"""0.7.2 maker auto-sign (on by default when a signer is supplied). Offline: fixture offer terms and receipt signature from the minepoa self-custody CLI vectors, a mock minepoa."""
import json
import os
import unittest

from poascan import autosign as A

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "fixtures", "selfcustody_vectors.json")) as fh:
    V = json.load(fh)
R = V["receipt"]
OFFER = R["offerId"]
NOW = 1796500000_000


def offer_row(**extra):
    return {"offer_id": OFFER, "state": "open", **R["offer"], **extra}


def intent(**extra):
    return {"ref": R["ref"], "taker": R["taker"], "receipt_ready": False, "broadcast": False, "created": 1796404907, **extra}


class HttpErr(Exception):
    def __init__(self, status, body=None, msg="error"):
        super().__init__(msg)
        self.status = status
        self.body = body


class MockMinepoa:
    base_url = "https://minepoa.com"

    def __init__(self, intents=None, offer=None, post=None):
        self.intents, self.offer, self.post = intents, offer, post
        self.seen = []

    @staticmethod
    def _pick(v):
        return v() if callable(v) else v

    def read(self, path, **kw):
        self.seen.append(("GET", path))
        r = self._pick(self.intents if path.startswith("/api/swap-intents/") else self.offer if path.startswith("/api/swaps/") else None)
        if isinstance(r, Exception):
            raise r
        if r is None:
            raise HttpErr(404, None, "HTTP 404")
        return r

    def request(self, method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
        self.seen.append((method, path, body))
        r = self._pick(self.post)
        if isinstance(r, Exception):
            raise r
        return r if r is not None else {"ok": True, "offer": OFFER, "ref": R["ref"], "receipt_ready": True}


def posts(mp):
    return [x for x in mp.seen if x[0] == "POST"]


class DummySigner:
    def __init__(self, address=R["signedBy"], sig=R["recvSig"]):
        self.address = address
        self.sig = sig
        self.calls = []

    def sign(self, payload):
        self.calls.append(payload)
        return self.sig


BASE = dict(offer=OFFER, terms=R["offer"], enabled=True, sleep=lambda s: None, now=lambda: NOW, max_polls=1, background=False)


class AutoSignTests(unittest.TestCase):
    def setUp(self):
        A.reset_auto_sign_dedupe()

    def test_on_by_default_when_signer_supplied(self):
        mp = MockMinepoa([intent()], offer_row())
        sg = DummySigner()
        signed = []
        h = A.auto_sign_receipts(mp, offer=OFFER, terms=R["offer"], signer=sg, sleep=lambda s: None, now=lambda: NOW, max_polls=5, background=False, on_signed=signed.append)
        self.assertEqual(h.done["reason"], "signed")
        self.assertFalse(h.done["dry_run"])
        self.assertEqual(len(sg.calls), 1)
        self.assertEqual(len(posts(mp)), 1)
        self.assertEqual(len(signed), 1)

    def test_opt_out(self):
        skips = []
        mp = MockMinepoa([intent()], offer_row())
        h = A.auto_sign_receipts(mp, **{**BASE, "auto_sign": False}, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(h.done["reason"], "disabled")
        self.assertEqual(skips, ["opted_out"])
        self.assertEqual(mp.seen, [])
        mp2 = MockMinepoa([intent()], offer_row())
        skips2 = []
        A.auto_sign_receipts(mp2, **{**BASE, "enabled": False}, on_skip=lambda e: skips2.append(e["reason"]))
        self.assertEqual(skips2, ["opted_out"])
        self.assertEqual(mp2.seen, [])

    def test_no_signer(self):
        mp = MockMinepoa([intent()], offer_row())
        skips = []
        h = A.auto_sign_receipts(mp, offer=OFFER, terms=R["offer"], sleep=lambda s: None, now=lambda: NOW, max_polls=1, background=False, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(h.done["reason"], "no_signer")
        self.assertEqual(skips, ["no_signer"])
        self.assertEqual(mp.seen, [])

    def test_exactly_one_signs_once(self):
        mp = MockMinepoa([intent()], offer_row())
        sg = DummySigner()
        signed = []
        h = A.auto_sign_receipts(mp, **{**BASE, "max_polls": 5}, signer=sg, live=True, on_signed=signed.append)
        self.assertEqual(h.done["reason"], "signed")
        self.assertEqual(len(sg.calls), 1)
        self.assertEqual(sg.calls[0]["message"], R["message"])
        self.assertEqual(len(posts(mp)), 1)
        self.assertEqual(posts(mp)[0][2], {"offer": OFFER, "ref": R["ref"], "recv_sig": R["recvSig"]})
        self.assertEqual(len(signed), 1)
        self.assertIs(signed[0]["verified"], True)
        mp2 = MockMinepoa([intent()], offer_row())
        sg2 = DummySigner()
        skips = []
        A.auto_sign_receipts(mp2, **BASE, signer=sg2, live=True, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(sg2.calls, [])
        self.assertEqual(posts(mp2), [])
        self.assertEqual(skips, ["duplicate_ref"])

    def test_dry_run_default_posts_nothing(self):
        mp = MockMinepoa([intent()], offer_row())
        sg = DummySigner()
        dry = []
        h = A.auto_sign_receipts(mp, **{**BASE, "max_polls": 3, "dry_run": True}, signer=sg, on_dry_run=dry.append)
        self.assertTrue(h.done["dry_run"])
        self.assertEqual(sg.calls, [])
        self.assertEqual(posts(mp), [])
        self.assertEqual(len(dry), 1)
        self.assertEqual(dry[0]["message"], R["message"])

    def test_two_intents_skip(self):
        mp = MockMinepoa([intent(), intent(ref="otherRef", taker=R["offer"]["maker"])], offer_row())
        sg = DummySigner()
        skips = []
        A.auto_sign_receipts(mp, **BASE, signer=sg, live=True, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(skips, ["multiple_intents"])
        self.assertEqual(sg.calls, [])
        self.assertEqual(posts(mp), [])

    def test_terms_mismatch_skip(self):
        mp = MockMinepoa([intent()], offer_row(want={**R["offer"]["want"], "amount": "0.020000000"}))
        sg = DummySigner()
        skips = []
        A.auto_sign_receipts(mp, **BASE, signer=sg, live=True, on_skip=skips.append)
        self.assertEqual(skips[0]["reason"], "terms_mismatch")
        self.assertEqual(skips[0]["mismatches"], ["want_amount"])
        self.assertEqual(sg.calls, [])

    def test_already_ready_skip(self):
        mp = MockMinepoa([intent(receipt_ready=True)], offer_row())
        sg = DummySigner()
        skips = []
        h = A.auto_sign_receipts(mp, **{**BASE, "max_polls": 4}, signer=sg, live=True, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(skips, ["already_ready"])
        self.assertEqual(h.done["reason"], "already_ready")
        self.assertEqual(sg.calls, [])

    def test_no_intent_expired_not_open(self):
        skips = []
        cb = lambda e: skips.append(e["reason"])
        A.auto_sign_receipts(MockMinepoa([], offer_row()), **BASE, signer=DummySigner(), live=True, on_skip=cb)
        A.auto_sign_receipts(MockMinepoa([intent()], offer_row(expires_ts=1796400000)), **BASE, signer=DummySigner(), live=True, on_skip=cb)
        A.auto_sign_receipts(MockMinepoa([intent()], offer_row(state="cancelled")), **BASE, signer=DummySigner(), live=True, on_skip=cb)
        self.assertEqual(skips, ["no_intent", "expired", "offer_not_open"])

    def test_warming_backoff(self):
        mp = MockMinepoa(HttpErr(503, {"error": "warming up", "code": "warming", "retry_after_s": 20}), offer_row())
        delays, skips = [], []
        A.auto_sign_receipts(mp, **{**BASE, "max_polls": 3, "sleep": delays.append}, signer=DummySigner(), live=True, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(skips, ["warming"])
        self.assertEqual(len(delays), 2)
        for d in delays:
            self.assertTrue(20 <= d <= A.AUTO_SIGN_MAX_BACKOFF_S, d)

    def test_unknown_post_rereads_never_reposts(self):
        reads = {"n": 0}

        def intents():
            reads["n"] += 1
            return [intent()]
        mp = MockMinepoa(intents, offer_row(), post=Exception("request timed out"))
        sg = DummySigner()
        skips = []
        A.auto_sign_receipts(mp, **{**BASE, "max_polls": 4}, signer=sg, live=True, on_skip=skips.append)
        self.assertEqual(len(posts(mp)), 1)
        self.assertEqual(len(sg.calls), 1)
        self.assertEqual(skips[0]["reason"], "post_unknown")
        self.assertTrue(skips[0]["reread"]["read"])
        self.assertGreaterEqual(reads["n"], 3)

    def test_key_material_refused_and_stop(self):
        class Leaky(DummySigner):
            seed = "x"
        with self.assertRaises(ValueError):
            A.auto_sign_receipts(MockMinepoa(), **BASE, signer=Leaky())
        import time as _t
        h = A.auto_sign_receipts(MockMinepoa([], offer_row()), **{**BASE, "max_polls": None, "sleep": None, "background": True}, signer=DummySigner())
        _t.sleep(0.2)
        h.stop()
        h.wait(5)
        self.assertEqual(h.done["reason"], "stopped")
        self.assertLessEqual(h.done["polls"], 3)


    def test_submit_signed_offer_auto_starts_watcher(self):
        from poascan import selfcustody as SC
        offer = V["offer"]["body"]
        row = {"offer_id": V["offer"]["txid"], "state": "open", "maker": offer["from"], "amount": offer["amount"],
               "want": offer["want"], "expires_ts": offer["expires_ts"], "cid": offer["cid"]}
        mp = MockMinepoa([], row)

        def request(method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
            mp.seen.append((method, path, body))
            if path == "/api/submit":
                return {"ok": True, "id": V["offer"]["txid"]}
            return {"ok": True}

        mp.request = request
        r = SC.submit_signed_tx(mp, offer, approve=lambda p: True, dry_run=False, receipt_signer=DummySigner(),
                                auto_sign_options={"max_polls": 1, "dry_run": True, "sleep": lambda s: None, "now": lambda: NOW, "background": False})
        self.assertEqual(r["status"], "accepted")
        self.assertTrue(r["auto_sign_started"])
        self.assertTrue(hasattr(r["auto_sign"], "stop"))
        summary = r["auto_sign"].done
        self.assertTrue(summary["dry_run"])
        self.assertGreaterEqual(summary["polls"], 1)
        self.assertEqual([x for x in mp.seen if x[0] == "POST" and x[1] == "/api/swap-receipt"], [])
        skipped = SC.submit_signed_tx(mp, offer, approve=lambda p: True, dry_run=False, receipt_signer=DummySigner(), auto_sign=False)
        self.assertFalse(skipped["auto_sign_started"])
        self.assertIsNone(skipped["auto_sign"])
        no_signer = SC.submit_signed_tx(mp, offer, approve=lambda p: True, dry_run=False)
        self.assertFalse(no_signer["auto_sign_started"])
        self.assertIn("auto_sign_receipts", no_signer["auto_sign_hint"])

    # WS32 test 9: the v1 900 s receipt cutoff on auto-sign. Inside the window the watcher skips receipt_cutoff and never signs; outside it signs
    # and posts as before. The receipt signature is independent of the clock, so only now() moves between the two cases (item 5 cutoff logic).
    def test_ws32_receipt_cutoff_inside_and_outside(self):
        exp = R["offer"]["expires_ts"]
        inside = (exp - 800) * 1000
        outside = (exp - 901) * 1000
        mp_in = MockMinepoa([intent()], offer_row())
        sg_in = DummySigner()
        skips = []
        h_in = A.auto_sign_receipts(mp_in, offer=OFFER, terms=R["offer"], signer=sg_in, sleep=lambda s: None, now=lambda: inside, max_polls=1, background=False, on_skip=lambda e: skips.append(e["reason"]))
        self.assertEqual(len(sg_in.calls), 0)
        self.assertEqual(h_in.done["reason"], "receipt_cutoff")
        self.assertIn("receipt_cutoff", skips)
        mp_out = MockMinepoa([intent()], offer_row())
        sg_out = DummySigner()
        h_out = A.auto_sign_receipts(mp_out, offer=OFFER, terms=R["offer"], signer=sg_out, sleep=lambda s: None, now=lambda: outside, max_polls=5, background=False)
        self.assertEqual(h_out.done["reason"], "signed")
        self.assertEqual(len(sg_out.calls), 1)
        self.assertEqual(len(posts(mp_out)), 1)

    # WS32 test 9: a post rejected with 409 offer_expired is a terminal refusal: the watcher stops and never re-posts.
    def test_ws32_post_409_offer_expired_terminal(self):
        err = HttpErr(409, {"reason": "offer_expired"}, "gone")
        mp = MockMinepoa([intent()], offer_row(), post=err)
        sg = DummySigner()
        skips = []
        h = A.auto_sign_receipts(mp, offer=OFFER, terms=R["offer"], signer=sg, sleep=lambda s: None, now=lambda: NOW, max_polls=5, background=False, on_skip=skips.append)
        self.assertEqual(len(sg.calls), 1)
        self.assertEqual(len(posts(mp)), 1)
        self.assertEqual(h.done["reason"], "post_rejected")
        pr = next((e for e in skips if e["reason"] == "post_rejected"), None)
        self.assertIsNotNone(pr)
        self.assertTrue(pr["refusal"] and pr["refusal"]["reason"] == "offer_expired")


if __name__ == "__main__":
    unittest.main()
