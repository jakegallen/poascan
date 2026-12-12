import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from poascan import (maker_events_request, parse_maker_events, parse_maker_event, next_cursor, is_maker_event,  # noqa: E402
                     is_listing_terminal, MAKER_EVENT_TYPES, MAKER_EVENT_TERMINAL, MAKER_EVENTS_PATH, MAKER_EVENTS_STREAM_PATH)

# A poll reply as POASwap WS6 (poaswap#207) serves it: events oldest first, a cursor, the lead time and the event type list.
POLL_BODY = {
    "events": [
        {"id": 7, "event": "listing_partial", "offer": "ofr_a", "ts": 1700000000, "at": "2023-11-14T22:13:20Z",
         "listing": {"poa": "100.000000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.5", "to": "5xTo"}, "expires_ts": 1700086400}},
        {"id": 8, "event": "listing_filled", "offer": "ofr_a", "ts": 1700000100, "at": "2023-11-14T22:15:00Z",
         "listing": {"poa": "100.000000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.5", "to": "5xTo"}, "expires_ts": 1700086400}},
        {"id": 9, "event": "relist_ready", "offer": "ofr_b", "ts": 1700000200, "at": "2023-11-14T22:16:40Z",
         "listing": {"poa": "50.000000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.25", "to": "5xTo"}, "expires_ts": 1700000000},
         "relist": {"poa": "50.000000", "want": {"chain": "solana", "asset": "SOL", "amount": "0.25", "to": "5xTo"}, "note": "A relist draft is available."}},
    ],
    "cursor": 9,
    "lead_s": 3600,
    "event_types": list(MAKER_EVENT_TYPES),
}


class RequestTests(unittest.TestCase):
    def test_poll_request_shape(self):
        req = maker_events_request(since=9)
        self.assertEqual(req, {"method": "GET", "path": MAKER_EVENTS_PATH, "query": {"since": 9}})

    def test_stream_request_shape(self):
        req = maker_events_request(stream=True)
        self.assertEqual(req, {"method": "GET", "path": MAKER_EVENTS_STREAM_PATH, "query": {}})

    def test_since_defaults_and_coerces(self):
        self.assertEqual(maker_events_request()["query"]["since"], 0)
        self.assertEqual(maker_events_request(since="12")["query"]["since"], 12)
        self.assertEqual(maker_events_request(since=True)["query"]["since"], 0)   # bool is not a cursor

    def test_request_is_pure_no_secret(self):
        # the request names only a method, path and query; it never carries a key, token or session
        req = maker_events_request(since=3)
        self.assertNotIn("headers", req)
        self.assertEqual(set(req), {"method", "path", "query"})


class ParseTests(unittest.TestCase):
    def test_parse_poll_body(self):
        p = parse_maker_events(POLL_BODY)
        self.assertEqual([e["event"] for e in p["events"]], ["listing_partial", "listing_filled", "relist_ready"])
        self.assertEqual(p["cursor"], 9)
        self.assertEqual(p["lead_s"], 3600)
        self.assertEqual(p["event_types"], list(MAKER_EVENT_TYPES))

    def test_money_stays_string_ids_int(self):
        e = parse_maker_event(POLL_BODY["events"][0])
        self.assertEqual(e["listing"]["poa"], "100.000000")
        self.assertIsInstance(e["listing"]["poa"], str)
        self.assertEqual(e["listing"]["want"]["amount"], "0.5")
        self.assertIsInstance(e["listing"]["want"]["amount"], str)
        self.assertEqual(e["id"], 7)
        self.assertIsInstance(e["id"], int)
        self.assertEqual(e["listing"]["expires_ts"], 1700086400)

    def test_relist_only_on_relist_ready(self):
        partial = parse_maker_event(POLL_BODY["events"][0])
        relist = parse_maker_event(POLL_BODY["events"][2])
        self.assertNotIn("relist", partial)
        self.assertEqual(relist["relist"]["note"], "A relist draft is available.")

    def test_number_poa_is_stringified_not_floated(self):
        # a server that sends an integer poa still reads back as an exact string, never a float
        e = parse_maker_event({"id": 1, "event": "listing_filled", "offer": "o", "listing": {"poa": 100, "want": {"amount": 5}}})
        self.assertEqual(e["listing"]["poa"], "100")
        self.assertEqual(e["listing"]["want"]["amount"], "5")

    def test_defensive_on_garbage(self):
        for bad in (None, 42, "nope", [], {"events": "nope"}):
            p = parse_maker_events(bad)
            self.assertEqual(p["events"], [])
            self.assertEqual(p["cursor"], 0)

    def test_cursor_derived_when_absent(self):
        p = parse_maker_events({"events": [{"id": 3, "event": "listing_expiring"}, {"id": 5, "event": "listing_expired"}]})
        self.assertEqual(p["cursor"], 5)

    def test_sse_snapshot_frame_reads_like_poll(self):
        # the SSE snapshot/event frame data carries the same shape as the poll reply
        p = parse_maker_events(POLL_BODY)
        self.assertEqual(p["cursor"], 9)
        # a ping frame carries no events and keeps the cursor out of events
        ping = parse_maker_events({"v": 9})
        self.assertEqual(ping["events"], [])


class HelperTests(unittest.TestCase):
    def test_is_maker_event(self):
        self.assertTrue(is_maker_event("listing_filled"))
        self.assertFalse(is_maker_event("nope"))
        self.assertFalse(is_maker_event(None))

    def test_terminal(self):
        self.assertTrue(is_listing_terminal("listing_filled"))
        self.assertTrue(is_listing_terminal("listing_expired"))
        self.assertFalse(is_listing_terminal("relist_ready"))   # a draft hint, not terminal
        self.assertEqual(set(MAKER_EVENT_TERMINAL), {"listing_filled", "listing_expired"})

    def test_next_cursor(self):
        self.assertEqual(next_cursor(parse_maker_events(POLL_BODY), 0), 9)
        self.assertEqual(next_cursor(parse_maker_events({"v": 1}), 4), 0)   # body had no cursor and no events -> its own 0
        self.assertEqual(next_cursor("garbage", 4), 4)                      # not a parsed body -> fall back to last since


if __name__ == "__main__":
    unittest.main()
