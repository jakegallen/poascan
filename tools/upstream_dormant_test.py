"""WS5 dead-upstream dormant mode: pure decision helpers (poascan/dormant.py). Hermetic, no network, fake clock.

Covers: the dormant test (fails and no good read for DORMANT_S), that a recent good read is never dormant however high
fails is, the never-answered case, the probe cadence with jitter, the read-timeout drop, the additive health fields, and
that flag-off adds nothing. Run: python tools/upstream_dormant_test.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from poascan import dormant as D  # noqa: E402

DAY = 86400


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)


def test_is_dormant():
    now = 10 * DAY
    # 50 fails and last good read over a day ago: dormant.
    check(D.is_dormant(50, now - DAY - 1, now, fails_n=50, dormant_s=DAY), "50 fails, stale, is dormant")
    # Enough fails but a good read 10 minutes ago: not dormant (it still answers now and then).
    check(not D.is_dormant(999, now - 600, now, fails_n=50, dormant_s=DAY), "recent good read never dormant")
    # Stale enough but too few fails: not dormant.
    check(not D.is_dormant(49, now - 5 * DAY, now, fails_n=50, dormant_s=DAY), "below fails threshold not dormant")
    # Never answered (last_ok 0 / None) and past the fails threshold: dormant.
    check(D.is_dormant(50, 0, now, fails_n=50, dormant_s=DAY), "never answered + fails is dormant")
    check(D.is_dormant(50, None, now, fails_n=50, dormant_s=DAY), "never answered (None) + fails is dormant")
    # Exactly at the window boundary counts as stale enough.
    check(D.is_dormant(50, now - DAY, now, fails_n=50, dormant_s=DAY), "exactly at window is dormant")
    check(not D.is_dormant(50, now - DAY + 1, now, fails_n=50, dormant_s=DAY), "one second inside window not dormant")
    # A bad fails value (None, bool, string) reads as 0 fails: not dormant.
    check(not D.is_dormant(None, 0, now, fails_n=50, dormant_s=DAY), "None fails reads 0, not dormant")
    check(not D.is_dormant(True, 0, now, fails_n=50, dormant_s=DAY), "bool fails reads 0, not dormant")


def test_dormant_since():
    now = 10 * DAY
    lo = now - 3 * DAY
    check(D.dormant_since(lo, now, dormant_s=DAY) == int(lo + DAY), "since is last_ok + dormant_s")
    check(D.dormant_since(0, now, dormant_s=DAY) is None, "never answered: since None")
    check(D.dormant_since(None, now, dormant_s=DAY) is None, "None last_ok: since None")


def test_probe_due():
    now = 10 * DAY
    check(D.probe_due(now - 3601, now, probe_s=3600), "over an hour: probe due")
    check(not D.probe_due(now - 100, now, probe_s=3600), "100s ago: not due")
    check(D.probe_due(0, now, probe_s=3600), "never tried: always due")
    # Jitter lets a probe fire a little early so endpoints do not line up.
    check(D.probe_due(now - 3550, now, probe_s=3600, jitter=60), "within jitter: due")
    check(not D.probe_due(now - 3500, now, probe_s=3600, jitter=60), "outside jitter: not due")


def test_read_timeout():
    now = 10 * DAY
    # Dormant endpoint: timeout drops to the dormant read timeout (never above the caller's default).
    t = D.read_timeout(60, 50, now - 2 * DAY, now, fails_n=50, dormant_s=DAY)
    check(t == D.DORMANT_READ_TIMEOUT_S, "dormant read timeout drops to %s, got %s" % (D.DORMANT_READ_TIMEOUT_S, t))
    # Healthy endpoint: default kept.
    check(D.read_timeout(60, 0, now - 10, now, fails_n=50, dormant_s=DAY) == 60, "healthy keeps default timeout")
    # A default already shorter than the dormant timeout is not raised.
    check(D.read_timeout(5, 50, now - 2 * DAY, now, fails_n=50, dormant_s=DAY) == 5, "short default not raised")


def test_health_fields():
    now = 10 * DAY
    f = D.health_fields(50, now - 3 * DAY, now, fails_n=50, dormant_s=DAY)
    check(f.get("dormant") is True, "dormant health field set")
    check(f.get("dormant_since") == int((now - 3 * DAY) + DAY), "dormant_since in health field")
    check(D.health_fields(0, now - 10, now, fails_n=50, dormant_s=DAY) == {}, "healthy adds nothing")


def test_flag_default_off():
    # No env set: the flag reads off (only "1" or "true" turn it on, spec rule 3).
    saved = os.environ.pop("POASCAN_UPSTREAM_DORMANT", None)
    try:
        check(D.dormant_on() is False, "flag default off")
        for v in ("0", "disabled", "True ", "on", "2", ""):
            os.environ["POASCAN_UPSTREAM_DORMANT"] = v
            check(D.dormant_on() is False, "flag off for %r" % v)
        for v in ("1", "true"):
            os.environ["POASCAN_UPSTREAM_DORMANT"] = v
            check(D.dormant_on() is True, "flag on for %r" % v)
    finally:
        os.environ.pop("POASCAN_UPSTREAM_DORMANT", None)
        if saved is not None:
            os.environ["POASCAN_UPSTREAM_DORMANT"] = saved


def main():
    test_is_dormant()
    test_dormant_since()
    test_probe_due()
    test_read_timeout()
    test_health_fields()
    test_flag_default_off()
    print("ok upstream_dormant")


if __name__ == "__main__":
    main()
