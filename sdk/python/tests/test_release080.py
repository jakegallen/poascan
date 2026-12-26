"""0.8.0: swap take history and maker records. Read only. Offline."""
import unittest

import poascan
from poascan import errors as E
from poascan.takes import MakerRecords, swap_takes, parse_maker_record, rate_label, list_swaps

ADDR = "poa1" + "A" * 32
BODY = {"address": ADDR, "release_rate_10c": 0.5, "released": 3, "lapsed_unsigned": 3, "resolved": 6, "other": 0, "unreceipted_offers": 2,
        "released_all_time": 9, "window_epochs": [172, 181], "by_origin": {"hosted": {"released": 3, "lapsed_unsigned": 3, "other": 0}, "sc": {"released": 0, "lapsed_unsigned": 0, "other": 0}},
        "as_of": "2026-12-09T14:00:00Z", "read_at": "2026-12-09T14:00:05Z", "stale": False}


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


class FakeScan:
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def request(self, method, path, query=None, **kw):
        self.calls.append((method, path, query))
        v = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(v, Exception):
            raise v
        return v


def busy(ra=30):
    return E.Unavailable("busy", 503, None, ra, {}, False)


class Release080(unittest.TestCase):
    def test_version_and_exports(self):
        self.assertEqual(poascan.__version__, "0.10.3")
        for n in ("swap_takes", "parse_maker_record", "MakerRecords", "rate_label", "list_swaps"):
            self.assertTrue(hasattr(poascan, n), n)
        c = poascan.Client(update_check=False)
        self.assertTrue(callable(c.scan.get_maker_record) and callable(c.scan.list_swaps) and callable(c.get_maker_record))

    def test_swap_takes_missing_is_unknown(self):
        t = swap_takes({"offer_id": "x"})
        self.assertFalse(t["known"])
        self.assertIsNone(t["registered"])
        self.assertIsNone(t["take_path"])

    def test_swap_takes_counts_and_path(self):
        t = swap_takes({"takes": {"registered": 2, "released": 1, "lapsed_unsigned": 0, "other": 0, "pending": 1, "last_take_ts": 1796000000}, "take_path": "self_custody"})
        self.assertEqual((t["known"], t["registered"], t["pending"], t["last_take_ts"], t["take_path"]), (True, 2, 1, 1796000000, "self_custody"))
        z = swap_takes({"takes": {"registered": 0, "last_take_ts": None}, "take_path": "bogus"})
        self.assertEqual((z["registered"], z["released"], z["last_take_ts"], z["take_path"]), (0, None, None, None))

    def test_rate_label(self):
        self.assertEqual(rate_label(None), "No resolved takes")
        self.assertEqual(rate_label(0), "0%")
        self.assertEqual(rate_label(0.835), "84%")
        self.assertEqual(rate_label(83), "83%")

    def test_parse_record(self):
        r = parse_maker_record(BODY)
        self.assertEqual((r["rate"], r["rate_label"], r["released"], r["unreceipted_offers"], r["window_epochs"]), (0.5, "50%", 3, 2, [172, 181]))
        self.assertEqual(r["by_origin"]["self_custody"]["released"], 0)
        n = parse_maker_record({"release_rate_10c": None, "released": 0, "resolved": 0})
        self.assertIsNone(n["rate"]); self.assertEqual(n["rate_label"], "No resolved takes")
        self.assertIsNone(parse_maker_record({})["released"])

    def test_cache_and_fresh(self):
        clk, s = Clock(), FakeScan([BODY])
        m = MakerRecords(clock=clk)
        a = m.get(s, ADDR); b = m.get(s, ADDR)
        self.assertEqual(len(s.calls), 1)
        self.assertFalse(a["from_cache"]); self.assertTrue(b["from_cache"])
        clk.t += 301
        m.get(s, ADDR)
        self.assertEqual(len(s.calls), 2)
        m.get(s, ADDR, force=True)
        self.assertEqual(len(s.calls), 3)

    def test_503_serves_last_good_and_waits(self):
        clk, s = Clock(), FakeScan([BODY, busy(45)])
        m = MakerRecords(clock=clk)
        m.get(s, ADDR)
        clk.t += 400
        r = m.get(s, ADDR)
        self.assertTrue(r["stale"]); self.assertEqual(r["retry_after_s"], 45); self.assertEqual(r["released"], 3)
        self.assertEqual(len(s.calls), 2)
        clk.t += 10
        r = m.get(s, ADDR)   # inside the wait: no request
        self.assertTrue(r["stale"]); self.assertEqual(len(s.calls), 2)
        self.assertTrue(30 <= r["retry_after_s"] <= 36)

    def test_503_without_copy_raises_then_waits(self):
        clk, s = Clock(), FakeScan([busy(30)])
        m = MakerRecords(clock=clk)
        with self.assertRaises(E.Unavailable):
            m.get(s, ADDR)
        with self.assertRaises(E.Unavailable):
            m.get(s, ADDR)
        self.assertEqual(len(s.calls), 1)
        clk.t += 31
        s.script = [BODY]
        self.assertEqual(m.get(s, ADDR)["released"], 3)

    def test_hard_errors_propagate(self):
        s = FakeScan([E.BadRequest("no", 400, None, None, {}, False)])
        with self.assertRaises(E.BadRequest):
            MakerRecords(clock=Clock()).get(s, ADDR)
        with self.assertRaises(TypeError):
            MakerRecords().get(s, "nope")

    def test_list_swaps(self):
        s = FakeScan([[{"offer_id": "a", "takes": {"registered": 1}}]])
        rows = list_swaps(s, status="open", offset=20, limit=20)
        self.assertEqual(len(rows), 1)
        self.assertEqual(s.calls[0], ("GET", "/api/v1/swaps", {"status": "open", "offset": 20, "limit": 20}))
        self.assertEqual(list_swaps(FakeScan([{"rows": [1]}])), [1])


if __name__ == "__main__":
    unittest.main()
