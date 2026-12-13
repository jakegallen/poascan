#!/usr/bin/env python3
"""WS19 deploy window guard (CI only). Off unless POASCAN_DEPLOY_EPOCH_GUARD is 1 or true.

Deploys that land in the last minutes before an epoch close, or right as one closes, cause the worst
post-restart 503 window (the node is itself warming and our fast loops have no fresh read yet). When the
guard is on this reads the open epoch's estimated close from the public API and, if a close is within
POASCAN_DEPLOY_WINDOW_S (default 480, 8 min), waits in a bounded loop (max POASCAN_DEPLOY_MAX_WAIT_S,
default 1200, 20 min) until the epoch has advanced and /api/health shows the new number, then proceeds.

Read only: it makes keyless GET reads and never calls flyctl or touches a secret. A read failure never
blocks the deploy (fail open): it logs and proceeds. The one API path it reads is named here and confirmed
live: GET /api/v1/governance/payouts -> next_close.est_close_ts (unix seconds)."""
import json, os, sys, time, urllib.request

BASE = os.environ.get("POASCAN_DEPLOY_BASE", "https://poascan.io").rstrip("/")
WINDOW_S = int(os.environ.get("POASCAN_DEPLOY_WINDOW_S", "480"))
MAX_WAIT_S = int(os.environ.get("POASCAN_DEPLOY_MAX_WAIT_S", "1200"))
POLL_S = int(os.environ.get("POASCAN_DEPLOY_POLL_S", "15"))
PAYOUTS = "/api/v1/governance/payouts"
HEALTH = "/api/health"


def _on(v): return str(v or "").strip().lower() in ("1", "true", "yes")


def enabled():
    """The guard runs only when explicitly turned on, and a workflow skip input overrides it. Default off keeps
    the deploy pipeline byte-identical to today until POAScan flips the variable."""
    return _on(os.environ.get("POASCAN_DEPLOY_EPOCH_GUARD")) and not _on(os.environ.get("SKIP_EPOCH_GUARD"))


def pt_now(now):
    """now (unix seconds) as a terse UTC plus Pacific stamp for the log; no tz database needed."""
    utc = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now))
    pt = time.strftime("%H:%M", time.gmtime(now - 8 * 3600))
    return f"{utc} ({pt} PT-ish)"


def _get(path, timeout=10):
    req = urllib.request.Request(BASE + path, headers={"user-agent": "poascan-deploy-guard"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def read_close(fetch):
    """(est_close_ts, open_epoch) from the payouts body, or (None, None) when absent or unreadable."""
    try:
        d = fetch(PAYOUTS) or {}
    except Exception as e:
        print(f"guard: payouts read failed ({type(e).__name__}); proceeding", flush=True)
        return (None, None)
    nc = d.get("next_close") or {}
    ts = nc.get("est_close_ts")
    ep = nc.get("epoch")
    try:
        return (int(ts) if ts is not None else None, int(ep) if ep is not None else None)
    except (TypeError, ValueError):
        return (None, None)


def read_health_epoch(fetch):
    """The epoch /api/health currently reports (meta.epoch), or None when unreadable."""
    try:
        d = fetch(HEALTH) or {}
    except Exception:
        return None
    ep = (d.get("meta") or {}).get("epoch")
    try:
        return int(ep) if ep is not None else None
    except (TypeError, ValueError):
        return None


def decision(secs, window_s=WINDOW_S):
    """go when no close is imminent (unknown time, or more than window_s away); wait when a close is within the
    window or has just passed (secs <= window and we should let the new epoch come up first)."""
    if secs is None:
        return "go"
    if secs > window_s:
        return "go"
    return "wait"


def closed(before_epoch, now_epoch, health_epoch):
    """True once the epoch has advanced past the one seen at the window and /api/health shows that new number.
    Unknown before_epoch cannot be judged; fall back to False so the loop keeps waiting (bounded by max wait)."""
    if before_epoch is None or now_epoch is None or health_epoch is None:
        return False
    return now_epoch > before_epoch and health_epoch >= now_epoch


def run(fetch, now_fn=time.time, sleep_fn=time.sleep, window_s=WINDOW_S, max_wait_s=MAX_WAIT_S, poll_s=POLL_S):
    """Returns one of: disabled, go, waited_go, go_max_wait. Pure except for the injected fetch/clock/sleep,
    so the test drives every branch with a fake clock and fake API."""
    if not enabled():
        print("guard: epoch close deploy window guard off (POASCAN_DEPLOY_EPOCH_GUARD not set); proceeding", flush=True)
        return "disabled"
    start = now_fn()
    close_ts, open_epoch = read_close(fetch)
    if close_ts is None:
        return "go"   # fail open: read_close already logged if it was an error
    secs = close_ts - start
    if decision(secs, window_s) == "go":
        print(f"guard: next close ~{int(secs)}s away at {pt_now(start)}; not within {window_s}s, proceeding", flush=True)
        return "go"
    print(f"guard: close within window (~{int(secs)}s) at {pt_now(start)}; waiting up to {max_wait_s}s for the new epoch", flush=True)
    while now_fn() - start < max_wait_s:
        sleep_fn(poll_s)
        now = now_fn()
        _, cur_epoch = read_close(fetch)
        h_epoch = read_health_epoch(fetch)
        if closed(open_epoch, cur_epoch, h_epoch):
            print(f"guard: epoch advanced to {cur_epoch}, health shows {h_epoch} at {pt_now(now)}; proceeding after ~{int(now - start)}s", flush=True)
            return "waited_go"
    print(f"guard: max wait {max_wait_s}s reached at {pt_now(now_fn())}; proceeding anyway (never blocks a deploy)", flush=True)
    return "go_max_wait"


def main():
    run(_get)
    return 0   # the guard never fails the deploy; it only delays it when a close is imminent


if __name__ == "__main__":
    sys.exit(main())
