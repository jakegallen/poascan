"""WS34 (SDK 0.10.2): item 4 v2 fill offer-row safety, item 7 canonical number parity and preflight rules, and the
version bump. Offline and hermetic: no network, no keys, no money. The cross-language parity vectors
(sdk/parity/vectors.json) assert JS and Python return identical reasons and canonical strings; this file pins the
Python-side behavior and the preflight side-gating."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan.errors import SwapV2UnsupportedError  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402

OFFER = "ab" * 32
NOW_S = 2_000_000_000


def v2row(**o):
    row = {"status": "open", "chain": "solana", "expires_ts": NOW_S + 5000, "v": 2, "release": "attested"}
    row.update(o)
    return row


class Premainnet(unittest.TestCase):
    def test_14_versions(self):
        self.assertEqual(poascan.__version__, "0.10.2")
        with open(os.path.join(HERE, "..", "pyproject.toml")) as f:
            self.assertEqual(re.search(r'(?m)^version\s*=\s*"([^"]+)"', f.read()).group(1), "0.10.2")
        self.assertEqual(poascan.sdk_user_agent("myapp/1.0"), "myapp/1.0 poascan-sdk/0.10.2")

    def test_12_canonical(self):
        c = poascan.poa_canonical
        self.assertEqual(c(0.00001), "0.00001")
        self.assertEqual(c(0.000001), "0.000001")
        self.assertEqual(c(1e-7), "1e-7")
        self.assertEqual(c(1.5e-7), "1.5e-7")
        self.assertEqual(c(1e21), "1e+21")
        self.assertEqual(c(-0.0), "0")
        self.assertEqual(c(100.0), "100")
        self.assertEqual(c(0.1 + 0.2), "0.30000000000000004")
        # None is kept as null (Python has no undefined); keys sorted
        self.assertEqual(c({"b": 1, "a": 2}), '{"a":2,"b":1}')

    def test_11_v2_fill_offer_row_reason(self):
        r = poascan.v2_fill_offer_row_reason
        self.assertEqual(r(v2row(status="filled"), now=NOW_S), "offer_not_open")
        self.assertEqual(r(v2row(takeable=False), now=NOW_S), "offer_not_takeable")
        self.assertEqual(r(v2row(reservation_state="reserved"), now=NOW_S), "offer_reserved")
        self.assertEqual(r(v2row(reservation_state="broadcast"), now=NOW_S), "offer_reserved")
        self.assertEqual(r(v2row(reservation_stale=True), now=NOW_S), "offer_reserved")
        self.assertEqual(r(v2row(chain="solana", expires_ts=NOW_S + 600), now=NOW_S), "offer_inside_cutoff")
        self.assertEqual(r(v2row(chain="ethereum", expires_ts=NOW_S + 3000), now=NOW_S), "offer_inside_cutoff")
        self.assertIsNone(r(v2row(chain="ethereum", expires_ts=NOW_S + 4000), now=NOW_S))
        self.assertEqual(r({"status": "open", "chain": "solana", "v": 2}, now=NOW_S), "offer_expiry_unknown")
        self.assertEqual(r(v2row(chain="solana"), proof_chain="base", now=NOW_S), "chain_mismatch")
        self.assertIsNone(r(v2row(chain="base", expires_ts=NOW_S + 7200), proof_chain="base", now=NOW_S))

    def test_11_build_self_custody_fill_fails_closed(self):
        proof = {"chain": "solana", "ref": "r" * 60, "raw": "QUJDRA=="}

        def call(row, p=proof):
            return poascan.build_self_custody_fill(None, offer=OFFER, offer_row=row, v=2, proof=p, nonce=1,
                                                   cid="poa-mainnet-1", now=lambda: NOW_S)
        cases = [
            (v2row(status="filled"), "offer_not_open", proof),
            (v2row(takeable=False), "offer_not_takeable", proof),
            (v2row(reservation_state="landed"), "offer_reserved", proof),
            (v2row(chain="solana", expires_ts=NOW_S + 600), "offer_inside_cutoff", proof),
            ({"status": "open", "chain": "solana", "v": 2}, "offer_expiry_unknown", proof),
            (v2row(chain="solana"), "chain_mismatch", {"chain": "base", "ref": "r" * 60, "raw": "QUJDRA=="}),
        ]
        for row, reason, p in cases:
            with self.assertRaises(SwapV2UnsupportedError) as cm:
                call(row, p)
            self.assertEqual(getattr(cm.exception, "reason", None), reason)
        # v other than 2 still refused with v2_unknown_version (WS33 guard kept)
        with self.assertRaises(SwapV2UnsupportedError) as cm:
            poascan.build_self_custody_fill(None, offer=OFFER, offer_row=v2row(), v=3, proof=proof, nonce=1, cid="poa-mainnet-1")
        self.assertEqual(getattr(cm.exception, "reason", None), "v2_unknown_version")

    # ---- item 13: preflight side-gating ----
    def _client(self, addr_row=None, asks=None, status=None):
        import time
        now_sec = int(time.time())
        asks = asks if asks is not None else [{"id": OFFER, "px": 0.48, "poa": 25000, "want": 0.012,
                                               "exp": now_sec + 100000, "chain": "solana", "held": False, "takes": 0,
                                               "maker": {"addr": "poa1M"}, "payout": {"state": "verified", "address": "PAY"}}]
        status = status if status is not None else {"available": True}
        addr_row = addr_row if addr_row is not None else {"spendable": 999999, "stale": False}

        def fn(n, req):
            u = req.full_url
            if "/swaps/status" in u or "/trading/status" in u:
                return (200, status)
            if "/book" in u:
                return (200, {"pairs": [{"key": "SOL|solana", "asks": asks}]})
            if "/compose" in u:
                return (200, {"ready": True, "summary": {"funding": {}, "sol_needed": {}}})
            if "/address/" in u:
                return (200, addr_row)
            if "/health" in u:
                return (200, {"swaps": {"live": True}})
            return (404, {})
        c = poascan.Client(update_check=False)
        c.scan._opener = FakeOpener(fn)
        c.swap._opener = FakeOpener(fn)
        return c, now_sec

    def _checks(self, r):
        return {c["name"]: c for c in r["checks"]}

    def test_13_buy_skips_poa_balance(self):
        c, _ = self._client()
        r = poascan.preflight(c, offer_id=OFFER, side="buy", address="poa1" + "q" * 30, size=25000)
        self.assertNotIn("poa_balance", self._checks(r))

    def test_13_sell_checks_and_stale_fails_closed(self):
        addr = "poa1" + "q" * 30
        c, _ = self._client()
        fresh = poascan.preflight(c, offer_id=OFFER, side="sell", amount=0.012, address=addr, size=25000)
        self.assertTrue(self._checks(fresh)["poa_balance"]["ok"])
        c2, _ = self._client(addr_row={"spendable": 999999, "stale": True})
        stale = poascan.preflight(c2, offer_id=OFFER, side="sell", amount=0.012, address=addr, size=25000)
        self.assertFalse(self._checks(stale)["poa_balance"]["ok"])
        self.assertTrue(any(w["code"] == "poa_balance_stale" for w in stale["warnings"]))
        c3, _ = self._client(addr_row={"spendable": 999999, "stale": True})
        opted = poascan.preflight(c3, offer_id=OFFER, side="sell", amount=0.012, address=addr, size=25000, allow_stale_balance=True)
        self.assertTrue(self._checks(opted)["poa_balance"]["ok"])

    def test_13_time_left_closed_and_v2_cutoff(self):
        c, now_sec = self._client(asks=[{"id": OFFER, "px": 0.48, "poa": 25000, "want": 0.012, "exp": None,
                                         "chain": "solana", "held": False, "takes": 0, "maker": {"addr": "poa1M"},
                                         "payout": {"state": "verified", "address": "PAY"}}])
        noexp = poascan.preflight(c, offer_id=OFFER)
        self.assertFalse(self._checks(noexp)["time_left"]["ok"])
        ask_in = lambda left: [{"id": OFFER, "px": 0.48, "poa": 25000, "want": 0.012, "exp": now_sec + left,
                                "chain": "solana", "held": False, "takes": 0, "maker": {"addr": "poa1M"},
                                "payout": {"state": "verified", "address": "PAY"}}]
        ci, ns = self._client(asks=ask_in(600))
        inside = poascan.preflight(ci, offer_id=OFFER, v2=True)
        self.assertFalse(self._checks(inside)["time_left"]["ok"])   # v2 solana cutoff 900 s
        cv1, _ = self._client(asks=ask_in(600))
        v1ok = poascan.preflight(cv1, offer_id=OFFER)
        self.assertTrue(self._checks(v1ok)["time_left"]["ok"])      # v1 keeps the 300 s floor
        co, _ = self._client(asks=ask_in(1200), status={"available": True, "v2_write_ok": True, "v2_take_ok": True})
        outside = poascan.preflight(co, offer_id=OFFER, v2=True)
        self.assertTrue(self._checks(outside)["time_left"]["ok"])


if __name__ == "__main__":
    unittest.main()
