"""WS17 boot grace (bootgrace.py, flag POASCAN_BOOT_GRACE): a temp database, a fake clock, no network.

After a restart POAScan's own loops have not run, so the Tx list feed reads Down and the chain reads Stale from
fetch_log rows older than this boot, and /api/health 503s even while minepoa answers. With the guard on, while the
only not-OK is this-boot staleness (no failed read since the anchor, no core route down), feeds() is rewritten to
Warming with ok true, warming_ends_at and a behind_s on the Tx list row, so /api/health answers 200. A failed read
or a down core route during the window counts normally, the window ends after POASCAN_BOOT_GRACE_S, and the flag off
leaves the feeds() result byte for byte as today. Usage: python3 tools/bootgrace_test.py"""
import os, sys, tempfile, time, json, copy
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["POA_BASE"] = "http://127.0.0.1:9"   # no upstream read is expected in this test
os.environ["POASCAN_BOOT_GRACE"] = "1"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

NOW = int(time.time())
OLD = NOW - 10000   # a read from before this boot

def partial_fd():
    """A feeds() result the way analytics builds it right after a restart: Tx list Down, chain Stale, 503-worthy."""
    return dict(state="Degraded", ok=False, chain="Stale",
                feeds=[dict(label="Tx list", state="Down", last_ok=OLD), dict(label="Anchors", state="OK", last_ok=OLD)],
                routes=[dict(id="mining", core=True, state="unknown"), dict(id="grading", core=True, state="unknown")],
                core_not_ok=["Tx list"], degraded=[], not_ok=["Tx list"])

def boot_rows(err_at=0):
    """fetch_log rows for the Tx list and chain endpoints, all last read before this boot (err_at sets last_err)."""
    r = lambda: dict(last_ok=OLD, last_err=err_at, fails=0)
    return {"/api/txs": r(), "/api/explorer/txs": r(), "/api/status": r(), "/api/networks": r()}

def main():
    from poascan import db, bootgrace as BG
    db.init()
    BG.STARTED = NOW; BG.GRACE_S = 900; BG.reset()   # loops not started: anchor is process start (NOW)
    check("guard on: GUARD reads POASCAN_BOOT_GRACE", BG.GUARD is True)

    # ---- restart, loops not started: Warming and 200 within the window
    fd = partial_fd()
    check("engaged while within grace and only boot-stale", BG.engaged(fd, boot_rows(), NOW + 120) is True)
    out = BG.apply_feeds(fd, boot_rows(), NOW + 120)
    check("apply: state Warming, ok true (200), warming flag",
          out["state"] == "Warming" and out["ok"] is True and out.get("warming") is True)
    check("apply: warming_ends_at is the anchor plus the window", out.get("warming_ends_at") == NOW + 900)
    check("apply: core_not_ok cleared so the headline is not Partial", out.get("core_not_ok") == [])
    txrow = next(f for f in out["feeds"] if f["label"] == "Tx list")
    check("apply: behind_s on the Tx list row", txrow.get("behind_s") == 120 and txrow.get("warming") is True)

    # ---- the loops start: the anchor moves to loops_started, the window runs from there
    BG.reset(); BG.mark_loops_started(NOW + 60); BG.mark_loops_started(NOW + 999)
    check("mark_loops_started idempotent (first wins)", BG.loops_started_ts() == NOW + 60)
    check("loops-started blob written", (db.get_blob("boot:loops_started")[0] or {}).get("at") == NOW + 60)
    check("engaged inside the window from loops_started", BG.engaged(partial_fd(), boot_rows(), NOW + 300) is True)
    check("warming_ends_at tracks loops_started + window",
          BG.apply_feeds(partial_fd(), boot_rows(), NOW + 300).get("warming_ends_at") == NOW + 60 + 900)

    # ---- grace over: the honest Partial/Degraded and 503 return
    over = NOW + 60 + 900 + 1
    check("not engaged once the window has passed", BG.engaged(partial_fd(), boot_rows(), over) is False)
    fd2 = partial_fd(); out2 = BG.apply_feeds(fd2, boot_rows(), over)
    check("grace over: fd unchanged, ok false (503)", out2 is fd2 and out2["ok"] is False and out2["state"] == "Degraded")

    # ---- a failed read during the window is a real problem: counts normally, never hidden
    BG.reset()   # back to loops-not-started anchor at NOW
    check("not engaged when an endpoint failed this boot", BG.engaged(partial_fd(), boot_rows(err_at=NOW + 30), NOW + 120) is False)

    # ---- a core route a probe found down is never masked
    fd3 = partial_fd(); fd3["routes"][0]["state"] = "down"
    check("not engaged when a core route is down", BG.engaged(fd3, boot_rows(), NOW + 120) is False)

    # ---- chain Stale only (Tx list already OK): still forgiven at boot
    fd4 = partial_fd(); fd4["feeds"][0]["state"] = "OK"; fd4["core_not_ok"] = []
    check("engaged for a boot-stale chain alone", BG.engaged(fd4, boot_rows(), NOW + 120) is True)

    # ---- already OK, or no rows at all (a fresh database): nothing to do
    check("ok result is left alone", BG.engaged(dict(ok=True, state="OK", chain="Live", feeds=[], routes=[]), boot_rows(), NOW + 120) is False)
    check("no fetch_log rows: not engaged (a fresh db, not a restart)", BG.engaged(partial_fd(), {}, NOW + 120) is False)

    # ---- flag off: apply_feeds is a no-op that returns the same object (byte-identical health body)
    os.environ.pop("POASCAN_BOOT_GRACE", None)
    import importlib
    BG2 = importlib.reload(BG)
    check("guard off: GUARD False", BG2.GUARD is False)
    fd5 = partial_fd(); before = copy.deepcopy(fd5)
    out5 = BG2.apply_feeds(fd5, boot_rows(), NOW + 120)
    check("flag off: same object returned, not mutated", out5 is fd5 and fd5 == before)
    check("flag off: engaged is always False", BG2.engaged(partial_fd(), boot_rows(), NOW + 120) is False)

    # ---- no em or en dash
    for fn in ("poascan/bootgrace.py", "tools/bootgrace_test.py"):
        s = open(os.path.join(ROOT, fn), encoding="utf-8").read()
        check(f"{fn}: no em or en dash", "\u2014" not in s and "\u2013" not in s)

    print(f"\n{len(fails)} failed" if fails else "\nall passed"); sys.exit(1 if fails else 0)

main()
