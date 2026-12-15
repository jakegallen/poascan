"""0.7.0 self-custody option. Offline: fixtures generated with the minepoa self-custody CLI, a mock minepoa, a test-only dummy signer."""
import json
import os
import unittest

from poascan import selfcustody as SC

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "fixtures", "selfcustody_vectors.json")) as fh:
    V = json.load(fh)
OFFER = V["receipt"]["offerId"]
TX_PAIRS = {V[k]["signingText"]: V[k]["body"]["sig"] for k in ("offer", "fill", "fillWithReceipt", "transfer")}


class DummySigner:
    """Test-only dummy signer: replays fixture signatures. Holds no key."""

    def __init__(self, address, pairs):
        self.address = address
        self.pairs = dict(pairs)
        self.calls = []

    def sign(self, payload):
        self.calls.append(payload)
        return self.pairs.get(payload["message"])


class HttpErr(Exception):
    def __init__(self, status, body=None, msg="error"):
        super().__init__(msg)
        self.status = status
        self.body = body


class MockMinepoa:
    base_url = "https://minepoa.com"

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def read(self, path, **kw):
        self.seen.append(("GET", path))
        r = self.routes.get(path)
        if isinstance(r, Exception):
            raise r
        if r is None:
            raise HttpErr(404, None, "HTTP 404")
        return r

    def request(self, method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
        self.seen.append((method, path, body))
        r = self.routes.get(f"{method} {path}")
        if isinstance(r, Exception):
            raise r
        return r if r is not None else {"ok": True}


class SelfCustodyTests(unittest.TestCase):
    def test_vectors(self):
        for k in ("offer", "fill", "fillWithReceipt", "transfer"):
            b = V[k]["body"]
            rest = {x: y for x, y in b.items() if x != "sig"}
            self.assertEqual(SC.poa_canonical(rest), V[k]["signingText"], k)
            self.assertEqual(SC.poa_txid(b), V[k]["txid"], k)
        r = V["receipt"]
        self.assertEqual(SC.receipt_message(r["offer"], offer_id=r["offerId"], taker=r["taker"], ref=r["ref"]), r["message"])
        self.assertEqual(SC.poa_canonical({"b": "\u00e9", "a": [1, "x\n"]}), '{"a":[1,"x\\n"],"b":"\u00e9"}')

    def test_build_and_sign(self):
        o = V["offer"]["body"]
        mp = MockMinepoa({f"/api/nonce/{V['maker']}": {"addr": V["maker"], "nonce": 0, "next_nonce": 1}, "/api/params": {"chain_id": "poa-mainnet-1"},
                         "/api/chains": {V["maker"]: {o["want"]["chain"]: {"addr": o["want"]["to"], "verified": True}}}})
        signer = DummySigner(V["maker"], TX_PAIRS)
        built = SC.build_unsigned_tx(mp, "swap-offer", signer=signer, amount=o["amount"], want=o["want"], expires_ts=o["expires_ts"], memo="", ts=o["ts"])
        self.assertTrue(built["ok"])
        unsigned = {x: y for x, y in o.items() if x != "sig"}
        self.assertEqual(built["unsigned"], unsigned)
        s = SC.sign_tx(built, signer)
        self.assertEqual(s["status"], "signed")
        self.assertEqual(s["txid"], V["offer"]["txid"])
        self.assertEqual(s["signed"], o)
        self.assertEqual(signer.calls[0]["kind"], "poa-tx")
        self.assertIsInstance(signer.calls[0]["bytes"], bytes)

    def test_hook_guards(self):
        signer = DummySigner(V["maker"], TX_PAIRS)
        with self.assertRaises(ValueError):
            SC.check_signer_hook({"address": V["maker"], "sign": signer.sign, "privkey": "x"})
        t = V["transfer"]["body"]
        built = SC.build_unsigned_tx(None, "transfer", from_=V["maker"], to=V["taker"], amount="1.000000", memo=t["memo"], nonce=2, cid="poa-mainnet-1", ts=t["ts"])
        self.assertEqual(built["signing_text"], V["transfer"]["signingText"])
        with self.assertRaises(ValueError):
            SC.sign_tx(built, DummySigner(V["taker"], TX_PAIRS))
        self.assertEqual(SC.sign_tx(built, DummySigner(V["maker"], {}))["status"], "declined")

    def test_submit(self):
        signed = V["transfer"]["body"]
        mp = MockMinepoa({"POST /api/submit": {"ok": True, "id": V["transfer"]["txid"], "queued": True}})
        self.assertEqual(SC.submit_signed_tx(mp, signed)["status"], "dry_run")
        self.assertEqual(mp.seen, [])
        with self.assertRaises(ValueError):
            SC.submit_signed_tx(mp, signed, dry_run=False)
        self.assertEqual(SC.submit_signed_tx(mp, signed, approve=lambda p: False, dry_run=False)["status"], "declined")
        ok = SC.submit_signed_tx(mp, signed, approve=lambda p: True, dry_run=False)
        self.assertEqual(ok["status"], "queued")
        self.assertEqual(mp.seen, [("POST", "/api/submit", {"kind": "tx", "body": signed})])
        slow = MockMinepoa({"POST /api/submit": TimeoutError("timed out")})
        unk = SC.submit_signed_tx(slow, signed, approve=lambda p: True, dry_run=False)
        self.assertEqual(unk["status"], "unknown, poll")
        self.assertFalse(unk["resend"])

    def test_sign_offer_receipt(self):
        r = V["receipt"]
        rs = DummySigner(None, {r["message"]: r["recvSig"]})
        single = {"read": True, "intents": [{"ref": r["ref"], "taker": r["taker"], "created": 100, "receipt_ready": False, "broadcast": False}]}
        out = SC.sign_offer_receipt(None, r["offer"], offer_id=r["offerId"], ref=r["ref"], receipt_signer=rs, intents_read=single)
        self.assertEqual(out["status"], "signed")
        self.assertEqual(out["receipt"]["recv_sig"], r["recvSig"])
        self.assertEqual(out["message"], r["message"])
        self.assertEqual(out["request"]["body"], {"offer": r["offerId"], "ref": r["ref"], "recv_sig": r["recvSig"]})
        later = "laterTakerRef22222222222222222222222222222222222222222"
        multi = {"read": True, "intents": [{"ref": r["ref"], "taker": r["taker"], "created": 100}, {"ref": later, "taker": V["maker"], "created": 200}]}
        rs2 = DummySigner(None, {r["message"]: r["recvSig"]})
        blocked = SC.sign_offer_receipt(None, r["offer"], offer_id=r["offerId"], ref=later, receipt_signer=rs2, intents_read=multi)
        self.assertEqual(blocked["status"], "blocked")
        self.assertIs(blocked["multi_intent"], True)
        self.assertEqual(rs2.calls, [])
        warming = SC.sign_offer_receipt(None, r["offer"], offer_id=r["offerId"], ref=r["ref"], receipt_signer=rs2, intents_read={"read": False, "warming": True, "intents": []})
        self.assertEqual(warming["status"], "blocked")
        unknown = SC.sign_offer_receipt(None, r["offer"], offer_id=r["offerId"], ref="nope", receipt_signer=rs2, intents_read=single)
        self.assertEqual(unknown["status"], "blocked")
        self.assertIn("intent_not_on_offer", " ".join(unknown["reasons"]))

    def test_post_receipt(self):
        receipt = {"offer": OFFER, "ref": V["receipt"]["ref"], "recv_sig": V["receipt"]["recvSig"]}
        self.assertEqual(SC.post_signed_receipt(MockMinepoa({}), receipt)["status"], "dry_run")
        slow = MockMinepoa({"POST /api/swap-receipt": TimeoutError("timed out")})
        out = SC.post_signed_receipt(slow, receipt, approve=lambda p: True, dry_run=False)
        self.assertEqual(out["status"], "unknown, poll")
        self.assertFalse(out["resend"])

    def test_broadcast_gate(self):
        r = V["receipt"]
        other = "otherTakerRef33333333333333333333333333333333333333333"
        blocked = MockMinepoa({f"/api/swap-intents/{OFFER}": {"intents": [
            {"ref": other, "taker": V["maker"], "created": 100, "receipt_ready": True, "broadcast": False},
            {"ref": r["ref"], "taker": r["taker"], "created": 200, "receipt_ready": True, "broadcast": False}]},
            f"/api/swaps/{OFFER}": {"offer_id": OFFER, "state": "open"}})
        b = SC.self_custody_broadcast_gate(blocked, OFFER, r["ref"], taker=r["taker"])
        self.assertFalse(b["go"])
        self.assertEqual(b["other_taker_intent"]["hint"], "other_taker_intent")
        ok = MockMinepoa({f"/api/swap-intents/{OFFER}": {"intents": [{"ref": r["ref"], "taker": r["taker"], "created": 100, "receipt_ready": True, "broadcast": False}]},
                          f"/api/swaps/{OFFER}": {"offer_id": OFFER, "state": "open"}})
        # #120: the taker must HOLD a receipt that verifies against the want.to key; without it, blocked.
        self.assertFalse(SC.self_custody_broadcast_gate(ok, OFFER, r["ref"], taker=r["taker"], offer_row=r["offer"])["go"])
        g = SC.self_custody_broadcast_gate(ok, OFFER, r["ref"], taker=r["taker"], offer_row=r["offer"], recv_sig=r["recvSig"])
        self.assertTrue(g["go"], g["reasons"])
        self.assertTrue(g["receipt_verified"])
        nr = MockMinepoa({f"/api/swap-intents/{OFFER}": {"intents": [{"ref": r["ref"], "taker": r["taker"], "created": 100, "receipt_ready": False}]}})
        self.assertFalse(SC.self_custody_broadcast_gate(nr, OFFER, r["ref"])["go"])
        self.assertEqual(SC.intent_request(OFFER, "AAAA")["body"], {"offer": OFFER, "signed_tx": "AAAA"})

    def test_f50_maker_preflight(self):
        want = V["offer"]["body"]["want"]
        ok = SC.self_custody_maker_preflight(MockMinepoa({"/api/chains": {V["maker"]: {"solana": {"addr": want["to"], "verified": True}}}}), maker=V["maker"], want=want)
        self.assertTrue(ok["ok"]); self.assertIsNone(ok["reason"])
        cases = [
            {"/api/chains": {V["maker"]: {}}},
            {"/api/chains": {V["maker"]: {"solana": {"addr": want["to"], "verified": False}}}},
            {"/api/chains": {V["maker"]: {"solana": {"addr": "11111111111111111111111111111111", "verified": True}}}},
            {"/api/chains": {}},
            {"/api/chains": RuntimeError("timed out")},
        ]
        for routes in cases:
            r = SC.self_custody_maker_preflight(MockMinepoa(routes), maker=V["maker"], want=want)
            self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "chains_map_unverified")
            self.assertIn("chains-update", r["next_step"]); self.assertIn("LINK", r["next_step"])

    def test_f50_build_runs_preflight(self):
        o = V["offer"]["body"]
        base = {f"/api/nonce/{V['maker']}": {"next_nonce": 1}, "/api/params": {"chain_id": "poa-mainnet-1"}}
        kw = dict(signer=DummySigner(V["maker"], TX_PAIRS), amount=o["amount"], want=o["want"], expires_ts=o["expires_ts"], memo="", ts=o["ts"])
        blocked = SC.build_unsigned_tx(MockMinepoa(base), "swap-offer", **kw)
        self.assertFalse(blocked["ok"]); self.assertEqual(blocked["reason"], "chains_map_unverified"); self.assertIsNone(blocked["unsigned"])
        mp = MockMinepoa({**base, "/api/chains": {V["maker"]: {"solana": {"addr": o["want"]["to"], "verified": True}}}})
        built = SC.build_unsigned_tx(mp, "swap-offer", **kw)
        self.assertTrue(built["ok"])
        self.assertEqual(built["unsigned"], {x: y for x, y in o.items() if x != "sig"})
        skip = MockMinepoa(base)
        self.assertTrue(SC.build_unsigned_tx(skip, "swap-offer", chains_check=False, **kw)["ok"])
        self.assertNotIn(("GET", "/api/chains"), skip.seen)

    def test_f51_read_timeout(self):
        seen = []

        class T:
            def read(self, path, **kw):
                seen.append(kw)
                return {"next_nonce": 1, "/x": 0} if "nonce" in path else {}
        SC.read_next_nonce(T(), V["maker"])
        SC.self_custody_maker_preflight(T(), maker=V["maker"], chain="solana", want_to="abc")
        self.assertEqual(SC.SELF_CUSTODY_READ_TIMEOUT_S, 60)
        for kw in seen:
            self.assertEqual(kw.get("timeout"), 60)

    def test_120_verify_offer_receipt(self):
        r = V["receipt"]
        ok = SC.verify_offer_receipt(r["offer"], offer_id=r["offerId"], ref=r["ref"], taker=r["taker"], recv_sig=r["recvSig"])
        self.assertTrue(ok["verified"]); self.assertEqual(ok["message"], r["message"])
        self.assertFalse(SC.verify_offer_receipt(r["offer"], offer_id=r["offerId"], ref=r["ref"] + "x", taker=r["taker"], recv_sig=r["recvSig"])["verified"])
        tampered = {**r["offer"], "want": {**r["offer"]["want"], "amount": "0.020000000"}}
        self.assertFalse(SC.verify_offer_receipt(tampered, offer_id=r["offerId"], ref=r["ref"], taker=r["taker"], recv_sig=r["recvSig"])["verified"])
        self.assertFalse(SC.verify_offer_receipt(r["offer"], offer_id=r["offerId"], ref=r["ref"], taker=V["maker"], recv_sig=r["recvSig"])["verified"])
        # 0.7.4 ETH leg: ethereum receipts are verified (EIP-191); a Solana ed25519 signature is not a valid EIP-191 signature
        self.assertIs(SC.verify_offer_receipt({**r["offer"], "want": {**r["offer"]["want"], "chain": "ethereum"}}, offer_id=r["offerId"], ref=r["ref"],
                                              taker=r["taker"], recv_sig=r["recvSig"])["verified"], False)

    def test_120_gate_no_intent_needed(self):
        r = V["receipt"]
        mp = MockMinepoa({f"/api/swap-intents/{OFFER}": {"intents": []}, f"/api/swaps/{OFFER}": {"offer_id": OFFER, "state": "open"}})
        g = SC.self_custody_broadcast_gate(mp, OFFER, r["ref"], taker=r["taker"], offer_row=r["offer"], receipt={"recv_sig": r["recvSig"]})
        self.assertTrue(g["go"], g["reasons"])
        bad = SC.self_custody_broadcast_gate(mp, OFFER, "anotherRef", taker=r["taker"], offer_row=r["offer"], recv_sig=r["recvSig"])
        self.assertFalse(bad["go"]); self.assertTrue(any(x.startswith("receipt_not_verified") for x in bad["reasons"]))

    def test_120_fill_builder(self):
        r = V["receipt"]
        f = V["fillWithReceipt"]
        kw = dict(signer={"address": f["body"]["from"]}, offer=f["body"]["offer"], chain=f["body"]["proof"]["chain"], ref=f["body"]["proof"]["ref"],
                  nonce=f["body"]["nonce"], cid=f["body"]["cid"], ts=f["body"]["ts"])
        none = SC.build_self_custody_fill(None, **kw)
        self.assertFalse(none["ok"]); self.assertEqual(none["reason"], "recv_sig_required")
        built = SC.build_self_custody_fill(None, recv_sig=f["body"]["proof"]["recv_sig"], **kw)
        self.assertTrue(built["ok"])
        self.assertEqual(built["unsigned"], {x: y for x, y in f["body"].items() if x != "sig"})
        ver = SC.build_self_custody_fill(None, recv_sig=r["recvSig"], offer_row=r["offer"], taker=r["taker"], **kw)
        self.assertTrue(ver["ok"]); self.assertTrue(ver["receipt_check"]["verified"])
        wrong = SC.build_self_custody_fill(None, recv_sig="3" + r["recvSig"][1:], offer_row=r["offer"], taker=r["taker"], **kw)
        self.assertFalse(wrong["ok"]); self.assertEqual(wrong["reason"], "receipt_not_verified")

    def test_s11_4a_offer_version_from_api_tx(self):
        f = V["fillWithReceipt"]
        kw = dict(signer={"address": f["body"]["from"]}, offer=f["body"]["offer"], chain=f["body"]["proof"]["chain"], ref=f["body"]["proof"]["ref"],
                  nonce=f["body"]["nonce"], cid=f["body"]["cid"], ts=f["body"]["ts"], recv_sig=f["body"]["proof"]["recv_sig"])
        tx = "/api/tx/" + f["body"]["offer"]
        # A v2 offer at /api/tx blocks, even with no offer_row (the /api/swaps row carries no v/release).
        v2 = SC.build_self_custody_fill(MockMinepoa({tx: {"v": 2, "release": "attested"}}), offer_version_cache={}, **kw)
        self.assertFalse(v2["ok"]); self.assertEqual(v2["reason"], "swap_v2_unsupported")
        # An unreadable /api/tx blocks with swap_v2_unverified, never a v1 build.
        unread = SC.build_self_custody_fill(MockMinepoa({}), offer_version_cache={}, **kw)
        self.assertFalse(unread["ok"]); self.assertEqual(unread["reason"], "swap_v2_unverified")
        # A v1 body at /api/tx still builds, and the read is cached (one read per offer).
        cache = {}
        mp = MockMinepoa({tx: {"found": True, "state": "open"}})
        built = SC.build_self_custody_fill(mp, offer_version_cache=cache, **kw)
        self.assertTrue(built["ok"])
        self.assertEqual(built["unsigned"], {x: y for x, y in f["body"].items() if x != "sig"})
        self.assertEqual(sum(1 for m, p in mp.seen if p == tx), 1)
        SC.build_self_custody_fill(mp, offer_version_cache=cache, **kw)
        self.assertEqual(sum(1 for m, p in mp.seen if p == tx), 1)

    def test_s11_4a_resolve_offer_version(self):
        cache = {}
        v2 = MockMinepoa({"/api/tx/aa": {"offer": {"v": 2}}})
        self.assertEqual(SC.resolve_offer_version(v2, "aa", cache), {"read": True, "is_v2": True})
        self.assertEqual(SC.resolve_offer_version(v2, "aa", cache), {"read": True, "is_v2": True})
        self.assertEqual(sum(1 for m, p in v2.seen if p == "/api/tx/aa"), 1)
        v1 = MockMinepoa({"/api/tx/bb": {"found": True, "state": "open"}})
        self.assertEqual(SC.resolve_offer_version(v1, "bb", cache), {"read": True, "is_v2": False})
        self.assertEqual(SC.resolve_offer_version(MockMinepoa({}), "cc", cache), {"read": False, "is_v2": False})


    def test_070_w25_duplicate_ref(self):
        from poascan import flow as F
        c = F.coalesce_take_replies("offerA", [{"ref": "sameRef"}, {"data": {"ref": "sameRef"}}])
        self.assertTrue(c["duplicate_ref"]); self.assertEqual(c["one_take_count"], 1); self.assertEqual(c["reason_code"], "duplicate_ref")
        self.assertFalse(F.note_take_ref("offerC", "x")["duplicate_ref"])
        n2 = F.note_take_ref("offerC", "x")
        self.assertTrue(n2["duplicate_ref"]); self.assertEqual(n2["one_take_count"], 1)

    def test_070_w14_timeouts(self):
        from poascan import flow as F
        self.assertGreaterEqual(F.TAKE_TIMEOUT, 180.0)
        self.assertGreaterEqual(SC.FILL_SUBMIT_TIMEOUT_S, 180.0)

    def test_070_w2_submit_timeout_rereads(self):
        f = V["fillWithReceipt"]["body"]
        txid = SC.poa_txid(f)

        class M(MockMinepoa):
            def request(self, method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
                self.seen.append((method, path, timeout))
                raise TimeoutError("timed out")
        mp = M({f"/api/receipt/{txid}": {"status": "included"}, f"/api/swaps/{f['offer']}": {"offer_id": f["offer"], "state": "held", "fills": [{"fill_txid": txid}]}})
        r = SC.submit_signed_tx(mp, f, approve=lambda p: True, dry_run=False)
        self.assertEqual(r["status"], "unknown, poll"); self.assertFalse(r["resend"])
        self.assertEqual([x[2] for x in mp.seen if x[0] == "POST"], [180.0])
        self.assertTrue(r["reread"]["fill_on_offer"]); self.assertEqual(r["reread"]["fill_txid"], txid)
        self.assertEqual(len([x for x in mp.seen if x[0] == "POST"]), 1)


if __name__ == "__main__":
    unittest.main()
