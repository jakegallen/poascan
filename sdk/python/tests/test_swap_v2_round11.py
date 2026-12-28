"""WS30 (SDK Swap v2 Round 11, spec jakegallen/poascan#323): the 20 tests for the status gate, /start/agent.json discovery, the v2
take routes, the 1% POASwap SOL fee flow and the recovery readers, the Python mirror of swapv2round11.test.js. Pure and read-only: no
network (fakes injected), no keys, no money. Test 15 (check_v2_payment_shape bundled fee) lives in test_swappay_v2.py; test 20 is the
suites and tools/sdk_parity_test.py."""
import unittest

from poascan import (
    v2_status_gate, read_v2_status_gate, parse_start_agent, read_start_agent, lot_min_poa_of,
    build_v2_wallet_check, read_v2_wallet_check, build_v2_payment, read_v2_payment, build_v2_take, read_v2_take,
    build_v2_self_custody_take, read_v2_self_custody_take, build_v2_fee, read_v2_fee, verify_v2_fee_memo,
    build_v2_fee_check, read_v2_fee_check, v2_fee_unlock, v2_swap_row_fields, payment_landed_mark,
    resolve_swap_tx, v2_hung_take_recovery, hosted_v2_decision, quote_to_take, preflight, settlement,
)

OFFER = "a" * 64


class _FakeSwap:
    def __init__(self, status, health=None, book=None, row=None):
        self._status, self._health, self._book, self._row = status, health, book, row
        self.health_reads = 0

    def swaps_status(self, **k):
        return self._status

    def health(self, **k):
        self.health_reads += 1
        return self._health

    def book(self, **k):
        return self._book

    def quote(self, **k):
        return {"kind": "route"}

    def status_by_offer_id(self, *a, **k):
        return None

    def compose(self, **k):
        return {"ready": True, "summary": {}}


class _FakeScan:
    def __init__(self, row):
        self._row = row

    def request(self, *a, **k):
        return self._row


class _FakeMinepoa:
    def __init__(self, tx=None, raise_on_read=False):
        self._tx, self._raise = tx, raise_on_read

    def read(self, path, **k):
        if self._raise:
            raise RuntimeError("no")
        return self._tx


class WS30(unittest.TestCase):
    # 1
    def test_live_shaped_health_fallback(self):
        g = v2_status_gate({"status": "paused", "code": "v1_off", "available": False, "swaps_live": True, "take_paused": {"paused": False}, "stale": True}, {"swaps": {"live": True}})
        self.assertEqual((g["list_ok"], g["take_ok"], g["basis"]), (True, True, "health_fallback"))

    # 2
    def test_real_booleans(self):
        ok = v2_status_gate({"v2_write_ok": True, "v2_take_ok": True})
        self.assertEqual((ok["list_ok"], ok["take_ok"], ok["basis"]), (True, True, "fields"))
        no = v2_status_gate({"v2_write_ok": True, "v2_take_ok": False})
        self.assertEqual((no["list_ok"], no["take_ok"]), (True, False))

    # 3
    def test_string_true_ignored(self):
        g = v2_status_gate({"v2_write_ok": "true", "v2_take_ok": "true"}, {"available": True})
        self.assertEqual(g["basis"], "health_fallback")
        self.assertTrue(g["take_ok"])

    # 4
    def test_take_paused(self):
        g = v2_status_gate({"code": "v1_off", "available": False, "take_paused": {"paused": True}}, {"swaps": {"live": True}})
        self.assertTrue(g["list_ok"])
        self.assertFalse(g["take_ok"])

    # 5
    def test_both_unreadable(self):
        g = v2_status_gate(None, None)
        self.assertEqual((g["list_ok"], g["take_ok"], g["basis"]), (False, False, "closed"))
        self.assertTrue(g["reasons"])

    # 6
    def test_quote_and_preflight_v2_not_unavailable(self):
        swap = _FakeSwap({"status": "paused", "code": "v1_off", "available": False, "swaps_live": True, "take_paused": {"paused": False}},
                         health={"swaps": {"live": True}}, book={"book_confirmed": True, "pairs": []})
        q = quote_to_take(swap, OFFER, v2=True)
        self.assertFalse(any(r["code"] == "swaps_unavailable" for r in q["reasons"]), q["reasons"])
        pf = preflight(swap, offer_id=OFFER, v2=True)
        avail = next(c for c in pf["checks"] if c["name"] == "swaps_available")
        self.assertTrue(avail["ok"], avail.get("detail"))

    # 7
    def test_agent_json(self):
        live = {"version": 1, "base_url": "https://poaswap.io",
                "status_gate": {"endpoint": "/api/v1/swaps/status", "fields": ["v2_write_ok", "v2_take_ok"], "fallback_endpoint": "/api/health", "fallback_fields": ["swaps.live", "available"]},
                "endpoints": {"book": "/api/v1/book", "quote": "/api/v1/quote", "hosted_take": "/api/v1/v2/take", "self_custody_take": "/api/v1/v2/self-custody",
                              "fee": "/api/wallet/v2/fee", "fee_check": "/api/wallet/v2/fee-check", "link_auto": "https://minepoa.com/api/link-auto", "evil": "https://evil.example/drain"},
                "lot_min_poa": 1, "fee": {"rate_bps": 100, "currency": "SOL", "separate_tx": True, "memo_prefix": "poaswap-fee:v2:"}}
        a = parse_start_agent(live)
        self.assertTrue(a["supported"])
        self.assertEqual(a["endpoints"]["fee"], "/api/wallet/v2/fee")
        self.assertEqual(a["endpoints"]["link_auto"], "https://minepoa.com/api/link-auto")
        self.assertEqual(lot_min_poa_of(a), 1)
        self.assertTrue(a["fee"]["separate_tx"])
        self.assertNotIn("evil.example", str(a["endpoints"]))
        self.assertFalse(parse_start_agent({"version": 2})["supported"])

        class R:
            status = 404

            def json(self):
                return {}
        self.assertFalse(read_start_agent(lambda u: R())["supported"])

    # 7b: the live OBJECT endpoint form {method, path} (and link_auto alt)
    def test_agent_json_object_endpoints(self):
        live_obj = {"version": 1, "base_url": "https://poaswap.io",
                    "endpoints": {"book": {"method": "GET", "path": "/api/v1/book"},
                                  "hosted_take": {"method": "POST", "path": "/api/v2/take"},
                                  "self_custody_take": {"method": "POST", "path": "/api/v2/self-custody"},
                                  "fee": {"method": "POST", "path": "/api/wallet/v2/fee"},
                                  "fee_check": {"method": "POST", "path": "/api/wallet/v2/fee-check"},
                                  "link_auto": {"method": "POST", "path": "https://minepoa.com/api/link-auto", "alt": "https://minepoa.org/api/link-auto"},
                                  "quote": {"method": "GET", "path": "https://evil.example/api/v1/quote"}},
                    "lot_min_poa": 1, "fee": {"rate_bps": 100, "currency": "SOL", "separate_tx": True, "memo_prefix": "poaswap-fee:v2:"}}
        a = parse_start_agent(live_obj)
        self.assertTrue(a["supported"])
        self.assertEqual(a["endpoints"]["hosted_take"], "/api/v2/take")
        self.assertEqual(a["endpoint_methods"]["hosted_take"], "POST")
        self.assertEqual(a["endpoints"]["link_auto"], "https://minepoa.com/api/link-auto")
        self.assertEqual(a["endpoints"]["link_auto_alt"], "https://minepoa.org/api/link-auto")
        self.assertEqual(a["endpoints"]["quote"], "/api/v1/quote")
        self.assertNotIn("evil.example", str(a["endpoints"]))

    # 7c: protocol-relative and backslash-escaped paths are rejected
    def test_agent_json_protocol_relative_rejected(self):
        a = parse_start_agent({"version": 1, "lot_min_poa": 1, "fee": {"rate_bps": 100, "currency": "SOL", "separate_tx": True, "memo_prefix": "poaswap-fee:v2:"},
                               "endpoints": {"book": "//evil.example/book", "quote": "/\\evil.example/q"}})
        self.assertEqual(a["endpoints"]["book"], "/api/v1/book")
        self.assertEqual(a["endpoints"]["quote"], "/api/v1/quote")
        self.assertNotIn("evil.example", str(a["endpoints"]))

    # 8
    def test_fee_wallet_live(self):
        self.assertTrue(build_v2_fee(offer=OFFER, payer="p")["path"].endswith("?wallet=live"))
        self.assertNotIn("wallet=live", build_v2_fee(offer=OFFER, payer="p", wallet_live=False)["path"])
        gated = read_v2_fee({"code": "not_found"}, status=404)
        self.assertTrue(gated["gated"])
        self.assertNotEqual(gated["fee_due"], False)

    # 9
    def test_fee_readers(self):
        sol = read_v2_fee({"chain": "solana", "offer": OFFER, "fee": "0.0001", "lamports": 10000, "tx": "b64", "send": "solana:signAndSendTransaction"})
        self.assertEqual((sol["fee_due"], sol["chain"], sol["lamports"], sol["send"]), (True, "solana", 10000, "solana:signAndSendTransaction"))
        evm = read_v2_fee({"chain": "base", "offer": OFFER, "fee": "0.0001", "tx": {"to": "0xVault"}, "send": "eth_sendTransaction"})
        self.assertEqual(evm["vault"], "0xVault")
        paid = read_v2_fee({"code": "fee_paid"}, status=409)
        self.assertEqual((paid["fee_due"], paid["paid"], paid["recovered"]), (False, True, True))
        self.assertTrue(read_v2_fee({"code": "not_taken"}, status=409)["not_taken"])
        self.assertTrue(read_v2_fee({"code": "bad_chain"}, status=409)["bad_chain"])
        w = read_v2_fee({"warming": True, "code": "busy", "retry_after_seconds": 7}, status=503)
        self.assertEqual((w["warming"], w["retry_after_seconds"]), (True, 7))

    # 10
    def test_fee_check(self):
        self.assertTrue(read_v2_fee_check({"state": "paid", "offer": OFFER})["paid"])
        self.assertTrue(read_v2_fee_check({"state": "pending"})["pending"])
        self.assertTrue(read_v2_fee_check({"state": "short"})["unpaid"])
        self.assertTrue(read_v2_fee_check({"state": "missing"})["unpaid"])
        reused = read_v2_fee_check({"code": "tx_reused"}, status=409)
        self.assertEqual((reused["reused"], reused["stop"]), (True, True))

    # 11
    def test_fee_unlock(self):
        want = {"to": "WANT_TO", "amount": "1000000"}
        self.assertFalse(v2_fee_unlock({"offer_state": "open"})["unlock"])
        self.assertFalse(v2_fee_unlock({"intent_state": "reserved"})["unlock"])
        self.assertTrue(v2_fee_unlock({"intent_state": "broadcast"})["unlock"])
        self.assertTrue(v2_fee_unlock({"offer_state": "filled"})["unlock"])
        self.assertTrue(v2_fee_unlock({"payment_landed": True})["unlock"])
        self.assertTrue(v2_fee_unlock({"payment_landed": 1})["unlock"])
        self.assertFalse(v2_fee_unlock({"payment_landed": "false"})["unlock"])
        self.assertFalse(v2_fee_unlock({"payment_landed": "0"})["unlock"])
        self.assertTrue(v2_fee_unlock({"take_ref": {"readable": True, "successful": True, "paid_to": "WANT_TO", "paid_amount": "1000000"}, "want": want})["unlock"])
        self.assertFalse(v2_fee_unlock({"take_ref": {"readable": True, "successful": True, "paid_to": "OTHER", "paid_amount": "1000000"}, "want": want})["unlock"])
        self.assertFalse(v2_fee_unlock({"take_ref": {"readable": True, "successful": True, "paid_to": "WANT_TO", "paid_amount": "999999"}, "want": want})["unlock"])
        self.assertFalse(v2_fee_unlock({"take_ref": {"readable": True, "successful": True, "is_fee_tx": True, "paid_to": "WANT_TO", "paid_amount": "1000000"}, "want": want})["unlock"])
        self.assertFalse(v2_fee_unlock({"take_ref": {"readable": False}, "want": want})["unlock"])
        for s in ("expired", "cancelled", "refunded", "void"):
            self.assertFalse(v2_fee_unlock({"offer_state": s, "payment_landed": True})["unlock"], s)

    # 12
    def test_payment_landed_mark(self):
        self.assertIs(payment_landed_mark("false"), False)
        self.assertIs(payment_landed_mark("no"), False)
        self.assertIs(payment_landed_mark("0"), False)
        self.assertIs(payment_landed_mark(True), True)
        self.assertIs(payment_landed_mark(1), True)
        self.assertIs(payment_landed_mark("1"), True)
        self.assertIs(payment_landed_mark("2026-12-24T12:00:00Z"), True)

    def test_settlement_strict_landed(self):
        swap = _FakeSwap(None)
        swap.scan_client = _FakeScan({"offer_id": OFFER, "payment_landed": "false", "payment_attestations": 0})
        swap.status_by_offer_id = lambda *a, **k: {"payment_landed": "false"}
        swap.minepoa = _FakeMinepoa(raise_on_read=True)
        s = settlement(swap, OFFER, epochs=[])
        self.assertNotEqual(s["payment_landed"], True)
        self.assertFalse(s["money_moved"])

    # 13
    def test_placeholder_cancel_resolves(self):
        mp = _FakeMinepoa(tx={"kind": "swap-cancel", "cancelled": True, "offer": OFFER, "final": True})
        cache = {}
        r = resolve_swap_tx(mp, OFFER, {"epoch": None}, cache=cache)
        self.assertTrue(r["resolved"])
        self.assertEqual(r["state"], "cancelled")
        self.assertNotEqual(r["state"], "expired")
        again = resolve_swap_tx(mp, OFFER, {"epoch": None}, cache=cache)
        self.assertTrue(again["cached"])

    # 14
    def test_hung_take_recovery(self):
        r = v2_hung_take_recovery(intent_list={"intents": [{"ref": "r1", "taker": "ME", "state": "broadcast"}]}, stored=None, taker="ME")
        self.assertEqual((r["adopt"], r["resign"], r["by_you"]), (True, False, True))
        free = v2_hung_take_recovery(intent_list={"intents": []}, stored=None, taker="ME")
        self.assertEqual((free["adopt"], free["resign"]), (False, True))
        other = v2_hung_take_recovery(intent_list={"intents": [{"ref": "r9", "taker": "SOMEONE", "state": "broadcast"}]}, taker="ME")
        self.assertEqual((other["adopt"], other["resign"]), (False, False))

    # 16
    def test_take_builder_and_reader(self):
        req = build_v2_take(offer=OFFER, signed_tx="signed-bytes", idempotency_key="take-" + OFFER[:16])
        self.assertEqual(req["path"], "/api/v1/v2/take")
        self.assertEqual(req["headers"]["Idempotency-Key"], "take-" + OFFER[:16])
        self.assertEqual(req["body"]["signed_tx"], "signed-bytes")
        with self.assertRaises(TypeError):
            build_v2_take(offer=OFFER, signed_tx="x", idempotency_key="bad key!")
        replay = read_v2_take({"ok": True, "ref": "r1", "state": "reserved", "idempotent_replay": True})
        self.assertTrue(replay["idempotent_replay"])
        self.assertTrue(read_v2_take({"ok": True, "ref": "r1", "state": "landed"})["paid"])

    # 17
    def test_self_custody_fallback(self):
        # WS39 Round 19: build_v2_self_custody_take validates the signed envelope, so this uses a fully signed fill.
        fill = {"type": "swap-fill", "offer": OFFER, "v": 2, "proof": {"chain": "solana", "ref": "5" * 64, "raw": "QQ=="},
                "from": "poa1" + "1" * 30, "nonce": 3, "parents": [], "ts": 1700000000, "cid": "poa-mainnet-1", "sig": "3" * 88}
        built = build_v2_self_custody_take(fill=fill, idempotency_key="sc-1")
        self.assertEqual(built["path"], "/api/v1/v2/self-custody")
        self.assertEqual(built["fallback"]["path"], "/api/swap-v2-intent")
        r = read_v2_self_custody_take({"code": "unknown API route"}, status=404, fallback=built["fallback"])
        self.assertFalse(r["supported"])
        self.assertTrue(r["use_fallback"])
        self.assertEqual(r["fallback"]["path"], "/api/swap-v2-intent")
        self.assertEqual(r["fallback"]["body"]["fill"], fill)

    # 18
    def test_row_fields(self):
        settling = v2_swap_row_fields({"state_label": "Settling", "taker_credit": {"pct": 99}})
        self.assertFalse(settling["fee_bp_basis_known"])
        self.assertIsNone(settling["fee_bp_basis"])
        self.assertEqual(settling["state_label"], "Settling")
        cancelled = v2_swap_row_fields({"offer_state": "cancelled", "fee_bp_basis": "offer"})
        expired = v2_swap_row_fields({"offer_state": "expired_locked"})
        self.assertEqual((cancelled["cancelled"], cancelled["expired"]), (True, False))
        self.assertEqual((expired["cancelled"], expired["expired"]), (False, True))
        self.assertEqual(cancelled["fee_bp_basis"], "offer")

    # 19
    def test_ws24_poll_path_none(self):
        d = hosted_v2_decision(offer={"v": 2, "release": "attested", "chain": "solana"}, account={"vault": True, "auth": "bearer"})
        self.assertTrue(d["ok"])
        self.assertIsNone(d["poll_path"])

    def test_read_gate_reads_health_only_when_needed(self):
        swap = _FakeSwap({"code": "v1_off", "available": False}, health={"swaps": {"live": True}})
        g = read_v2_status_gate(swap)
        self.assertEqual(g["basis"], "health_fallback")
        self.assertEqual(swap.health_reads, 1)
        swap2 = _FakeSwap({"v2_write_ok": True, "v2_take_ok": True})
        g2 = read_v2_status_gate(swap2)
        self.assertEqual(g2["basis"], "fields")
        self.assertEqual(swap2.health_reads, 0)

    def test_fee_memo(self):
        self.assertTrue(verify_v2_fee_memo("poaswap-fee:v2:" + OFFER, OFFER)["ok"])
        self.assertFalse(verify_v2_fee_memo("poaswap-fee:v2:" + ("b" * 64), OFFER)["ok"])
        self.assertFalse(verify_v2_fee_memo("wrong:prefix", OFFER)["ok"])

    def test_wallet_builders(self):
        self.assertTrue(build_v2_wallet_check(offer=OFFER, taker="t")["path"].endswith("?wallet=live"))
        self.assertTrue(build_v2_payment(offer=OFFER)["path"].endswith("?wallet=live"))
        self.assertTrue(build_v2_fee_check(offer=OFFER, payer="p", txid="tx")["path"].endswith("?wallet=live"))
        with self.assertRaises(TypeError):
            build_v2_fee(offer=OFFER, payer="p", seed="x")
        self.assertTrue(read_v2_wallet_check({"code": "not_found"}, status=404)["gated"])
        self.assertTrue(read_v2_payment({"sent": True, "chain": "solana", "offer": OFFER})["sent"])


if __name__ == "__main__":
    unittest.main()
