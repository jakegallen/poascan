"""0.7.4 swap daemon, feed client, P&L ledger, auto-quote, taker scanner, ETH leg. Offline."""
import json
import os
import tempfile
import time
import unittest

from poascan import evm as E
from poascan.selfcustody import verify_offer_receipt
from poascan.ledger import pnl_row, pnl_summary, pnl_ledger, pnl_from_swaps
from poascan.quote import quote_plan, auto_quote, scan_book, taker_scanner
from poascan.feed import event_feed, parse_swap_events_sse
from poascan.daemon import swap_daemon, memory_journal, file_journal, replay_journal
from poascan.risk import risk_limits

HERE = os.path.dirname(__file__)
V = json.load(open(os.path.join(HERE, "fixtures", "evm_receipt_vectors.json")))
E2 = json.load(open(os.path.join(HERE, "fixtures", "evm_offer_receipt.json")))
O1 = "a" * 64


class EthLeg(unittest.TestCase):
    def test_vectors(self):
        for k in V["keccak"]:
            self.assertEqual(E.keccak256_hex(bytes.fromhex(k["msg_hex"])), k["digest"])
        for e in V["eip191"]:
            self.assertTrue(E.verify_eip191(e["message"], e["signature_hex"], e["address"]))
            self.assertFalse(E.verify_eip191(e["message"] + "x", e["signature_hex"], e["address"]))

    def test_receipt_verify_evm(self):
        q = dict(offer=E2["offer"], offer_id=E2["offerId"], ref=E2["ref"], taker=E2["taker"], recv_sig=E2["signature_hex"])
        r = verify_offer_receipt(**q)
        self.assertEqual(r["message"], E2["message"])
        self.assertIs(r["verified"], True)
        self.assertIs(verify_offer_receipt(**dict(q, ref="other"))["verified"], False)
        tron = dict(E2["offer"], want=dict(E2["offer"]["want"], chain="tron"))
        self.assertIsNone(verify_offer_receipt(**dict(q, offer=tron))["verified"])

    def test_payment_landed(self):
        to, h = "0x" + "a" * 40, "0x" + "b" * 64
        rpc = lambda tx, rc: (lambda m, p: tx if m == "eth_getTransactionByHash" else rc)
        self.assertTrue(E.evm_payment_landed(rpc({"to": to, "value": "0x2386f26fc10000"}, {"status": "0x1", "blockNumber": "0x10"}), h, to, E.eth_to_wei("0.01"))["landed"])
        self.assertEqual(E.evm_payment_landed(rpc({"to": to, "value": "0x1"}, {"status": "0x1"}), h, to, 10)["reason"], "amount_short")
        self.assertEqual(E.evm_payment_landed(rpc({"to": "0x" + "c" * 40, "value": "0x10"}, {"status": "0x1"}), h, to)["reason"], "wrong_pay_to")
        self.assertEqual(E.evm_payment_landed(rpc({"to": to, "value": "0x10"}, None), h, to)["reason"], "tx_pending")


class Ledger(unittest.TestCase):
    def test_rows_and_profit(self):
        m = pnl_row({"offer": O1, "side": "maker", "poa": 1000, "asset": "sol", "amount": 0.00003})
        t = pnl_row({"offer": O1, "side": "taker", "poa": 1000, "asset": "SOL", "amount": 0.00003})
        self.assertEqual((m["poa_delta"], m["asset_delta"], m["fee_poa"]), (-1000, 0.00003, 0))
        self.assertEqual((t["poa_delta"], t["fee_poa"]), (990, 10))
        j = memory_journal()
        L = pnl_ledger(j)
        L.record({"offer": O1, "side": "taker", "poa": 1000, "asset": "SOL", "amount": 0.00003})
        self.assertFalse(L.record({"offer": O1, "side": "taker", "poa": 1000, "asset": "SOL", "amount": 0.00003})["recorded"])
        s = pnl_ledger(j).summary({"POA": 0.0000015, "SOL": 150})
        self.assertEqual(s["swaps"], 1)
        self.assertAlmostEqual(s["profit_usd"], 990 * 0.0000015 - 0.00003 * 150, places=9)
        self.assertIsNone(pnl_summary([t])["profit_usd"])
        f = pnl_from_swaps([{"offer_id": O1, "status": "filled", "maker": "m", "taker": "t", "poa": 1000, "want_asset": "SOL", "want_amount": 0.00003},
                            {"offer_id": "b" * 64, "status": "open", "maker": "t"}], "t")
        self.assertEqual(f["swaps"], 1)


class QuoteScanner(unittest.TestCase):
    def test_quote(self):
        self.assertFalse(quote_plan(None, 1000)["configured"])
        p = quote_plan(1e-8, 1000, 100)
        self.assertAlmostEqual(p["offers"][0]["want_amount"], 1.01e-5, places=15)
        posts = []
        q0 = auto_quote(post=lambda s: posts.append(s) or O1, budget=1000, risk=risk_limits(env={}), background=False)
        self.assertEqual(q0.reason, "not_configured")
        q1 = auto_quote(post=lambda s: posts.append(s) or O1, reference=1e-8, budget=1000, auto_quote=False, risk=risk_limits(env={}), background=False)
        self.assertEqual(q1.reason, "opted_out")
        self.assertEqual(posts, [])
        q = auto_quote(post=lambda s: posts.append(s) or O1, list_open=lambda: [{"id": O1}] if posts else [], reference=1e-8, budget=1000, risk=risk_limits(env={}))
        time.sleep(0.3)
        q.stop()
        self.assertEqual(len(posts), 1)

    def test_quote_kill(self):
        g = risk_limits(env={})
        g.kill("t")
        posts = []
        q = auto_quote(post=lambda s: posts.append(s) or O1, reference=1e-8, budget=1000, risk=g)
        time.sleep(0.3)
        q.stop()
        self.assertEqual(posts, [])
        self.assertIn("kill_switch", [e.get("reason") for e in q.events])

    def test_scanner(self):
        book = {"pairs": [{"asks": [{"id": "x1", "poa": 1000, "want_amount": 0.00003}, {"id": "x2", "poa": 1000, "want_amount": 0.00001}, {"id": "x3", "poa": 1000, "want_amount": 0.00002}]}]}
        self.assertEqual([p["id"] for p in scan_book(book, {"asset": "SOL", "max_price": 2.5e-8}, 0.00004)["picks"]], ["x2", "x3"])
        self.assertFalse(scan_book(book)["configured"])
        taken = []
        sc = taker_scanner(book=lambda: book, take=lambda a: taken.append(a["id"]), band={"asset": "SOL", "max_price": 2.5e-8}, budget=0.00004, risk=risk_limits(env={}))
        time.sleep(0.3)
        sc.stop()
        self.assertEqual(taken, ["x2", "x3"], sc.events)
        self.assertEqual(taker_scanner(book=lambda: book, take=lambda a: None, budget=1, background=False).reason, "not_configured")


class Feed(unittest.TestCase):
    def test_feed(self):
        urls = []

        def fetch(u, t):
            urls.append(u)
            return {"events": [{"id": f"1|fill|{O1}", "type": "fill", "offer": O1}], "next": f"1|fill|{O1}"}
        got = []
        f = event_feed(fetch=fetch, offers=[O1], on_event=got.append)
        t0 = time.time()
        while len(urls) < 2 and time.time() - t0 < 5:
            time.sleep(0.1)
        f.stop()
        self.assertTrue(got)
        self.assertIn("/api/v1/swaps/events?offer=" + O1, urls[0])
        self.assertTrue(any("since=" in u for u in urls[1:]), urls)
        self.assertEqual(event_feed(fetch=fetch, feed=False).reason, "opted_out")
        self.assertEqual(parse_swap_events_sse('id: 1|fill|x\nevent: fill\ndata: {"a":1}\n\n')[0]["data"]["a"], 1)


class Daemon(unittest.TestCase):
    def test_resume_from_journal(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "journal.jsonl")
        mp = type("M", (), {"read": lambda self, p, **k: []})()
        x = swap_daemon(mp, journal=file_journal(path), feed=False)
        self.assertTrue(x.status()["active"])
        x.watch_taker(O1, "r1")
        x.watch_maker("b" * 64)
        x.stop()
        rep = replay_journal(file_journal(path).entries())
        self.assertEqual(len(rep["maker"]), 1)
        self.assertEqual(len(rep["taker"]), 1)
        y = swap_daemon(mp, journal=file_journal(path), feed=False)
        st = y.status()
        self.assertEqual(st["maker_watchers"], ["b" * 64])
        self.assertEqual(st["taker_watchers"], [O1 + ":r1"])
        y.stop()
        z = swap_daemon(mp, journal=file_journal(path), feed=False, daemon=False)
        self.assertFalse(z.status()["active"])
        self.assertIsNone(z.watch_maker(O1))


if __name__ == "__main__":
    unittest.main()
