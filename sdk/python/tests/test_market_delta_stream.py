"""S10 item 4 (POASwap #219): the live book-deltas SSE reader, GET /book/deltas/stream. Offline: mocked event-stream bodies.

Read only and keyless. Money stays a string (px exact, poa 6-decimal); want_lamports an integer. Nothing here signs or pays."""
import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poascan  # noqa: E402
from poascan import SwapClient, delta_stream_event, BOOK_DELTAS_STREAM_PATH  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402

SSE = {"Content-Type": "text/event-stream"}


def ev(event, data, ident=None):
    return (f"id: {ident}\n" if ident is not None else "") + f"event: {event}\ndata: {json.dumps(data)}\n\n"


def sse(*frames):
    return (200, "".join(frames).encode(), SSE)


def swap(fn, **kw):
    c = SwapClient(**kw)
    c._opener = FakeOpener(fn)
    c.slept = []
    c._sleep = c.slept.append
    return c


def take(it, n):
    out = []
    for e in it:
        out.append(e)
        if len(out) >= n:
            break
    it.close()
    return out


class TestDeltaStreamEvent(unittest.TestCase):
    def test_types_normalized_and_id_parsed(self):
        added = delta_stream_event({"event": "offer_added", "id": "42.1", "data": {"id": "of1", "px": "0.058000", "poa": "1000000.000000", "want_lamports": 57730, "exp": 7, "created": 3}})
        self.assertEqual(added["event"], "offer_added")
        self.assertEqual(added["v"], 42)
        self.assertEqual(added["seq"], 1)
        self.assertEqual(added["type"], "offer_added")
        self.assertIsInstance(added["px"], str)
        self.assertEqual(added["want_lamports"], 57730)

        changed = delta_stream_event({"event": "offer_changed", "id": "43", "data": {"id": "of1", "px": "0.059000"}})
        self.assertEqual(changed["v"], 43)
        self.assertIsNone(changed["seq"])
        self.assertEqual(changed["px"], "0.059000")
        self.assertNotIn("exp", changed)

        removed = delta_stream_event({"event": "offer_removed", "id": "44.2", "data": {"id": "of1", "reason": "taken"}})
        self.assertEqual(removed["reason"], "taken")
        self.assertNotIn("px", removed)

        trade = delta_stream_event({"event": "trade", "id": "45", "data": {"id": "t1", "ts": 9, "poa": "5", "px": "0.05", "self_fill": False}})
        self.assertEqual(trade["event"], "trade")
        self.assertIs(trade["self_fill"], False)
        self.assertIsInstance(trade["px"], str)

        resync = delta_stream_event({"event": "resync", "id": "50", "data": {"v": 50, "pair": "SOL-solana", "asks": [{"id": "a", "px": "0.05", "poa": "1", "want_lamports": 2}], "trades": []}})
        self.assertEqual(resync["event"], "resync")
        self.assertEqual(resync["v"], 50)
        self.assertEqual(resync["snapshot"]["pair"], "SOL-solana")
        self.assertEqual(len(resync["snapshot"]["asks"]), 1)
        self.assertIsInstance(resync["snapshot"]["asks"][0]["px"], str)

        hb = delta_stream_event({"event": "hb", "id": "51"})
        self.assertEqual(hb["event"], "hb")

        bad = delta_stream_event({"event": "offer_added", "id": "", "data": "x"})
        self.assertIsNone(bad["v"])
        self.assertIsNone(bad["seq"])


class TestBookDeltasStream(unittest.TestCase):
    def test_snapshot_then_deltas_hb_hidden_and_callbacks(self):
        seen, resyncs = [], []
        body = sse(
            ev("snapshot", {"v": 10, "pair": "SOL-solana", "asks": [{"id": "a", "px": "0.05", "poa": "1", "want_lamports": 2}], "trades": []}, 10),
            ev("hb", {}),
            ev("offer_added", {"id": "of1", "px": "0.051", "poa": "1000000", "want_lamports": 51000}, 11),
            ev("trade", {"id": "t1", "poa": "5", "px": "0.05"}, 12),
        )
        c = swap(lambda n, req: body)
        evs = take(c.book_deltas_stream(pair="SOL-solana", on_event=lambda e: seen.append(e["event"]), on_resync=lambda s: resyncs.append(s)), 3)
        self.assertEqual([e["event"] for e in evs], ["snapshot", "offer_added", "trade"])
        self.assertEqual(evs[0]["snapshot"]["pair"], "SOL-solana")
        self.assertEqual(evs[1]["want_lamports"], 51000)
        self.assertEqual(len(resyncs), 1)
        self.assertEqual(seen, ["offer_added", "trade"])
        self.assertIn("/book/deltas/stream?pair=SOL-solana", c._opener.calls[0].full_url)
        self.assertEqual(c._opener.calls[0].get_method(), "GET")
        self.assertEqual(c._opener.calls[0].get_header("Accept"), "text/event-stream")

    def test_include_heartbeats(self):
        body = sse(ev("hb", {}), ev("offer_removed", {"id": "of1", "reason": "expired"}, 2))
        c = swap(lambda n, req: body)
        evs = take(c.book_deltas_stream(include_heartbeats=True), 2)
        self.assertEqual([e["event"] for e in evs], ["hb", "offer_removed"])

    def test_reconnect_resumes_with_last_event_id(self):
        def fn(n, req):
            if n == 1:
                return sse(ev("offer_added", {"id": "of1", "px": "0.05", "poa": "1"}, "20.3"))
            return sse(ev("trade", {"id": "t", "poa": "5", "px": "0.05"}, 21))
        c = swap(fn)
        evs = take(c.book_deltas_stream(), 2)
        self.assertEqual([e["event"] for e in evs], ["offer_added", "trade"])
        self.assertEqual(c._opener.calls[1].get_header("Last-event-id"), "20.3")
        self.assertIsNone(c._opener.calls[0].get_header("Last-event-id"))

    def test_404_yields_one_unsupported_and_ends(self):
        c = swap(lambda n, req: (404, {"error": "not found"}))
        evs = list(c.book_deltas_stream())
        self.assertEqual(evs, [{"event": "unsupported", "unsupported": True}])

    def test_falls_back_to_polling_from_last_v(self):
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                if n == 1:
                    return sse(ev("offer_added", {"id": "of1", "px": "0.05", "poa": "1"}, 30))
                return urllib.error.URLError("boom")
            return (200, {"v": 31, "resync": False, "events": [{"type": "offer_changed", "v": 31, "id": "of1", "px": "0.06"}]})
        c = swap(fn)
        evs = take(c.book_deltas_stream(max_reconnects=1, poll_interval=0), 2)
        self.assertEqual([e["event"] for e in evs], ["offer_added", "offer_changed"])
        poll = [x for x in c._opener.calls if "/book/deltas?" in x.full_url]
        self.assertTrue(poll, "a polling read happened")
        self.assertIn("since=30", poll[0].full_url)

    def test_fallback_disabled_reraises(self):
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                return urllib.error.URLError("down")
            return (200, {"v": 0, "events": []})
        c = swap(fn)
        with self.assertRaises(poascan.PoascanError):
            list(c.book_deltas_stream(max_reconnects=0, fallback_to_polling=False))

    def test_poll_interval_clamped_to_one_second(self):
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                return urllib.error.URLError("down")
            return (200, {"v": 40 + n, "events": [{"type": "trade", "v": 40 + n, "id": "t", "poa": "1", "px": "0.05"}]})
        c = swap(fn)
        evs = take(c.book_deltas_stream(max_reconnects=0, poll_interval=0.01), 2)
        self.assertEqual(len(evs), 2)              # two polled trades, one sleep between them
        self.assertIn(1.0, c.slept)                # poll cadence clamped up to 1 s

    def test_retries_sse_after_polls_before_retry(self):
        hits = {"n": 0}
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                hits["n"] += 1
                if hits["n"] == 1:
                    return urllib.error.URLError("down")
                return sse(ev("trade", {"id": "t2", "poa": "5", "px": "0.05"}, 50))
            return (200, {"v": 45, "events": [{"type": "offer_changed", "v": 45, "id": "o", "px": "0.06"}]})
        c = swap(fn)
        evs = take(c.book_deltas_stream(max_reconnects=0, polls_before_retry=1, poll_interval=0), 2)
        self.assertEqual([e["event"] for e in evs], ["offer_changed", "trade"])
        self.assertGreaterEqual(hits["n"], 2)       # the SSE stream was retried after the polling window

    def test_retry_resumes_from_polled_v_not_stale_id(self):
        hits = {"n": 0}
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                hits["n"] += 1
                if hits["n"] == 1:
                    return urllib.error.URLError("down")   # first SSE (resuming from id 30) is lost -> polling fallback
                return sse(ev("trade", {"id": "t2", "poa": "5", "px": "0.05"}, 46))   # the retried stream
            return (200, {"v": 45, "events": [{"type": "offer_changed", "v": 45, "id": "o", "px": "0.06"}]})   # one poll moves last_v to 45
        c = swap(fn)
        evs = take(c.book_deltas_stream(last="30", max_reconnects=0, polls_before_retry=1, poll_interval=0), 2)
        self.assertEqual([e["event"] for e in evs], ["offer_changed", "trade"])
        stream_calls = [x for x in c._opener.calls if "/book/deltas/stream" in x.full_url]
        self.assertGreaterEqual(len(stream_calls), 2)
        self.assertEqual(stream_calls[0].get_header("Last-event-id"), "30")   # first connect resumed from the given id
        self.assertEqual(stream_calls[1].get_header("Last-event-id"), "45")   # retry resumes from the polled v, never the stale 30

    def test_transient_5xx_in_polling_backs_off_and_continues(self):
        polls = {"n": 0}
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                return urllib.error.URLError("down")
            polls["n"] += 1
            if polls["n"] == 1:
                return (503, {"error": "busy"})
            return (200, {"v": 60, "events": [{"type": "trade", "v": 60, "id": "t", "poa": "1", "px": "0.05"}]})
        c = swap(fn, max_retries=0)
        evs = take(c.book_deltas_stream(max_reconnects=0, poll_interval=0), 1)
        self.assertEqual([e["event"] for e in evs], ["trade"])   # recovered on the next poll after the 503 backoff
        self.assertGreaterEqual(polls["n"], 2)

    def test_unwrapped_oserror_in_polling_backs_off_and_continues(self):
        # A read-time OSError _request does not name (eg ssl.SSLError) reaches the polling loop unwrapped, not as a PoascanError.
        # It must back off like a transient 5xx and keep polling, not propagate out of the fallback.
        import ssl
        polls = {"n": 0}
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                return urllib.error.URLError("down")
            polls["n"] += 1
            if polls["n"] == 1:
                return ssl.SSLError("read failed")
            return (200, {"v": 70, "events": [{"type": "trade", "v": 70, "id": "t", "poa": "1", "px": "0.05"}]})
        c = swap(fn, max_retries=0)
        evs = take(c.book_deltas_stream(max_reconnects=0, poll_interval=0), 1)
        self.assertEqual([e["event"] for e in evs], ["trade"])   # recovered on the next poll after the SSLError backoff
        self.assertGreaterEqual(polls["n"], 2)

    def test_non_transient_error_in_polling_propagates(self):
        # 400/404 are "route unsupported", not errors; a 401 is a real non-transient error and must propagate, not back off.
        def fn(n, req):
            if "/book/deltas/stream" in req.full_url:
                return urllib.error.URLError("down")
            return (401, {"error": "no session"})
        c = swap(fn, max_retries=0)
        with self.assertRaises(poascan.PoascanError):
            list(c.book_deltas_stream(max_reconnects=0, poll_interval=0))

    def test_fee_override_refused_before_any_request(self):
        c = swap(lambda n, req: sse())
        with self.assertRaises(ValueError):
            list(c.book_deltas_stream(skip_fee=True))
        self.assertEqual(len(c._opener.calls), 0)

    def test_path_constant(self):
        self.assertEqual(BOOK_DELTAS_STREAM_PATH, "/book/deltas/stream")


if __name__ == "__main__":
    unittest.main()
