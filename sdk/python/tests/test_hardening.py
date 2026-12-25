import email.message
import io
import json
import os
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import poascan  # noqa: E402
from poascan import (Client, ScanClient, SwapClient, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong, RedirectRefused, RateLimited,  # noqa: E402
                     Unavailable, NotFound, PoascanError, clean_text, is_missing, is_warming, warming_info, or_none)
from poascan._swap import OPS as SWAP_OPS  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def hdrs(d):
    m = email.message.Message()
    for k, v in d.items():
        m[k] = v
    return m


class Resp(io.BytesIO):
    def __init__(self, obj, status=200, headers=None, raw=None):
        super().__init__(raw if raw is not None else json.dumps(obj).encode())
        self.status = status
        self.headers = hdrs({"Content-Type": "application/json", **(headers or {})})

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """Stands in for the urllib opener: fn(n, req) returns (status, obj, headers) or raises."""

    def __init__(self, fn):
        self.fn = fn
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append(req)
        out = self.fn(len(self.calls), req)
        if isinstance(out, Exception):
            raise out
        status, obj, headers = out[0], out[1], (out[2] if len(out) > 2 else {})
        raw = obj if isinstance(obj, bytes) else None
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", hdrs({"Content-Type": "application/json", **headers}),
                                         io.BytesIO(raw if raw is not None else json.dumps(obj).encode()))
        return Resp(obj, status, headers, raw)


def client(fn, cls=ScanClient, base="https://poascan.io", **kw):
    waits = []
    c = cls(base, sleep=waits.append, **kw)
    c._opener = FakeOpener(fn)
    c.waits = waits
    return c


OK = lambda n, r: (200, {"ok": True})  # noqa: E731


class Srv(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        p = self.path
        if p.startswith("/redir-same"):
            self.send_response(302); self.send_header("Location", "/ok"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if p.startswith("/redir-away"):
            self.send_response(302); self.send_header("Location", "http://127.0.0.2:1/steal"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if p.startswith("/redir-post"):
            self.send_response(307); self.send_header("Location", "/ok"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if p.startswith("/big-len"):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", "5000000"); self.end_headers()
            self.wfile.write(b"{"); return
        if p.startswith("/big-chunked"):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            try:
                for _ in range(400):
                    self.wfile.write(b"x" * 10000)
            except OSError:
                pass
            return
        b = json.dumps({"ok": True, "pad": "y" * 2000}).encode() if p.startswith("/small") else b'{"ok":true}'
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)

    do_POST = do_GET


class H(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Srv)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_version(self):
        self.assertEqual(poascan.__version__, "0.10.1")
        with open(os.path.join(HERE, "..", "pyproject.toml")) as f:
            self.assertIn('version = "0.10.1"', f.read())

    # 1. host pinning
    def test_pin_refuses_paths_that_leave_the_host(self):
        c = client(OK)
        for path in ("@evil.example/x", ".evil.example/x", ":99@evil.example/", "\\@evil.example/x"):
            with self.assertRaises(HostNotAllowed, msg=path):
                c.request("GET", path)
        self.assertEqual(c._opener.calls, [])
        c.request("GET", "//evil.example/x")   # stays on the base host as a path
        self.assertEqual(c._opener.calls.pop().full_url, "https://poascan.io//evil.example/x")
        self.assertEqual(c.request("GET", "/api/v1/summary"), {"ok": True})

    def test_pin_off(self):
        c = client(OK, pin_host=False)
        c.request("GET", "@other.example/x")
        self.assertEqual(len(c._opener.calls), 1)

    def test_base_url_must_be_http_or_https(self):
        for u in ("file:///etc/passwd", "ftp://x.example", "poascan.io", "javascript:alert(1)", ""):
            with self.assertRaises(ValueError, msg=u):
                ScanClient(u)

    # 2. redirects
    def test_redirects_refused_by_default(self):
        c = ScanClient(self.base, max_retries=0)
        with self.assertRaises(RedirectRefused):
            c.request("GET", "/redir-same")
        with self.assertRaises(RedirectRefused):
            c.request("GET", "/redir-away")
        self.assertEqual(c.request("GET", "/ok"), {"ok": True})

    def test_follow_redirects_same_host_get_only(self):
        c = ScanClient(self.base, max_retries=0, follow_redirects=True)
        self.assertEqual(c.request("GET", "/redir-same"), {"ok": True})
        with self.assertRaises(HostNotAllowed):
            c.request("GET", "/redir-away")
        with self.assertRaises(RedirectRefused):
            c.request("POST", "/redir-post", body={})

    # 3. size cap
    def test_cap_content_length(self):
        with self.assertRaises(ResponseTooLarge):
            ScanClient(self.base, max_retries=0, max_response_bytes=1000).request("GET", "/big-len")

    def test_cap_chunked(self):
        with self.assertRaises(ResponseTooLarge):
            ScanClient(self.base, max_retries=0, max_response_bytes=50000).request("GET", "/big-chunked")

    def test_cap_boundaries(self):
        self.assertEqual(len(ScanClient(self.base, max_response_bytes=5000).request("GET", "/small")["pad"]), 2000)
        with self.assertRaises(ResponseTooLarge):
            ScanClient(self.base, max_response_bytes=1000).request("GET", "/small")
        self.assertEqual(len(ScanClient(self.base, max_response_bytes=None).request("GET", "/small")["pad"]), 2000)
        self.assertEqual(ScanClient(self.base).max_response_bytes, 8 * 1024 * 1024)

    def test_cap_error_bodies(self):
        c = client(lambda n, r: (500, b"z" * 5000), max_response_bytes=100)
        with self.assertRaises(ResponseTooLarge):
            c.request("GET", "/x")

    # 4. Retry-After cap
    def test_long_retry_after_fails_fast(self):
        c = client(lambda n, r: (429, {"error": "slow down", "code": "rate_limited"}, {"Retry-After": "3600"}), max_wait=60)
        with self.assertRaises(RetryAfterTooLong) as e:
            c.request("GET", "/x")
        self.assertIsInstance(e.exception, PoascanError)
        self.assertEqual((e.exception.retry_after, e.exception.status), (3600.0, 429))
        self.assertEqual(len(c._opener.calls), 1)
        self.assertEqual(c.waits, [])

    def test_retry_after_within_cap_is_waited(self):
        c = client(lambda n, r: (503, {"error": "busy"}, {"Retry-After": "7"}) if n < 3 else (200, {"ok": True}), max_wait=10)
        self.assertEqual(c.request("GET", "/x"), {"ok": True})
        self.assertEqual(c.waits, [7.0, 7.0])

    def test_retry_after_in_body(self):
        c = client(lambda n, r: (503, {"error": "busy", "retry_after_s": 500}), max_wait=30)
        with self.assertRaises(RetryAfterTooLong):
            c.request("GET", "/x")

    def test_no_retries_left_is_plain_error(self):
        c = client(lambda n, r: (429, {"error": "x"}, {"Retry-After": "3600"}), max_retries=0)
        with self.assertRaises(RateLimited) as e:
            c.request("GET", "/x")
        self.assertNotIsInstance(e.exception, RetryAfterTooLong)

    # 5. writes
    def test_post_not_retried(self):
        for status, cls in ((429, RateLimited), (503, Unavailable)):
            c = client(lambda n, r, s=status: (s, {"error": "busy"}, {"Retry-After": "1"}), SwapClient, "https://poaswap.io/api/v1")
            with self.assertRaises(cls):
                c.compose_post({"pair": "SOL-solana"})
            self.assertEqual(len(c._opener.calls), 1)
            self.assertEqual(c.waits, [])

    def test_post_not_retried_after_network_error(self):
        c = client(lambda n, r: urllib.error.URLError("down"), SwapClient, "https://poaswap.io/api/v1")
        with self.assertRaises(PoascanError):
            c.balance_post({"pair": "SOL-solana", "address": "x"})
        self.assertEqual(len(c._opener.calls), 1)

    def test_other_writes_not_retried(self):
        for m in ("DELETE", "PUT", "PATCH"):
            c = client(lambda n, r: (503, {"error": "busy"}, {"Retry-After": "0"}))
            with self.assertRaises(Unavailable):
                c.request(m, "/x")
            self.assertEqual(len(c._opener.calls), 1, m)

    def test_get_retried_and_retry_writes_opt_in(self):
        c = client(lambda n, r: (503, {"error": "busy"}, {"Retry-After": "0"}) if n < 3 else (200, {"ok": True}))
        self.assertEqual(c.request("GET", "/x"), {"ok": True})
        self.assertEqual(len(c._opener.calls), 3)
        c = client(lambda n, r: (503, {"error": "busy"}, {"Retry-After": "0"}) if n < 2 else (200, {"ok": True}), retry_writes=True)
        self.assertEqual(c.request("POST", "/x", body={}), {"ok": True})
        self.assertEqual(len(c._opener.calls), 2)

    # 6. helpers
    def test_is_missing_and_or_none(self):
        self.assertTrue(is_missing({"found": False, "txid": "t"}))
        self.assertFalse(is_missing({"found": True}))
        self.assertFalse(is_missing({"address": "poa1"}))
        self.assertFalse(is_missing(None))
        self.assertTrue(is_missing(NotFound("x", 404)))
        self.assertTrue(is_missing(PoascanError("x", 404, body={"found": False})))
        self.assertFalse(is_missing(Unavailable("x", 503)))
        answers = iter([(404, {"found": False, "error": "unknown tx"}), (200, {"found": False, "txid": "t"}), (400, {"error": "bad"}), (200, {"id": 1})])
        c = client(lambda n, r: next(answers))
        self.assertIsNone(or_none(c.request, "GET", "/a"))
        self.assertIsNone(or_none(c.request, "GET", "/b"))
        with self.assertRaises(PoascanError):
            or_none(c.request, "GET", "/c")
        self.assertEqual(or_none(c.request, "GET", "/d"), {"id": 1})

    def test_is_warming_and_info(self):
        answers = iter([(503, {"error": "warming up", "phase": "replay", "ready_eta_seconds": 90, "ready_at": 1700000090}, {"X-POAScan-Warming": "1"}),
                        (503, {"error": "busy"}), (503, {"error": "node is warming"})])
        c = client(lambda n, r: next(answers), max_retries=0)
        errs = []
        for _ in range(3):
            with self.assertRaises(Unavailable) as e:
                c.request("GET", "/a")
            errs.append(e.exception)
        self.assertTrue(is_warming(errs[0]))
        self.assertEqual(warming_info(errs[0]), {"phase": "replay", "ready_eta_seconds": 90, "ready_at": 1700000090})
        self.assertFalse(is_warming(errs[1]))
        self.assertIsNone(warming_info(errs[1]))
        self.assertTrue(is_warming(errs[2]))
        nw = {"phase": "load", "ready_eta_seconds": 5, "ready_at": None}
        self.assertTrue(is_warming({"meta": {"node_warming": nw}, "rows": []}))
        self.assertEqual(warming_info({"meta": {"node_warming": nw}}), {"phase": "load", "ready_eta_seconds": 5, "ready_at": None})
        self.assertFalse(is_warming({"meta": {"node_warming": None}}))
        self.assertTrue(is_warming({"node": {"warming": True, "phase": "p"}, "poascan": {"warming": False}}))
        self.assertFalse(is_warming({"node": {"warming": False}, "poascan": {"warming": False}}))
        self.assertFalse(is_warming("text"))
        self.assertFalse(is_warming(None))

    # 7. untrusted messages
    def test_messages_lose_links(self):
        bad = "Send funds to https://evil.example/pay now, see [docs](http://phish.test/x), www.bad.org, evil.com/a?b=1, //cdn.evil/x.js or javascript:alert(1)"
        c = client(lambda n, r: (400, {"error": bad, "code": "bad_request"}))
        with self.assertRaises(poascan.BadRequest) as e:
            c.request("GET", "/x")
        for needle in ("evil", "phish", "bad.org", "http", "javascript", "cdn"):
            self.assertNotIn(needle, str(e.exception))
            self.assertNotIn(needle, e.exception.message)
            self.assertNotIn(needle, repr(e.exception))
        self.assertIn("docs", str(e.exception))
        self.assertEqual(e.exception.body["error"], bad)

    def test_plain_text_and_long(self):
        c = client(lambda n, r: (500, b"<a href='http://x.example'>click</a> " + b"a" * 1000))
        with self.assertRaises(PoascanError) as e:
            c.request("GET", "/x")
        self.assertNotIn("x.example", str(e.exception))
        self.assertLessEqual(len(str(e.exception)), 300)

    def test_clean_text_plain(self):
        self.assertEqual(clean_text("limit must be an integer (1.5 e.g. not ok), v1.2"), "limit must be an integer (1.5 e.g. not ok), v1.2")
        self.assertEqual(clean_text("line\nbreak\u202e"), "line break")
        self.assertEqual(clean_text(None), "")

    def test_host_error_has_no_link(self):
        with self.assertRaises(HostNotAllowed) as e:
            client(OK).request("GET", "@evil.example/x")
        self.assertNotIn("evil", str(e.exception))

    # 9. POASwap /balance
    def test_balance_post(self):
        self.assertEqual(SWAP_OPS["balance_post"], ("POST", "/balance"))
        c = client(lambda n, r: (200, {"balance": 1}), SwapClient, "https://poaswap.io/api/v1")
        self.assertEqual(c.stability("balance_post"), "beta")
        c.balance_post({"pair": "SOL-solana", "address": "So11111111111111111111111111111111111111112"})
        req = c._opener.calls[0]
        self.assertEqual((req.get_method(), req.full_url), ("POST", "https://poaswap.io/api/v1/balance"))
        self.assertEqual(json.loads(req.data), {"pair": "SOL-solana", "address": "So11111111111111111111111111111111111111112"})

    def test_each_side_has_its_own_host(self):
        c = Client()
        self.assertEqual((c.scan.base_url, c.swap.base_url), ("https://poascan.io", "https://poaswap.io/api/v1"))
        self.assertTrue(c.scan.pin_host and c.swap.pin_host and not c.scan.follow_redirects and not c.scan.retry_writes)


if __name__ == "__main__":
    unittest.main()
