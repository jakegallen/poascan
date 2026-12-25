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
        out = SC.sign_offer_receipt(None, r["offer"], offer_id=r["offerId"], ref=r["ref"], receipt_signer=rs, intents_read=single, now_ts=V["offer"]["body"]["ts"])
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
        g = SC.self_custody_broadcast_gate(ok, OFFER, r["ref"], taker=r["taker"], offer_row=r["offer"], recv_sig=r["recvSig"], now_ts=V["offer"]["body"]["ts"])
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
        g = SC.self_custody_broadcast_gate(mp, OFFER, r["ref"], taker=r["taker"], offer_row=r["offer"], receipt={"recv_sig": r["recvSig"]}, now_ts=V["offer"]["body"]["ts"])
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

    def test_s11_4a_offer_version_from_api_explorer_tx(self):
        f = V["fillWithReceipt"]
        offer = f["body"]["offer"]
        kw = dict(signer={"address": f["body"]["from"]}, offer=offer, chain=f["body"]["proof"]["chain"], ref=f["body"]["proof"]["ref"],
                  nonce=f["body"]["nonce"], cid=f["body"]["cid"], ts=f["body"]["ts"], recv_sig=f["body"]["proof"]["recv_sig"])
        tx = "/api/explorer/tx/" + offer
        # A v2 offer (markers nested under .body, the live explorer shape) blocks, even with no offer_row (the /api/swaps row carries no v/release).
        v2 = SC.build_self_custody_fill(MockMinepoa({tx: {"id": offer, "type": "swap-offer", "body": {"type": "swap-offer", "v": 2, "release": "attested"}}}), offer_version_cache={}, **kw)
        self.assertFalse(v2["ok"]); self.assertEqual(v2["reason"], "swap_v2_unsupported")
        # An unreadable /api/explorer/tx blocks with swap_v2_unverified, never a v1 build.
        unread = SC.build_self_custody_fill(MockMinepoa({}), offer_version_cache={}, **kw)
        self.assertFalse(unread["ok"]); self.assertEqual(unread["reason"], "swap_v2_unverified")
        # A 200 body that is not this swap offer (id mismatch, wrong type, or a paused/error body) is not trusted as v1: unverified, never built.
        for bad in [{"id": "0" * 64, "type": "swap-offer", "body": {"type": "swap-offer"}}, {"id": offer, "type": "transfer"}, {"error": "endpoint is temporarily paused"}]:
            r = SC.build_self_custody_fill(MockMinepoa({tx: bad}), offer_version_cache={}, **kw)
            self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "swap_v2_unverified")
        # A confirmed v1 explorer body (id matches, type swap-offer, no v2 markers) still builds, and the read is cached (one read per offer).
        cache = {}
        mp = MockMinepoa({tx: {"id": offer, "type": "swap-offer", "body": {"type": "swap-offer", "state": "open"}}})
        built = SC.build_self_custody_fill(mp, offer_version_cache=cache, **kw)
        self.assertTrue(built["ok"])
        self.assertEqual(built["unsigned"], {x: y for x, y in f["body"].items() if x != "sig"})
        self.assertEqual(sum(1 for m, p in mp.seen if p == tx), 1)
        SC.build_self_custody_fill(mp, offer_version_cache=cache, **kw)
        self.assertEqual(sum(1 for m, p in mp.seen if p == tx), 1)

    def test_s11_4a_resolve_offer_version(self):
        cache = {}
        aa, bb, cc, dd, ee, ff = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
        # v2 markers nested under .body (the live explorer shape); cached after the first read.
        v2 = MockMinepoa({"/api/explorer/tx/" + aa: {"id": aa, "type": "swap-offer", "body": {"type": "swap-offer", "v": 2}}})
        self.assertEqual(SC.resolve_offer_version(v2, aa, cache), {"read": True, "is_v2": True})
        self.assertEqual(SC.resolve_offer_version(v2, aa, cache), {"read": True, "is_v2": True})
        self.assertEqual(sum(1 for m, p in v2.seen if p == "/api/explorer/tx/" + aa), 1)
        # confirmed v1 body: id matches, type swap-offer, no v2 markers.
        v1 = MockMinepoa({"/api/explorer/tx/" + bb: {"id": bb, "type": "swap-offer", "body": {"type": "swap-offer", "state": "open"}}})
        self.assertEqual(SC.resolve_offer_version(v1, bb, cache), {"read": True, "is_v2": False})
        # unreadable.
        self.assertEqual(SC.resolve_offer_version(MockMinepoa({}), cc, cache), {"read": False, "is_v2": False})
        # id mismatch -> unverified, not cached (a later read of the real body can still confirm it).
        mism = MockMinepoa({"/api/explorer/tx/" + dd: {"id": "0" * 64, "type": "swap-offer", "body": {"type": "swap-offer"}}})
        self.assertEqual(SC.resolve_offer_version(mism, dd, cache), {"read": False, "is_v2": False})
        self.assertNotIn(dd, cache)
        # wrong type and a 200 error/paused body -> unverified.
        wrong_type = MockMinepoa({"/api/explorer/tx/" + ee: {"id": ee, "type": "transfer"}})
        self.assertEqual(SC.resolve_offer_version(wrong_type, ee, cache), {"read": False, "is_v2": False})
        err_body = MockMinepoa({"/api/explorer/tx/" + ff: {"error": "endpoint is temporarily paused"}})
        self.assertEqual(SC.resolve_offer_version(err_body, ff, cache), {"read": False, "is_v2": False})
        # a malformed offer id never hits the network.
        malformed = MockMinepoa({})
        self.assertEqual(SC.resolve_offer_version(malformed, "not-hex", cache), {"read": False, "is_v2": False})
        self.assertEqual(len(malformed.seen), 0)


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

    def test_s11_5_submit_v2_intent(self):
        from poascan.errors import SwapValidationError
        PATH = "/api/swap-v2-intent"
        vfill = {"type": "swap-fill", "v": 2, "offer": OFFER, "proof": {"chain": "solana", "ref": "sigABC", "raw": "cmF3"}}
        # a misshaped fill never sends
        mp = MockMinepoa({})
        with self.assertRaises(SwapValidationError):
            SC.submit_v2_intent(mp, {"type": "swap-fill", "v": 1, "offer": OFFER})
        self.assertEqual(mp.seen, [])
        # dry run: no send, targets the intent path, poll is the public status
        d = SC.submit_v2_intent(mp, vfill)
        self.assertEqual(d["status"], "dry_run"); self.assertFalse(d["sent"])
        self.assertEqual(d["request"]["path"], PATH)
        self.assertEqual(d["poll"], f"/api/swap-v2-intents/{OFFER}")
        self.assertEqual(mp.seen, [])
        # stale fill: refused before sending, resign True
        s = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True, fill_ts=100, node_now_ts=100 + 200)
        self.assertEqual(s["status"], "stale"); self.assertFalse(s["sent"]); self.assertTrue(s["resign"])
        self.assertEqual(mp.seen, [])
        # a fill ts far in the future is a clock skew refusal
        sk = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True, fill_ts=1000, node_now_ts=1000 - 500)
        self.assertEqual(sk["status"], "clock_skew"); self.assertFalse(sk["sent"])
        self.assertEqual(mp.seen, [])
        # a float fill_ts (e.g. time.time()) is floored, not silently ignored: a stale float still refuses before sending
        sf = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True, fill_ts=100.9, node_now_ts=300.4)
        self.assertEqual(sf["status"], "stale"); self.assertFalse(sf["sent"])
        self.assertEqual(mp.seen, [])
        # a fresh float fill_ts passes the staleness guard and reaches the send path (floored on both sides)
        fresh = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: False, fill_ts=1000.9, node_now_ts=1000.1)
        self.assertEqual(fresh["status"], "declined"); self.assertFalse(fresh["sent"])
        self.assertEqual(mp.seen, [])
        # a non-number fill_ts must raise, never quietly skip the guard
        for bad in ("100", True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True, fill_ts=bad, node_now_ts=300)
        self.assertEqual(mp.seen, [])
        # declined when approve says no
        self.assertEqual(SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: False)["status"], "declined")
        self.assertEqual(mp.seen, [])
        # accepted: POST once to the intent path (never /api/submit), reply normalized
        mp = MockMinepoa({f"POST {PATH}": {"ok": True, "state": "reserved", "ref": "r1"}})
        r = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True, fill_ts=1000, node_now_ts=1000)
        self.assertEqual(r["status"], "reserved"); self.assertTrue(r["sent"])
        self.assertEqual(r["intent"]["ref"], "r1")
        self.assertEqual([x for x in mp.seen if x[0] == "POST"], [("POST", PATH, {"fill": vfill})])
        self.assertFalse(any("/api/submit" in str(x) for x in mp.seen))
        # an idempotent re-POST of the same fill reports duplicate, not an error
        mp = MockMinepoa({f"POST {PATH}": {"state": "reserved", "idempotent_replay": True}})
        self.assertEqual(SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True)["status"], "duplicate")
        # a single-use ref refusal reports the code with resend False
        mp = MockMinepoa({f"POST {PATH}": {"ok": False, "code": "v2_ref_known"}})
        rk = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True)
        self.assertEqual(rk["status"], "v2_ref_known"); self.assertFalse(rk["resend"])
        # R1 v2_ref_spent (single-use ref across ALL offers): a refused take leaves no reservation; steer to a NEW payment
        mp = MockMinepoa({f"POST {PATH}": HttpErr(409, {"code": "v2_ref_spent"}, "ref spent")})
        rs = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True)
        self.assertEqual(rs["status"], "v2_ref_spent"); self.assertFalse(rs["resend"])
        self.assertTrue(rs["new_ref"]); self.assertEqual(rs["http_status"], 409); self.assertTrue(rs["sent"])
        self.assertNotEqual(rs.get("intent", {}).get("active"), True)
        self.assertIn("NEW payment", rs["next"]); self.assertNotIn("do not resend", rs["next"])
        # same via a 200 body code
        mp = MockMinepoa({f"POST {PATH}": {"ok": False, "code": "v2_ref_spent"}})
        rs2 = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True)
        self.assertEqual(rs2["status"], "v2_ref_spent"); self.assertFalse(rs2["resend"]); self.assertTrue(rs2["new_ref"])
        self.assertNotEqual(rs2["intent"].get("active"), True)
        # a timeout is "unknown, poll": re-read the public status, never resubmit
        class M(MockMinepoa):
            def request(self, method, path, query=None, body=None, headers=None, max_retries=None, timeout=None):
                self.seen.append((method, path, body))
                raise TimeoutError("timed out")
        mp = M({f"/api/swap-v2-intents/{OFFER}": {"state": "reserved", "ref": "r9"}})
        u = SC.submit_v2_intent(mp, vfill, dry_run=False, approve=lambda p: True)
        self.assertEqual(u["status"], "unknown, poll"); self.assertFalse(u["resend"])
        self.assertEqual(u["reread"]["ref"], "r9")
        self.assertEqual(len([x for x in mp.seen if x[0] == "POST"]), 1)


if __name__ == "__main__":
    unittest.main()
