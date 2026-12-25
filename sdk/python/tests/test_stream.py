import io
import json
import os
import sys
import threading
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poascan  # noqa: E402
from poascan import SwapClient, ResponseTooLarge, RedirectRefused, RetryAfterTooLong, PoascanError, Unauthorized, FillTimeout, judge_fill, parse_sse, STREAMS  # noqa: E402
from test_hardening import Resp, FakeOpener, hdrs  # noqa: E402

ID = "ab" * 32
SSE = {"Content-Type": "text/event-stream"}


def ev(event, data, ident=None):
    return (f"id: {ident}\n" if ident is not None else "") + f"event: {event}\ndata: {json.dumps(data)}\n\n"


def swap(fn, **kw):
    c = SwapClient(**kw)
    c._opener = FakeOpener(fn)
    c.slept = []
    c._sleep = c.slept.append
    return c


def sse(text):
    return (200, text.encode(), SSE)


def js(obj, status=200, headers=None):
    return (status, obj, headers or {})


def W(**o):
    return {"watch": {"offer_id": ID, "state_key": "k1", **o}}


def take(it, n):
    out = []
    for e in it:
        out.append(e)
        if len(out) >= n:
            break
    it.close()
    return out


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def wclient(fn, clk, **kw):
    c = SwapClient(**kw)
    c._opener = FakeOpener(fn)
    c._sleep = clk.sleep
    return c


class ParseTests(unittest.TestCase):
    def test_parse(self):
        raw = io.BytesIO(b": hi\r\nid: 7\r\nevent: fill\r\ndata: {\"a\":1}\r\ndata: x\r\n\r\ndata: y\n\n")
        self.assertEqual(list(parse_sse(raw)), [("fill", "7", '{"a":1}\nx', None), ("message", "7", "y", None)])

    def test_too_large(self):
        with self.assertRaises(ResponseTooLarge):
            list(parse_sse(io.BytesIO(b"data: " + b"x" * 5000 + b"\n\n"), 1000))
        with self.assertRaises(ResponseTooLarge):
            list(parse_sse(io.BytesIO((b"data: " + b"x" * 100 + b"\n") * 20), 1000))


class StreamTests(unittest.TestCase):
    def test_names_query_headers_json_and_heartbeats(self):
        c = swap(lambda n, req: sse("retry: 5000\n\n" + ev("snapshot", {"v": 3}, 3) + "event: hb\ndata: {}\n\n" + ev("fill", {"x": 1})), base_url="https://poaswap.io/api/v1")
        out = take(c.stream("fills", pair="SOL-solana", max_reconnects=0), 2)
        self.assertEqual([e["event"] for e in out], ["snapshot", "fill"])
        self.assertEqual(out[0]["data"], {"v": 3})
        self.assertEqual(out[0]["id"], "3")
        req = c._opener.calls[0]
        self.assertEqual(req.full_url, "https://poaswap.io/api/v1/fills/stream?pair=SOL-solana")
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Accept"), "text/event-stream")
        self.assertIsNone(req.data)

    def test_stream_headers_stay_browser_safe_and_payout_state_helper(self):
        c = swap(lambda n, req: sse(ev("snapshot", {"v": 3}, 3)), base_url="https://poaswap.io/api/v1")
        take(c.stream("book", max_reconnects=0, last_event_id="3"), 1)
        names = sorted(k.lower() for k, _ in c._opener.calls[0].header_items() if k.lower() != "user-agent")
        self.assertEqual(names, ["accept", "last-event-id"])
        self.assertRegex(c.user_agent, r"^poascan-sdk/\d+\.\d+\.\d+ poascan-python/\d+\.\d+\.\d+ \(\+https://github\.com/jakegallen/poascan")
        import poascan as P
        self.assertEqual(P.PAYOUT_STATES, ("verified", "unverified", "unknown"))
        for x, want in [({"state": "verified"}, "verified"), ({"state": "unverified"}, "unverified"), ({"state": "VERIFIED"}, "unknown"), ({"state": "new"}, "unknown"),
                        ({}, "unknown"), (None, "unknown"), ("verified", "unknown")]:
            self.assertEqual(P.payout_state_of(x), want)

    def test_bad_arguments(self):
        c = swap(lambda n, req: sse(""))
        with self.assertRaises(ValueError):
            c.stream("nope")
        with self.assertRaises(ValueError):
            c.stream("track")
        with self.assertRaises(ValueError):
            c.stream("agent")
        with self.assertRaises(ValueError):
            c.stream("agent", page="tok")
        with self.assertRaises(ValueError):
            list(poascan.sse_stream(c, "/stream", {"token": "x"}))
        self.assertEqual(sorted(STREAMS), ["agent", "book", "fills", "track"])

    def test_reconnect_backoff_cap_and_last_event_id(self):
        delays = []
        c = swap(lambda n, req: sse(ev("a", 1, 9)) if n == 1 else sse("") if n <= 4 else sse(ev("z", 2)))
        out = take(c.stream("book", base_backoff=1.0, max_backoff=3.0, rand=lambda: 1.0, on_reconnect=lambda i: delays.append(i["delay"])), 2)
        self.assertEqual([e["event"] for e in out], ["a", "z"])
        self.assertEqual(delays, [1.0, 2.0, 3.0, 3.0])
        self.assertEqual(c.slept, [1.0, 2.0, 3.0, 3.0])
        self.assertEqual(c._opener.calls[1].get_header("Last-event-id"), "9")
        self.assertIsNone(c._opener.calls[0].get_header("Last-event-id"))

    def test_jitter_range(self):
        d = []
        c = swap(lambda n, req: sse("") if n < 3 else sse(ev("a", 1)))
        take(c.stream("book", rand=lambda: 0.0, on_reconnect=lambda i: d.append(i["delay"])), 1)
        self.assertEqual(d, [0.5, 1.0])

    def test_max_reconnects(self):
        c = swap(lambda n, req: sse(""))
        with self.assertRaisesRegex(PoascanError, "max_reconnects"):
            list(c.stream("book", max_reconnects=2))

    def test_message_cap_does_not_reconnect(self):
        c = swap(lambda n, req: sse("event: big\ndata: " + "x" * 5000 + "\n\n"))
        with self.assertRaises(ResponseTooLarge):
            list(c.stream("book", max_message_bytes=1000))
        self.assertEqual(len(c._opener.calls), 1)

    def test_redirect_4xx_and_long_retry_after(self):
        err = lambda code, body, h=None: urllib.error.HTTPError("https://x", code, "e", hdrs({"Content-Type": "application/json", **(h or {})}), io.BytesIO(json.dumps(body).encode()))

        class Op:
            def __init__(s, e): s.e, s.calls = e, []
            def open(s, req, timeout=None): s.calls.append(req); raise s.e
        for exc, cls in ((err(302, {}, {"Location": "https://evil.example/"}), RedirectRefused), (err(429, {}, {"Retry-After": "900"}), RetryAfterTooLong), (err(400, {"error": "no"}), PoascanError)):
            c = SwapClient()
            c._opener = Op(exc)
            c._sleep = lambda s: None
            with self.assertRaises(cls):
                list(c.stream("book"))

    def test_short_retry_after_waits_then_reconnects(self):
        d = []

        def fn(n, req):
            if n == 1:
                return (429, {"error": "slow"}, {"Retry-After": "7"})
            return sse(ev("a", 1))
        c = swap(fn)
        out = take(c.stream("book", rand=lambda: 0.0, on_reconnect=lambda i: d.append(i["delay"])), 1)
        self.assertEqual(len(out), 1)
        self.assertEqual(d, [7.0])

    def test_not_an_event_stream(self):
        c = swap(lambda n, req: js({"ok": 1}))
        with self.assertRaisesRegex(PoascanError, "event stream"):
            list(c.stream("book"))

    def test_stop_event_ends_it(self):
        stop = threading.Event()
        c = swap(lambda n, req: sse(ev("a", 1) + ev("b", 2)))
        got = []
        for e in c.stream("book", stop=stop):
            got.append(e)
            stop.set()
        self.assertEqual(len(got), 1)
        stop2 = threading.Event()
        stop2.set()
        c2 = swap(lambda n, req: sse(ev("a", 1)))
        self.assertEqual(list(c2.stream("book", stop=stop2)), [])
        self.assertEqual(len(c2._opener.calls), 0)

    def test_track_stops_at_terminal_and_end(self):
        c = swap(lambda n, req: sse(ev("stage", {"terminal": False}) + ev("stage", {"terminal": True}) + ev("stage", {"never": 1})))
        self.assertEqual(len(list(c.stream("track", offer=ID))), 2)
        self.assertIn("/track/stream?offer=ab", c._opener.calls[0].full_url)
        c2 = swap(lambda n, req: sse("event: end\ndata: {}\n\n"))
        self.assertEqual(len(list(c2.stream("fills"))), 1)
        self.assertEqual(len(c2._opener.calls), 1)

    def test_closing_the_generator_closes_the_response(self):
        closed = []
        c = swap(lambda n, req: sse(ev("a", 1) + ev("b", 2)))
        orig = c._opener.open

        def op(req, timeout=None):
            r = orig(req, timeout)
            r.close = lambda: closed.append(1)
            return r
        c._opener.open = op
        take(c.stream("book"), 1)
        self.assertTrue(closed)


class JudgeTests(unittest.TestCase):
    def test_only_filled_plus_verified_is_done(self):
        f = W(stage="filled", filled=True)
        self.assertTrue(judge_fill({**f, "payout": {"state": "verified"}})["done"])
        self.assertFalse(judge_fill({**f, "payout": {"state": "unknown"}})["done"])
        self.assertEqual(judge_fill({**f, "payout": {"state": "unverified"}})["outcome"], "waiting")
        self.assertFalse(judge_fill(f)["done"])
        self.assertFalse(judge_fill({**W(stage="offered", filled=False), "payout": {"state": "verified"}})["done"])
        self.assertEqual(judge_fill(W(stage="expired", filled=False))["outcome"], "expired")
        self.assertEqual(judge_fill(W(stage="cancelled"))["outcome"], "failed")
        self.assertEqual(judge_fill(None)["outcome"], "waiting")


class WatchTests(unittest.TestCase):
    def test_polls_until_verified_with_gaps(self):
        clk, starts = Clock(), []

        def fn(n, req):
            starts.append(clk.now())
            if n == 1:
                return js(W(stage="offered", filled=False))
            if n == 2:
                self.assertIn("since=k1", req.full_url)
                self.assertIn("wait=20", req.full_url)
                return js({**W(stage="filled", filled=True, state_key="k2"), "payout": {"state": "unknown"}})
            return js({**W(stage="filled", filled=True, state_key="k3"), "payout": {"state": "verified"}})
        r = wclient(fn, clk).watch_fill(ID, use_stream=False, now=clk.now, rand=lambda: 0.0)
        self.assertTrue(r.done)
        self.assertEqual(r.outcome, "verified")
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b - a, 3.0)

    def test_unknown_never_counts_and_timeout_says_not_done(self):
        clk = Clock()
        c = wclient(lambda n, req: js({**W(stage="filled", filled=True), "payout": {"state": "unknown"}}), clk)
        r = c.watch_fill(ID, use_stream=False, now=clk.now, timeout=60, rand=lambda: 0.0)
        self.assertFalse(r.done)
        self.assertEqual((r.outcome, r.filled, r.payout_state), ("timeout", True, "unknown"))
        self.assertIn("not done", r.reason)
        with self.assertRaises(FillTimeout) as cm:
            c.watch_fill(ID, use_stream=False, now=clk.now, timeout=20, throw_on_timeout=True)
        self.assertFalse(cm.exception.result.done)

    def test_gentle_polling(self):
        clk, n = Clock(), {"n": 0}

        def fn(i, req):
            n["n"] += 1
            return js(W(stage="offered", filled=False))
        r = wclient(fn, clk).watch_fill(ID, use_stream=False, now=clk.now, timeout=60, rand=lambda: 0.0)
        self.assertEqual(r.outcome, "timeout")
        self.assertLessEqual(n["n"], 21)

    def test_failed_404_and_error_backoff(self):
        clk = Clock()
        r = wclient(lambda n, req: js(W(stage="cancelled", filled=False)), clk).watch_fill(ID, use_stream=False, now=clk.now)
        self.assertEqual((r.outcome, r.done), ("failed", False))
        clk2, starts = Clock(), []

        def fn(n, req):
            starts.append(clk2.now())
            if n == 1:
                return js({"found": False, "error": "nope"}, 404)
            if n <= 3:
                return js({"error": "busy"}, 503, {"Retry-After": "1"})
            return js({**W(stage="filled", filled=True), "payout": {"state": "verified"}})
        r2 = wclient(fn, clk2, max_retries=0).watch_fill(ID, use_stream=False, now=clk2.now, rand=lambda: 1.0)
        self.assertTrue(r2.done)
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertTrue(gaps[2] > gaps[1] >= 3.0, gaps)

    def test_400_is_an_error_and_bad_id_refused(self):
        clk = Clock()
        c = wclient(lambda n, req: js({"error": "bad"}, 400), clk)
        with self.assertRaises(PoascanError):
            c.watch_fill(ID, use_stream=False, now=clk.now)
        with self.assertRaises(ValueError):
            c.watch_fill("../x")
        self.assertEqual(len(c._opener.calls), 1)

    def test_stream_first_then_verified(self):
        clk, urls = Clock(), []

        def fn(n, req):
            urls.append(req.full_url)
            if "/track/stream" in req.full_url:
                return sse(ev("stage", {"stage": "open", "terminal": False}) + ev("stage", {"stage": "filled", "terminal": True}))
            reads = len([u for u in urls if "/watch/" in u])
            return js(W(stage="offered", filled=False) if reads < 3 else {**W(stage="filled", filled=True), "payout": {"state": "verified"}})
        r = wclient(fn, clk).watch_fill(ID, now=clk.now, rand=lambda: 0.0)
        self.assertTrue(r.done)
        self.assertTrue(any(u.split("?")[0].endswith("/track/stream") for u in urls))

    def test_falls_back_to_polling(self):
        clk, reads = Clock(), {"n": 0}

        def fn(n, req):
            if "/track/stream" in req.full_url:
                return js({"error": "x"}, 429, {"Retry-After": "600"})
            reads["n"] += 1
            return js(W(stage="offered", filled=False) if reads["n"] < 2 else {**W(stage="filled", filled=True), "payout": {"state": "verified"}})
        self.assertTrue(wclient(fn, clk).watch_fill(ID, now=clk.now, rand=lambda: 0.0).done)

    def test_read_only(self):
        clk = Clock()
        c = wclient(lambda n, req: sse("event: end\ndata: {}\n\n") if "/stream" in req.full_url else js(W(stage="offered", filled=False)), clk)
        c.watch_fill(ID, now=clk.now, timeout=8, rand=lambda: 0.0)
        for req in c._opener.calls:
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)


class SpecTests(unittest.TestCase):
    def test_pinned_spec_and_models(self):
        from poascan import _swap_models as M
        self.assertEqual(SwapClient.SPEC_VERSION, "1.1.25")
        for name in ("Book", "BookLevel", "BookPair", "BookPayout", "Quote", "QuotePair", "QuoteOffer", "QuoteError"):
            self.assertTrue(hasattr(M, name), name)
        self.assertIn("bids", M.BookPair.__annotations__)
        self.assertIn("route=best", SwapClient.quote.__doc__)
        c = swap(lambda n, req: js({"quote_id": "q"}))
        c.quote(route="best", usd=5)
        self.assertTrue(c._opener.calls[0].full_url.endswith("?route=best&usd=5"))



    def test_last_event_id_only_on_book_and_agent(self):
        c = swap(lambda n, req: sse(ev("fills", {"fills": []}, 12) if n == 1 else ev("fill", {"x": 1})))
        take(c.stream("fills"), 2)
        self.assertIsNone(c._opener.calls[0].get_header("Last-event-id"))
        self.assertIsNone(c._opener.calls[1].get_header("Last-event-id"))
        c2 = swap(lambda n, req: sse(ev("stage", {"terminal": False}, "should-not") if n == 1 else ev("stage", {"terminal": True})))
        list(c2.stream("track", offer=ID))
        for req in c2._opener.calls:
            self.assertIsNone(req.get_header("Last-event-id"))
        c3 = swap(lambda n, req: sse(ev("snapshot", {"v": 7}, 7) if n == 1 else ev("book", {"v": 8}, 8)))
        take(c3.stream("book"), 2)
        self.assertEqual(c3._opener.calls[1].get_header("Last-event-id"), "7")

    def test_agent_auth_header_and_401(self):
        c = swap(lambda n, req: sse(ev("state", {"stage": "setup"})), base_url="https://poaswap.io/api/v1")
        out = take(c.stream("agent", token="page-tok"), 1)
        self.assertEqual(out[0]["event"], "state")
        req = c._opener.calls[0]
        self.assertEqual(req.full_url, "https://poaswap.io/api/v1/agent/stream")
        self.assertEqual(req.get_header("Authorization"), "Bearer page-tok")
        self.assertNotIn("page=", req.full_url)
        c2 = swap(lambda n, req: sse(ev("state", {})))
        take(c2.stream("agent", token="Bearer abc"), 1)
        self.assertEqual(c2._opener.calls[0].get_header("Authorization"), "Bearer abc")
        c3 = swap(lambda n, req: js({"error": "bad token"}, 401))
        with self.assertRaises(Unauthorized) as cm:
            list(c3.stream("agent", token="nope"))
        self.assertEqual(cm.exception.status, 401)
        self.assertEqual(len(c3._opener.calls), 1)
        c4 = swap(lambda n, req: sse(ev("message", {"t": 1}, "m1") if n == 1 else ev("message", {"t": 2}, "m2")))
        take(c4.stream("agent", token="t"), 2)
        self.assertEqual(c4._opener.calls[1].get_header("Last-event-id"), "m1")
        self.assertEqual(c4._opener.calls[1].get_header("Authorization"), "Bearer t")


class PayoutSourceTests(unittest.TestCase):
    def test_judge_from_status_watch_and_track(self):
        self.assertTrue(judge_fill({"state": "filled", "payout": {"state": "verified"}})["done"])
        self.assertFalse(judge_fill({"state": "filled", "payout": {"state": "unverified"}})["done"])
        self.assertFalse(judge_fill({"state": "filled", "payout": None})["done"])
        self.assertTrue(judge_fill({"watch": {"stage": "filled", "filled": True, "payout": {"state": "verified"}}})["done"])
        self.assertTrue(judge_fill({"stage": "filled", "filled": True, "payout": {"state": "verified"}})["done"])
        self.assertEqual(judge_fill({"stage": "filled", "filled": True, "payout": {"state": "unknown"}})["outcome"], "waiting")

    def test_watch_fill_from_track_and_status(self):
        clk = Clock()
        c = wclient(lambda n, req: sse(ev("stage", {"stage": "filled", "filled": True, "terminal": True, "payout": {"state": "verified"}})) if "/track/stream" in req.full_url else js(W(stage="offered", filled=False)), clk)
        r = c.watch_fill(ID, now=clk.now, rand=lambda: 0.0)
        self.assertTrue(r.done)
        self.assertEqual(r.payout_state, "verified")
        clk2 = Clock()
        def fn(n, req):
            if "/track/stream" in req.full_url:
                return js({"error": "no"}, 429, {"Retry-After": "600"})
            if "/status/" in req.full_url:
                return js({"state": "filled", "payout": {"state": "verified"}})
            return js(W(stage="filled", filled=True))
        r2 = wclient(fn, clk2).watch_fill(ID, now=clk2.now, rand=lambda: 0.0)
        self.assertTrue(r2.done)
        self.assertEqual(r2.payout_state, "verified")


class LiveSmoke(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("SDK_LIVE") == "1", "set SDK_LIVE=1 for the read only live smoke test")
    def test_live(self):
        c = SwapClient()
        book = c.book()
        self.assertTrue(book["pairs"])
        for p in book["pairs"]:
            self.assertEqual(p.get("bids") or [], [])
        c.quote(route="best", poa=1000)
        stop = threading.Event()
        t = threading.Timer(15, stop.set); t.daemon = True; t.start()
        first = next(iter(c.stream("book", stop=stop, max_reconnects=1)))
        self.assertTrue(first["event"])
        fills = c.fills().get("fills") or []
        if fills:
            r = c.watch_fill(fills[0]["offer_id"], timeout=20)
            if r.filled and r.payout_state == "verified":
                self.assertTrue(r.done)
            else:
                self.assertFalse(r.done)
                self.assertEqual(r.outcome, "timeout")


if __name__ == "__main__":
    unittest.main()
