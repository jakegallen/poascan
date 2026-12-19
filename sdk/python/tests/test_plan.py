import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poascan  # noqa: E402
from poascan import (MinepoaClient, SwapClient, SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, V2_MIN_GIVE_POA, poa, stage_of, quote_result, new_idempotency_key, is_idempotency_key,
                     IdempotencyKeys, FileKeyStore, FileStateStore, is_unknown_write_outcome, maker_offer_plan, judge_fill, PoascanError, book_read_state)  # noqa: E402
from test_hardening import FakeOpener  # noqa: E402
from test_stream import Clock, W, ID, js, sse, ev  # noqa: E402


def mk(fn, clk=None):
    c = SwapClient(update_check=False)
    c._opener = FakeOpener(fn)
    clk = clk or Clock()
    c._sleep = clk.sleep
    return c


def ask(**o):
    return {"id": ID, "px": 0.48, "poa": 25000, "want": 0.012, "exp": 2_000_000_000, "held": False, "takes": 0,
            "maker": {"addr": "poa1M"}, "payout": {"state": "verified", "address": "PAY"}, **o}


def book(asks):
    return {"pairs": [{"key": "SOL|solana", "asks": asks}]}


def route(b, q=None, st=None, compose=None):
    q = q or {"quote_id": "q1", "route": {"type": "single", "count": 1}, "guard": {"flags": []}}

    def fn(n, req):
        u = req.full_url
        if u.endswith("/swaps/status"):
            return js(st or {"available": True})
        if "/book" in u:
            return js(b)
        if "/quote" in u:
            return js(q)
        if "/compose" in u:
            return js(compose or {"ready": True, "summary": {"funding": {"need": 0.012}, "sol_needed": {"nonce_rent": 0.00106}}})
        return js({}, 404)
    return fn


class PlanTests(unittest.TestCase):
    def test_names_and_unit(self):
        self.assertEqual(list(SWAP_STAGES), ["offered", "taken", "intent", "payment_held", "receipt", "broadcast", "fill_pending", "filled"])
        self.assertIn("expired_locked", OFFER_STATES)
        self.assertEqual(stage_of({"stage": "payment_held"}), "payment_held")
        self.assertIsNone(stage_of("nope"))
        self.assertEqual(poa(25000), {"amount": 25000.0, "unit": "POA"})
        self.assertEqual(POA_UNIT["name"], "POA")
        for bad in (0, -1, float("nan"), "x", None):
            with self.assertRaises(ValueError):
                poa(bad)

    def test_quote_result(self):
        below = quote_result({"route": {"type": "none", "count": 0}, "pair": {"asset": "SOL"},
                              "guard": {"flags": [{"code": "below_min", "msg": "Smallest offer is 1 SOL; offers fill whole"}]}})
        self.assertEqual((below["kind"], below["smallest"], below["unit"]), ("below_minimum", 1.0, "SOL"))
        self.assertEqual(quote_result({"route": {"type": "single", "count": 1}, "guard": {"flags": []}})["kind"], "route")
        self.assertEqual(quote_result({"route": {"type": "none", "count": 0}, "guard": {"flags": []}})["kind"], "none")
        unconfirmed = quote_result({"route": {"type": "single", "count": 1}, "evidence": {"book_confirmed": False}, "guard": {"flags": []}})
        self.assertEqual(unconfirmed["kind"], "none")
        self.assertIn("book is not confirmed", unconfirmed["message"])
        self.assertEqual(quote_result({"route": {"type": "single", "count": 1}, "guard": {"flags": [{"code": "stale"}]}})["kind"], "none")
        self.assertEqual(quote_result({"route": {"type": "single", "count": 1}, "guard": {"stale": True, "flags": []}})["kind"], "none")
        self.assertEqual(quote_result({"route": {"type": "single", "count": 1}, "evidence": {"book_confirmed": True}, "guard": {"flags": []}})["kind"], "route")

    def test_maker_offer_plan(self):
        ok = maker_offer_plan("SOL-solana", 25000, want_amount=0.012, verified_address="HwZm")
        self.assertTrue(ok["ok"])
        self.assertEqual((ok["ttl_seconds"], ok["params"]["ttl"], ok["warnings"]), (86400, 86400, []))
        self.assertIn("never signs", ok["custody"])
        short = maker_offer_plan("SOL-solana", 25000, want_amount=0.012, verified_address="HwZm", ttl_seconds=3600)
        self.assertTrue(short["ok"])
        self.assertEqual(short["warnings"][0]["code"], "short_expiry")
        px = maker_offer_plan("SOL-solana", 25000, price_per_1m=0.48, verified_address="HwZm")
        self.assertAlmostEqual(px["params"]["want_amount"], 0.012)
        none = maker_offer_plan("SOL-solana", 25000, want_amount=0.012)
        self.assertFalse(none["ok"])
        self.assertIsNone(none["params"])
        self.assertIn("no_verified_payout_address", [r["code"] for r in none["reasons"]])
        for ttl in (31 * 86400, 5, 1.5):
            self.assertIn("bad_ttl", [r["code"] for r in maker_offer_plan("SOL-solana", 1, want_amount=1, verified_address="x", ttl_seconds=ttl)["reasons"]])
        self.assertGreaterEqual(len(maker_offer_plan("bad", 0, verified_address="x")["reasons"]), 3)
        self.assertIn("bad_idempotency_key", [r["code"] for r in maker_offer_plan("SOL-solana", 1, want_amount=1, verified_address="x", idempotency_key="bad key!")["reasons"]])

    def test_maker_offer_plan_v2_min_give(self):
        # poascan #323 R2: the v2 minimum give pre-flight is opt-in; off by default so the ladder and v1 offers are unchanged.
        self.assertEqual(V2_MIN_GIVE_POA, 1)
        off = maker_offer_plan("SOL-solana", 0.5, want_amount=1, verified_address="x")
        self.assertTrue(off["ok"])
        self.assertNotIn("v2_give_below_min", [r["code"] for r in off["reasons"]])
        below = maker_offer_plan("SOL-solana", 0.5, want_amount=1, verified_address="x", min_give=V2_MIN_GIVE_POA)
        self.assertFalse(below["ok"])
        r = next(x for x in below["reasons"] if x["code"] == "v2_give_below_min")
        self.assertEqual(r["min_give"], 1)
        self.assertNotIn("v2_give_below_min", [x["code"] for x in maker_offer_plan("SOL-solana", 1, want_amount=1, verified_address="x", min_give=1)["reasons"]])
        self.assertTrue(maker_offer_plan("SOL-solana", 25000, want_amount=1, verified_address="x", min_give=1)["ok"])
        zero = maker_offer_plan("SOL-solana", 0, want_amount=1, verified_address="x", min_give=1)
        codes = [x["code"] for x in zero["reasons"]]
        self.assertIn("bad_size", codes)
        self.assertNotIn("v2_give_below_min", codes)

    def test_idempotency(self):
        k = new_idempotency_key("offer SOL")
        self.assertTrue(is_idempotency_key(k) and len(k) <= 128)
        self.assertNotEqual(k, new_idempotency_key("offer SOL"))
        for bad in ("a b", "", "x" * 129, None):
            self.assertFalse(is_idempotency_key(bad))
        keys = IdempotencyKeys()
        a = keys.key_for("offer:1")
        self.assertEqual(keys.key_for("offer:1"), a)
        self.assertNotEqual(keys.key_for("offer:2"), a)
        keys.done("offer:1")
        self.assertNotEqual(keys.key_for("offer:1"), a)
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "sub", "keys.json")
            first = IdempotencyKeys(FileKeyStore(path)).key_for("take:abc")
            self.assertEqual(IdempotencyKeys(FileKeyStore(path)).key_for("take:abc"), first)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        with self.assertRaises(ValueError):
            keys.key_for("")
        self.assertTrue(is_unknown_write_outcome(PoascanError("network error")))
        self.assertTrue(is_unknown_write_outcome(PoascanError("x", status=524)))
        self.assertFalse(is_unknown_write_outcome(PoascanError("x", status=409)))
        self.assertTrue(is_unknown_write_outcome(TimeoutError("t")))

    def test_expired_grace_and_late_fill(self):
        self.assertEqual(judge_fill({"watch": {"stage": "expired_locked", "filled": False}})["outcome"], "expired")
        self.assertEqual(judge_fill({"watch": {"stage": "cancelled", "filled": False}})["outcome"], "failed")
        clk, seen = Clock(), []
        r = mk(lambda n, req: js(W(stage="expired", filled=False)), clk).watch_fill(ID, use_stream=False, now=clk.now, expiry_grace=30, timeout=600, on_stage=seen.append)
        self.assertEqual((r.outcome, r.done), ("expired", False))
        self.assertTrue(30 <= r.elapsed_s < 120)
        self.assertEqual(len(seen), 1)
        self.assertRegex(seen[0]["at"], r"^\d{4}-\d\d-\d\dT")
        clk2 = Clock()
        r2 = mk(lambda n, req: js(W(stage="expired", filled=False, state_key="k") if n < 3 else {**W(stage="filled", filled=True), "payout": {"state": "verified"}}), clk2).watch_fill(
            ID, use_stream=False, now=clk2.now, expiry_grace=120)
        self.assertEqual((r2.outcome, r2.done), ("verified", True))
        clk3 = Clock()
        r3 = mk(lambda n, req: js(W(stage="expired", filled=False)), clk3).watch_fill(ID, use_stream=False, now=clk3.now, expiry_grace=600, timeout=20)
        self.assertEqual(r3.outcome, "expired")

    def test_on_stage_one_per_change_and_throwing_is_safe(self):
        clk, seen = Clock(), []

        def fn(n, req):
            st = "offered" if n <= 2 else "filled"
            return js({**W(stage=st, filled=st == "filled", state_key=f"k{n}"), "payout": {"state": "verified"}})

        def cb(e):
            seen.append(e)
            raise RuntimeError("boom")
        r = mk(fn, clk).watch_fill(ID, use_stream=False, now=clk.now, on_stage=cb)
        self.assertTrue(r.done)
        self.assertEqual([e["stage"] for e in seen], ["offered", "filled"])
        self.assertTrue(all(isinstance(e["at"], str) and e["source"] == "watch" for e in seen))

    def test_quote_to_take_fails_closed(self):
        good = mk(route(book([ask()]))).quote_to_take(ID)
        self.assertTrue(good["ok"])
        self.assertEqual(good["offer"]["pair"], "SOL-solana")
        self.assertTrue(any(s["step"] == "take and pay" and s["kind"] == "wallet" for s in good["steps"]))
        self.assertTrue(good["steps"][1]["url"].endswith("compose?quote_id=q1"))
        gone = mk(route(book([]))).quote_to_take(ID)
        self.assertEqual(gone["reasons"][0]["code"], "not_on_book")
        self.assertEqual(gone["steps"], [])
        self.assertIn("held", [r["code"] for r in mk(route(book([ask(held=True)]))).quote_to_take(ID)["reasons"]])
        self.assertIn("payout_not_verified", [r["code"] for r in mk(route(book([ask(payout={"state": "unknown"})]))).quote_to_take(ID)["reasons"]])
        self.assertFalse(mk(route(book([ask(payout=None)]))).quote_to_take(ID)["ok"])
        below = mk(route(book([ask()]), q={"quote_id": "q", "route": {"type": "none", "count": 0},
                                           "guard": {"flags": [{"code": "below_min", "msg": "Smallest offer is 1 SOL; offers fill whole"}]}})).quote_to_take(ID)
        self.assertEqual((below["ok"], below["result"]["kind"], below["result"]["smallest"]), (False, "below_minimum", 1.0))
        self.assertIn("swaps_unavailable", [r["code"] for r in mk(route(book([ask()]), st={"available": False})).quote_to_take(ID)["reasons"]])
        with self.assertRaises(ValueError):
            mk(route(book([]))).quote_to_take("zz")

    def test_preflight(self):
        # Hermetic: preflight reads minepoa swap-intents / swaps for other_taker_intent. Stub it so the test does not
        # depend on minepoa.com being up (it can answer 503 after a close or while indexing).
        mp = MinepoaClient()
        mp._opener = FakeOpener(lambda n, req: (200, [], {}) if "swap-intents" in req.full_url else (200, {"state": "open"}, {}))
        ok = mk(route(book([ask()]))).preflight(offer_id=ID, minepoa=mp)
        self.assertTrue(ok["ok"])
        self.assertEqual((ok["funding_need"]["need"], ok["nonce_rent"], ok["blockers"]), (0.012, 0.00106, []))
        self.assertIn("not_held", " ".join(mk(route(book([ask(held=True)]))).preflight(offer_id=ID, minepoa=mp)["blockers"]))
        self.assertIn("payout_verified", " ".join(mk(route(book([ask(payout={"state": "unknown"})]))).preflight(offer_id=ID, minepoa=mp)["blockers"]))
        self.assertIn("offer_listed", " ".join(mk(route(book([]))).preflight(offer_id=ID, minepoa=mp)["blockers"]))
        self.assertIn("swaps_available", " ".join(mk(route(book([ask()]), st={"available": False})).preflight(offer_id=ID, minepoa=mp)["blockers"]))
        self.assertFalse(mk(lambda n, req: js({"error": "x"}, 400)).preflight(offer_id=ID, minepoa=mp)["ok"])
        self.assertIn("time_left", " ".join(mk(route(book([ask(exp=int(time.time()) + 60)]))).preflight(offer_id=ID, minepoa=mp)["blockers"]))
        self.assertFalse(mk(lambda n, req: js({}, 500), Clock()).preflight()["ok"])

    def test_watch_ask_debounce(self):
        def full(asks, i):
            return ev("book", {"v": 1, **book(asks)}, i)
        text = ev("snapshot", {"v": 1, **book([ask()])}, 1) + ev("sync", {"book_state": "live"}) + ev("book", {"v": 2}, 2) + full([], 3) + full([ask()], 4) + full([], 5) + full([], 6) + ev("end", {})

        def run(state):
            def fn(n, req):
                u = req.full_url
                if "/stream" in u:
                    return sse(text)
                if "/status/" in u:
                    return js({"state": state})
                return js({}, 404)
            c = mk(fn)
            return [e["type"] for e in c.watch_ask(ID, confirm_s=0, now=lambda: time.monotonic() + 100)]
        self.assertEqual(run("filled"), ["present", "absent"])
        self.assertEqual(run("open"), ["present"])

    def test_wait_for_offer(self):
        clk, n = Clock(), {"n": 0}

        def fn(i, req):
            if "/book" in req.full_url:
                n["n"] += 1
                return js(book([ask(id="cd" * 32)] if n["n"] > 3 else []))
            return js({}, 404)
        hit = mk(fn, clk).wait_for_offer(pair="SOL-solana", maker="poa1M", now=clk.now, min_interval=30)
        self.assertTrue(hit["found"])
        self.assertEqual(hit["ask"]["id"], "cd" * 32)
        clk2, stages = Clock(), []

        def fn2(i, req):
            u = req.full_url
            if "/book" in u:
                return js(book([]))
            if "/agents/" in u:
                return js({"maker": {"offers": 0, "open": 0}})
            return js({}, 404)
        miss = mk(fn2, clk2).wait_for_offer(pair="SOL-solana", maker="poa1M", now=clk2.now, min_interval=60, diagnose_after=120, timeout=300,
                                            read_maker_chains=lambda m: {"solana": {"verified": False}}, on_stage=lambda e: stages.append(e["stage"]))
        self.assertFalse(miss["found"])
        self.assertEqual(miss["diagnosis"]["offers"], 0)
        self.assertIn("no verified address", miss["diagnosis"]["hint"])
        self.assertIn("diagnosis", stages)


if __name__ == "__main__":
    unittest.main()


class Sdk061Plan(unittest.TestCase):
    def test_file_state_store_alias_and_off_market_and_routable(self):
        self.assertIs(FileStateStore, FileKeyStore)
        cheap = ask(px=0.03, poa=1000, want=0.00003, id="11"*32)
        pricey = ask(px=0.48, poa=1000, want=0.00048)
        blocked = mk(route(book([cheap, pricey]))).quote_to_take(ID)
        self.assertFalse(blocked["ok"])
        self.assertIn("off_market", [r["code"] for r in blocked["reasons"]])
        allowed = mk(route(book([cheap, pricey]))).quote_to_take(ID, allow_off_market=True)
        self.assertTrue(allowed["ok"])
        mid = ask(px=0.12, poa=1000, want=0.00012)
        warned = mk(route(book([cheap, mid]))).quote_to_take(ID)
        self.assertTrue(warned["ok"])
        self.assertIn("off_market", [r["code"] for r in warned["warnings"]])
        bad = mk(route(book([ask(payout={"state": "verified", "routable": False, "address": "PAY"})]))).quote_to_take(ID)
        self.assertFalse(bad["ok"])
        self.assertIn("payout_not_verified", [r["code"] for r in bad["reasons"]])


class Sdk065Plan(unittest.TestCase):
    def test_book_unconfirmed_fails_closed(self):
        warm = {"warming": True, "retry_after_seconds": 15, "pairs": [{"key": "SOL|solana", "asks": [ask(payout={"state": "unknown"}, pay_to="OTHER")]}]}
        q = mk(route(warm)).quote_to_take(ID)
        self.assertFalse(q["ok"])
        self.assertIn("book_unconfirmed", [r["code"] for r in q["reasons"]])
        self.assertNotIn("payout_not_verified", [r["code"] for r in q["reasons"]])
        self.assertNotIn("not_on_book", [r["code"] for r in q["reasons"]])
        unconf = {"book_confirmed": False, "pairs": [{"key": "SOL|solana", "asks": [ask()]}]}
        q2 = mk(route(unconf)).quote_to_take(ID)
        self.assertFalse(q2["ok"])
        self.assertIn("book_unconfirmed", [r["code"] for r in q2["reasons"]])
        pf = mk(route(warm)).preflight(offer_id=ID)
        self.assertFalse(pf["ok"])
        self.assertTrue(any("book_unconfirmed" in b for b in pf["blockers"]))
        self.assertEqual(book_read_state(warm)["reason"], "book_unconfirmed")
        self.assertFalse(book_read_state({"pairs": []})["unconfirmed"])
