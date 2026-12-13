"""S2 scan-sync: read-only POAScan freshness wrappers (fresh health, fast index, price fields) over the re-pinned scan spec.
Offline: a recorded /api/v1/health body and /api/v1/price body, plus inline edge cases. Money stays a string, never a float."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import ScanClient, fresh_health, fast_index, price_fields  # noqa: E402
from test_hardening import client  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


HEALTH, PRICE = fx("f0s2_health"), fx("f0s2_price")


class ScanSync(unittest.TestCase):
    def test_spec_repinned(self):
        self.assertEqual(ScanClient.SPEC_VERSION, "1.26.464")

    def test_fresh_health(self):
        h = fresh_health(HEALTH)
        self.assertEqual(h["state"], "OK")
        self.assertIs(h["ok"], True)
        self.assertIs(h["degraded"], False)
        self.assertEqual(h["chain"], "poa-mainnet-1")
        self.assertEqual(h["txs_indexed"], 4821993)
        self.assertEqual(h["core_not_ok"], [])
        self.assertEqual(h["node"], {"as_of": 1765612345, "stale": False, "warming": False})
        self.assertIs(h["boot"]["warming"], False)
        self.assertEqual(len(h["feeds"]), 3)
        self.assertEqual(h["feeds"][2], {"label": "Close records", "state": "Degraded", "last_ok": 1765611900})
        # fast_index is nested in the health view and matches the standalone wrapper
        self.assertEqual(h["fast_index"], fast_index(HEALTH))

    def test_fresh_health_warming(self):
        warming = dict(HEALTH, state="Warming", ok=False, node_warming=True, boot={"warming": True, "serving_at": 1765600012.4})
        h = fresh_health(warming)
        self.assertEqual(h["state"], "Warming")
        self.assertIs(h["ok"], False)
        self.assertIs(h["node"]["warming"], True)
        self.assertIs(h["boot"]["warming"], True)
        self.assertIsNone(h["boot"]["done_at"])

    def test_fast_index_from_health_and_direct(self):
        fi = fast_index(HEALTH)
        self.assertIs(fi["enabled"], True)
        self.assertEqual(fi["lag_s"], 12)
        self.assertEqual(fi["index_txs"], 4822001)
        self.assertEqual(fi["backfill"]["new_to_archive"], 8)
        self.assertIs(fi["backfill"]["caught_up"], True)
        self.assertEqual(fi["backfill"]["new_by_type"], {"transfer": 6, "answer": 2})
        # passing the fast_index object directly gives the same shape
        self.assertEqual(fast_index(HEALTH["fast_index"]), fi)

    def test_fast_index_absent(self):
        self.assertIsNone(fast_index({"ok": True}))
        self.assertIsNone(fast_index(None))

    def test_price_fields(self):
        p = price_fields(PRICE)
        self.assertIs(p["shown"], True)
        self.assertEqual(p["usd_per_poa"], "0.00412")
        self.assertIsInstance(p["usd_per_poa"], str)
        self.assertEqual(p["usd_per_1m_poa"], "4120")
        self.assertIs(p["thin"], False)
        self.assertEqual(p["sig_figs"], 3)
        self.assertEqual(p["basis"], "median_last_5_fills")
        self.assertEqual(p["thin_below"], {"fills": 5, "volume_usd": "250"})
        self.assertEqual(p["last_fill"], {"usd_per_poa": "0.00419", "ts": 1765609000})

    def test_price_not_shown(self):
        p = price_fields({"shown": False, "usd_per_poa": None, "thin": None, "sig_figs": None})
        self.assertIs(p["shown"], False)
        self.assertIsNone(p["usd_per_poa"])
        self.assertIsNone(p["usd_per_1m_poa"])
        self.assertIsNone(p["thin"])  # tri-state: not reported stays None, never coerced to False

    def test_price_money_never_float(self):
        # the server may send the reference as a JSON number; the SDK carries it as a string, never a float
        p = price_fields({"shown": True, "usd_per_poa": 0.00412, "usd_per_1m_poa": 4120, "thin": True, "sig_figs": 2})
        self.assertIsInstance(p["usd_per_poa"], str)
        self.assertNotIsInstance(p["usd_per_poa"], float)
        self.assertEqual(p["usd_per_1m_poa"], "4120")
        self.assertIs(p["thin"], True)

    def test_price_money_plain_decimal(self):
        # a number-typed live body (floats, last_fill_ts only) must render as plain decimal strings: never exponent
        # form for a small price, never a trailing ".0" for a whole number. Must match the JS side byte-for-byte.
        p = price_fields({"shown": True, "usd_per_poa": 0.000057, "usd_per_1m_poa": 57.0,
                          "thin_below": {"fills": 0, "volume_usd": 100.0}, "last_fill_ts": 1765609000})
        self.assertEqual(p["usd_per_poa"], "0.000057")
        self.assertEqual(p["usd_per_1m_poa"], "57")
        self.assertEqual(p["thin_below"]["volume_usd"], "100")
        self.assertIsNone(p["last_fill"]["usd_per_poa"])
        self.assertEqual(p["last_fill"]["ts"], 1765609000)

    def test_client_methods_route_through(self):
        def fn(n, req):
            p = req.full_url.split("?")[0]
            if p.endswith("/api/v1/health"):
                return 200, HEALTH
            if p.endswith("/api/v1/price"):
                return 200, PRICE
            return 404, {"error": "nope"}
        c = client(fn, cls=ScanClient)
        self.assertEqual(c.fresh_health()["state"], "OK")
        self.assertEqual(c.fast_index()["lag_s"], 12)
        self.assertEqual(c.price_fields()["usd_per_poa"], "0.00412")


if __name__ == "__main__":
    unittest.main()
