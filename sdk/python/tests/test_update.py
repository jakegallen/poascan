import io
import json
import os
import sys
import threading
import unittest
from http.client import HTTPMessage
from io import BytesIO

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import update as U  # noqa: E402
from poascan.client import VERSION  # noqa: E402


class _Resp:
    def __init__(self, body, status=200, headers=None):
        self.status = status
        self.code = status
        raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        self._raw = raw
        self.headers = HTTPMessage()
        self.headers["Content-Type"] = "application/json"
        for k, v in (headers or {}).items():
            self.headers[k] = v
        if "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(raw))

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


class UpdateTests(unittest.TestCase):
    def test_is_newer_release_semver(self):
        self.assertTrue(U.is_newer_release("0.4.2", "0.4.1"))
        self.assertTrue(U.is_newer_release("0.5.0", "0.4.9"))
        self.assertTrue(U.is_newer_release("1.0.0", "0.9.9"))
        self.assertFalse(U.is_newer_release("0.4.1", "0.4.1"))
        self.assertFalse(U.is_newer_release("0.4.0", "0.4.1"))
        self.assertFalse(U.is_newer_release("0.4.2-beta", "0.4.1"))
        self.assertFalse(U.is_newer_release("0.4.2-rc.1", "0.4.1"))
        self.assertFalse(U.is_newer_release("0.4.1-beta.2", "0.4.1-beta.1"))
        self.assertTrue(U.is_newer_release("0.4.1", "0.4.1-beta.1"))
        self.assertFalse(U.is_newer_release("latest", "0.4.1"))
        self.assertFalse(U.is_newer_release("", "0.4.1"))
        self.assertFalse(U.is_newer_release("1", "0.4.1"))
        self.assertEqual(U.parse_semver("0.4.1+build")[2], 1)

    def test_notice_line(self):
        self.assertEqual(U.update_notice("0.5.0", "0.4.1"),
                         "poascan sdk: new version 0.5.0 available (you have 0.4.1). Update: pip install -U poascan")
        self.assertEqual(U.update_notice("0.5.0", "0.4.1", "js"),
                         "poascan sdk: new version 0.5.0 available (you have 0.4.1). Update: npm i @poascan/sdk@latest")

    def test_opt_out_ci_and_runners(self):
        self.assertTrue(U.is_update_check_disabled({}, False))
        self.assertTrue(U.is_update_check_disabled({"POASCAN_NO_UPDATE_CHECK": "1"}, True))
        self.assertTrue(U.is_update_check_disabled({"CI": "true"}, True))
        self.assertTrue(U.is_update_check_disabled({"NODE_ENV": "test"}, True))
        self.assertTrue(U.is_update_check_disabled({"PYTEST_CURRENT_TEST": "t"}, True))
        self.assertFalse(U.is_update_check_disabled({"CI": "0", "NODE_ENV": "production"}, True, check_runner=False))
        self.assertTrue(U.is_update_check_disabled(check_runner=True))  # this file is running under unittest

    def test_prints_for_newer_and_quiet_otherwise(self):
        calls = []

        def urlopen(req, timeout=None):
            calls.append((req.full_url, req.get_header("Accept"), timeout, req.get_method()))
            self.assertEqual(req.full_url, "https://poascan.io/api/v1")
            return _Resp({"sdk": {"version": "0.5.0"}})

        out, cache = [], Mem()
        got = U.check_for_update("0.4.1", urlopen=urlopen, print=out.append, read_cache=cache.read, write_cache=cache.write, env={}, now=1_700_000_000)
        self.assertEqual(got, "0.5.0")
        self.assertEqual(out, [U.update_notice("0.5.0", "0.4.1")])
        self.assertEqual(len(calls), 1)

        for current, version in (("0.4.1", "0.4.1"), ("0.4.1", "0.4.0"), ("0.4.1", "0.4.2-beta"), ("0.4.1", "not-a-version")):
            lines, c, n = [], Mem(), []

            def u(req, timeout=None, version=version, n=n):
                n.append(1)
                return _Resp({"sdk": {"version": version}})

            self.assertIsNone(U.check_for_update(current, urlopen=u, print=lines.append, read_cache=c.read, write_cache=c.write, env={}, now=1))
            self.assertEqual(lines, [])

    def test_cache_ttl(self):
        n, cache, lines = [], Mem(), []

        def urlopen(req, timeout=None):
            n.append(1)
            return _Resp({"sdk": {"version": "0.9.0"}})

        t0 = 1_700_000_000
        U.check_for_update("0.4.1", urlopen=urlopen, print=lines.append, read_cache=cache.read, write_cache=cache.write, env={}, now=t0)
        U.check_for_update("0.4.1", urlopen=urlopen, print=lines.append, read_cache=cache.read, write_cache=cache.write, env={}, now=t0 + 60)
        self.assertEqual(len(n), 1)
        self.assertEqual(len(lines), 2)
        U.check_for_update("0.4.1", urlopen=urlopen, print=lines.append, read_cache=cache.read, write_cache=cache.write, env={}, now=t0 + 25 * 60 * 60)
        self.assertEqual(len(n), 2)

    def test_failures_are_silent(self):
        def redirect(req, timeout=None):
            raise urllib_error("https://poascan.io/api/v1", 302, "redirect refused")

        def busy(req, timeout=None):
            return _Resp({"error": "busy"}, 503, {"Retry-After": "3600"})

        def huge(req, timeout=None):
            return _Resp(b"x" * 300_000, 200, {"Content-Length": "300000"})

        def boom(req, timeout=None):
            raise OSError("network")

        # 503: fetch_latest sees non-200 and raises, swallowed
        for fn in (redirect, busy, huge, boom):
            lines, cache = [], Mem()
            self.assertIsNone(U.check_for_update("0.4.1", urlopen=fn, print=lines.append, read_cache=cache.read, write_cache=cache.write, env={}, now=1))
            self.assertEqual(lines, [])

    def test_schedule_once_and_opt_out(self):
        U.reset_update_check()
        n = []

        def urlopen(req, timeout=None):
            n.append(1)
            return _Resp({"sdk": {"version": VERSION}})

        cache = Mem()
        self.assertIsNone(U.schedule_update_check(VERSION, update_check=False, urlopen=urlopen, read_cache=cache.read, write_cache=cache.write, env={}))
        self.assertIsNone(U.schedule_update_check(VERSION, urlopen=urlopen, read_cache=cache.read, write_cache=cache.write, env={"CI": "true"}))
        # Force past the test-runner skip by passing an env that does not look like CI, and a private flag.
        # schedule still skips because this file is running under unittest (argv). Reset and call check_for_update instead.
        done = threading.Event()
        U.check_for_update(VERSION, urlopen=urlopen, print=lambda l: None, read_cache=cache.read, write_cache=cache.write, env={}, now=1)
        self.assertEqual(len(n), 1)
        U.reset_update_check()


def urllib_error(url, code, msg):
    import urllib.error
    return urllib.error.HTTPError(url, code, msg, HTTPMessage(), BytesIO())


if __name__ == "__main__":
    unittest.main()
