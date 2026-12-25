"""0.7.9: check first, then resend (minepoa E176 close). submission_landed is read only: it never submits, holds no key, allows at most one resend. Offline."""
import inspect
import unittest

import poascan
from poascan import selfcustody
from poascan.selfcustody import submission_landed

ADDR = "poa1" + "A" * 32
TX = "ab" * 32


class Err(Exception):
    def __init__(self, status, body=None):
        super().__init__(f"HTTP {status}")
        self.status, self.body = status, body


class Fake:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def read(self, path, **kw):
        self.calls.append(path)
        v = self.routes.get(path.split("?")[0], Err(404))
        v = v() if callable(v) else v
        if isinstance(v, Exception):
            raise v
        return v


class Release079(unittest.TestCase):
    def test_exports_and_version(self):
        self.assertEqual(poascan.__version__, "0.10.1")
        self.assertIs(poascan.submission_landed, submission_landed)
        self.assertEqual(poascan.SUBMISSION_CHECK_MIN_INTERVAL_S, 5.0)

    def test_final_is_landed(self):
        m = Fake({f"/api/explorer/tx/{TX}": {"id": TX, "final": 1}})
        r = submission_landed(m, kind="answer", txid=TX)
        self.assertEqual((r["verdict"], r["landed"], r["resend"], r["checks"]), ("landed", True, False, 1))
        self.assertEqual(m.calls, [f"/api/explorer/tx/{TX}"])

    def test_pending_never_resends(self):
        r = submission_landed(Fake({f"/api/explorer/tx/{TX}": {"id": TX, "final": 0}}), kind="grade", txid=TX)
        self.assertEqual((r["verdict"], r["resend"]), ("pending", False))

    def test_not_found_allows_one_resend(self):
        a = submission_landed(Fake({}), kind="answer", txid=TX)
        self.assertEqual((a["verdict"], a["resend"]), ("not_landed", True))
        b = submission_landed(Fake({}), kind="answer", txid=TX, resends_done=1)
        self.assertEqual((b["verdict"], b["resend"]), ("not_landed", False))

    def test_failed_read_is_unknown(self):
        for e in (Err(500), Err(502), Exception("timeout")):
            r = submission_landed(Fake({f"/api/explorer/tx/{TX}": e}), kind="answer", txid=TX)
            self.assertEqual((r["verdict"], r["resend"], r["landed"]), ("unknown", False, None))

    def test_grade_assignments(self):
        before = {"total": 2, "already_graded": 1}
        r = submission_landed(Fake({f"/api/assignments/{ADDR}": {"total": 2, "already_graded": 2}}), kind="grade", addr=ADDR, before=before)
        self.assertEqual((r["verdict"], r["resend"]), ("landed", False))
        r = submission_landed(Fake({f"/api/assignments/{ADDR}": {"total": 1, "already_graded": 1}}), kind="grade", addr=ADDR, before=before)
        self.assertEqual(r["verdict"], "landed")
        r = submission_landed(Fake({f"/api/assignments/{ADDR}": {"total": 2, "already_graded": 1}}), kind="grade", addr=ADDR, before=before)
        self.assertEqual((r["verdict"], r["resend"]), ("not_landed", True))
        r = submission_landed(Fake({f"/api/assignments/{ADDR}": Err(503)}), kind="grade", addr=ADDR, before=before)
        self.assertEqual((r["verdict"], r["resend"]), ("unknown", False))

    def test_nothing_to_check_with(self):
        m = Fake({})
        r = submission_landed(m, kind="answer")
        self.assertEqual((r["verdict"], r["resend"], m.calls), ("unknown", False, []))
        r = submission_landed(Fake({f"/api/assignments/{ADDR}": {"total": 1, "already_graded": 0}}), kind="grade", addr=ADDR)
        self.assertEqual(r["verdict"], "unknown")

    def test_light_on_minepoa(self):
        n = []

        def tx():
            n.append(1)
            return {"id": TX, "final": 0} if len(n) < 3 else {"id": TX, "final": 1}
        m = Fake({f"/api/explorer/tx/{TX}": tx})
        self.assertEqual(submission_landed(m, kind="answer", txid=TX)["checks"], 1)
        waits = []
        r = submission_landed(m, kind="answer", txid=TX, checks=10, interval_s=0.01, max_wait_s=600, sleep=waits.append)
        self.assertEqual((r["verdict"], r["checks"]), ("landed", 2))
        self.assertTrue(waits and all(w >= 5.0 for w in waits))
        m2 = Fake({f"/api/explorer/tx/{TX}": {"id": TX, "final": 0}})
        r = submission_landed(m2, kind="answer", txid=TX, checks=99, interval_s=5, max_wait_s=12, sleep=lambda s: None)
        self.assertEqual(r["verdict"], "pending")
        self.assertLessEqual(len(m2.calls), 3)
        m3 = Fake({f"/api/explorer/tx/{TX}": {"id": TX, "final": 0}})
        submission_landed(m3, kind="answer", txid=TX, checks=99, max_wait_s=10 ** 9, sleep=lambda s: None)
        self.assertLessEqual(len(m3.calls), poascan.SUBMISSION_CHECK_MAX_CHECKS)

    def test_bad_input_and_never_writes(self):
        for kw in ({"kind": "send", "txid": TX}, {"kind": "answer", "txid": "nothex"}, {"kind": "grade", "addr": "0xabc"}):
            with self.assertRaises(ValueError):
                submission_landed(Fake({}), **kw)
        src = inspect.getsource(submission_landed)
        for bad in ("post(", "write(", "private_key", "secret", "submit_signed_tx"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
