"""WS32 (SDK alignment to minepoa v0.167.0-wal): the pure v1 receipt pay gate, the swap refusal table, the self-custody intent reply
reader, and the submission_landed edge-queue and already_graded-drop guards. Pure and offline: no network, no keys, no money."""
import unittest

import poascan
from poascan import selfcustody
from poascan.selfcustody import submission_landed, sign_offer_receipt, self_custody_broadcast_gate, post_signed_receipt

TX = "ab" * 32
ADDR = "poa1" + "A" * 32
OFFER = "cd" * 32
MAKER = "poa1" + "m" * 32
TAKER = "poa1" + "t" * 32


class Err(Exception):
    def __init__(self, status, body=None):
        super().__init__(f"HTTP {status}")
        self.status, self.body = status, body


class Fake:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def read(self, path, **kw):
        self.calls.append(path)
        v = self.routes.get(path.split("?")[0], Err(404))
        v = v() if callable(v) else v
        if isinstance(v, Exception):
            raise v
        return v


class WS32GateTests(unittest.TestCase):
    def test_exports_and_version(self):
        self.assertEqual(poascan.__version__, "0.10.1")
        self.assertEqual(poascan.V1_RECEIPT_CUTOFF_S, 900)
        for n in ("receipt_pay_gate", "read_swap_refusal", "read_self_custody_intent_reply"):
            self.assertTrue(callable(getattr(poascan, n)), n)
        self.assertIn("offer_expired", poascan.SWAP_REFUSAL_REASONS)

    def test_gate_do_not_pay(self):
        g = poascan.receipt_pay_gate
        self.assertFalse(g({"do_not_pay": True})["pay_ok"])
        self.assertEqual(g({"do_not_pay": True})["reason"], "do_not_pay")
        self.assertEqual(g({"do_not_pay": True, "reason": "offer_closed"})["reason"], "offer_closed")
        self.assertEqual(g({"do_not_pay": True, "reason": "weird_other"})["reason"], "do_not_pay")
        self.assertFalse(g({"do_not_pay": "true"}, expires_ts=5000, now_ts=100)["do_not_pay"])
        self.assertTrue(g({"do_not_pay": 1}, expires_ts=5000, now_ts=100)["pay_ok"])
        self.assertTrue(g({"do_not_pay": True, "broadcast": True})["already_paid_hint"])

    def test_gate_cutoff_boundary_and_v2(self):
        g = poascan.receipt_pay_gate
        self.assertFalse(g({}, expires_ts=1000, now_ts=100)["pay_ok"])
        self.assertEqual(g({}, expires_ts=1000, now_ts=100)["reason"], "offer_expired")
        self.assertTrue(g({}, expires_ts=1001, now_ts=100)["pay_ok"])
        self.assertTrue(g({"v": 2}, expires_ts=1000, now_ts=100)["pay_ok"])
        self.assertTrue(g({}, expires_ts=1000, now_ts=100, offer_version=2)["pay_ok"])
        self.assertIsNone(g({}, )["cutoff_ts"])

    def test_gate_hold_until(self):
        g = poascan.receipt_pay_gate
        self.assertEqual(g({"hold_until": 50}, now_ts=100)["reason"], "hold_passed")
        r = g({"hold_until": 9999, "receipt_ready": True}, expires_ts=1000, now_ts=50)
        self.assertTrue(r["pay_ok"])
        self.assertIn("effective deadline", r["next"])
        # do_not_pay must not drop the clamp note from next (WS32 nice-to-have)
        dnp = g({"do_not_pay": True, "hold_until": 9999}, expires_ts=1000, now_ts=50)
        self.assertFalse(dnp["pay_ok"])
        self.assertTrue(dnp["do_not_pay"])
        self.assertIn("effective deadline", dnp["next"])

    def test_refusal_table(self):
        self.assertTrue(poascan.read_swap_refusal({"reason": "take_in_progress"})["known"])
        self.assertEqual(poascan.read_swap_refusal({}, status=503)["reason"], "offer_index_warming")
        self.assertFalse(poascan.read_swap_refusal({"reason": "brand_new"})["known"])

    def test_self_custody_intent_reply(self):
        a = poascan.read_self_custody_intent_reply({"reason": "offer_expired"}, status=409)
        self.assertFalse(a["registered"]); self.assertFalse(a["pay_ok"])
        b = poascan.read_self_custody_intent_reply({"do_not_pay": True}, status=200)
        self.assertTrue(b["registered"]); self.assertFalse(b["pay_ok"]); self.assertTrue(b["do_not_pay"])
        c = poascan.read_self_custody_intent_reply({"reason": "take_in_progress"}, status=409)
        self.assertFalse(c["registered"]); self.assertFalse(c["pay_ok"])
        d = poascan.read_self_custody_intent_reply({"receipt_ready": True}, status=200)
        self.assertTrue(d["registered"]); self.assertTrue(d["pay_ok"])
        # item 3: fail closed on an error status that is not a clean recognized reply
        e = poascan.read_self_custody_intent_reply({"reason": "weird_other"}, status=409)
        self.assertFalse(e["registered"]); self.assertFalse(e["pay_ok"])
        f = poascan.read_self_custody_intent_reply({}, status=409)
        self.assertFalse(f["registered"]); self.assertFalse(f["pay_ok"])
        g5 = poascan.read_self_custody_intent_reply({}, status=500)
        self.assertIsNone(g5["registered"]); self.assertFalse(g5["pay_ok"])

    def test_read_receipt_state_gate_fields(self):
        # WS32 test 4: read_receipt_state surfaces do_not_pay, do_not_pay_reason and pay_gate; the swap-intents fallback reads do_not_pay None
        taker = poascan.read_receipt_state(Fake({"/api/hosted/swap-receipt": {"do_not_pay": True, "receipt_ready": True}}), OFFER, "r1")
        self.assertTrue(taker["do_not_pay"])
        self.assertTrue(taker["pay_gate"]["do_not_pay"])
        self.assertEqual(taker["do_not_pay_reason"], taker["pay_gate"]["reason"])
        clean = poascan.read_receipt_state(Fake({"/api/hosted/swap-receipt": {"receipt_ready": True}}), OFFER, "r1")
        self.assertFalse(clean["do_not_pay"])
        self.assertIsNotNone(clean["pay_gate"])
        maker = poascan.read_receipt_state(Fake({f"/api/swap-intents/{OFFER}": {"intents": []}}), OFFER, "r1", role="maker")
        self.assertIsNone(maker["do_not_pay"])
        self.assertIsNotNone(maker["pay_gate"])

    def test_submission_landed_edge_queue(self):
        def miss():
            return Fake({f"/api/explorer/tx/{TX}": Err(404)})
        p = submission_landed(miss(), kind="answer", txid=TX, queued=True)
        self.assertEqual(p["verdict"], "pending"); self.assertFalse(p["resend"])
        self.assertTrue(p["evidence"]["queued"]); self.assertTrue(p["evidence"]["edge_queue"])
        q = submission_landed(miss(), kind="answer", txid=TX, submit_result={"status": "queued", "submitted_at": 1000}, now=lambda: 1000 + 200)
        self.assertEqual(q["verdict"], "unknown"); self.assertFalse(q["resend"]); self.assertFalse(q["evidence"]["edge_queue"])
        n = submission_landed(miss(), kind="answer", txid=TX)
        self.assertEqual(n["verdict"], "not_landed"); self.assertTrue(n["resend"])
        f = submission_landed(Fake({f"/api/explorer/tx/{TX}": {"id": TX, "final": 1}}), kind="answer", txid=TX, queued=True)
        self.assertEqual(f["verdict"], "landed")
        via = submission_landed(miss(), kind="answer", txid=TX, submit_result={"reply": {"queued": True}})
        self.assertEqual(via["verdict"], "pending")
        # item 4: no submitted_at, a continued 404 after this call's own bounded checks turns pending into unknown, resend still False
        six = submission_landed(miss(), kind="answer", txid=TX, queued=True, checks=6, sleep=lambda s: None)
        self.assertEqual(six["verdict"], "unknown"); self.assertFalse(six["resend"])
        self.assertEqual(six["checks"], 6); self.assertFalse(six["evidence"]["edge_queue"])

    def test_submission_landed_already_graded_drop(self):
        m = Fake({f"/api/explorer/tx/{TX}": Err(404), f"/api/assignments/{ADDR}": {"total": 5, "already_graded": 1}})
        r = submission_landed(m, kind="grade", addr=ADDR, txid=TX, before={"total": 5, "already_graded": 3})
        self.assertEqual(r["verdict"], "unknown"); self.assertFalse(r["resend"])
        up = Fake({f"/api/assignments/{ADDR}": {"total": 5, "already_graded": 4}})
        l = submission_landed(up, kind="grade", addr=ADDR, before={"total": 5, "already_graded": 3})
        self.assertEqual(l["verdict"], "landed")

    def test_sign_offer_receipt_cutoff(self):
        offer_row = {"offer_id": OFFER, "maker": MAKER, "amount": "1.0", "want": {"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "SoWantToAddr"}, "expires_ts": 2000}
        single = {"read": True, "intents": [{"ref": "r1", "taker": TAKER, "created": 1, "receipt_ready": False, "broadcast": False}]}
        calls = {"n": 0}

        def sign(_):
            calls["n"] += 1
            return "1" * 32
        signer = {"sign": sign}
        blocked = sign_offer_receipt(None, offer_row, offer_id=OFFER, ref="r1", receipt_signer=signer, intents_read=single, now_ts=1500)
        self.assertEqual(blocked["status"], "blocked")
        self.assertTrue(any("receipt_cutoff" in x for x in blocked["reasons"]))
        self.assertEqual(calls["n"], 0)
        ok = sign_offer_receipt(None, offer_row, offer_id=OFFER, ref="r1", receipt_signer=signer, intents_read=single, now_ts=100)
        self.assertEqual(ok["status"], "signed")
        self.assertEqual(calls["n"], 1)

    def test_broadcast_gate_fails_closed(self):
        mp = Fake({f"/api/swap-intents/{OFFER}": {"intents": []}, f"/api/swaps/{OFFER}": {"offer_id": OFFER, "state": "open"}})
        offer_row = {"offer_id": OFFER, "want": {"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "SoWantToAddr"}, "expires_ts": 2000}
        dnp = self_custody_broadcast_gate(mp, OFFER, "r1", receipt_reply={"do_not_pay": True}, offer_row=offer_row, now_ts=100)
        self.assertFalse(dnp["go"])
        self.assertTrue(dnp["pay_gate"]["do_not_pay"])
        self.assertTrue(any("pay_gate" in x for x in dnp["reasons"]))
        cut = self_custody_broadcast_gate(mp, OFFER, "r1", offer_row=offer_row, now_ts=1500)
        self.assertFalse(cut["go"])
        self.assertTrue(any("pay_gate offer_expired" in x for x in cut["reasons"]))

    def test_post_signed_receipt_refused_vs_timeout(self):
        def refuse(_req):
            raise Err(409, {"reason": "offer_expired"})
        r = post_signed_receipt(None, {"offer": OFFER, "ref": "r1", "recv_sig": "sig"}, approve=lambda p: True, dry_run=False, send=refuse)
        self.assertEqual(r["status"], "refused"); self.assertFalse(r["resend"]); self.assertEqual(r["refusal"]["reason"], "offer_expired")

        def timeout(_req):
            raise Exception("socket timed out")
        t = post_signed_receipt(None, {"offer": OFFER, "ref": "r1", "recv_sig": "sig"}, approve=lambda p: True, dry_run=False, send=timeout)
        self.assertNotEqual(t["status"], "refused"); self.assertFalse(t["resend"])


if __name__ == "__main__":
    unittest.main()
