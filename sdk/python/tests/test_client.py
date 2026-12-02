import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import poascan  # noqa: E402
from poascan import Client, NotFound, RateLimited, BadRequest, Forbidden  # noqa: E402
from poascan._generated import OPS  # noqa: E402
from poascan.webhooks import sign, verify_signature, parse_event, SignatureError  # noqa: E402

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
        return self._send(201, {"id": "wh_x", "secret": "whsec_x", "echo": body})


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.c = Client("http://127.0.0.1:%d" % cls.srv.server_address[1], sleep=lambda s: None)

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
            Client(self.c.base_url, max_retries=0).limits()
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


class W(unittest.TestCase):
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
