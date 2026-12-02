import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import poascan  # noqa: E402
from poascan import Client, ScanClient, SwapClient, NotFound, RateLimited, BadRequest, Forbidden  # noqa: E402
from poascan._scan import OPS  # noqa: E402
from poascan._swap import OPS as SWAP_OPS, STABILITY as SWAP_STAB  # noqa: E402
from poascan.webhooks import (sign, verify_signature, parse_event, verify_swap_signature, parse_swap_event, verify_any,  # noqa: E402
                              SignatureError)

STATE = {"busy": 0, "seen": []}
A = "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj, hd=None):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (hd or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        STATE["seen"].append((self.path, dict(self.headers)))
        p = self.path
        if p.startswith("/sw/quote"):
            return self._send(200, {"pair": "SOL-solana", "fills": []})
        if p.startswith("/sw/webhooks/wh1/deliveries"):
            ok = self.headers.get("X-POASwap-Token") == "tok_1" and "tok_1" not in p
            return self._send(200 if ok else 403, {"deliveries": []} if ok else {"error": "token", "secret": False})
        if p.startswith("/sw/alerts/al1"):
            ok = self.headers.get("Authorization") == "Bearer sec_1"
            return self._send(200 if ok else 403, {"id": "al1"} if ok else {"error": "token", "secret": False})
        if p.startswith("/api/v1/summary"):
            if STATE["busy"] > 0:
                STATE["busy"] -= 1
                return self._send(503, {"error": "server busy", "code": "busy", "retry_after_s": 0}, {"Retry-After": "0"})
            return self._send(200, {"ok": True})
        if p.startswith("/api/v1/agents/" + A):
            cur = "cursor=" in p
            return self._send(200, {"address": A, "txs": [{"id": "b"}] if cur else [{"id": "a"}], "next_cursor": None if cur else "c1"})
        if p.startswith("/api/v1/agents/"):
            return self._send(404, {"error": "unknown agent", "code": "not_found"})
        if p.startswith("/api/v1/limits"):
            return self._send(429, {"error": "rate limited", "code": "rate_limited", "retry_after_s": 7}, {"Retry-After": "7"})
        if p.startswith("/api/v1/epochs"):
            return self._send(400, {"error": "limit must be an integer", "code": "bad_request"})
        if p.startswith("/api/v1/webhooks/"):
            if self.headers.get("X-POAScan-Secret") != "whsec_x":
                return self._send(403, {"error": "send the secret", "code": "forbidden"})
            return self._send(200, {"id": "wh_x", "active": True})
        return self._send(404, {"error": "unknown endpoint", "code": "not_found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"null")
        STATE["seen"].append((self.path, body))
        if self.path.startswith("/sw/compose"):
            return self._send(200, {"prompt": "p", "requests": [], "echo": body})
        return self._send(201, {"id": "wh_x", "secret": "whsec_x", "echo": body})


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.both = Client(base, base + "/sw", sleep=lambda s: None)
        cls.c = cls.both.scan
        cls.s = cls.both.swap

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_generated_covers_spec(self):
        self.assertIn("agentProfile", OPS)
        self.assertTrue(hasattr(self.c, "agent_profile") and hasattr(self.c, "webhook_create") and hasattr(self.c, "atp20_tokens"))
        self.assertGreater(len(OPS), 100)

    def test_retry_after_on_503(self):
        STATE["busy"] = 2
        self.assertEqual(self.c.summary(lite=1), {"ok": True})

    def test_typed_errors(self):
        with self.assertRaises(NotFound) as e:
            self.c.agent_profile("nobody")
        self.assertEqual(e.exception.code, "not_found")
        with self.assertRaises(RateLimited) as e:
            ScanClient(self.c.base_url, max_retries=0).limits()
        self.assertEqual(e.exception.retry_after, 7.0)
        with self.assertRaises(BadRequest):
            self.c.list_epochs(limit="x")

    def test_paginate_cursor(self):
        ids = [t["id"] for t in self.c.paginate("agent_profile", A)]
        self.assertEqual(ids, ["a", "b"])

    def test_body_and_secret_header(self):
        r = self.c.webhook_create({"url": "https://example.com/h"}, dry_run=1)
        self.assertEqual(r["echo"], {"url": "https://example.com/h"})
        self.assertIn("dry_run=1", STATE["seen"][-1][0])
        self.assertTrue(self.c.webhook_status("wh_x", secret="whsec_x")["active"])
        with self.assertRaises(Forbidden):
            self.c.webhook_status("wh_x", secret="nope")

    def test_path_params_are_quoted(self):
        with self.assertRaises(NotFound):
            self.c.agent_profile("a name/with slash")
        self.assertIn("a%20name%2Fwith%20slash", STATE["seen"][-1][0])


    def test_two_namespaces(self):
        self.assertIsInstance(self.c, ScanClient)
        self.assertIsInstance(self.s, SwapClient)
        self.assertFalse(hasattr(self.c, "quote") and hasattr(self.s, "agent_profile"))
        self.assertEqual(Client().swap.base_url, "https://poaswap.io/api/v1")
        self.assertEqual(Client().scan.base_url, "https://poascan.io")

    def test_swap_reads_and_compose(self):
        self.assertEqual(self.s.quote(pair="SOL-solana", side="buy", amount=0.1)["pair"], "SOL-solana")
        self.assertIn("pair=SOL-solana", STATE["seen"][-1][0])
        self.assertEqual(self.s.compose_post({"pair": "SOL-solana"})["echo"], {"pair": "SOL-solana"})

    def test_swap_tokens_ride_headers(self):
        self.assertEqual(self.s.webhooks_by_id_deliveries("wh1", token="tok_1"), {"deliveries": []})
        self.assertNotIn("tok_1", STATE["seen"][-1][0])
        self.assertEqual(self.s.alerts_by_id("al1", token="sec_1")["id"], "al1")
        for bad in ({"token": "x"}, {"secret": "x"}, {"api_key": "x"}):
            with self.assertRaises(ValueError):
                self.s.quote(**bad)
            with self.assertRaises(ValueError):
                self.c.summary(**bad)

    def test_swap_read_only_and_marked(self):
        writes = {(m, p) for m, p in SWAP_OPS.values() if m != "GET"}
        self.assertEqual(writes, {("POST", "/balance"), ("POST", "/compose"), ("POST", "/relay/quote")})
        self.assertFalse(any("stream" in p or "beacon" in p for _, p in SWAP_OPS.values()))
        self.assertEqual(self.s.stability("fills"), "beta")
        self.assertEqual(self.s.stability("intents_draft"), "beta")
        self.assertEqual(self.s.stability("actions_by_action_id"), "unstable")
        self.assertEqual(self.s.stability("quote"), "stable")


class W(unittest.TestCase):
    def test_swap_both_signature_forms(self):
        body = b'{"event":"filled","offer":"o1"}'
        hexsig = sign("sec", 1700000000, body)[len("sha256="):]
        self.assertTrue(verify_swap_signature("sec", body, "sha256=" + hexsig, "1700000000", now=1700000100))
        self.assertTrue(verify_swap_signature("sec", body, "t=1700000000,sha256=" + hexsig, None, now=1700000100))
        h = {"x-poaswap-signature": "sha256=" + hexsig, "X-POASwap-Timestamp": "1700000000", "X-POASwap-Event": "filled"}
        self.assertEqual(parse_swap_event("sec", body, h, now=1700000000)["offer"], "o1")
        self.assertEqual(verify_any("sec", body, h, now=1700000000), "swap")
        bad = [("other", "sha256=" + hexsig, "1700000000", 1700000000), ("sec", "t=1700000000,sha256=" + hexsig, None, 1700000400),
               ("sec", "t=1700000000,sha256=" + hexsig, "1700000001", 1700000000), ("sec", "sha256=" + hexsig, None, 1700000000),
               ("sec", "t=1700000000,sha256=00", None, 1700000000)]
        for sec, sig, ts, now in bad:
            with self.assertRaises(SignatureError):
                verify_swap_signature(sec, body, sig, ts, now=now)

    def test_verify_any_scan(self):
        body = b"{}"
        sig = sign("whsec_s", 1700000000, body)
        self.assertEqual(verify_any("whsec_s", body, {"X-POAScan-Signature": sig, "X-POAScan-Timestamp": "1700000000"}, now=1700000000), "scan")
        with self.assertRaises(SignatureError):
            verify_any("whsec_s", body, {}, now=1700000000)

    def test_signature_roundtrip(self):
        body = b'{"id":"dl_1","event":"ping"}'
        sig = sign("whsec_s", 1700000000, body)
        self.assertTrue(verify_signature("whsec_s", body, sig, "1700000000", now=1700000100))
        self.assertEqual(parse_event("whsec_s", body, {"X-POAScan-Signature": sig, "X-POAScan-Timestamp": "1700000000"}, now=1700000000)["event"], "ping")

    def test_signature_rejects(self):
        body = b"{}"
        sig = sign("whsec_s", 1700000000, body)
        for args in (("whsec_other", body, sig, 1700000000), ("whsec_s", b"{ }", sig, 1700000000), ("whsec_s", body, sig, 1699990000)):
            with self.assertRaises(SignatureError):
                verify_signature(*args, now=1700000000)

    def test_version(self):
        self.assertTrue(poascan.__version__)


if __name__ == "__main__":
    unittest.main()
