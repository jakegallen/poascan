import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import sys
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poascan
from poascan import errors as E
from poascan import flow as F
from poascan import alerts as A
from poascan.client import SwapClient, ScanClient, MinepoaClient
from test_hardening import FakeOpener

ID = "ab" * 32
SSE = {"Content-Type": "text/event-stream"}
ME = "poa1" + "q" * 40


def js(obj, status=200, headers=None):
    return (status, obj, headers or {})


def sse(text):
    return (200, text.encode(), SSE)


def ev(event, data, ident=None):
    return (f"id: {ident}\n" if ident is not None else "") + f"event: {event}\ndata: {json.dumps(data)}\n\n"


class Env:
    """One fake network for all three hosts. route(env, method, host, path, query, headers, body) returns js(...) or an Exception."""

    def __init__(self, route):
        self.route, self.log, self.writes = route, [], []

        def fn(n, req):
            u = urllib.parse.urlsplit(req.full_url)
            q = dict(urllib.parse.parse_qsl(u.query))
            h = {k.lower(): v for k, v in req.headers.items()}
            body = json.loads(req.data) if req.data else None
            path = u.path[7:] if u.netloc == "poaswap.io" and u.path.startswith("/api/v1/") else u.path
            rec = (req.get_method(), u.netloc, path, q, h, body)
            self.log.append(rec)
            if u.netloc == "minepoa.com" and ("/hosted/" in u.path or req.get_method() == "POST"):
                self.writes.append(rec)
            return self.route(self, *rec)
        self.fn = fn
        self.slept = []
        self.swap = SwapClient(sleep=self.slept.append)
        self.swap._opener = FakeOpener(fn)
        self.mp = MinepoaClient(sleep=self.slept.append)
        self.mp._opener = FakeOpener(fn)
        self.scan = ScanClient(sleep=self.slept.append)
        self.scan._opener = FakeOpener(fn)
        self.swap._minepoa, self.swap._scan = self.mp, self.scan

    def calls(self, path):
        return [r for r in self.log if r[2] == path]


READY = {"available": True, "trade_window": {"state": "ready", "light": "green", "safe_min_seconds_left": 1800, "next_close_in_s": 99999}}
EXP = int(time.time()) + 86400
FILL = "cd" * 32
ASK = {"id": ID, "offer_id": ID, "want": 0.1, "poa": 5.0, "payout": {"state": "verified", "address": "PAY"}, "held": False, "exp": EXP, "maker": {"addr": ME}}


def signer(ctx):
    return {"headers": {"Authorization": "Bearer test-token-123456"}}


def yes(p):
    return True


class Errors(unittest.TestCase):
    def test_parse_warming_defensive(self):
        self.assertFalse(E.parse_warming(None)["warming"])
        self.assertFalse(E.parse_warming("junk{")["warming"])
        w = E.parse_warming({"error": "loading_ledger", "phase": "replaying", "ready_eta_seconds": "120", "retry_after_seconds": -5})
        self.assertTrue(w["warming"])
        self.assertEqual((w["phase"], w["ready_eta_seconds"], w["retry_after_seconds"]), ("replaying", 120, None))
        self.assertEqual(E.parse_warming({"warming": True, "ready_eta_seconds": 10 ** 12})["ready_eta_seconds"], 86400 * 7)
        self.assertTrue(E.parse_warming(json.dumps({"node_warming": True}))["warming"])

    def test_classify(self):
        c = E.classify_error
        self.assertEqual(c(E.Unavailable("x", 503, None, 30, {"error": "warming"}, True))["kind"], "retryable")
        self.assertEqual(c(E.Unauthorized("no", 401))["kind"], "reauth")
        self.assertEqual(c(E.PoascanError("slot latched", 400, None, None, {"error": "slot latched"}))["kind"], "latched")
        self.assertEqual(c(E.Conflict("dup", 409))["kind"], "conflict")
        self.assertEqual(c(E.PoascanError("timed out"), write=True)["kind"], "unknown")
        self.assertEqual(c(E.PoascanError("timed out"))["kind"], "retryable")
        self.assertEqual(c(E.BadRequest("bad", 400))["kind"], "hard")
        self.assertEqual(c(E.PoascanError("x", 408))["kind"], "unknown")

    def test_normalize_fee(self):
        f = E.normalize_fee({"fee": {"bp": 100, "paid_by": "taker"}, "fill": {"fee": {"bp": 100, "poa": 0.05}}})
        self.assertEqual((f["bp"], f["pct"], f["poa"], f["mismatch"]), (100, 1.0, 0.05, []))
        self.assertIn("bp", E.normalize_fee({"fee": {"bp": 100}, "fill": {"fee": {"bp": 50}}})["mismatch"])
        self.assertIsNone(E.normalize_fee(None)["bp"])


class Stage(unittest.TestCase):
    def test_stages(self):
        s = F.offer_stage_of
        self.assertEqual(s({"state": "open"}), "open")
        self.assertEqual(s({"state": "open", "take_pending": True}), "taken")
        self.assertEqual(s({"state": "held", "receipt_waiting": True}), "payment_held_awaiting_receipt")
        self.assertEqual(s({"state": "held", "receipt_waiting": True}, {"broadcast": True}), "pending_receipt")
        self.assertEqual(s({"state": "open"}, {"intent": {"ref": "5U1r", "broadcast": False}}), "payment_held_awaiting_receipt")
        self.assertEqual(s({"state": "held", "receipt_ready": True}), "receipt_ready")
        self.assertEqual(s({"state": "filled"}), "fill_pending")
        self.assertEqual(s({"state": "filled", "fill_id": FILL}), "filled")
        self.assertEqual(s({"state": "filled", "payment_attestations": 1}), "attesting")
        self.assertEqual(s({"state": "paid", "payment_attestations": 1, "receipt_ready": True}), "attesting")
        self.assertEqual(s({"state": "filled", "fill_id": FILL, "taker_credit": {"state": "credited", "amount": 24750}}), "settled")
        self.assertNotEqual(s({"state": "filled", "fill_id": FILL, "poa_credit": {"final": True}}), "settled")
        self.assertEqual(s({"state": "expired"}), "expired")
        self.assertEqual(s({"state": "refunded"}), "refunded")
        self.assertEqual(s({"state": "weird"}), "taken")
        self.assertEqual(s(None), "unknown")


class Alerts(unittest.TestCase):
    def test_parse_and_canonical(self):
        a = A.parse_alert({"id": "e1", "seq": "3", "type": "offer.taken", "offer_id": ID, "role": "maker", "action_needed": True})
        self.assertEqual((a["seq"], a["known"], a["action_needed"], a["terminal"]), (3, True, True, False))
        self.assertIsNone(A.parse_alert({"type": "x"}))
        self.assertTrue(A.parse_alert({"id": 1, "type": "offer.filled"})["terminal"])
        self.assertEqual(A.canonical_json({"b": 1, "a": {"d": 2, "c": 3}}), '{"a":{"c":3,"d":2},"b":1}')

    def test_subscribe_signer_once(self):
        seen = []

        def sg(ctx):
            seen.append(ctx)
            return "SIG"
        e = Env(lambda env, m, h, p, q, hd, b: js({"id": "sub1", "token": "tok"}))
        r = A.subscribe_alerts(e.swap, ME, sg, offer=ID, nonce="abcdef12", created=1700000000)
        self.assertEqual(r["id"], "sub1")
        self.assertEqual(len(e.log), 1)
        self.assertEqual(e.log[0][5]["sig"], "SIG")
        self.assertEqual(e.log[0][5]["body"]["type"], "poaswap-swap-alerts-v1")
        self.assertEqual(seen[0]["canonical"], A.canonical_json(seen[0]["body"]))
        with self.assertRaises(ValueError):
            A.alert_subscription_body(ME, nonce="short")
        with self.assertRaises(E.FlowStopped):
            A.subscribe_alerts(e.swap, ME, lambda c: None)

    def test_subscribe_not_retried_on_503(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "warming"}, 503, {"Retry-After": "1"}))
        with self.assertRaises(E.PoascanError):
            A.subscribe_alerts(e.swap, ME, lambda c: "SIG")
        self.assertEqual(len(e.log), 1)

    def test_verify_signature(self):
        body = json.dumps({"id": "e1", "type": "offer.filled", "offer_id": ID}).encode()
        t = int(time.time())
        mac = hmac.new(b"sec", str(t).encode() + b"." + body, hashlib.sha256).hexdigest()
        a = A.verify_alert_signature("sec", body, {"POASwap-Signature": f"t={t},sha256={mac}"})
        self.assertEqual(a["type"], "offer.filled")
        with self.assertRaises(Exception):
            A.verify_alert_signature("sec", body, {"POASwap-Signature": f"t={t - 1000},sha256={mac}"})
        with self.assertRaises(Exception):
            A.verify_alert_signature("wrong", body, {"POASwap-Signature": f"t={t},sha256={mac}"})

    def test_sse_resume_dedupe_and_header(self):
        def route(env, m, h, p, q, hd, b):
            if p.endswith("/events"):
                return js({"events": [], "cursor": 0, "more": False})
            n = len(env.calls(p))
            if n == 1:
                return sse(ev("alert", {"id": "e1", "seq": 1, "type": "offer.taken", "offer_id": ID}, 1) + ev("alert", {"id": "e2", "seq": 2, "type": "payment.held", "offer_id": ID}, 2))
            return sse(ev("alert", {"id": "e2", "seq": 2, "type": "payment.held", "offer_id": ID}, 2) + ev("alert", {"id": "e3", "seq": 3, "type": "offer.filled", "offer_id": ID}, 3) + ev("end", {}))
        e = Env(route)
        got = [x["id"] for x in A.alert_events(e.swap, "sub1", "tok", base_backoff=0.0)]
        self.assertEqual(got, ["e1", "e2", "e3"])
        streams = e.calls("/swap-alerts/sub1/stream")
        self.assertGreaterEqual(len(streams), 2)
        self.assertEqual(streams[1][4].get("last-event-id"), "2")
        self.assertEqual(streams[0][4]["authorization"], "Bearer tok")
        self.assertNotIn("tok", streams[0][3].values())

    def test_replay_gap(self):
        def route(env, m, h, p, q, hd, b):
            if p.endswith("/events"):
                return js({"events": [{"id": "e9", "seq": 9, "type": "offer.listed"}], "cursor": 9, "more": False, "gap": True})
            return sse(ev("end", {}))
        e = Env(route)
        got = list(A.alert_events(e.swap, "sub1", "tok"))
        self.assertTrue(got[0]["resync"])
        self.assertEqual(got[1]["id"], "e9")


class Timing(unittest.TestCase):
    def test_window_states_and_503(self):
        e = Env(lambda env, m, h, p, q, hd, b: js(READY))
        w = F.window(e.swap)
        self.assertTrue(w["ready"])
        self.assertEqual(w["safe_min_seconds_left"], 1800)
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "loading_ledger", "phase": "replaying", "ready_eta_seconds": 600}, 503, {"Retry-After": "2"}))
        w = F.window(e.swap)
        self.assertEqual((w["state"], w["ready_eta_seconds"], w["defer"], w["ready"]), ("warming", 600, True, False))

    def test_wait_until_ready_and_timeout(self):
        def route(env, m, h, p, q, hd, b):
            n = len(env.calls("/swaps/status"))
            return js({"available": True, "trade_window": {"state": "epoch_closing" if n < 3 else "ready", "ready_eta_seconds": 60}})
        e = Env(route)
        w = F.wait_until_ready(e.swap, min_interval=1)
        self.assertTrue(w["ready"])
        self.assertGreaterEqual(len(e.slept), 2)
        e2 = Env(lambda env, m, h, p, q, hd, b: js({"available": True, "trade_window": {"state": "warming"}}))
        clk = [0.0]
        e2.swap._sleep = lambda s: clk.__setitem__(0, clk[0] + s)
        with self.assertRaises(E.WaitTimeout):
            F.wait_until_ready(e2.swap, timeout=100, min_interval=10, now=lambda: clk[0])

    def test_notices_optional(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/api/notices":
                return js({"active": [{"id": 1, "severity": "warn", "msg": "Planned upgrade restart tomorrow", "issued_ts": 1, "expires_ts": 2}]})
            return js(READY)
        e = Env(route)
        w = F.window(e.swap, notices=True)
        self.assertIn("upgrade", w["notice"]["text"])
        self.assertTrue(w["caution"])
        self.assertFalse(F.window(e.swap)["notice"])

    def test_preflight_defers_when_closing(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/swaps/status":
                return js({"available": True, "trade_window": {"state": "epoch_closing", "ready_eta_seconds": 900, "safe_min_seconds_left": 1800}})
            if p == "/book":
                return js({"pairs": [{"key": "SOL|solana", "asks": [ASK]}]})
            return js({"ready": True, "summary": {}})
        e = Env(route)
        pf = poascan.preflight(e.swap, offer_id=ID)
        self.assertFalse(pf["ok"])
        self.assertEqual(pf["defer"]["state"], "epoch_closing")


class Settle(unittest.TestCase):
    def test_settlement_and_refunds(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"offer_id": ID, "status": "filled", "payment_attestations": 2, "fill_attestations": 1, "escrow_refund": {"amount": 5, "epoch": 12, "close_ts": 99, "offer": ID, "maker": ME}})
            if p == f"/status/{ID}":
                return js({"state": "filled"})
            return js({}, 404)
        e = Env(route)
        s = F.settlement(e.swap, ID)
        self.assertTrue(s["payment_landed"])
        self.assertTrue(s["payment_landed_derived"])
        self.assertFalse(s["releases_escrow"])
        self.assertEqual(s["refunds"][0]["epoch"], 12)
        self.assertIsNone(s["refunds"][0]["refund_txid"])
        self.assertIsNone(s["attestations_needed"])
        self.assertEqual(s["stage"], "attesting")

    def test_payment_landed_unknown_not_false(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"offer_id": ID, "state": "open"}) if "/status/" in p else js({"offer_id": ID, "status": "open"}))
        self.assertIsNone(F.settlement(e.swap, ID)["payment_landed"])

    def test_refund_from_close_record(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"offer_id": ID})
            if p == "/api/v1/epoch/7/record":
                return js({"basis": {"escrow_refunds": [{"offer": ID, "maker": ME, "amount": 3}, {"offer": "cd" * 32, "maker": ME, "amount": 9}]}})
            return js({}, 404)
        e = Env(route)
        r = F.refunds_by_offer(e.swap, ID, epochs=[7])
        self.assertEqual([x["amount"] for x in r["refunds"]], [3])
        self.assertTrue(r["refunded"])
        self.assertEqual(r["refunds"][0]["epoch"], 7)


class Helpers(unittest.TestCase):
    def test_once_lock(self):
        l = F.once_lock()
        self.assertEqual(l.run("a", lambda: 1), 1)
        with self.assertRaises(E.FlowStopped):
            l.run("a", lambda: 2)
        with tempfile.TemporaryDirectory() as d:
            fl = F.OnceLock(F.FileLockStore(d))
            self.assertTrue(fl.acquire("x"))
            self.assertFalse(F.OnceLock(F.FileLockStore(d)).acquire("x"))
            self.assertEqual(oct(os.stat(os.path.join(d, os.listdir(d)[0])).st_mode & 0o777), "0o600")

    def test_redacting_logger(self):
        out = []
        lg = F.redacting_logger(lambda *a: out.append(" ".join(a)), secrets=["supersecretvalue"])
        lg.log("Authorization: Bearer abc123456789 supersecretvalue", {"token": "t", "n": 1, "u": "https://x/y?token=abc&a=1"})
        txt = out[0]
        for bad in ("abc123456789", "supersecretvalue", "token=abc"):
            self.assertNotIn(bad, txt)

    def test_poll_job_origin_and_unknown(self):
        def route(env, m, h, p, q, hd, b):
            return js({"status": "pending", "retry_after_seconds": 1})
        e = Env(route)
        with self.assertRaises(E.FlowStopped):
            F.poll_job(e.mp, signer, "j1", "https://evil.example/api/job/j1")
        self.assertEqual(len(e.log), 0)
        clk = [0.0]
        e.mp._sleep = lambda s: clk.__setitem__(0, clk[0] + s)
        r = F.poll_job(e.mp, signer, "j1", "/api/job/j1", now=lambda: clk[0], max_s=30)
        self.assertEqual(r["status"], "unknown")
        self.assertTrue(all(c[4].get("authorization") for c in e.log))
        self.assertTrue(e.slept == [] and clk[0] >= 5)

    def test_poll_job_expired_and_gone(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "job_expired"}, 408))
        self.assertEqual(F.poll_job(e.mp, signer, "j1")["status"], "unknown")
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "gone"}, 410))
        self.assertEqual(F.poll_job(e.mp, signer, "j1")["status"], "read_state")


class Writes(unittest.TestCase):
    def test_minepoa_never_retries_write(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "warming"}, 503, {"Retry-After": "1"}))
        with self.assertRaises(E.PoascanError):
            e.mp.request("GET", "/api/hosted/swap-cancel", {"offer": ID}, None, {"Authorization": "Bearer x"}, max_retries=0)
        self.assertEqual(len(e.log), 1)

    def test_read_fails_over(self):
        def route(env, m, h, p, q, hd, b):
            return js({"error": "warming"}, 503) if h == "minepoa.com" else js({"ok": True})
        e = Env(route)
        e.mp._opener = FakeOpener(e.fn)
        # the alternate client must share the fake opener too
        orig = MinepoaClient.read

        def read(self, path, query=None, headers=None):
            try:
                return self.request("GET", path, query, None, headers)
            except E.PoascanError:
                if self._alt is None:
                    self._alt = MinepoaClient(self._alt_base, sleep=lambda s: None)
                    self._alt._opener = FakeOpener(e.fn)
                return self._alt.request("GET", path, query, None, headers)
        MinepoaClient.read = read
        try:
            self.assertEqual(e.mp.read("/api/swaps"), {"ok": True})
        finally:
            MinepoaClient.read = orig
        self.assertEqual(e.log[-1][1], "minepoa.org")

    def test_release_one_never_writes(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": "REF1", "taker": "t", "receipt_ready": False, "broadcast": False}])
            if p == "/swaps/status":
                return js(READY)
            return js({}, 404)
        e = Env(route)
        r = F.release_one(e.swap, ID, "REF1", offers=[ID])
        self.assertTrue(r["ok"])
        self.assertFalse(r["sent"])
        self.assertFalse(F.release_one(e.swap, ID, "OTHER", offers=[ID])["ok"])
        with self.assertRaises(E.FlowStopped):
            F.release_one(e.swap, ID, "REF1", offers=[ID], send=lambda r: None)
        self.assertEqual(e.writes, [])
        self.assertFalse([r for r in e.log if "pending-receipts" in r[2]])

    def test_release_one_two_pending_fails(self):
        e = Env(lambda env, m, h, p, q, hd, b: js([{"ref": "A"}, {"ref": "B"}]) if "intents" in p else js(READY))
        self.assertFalse(F.release_one(e.swap, ID, "A", offers=[ID])["ok"])

    def test_reclaim_once_and_verify(self):
        state = {"s": "expired"}

        def route(env, m, h, p, q, hd, b):
            if p == f"/status/{ID}":
                return js({"state": state["s"]})
            if p == "/swaps/status":
                return js(READY)
            if p == "/api/hosted/swap-cancel":
                state["s"] = "cancelled"
                return js({"ok": True})
            if p == f"/api/swaps/{ID}":
                return js({"state": "cancelled"})
            return js({}, 404)
        e = Env(route)
        st = F.MemoryStateStore()
        r = F.reclaim(e.swap, ID, signer, yes, store=st, verify_every=0)
        self.assertEqual(r["status"], "verified")
        w = e.calls("/api/hosted/swap-cancel")
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0][4]["idempotency-key"], f"reclaim-{ID[:16]}")
        self.assertEqual(w[0][4]["authorization"], "Bearer test-token-123456")
        self.assertEqual(F.reclaim(e.swap, ID, signer, yes, store=st)["status"], "already_done")

    def test_reclaim_blocked_with_receipt_and_declined(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"state": "expired", "receipt_waiting": True}) if "/status/" in p else js(READY))
        self.assertEqual(F.reclaim(e.swap, ID, signer, yes)["status"], "blocked")
        e = Env(lambda env, m, h, p, q, hd, b: js({"state": "expired"}) if "/status/" in p else js(READY))
        self.assertEqual(F.reclaim(e.swap, ID, signer, lambda p: False)["status"], "declined")
        self.assertEqual(e.writes, [])
        with self.assertRaises(TypeError):
            F.reclaim(e.swap, ID, signer, None)

    def test_create_offer_safe_no_blind_retry(self):
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.1, ttl_seconds=3600, verified_address="So" + "1" * 40)
        self.assertTrue(plan["ok"], plan.get("reasons"))

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-offer":
                return js({"error": "gateway"}, 524)
            if p == "/api/swaps":
                return js([])
            return js(READY)
        e = Env(route)
        st = F.MemoryStateStore()
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st)
        self.assertEqual(r["status"], "unknown")
        r2 = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st)
        self.assertEqual(r2["status"], "pending_unknown")
        self.assertEqual(len(e.calls("/api/hosted/swap-offer")), 1)

    def test_create_offer_safe_found(self):
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.1, ttl_seconds=3600, verified_address="So" + "1" * 40)
        made = {"n": 0}

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-offer":
                made["n"] += 1
                return js({"error": "gateway"}, 524)
            if p == "/api/swaps":
                return js([{"offer_id": ID, "maker": ME, "poa": 5, "want_amount": 0.1, "created_ts": time.time() + 5}])
            return js(READY)
        e = Env(route)
        st = F.MemoryStateStore()
        F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st)
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st)
        self.assertEqual((r["status"], r["offer_id"]), ("found", ID))
        self.assertEqual(made["n"], 1)

    def test_create_offer_safe_v2_want_below_min_blocks_before_send(self):
        # S11.5 item 5: a v2 offer whose want is below the per-chain minimum is refused before approve or send
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.0005, ttl_seconds=3600, verified_address="So" + "1" * 40)
        self.assertTrue(plan["ok"], plan.get("reasons"))
        e = Env(lambda env, m, h, p, q, hd, b: js(READY))
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual((r["status"], r["v2"]["code"]), ("blocked", "v2_want_below_min"))
        self.assertEqual(r["v2"]["min_want"], "0.001")
        self.assertEqual(e.calls("/api/hosted/swap-offer"), [])

    def test_create_offer_safe_v2_non_native_asset_blocks(self):
        # a v2 offer must want the chain's native asset; USDC (the hosted default) is refused before send
        plan = poascan.maker_offer_plan("USDC-solana", 5, want_amount=1.0, ttl_seconds=3600, verified_address="So" + "1" * 40)
        self.assertTrue(plan["ok"], plan.get("reasons"))
        e = Env(lambda env, m, h, p, q, hd, b: js(READY))
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual((r["status"], r["v2"]["code"]), ("blocked", "v2_non_native_want"))
        self.assertEqual(e.calls("/api/hosted/swap-offer"), [])

    def test_create_offer_safe_v2_valid_sends(self):
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.01, ttl_seconds=3600, verified_address="So" + "1" * 40)

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-offer":
                return js({"offer_id": ID, "v": 2, "release": "attested"})
            if p == "/api/swaps":
                return js([])
            return js(READY)
        e = Env(route)
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual((r["status"], r["offer_id"]), ("created", ID))
        self.assertEqual(len(e.calls("/api/hosted/swap-offer")), 1)
        # poascan #323 item 1: the hosted request carried v: 2
        self.assertEqual(e.calls("/api/hosted/swap-offer")[0][3].get("v"), "2")

    def test_create_offer_safe_v2_fails_closed_unless_attested(self):
        # poascan #323 item 1: a v2 offer is reported created only when it confirms v: 2 AND release: attested
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.01, ttl_seconds=3600, verified_address="So" + "1" * 40)

        def make(offer_reply, explorer_reply=None):
            def route(env, m, h, p, q, hd, b):
                if p == "/api/hosted/swap-offer":
                    return js(offer_reply)
                if p == f"/api/explorer/tx/{ID}":
                    return explorer_reply if explorer_reply is not None else js({"error": "nope"}, 404)
                if p == "/api/swaps":
                    return js([])
                return js(READY)
            return Env(route)
        # reply confirms directly
        r = F.create_offer_safe(make({"offer_id": ID, "v": 2, "release": "attested"}).swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual(r["status"], "created")
        # reply silent but explorer confirms
        r = F.create_offer_safe(make({"offer_id": ID}, js({"id": ID, "type": "swap-offer", "v": 2, "release": "attested"})).swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual(r["status"], "created")
        # reply v1, explorer agrees v1 -> fail closed
        r = F.create_offer_safe(make({"offer_id": ID, "v": 1}, js({"id": ID, "type": "swap-offer", "v": 1})).swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual((r["status"], r["reason_code"]), ("v2_unverified", "swap_v2_unverified"))
        # v:2 but no release and explorer unreadable -> fail closed
        r = F.create_offer_safe(make({"offer_id": ID, "v": 2}).swap, plan, ME, signer, yes, store=F.MemoryStateStore(), v2=True)
        self.assertEqual((r["status"], r["reason_code"]), ("v2_unverified", "swap_v2_unverified"))

    def test_create_offer_safe_v2_recovery_verifies_via_explorer(self):
        # poascan #323 item 1: the recovery (found) path also confirms v: 2 + attested, from /api/explorer/tx
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.1, ttl_seconds=3600, verified_address="So" + "1" * 40)
        row = {"offer_id": ID, "maker": ME, "poa": 5, "want_amount": 0.1, "created_ts": time.time() + 5}

        def make(explorer_reply):
            seen = {"sent": False}

            def route(env, m, h, p, q, hd, b):
                if p == "/api/hosted/swap-offer":
                    seen["sent"] = True
                    return js({"error": "gateway"}, 524)
                if p == f"/api/explorer/tx/{ID}":
                    return explorer_reply
                if p == "/api/swaps":
                    return js([row]) if seen["sent"] else js([])
                return js(READY)
            return Env(route)
        # explorer confirms v2 + attested -> found
        e = make(js({"id": ID, "type": "swap-offer", "v": 2, "release": "attested"}))
        st = F.MemoryStateStore()
        F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st, v2=True)
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=st, v2=True)
        self.assertEqual((r["status"], r["offer_id"]), ("found", ID))
        # explorer says v1 -> fail closed
        e2 = make(js({"id": ID, "type": "swap-offer", "v": 1}))
        st2 = F.MemoryStateStore()
        F.create_offer_safe(e2.swap, plan, ME, signer, yes, store=st2, v2=True)
        r2 = F.create_offer_safe(e2.swap, plan, ME, signer, yes, store=st2, v2=True)
        self.assertEqual((r2["status"], r2["reason_code"]), ("v2_unverified", "swap_v2_unverified"))

    def test_create_offer_safe_v2_off_is_identical(self):
        # a want below the v2 minimum is NOT blocked when v2 is off: the v1 path sends as before (byte-identical)
        plan = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.0005, ttl_seconds=3600, verified_address="So" + "1" * 40)

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-offer":
                return js({"offer_id": ID})
            if p == "/api/swaps":
                return js([])
            return js(READY)
        e = Env(route)
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes, store=F.MemoryStateStore())
        self.assertEqual((r["status"], r["offer_id"]), ("created", ID))
        self.assertEqual(len(e.calls("/api/hosted/swap-offer")), 1)

    def test_reclaim_v2_in_grace_blocks_before_any_call(self):
        # S11.5 item 5: a v2 cancel is refused until expires_ts + swap_v2_settle_grace_s, before any read or send
        e = Env(lambda env, m, h, p, q, hd, b: js(READY))
        now_ts = 1_000_000
        r = F.reclaim(e.swap, ID, signer, yes, v2=True, expires_ts=now_ts, params={"swap_v2_settle_grace_s": 3600}, now=lambda: now_ts + 100)
        self.assertEqual((r["status"], r["code"]), ("blocked", "v2_cancel_in_grace"))
        self.assertEqual(r["cancel_after_ts"], now_ts + 3600)
        self.assertEqual(e.writes, [])

    def test_reclaim_v2_grace_unknown_fails_closed(self):
        # with the settle grace unreadable the guard blocks rather than cancel (nothing sent)
        e = Env(lambda env, m, h, p, q, hd, b: js(READY))
        r = F.reclaim(e.swap, ID, signer, yes, v2=True, expires_ts=1_000_000, params=None)
        self.assertEqual(r["status"], "blocked")
        self.assertEqual(e.writes, [])

    def test_reclaim_v2_past_grace_proceeds(self):
        state = {"s": "expired"}

        def route(env, m, h, p, q, hd, b):
            if p == f"/status/{ID}":
                return js({"state": state["s"]})
            if p == "/swaps/status":
                return js(READY)
            if p == "/api/hosted/swap-cancel":
                state["s"] = "cancelled"
                return js({"ok": True})
            if p == f"/api/swaps/{ID}":
                return js({"state": "cancelled"})
            return js({}, 404)
        e = Env(route)
        now_ts = 1_000_000
        r = F.reclaim(e.swap, ID, signer, yes, store=F.MemoryStateStore(), verify_every=0, v2=True, expires_ts=now_ts, params={"swap_v2_settle_grace_s": 3600}, now=lambda: now_ts + 4000)
        self.assertEqual(r["status"], "verified")
        self.assertEqual(len(e.calls("/api/hosted/swap-cancel")), 1)


def take_route(state, fail_take=None, key_log=None):
    def route(env, m, h, p, q, hd, b):
        if p == "/swaps/status":
            return js(READY)
        if p == "/book":
            return js({"pairs": [{"key": "SOL|solana", "asks": [ASK]}]})
        if p == "/quote":
            return js({"quote_id": "q1", "route": {"type": "single", "count": 1}, "guard": {"flags": []}, "summary": {"fee": {"bp": 100, "pct": 1, "poa": 0.05, "paid_by": "taker"}}})
        if p == "/compose":
            return js({"ready": True, "summary": {"funding": {}, "sol_needed": {"nonce_rent": 0.001}}, "quote_id": "q1"})
        if p == "/api/swaps":
            return js([{"offer_id": ID, "want": {"amount": 0.1, "to": "PAY"}, "want_amount": 0.1, "poa": 5.0, "expires_ts": EXP}])
        if p == "/api/hosted/swap-take":
            if key_log is not None:
                key_log.append(hd.get("idempotency-key"))
            if fail_take:
                r = fail_take(env)
                if r:
                    return r
            state["takes"] = state.get("takes", 0) + 1
            if state["takes"] == 1:
                state["s"] = "held"
                return js({"ok": True, "receipt_ready": False})
            state["s"] = "filled"
            return js({"ok": True})
        if p == f"/api/swap-intents/{ID}":
            return js([{"ref": "R", "taker": "t", "receipt_ready": state.get("s") == "held" and state.get("signed", True), "broadcast": True}])
        if p == f"/status/{ID}":
            s = state.get("s", "open")
            return js({"state": "filled", "fill_id": FILL} if s == "filled" else {"state": "open", "take_pending": True, "receipt_ready": True} if s == "held" else {"state": "open"})
        # poascan #323 item 2: an offer's version is read from /api/explorer/tx; default it to a readable v1 swap-offer so v1 flows
        # proceed (tests that need a v2 or an unreadable version override this).
        if p == f"/api/explorer/tx/{ID}":
            return js({"id": ID, "type": "swap-offer", "v": 1})
        return js({}, 404)
    return route


class TakeFlow(unittest.TestCase):
    def run_flow(self, e, **kw):
        kw.setdefault("poll", 1)
        kw.setdefault("recheck", True)
        return F.take_flow(e.swap, ID, kw.pop("signer", signer), kw.pop("approve", yes), **kw)

    def test_happy_path(self):
        state, keys, intents = {}, [], []
        e = Env(take_route(state, key_log=keys))
        r = self.run_flow(e, approve=lambda p: intents.append(p) or True)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(len(keys), 2)
        self.assertEqual(intents[0]["kind"], "take")
        self.assertIn("fee", intents[0])
        for w in e.writes:
            self.assertEqual(w[4]["authorization"], "Bearer test-token-123456")
            self.assertNotIn("test-token", json.dumps(w[3]))

    def test_s11_4b_refuses_fresh_hosted_take_of_v2_offer(self):
        state = {}
        base = take_route(state)

        def route(env, m, h, p, q, hd, b):
            if p == f"/api/explorer/tx/{ID}":
                return js({"id": ID, "type": "swap-offer", "v": 2})
            return base(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        r = self.run_flow(e, store=st, offer_version_cache={})
        self.assertEqual(r["status"], "unsupported")
        self.assertEqual(r["reason_code"], F.HOSTED_V2_POLL_UNAVAILABLE)
        self.assertEqual(F.HOSTED_V2_POLL_UNAVAILABLE, "hosted_v2_poll_unavailable")
        self.assertTrue(r["swap_v2"])
        self.assertEqual(len(e.calls("/api/hosted/swap-take")), 0)   # the take was never sent
        self.assertIsNone(st.get(f"take:{ID}"))                       # and nothing was written to the store
        d = self.run_flow(e, dry_run=True, offer_version_cache={})
        self.assertEqual(d["reason_code"], F.HOSTED_V2_POLL_UNAVAILABLE)

    def test_s11_4b_unreadable_version_fails_closed(self):
        # poascan #323 item 2: an unreadable /api/explorer/tx now fails closed with swap_v2_unverified, never a v1 take
        for explorer in (js({"error": "nope"}, 404), js({"error": "warming"}, 503), js("not a dict", 200)):
            state, keys = {}, []
            base = take_route(state, key_log=keys)

            def route(env, m, h, p, q, hd, b, _ex=explorer):
                if p == f"/api/explorer/tx/{ID}":
                    return _ex
                return base(env, m, h, p, q, hd, b)
            e = Env(route)
            st = F.MemoryStateStore()
            r = self.run_flow(e, store=st, offer_version_cache={})
            self.assertEqual(r["status"], "unsupported")
            self.assertEqual(r["reason_code"], "swap_v2_unverified")
            self.assertEqual(len(e.calls("/api/hosted/swap-take")), 0)   # the take was never sent
            self.assertIsNone(st.get(f"take:{ID}"))                       # and nothing was written to the store

    def test_crash_resume_same_key_never_twice(self):
        state, keys = {}, []
        e = Env(take_route(state, key_log=keys))
        st = F.MemoryStateStore()
        calls = {"n": 0}

        def crashing(ctx):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("process died")
            return signer(ctx)
        with self.assertRaises(RuntimeError):
            self.run_flow(e, store=st, signer=crashing)
        saved = st.get(f"take:{ID}")
        self.assertEqual(saved["stage"], "taking")
        key = saved["key"]
        self.assertEqual(e.writes, [])   # the crash was before the send
        r = self.run_flow(e, store=st)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(set(keys), {key})
        self.assertLessEqual(state["takes"], 2)

    def test_resume_after_take_visible_does_not_retake(self):
        state, keys = {"s": "held", "takes": 1}, []
        e = Env(take_route(state, key_log=keys))
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", {"v": 1, "offer": ID, "key": "take-abcd-1", "stage": "taking", "take_attempts": 1, "complete_attempts": 0, "history": [], "intent": {}})
        r = self.run_flow(e, store=st)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(keys, ["take-abcd-1"])   # only the complete, same key: no second take

    def test_401_reauth_stops(self):
        e = Env(take_route({}, fail_take=lambda env: js({"error": "unauthorized"}, 401)))
        with self.assertRaises(E.ReauthRequired):
            self.run_flow(e)
        self.assertEqual(len(e.calls("/api/hosted/swap-take")), 1)

    def test_074_origin_timeout_settles_and_adopts_late_intent(self):
        state, keys, reads, slept = {}, [], {"n": 0, "after": None}, []
        inner = take_route(state, fail_take=lambda env: js({"error": "origin_timeout"}, 503), key_log=keys)

        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swap-intents/{ID}" and keys:
                reads["n"] += 1
                if reads["n"] < 3:
                    return js([])
            return inner(env, m, h, p, q, hd, b)
        e = Env(route)
        r = self.run_flow(e, store=F.MemoryStateStore(), settle_sleep=slept.append, receipt_timeout=1, fill_timeout=1)
        self.assertNotEqual(r["status"], "not_accepted")
        self.assertEqual(len(e.calls("/api/hosted/swap-take")), 1)
        self.assertGreaterEqual(reads["n"], 3)
        self.assertTrue(slept and all(x <= 5 for x in slept))

    def test_503_not_accepted_then_resume_same_key(self):
        state, keys = {}, []
        first = {"d": True}

        def fail(env):
            if first["d"]:
                first["d"] = False
                return js({"error": "loading_ledger"}, 503, {"Retry-After": "5"})
        e = Env(take_route(state, fail_take=fail, key_log=keys))
        st = F.MemoryStateStore()
        r = self.run_flow(e, store=st)
        self.assertEqual(r["status"], "not_accepted")
        self.assertEqual(len(e.calls("/api/hosted/swap-take")), 1)
        r = self.run_flow(e, store=st)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(len(set(keys)), 1)

    def test_latched_hard_stop(self):
        e = Env(take_route({}, fail_take=lambda env: js({"error": "slot latched"}, 400)))
        with self.assertRaises(E.SlotLatched):
            self.run_flow(e)

    def test_timeout_is_unknown_and_max_two_sends(self):
        state, keys = {}, []

        def fail(env):
            return js({"error": "gateway"}, 524)
        e = Env(take_route(state, fail_take=fail, key_log=keys))
        st = F.MemoryStateStore()
        self.assertEqual(self.run_flow(e, store=st)["status"], "unknown")
        self.run_flow(e, store=st)
        r = self.run_flow(e, store=st)
        self.assertEqual(r["status"], "unknown")
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(set(keys)), 1)

    def test_declined_sends_nothing(self):
        e = Env(take_route({}))
        r = self.run_flow(e, approve=lambda p: {"ok": False, "reason": "over cap"})
        self.assertEqual(r["status"], "declined")
        self.assertEqual(e.writes, [])
        with self.assertRaises(TypeError):
            F.take_flow(e.swap, ID, signer, None)

    def test_defer_when_window_closed(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/swaps/status":
                return js({"available": True, "trade_window": {"state": "epoch_closing", "ready_eta_seconds": 900}})
            return js({}, 404)
        e = Env(route)
        r = self.run_flow(e, wait_ready=False)
        self.assertEqual(r["status"], "deferred")
        self.assertEqual(e.writes, [])

    def test_202_job(self):
        state = {}
        base = take_route(state)

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take" and not state.get("took"):
                state["took"] = True
                state["s"], state["takes"] = "held", 1
                return js({"job_id": "J1", "poll_url": "/api/job/J1", "retry_after_seconds": 5}, 202)
            if p == "/api/job/J1":
                return js({"status": "done", "ok": True})
            return base(env, m, h, p, q, hd, b)
        e = Env(route)
        self.assertEqual(self.run_flow(e)["status"], "filled")
        self.assertTrue(e.calls("/api/job/J1"))

    def test_wait_for_alert_driven_with_poll_fallback(self):
        state = {"n": 0}

        def route(env, m, h, p, q, hd, b):
            if p == f"/status/{ID}":
                state["n"] += 1
                return js({"state": "filled", "fill_id": FILL} if state["n"] >= 2 else {"state": "open"})
            if p.endswith("/events"):
                return js({"events": [], "cursor": 0, "more": False})
            if p.endswith("/stream"):
                return sse(ev("alert", {"id": "e1", "seq": 1, "type": "offer.filled", "offer_id": ID}, 1) + ev("end", {}))
            return js({}, 404)
        e = Env(route)
        r = F.wait_for(e.swap, ID, "filled", alerts={"id": "sub1", "token": "tok"}, poll=5, timeout=60)
        self.assertTrue(r["reached"])
        e2 = Env(route)
        state["n"] = 0
        r = F.wait_for(e2.swap, ID, "filled", poll=1, timeout=60)
        self.assertTrue(r["reached"])
        self.assertEqual(r["via"], "poll")

    def test_wait_for_latched_and_reauth(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "slot latched"}, 400))
        with self.assertRaises(E.SlotLatched):
            F.wait_for(e.swap, ID, "filled", timeout=5)
        e = Env(lambda env, m, h, p, q, hd, b: js({"error": "no"}, 401))
        with self.assertRaises(E.Unauthorized):
            F.wait_for(e.swap, ID, "filled", timeout=5)


class Spec113(unittest.TestCase):
    def test_union_and_attesting(self):
        self.assertEqual(list(A.ALERT_TYPES), ["offer.listed", "offer.taken", "offer.held", "payment.held", "payment.attesting", "receipt.waiting", "receipt.signed", "offer.filled",
                                               "offer.settled", "offer.expired", "offer.cancelled", "offer.refunded", "network.warming", "network.ready", "epoch.closing", "test"])
        a = A.parse_alert({"id": "e1", "type": "payment.attesting", "attestations": 2, "required": 5, "trade_window": {"state": "ready"}})
        self.assertEqual((a["known"], a["attestations"], a["required"], a["trade_window"]["state"]), (True, 2, 5, "ready"))
        self.assertIsNone(A.parse_alert({"id": "e2", "type": "payment.attesting", "attestations": 1})["required"])
        self.assertTrue(A.parse_alert({"id": "e3", "type": "offer.settled"})["terminal"])
        u = A.parse_alert({"id": "e4", "type": "offer.brand_new"})
        self.assertEqual((u["known"], u["type"], u["raw"]["type"]), (False, "offer.brand_new", "offer.brand_new"))

    def test_window_note(self):
        e = Env(lambda env, m, h, p, q, hd, b: js({"available": True, "trade_window": {"state": "recovering", "note": "Advice only."}}))
        w = F.window(e.swap)
        self.assertEqual((w["state"], w["note"], w["caution"]), ("recovering", "Advice only.", True))

    def test_settlement_required_from_minepoa_status(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"offer_id": ID, "status": "held", "payment_landed": False, "payment_attestations": 0})
            if p == f"/status/{ID}":
                return js({"state": "open", "take_pending": True})
            if p == "/api/status":
                return js({"K": 5})
            return js({}, 404)
        e = Env(route)
        s = F.settlement(e.swap, ID)
        self.assertEqual((s["attestations_needed"], s["attestations_needed_source"]), (5, "minepoa_status"))
        s2 = F.settlement(e.swap, ID, required=7)
        self.assertEqual((s2["attestations_needed"], s2["attestations_needed_source"]), (7, "api"))
        e2 = Env(lambda env, m, h, p, q, hd, b: js({"offer_id": ID, "status": "held"}) if "/swaps/" in p else js({}, 404))
        self.assertIsNone(F.settlement(e2.swap, ID)["attestations_needed"])

    def test_wait_for_offer_uses_verified_chains(self):
        def run(vc, reader):
            clk = [0.0]

            def route(env, m, h, p, q, hd, b):
                if p == "/book":
                    return js({"pairs": [{"key": "SOL|solana", "asks": []}]})
                if p.startswith("/agents/"):
                    return js({"maker": {"offers": 0, "open": 0}, "verified_chains": vc})
                return js({}, 404)
            e = Env(route)
            e.swap._sleep = lambda s: clk.__setitem__(0, clk[0] + s)
            return poascan.wait_for_offer(e.swap, "SOL-solana", maker="poa1M", min_interval=60, diagnose_after=120, timeout=300, read_maker_chains=reader, now=lambda: clk[0])
        called = []
        r = run({"solana": {"address": "S", "verified": True}, "ethereum": None, "source": "x", "note": "n"}, lambda m: called.append(m) or {})
        self.assertEqual((called, r["diagnosis"]["chains_source"]), ([], "verified_chains"))
        r = run({"solana": None, "ethereum": None, "source": "x", "note": "not cached"}, lambda m: called.append(m) or {"solana": {"verified": False}})
        self.assertEqual((len(called), r["diagnosis"]["chains"]), (1, {"solana": {"verified": False}}))


class Siblings(unittest.TestCase):
    def test_client_has_minepoa_and_version(self):
        c = poascan.Client()
        self.assertIsInstance(c.minepoa, MinepoaClient)
        self.assertEqual(c.minepoa.base_url, "https://minepoa.com")
        self.assertEqual(poascan.__version__, "0.10.3")

    def test_maker_plan_alerts(self):
        p = poascan.maker_offer_plan("SOL-solana", 5, want_amount=0.1, ttl_seconds=3600, verified_address="So" + "1" * 40)
        self.assertIn("offer.taken", p["alerts"]["events"])

    def test_examples_never_hold_keys(self):
        d = os.path.join(os.path.dirname(__file__), "..", "examples")
        for f in os.listdir(d):
            with open(os.path.join(d, f)) as fh:
                t = fh.read()
            self.assertNotRegex(t, r"(?i)(private_key|mnemonic|secret_key)\s*=")
            self.assertNotRegex(t, r"[?&](token|secret|key)=")



class Sdk061(unittest.TestCase):
    def test_fill_pending_then_filled_and_watchdog_names_attestation_gap(self):
        from poascan.plan import stuck_clock
        evs = []
        now = {"t": 0}
        obs = stuck_clock(stuck_after=20, on_stuck=evs.append, on_awaiting_attestation=evs.append, now=lambda: now["t"])
        obs("fill_pending")
        now["t"] = 21
        ev = obs("fill_pending")
        self.assertEqual(ev["kind"], "stuck")
        evs.clear()
        now["t"] = 0
        obs = stuck_clock(stuck_after=20, on_stuck=evs.append, on_awaiting_attestation=evs.append, now=lambda: now["t"])
        obs("attesting", {"awaiting_attestation": True, "n": 1, "k": 5})
        now["t"] = 21
        ev = obs("attesting", {"awaiting_attestation": True, "n": 1, "k": 5})
        self.assertEqual(ev["kind"], "awaiting_attestation")
        self.assertIn("1/5", ev["message"])
        self.assertFalse(any(x["kind"] == "stuck" for x in evs))

    def test_settlement_envelope_string_atts_cancel_refund_credited_and_awaiting(self):
        RID = "9f947596" + "ab" * 28
        TX = "5d12c2eb" + "cd" * 28
        self.assertEqual(F.refunds_from_status({"refund": {"txid": TX}}, RID)[0]["refund_txid"], TX)
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"offer": {"offer_id": ID, "status": "held", "payment_attestations": 1, "fill_attestations": '[{"id":"a"}]', "poa_credit": {"state": "final", "txid": FILL, "final": True}, "taker_credit": None, "fill_txid": FILL}, "events": [], "meta": {}})
            if p == f"/status/{ID}":
                return js({"state": "paid", "found": True, "payment_attestations": 1})
            if p == "/api/status":
                return js({"K": 5})
            return js({}, 404)
        e = Env(route)
        s = F.settlement(e.swap, ID)
        self.assertEqual(s["stage"], "attesting")
        self.assertEqual(s["payment_attestations"], 1)
        self.assertEqual(s["fill_attestations"], 1)
        self.assertTrue(s["awaiting_attestation"])
        self.assertIn("1/5", s["awaiting_attestation_reason"])
        self.assertFalse(s["credited"])
        self.assertTrue(s["money_moved"])
        self.assertEqual(F.unwrap_swap_row({"offer": {"offer_id": ID, "fill_txid": FILL}, "events": []})["fill_txid"], FILL)
        def route_ref(env, m, h, p, q, hd, b):
            if p == f"/status/{ID}":
                return js({"state": "cancelled", "found": True, "refund": {"state": "refunded", "txid": TX}})
            if p == f"/api/v1/swaps/{ID}":
                return js({"offer_id": ID, "status": "cancelled"})
            return js({}, 404)
        cxl = F.settlement(Env(route_ref).swap, ID)
        self.assertEqual(cxl["stage"], "refunded")
        self.assertEqual(cxl["refunded"], True)
        self.assertEqual(cxl["refunds"][0]["refund_txid"], TX)
        def route2(env, m, h, p, q, hd, b):
            row = {"offer_id": ID, "status": "filled", "payment_attestations": 5, "taker_credit": {"state": "credited", "txid": "credit-tx", "at": "2026-12-03T20:00:00Z"}, "fill_txid": FILL}
            if p == f"/api/v1/swaps/{ID}":
                return js(row)
            if p == f"/status/{ID}":
                return js({"state": "filled", "found": True, "fill_id": FILL, "payment_attestations": 5, "taker_credit": row["taker_credit"]})
            return js({}, 404)
        s2 = F.settlement(Env(route2).swap, ID)
        self.assertTrue(s2["credited"])
        self.assertEqual(s2["credit_txid"], "credit-tx")
        self.assertFalse(s2["awaiting_attestation"])
        self.assertEqual(s2["stage"], "settled")

    def test_release_one_fails_closed_and_caution_is_bool(self):
        e = Env(lambda env, m, h, p, q, hd, b: js([{"ref": "REF1", "receipt_ready": False}]) if "intents" in p else js(READY))
        r = F.release_one(e.swap, ID, "REF1")
        self.assertFalse(r["ok"])
        self.assertTrue(any("agent" in x or "offers" in x for x in r["reasons"]))
        w = F.window(Env(lambda *a: js(READY)).swap)
        self.assertIsInstance(w["caution"], bool)
        self.assertFalse(w["caution"])

    def test_quote_pins_and_take_flow_dry_run_and_key(self):
        e = Env(take_route({}))
        plan = poascan.quote_to_take(e.swap, ID)
        self.assertEqual(plan["offer"]["pay_to"], "PAY")
        self.assertEqual(plan["offer"]["amount"], 0.1)
        self.assertEqual(plan["offer"]["expires_ts"], EXP)
        r = F.take_flow(e.swap, ID, signer, yes, dry_run=True, key="take-fixed-key-061xxxx", poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(r["key"], "take-fixed-key-061xxxx")
        self.assertEqual(e.writes, [])
        self.assertEqual(r["intent"]["pay_to"], "PAY")

    def test_alerts_get_test_remove_and_on_event_abort(self):
        self.assertIn("test", A.ALERT_TYPES)
        seen = []
        def route(env, m, h, p, q, hd, b):
            if p.endswith("/swap-alerts/sa_1/test"):
                seen.append("test"); return js({"ok": True})
            if p.endswith("/swap-alerts/sa_1") and m == "GET":
                seen.append("get"); return js({"id": "sa_1"})
            if p.endswith("/swap-alerts/sa_1") and m == "DELETE":
                seen.append("remove"); return js({"ok": True})
            return js({}, 404)
        e = Env(route)
        A.alerts_get(e.swap, "sa_1", "tok-abcdef")
        A.alerts_test(e.swap, "sa_1", "tok-abcdef")
        A.alerts_remove(e.swap, "sa_1", "tok-abcdef")
        self.assertEqual(seen, ["get", "test", "remove"])
        self.assertFalse(any("tok-abcdef" in (r[3] or {}) or "tok-abcdef" in r[2] for r in e.log))
        stop = threading.Event()
        stop.set()
        A.on_event(e.swap, "sa_1", "tok-abcdef", lambda ev: None, stop=stop)

    def test_create_offer_safe_test_flag_and_off_market(self):
        plan = poascan.maker_offer_plan("SOL-solana", 1000, want_amount=0.00048, ttl_seconds=3600, verified_address="So" + "1" * 40)
        self.assertTrue(plan["ok"], plan.get("reasons"))
        cheap = {"id": "11" * 32, "poa": 1000, "want": 0.00003, "px": 0.03}
        calls = []
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-offer":
                calls.append(q); return js({"offer_id": ID})
            if p == "/book":
                return js({"pairs": [{"key": "SOL|solana", "asks": [cheap]}]})
            if p == "/api/swaps":
                return js([])
            return js(READY)
        e = Env(route)
        r = F.create_offer_safe(e.swap, plan, ME, signer, yes)
        self.assertEqual(r["status"], "blocked")
        e2 = Env(route)
        r2 = F.create_offer_safe(e2.swap, plan, ME, signer, yes, allow_off_market=True, test=True)
        self.assertIn(r2["status"], ("created", "pending", "found"))
        self.assertTrue(any((q or {}).get("test") in (True, "true", "True") or "test" in (q or {}) for q in calls))

    def test_dry_run_never_writes_and_leftover_approved_revalidates(self):
        state = {}
        e = Env(take_route(state))
        st = F.MemoryStateStore()
        seen = []
        r = F.take_flow(e.swap, ID, signer, lambda p: seen.append(p) or True, store=st, dry_run=True, key="take-fixed-key-062xxxx", poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(state.get("takes", 0), 0)
        self.assertIsNone(st.get(f"take:{ID}"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["maker"], ME)
        self.assertEqual(seen[0]["pay_to"], "PAY")
        leftover = {"v": 1, "offer": ID, "key": "take-fixed-key-062xxxx", "stage": "approved", "take_attempts": 0, "complete_attempts": 0, "history": [], "payment_ref": None, "intent": {"offer": ID, "pay_to": "PAY"}}
        st.set(f"take:{ID}", leftover)
        seen2 = []
        live = F.take_flow(e.swap, ID, signer, lambda p: seen2.append(p) or False, store=st, key="take-fixed-key-062xxxx", poll=1)
        self.assertEqual(live["status"], "declined")
        self.assertEqual(state.get("takes", 0), 0)
        self.assertEqual(len(seen2), 1)
        self.assertEqual(seen2[0]["maker"], ME)

    def test_approve_intent_has_maker_and_off_market_warning(self):
        cheap = "ef" * 32
        def route(env, m, h, p, q, hd, b):
            if p == "/book":
                other = dict(ASK, id=cheap, offer_id=cheap, want=0.02)
                return js({"pairs": [{"key": "SOL|solana", "asks": [ASK, other]}]})
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        seen = []
        r = F.take_flow(e.swap, ID, signer, lambda p: seen.append(p) or True, dry_run=True, poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["maker"], ME)
        self.assertTrue(seen[0].get("off_market_warning") or seen[0].get("offMarketWarning"))
        self.assertRegex(seen[0]["off_market_warning"] or "", r"x the best same-side ask")
        self.assertTrue(any(w.get("code") == "off_market" for w in (seen[0].get("warnings") or [])))
        self.assertEqual(e.writes, [])





    def test_hosted_hold_saves_payment_ref_and_flags_payment_not_broadcast_only_after_receipt_and_watchdog(self):
        self.assertEqual(F.payment_ref_from({"ok": True, "ref": "5U1rFke9xxx"}), "5U1rFke9xxx")
        self.assertIs(F.broadcast_of({"broadcast": False}), False)
        self.assertTrue(F.receipt_signed_of({"receipt_ready": True}))
        state = {"s": "open", "signed": False, "broadcast": False, "takes": 0}

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                state["takes"] = state.get("takes", 0) + 1
                state["s"] = "held"
                return js({"ok": True, "ref": "5U1rFke9xxx"})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": "5U1rFke9xxx", "taker": "t", "receipt_ready": state.get("signed") is True, "broadcast": state.get("broadcast")}])
            if p == f"/status/{ID}":
                s = state.get("s", "open")
                if s == "ready":
                    return js({"state": "held", "receipt_ready": True, "take_pending": True})
                if s == "held":
                    return js({"state": "held", "take_pending": True, "receipt_waiting": True})
                return js({"state": "open"})
            return take_route(state)(env, m, h, p, q, hd, b)

        e = Env(route)
        st = F.MemoryStateStore()
        calls = []

        def sig(ctx):
            calls.append(ctx["kind"])
            return {"headers": {"Authorization": "Bearer test-token-123456"}}

        r = F.take_flow(e.swap, ID, sig, yes, store=st, poll=1, receipt_timeout=1)
        self.assertEqual(r["status"], "waiting")
        self.assertEqual(r["stage"], "payment_held_awaiting_receipt")
        self.assertEqual(r["payment_ref"], "5U1rFke9xxx")
        self.assertIs(r["broadcast"], False)
        self.assertEqual(calls, ["take"])
        self.assertRegex(" ".join(r["reasons"]), r"receipt is not ready")

        s = F.settlement(e.swap, ID)
        self.assertEqual(s["stage"], "payment_held_awaiting_receipt")
        self.assertIs(s["broadcast"], False)
        self.assertEqual(s["payment_ref"], "5U1rFke9xxx")
        self.assertTrue(s["take_in_progress"])
        self.assertFalse(s["payment_not_broadcast"])

        state["s"] = "ready"
        state["signed"] = True
        r2 = F.take_flow(e.swap, ID, sig, yes, store=st, poll=1, stuck_after=60)
        self.assertEqual(r2["status"], "awaiting_taker_broadcast")  # 0.6.7
        self.assertEqual(r2["would"], "complete")
        self.assertIs(r2["broadcast"], False)
        self.assertEqual(r2["payment_ref"], "5U1rFke9xxx")
        self.assertEqual(calls, ["take"])

        rec = st.get(f"take:{ID}")
        rec["receipt_ready_at"] = 0
        st.set(f"take:{ID}", rec)
        r3 = F.take_flow(e.swap, ID, sig, yes, store=st, poll=1, now=lambda: 100, stuck_after=0)
        self.assertEqual(r3["status"], "awaiting_taker_broadcast_timeout")  # 0.6.7
        self.assertTrue(r3["timed_out"])
        self.assertEqual(r3["would"], "complete")
        self.assertEqual(calls, ["take"])

        s3 = F.settlement(e.swap, ID)
        self.assertTrue(s3["payment_not_broadcast"])
        self.assertIs(s3["broadcast"], False)
        self.assertEqual(s3["stage"], "awaiting_taker_broadcast")  # 0.6.7: receipt signed, payment still held

    def test_settlement_shows_take_in_progress_from_minepoa_intent(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": "5U1rFke9xxx", "taker": "t", "receipt_ready": False, "broadcast": False}])
            if p == f"/status/{ID}":
                return js({"state": "open", "found": True})
            if p.startswith("/api/v1/swaps/"):
                return js({"offer_id": ID, "status": "open"})
            return js(READY) if p in ("/swaps/status", "/api/status") else js({}, 404)
        s = F.settlement(Env(route).swap, ID)
        self.assertNotEqual(s["stage"], "open")
        self.assertEqual(s["stage"], "payment_held_awaiting_receipt")
        self.assertTrue(s["take_in_progress"])
        self.assertIs(s["broadcast"], False)
        self.assertEqual(s["payment_ref"], "5U1rFke9xxx")
        self.assertFalse(s["payment_not_broadcast"])



PAY135 = "5UT6BLZB5FatKj63uhwf6LYkuvT8YZ74bhGqLrvp64QoZAn5EckuzroJnxb1Bq9w5Yp6NsstppXM5kGhWLkbDeMi"
FILL135 = "1862123542c40ac214ced36c26187cc8a576a66f7824a90e5a49fe17e53fb6f4"


class Sdk064(unittest.TestCase):
    def test_fill_txid_of_ignores_broadcast_sig(self):
        self.assertIsNone(F.fill_txid_of({"broadcast_sig": PAY135, "ref": PAY135}))
        self.assertEqual(F.fill_txid_of({"fills": [FILL135], "state": "held"}), FILL135)
        self.assertEqual(F.fill_txid_of({"fill": {"txid": FILL135}}), FILL135)

    def test_minepoa_fills_override_hold_and_receipt_stages(self):
        status = {"state": "held", "receipt_waiting": True, "found": True}
        intent = {"ref": PAY135, "receipt_ready": True, "broadcast": True}
        self.assertEqual(F.offer_stage_of(status), "payment_held_awaiting_receipt")
        self.assertEqual(F.offer_stage_of(status, {"intent": intent, "broadcast": True}), "receipt_ready")
        stage = F.offer_stage_of(status, {"intent": intent, "broadcast": True, "fills": [FILL135], "fill_txid": FILL135})
        self.assertEqual(stage, "filled")
        self.assertNotEqual(stage, "payment_held_awaiting_receipt")
        self.assertNotEqual(stage, "receipt_ready")

    def test_settlement_reads_minepoa_fills_and_ignores_missing_swaps_row(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"error": "unknown endpoint"}, 404)
            if p == f"/api/swaps/{ID}":
                return js({"state": "held", "fills": [FILL135]})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}])
            if p == f"/status/{ID}":
                return js({"state": "held", "receipt_waiting": True, "found": True})
            if p in ("/swaps/status", "/api/status"):
                return js({"K": 5, **READY})
            return js({}, 404)
        s = F.settlement(Env(route).swap, ID)
        self.assertEqual(s["fill_txid"], FILL135)
        self.assertEqual(s["stage"], "filled")
        self.assertEqual(s["payment_ref"], PAY135)
        self.assertEqual(s["errors"], [])

        def route2(env, m, h, p, q, hd, b):
            if p == f"/api/v1/swaps/{ID}":
                return js({"error": "unknown endpoint"}, 404)
            if p == f"/api/swaps/{ID}":
                return js({"state": "held"})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}])
            if p == f"/status/{ID}":
                return js({"state": "held", "receipt_waiting": True, "found": True})
            if p in ("/swaps/status", "/api/status"):
                return js({"K": 5, **READY})
            return js({}, 404)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", {"v": 1, "offer": ID, "fill_txid": FILL135, "payment_ref": PAY135, "stage": "filled"})
        s2 = F.settlement(Env(route2).swap, ID, store=st)
        self.assertEqual(s2["fill_txid"], FILL135)
        self.assertEqual(s2["errors"], [])

    def test_dry_run_walks_resume_and_does_not_recomplete_a_fill(self):
        rec = {"v": 1, "offer": ID, "key": "take-fixed-key-064xxxx", "stage": "completing", "take_attempts": 1, "complete_attempts": 1, "history": [], "payment_ref": PAY135, "intent": {"offer": ID, "pay_to": "PAY"}}
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                env.writes.append("sent")
                return js({"ok": True, "fill_txid": FILL135})
            if p == f"/api/swaps/{ID}":
                return js({"state": "held", "fills": [FILL135]})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}])
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", dict(rec))
        before = st.get(f"take:{ID}")
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, key=rec["key"], poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(r["would"], "mark_filled")
        self.assertEqual(r["fill_txid"], FILL135)
        self.assertEqual(e.writes, [])
        self.assertEqual(st.get(f"take:{ID}"), before)

        def route2(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                env.writes.append("sent")
                return js({"ok": True})
            if p == f"/api/swaps/{ID}":
                return js({"state": "held"})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}])
            return take_route({})(env, m, h, p, q, hd, b)
        e2 = Env(route2)
        st2 = F.MemoryStateStore()
        st2.set(f"take:{ID}", dict(rec))
        r2 = F.take_flow(e2.swap, ID, signer, yes, store=st2, dry_run=True, key=rec["key"], poll=1)
        self.assertEqual(r2["status"], "dry_run")
        self.assertEqual(r2["would"], "complete")
        self.assertEqual(e2.writes, [])
        self.assertEqual(st2.get(f"take:{ID}")["complete_attempts"], 1)

    def test_never_recompletes_when_minepoa_already_has_a_fill(self):
        rec = {"v": 1, "offer": ID, "key": "take-fixed-key-064xxxx", "stage": "completing", "take_attempts": 1, "complete_attempts": 1, "history": [], "payment_ref": PAY135}
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                return js({"ok": True})
            if p == f"/api/swaps/{ID}":
                return js({"state": "held", "fills": [FILL135]})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}])
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", rec)
        r = F.take_flow(e.swap, ID, signer, yes, store=st, poll=1)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(st.get(f"take:{ID}")["fill_txid"], FILL135)
        self.assertEqual(e.writes, [])

    def test_complete_reply_fill_txid_saved_not_broadcast_sig(self):
        state = {}
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                state["takes"] = state.get("takes", 0) + 1
                if state["takes"] == 1:
                    state["s"] = "held"
                    return js({"ok": True, "ref": PAY135})
                return js({"ok": True, "fill_txid": FILL135, "broadcast_sig": PAY135})
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": PAY135, "receipt_ready": True, "broadcast": True}] if state.get("takes") else [])
            if p == f"/api/swaps/{ID}":
                return js({"state": "held"})
            return take_route(state)(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        r = F.take_flow(e.swap, ID, signer, yes, store=st, poll=1, fill_timeout=1)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(st.get(f"take:{ID}")["fill_txid"], FILL135)
        self.assertNotEqual(st.get(f"take:{ID}")["fill_txid"], PAY135)
        self.assertEqual(r["payment_ref"], PAY135)

    def test_take_conflict_keeps_raw_body_hint_and_redacts(self):
        self.assertEqual(F.take_conflict_of({"error": "offer is still settling"})["hint"], "offer_settling")
        self.assertEqual(F.take_conflict_of({"error": "taker has an open intent", "code": "open_intent"})["hint"], "taker_has_open_intent")
        self.assertEqual(F.take_conflict_of({"error": "conflict"})["hint"], "unknown")
        red = F.redact_take_error({"error": "conflict", "token": "sekrit", "signature": PAY135, "authorization": "Bearer abcdefghijkl"})
        self.assertEqual(red["token"], "[redacted]")
        self.assertEqual(red["signature"], "[redacted]")
        self.assertEqual(red["authorization"], "[redacted]")
        self.assertIn("redacted sig", json.dumps(F.redact_take_error({"msg": "sig " + PAY135})))

        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                return js({"error": "taker has an open intent", "code": "open_intent", "token": "sekrit-token", "signature": PAY135}, 409)
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        r = F.take_flow(e.swap, ID, signer, yes, store=st, poll=1)
        self.assertEqual(r["status"], "take_conflict")
        self.assertEqual(r["conflict"]["hint"], "taker_has_open_intent")
        self.assertEqual(r["error"]["http_status"], 409)
        self.assertEqual(r["last_take_error"]["http_status"], 409)
        self.assertEqual(r["error"]["body"]["code"], "open_intent")
        self.assertEqual(r["error"]["body"]["token"], "[redacted]")
        self.assertEqual(r["error"]["body"]["signature"], "[redacted]")
        saved = st.get(f"take:{ID}")
        self.assertEqual(saved["last_take_error"]["http_status"], 409)
        self.assertEqual(saved["last_take_error"]["body"]["token"], "[redacted]")
        self.assertEqual(len(e.writes), 1)
        self.assertNotEqual(saved["stage"], "taking")
        blob = json.dumps(r, default=str) + json.dumps(saved, default=str)
        self.assertNotIn("sekrit-token", blob)

    def test_receipt_guard_is_check_only(self):
        e = Env(take_route({}))
        g = F.receipt_guard(e.swap, offer=ID, intent="R1")
        self.assertFalse(g["would_send"])
        self.assertFalse(g["sent"])
        self.assertEqual(g["hosted_call"]["method"], "GET")
        self.assertIn("swap-pending-receipts", g["hosted_call"]["path"])
        self.assertNotIn("test-token", json.dumps(g, default=str))




class Sdk065(unittest.TestCase):
    def test_duplicate_in_flight_hint(self):
        self.assertEqual(F.take_conflict_of({"code": "duplicate_in_flight"})["hint"], "in_flight")
        self.assertEqual(F.take_conflict_of({"error": "duplicate_in_flight"})["hint"], "in_flight")
        self.assertEqual(F.take_conflict_of({"error": "conflict"})["hint"], "unknown")

    def test_fill_list_fallback_when_id_is_warming(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{ID}":
                return js({"warming": True, "retry_after_seconds": 60}, 503)
            if p == "/api/swaps":
                return js([{"offer_id": ID, "state": "filled", "fills": [FILL135]}])
            if p == f"/api/swap-intents/{ID}":
                return js([])
            if p in ("/swaps/status", "/api/status"):
                return js({"K": 5, **READY})
            if p.startswith("/status/") or p.startswith("/api/v1/swaps/"):
                return js({"state": "held", "found": True})
            return js({}, 404)
        e = Env(route)
        t0 = time.time()
        got = F.read_minepoa_fill(e.mp, ID)
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(got["fill_txid"], FILL135)
        self.assertEqual(got["source"], "list")
        self.assertFalse(got["warming"])
        rec = {"v": 1, "offer": ID, "key": "take-fixed-key-065xxxx", "stage": "completing", "take_attempts": 1, "complete_attempts": 1, "history": [], "payment_ref": PAY135}
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", dict(rec))
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, key=rec["key"], poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(r["would"], "mark_filled")
        self.assertEqual(r["fill_txid"], FILL135)

    def test_settlement_list_fallback_is_fast(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{ID}":
                return js({"warming": True, "retry_after_seconds": 60}, 503)
            if p == "/api/swaps":
                return js([{"offer_id": ID, "state": "filled", "fills": [FILL135]}])
            if p == f"/api/swap-intents/{ID}":
                return js([])
            if p in ("/swaps/status", "/api/status"):
                return js({"K": 5, **READY})
            if p.startswith("/status/") or p.startswith("/api/v1/swaps/"):
                return js({"state": "held", "found": True})
            return js({}, 404)
        t0 = time.time()
        s = F.settlement(Env(route).swap, ID)
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(s["fill_txid"], FILL135)
        self.assertFalse(s["warming"])
        self.assertFalse(any("unknown endpoint" in e for e in s["errors"]))

    def test_take_conflict_store_is_terminal_until_reset(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-take":
                return js({"error": "duplicate_in_flight", "code": "duplicate_in_flight"}, 409)
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        r = F.take_flow(e.swap, ID, signer, yes, store=st, poll=1)
        self.assertEqual(r["status"], "take_conflict")
        self.assertEqual(r["conflict"]["hint"], "in_flight")
        self.assertTrue(r["needs_reset"])
        self.assertTrue(st.get(f"take:{ID}")["take_conflict"])
        d = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(d["status"], "take_conflict")
        self.assertIsNone(d.get("would"))
        self.assertTrue(d["needs_reset"])
        self.assertEqual(len(e.writes), 1)
        again = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, reset_conflict=True, poll=1)
        self.assertEqual(again["status"], "dry_run")
        self.assertEqual(again["would"], "take")

    def test_warming_recheck_is_book_unconfirmed(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/api/swaps":
                return js({"warming": True, "retry_after_seconds": 20}, 503)
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        r = F.take_flow(e.swap, ID, signer, yes, store=F.MemoryStateStore(), poll=1, wait_ready=False)
        self.assertEqual(r["status"], "blocked")
        self.assertTrue(any("book_unconfirmed" in x for x in r["reasons"]))
        self.assertFalse(any("differs from the pinned" in x or "maker" in x for x in r["reasons"]))
        self.assertEqual(e.writes, [])

    def test_bare_in_flight_code_maps_to_in_flight(self):
        self.assertEqual(F.take_conflict_of({"code": "in_flight"})["hint"], "in_flight")
        self.assertEqual(F.take_conflict_of({"code": "duplicate_in_flight"})["hint"], "in_flight")
        self.assertEqual(F.take_conflict_of({"error": "conflict"})["hint"], "unknown")

    def test_legacy_taking_store_is_unresolved_unless_minepoa_has_intent_or_fill(self):
        legacy = {"v": 1, "offer": ID, "key": "legacy-key-063xxxx", "stage": "taking", "take_attempts": 1, "complete_attempts": 0, "history": [], "payment_ref": None}
        self.assertTrue(F.is_legacy_taking_store(legacy))
        mig = F.migrate_take_store(dict(legacy))
        self.assertTrue(mig["changed"])
        self.assertEqual(mig["status"], "unresolved_take")
        self.assertTrue(mig["record"]["unresolved_take"])

        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swap-intents/{ID}":
                return js([])
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", dict(legacy))
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(r["status"], "unresolved_take")
        self.assertIsNone(r.get("would"))
        self.assertTrue(r.get("needs_reset") or r.get("needsReset"))
        self.assertEqual(e.writes, [])
        marked = F.migrate_take_store(st, ID)
        self.assertTrue(marked["changed"])
        self.assertTrue(st.get(f"take:{ID}")["unresolved_take"])
        again = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, reset_conflict=True, poll=1)
        self.assertEqual(again["status"], "dry_run")
        self.assertEqual(again["would"], "take")

        def route_fill(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{ID}":
                return js({"offer_id": ID, "fills": [FILL135]})
            if p == f"/api/swap-intents/{ID}":
                return js([])
            return take_route({})(env, m, h, p, q, hd, b)
        e2 = Env(route_fill)
        st2 = F.MemoryStateStore()
        st2.set(f"take:{ID}", dict(legacy))
        f = F.take_flow(e2.swap, ID, signer, yes, store=st2, dry_run=True, poll=1)
        self.assertEqual(f["status"], "dry_run")
        self.assertEqual(f["would"], "mark_filled")
        self.assertEqual(f["fill_txid"], FILL135)

        def route_intent(env, m, h, p, q, hd, b):
            if p == f"/api/swap-intents/{ID}":
                return js([{"ref": "R", "taker": "poa1T", "receipt_ready": False}])
            return take_route({})(env, m, h, p, q, hd, b)
        e3 = Env(route_intent)
        st3 = F.MemoryStateStore()
        st3.set(f"take:{ID}", dict(legacy, taker="poa1T"))
        i = F.take_flow(e3.swap, ID, signer, yes, store=st3, dry_run=True, poll=1, taker="poa1T")
        self.assertEqual(i["status"], "dry_run")
        self.assertEqual(i["would"], "mark_taken")
        self.assertEqual(e3.writes, [])

    def test_taking_resume_applies_book_unconfirmed_gate(self):
        rec = {"v": 1, "offer": ID, "key": "resume-key-065xxxx", "stage": "taking", "take_attempts": 1, "complete_attempts": 0, "history": [], "payment_ref": None, "last_take_error": {"http_status": 500, "body": {"error": "timeout"}}}
        def route(env, m, h, p, q, hd, b):
            if p == "/api/swaps":
                return js({"warming": True, "retry_after_seconds": 20}, 503)
            if p == f"/api/swap-intents/{ID}":
                return js([])
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", rec)
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(r["status"], "blocked")
        self.assertIsNone(r.get("would"))
        self.assertTrue(any("book_unconfirmed" in x for x in r["reasons"]))
        self.assertEqual(e.writes, [])

    def test_mark_filled_requires_minepoa_evidence_status_is_only_a_hint(self):
        rec = {"v": 1, "offer": ID, "key": "complete-key-065xxxx", "stage": "completing", "take_attempts": 1, "complete_attempts": 1, "history": [], "payment_ref": "R"}
        def route(env, m, h, p, q, hd, b):
            if p in (f"/api/swaps/{ID}", "/api/swaps"):
                return js({"warming": True, "retry_after_seconds": 15}, 503)
            if p == f"/status/{ID}":
                return js({"state": "filled", "fill_id": FILL135, "found": True})
            if p == f"/api/swap-intents/{ID}":
                return js([])
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", rec)
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(r["status"], "dry_run")
        self.assertEqual(r["would"], "wait_fill_evidence")
        self.assertIsNone(r.get("fill_txid"))
        self.assertEqual(r.get("fill_txid_hint") or r.get("fillTxidHint"), FILL135)
        self.assertEqual(r.get("fill_txid_hint_source") or r.get("fillTxidHintSource"), "poaswap_status")

        def route2(env, m, h, p, q, hd, b):
            if p in (f"/api/swaps/{ID}", "/api/swaps"):
                return js({"warming": True, "retry_after_seconds": 15}, 503)
            if p == f"/status/{ID}":
                return js({"state": "filled", "fill_id": FILL135, "found": True})
            if p.startswith("/api/v1/swaps/") or p == f"/swaps/{ID}":
                return js({"error": "unknown endpoint"}, 404)
            return take_route({})(env, m, h, p, q, hd, b)
        e2 = Env(route2)
        s = F.settlement(e2.swap, ID)
        self.assertIsNone(s.get("fill_txid"))
        self.assertEqual(s.get("fill_txid_hint") or s.get("fillTxidHint"), FILL135)
        self.assertEqual(s.get("fill_txid_hint_source") or s.get("fillTxidHintSource"), "poaswap_status")


A780 = "a780f044ecd75373bf46e5c5e78f5dfc0fd79245920decf3138ecba153625c98"
A780_FILL = "12a8570dc77c9a2deb9f784f1fb47fd99dca122f35cee84bbf19196609ba1982"
E48_FILL = "5a74d2cf9dc83cea854a91d5053c559f205690ff5c5472772676a745b5a0b19d"


def mp_row(id, fill):
    return {"offer_id": id, "state": "filled", "fill_txids": [fill], "maker": "poa1AesF", "expires_ts": EXP, "stale_age_s": 20}


class Sdk067(unittest.TestCase):
    def test_a_fill_txids_array(self):
        self.assertEqual(F.fill_txid_of(mp_row(ID, FILL135)), FILL135)

        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{ID}":
                return js(mp_row(ID, FILL135))
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        self.assertEqual(F.read_minepoa_fill(e.mp, ID)["fill_txid"], FILL135)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", {"v": 1, "offer": ID, "key": "k-135", "stage": "completing", "take_attempts": 1, "complete_attempts": 1, "history": []})
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(r["would"], "mark_filled")
        self.assertEqual(r["fill_txid"], FILL135)
        self.assertEqual(r["fillTxid"], FILL135)
        self.assertEqual([w for w in e.writes if w[2] == "/api/hosted/swap-take"], [])

    def test_b_filled_store_returns_fill(self):
        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{ID}":
                return js(mp_row(ID, E48_FILL))
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{ID}", {"v": 1, "offer": ID, "key": "k1", "stage": "filled", "take_attempts": 1, "complete_attempts": 1, "history": []})
        r = F.take_flow(e.swap, ID, signer, yes, store=st, dry_run=True, poll=1)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(r["fill_txid"], E48_FILL)
        self.assertEqual(r["fill_txid_source"], "minepoa")
        st2 = F.MemoryStateStore()
        st2.set(f"take:{ID}", {"v": 1, "offer": ID, "key": "k2", "stage": "filled", "take_attempts": 1, "complete_attempts": 1, "history": [], "fill_txid": FILL})
        r2 = F.take_flow(e.swap, ID, signer, yes, store=st2, dry_run=True, poll=1)
        self.assertEqual(r2["fill_txid"], FILL)
        self.assertEqual(r2["fill_txid_source"], "store")

    def test_c_fill_beats_delisted(self):
        extra = {"minepoa": mp_row(A780, A780_FILL)}
        for st in ("delisted", "closed", "expired"):
            stage = F.offer_stage_of({"state": st, "found": True}, extra)
            self.assertIn(stage, ("filled", "attesting"), st)
        self.assertEqual(F.offer_stage_of({"state": "delisted", "found": True}, {}), "delisted")

    def test_d_a780_paused_taking_watchdog(self):
        intent = {"ref": "5U1rFke9a780", "taker": "poa1T", "receipt_ready": True, "broadcast": False}
        completes = []

        def route(env, m, h, p, q, hd, b):
            if p == f"/api/swaps/{A780}":
                return js({"offer_id": A780, "state": "held", "maker": "poa1AesF"})
            if p.startswith("/api/swap-intents/"):
                return js([intent])
            if p == f"/status/{A780}":
                return js({"state": "held", "receipt_ready": True, "take_pending": True})
            if p == "/api/hosted/swap-take":
                completes.append(hd.get("idempotency-key"))
                return js({"ok": True, "stage": "filled", "fill": {"fill_txid": A780_FILL}})
            return take_route({})(env, m, h, p, q, hd, b)
        paused = {"v": 1, "offer": A780, "key": "take-a780-key", "stage": "taking", "take_attempts": 1, "complete_attempts": 0, "history": [],
                  "payment_ref": "5U1rFke9a780", "taker": "poa1T", "last_take_error": {"http_status": None, "message": "unknown after 31s"}}
        for dry in (True, False):
            e = Env(route)
            st = F.MemoryStateStore()
            st.set(f"take:{A780}", dict(paused))
            r = F.take_flow(e.swap, A780, signer, yes, store=st, dry_run=dry, poll=1, taker="poa1T")
            self.assertEqual(r["would"], "complete", f"dry={dry}")
            self.assertEqual(r["status"], "dry_run" if dry else "awaiting_taker_broadcast")
            self.assertEqual(r["stage"], "awaiting_taker_broadcast")
            self.assertEqual(r["complete_call"]["path"], "/api/hosted/swap-take")
            self.assertEqual(completes, [])
        e = Env(route)
        st = F.MemoryStateStore()
        st.set(f"take:{A780}", dict(paused))
        b = F.broadcast_held(e.swap, A780, store=st)
        self.assertEqual(b["stage"], "awaiting_taker_broadcast")
        self.assertEqual(b["would"], "complete")
        self.assertFalse(b["sent"])
        self.assertEqual(completes, [])
        c = F.broadcast_held(e.swap, A780, store=st, auto_complete=True, signer=signer, approve=yes)
        self.assertTrue(c["sent"])
        self.assertEqual(c["status"], "filled")
        self.assertEqual(c["fill_txid"], A780_FILL)
        self.assertEqual(completes, ["take-a780-key"])
        again = F.broadcast_held(e.swap, A780, store=st, auto_complete=True, signer=signer, approve=yes)
        self.assertEqual(completes, ["take-a780-key"])
        self.assertEqual(again["status"], "filled")

    def test_sign_receipt_unsupported(self):
        def route(env, m, h, p, q, hd, b):
            if p == "/api/hosted/swap-receipt":
                return js({"receipt_ready": True, "broadcast": False})
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        r = F.sign_receipt(e.swap, ID, ref="ref1")
        self.assertEqual(r["status"], "unsupported")
        self.assertFalse(r["sent"])
        self.assertEqual(r["hosted_call"]["path"], "/api/hosted/swap-pending-receipts")
        self.assertTrue(r["receipt"]["read"])
        self.assertTrue(r["receipt"]["receipt_ready"])
        self.assertEqual(e.calls("/api/hosted/swap-pending-receipts"), [])

    def test_durable_in_flight(self):
        body = {"error": "409-durable-in-flight: you already have an open durable build (54f6d7cea9b9...) ... the nonce slot is single-occupancy"}
        c = F.take_conflict_of(body)
        self.assertEqual(c["hint"], "durable_in_flight")
        self.assertEqual(c["durable_build"]["build_id"], "54f6d7cea9b9")
        self.assertEqual(F.take_conflict_of({"code": "in_flight"})["hint"], "in_flight")
        e = Env(take_route({}))
        pf = F.preflight(e.swap, offer_id=ID, last_take_error={"body": body})
        self.assertTrue(any(x["name"] == "durable_slot_free" and not x["ok"] for x in pf["checks"]))
        self.assertEqual(pf["sol_costs"]["nonce_refresh_lamports"], 5000)
        self.assertEqual(pf["sol_costs"]["nonce_rent_lamports"], 1000000)

    def test_consistent_window_testmark(self):
        seq = iter([{"stage": "open"}, {"stage": "filled"}, {"stage": "filled"}])
        r = F.consistent_stage(lambda: next(seq), gap=0)
        self.assertEqual((r["stage"], r["consistent"], r["reads"]), ("filled", True, 3))
        self.assertFalse(F.epoch_warm_of({"trade_window": {"state": "ready"}})["warming"])
        self.assertTrue(F.test_mark_of(True, {}, {"test": False})["mismatch"])
        self.assertIsNone(F.test_mark_of(True, {})["accepted"])


if __name__ == "__main__":
    unittest.main()


# ---------- 0.6.8: multi-intent receipt case (b85acc2c) ----------
B85 = "b85acc2c5120ad0871e9e9f15ef592fb7313f0adf38d6c17aa36522f44a2f2d8"
REF_FIRST = "2MnWP1WYRA18rvr24Wz2QVPvTNPugKBh58rdgnoL3dpC91dNRbWmEnUqERfPMrdQftKyTjM4CnW9Km4u3TMuF8Rr"
REF_SECOND = "WPUxLXqZhN49xfBHrnND8XRsVYeLtrK8Jvq9ZvvjhBtPWSeXsqZrjKxPbxba93ZKfeFAvo5v6KzEHwDYKsvAFK6"
TAKER_FIRST = "poa1AesF1mzAXtsZ55yPvqGF26N8zjTH12ucJG3UovfYvJda"
TAKER_SECOND = "poa1NYbHbQrDam3w2MVQhTdN2unahoZxt33WkSaRPyfNuVo"
FILLB = "67d1f8d83270cf6f6f84a18838450253963c6f1070cfd69afec24d092c3a0ffe"


def b85_intents(rr1=False, bc1=False, bc2=False):
    return [
        {"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": rr1, "broadcast": bc1, "created": 1796350073},
        {"ref": REF_SECOND, "taker": TAKER_SECOND, "receipt_ready": False, "broadcast": bc2, "created": 1796350665},
    ]


def b85_route(intents, extra=None):
    extra = extra or {}

    def route(env, m, h, p, q, hd, b):
        if p == f"/api/swap-intents/{B85}":
            return js(intents)
        if p in extra:
            return extra[p]
        return take_route({})(env, m, h, p, q, hd, b)
    return route


class Sdk068MultiIntent(unittest.TestCase):
    def test_receipt_guard_multi_intent_ordered_by_first_taker(self):
        e = Env(b85_route(list(reversed(b85_intents()))))
        g = F.receipt_guard(e.swap, offer=B85, intent=REF_SECOND, offers=[B85])
        self.assertTrue(g["multi_intent"])
        self.assertEqual(g["intent_count"], 2)
        self.assertEqual([(c["rank"], c["ref"][:8]) for c in g["candidates"]], [(1, "2MnWP1WY"), (2, "WPUxLXqZ")])
        self.assertEqual(g["first_taker"]["taker"], TAKER_FIRST)
        self.assertEqual(g["first_taker"]["created_at"], "2026-12-04T02:07:53Z")
        self.assertEqual(g["recommend"]["action"], "sign_first_only")
        self.assertEqual(g["recommend"]["ref"], REF_FIRST)
        self.assertFalse(g["expected_is_first"])
        self.assertFalse(g["go"])
        self.assertTrue(any(r.startswith("multi_intent") for r in g["reasons"]))
        self.assertEqual(e.calls("/api/hosted/swap-pending-receipts"), [])
        g1 = F.receipt_guard(Env(b85_route(b85_intents())).swap, offer=B85, intent=REF_FIRST, offers=[B85])
        self.assertTrue(g1["expected_is_first"])

    def test_order_intents_fallback(self):
        o = poascan.order_intents([{"ref": "a"}, {"ref": "b", "created": 5}, {"ref": "c"}])
        self.assertEqual([c["ref"] for c in o], ["b", "a", "c"])

    def test_sign_receipt_intent_id_unsupported(self):
        e = Env(b85_route(b85_intents()))
        r = F.sign_receipt(e.swap, B85, intent_id=REF_SECOND, offers=[B85])
        self.assertEqual(r["status"], "unsupported")
        self.assertEqual(r["intent_id"], REF_SECOND)
        self.assertEqual(r["requested_rank"], 2)
        self.assertFalse(r["requested_is_first"])
        self.assertFalse(r["scoped_route"]["detected"])
        self.assertIn("no route that signs the receipt of one named intent", r["reason"])
        self.assertTrue(r["multi_intent"])
        self.assertEqual(e.calls("/api/hosted/swap-pending-receipts"), [])

    def test_preflight_other_taker_intent(self):
        signed = b85_intents(rr1=True)
        pf = F.preflight(Env(b85_route(signed)).swap, offer_id=B85, payment_ref=REF_SECOND)
        self.assertFalse(pf["ok"])
        self.assertIn("other_taker_intent", pf["hints"])
        self.assertTrue(any(c["name"] == "other_taker_intent" and not c["ok"] for c in pf["checks"]))
        pf1 = F.preflight(Env(b85_route(signed)).swap, offer_id=B85, payment_ref=REF_FIRST)
        self.assertNotIn("other_taker_intent", pf1["hints"])
        pf2 = F.preflight(Env(b85_route(b85_intents(bc1=True))).swap, offer_id=B85, taker=TAKER_SECOND)
        self.assertIn("other_taker_intent", pf2["hints"])
        pf3 = F.preflight(Env(b85_route(signed)).swap, offer_id=B85)
        self.assertIn("other_taker_intent", pf3["hints"])
        pf4 = F.preflight(Env(b85_route(b85_intents())).swap, offer_id=B85)
        self.assertNotIn("other_taker_intent", pf4["hints"])

    def test_broadcast_held_refuses_other_taker(self):
        e = Env(b85_route(b85_intents(rr1=True)))
        st = F.MemoryStateStore()
        st.set(f"take:{B85}", {"v": 1, "offer": B85, "key": "take-b85-key", "stage": "receipt_ready", "take_attempts": 1, "complete_attempts": 0, "history": [], "payment_ref": REF_SECOND})
        b = F.broadcast_held(e.swap, B85, store=st, auto_complete=True, signer=signer, approve=yes)
        self.assertEqual(b["status"], "blocked")
        self.assertEqual(b["hint"], "other_taker_intent")
        self.assertEqual(e.calls("/api/hosted/swap-take"), [])

    def test_orphan_payment(self):
        def filled(fill_ref):
            return {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "filled", "fill_txids": [FILLB]}),
                    f"/api/explorer/tx/{FILLB}": js({"id": FILLB, "type": "swap-fill", "body": {"type": "swap-fill", "offer": B85, "proof": {"chain": "solana", "ref": fill_ref}}})}
        mine = [
            {"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": True, "broadcast": True, "created": 1796350073},
            {"ref": REF_SECOND, "taker": TAKER_SECOND, "receipt_ready": True, "broadcast": True, "created": 1796350665},
        ]
        o = F.orphan_payment(Env(b85_route(mine, filled(REF_FIRST))).swap, B85, payment_ref=REF_SECOND)
        self.assertTrue(o["orphan"])
        self.assertEqual(o["fill_ref"], REF_FIRST)
        self.assertFalse(o["refund_path"]["sdk_moves_funds"])
        self.assertEqual(o["refund_path"]["to"], ["maker", "minepoa operator"])
        ok = F.orphan_payment(Env(b85_route(mine, filled(REF_SECOND))).swap, B85, payment_ref=REF_SECOND)
        self.assertFalse(ok["orphan"])
        held = [
            {"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": True, "broadcast": True},
            {"ref": REF_SECOND, "taker": TAKER_SECOND, "receipt_ready": False, "broadcast": False},
        ]
        nb = F.orphan_payment(Env(b85_route(held, filled(REF_FIRST))).swap, B85, payment_ref=REF_SECOND)
        self.assertFalse(nb["orphan"])
        nf = F.orphan_payment(Env(b85_route(mine, {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "open"})})).swap, B85, payment_ref=REF_SECOND)
        self.assertIsNone(nf["orphan"])


# ---------- 0.6.8 round 2 (POASwap test on 0.6.7): a, b, c, d ----------
class Sdk068Round2(unittest.TestCase):
    def test_a_read_receipt_state_warming_only_when_explicit(self):
        def rcpt(resp):
            def route(env, m, h, p, q, hd, b):
                if p == "/api/hosted/swap-receipt":
                    return resp
                return take_route({})(env, m, h, p, q, hd, b)
            return route
        # live b85acc2c 7:31:42 PM PT: HTTP 200, receipt_ready false
        a = F.read_receipt_state(Env(rcpt(js({"offer": B85, "ref": REF_FIRST, "receipt_ready": False}))).mp, B85, REF_FIRST)
        self.assertTrue(a["read"]); self.assertFalse(a["warming"]); self.assertFalse(a["receipt_ready"])
        b = F.read_receipt_state(Env(rcpt(js({"error": "unauthorized"}, 401))).mp, B85, REF_FIRST)
        self.assertFalse(b["read"]); self.assertFalse(b["warming"]); self.assertIn("not warming", b["reason"])
        c = F.read_receipt_state(Env(rcpt(js({"warming": True, "retry_after_seconds": 30}))).mp, B85, REF_FIRST)
        self.assertTrue(c["warming"]); self.assertEqual(c["retry_after_seconds"], 30)
        d = F.read_receipt_state(Env(rcpt(js({"retry_after_seconds": 12}, 503))).mp, B85, REF_FIRST)
        self.assertTrue(d["warming"]); self.assertEqual(d["retry_after_seconds"], 12)
        self.assertGreaterEqual(F.RECEIPT_READ_TIMEOUT, 25)

    def test_b_window_through_client(self):
        from poascan import Client
        W = {"available": True, "trade_window": {"state": "ready", "light": "green", "next_close_in_s": 2183, "safe_min_seconds_left": 1800}}

        def route(env, m, h, p, q, hd, b):
            if p.endswith("/swaps/status") and h == "poaswap.io":
                return js(W)
            return take_route({})(env, m, h, p, q, hd, b)
        e = Env(route)
        top = Client()
        top.swap._opener = e.swap._opener
        w = F.window(top)
        self.assertEqual(w["state"], "ready"); self.assertEqual(w["next_close_in_s"], 2183)

    def test_c_w18_reconcile(self):
        checkin = {"ok": True, "receipts_signed": [{"offer": B85, "ref": REF_FIRST, "signed": True}, {"offer": "ff" * 32, "ref": "other", "signed": True}]}
        r = poascan.reconcile_receipt_signed(offer=B85, intents=b85_intents(), checkin=checkin)
        row = next(x for x in r["intents"] if x["ref"] == REF_FIRST)
        self.assertTrue(row["signed"]); self.assertTrue(row["lag"]); self.assertEqual(row["ahead"], "checkin")
        self.assertEqual(row["receipt_lag_seconds"], 25); self.assertTrue(row["lag_estimated"]); self.assertIn("treated as signed", row["note"])
        self.assertFalse(any(x["ref"] == "other" for x in r["intents"]))
        m = poascan.reconcile_receipt_signed(offer=B85, intents=b85_intents(), checkin=checkin, intents_read_at="2026-12-04T03:32:01Z", checkin_read_at="2026-12-04T03:31:36Z")
        self.assertEqual(m["receipt_lag_seconds"], 25)
        self.assertFalse(next(x for x in m["intents"] if x["ref"] == REF_FIRST)["lag_estimated"])
        ok = poascan.reconcile_receipt_signed(offer=B85, intents=b85_intents(rr1=True), checkin=checkin)
        self.assertFalse(ok["lag"]); self.assertTrue(ok["signed"])
        none = poascan.reconcile_receipt_signed(offer=B85, intents=b85_intents())
        self.assertFalse(none["checkin_supplied"]); self.assertIsNone(none["receipt_lag_seconds"])
        e = Env(b85_route(b85_intents()))
        g = F.receipt_guard(e.swap, offer=B85, intent=REF_FIRST, offers=[B85], checkin=checkin)
        self.assertTrue(g["signed_reconcile"]["lag"])
        self.assertEqual(e.calls("/api/hosted/swap-pending-receipts"), [])

    def test_d_w16_contested_and_offer_open(self):
        live = [
            {"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": True, "broadcast": True, "created": 1796350073},
            {"ref": REF_SECOND, "taker": TAKER_SECOND, "receipt_ready": True, "broadcast": False, "created": 1796350665},
        ]
        fill5 = "5c446d2e2cb48961dfd693f4b7adf0657ba7d747a8aaa04428ada76c6d7a32b1"
        held_filled = {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "held", "fills": [fill5]})}
        pf = F.preflight(Env(b85_route(live, held_filled)).swap, offer_id=B85, payment_ref=REF_SECOND)
        self.assertFalse(pf["ok"])
        self.assertIn("other_taker_intent", pf["hints"])
        self.assertTrue(any(w.get("code") == "contested" for w in pf["warnings"]))
        self.assertEqual(pf["other_taker_intent"]["offer_state"], "filled")
        self.assertIn("not open", pf["other_taker_intent"]["detail"])
        pf1 = F.preflight(Env(b85_route(live, held_filled)).swap, offer_id=B85, payment_ref=REF_FIRST)
        self.assertIn("other_taker_intent", pf1["hints"])
        held_open = {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "held"})}
        pf2 = F.preflight(Env(b85_route(b85_intents(), held_open)).swap, offer_id=B85, payment_ref=REF_SECOND)
        self.assertNotIn("other_taker_intent", pf2["hints"])
        self.assertTrue(any(w.get("code") == "contested" for w in pf2["warnings"]))
        one = [{"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": False, "broadcast": False, "created": 1796350073}]
        pf3 = F.preflight(Env(b85_route(one, held_open)).swap, offer_id=B85, payment_ref=REF_FIRST)
        self.assertFalse(any(w.get("code") == "contested" for w in pf3["warnings"]))


# ---------- 0.6.8 Plus1 finding (b85acc2c two signed intents) ----------
FILL5C = "5c446d2e2cb48961dfd693f4b7adf0657ba7d747a8aaa04428ada76c6d7a32b1"


def b85_late():
    return [
        {"ref": REF_FIRST, "taker": TAKER_FIRST, "receipt_ready": True, "broadcast": True, "created": 1796350073},
        {"ref": REF_SECOND, "taker": TAKER_SECOND, "receipt_ready": True, "broadcast": False, "created": 1796350665},
    ]


class Sdk068Plus1Finding(unittest.TestCase):
    def test_checkin_timeout_unknown_poll(self):
        t = poascan.checkin_outcome(offer=B85, error=TimeoutError("The read operation timed out"))
        self.assertEqual(t["outcome"], "unknown, poll"); self.assertTrue(t["timed_out"]); self.assertFalse(t["resend"]); self.assertTrue(t["poll"])
        self.assertIn("never resend", t["next"])
        self.assertEqual(poascan.checkin_outcome(offer=B85, reply=None)["outcome"], "unknown, poll")
        e = Env(b85_route(b85_late()))
        p = poascan.poll_checkin_outcome(e.mp, B85, timed_out=True)
        self.assertEqual(p["outcome"], "signed"); self.assertFalse(p["resend"])
        self.assertEqual(e.calls("/api/hosted/swap-pending-receipts"), [])
        p2 = poascan.poll_checkin_outcome(Env(b85_route(b85_intents())).mp, B85, timed_out=True)
        self.assertEqual(p2["outcome"], "unknown, poll")

    def test_second_taker_late_broadcast_blocked(self):
        row = {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "held", "fill_txids": None, "fills": [FILL5C]})}
        pf = F.preflight(Env(b85_route(b85_late(), row)).swap, offer_id=B85, payment_ref=REF_SECOND, taker=TAKER_SECOND)
        self.assertFalse(pf["ok"]); self.assertIn("other_taker_intent", pf["hints"])
        e = Env(b85_route(b85_late(), row))
        st = F.MemoryStateStore()
        st.set(f"take:{B85}", {"v": 1, "offer": B85, "key": "take-b85-key", "stage": "receipt_ready", "take_attempts": 1, "complete_attempts": 0, "history": [], "payment_ref": REF_SECOND, "taker": TAKER_SECOND})
        b = F.broadcast_held(e.swap, B85, store=st, auto_complete=True, signer=signer, approve=yes)
        self.assertEqual(b["status"], "blocked"); self.assertEqual(b["hint"], "other_taker_intent"); self.assertTrue(b["orphan_risk"])
        self.assertEqual(e.calls("/api/hosted/swap-take"), [])
        st1 = F.MemoryStateStore()
        st1.set(f"take:{B85}", {"v": 1, "offer": B85, "key": "k1", "stage": "receipt_ready", "take_attempts": 1, "complete_attempts": 0, "history": [], "payment_ref": REF_FIRST, "taker": TAKER_FIRST})
        b1 = F.broadcast_held(Env(b85_route(b85_late(), row)).swap, B85, store=st1)
        self.assertEqual(b1["status"], "filled")

    def test_fill_evidence_any_source(self):
        f = poascan.fill_evidence({"minepoa_swaps": {"state": "held", "fill_txids": None},
                                   "settlement": {"stage": "attesting", "fill_txid": FILL5C, "seen_at": "2026-12-04T03:36:00Z"},
                                   "poaswap_status": {"payment": {"state": "none"}}})
        self.assertTrue(f["filled"]); self.assertEqual(f["fill_txid"], FILL5C)
        self.assertEqual(f["sources_with_fill"], ["settlement"]); self.assertEqual(f["first_source"], "settlement")
        later = poascan.fill_evidence({"minepoa_swaps": {"state": "held", "fill_txids": None, "fills": [FILL5C], "seen_at": "2026-12-04T03:50:00Z"},
                                       "settlement": {"stage": "attesting", "seen_at": "2026-12-04T03:36:00Z"}})
        self.assertEqual(later["first_source"], "settlement"); self.assertEqual(later["first_source_basis"], "seen_at")
        s = F.settlement(Env(b85_route(b85_late(), {f"/api/swaps/{B85}": js({"offer_id": B85, "state": "held", "fill_txids": None, "fills": [FILL5C]})})).swap, B85)
        self.assertTrue(s["fill_evidence"]["filled"]); self.assertEqual(s["fill_evidence_first_source"], "minepoa_swaps")


# ---------- 0.6.9: POASwap Dec 4 findings (timing, W12, W19, W21, W23, W24, W14, spoken_for) ----------
from poascan import trade_timing, TRADE_STEP_MEDIANS_S, TRADE_STEPS, SWAP_RELEASE_ON_QUORUM_AT, release_mode_of, account, parse_account, receipt_age, spoken_for_of, dedupe_pending_receipts, next_take_ready, take_path, preflight as preflight_069

CEA = "2cea5ed3365708b506ed9d3798b0413f49f7c8006a4207991b6514c463722d84"
REF_CEA = "4Wun1gtp1q1xniUxB6AqirRT1ghpfVJhmFhWgLr5AxDMRvWKCnyLR3ZbicbWGVb6TuJKX2hazq1ZTiSLmYRdKnJB"
SIX = "6b8ca64532a07a7c4c283a40a489fbc502386b8aa1ecd73f48d9be98778ac6e5"


def cea_intents():
    return [{"ref": REF_CEA, "taker": "poa169z9r55C33n8bhwUXJwTnMutdATCV8sVR7Lm2SMXXZBC", "receipt_ready": True, "broadcast": False, "created": 1796355584}]


def cea_route(extra=None):
    extra = extra or {}

    def route(env, m, h, p, q, hd, b):
        if p == f"/api/swap-intents/{CEA}":
            return js(cea_intents())
        if p in extra:
            return extra[p]
        return take_route({})(env, m, h, p, q, hd, b)
    return route


def _no_dashes(tc, v):
    tc.assertFalse(any(ch in json.dumps(v, default=str) for ch in ("\u2013", "\u2014")), "no em or en dashes")


class Sdk069(unittest.TestCase):
    def test_1_trade_timing(self):
        self.assertEqual(TRADE_STEP_MEDIANS_S, {"take_to_receipt": 117, "receipt_to_landed": 50, "landed_to_fill": 35, "fill_to_att1": 1290,
                                                "fill_to_released": 2533, "take_to_both_paid": 4725})
        r = trade_timing({"take": "2026-12-04T15:01:27Z", "receipt": "2026-12-04T15:02:26Z", "landed": "2026-12-04T15:03:16Z", "fill": "2026-12-04T15:03:43Z"}, now=1796397000)
        self.assertEqual(r["durations"]["take_to_receipt"], 59)
        self.assertEqual(r["durations"]["receipt_to_landed"], 50)
        self.assertEqual(r["durations"]["landed_to_fill"], 27)
        self.assertEqual(r["steps"]["fill"]["at_iso"], "2026-12-04T15:03:43Z")
        self.assertFalse(r["steps"]["att1"]["recorded"])
        self.assertEqual(r["latest_step"], "fill")
        self.assertEqual(r["eta"]["median_remaining_seconds"], 2533)
        self.assertEqual(r["eta"]["eta_at_iso"], "2026-12-04T15:45:56Z")
        self.assertEqual(r["eta"]["remaining_seconds"], 2156)
        self.assertFalse(r["eta"]["overdue"])
        t = trade_timing({"take_accepted": 1796396487}, now=1796396487 + 6000)
        self.assertEqual(t["eta"]["median_remaining_seconds"], 4725)
        self.assertTrue(t["eta"]["overdue"])
        d = trade_timing({"take": 100, "released": 4000}, now=5000)
        self.assertTrue(d["eta"]["done"])
        self.assertEqual(d["durations"]["take_to_both_paid"], 3900)
        self.assertEqual(trade_timing({})["eta"]["basis"], "no step recorded")
        self.assertEqual(trade_timing({"take": 200, "receipt": 100})["out_of_order"], ["receipt is before take"])
        _no_dashes(self, r)

    def test_2_next_take_ready_and_preflight(self):
        now = 1796397000
        a = next_take_ready(last_take_at="2026-12-04T15:01:27Z", now=now)
        self.assertEqual(a["next_take_ready_at_iso"], "2026-12-04T15:16:27Z")
        self.assertEqual(a["latest_ready_at_iso"], "2026-12-04T15:21:27Z")
        self.assertTrue(a["durable_in_flight"])
        self.assertEqual(a["wait_seconds"], 387)
        self.assertEqual(a["warning"]["code"], "durable_in_flight")
        self.assertFalse(next_take_ready(last_take_at="2026-12-04T15:01:27Z", now=1796397600)["durable_in_flight"])
        c = next_take_ready(last_take_error={"body": "409-durable-in-flight: you already have an open durable build (54f6d7cea9b9)"}, now=now)
        self.assertTrue(c["durable_in_flight"])
        self.assertEqual(c["durable_build"]["build_id"], "54f6d7cea9b9")
        self.assertIsNone(next_take_ready(now=now)["durable_in_flight"])
        e = Env(take_route({}))
        pf = preflight_069(e.swap, offer_id=ID, last_take_at=time.time() - 300)
        chk = next(x for x in pf["checks"] if x["name"] == "durable_slot_free")
        self.assertFalse(chk["ok"])
        self.assertEqual(chk["hint"], "durable_in_flight")
        self.assertIn("durable_in_flight", pf["hints"])
        self.assertTrue(any(w["code"] == "durable_in_flight" for w in pf["warnings"]))
        self.assertGreater(pf["next_take_ready_at"], time.time())
        self.assertFalse(pf["ok"])
        pf2 = preflight_069(e.swap, offer_id=ID, last_take_at=time.time() - 1800)
        self.assertTrue(next(x for x in pf2["checks"] if x["name"] == "durable_slot_free")["ok"])
        self.assertFalse(any(w["code"] == "durable_in_flight" for w in pf2["warnings"]))
        _no_dashes(self, pf)

    def test_3_receipt_age(self):
        now = 1796394720  # 6:32 AM PT Dec 4
        a = receipt_age(cea_intents(), now=now)
        self.assertTrue(a["signed_not_broadcast"])
        self.assertEqual(a["receipt_age_seconds"], 39136)
        self.assertEqual(a["age_basis"], "intent_created_upper_bound")
        self.assertEqual(a["warning"]["code"], "receipt_signed_not_broadcast")
        self.assertIn("10 h 52 min", a["warning"]["msg"])
        self.assertIsNone(a["receipt_expires_at"])
        b = receipt_age(cea_intents(), now=now, signed_at=1796355645)
        self.assertEqual(b["age_basis"], "signed_at")
        self.assertEqual(b["receipt_age_seconds"], 39075)
        self.assertIsNone(receipt_age([{"ref": "x", "receipt_ready": True, "broadcast": True, "created": 1}], now=now)["warning"])
        e = Env(cea_route())
        g = F.receipt_guard(e.swap, offer=CEA, intent=REF_CEA, offers=[CEA], now=now)
        self.assertTrue(g["signed_not_broadcast"])
        self.assertEqual(g["receipt_age_seconds"], 39136)
        self.assertTrue(any(w["code"] == "receipt_signed_not_broadcast" for w in g["warnings"]))
        pf = preflight_069(e.swap, offer_id=CEA, minepoa=e.mp, now=now)
        self.assertEqual(pf["receipt_age_seconds"], 39136)
        self.assertTrue(any(w["code"] == "receipt_signed_not_broadcast" for w in pf["warnings"]))
        _no_dashes(self, g)

    def test_4_maker_receipt_read_uses_swap_intents(self):
        seen = []

        def route(env, m, h, p, q, hd, b):
            seen.append(p)
            if p == "/api/hosted/swap-receipt":
                return js({"error": "not your intent"}, 403)
            if p == f"/api/swap-intents/{CEA}":
                return js(cea_intents())
            return js({}, 404)
        e = Env(route)
        maker = F.read_receipt_state(e.mp, CEA, REF_CEA, role="maker")
        self.assertEqual(maker["source"], "swap_intents")
        self.assertTrue(maker["receipt_ready"])
        self.assertFalse(maker["broadcast"])
        self.assertNotIn("/api/hosted/swap-receipt", seen)
        seen.clear()
        fb = F.read_receipt_state(e.mp, CEA, REF_CEA)
        self.assertEqual(fb["source"], "swap_intents")
        self.assertEqual(fb["swap_receipt_status"], 403)
        self.assertTrue(fb["receipt_ready"])
        self.assertEqual(fb["maker_read"]["path"], f"/api/swap-intents/{CEA}")
        _no_dashes(self, fb)

    def test_5_self_custody_take_unsupported(self):
        t = take_path(custody="self-custody")
        self.assertEqual(t["status"], "unsupported")
        self.assertEqual(t["reason_code"], "self_custody_take_unsupported")
        self.assertFalse(t["sent"])
        self.assertEqual(take_path(hosted_bearer=False)["status"], "unsupported")
        self.assertTrue(take_path(custody="hosted")["supported"])
        self.assertEqual(take_path()["status"], "unknown")
        e = Env(take_route({}))
        r = F.take_flow(e.swap, ID, None, None, custody="self_custody")
        self.assertEqual(r["status"], "unsupported")
        self.assertEqual(r["reason_code"], "self_custody_take_unsupported")
        self.assertEqual(e.log, [])
        _no_dashes(self, r)

    def test_6_dedupe_pending_receipts(self):
        checkin = {"receipts_signed": [{"offer": CEA, "ref": REF_CEA, "signed": True}, {"offer": SIX, "ref": "3j5XBNsbhtUz", "signed": True}]}
        d = dedupe_pending_receipts(checkin=checkin, intents_by_offer={CEA: cea_intents()})
        self.assertEqual(d["listed"], 2)
        self.assertEqual(d["unique"], 2)
        self.assertEqual(sorted(x["ref"][:8] for x in d["already_signed"]), ["3j5XBNsb", "4Wun1gtp"])
        self.assertEqual(d["to_sign_count"], 0)
        dup = dedupe_pending_receipts(checkin={"receipts_signed": [{"offer": SIX, "ref": "new1", "signed": False}, {"offer": SIX, "ref": "new1", "signed": False}]})
        self.assertEqual(dup["unique"], 1)
        self.assertEqual(dup["duplicates"][0]["listed_times"], 2)
        self.assertEqual(dup["to_sign_count"], 1)
        lag = dedupe_pending_receipts(checkin={"receipts_signed": [{"offer": CEA, "ref": REF_CEA, "signed": False}]}, intents_by_offer={CEA: cea_intents()})
        self.assertEqual(lag["already_signed_count"], 1)
        e = Env(cea_route())
        g = F.receipt_guard(e.swap, offer=CEA, intent=REF_CEA, offers=[CEA], checkin=checkin)
        self.assertEqual(g["pending_receipts"]["already_signed_count"], 2)
        self.assertEqual(g["sign_timeout_s"], 120.0)
        _no_dashes(self, d)

    def test_7_timeout_idempotent_reread(self):
        self.assertEqual(F.RECEIPT_READ_TIMEOUT, 120.0)
        self.assertEqual(F.TAKE_TIMEOUT, 180.0)
        self.assertGreaterEqual(F.SIGN_CALL_TIMEOUT, 90.0)
        seen = []

        class MP:
            def read(self, path, **kw):
                seen.append(path)
                if path.startswith("/api/hosted/swap-receipt"):
                    self.timeout = kw.get("timeout")
                    raise TimeoutError("The read operation timed out")
                if path == f"/api/swap-intents/{CEA}":
                    return cea_intents()
                return []
        mp = MP()
        r = F.read_receipt_state(mp, CEA, REF_CEA)
        self.assertEqual(mp.timeout, 120.0)
        self.assertTrue(r["timed_out"])
        self.assertEqual(r["source"], "swap_intents")
        self.assertTrue(r["receipt_ready"])
        self.assertFalse(r["resend"])
        self.assertIn("idempotent", r["reread"])
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[1].startswith("/api/swap-intents/"))

    def test_8_spoken_for(self):
        self.assertEqual(spoken_for_of({"spoken_for": True, "reason_code": "receipt_held_by_other", "reason": "Another agent holds this offer."}),
                         {"present": True, "spoken_for": True, "reason_code": "receipt_held_by_other", "reason": "Another agent holds this offer."})
        self.assertEqual(spoken_for_of({"id": "x"}), {"present": False, "spoken_for": None, "reason_code": None, "reason": None})
        book_sf = {"pairs": [{"key": "SOL|solana", "asks": [dict(ASK, id=CEA, offer_id=CEA, spoken_for=True, reason_code="receipt_held_by_other")]}]}

        def route(env, m, h, p, q, hd, b):
            if p == "/book":
                return js(book_sf)
            return cea_route()(env, m, h, p, q, hd, b)
        pf = preflight_069(Env(route).swap, offer_id=CEA)
        self.assertTrue(pf["spoken_for"])
        self.assertEqual(pf["reason_code"], "receipt_held_by_other")
        self.assertTrue(any(w["code"] == "spoken_for" for w in pf["warnings"]))
        pf0 = preflight_069(Env(take_route({})).swap, offer_id=ID)
        self.assertIsNone(pf0["spoken_for"])
        self.assertFalse(any(w["code"] == "spoken_for" for w in pf0["warnings"]))



class Plus1AccountRelease(unittest.TestCase):
    ACCT = "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA"
    BODY = {"addr": "poa1J9FxLhrEtVekToMC4r4MBAUahEomEFeMFXPtP7sEbTyA", "balance": "4000.000000", "spendable": "4000.000000",
            "locked": "0.000000", "next_nonce": 3, "epoch": 162,
            "as_of": {"height": 2458547, "tail_ts": 1796409163, "push_seq": 1589}, "source": "edge"}

    def test_parse_account_locked_is_not_escrow(self):
        p = parse_account(self.BODY)
        self.assertEqual(p["addr"], self.ACCT)
        self.assertEqual(p["balance"], 4000.0)
        self.assertEqual(p["locked"], 0.0)
        self.assertEqual(p["next_nonce"], 3)
        self.assertTrue(p["locked_is_vesting"])
        self.assertTrue(p["locked_is_not_escrow"])
        self.assertIn("not swap escrow", p["note"])
        self.assertIn("F53", p["note"])
        _no_dashes(self, p)
        stale = parse_account({**self.BODY, "source": "edge-stale", "stale": True, "next_nonce": None})
        self.assertTrue(stale["stale"])
        self.assertIsNone(stale["next_nonce"])
        self.assertFalse(stale["size_send_from"])

    def test_account_read(self):
        seen = []
        class Stub:
            def read(self, path, **kw):
                seen.append(path)
                return Plus1AccountRelease.BODY
        row = account(Stub(), self.ACCT)
        self.assertEqual(row["addr"], self.ACCT)
        self.assertEqual(seen, ["/api/account/" + self.ACCT])
        with self.assertRaises(TypeError):
            account(Stub(), "not-an-addr")

    def test_trade_timing_release_modes(self):
        self.assertEqual(SWAP_RELEASE_ON_QUORUM_AT, 1796500800)
        self.assertEqual(release_mode_of("auto", 1796500799), "next_walk")
        self.assertEqual(release_mode_of("auto", 1796500800), "fifth_attestation")
        self.assertIn("att5", TRADE_STEPS)
        pre = trade_timing({"take": "2026-12-04T15:01:27Z", "receipt": "2026-12-04T15:02:26Z", "landed": "2026-12-04T15:03:16Z", "fill": "2026-12-04T15:03:43Z"}, now=1796397000)
        self.assertEqual(pre["release_mode"], "next_walk")
        self.assertEqual(pre["eta"]["median_remaining_seconds"], 2533)
        post = trade_timing({"fill": "2026-12-05T20:01:00Z"}, now=1796501400, release_mode="fifth_attestation")
        self.assertEqual(post["release_mode"], "fifth_attestation")
        self.assertIsNone(post["eta"]["median_remaining_seconds"])
        self.assertTrue(post["eta"]["lower_bound"])
        self.assertEqual(post["eta"]["lower_bound_seconds"], 1290)
        self.assertIn("fill-to-5th", post["eta"]["basis"])
        q = trade_timing({"fill": 100, "att5": 200}, now=210, release_mode="fifth_attestation")
        self.assertEqual(q["eta"]["anchor_step"], "att5")
        self.assertEqual(q["eta"]["median_remaining_seconds"], 0)
        self.assertEqual(q["eta"]["remaining_seconds"], 0)
        n = trade_timing({"fill": 100}, now=150, release_mode="fifth_attestation", attestations={"n": 5, "k": 5})
        self.assertEqual(n["eta"]["anchor_step"], "att5")
        self.assertFalse(n["steps"]["att5"]["recorded"])
        self.assertEqual(n["eta"]["remaining_seconds"], 0)
        _no_dashes(self, post)
        _no_dashes(self, q)
