"""0.7.6 loose ends: scope_pending_receipts and fill_beats_book wired into auto-sign, auto-pay and the daemon; maker ledger rows; release
detection from minepoa /api/swaps/<id> only (never close records); the pre-activation quorum rule. Offline."""
import os
import sys
import time
import unittest

import poascan
from poascan import autopay as P, autosign as A
from poascan.daemon import swap_daemon, memory_journal
from poascan.intents import release_of
from poascan.risk import risk_limits
from poascan.selfcustody import verify_offer_receipt
from poascan.timing import trade_timing, release_mode_of, SWAP_RELEASE_ON_QUORUM_AT as ACT

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_daemon import SwapMock, Signer, RV, ROFFER

TX = "e" * 64
NOW = 1796500000_000   # pinned clock, before the fixture offer expires_ts 1796600000 (Dec 6 2026 3:33 PM PT)
FAST = dict(sleep=lambda s: None, poll_s=0.01, max_polls=3, now=lambda: NOW)


def until(fn, s=3.0):
    end = time.time() + s
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


def maker_mock(st):
    def post():
        st["ready"] = True
        return {"ok": True, "offer": ROFFER, "ref": RV["ref"], "receipt_ready": True}
    return SwapMock(lambda: [{"ref": RV["ref"], "taker": RV["taker"], "receipt_ready": st["ready"], "broadcast": False, "created": 1796404907}],
                    {"offer_id": ROFFER, "state": "open", **RV["offer"]}, post)


TAKER_INTENTS = [{"ref": RV["ref"], "taker": RV["taker"], "receipt_ready": True, "broadcast": False, "created": 1796404907, "recv_sig": RV["recvSig"]}]
HELD = {"offer_id": ROFFER, "state": "held", **RV["offer"]}


class FillPayer:
    def __init__(self, fill=True):
        self.fill, self.calls = fill, []

    def pay(self, p):
        self.calls.append(p)
        return {"txid": "SIG1", "fill_response": {"http_status": 200}} if self.fill else {"ok": True, "txid": "SIG2"}


class Exports(unittest.TestCase):
    def test_names(self):
        for n in ("scope_pending_receipts", "fill_beats_book", "release_of", "RELEASE_SOURCE", "OFFER_OPEN_STATES", "W18_OBSERVED_LAG_S",
                  "multi_intent_view", "other_taker_intent_check", "SCOPED_RECEIPT_ROUTE", "ORPHAN_REFUND_PATH"):
            self.assertIn(n, poascan.__all__)
            self.assertTrue(hasattr(poascan, n))

    def test_verify_offer_receipt_doc_says_evm_is_verified(self):
        doc = verify_offer_receipt.__doc__
        self.assertIn("EIP-191", doc)
        self.assertNotIn("not verified here", doc)


class Release(unittest.TestCase):
    def test_release_of(self):
        r = release_of({"offer_id": ROFFER, "state": "filled", "fill_txids": [TX]}, offer=ROFFER)
        self.assertIs(r["released"], True)
        self.assertTrue(r["confirmed"])
        held = release_of({"offer_id": ROFFER, "state": "held", "payment_attestations": 5}, offer=ROFFER)
        self.assertIs(held["released"], False)
        self.assertEqual(held["attestations"], 5)
        close = release_of({"epoch": 812, "rewards": [], "escrow_refunds": [{"offer": ROFFER}]}, offer=ROFFER)
        self.assertIsNone(close["released"])
        self.assertEqual(close["source"], "close_record")
        self.assertEqual(poascan.RELEASE_SOURCE["path"], "/api/swaps/<id>")

    def test_pre_activation_quorum(self):
        after = ACT + 600
        pre = trade_timing({"fill": ACT - 3000, "att5": ACT - 60}, now=after)
        self.assertEqual(pre["release_mode"], "next_walk")
        self.assertIs(pre["release_rule"]["pre_activation_quorum"], True)
        post = trade_timing({"fill": ACT - 3000, "att5": ACT + 30}, now=after)
        self.assertEqual(post["release_mode"], "fifth_attestation")
        self.assertIs(post["release_rule"]["pre_activation_quorum"], False)
        mixed = trade_timing({"fill": ACT - 2000, "att1": ACT - 1500, "att5": ACT + 5}, now=after, attestations={"n": 5})
        self.assertEqual(mixed["release_mode"], "fifth_attestation")
        self.assertIs(trade_timing({"fill": ACT - 3000}, now=ACT - 10, attestations={"n": 5})["release_rule"]["pre_activation_quorum"], True)
        self.assertIsNone(trade_timing({"fill": ACT - 3000}, now=after, attestations={"n": 5})["release_rule"]["pre_activation_quorum"])
        self.assertIs(trade_timing({"fill": ACT + 10}, now=after, attestations={"n": 5})["release_rule"]["pre_activation_quorum"], False)
        self.assertEqual(release_mode_of("auto", after, ACT, quorum_at=ACT - 1), "next_walk")
        self.assertEqual(release_mode_of("auto", after, ACT), "fifth_attestation")
        self.assertEqual(release_mode_of("fifth_attestation", after, ACT, quorum_at=ACT - 1), "fifth_attestation")


class Wiring(unittest.TestCase):
    def test_auto_sign_scoped_pending_receipts(self):
        A.reset_auto_sign_dedupe()
        sg = Signer()
        h = A.auto_sign_receipts(maker_mock({"ready": False}), offer=ROFFER, terms=RV["offer"], signer=sg, background=False,
                                 pending_receipts={"receipts": [{"offer": ROFFER, "ref": RV["ref"], "signed": True}]}, **FAST)
        self.assertEqual(len(sg.calls), 0)
        self.assertEqual(h.done["reason"], "already_ready")
        self.assertEqual(h.status()["scope"], {"to_sign": 0, "already_signed": 1, "other_offers": 0})
        A.reset_auto_sign_dedupe()
        h2 = A.auto_sign_receipts(maker_mock({"ready": False}), offer=ROFFER, terms=RV["offer"], signer=sg, background=False,
                                  pending_receipts=lambda offer=None: {"receipts": [{"offer": "f" * 64, "ref": RV["ref"], "signed": True}]}, **FAST)
        self.assertEqual(len(sg.calls), 1)
        self.assertEqual(h2.status()["scope"]["other_offers"], 1)

    def test_auto_pay_fill_beats_book(self):
        book = {"pairs": [{"asks": [{"id": ROFFER, "state": "open"}]}]}
        P.reset_auto_pay_dedupe()
        h = P.auto_pay_receipts(SwapMock(TAKER_INTENTS, HELD), offer=ROFFER, terms=RV["offer"], ref=RV["ref"], taker=RV["taker"], receipt=RV["recvSig"],
                                payer=FillPayer(), risk=risk_limits(env={}), background=False, book=book, **FAST)
        self.assertEqual(h.done["reason"], "paid")
        self.assertTrue(h.done["fill"]["filled"])
        self.assertTrue(h.done["fill"]["book_stale"])
        P.reset_auto_pay_dedupe()
        h2 = P.auto_pay_receipts(SwapMock(TAKER_INTENTS, HELD), offer=ROFFER, terms=RV["offer"], ref=RV["ref"], taker=RV["taker"], receipt=RV["recvSig"],
                                 payer=FillPayer(fill=False), risk=risk_limits(env={}), background=False, book=book, **FAST)
        self.assertEqual(h2.done["reason"], "paid")
        self.assertIsNone(h2.done["fill"])

    def test_daemon_maker_rows_and_fill_response(self):
        A.reset_auto_sign_dedupe()
        j = memory_journal()
        d = swap_daemon(maker_mock({"ready": False}), journal=j, feed=False, fill_check=False, signer=Signer(), auto_sign_options=FAST)
        h = d.watch_maker(ROFFER, terms=RV["offer"])
        h.wait(5)
        self.assertTrue(until(lambda: (d.pnl() or {}).get("maker_swaps") == 1))
        rows = [r for r in j.entries() if r.get("kind") == "pnl"]
        self.assertEqual([r["side"] for r in rows], ["maker"])
        d.stop()
        P.reset_auto_pay_dedupe()
        j2 = memory_journal()
        d2 = swap_daemon(SwapMock(TAKER_INTENTS, HELD), journal=j2, feed=False, fill_check=False, payer=FillPayer(), risk=risk_limits(env={}), auto_pay_options=FAST)
        h2 = d2.watch_taker(ROFFER, RV["ref"], terms=RV["offer"], taker=RV["taker"], receipt=RV["recvSig"])
        h2.wait(5)
        self.assertTrue(until(lambda: any(r.get("kind") == "fill" and r.get("state") == "fill_response" for r in j2.entries())))
        self.assertEqual(d2.pnl()["taker_swaps"], 1)
        d2.stop()

    def test_daemon_default_fill_watch_reads_swaps_row_only(self):
        rows = [{"offer_id": ROFFER, "state": "held", "payment_attestations": 5}, {"epoch": 900, "escrow_refunds": []},
                {"offer_id": ROFFER, "state": "filled", "fill_txids": [TX]}]
        n = {"i": 0}

        def offer():
            r = rows[min(n["i"], 2)]
            n["i"] += 1
            return r
        mp = SwapMock([], offer)
        j = memory_journal()
        d = swap_daemon(mp, journal=j, feed=False, auto_sign=False, auto_pay=False, fill_poll_s=0.01)
        d.watch_maker(ROFFER)
        self.assertTrue(until(lambda: any(r.get("kind") == "fill" for r in j.entries())))
        fills = [r for r in j.entries() if r.get("kind") == "fill"]
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["state"], "released")
        self.assertGreaterEqual(n["i"], 3, "the held row and the close record did not count as a release")
        d.stop()
        mp2 = SwapMock([], rows[0])
        d2 = swap_daemon(mp2, journal=memory_journal(), feed=False, auto_sign=False, fill_check=False)
        d2.watch_maker(ROFFER)
        time.sleep(0.05)
        self.assertEqual([p for _, p, *rest in mp2.seen if p.startswith("/api/swaps/")], [])
        d2.stop()
        j3 = memory_journal()
        d3 = swap_daemon(SwapMock([], {"state": "open"}), journal=j3, feed=False, auto_sign=False, fill_check=False)
        d3.watch_maker(ROFFER)
        d3.notify({"type": "fill_response", "offer": ROFFER, "fill_response": {"http_status": 200}, "book": [{"id": ROFFER, "state": "open"}]})
        self.assertTrue(any(r.get("kind") == "fill" and r.get("state") == "fill_response" for r in j3.entries()))
        d3.stop()


if __name__ == "__main__":
    unittest.main()
