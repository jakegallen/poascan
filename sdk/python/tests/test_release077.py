"""0.7.7: only attest-batch entries release at the batch. quorum_via "single" (a loose attestation or the hosted attest-fill route) stays next_walk in auto;
from epoch 167 minepoa stores attestations in an append-only log (storage only; clients unchanged). Offline."""
import unittest

import poascan
from poascan.timing import trade_timing, release_mode_of, quorum_via_of, LOOSE_ATTESTATION_OFF_FROM_EPOCH, SWAP_RELEASE_ON_QUORUM_AT as ACT

STEPS = {"fill": ACT + 600, "att1": ACT + 700, "att5": ACT + 900}


class Release077(unittest.TestCase):
    def test_quorum_via_of(self):
        for v in ("batch", "attest-batch", "attest_batch", "Batched"):
            self.assertEqual(quorum_via_of(v), "batch")
        for v in ("single", "loose", "hosted", "attest-fill", "hosted_attest_fill"):
            self.assertEqual(quorum_via_of(v), "single")
        for v in (None, "", "other", 5):
            self.assertIsNone(quorum_via_of(v))

    def test_constant_and_version(self):
        self.assertEqual(LOOSE_ATTESTATION_OFF_FROM_EPOCH, 167)
        self.assertEqual(poascan.LOOSE_ATTESTATION_OFF_FROM_EPOCH, 167)
        self.assertEqual(poascan.quorum_via_of("loose"), "single")
        self.assertEqual(poascan.__version__, "0.10.3")

    def test_release_mode_of(self):
        self.assertEqual(release_mode_of("auto", ACT + 3600, ACT, quorum_at=ACT + 60, quorum_via="single"), "next_walk")
        self.assertEqual(release_mode_of(None, ACT + 3600, ACT, quorum_via="single"), "next_walk")
        self.assertEqual(release_mode_of("auto", ACT + 3600, ACT, quorum_at=ACT + 60, quorum_via="batch"), "fifth_attestation")
        self.assertEqual(release_mode_of("auto", ACT + 3600, ACT, quorum_at=ACT + 60), "fifth_attestation")
        self.assertEqual(release_mode_of("fifth_attestation", ACT + 3600, ACT, quorum_via="single"), "fifth_attestation")
        self.assertEqual(release_mode_of("next_walk", ACT + 3600, ACT, quorum_via="batch"), "next_walk")

    def test_single_is_next_walk(self):
        t = trade_timing(STEPS, now=ACT + 1000, quorum_via="single")
        self.assertEqual(t["release_mode"] if "release_mode" in t else t["releaseMode"], "next_walk")
        r = t["release_rule"]
        self.assertEqual(r["quorum_via"], "single")
        self.assertTrue(r["batch_only"])
        self.assertEqual(r["loose_off_from_epoch"], 167)
        self.assertIn("single", r["note"])
        self.assertIn("next re-derive", r["note"])
        self.assertFalse(t["eta"]["done"])
        self.assertIsNone(t["eta"]["remaining_seconds"])

    def test_batch_and_unknown(self):
        b = trade_timing(STEPS, now=ACT + 1000, quorum_via="batch")
        self.assertEqual(b["eta"]["remaining_seconds"], 0)
        self.assertIn("attest-batch entry", b["release_rule"]["via_note"])
        u = trade_timing(STEPS, now=ACT + 1000)
        self.assertIsNone(u["release_rule"]["quorum_via"])
        self.assertIn("still waits", u["release_rule"]["via_note"])
        self.assertEqual(u["release_rule"]["note"], b["release_rule"]["note"])
        self.assertEqual(u["release_rule"]["mode"], "fifth_attestation")

    def test_steps_key_and_aliases(self):
        self.assertEqual(trade_timing(dict(STEPS, quorum_via="hosted"), now=ACT + 1000)["release_rule"]["mode"], "next_walk")
        self.assertEqual(trade_timing(dict(STEPS, att5Via="loose"), now=ACT + 1000)["release_rule"]["mode"], "next_walk")
        self.assertEqual(trade_timing(dict(STEPS, quorumVia="attest-batch"), now=ACT + 1000)["release_rule"]["mode"], "fifth_attestation")

    def test_pinned_and_pre_activation(self):
        t = trade_timing(STEPS, now=ACT + 1000, release_mode="fifth_attestation", quorum_via="single")
        self.assertEqual(t["release_rule"]["mode"], "fifth_attestation")
        self.assertFalse(t["release_rule"]["auto"])
        p = trade_timing({"fill": ACT - 900, "att5": ACT - 300}, now=ACT + 1000, quorum_via="batch")
        self.assertEqual(p["release_rule"]["mode"], "next_walk")
        self.assertTrue(p["release_rule"]["pre_activation_quorum"])


if __name__ == "__main__":
    unittest.main()
