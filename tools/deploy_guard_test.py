#!/usr/bin/env python3
"""WS19 deploy window guard: fake clock and fake API, no network, no sleep. Covers off by default, skip input,
a close far away (proceed now), a close imminent (wait then proceed when the epoch advances), the API down
(fail open), and the bounded max wait. Run: python tools/deploy_guard_test.py"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools import deploy_window_guard as G

PERIOD = 21600


class Clock:
    def __init__(self, t0): self.t = t0
    def now(self): return self.t
    def sleep(self, s): self.t += s


class FakeApi:
    """payouts/health computed from the clock. Before advance_at the open epoch is open_epoch; at or after it the
    epoch is open_epoch+1 and health follows at once. advance_at None means the epoch never advances (max wait)."""
    def __init__(self, clock, close_ts, open_epoch, advance_at, down=False):
        self.clock, self.close_ts, self.open_epoch, self.advance_at, self.down = clock, close_ts, open_epoch, advance_at, down
        self.calls = 0

    def _advanced(self):
        return self.advance_at is not None and self.clock.now() >= self.advance_at

    def get(self, path):
        self.calls += 1
        if self.down:
            raise OSError("connection refused")
        if path == G.PAYOUTS:
            if self._advanced():
                return {"next_close": {"epoch": self.open_epoch + 1, "est_close_ts": self.close_ts + PERIOD}}
            return {"next_close": {"epoch": self.open_epoch, "est_close_ts": self.close_ts}}
        if path == G.HEALTH:
            return {"meta": {"epoch": self.open_epoch + 1 if self._advanced() else self.open_epoch}}
        return {}


def env(guard=None, skip=None):
    for k, v in (("POASCAN_DEPLOY_EPOCH_GUARD", guard), ("SKIP_EPOCH_GUARD", skip)):
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def check(name, cond):
    if not cond:
        print(f"FAIL: {name}")
        sys.exit(1)
    print(f"ok: {name}")


def test_pure_helpers():
    check("decision unknown -> go", G.decision(None, 480) == "go")
    check("decision far -> go", G.decision(3600, 480) == "go")
    check("decision inside window -> wait", G.decision(120, 480) == "wait")
    check("decision just passed -> wait", G.decision(-5, 480) == "wait")
    check("closed advanced and health up -> True", G.closed(100, 101, 101) is True)
    check("closed epoch not advanced -> False", G.closed(100, 100, 100) is False)
    check("closed health lagging -> False", G.closed(100, 101, 100) is False)
    check("closed unknown -> False", G.closed(None, 101, 101) is False)


def test_on_strict():
    # spec rule 3: exactly "1" or "true" turn a flag on; everything else is off
    check("_on 1 -> True", G._on("1") is True)
    check("_on true -> True", G._on("true") is True)
    check("_on yes -> False", G._on("yes") is False)
    check("_on ' TRUE ' -> False", G._on(" TRUE ") is False)
    check("_on True (capital) -> False", G._on("True") is False)
    check("_on None -> False", G._on(None) is False)
    check("_on empty -> False", G._on("") is False)
    # the guard itself: a loose value does not turn it on
    env(guard=" TRUE ")
    clk = Clock(1_000_000)
    api = FakeApi(clk, close_ts=1_000_060, open_epoch=196, advance_at=None)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep)
    check("guard ' TRUE ' -> disabled", r == "disabled")
    check("guard ' TRUE ' makes no reads", api.calls == 0)


def test_disabled_by_default():
    env(guard=None)
    clk = Clock(1_000_000)
    api = FakeApi(clk, close_ts=1_000_060, open_epoch=196, advance_at=None)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep)
    check("off by default -> disabled", r == "disabled")
    check("off by default makes no reads", api.calls == 0)


def test_skip_input_overrides():
    env(guard="1", skip="true")
    clk = Clock(1_000_000)
    api = FakeApi(clk, close_ts=1_000_060, open_epoch=196, advance_at=None)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep)
    check("skip input -> disabled", r == "disabled")
    check("skip input makes no reads", api.calls == 0)


def test_close_far_away():
    env(guard="1")
    clk = Clock(1_000_000)
    api = FakeApi(clk, close_ts=1_000_000 + 3 * 3600, open_epoch=196, advance_at=None)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep, window_s=480)
    check("close far -> go", r == "go")
    check("close far does not sleep", clk.now() == 1_000_000)


def test_close_imminent_waits_then_go():
    env(guard="1")
    clk = Clock(1_000_000)
    # close in 120s; epoch advances at +130s (just after the close)
    api = FakeApi(clk, close_ts=1_000_120, open_epoch=196, advance_at=1_000_130)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep, window_s=480, max_wait_s=1200, poll_s=15)
    check("close imminent -> waited_go", r == "waited_go")
    check("close imminent actually waited", clk.now() >= 1_000_130)
    check("close imminent stayed within max wait", clk.now() - 1_000_000 <= 1200)


def test_api_down_fails_open():
    env(guard="1")
    clk = Clock(1_000_000)
    api = FakeApi(clk, close_ts=1_000_060, open_epoch=196, advance_at=None, down=True)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep)
    check("api down -> go (fail open)", r == "go")
    check("api down does not sleep", clk.now() == 1_000_000)


def test_bounded_max_wait():
    env(guard="1")
    clk = Clock(1_000_000)
    # close imminent but the epoch never advances; the loop must stop at max wait and proceed
    api = FakeApi(clk, close_ts=1_000_060, open_epoch=196, advance_at=None)
    r = G.run(api.get, now_fn=clk.now, sleep_fn=clk.sleep, window_s=480, max_wait_s=90, poll_s=15)
    check("stuck close -> go_max_wait", r == "go_max_wait")
    check("max wait is bounded", 90 <= clk.now() - 1_000_000 <= 90 + 15)


def main():
    test_pure_helpers()
    test_on_strict()
    test_disabled_by_default()
    test_skip_input_overrides()
    test_close_far_away()
    test_close_imminent_waits_then_go()
    test_api_down_fails_open()
    test_bounded_max_wait()
    env(guard=None, skip=None)
    print("all deploy guard tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
