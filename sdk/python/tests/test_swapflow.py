"""SDK S7 (POASwap #196 items 1, 2): swap v2 readiness and the buy flow shape, feature-detected. Pure, offline: no network."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import poascan  # noqa: E402
from poascan import swap_flow_shape, SWAP_FLOW_VERSIONS, BUY_FLOW_V1_STEPS, BUY_APPROVALS_V1, BUY_FLOW_V2_STEPS, BUY_APPROVALS_V2, TRADE_STEPS  # noqa: E402


class SwapFlowShape(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(tuple(SWAP_FLOW_VERSIONS), ("v1", "v2"))
        self.assertEqual(BUY_APPROVALS_V1, 3)
        self.assertEqual(sum(1 for s in BUY_FLOW_V1_STEPS if s["signs"]), 3)
        self.assertEqual([s["name"] for s in BUY_FLOW_V1_STEPS],
                         ["quote", "preflight", "approve", "take", "sign_receipt", "broadcast", "await_fill", "settled"])

    def test_v2_constants(self):
        self.assertEqual(BUY_APPROVALS_V2, 1)
        self.assertEqual(sum(1 for s in BUY_FLOW_V2_STEPS if s["signs"]), 1)
        self.assertEqual([s["name"] for s in BUY_FLOW_V2_STEPS],
                         ["quote", "preflight", "prepare_take", "sign_payment", "submit_intent", "await_fill", "settled"])
        self.assertFalse(any(s["name"] in ("sign_receipt", "broadcast") for s in BUY_FLOW_V2_STEPS))

    def test_default_is_v1(self):
        for info in (None, {}, {"unrelated": True}, 42, "x"):
            r = swap_flow_shape(info)
            self.assertEqual(r["version"], "v1")
            self.assertEqual(r["buy"]["approvals"], 3)
            self.assertEqual(r["buy"]["claim_step"], True)
            self.assertFalse(r["detected"]["swap_v2"])
            self.assertFalse(r["detected"]["flow_shape"])
            self.assertEqual(r["unverified"], [])
            self.assertTrue(r["read_only"])
            self.assertEqual(r["take"]["steps"], list(TRADE_STEPS))

    def test_swap_v2_flag_flips(self):
        r = swap_flow_shape({"swap_v2": True})
        self.assertEqual(r["version"], "v2")
        self.assertTrue(r["detected"]["swap_v2"])
        self.assertEqual(r["buy"]["approvals"], 1)
        self.assertEqual(r["buy"]["claim_step"], False)
        self.assertEqual(len(r["unverified"]), 3)
        self.assertEqual([s["name"] for s in r["buy"]["steps"]], [s["name"] for s in BUY_FLOW_V2_STEPS])
        self.assertFalse(any(s["name"] in ("sign_receipt", "broadcast") for s in r["buy"]["steps"]))

    def test_flow_shape_flag_alone(self):
        r = swap_flow_shape({"features": {"flow_shape": "on"}})
        self.assertEqual(r["version"], "v2")
        self.assertTrue(r["detected"]["flow_shape"])
        src = next(s for s in r["detected"]["sources"] if s["flag"] == "flow_shape")
        self.assertEqual(src["path"], "features.flow_shape")

    def test_nested_and_camelcase(self):
        self.assertEqual(swap_flow_shape({"capabilities": {"swapV2": 1}})["version"], "v2")
        self.assertEqual(swap_flow_shape({"flags": {"fewer_buy_approvals": "yes"}})["version"], "v2")
        self.assertEqual(swap_flow_shape({"swap": {"v2_ready": "ready"}})["version"], "v2")

    def test_server_stated_v2(self):
        r = swap_flow_shape({"swap_v2": True, "buy_approvals": 2, "claim_step": True})
        self.assertEqual(r["buy"]["approvals"], 2)
        self.assertEqual(r["buy"]["claim_step"], True)
        self.assertEqual([s["name"] for s in r["buy"]["steps"]], [s["name"] for s in BUY_FLOW_V2_STEPS])

    def test_approvals_validation(self):
        # an invalid server-stated count falls back to the v2 default of 1
        self.assertEqual(swap_flow_shape({"swap_v2": True, "buy_approvals": 1.5})["buy"]["approvals"], 1)
        self.assertEqual(swap_flow_shape({"swap_v2": True, "buy_approvals": -1})["buy"]["approvals"], 1)
        self.assertEqual(swap_flow_shape({"swap_v2": True, "buy_approvals": "2"})["buy"]["approvals"], 2)

    def test_spec_version_readiness_only(self):
        r = swap_flow_shape({"spec_version": "1.1.25"})
        self.assertEqual(r["version"], "v1")
        self.assertTrue(r["detected"]["spec_ready"])
        self.assertEqual(r["detected"]["spec_version"], "1.1.25")
        self.assertFalse(swap_flow_shape({"spec_version": "1.1.13"})["detected"]["spec_ready"])

    def test_prefer_v1(self):
        r = swap_flow_shape({"swap_v2": True}, prefer="v1")
        self.assertEqual(r["version"], "v1")
        self.assertEqual(r["buy"]["approvals"], 3)
        self.assertEqual(r["unverified"], [])
        self.assertIn("forced", r["note"])

    def test_falsey_flags(self):
        for v in (False, "false", 0, "0", "off", "no", "", None):
            self.assertEqual(swap_flow_shape({"swap_v2": v})["version"], "v1")

    def test_steps_are_copies(self):
        r = swap_flow_shape({"swap_v2": True})
        r["buy"]["steps"][0]["name"] = "mutated"
        self.assertEqual(BUY_FLOW_V2_STEPS[0]["name"], "quote")
        self.assertEqual(BUY_FLOW_V1_STEPS[0]["name"], "quote")

    def test_params_ts_activates_v2(self):
        # /api/params: swap_v2_from_ts at or before now -> v2; still in the future -> v1.
        params = {"swap_v2_from_ts": 1000, "swap_v2_payer_bind_from_ts": 1200}
        past = swap_flow_shape(params, now=5000)
        self.assertEqual(past["version"], "v2")
        self.assertEqual(past["detected"]["swap_v2_from_ts"], 1000)
        self.assertTrue(past["detected"]["swap_v2"])
        future = swap_flow_shape({"swap_v2_from_ts": 9000}, now=5000)
        self.assertEqual(future["version"], "v1")
        self.assertEqual(future["detected"]["swap_v2_from_ts"], 9000)
        self.assertFalse(future["detected"]["swap_v2"])

    def test_payer_bind_reported_separately(self):
        params = {"swap_v2_from_ts": 1000, "swap_v2_payer_bind_from_ts": 1200}
        # payer-bind active (ts in the past) does not by itself change the version when swap v2 is off.
        on = swap_flow_shape({"swap_v2_payer_bind_from_ts": 1200}, now=5000)
        self.assertTrue(on["detected"]["payer_bind"])
        self.assertEqual(on["detected"]["payer_bind_from_ts"], 1200)
        self.assertEqual(on["version"], "v1")
        # payer-bind not yet active.
        off = swap_flow_shape({"swap_v2_payer_bind_from_ts": 9000}, now=5000)
        self.assertFalse(off["detected"]["payer_bind"])
        self.assertEqual(off["detected"]["payer_bind_from_ts"], 9000)
        # under a "params" nest, both read.
        nested = swap_flow_shape({"params": params}, now=5000)
        self.assertEqual(nested["version"], "v2")
        self.assertTrue(nested["detected"]["payer_bind"])

    def test_params_ts_source_recorded(self):
        r = swap_flow_shape({"swap_v2_from_ts": 1000}, now=5000)
        src = next(s for s in r["detected"]["sources"] if s["flag"] == "swap_v2_from_ts")
        self.assertEqual(src["value"], 1000)
        self.assertTrue(src["active"])


if __name__ == "__main__":
    unittest.main()
