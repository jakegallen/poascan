"""WS31 (swap v2 Round 11) item 3b, Python SDK: the poascan-sdk/<version> User-Agent, the version check that reads
sdk_latest / sdk_min_supported from /api/v1/swaps/status and surfaces one upgrade_available line plus client data, and
the typed SdkUpgradeRequired error on HTTP 426. No keys, no money. Mirrors sdk/js/test/sdknotice.test.js."""
import json
import os
import sys
import threading
import unittest
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import update as U  # noqa: E402
from poascan import Client, ScanClient, SdkUpgradeRequired, PoascanError, sdk_user_agent  # noqa: E402
from poascan.client import VERSION  # noqa: E402


class _Resp:
    def __init__(self, body, status=200):
        self.status = status
        self.code = status
        self._raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        self.headers = HTTPMessage()
        self.headers["Content-Type"] = "application/json"
        self.headers["Content-Length"] = str(len(self._raw))

    def read(self, n=-1):
        if n is None or n < 0:
            out, self._raw = self._raw, b""
            return out
        out, self._raw = self._raw[:n], self._raw[n:]
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Mem:
    def __init__(self):
        self.file = None

    def read(self, env=None):
        return None if self.file is None else dict(self.file)

    def write(self, entry, env=None):
        self.file = dict(entry)


class SdkNoticeTests(unittest.TestCase):
    # ---- test 12: User-Agent ----
    def test_12_default_ua_prepends_sdk_token(self):
        self.assertEqual(VERSION, "0.10.2")
        ua = sdk_user_agent(None, VERSION)
        self.assertTrue(ua.startswith(f"poascan-sdk/{VERSION} poascan-python/{VERSION}"), ua)

    def test_12_custom_ua_appends_once(self):
        self.assertEqual(sdk_user_agent("myapp/1.0", "0.10.0"), "myapp/1.0 poascan-sdk/0.10.0")

    def test_12_existing_token_not_duplicated(self):
        self.assertEqual(sdk_user_agent("x poascan-sdk/0.9.0", "0.10.0"), "x poascan-sdk/0.9.0")

    def test_12_client_ua(self):
        self.assertIn(f"poascan-sdk/{VERSION}", ScanClient(base_url="https://poascan.io").user_agent)
        self.assertEqual(ScanClient(base_url="https://poascan.io", user_agent="myapp/1.0").user_agent, f"myapp/1.0 poascan-sdk/{VERSION}")

    def _captured_ua(self, headers):
        # Send a request through a stub opener that records the outgoing urllib Request, and return the list of
        # user-agent header values it carries (one per key whose name is user-agent, case-insensitive).
        seen = {}

        class _Opener:
            def open(self, req, timeout=None):
                seen["req"] = req
                return _Resp({})
        c = ScanClient(base_url="https://poascan.io", update_check=False)
        c._opener = _Opener()
        c.request("GET", "/api/v1/swaps", headers=headers)
        return [v for k, v in seen["req"].header_items() if k.lower() == "user-agent"]

    def test_12_lowercase_user_agent_sent_once(self):
        uas = self._captured_ua({"user-agent": "curl/8.0"})   # a lowercase override, as in core.js
        self.assertEqual(uas, [f"curl/8.0 poascan-sdk/{VERSION}"])   # exactly one, the capitalized key, token appended

    def test_12_explicit_user_agent_wins_over_lowercase(self):
        uas = self._captured_ua({"User-Agent": "cap/1.0", "user-agent": "low/1.0"})
        self.assertEqual(uas, [f"cap/1.0 poascan-sdk/{VERSION}"])   # the explicit User-Agent wins, lowercase dropped

    def test_12_mixed_case_user_agent_override_keeps_token(self):
        # urllib title-cases header names, so an override in ANY casing must still collapse to one User-Agent that
        # carries the poascan-sdk token (regression guard: an uppercase key must not ride in without the token).
        self.assertEqual(self._captured_ua({"USER-AGENT": "curl/8.0"}), [f"curl/8.0 poascan-sdk/{VERSION}"])
        self.assertEqual(self._captured_ua({"User-agent": "curl/8.0"}), [f"curl/8.0 poascan-sdk/{VERSION}"])
        self.assertEqual(self._captured_ua({"User-Agent": "cap/1.0", "USER-AGENT": "low/1.0"}),
                         [f"cap/1.0 poascan-sdk/{VERSION}"])

    # ---- test 13: version check reads sdk_latest from /api/v1/swaps/status ----
    @staticmethod
    def _status_urlopen(body, counter=None):
        def urlopen(req, timeout=None):
            if counter is not None:
                counter.append(1)
            if req.full_url.endswith("/api/v1/swaps/status"):
                return _Resp(body)
            return _Resp({}, status=404)
        return urlopen

    def test_13_outdated_prints_one_line_with_data(self):
        lines, captured = [], []
        r = U.check_for_update("0.9.4", kind="python", base="https://poascan.io",
                               urlopen=self._status_urlopen({"sdk_latest": "0.10.0", "sdk_min_supported": "0.9.4"}),
                               print=lines.append, on_notice=captured.append,
                               read_cache=lambda env=None: None, write_cache=lambda e, env=None: None, env={}, now=1)
        self.assertEqual(r, "0.10.0")
        self.assertEqual(lines, ["poascan sdk: 0.10.0 available (you have 0.9.4). Update: pip install -U poascan"])
        self.assertEqual(lines[0], U.upgrade_available_notice("0.10.0", "0.9.4", "python"))
        self.assertTrue(captured and captured[0]["latest"] == "0.10.0" and captured[0]["min_supported"] == "0.9.4" and captured[0]["notice"] == lines[0])

    def test_13_current_prints_nothing(self):
        lines = []
        r = U.check_for_update("0.10.0", kind="python", base="https://poascan.io",
                               urlopen=self._status_urlopen({"sdk_latest": "0.10.0", "sdk_min_supported": "0.9.4"}),
                               print=lines.append, read_cache=lambda env=None: None, write_cache=lambda e, env=None: None, env={}, now=1)
        self.assertIsNone(r)
        self.assertEqual(lines, [])

    def test_13_at_most_once_per_24h(self):
        cache, counter = Mem(), []
        kw = dict(kind="python", base="https://poascan.io",
                  urlopen=self._status_urlopen({"sdk_latest": "0.10.0", "sdk_min_supported": "0.9.4"}, counter),
                  print=lambda l: None, read_cache=cache.read, write_cache=cache.write, env={})
        U.check_for_update("0.9.4", now=1000, **kw)
        U.check_for_update("0.9.4", now=1000 + 60, **kw)
        self.assertEqual(len(counter), 1)

    def test_13_network_failure_is_silent(self):
        lines = []
        def boom(req, timeout=None):
            raise OSError("offline")
        r = U.check_for_update("0.9.4", kind="python", base="https://poascan.io", urlopen=boom,
                               print=lines.append, read_cache=lambda env=None: None, write_cache=lambda e, env=None: None, env={}, now=1)
        self.assertIsNone(r)
        self.assertEqual(lines, [])

    def test_13_fallback_to_api_v1_sdk_version(self):
        lines = []
        def urlopen(req, timeout=None):
            if req.full_url.endswith("/api/v1/swaps/status"):
                return _Resp({"state": "available"})   # no sdk_latest field
            if req.full_url.endswith("/api/v1"):
                return _Resp({"sdk": {"version": "0.10.0"}})
            return _Resp({}, status=404)
        r = U.check_for_update("0.9.4", kind="python", base="https://poascan.io", urlopen=urlopen,
                               print=lines.append, read_cache=lambda env=None: None, write_cache=lambda e, env=None: None, env={}, now=1)
        self.assertEqual(r, "0.10.0")
        self.assertEqual(len(lines), 1)

    # ---- test 14: HTTP 426 -> SdkUpgradeRequired, no retry ----
    def test_14_426_maps_to_typed_error_no_retry(self):
        hits = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(1)
                body = json.dumps({"error": "upgrade required", "code": "sdk_upgrade_required", "min_supported": "0.9.4",
                                   "latest": "0.10.0", "upgrade": {"npm": "npm install @poascan/sdk@latest", "pip": "pip install -U poascan"}}).encode()
                self.send_response(426)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = "http://127.0.0.1:%d" % srv.server_address[1]
            c = ScanClient(base_url=base, max_retries=3, sleep=lambda s: None)
            with self.assertRaises(SdkUpgradeRequired) as cm:
                c.request("GET", "/api/v1/swaps")
            e = cm.exception
            self.assertIsInstance(e, PoascanError)
            self.assertEqual(e.status, 426)
            self.assertEqual(e.code, "sdk_upgrade_required")
            self.assertEqual(e.latest, "0.10.0")
            self.assertEqual(e.min_supported, "0.9.4")
            self.assertEqual(e.upgrade["pip"], "pip install -U poascan")
            self.assertEqual(len(hits), 1)   # a 426 is never retried
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
