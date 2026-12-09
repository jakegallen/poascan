"""0.8.2: POA Tools F16. POASwap /quote and /compose route offer 21aeb74d, which /status marks Stuck, and quote_result returns kind=route with no flag.
Offline: recorded POASwap responses from 10:49 AM PT, 9 December 2026 (snapshots/2026-12-09_1049). Clean offer status e72ddce3 from 7:57 AM PT (f081)."""
import json
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import poascan  # noqa: E402
from poascan import SwapClient, quote_checked, compose_checked, routed_offer_ids, routed_offer_guard  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402


def fx(n):
    with open(os.path.join(HERE, "fixtures", f"{n}.json")) as f:
        return json.load(f)


QUOTE, COMPOSE, BEST = fx("f082_quote_sol_buy_0.003"), fx("f082_compose_sol_buy"), fx("f082_quote_best_poa1000")
STATUS = {"21aeb74d": fx("f082_status_21aeb74d"), "a2ce090e": fx("f082_status_a2ce090e"), "e72ddce3": fx("f081_status_e72ddce3")}
STUCK = "21aeb74dc8c9b1f627ea37f9516deda200197e6b453a1737b5ba9a509c96ea66"
CONTESTED = "a2ce090e658cf47d34bb2be578a86efc0e9b3d897ffca931d399d1c51da5f3eb"
CLEAN = "e72ddce3bd07c8be3dbc80c3ee61ca2233f70f56094ced520eb2842268dc5e21"
STATUS_RE = re.compile(r"/status/[0-9a-f]{64}$")


def swap_ids(body, oid):
    return json.loads(json.dumps(body).replace(STUCK, oid))


def net(quote=QUOTE, compose=COMPOSE, status_for=lambda i: STATUS.get(i[:8])):
    log = []

    def fn(n, req):
        p = req.full_url.split("?")[0]
        log.append(p)
        if p.endswith("/quote"):
            return 200, quote
        if p.endswith("/compose"):
            return 200, compose
        if "/status/" in p:
            s = status_for(p.rsplit("/", 1)[1])
            return (200, s) if s else (404, {"error": "not found"})
        return 404, {"error": "nope"}

    swap = SwapClient(update_check=False)
    swap._opener = FakeOpener(fn)
    swap._sleep = lambda s: None
    return swap, log


def status_reads(log):
    return [p for p in log if STATUS_RE.search(p)]


def codes(lst):
    return [r.get("code") for r in (lst or [])]


class Release082(unittest.TestCase):
    def test_routed_offer_ids(self):
        self.assertEqual(routed_offer_ids(QUOTE), [STUCK])
        self.assertEqual(routed_offer_ids(COMPOSE), [STUCK])
        self.assertEqual(routed_offer_ids(BEST), [BEST["route"]["offers"][0]["offer_id"]])
        self.assertEqual(routed_offer_ids({}), [])

    def test_f16_quote_checked_flags_stuck(self):
        swap, log = net()
        r = swap.quote_checked(pair="SOL-solana", side="buy", amount=0.003)
        self.assertEqual(r["result"]["kind"], "route")
        self.assertFalse(r["ok"])
        self.assertTrue(r["blocked"])
        self.assertEqual(codes(r["blockers"]), ["stuck"])
        self.assertEqual(r["blockers"][0]["offer_id"], STUCK)
        self.assertEqual(r["guard"]["stuck_offer_ids"], [STUCK])
        self.assertIn("Don't take it", r["blockers"][0]["msg"])
        self.assertEqual(len([p for p in log if p.endswith("/quote")]), 1)
        self.assertEqual(len(status_reads(log)), 1)
        self.assertTrue(status_reads(log)[0].endswith(STUCK))
        self.assertEqual(r["status_reads"], 1)

    def test_f16_compose_checked_flags_stuck(self):
        swap, log = net()
        r = swap.compose_checked(pair="SOL-solana", side="buy", amount=0.003)
        self.assertFalse(r["ok"])
        self.assertIs(r["ready"], True)
        self.assertEqual(codes(r["blockers"]), ["stuck"])
        self.assertEqual(r["blockers"][0]["offer_id"], STUCK)
        self.assertEqual(len(status_reads(log)), 1)

    def test_contested_and_clean(self):
        swap, _ = net(quote=swap_ids(QUOTE, CONTESTED), compose=swap_ids(COMPOSE, CONTESTED))
        q = quote_checked(swap, pair="SOL-solana", side="buy", amount=0.003)
        self.assertFalse(q["ok"])
        self.assertEqual(codes(q["blockers"]), ["contested"])
        self.assertEqual(q["blockers"][0]["offer_id"], CONTESTED)
        k = compose_checked(swap, pair="SOL-solana", side="buy", amount=0.003)
        self.assertFalse(k["ok"])
        self.assertEqual(k["guard"]["contested_offer_ids"], [CONTESTED])
        ok, _ = net(quote=swap_ids(QUOTE, CLEAN))
        g = quote_checked(ok, pair="SOL-solana", side="buy", amount=0.003)
        self.assertTrue(g["ok"])
        self.assertEqual(g["blockers"], [])
        self.assertEqual(g["warnings"], [])
        self.assertIs(g["guard"]["legs"][0]["stuck"], False)

    def test_unreadable_status_warns_only(self):
        swap, _ = net(status_for=lambda i: None)
        q = quote_checked(swap, pair="SOL-solana", side="buy", amount=0.003)
        self.assertTrue(q["ok"])
        self.assertEqual(q["blockers"], [])
        self.assertEqual(codes(q["warnings"]), ["status_unreadable"])
        self.assertEqual(q["warnings"][0]["offer_id"], STUCK)
        self.assertIsNone(q["guard"]["legs"][0]["stuck"])
        self.assertEqual(q["guard"]["unreadable_offer_ids"], [STUCK])

    def test_one_status_read_per_distinct_offer(self):
        two = json.loads(json.dumps(QUOTE))
        two["route"]["offers"] += [dict(two["route"]["offers"][0]), dict(two["route"]["offers"][0], offer_id=CLEAN)]
        swap, log = net()
        r = quote_checked(swap, quote=two)
        self.assertEqual([p for p in log if p.endswith("/quote")], [])
        self.assertEqual(len(status_reads(log)), 2)
        self.assertEqual(r["status_reads"], 2)
        self.assertFalse(r["ok"])
        self.assertEqual(len(routed_offer_guard(BEST, {})["legs"]), 1)
        skip, slog = net()
        s = quote_checked(skip, quote=QUOTE, check_status=False)
        self.assertEqual(status_reads(slog), [])
        self.assertTrue(s["ok"])


if __name__ == "__main__":
    unittest.main()
