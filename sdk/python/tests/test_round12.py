"""WS33 (SDK 0.10.1): item 1 spendable precedence, item 2 v2 builders, and the version bump. Offline and hermetic: no
network, nothing signed, sent or submitted. Mirrors sdk/js/test/round12.test.js; the cross-language parity vectors live
in sdk/parity/ (spendable_pick)."""
import os
import re
import time
import unittest

import poascan
from poascan import plan, selfcustody as sc
from poascan.errors import SwapValidationError, SwapV2UnsupportedError

ADDR = "poa1" + "1" * 30
HERE = os.path.dirname(os.path.abspath(__file__))


class TestRound12(unittest.TestCase):
    def test_17_versions(self):
        self.assertEqual(poascan.__version__, "0.10.3")
        with open(os.path.join(HERE, "..", "pyproject.toml"), "r", encoding="utf-8") as f:
            pyproject = f.read()
        self.assertEqual(re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject).group(1), "0.10.3")
        self.assertEqual(poascan.sdk_user_agent("myapp/1.0"), "myapp/1.0 poascan-sdk/0.10.3")

    def test_12_spendable_precedence(self):
        self.assertEqual(plan.spendable_from_row(ADDR, {"spendable_est": 0, "spendable": 8155.47})["spendable"], 8155.47)
        s = plan.spendable_from_row(ADDR, {"spendable_est": 0, "spendable": 8155.47})
        self.assertEqual(s["spendable_source"], "spendable"); self.assertEqual(s["poa"], 8155.47)
        self.assertEqual(plan.spendable_from_row(ADDR, {"spendable_est": None, "spendable": 5})["spendable"], 5)
        self.assertEqual(plan.spendable_from_row(ADDR, {"account": {"spendable": 7}})["spendable"], 7)
        self.assertEqual(plan.spendable_from_row(ADDR, {"account": {"spendable": 7}})["spendable_source"], "account.spendable")
        sk = plan.spendable_from_row(ADDR, {"account": {"spendable": 7, "stale": True}, "spendable_est": 9})
        self.assertEqual(sk["spendable"], 9); self.assertEqual(sk["spendable_source"], "spendable_est")
        ln = plan.spendable_from_row(ADDR, {"served": "light", "spendable_est": None, "stale": True})
        self.assertIsNone(ln["spendable"]); self.assertIsNone(ln["poa"]); self.assertTrue(ln["warning"])
        lz = plan.spendable_from_row(ADDR, {"served": "light", "spendable_est": 0, "stale": True})
        self.assertEqual(lz["spendable"], 0); self.assertTrue(lz["stale"])
        self.assertEqual(plan.spendable_from_row(ADDR, {"spendable": "8,155.47"})["spendable"], 8155.47)
        self.assertEqual(plan.spendable_from_row(ADDR, {"spendable": True, "spendable_est": 3})["spendable"], 3)

    def test_13_preflight_uses_corrected_spendable(self):
        class _Client:
            def swaps_status(self):
                return {"available": True}
            def get_address(self, a):
                return {"spendable_est": 0, "spendable": 8155.47}
        pf = plan.preflight(_Client(), address=ADDR, size=20, side="sell")
        bal = next((c for c in pf["checks"] if c["name"] == "poa_balance"), None)
        self.assertTrue(bal and bal["ok"] is True)

    def _offer_args(self):
        return dict(from_=ADDR, nonce=1, cid="poa-mainnet-1", chains_check=False, expires_ts=int(time.time()) + 3600, memo="")

    def test_14_v2_offer_build(self):
        nested = sc.build_unsigned_tx(None, "swap-offer", amount="5",
                                      want={"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "So11111111111111111111111111111111111111112"}, v=2, **self._offer_args())
        self.assertTrue(nested["ok"]); self.assertEqual(nested["version"], 2)
        self.assertEqual(nested["unsigned"]["v"], 2); self.assertEqual(nested["unsigned"]["release"], "attested")
        flat = sc.build_unsigned_tx(None, "swap-offer", amount="5", chain="solana", asset="SOL", want_amount="0.01",
                                    to="So11111111111111111111111111111111111111112", v=2, **self._offer_args())
        self.assertEqual(flat["unsigned"]["want"]["amount"], "0.01")
        with self.assertRaises(SwapV2UnsupportedError):
            sc.build_unsigned_tx(None, "swap-offer", amount="5", want={"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "x"}, release="receipt", v=2, **self._offer_args())
        with self.assertRaises(SwapValidationError):
            sc.build_unsigned_tx(None, "swap-offer", amount="5", want={"chain": "solana", "asset": "USDC", "amount": "1", "to": "So11111111111111111111111111111111111111112"}, v=2, **self._offer_args())
        with self.assertRaises(SwapValidationError):
            sc.build_unsigned_tx(None, "swap-offer", amount="5", want={"chain": "solana", "asset": "SOL", "amount": "0.0005", "to": "So11111111111111111111111111111111111111112"}, v=2, **self._offer_args())

    def test_15_v2_fill_build(self):
        built = sc.build_unsigned_tx(None, "swap-fill", from_=ADDR, nonce=1, cid="poa-mainnet-1", offer="a" * 64, v=2,
                                     proof={"chain": "solana", "ref": "5" * 80, "raw": "QUJD"})
        self.assertEqual(built["version"], 2)
        self.assertEqual(built["submit"], {"method": "POST", "path": "/api/swap-v2-intent", "body_key": "fill"})
        self.assertEqual(built["unsigned"]["proof"], {"chain": "solana", "ref": "5" * 80, "raw": "QUJD"})
        self.assertNotIn("recv_sig", built["unsigned"]["proof"])
        self.assertNotIn("QUJD", built["note"])   # proof.raw must not be echoed
        b2 = sc.build_self_custody_fill(None, from_=ADDR, offer="a" * 64, nonce=1, cid="poa-mainnet-1", v=2, chain="ethereum", ref="0x" + "b" * 64, raw="QUJDRA==")
        self.assertTrue(b2["ok"]); self.assertEqual(b2["submit"]["path"], "/api/swap-v2-intent")
        with self.assertRaises(SwapValidationError):
            sc.build_unsigned_tx(None, "swap-fill", from_=ADDR, nonce=1, cid="poa-mainnet-1", offer="a" * 64, v=2, proof={"chain": "ethereum", "ref": "0X" + "a" * 64, "raw": "QUJD"})
        with self.assertRaises(SwapValidationError):
            sc.build_unsigned_tx(None, "swap-fill", from_=ADDR, nonce=1, cid="poa-mainnet-1", offer="a" * 64, v=2, proof={"chain": "solana", "ref": "5" * 80, "raw": "A" * 8193})
        with self.assertRaises(SwapV2UnsupportedError):
            sc.build_unsigned_tx(None, "swap-fill", from_=ADDR, nonce=1, cid="poa-mainnet-1", offer="a" * 64, v=2, chain="solana", ref="5" * 80, raw="QUJD", recv_sig="x")

    def test_16_v1_byte_identical_and_v3_unknown(self):
        v1 = sc.build_unsigned_tx(None, "swap-offer", amount="5", want={"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "So11111111111111111111111111111111111111112"}, **self._offer_args())
        self.assertNotIn("v", v1["unsigned"]); self.assertNotIn("release", v1["unsigned"]); self.assertIsNone(v1.get("version"))
        v1f = sc.build_unsigned_tx(None, "swap-fill", from_=ADDR, nonce=1, cid="poa-mainnet-1", offer="a" * 64, chain="solana", ref="r" * 40, recv_sig="11111111")
        self.assertNotIn("v", v1f["unsigned"]); self.assertEqual(v1f["unsigned"]["proof"]["recv_sig"], "11111111")
        with self.assertRaises(SwapV2UnsupportedError):
            sc.build_unsigned_tx(None, "swap-offer", amount="5", want={"chain": "solana", "asset": "SOL", "amount": "0.01", "to": "So11111111111111111111111111111111111111112"}, v=3, **self._offer_args())

    def test_item6_self_custody_fill_refuses_v3(self):
        # v: 3 with recv_sig and no raw: before the fix this fell through to a v1 recv_sig fill
        with self.assertRaises(SwapV2UnsupportedError) as c1:
            sc.build_self_custody_fill(None, from_=ADDR, offer="a" * 64, nonce=1, cid="poa-mainnet-1", v=3, chain="solana", ref="r" * 40, recv_sig="11111111")
        self.assertEqual(getattr(c1.exception, "reason", None), "v2_unknown_version")
        # v: 3 with raw: before the fix this was silently rebuilt as a v2 fill
        with self.assertRaises(SwapV2UnsupportedError) as c2:
            sc.build_self_custody_fill(None, from_=ADDR, offer="a" * 64, nonce=1, cid="poa-mainnet-1", v=3, chain="ethereum", ref="0x" + "b" * 64, raw="QUJDRA==")
        self.assertEqual(getattr(c2.exception, "reason", None), "v2_unknown_version")


if __name__ == "__main__":
    unittest.main()
