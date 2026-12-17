#!/usr/bin/env python3
"""WS15 (poascan #323): shard the test suite so CI runs it in parallel legs.

The canonical, ordered test list lives in tools/ci_test_list.txt (smoke_test.py
first). This runner is the one place that knows how to split that list across
CI shards; deploy.yml calls it once per matrix leg. Nothing about what is tested
changes: the union of every shard is exactly the canonical list, run once.

Shards
  --shard i/n   a fast leg: smoke_test.py first (a per-runner gate), then this
                leg's contiguous slice of the non-browser tests. No browser.
  --shard browser   the browser leg: smoke_test.py first, then the Playwright
                tests, which need Chromium and WebKit installed by deploy.yml.

Other modes
  --list        print the full canonical list, one per line (what CI runs).
  --plan        print every shard and the tests it would run, then exit.
  --shard X --print   print just that shard's files without running them.

Keyless and pure: it only runs python tools/<name>_test.py in the repo root and
sets CI=true for the tests that ask for it, exactly as deploy.yml did before.
"""
import argparse
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIST_FILE = os.path.join(ROOT, "tools", "ci_test_list.txt")

# Tests that launch a real browser (Playwright) and so need Chromium and WebKit
# installed; they run on the dedicated browser shard. Kept in sync with the
# canonical list by tools/run_tests_shape_test.py.
BROWSER = {
    "agent_cell_test.py",
    "chartpop_blank_test.py",
    "connector_first_test.py",
    "header_row_test.py",
    "marker_local_test.py",
    "marketview_test.py",
    "mobile_menu_test.py",
    "rows_test.py",
    "statusdot_test.py",
    "tip_layer_test.py",
}

# Tests that ran with CI=true in deploy.yml; preserved so behavior is unchanged.
CI_ENV = {
    "agent_cell_test.py",
    "apiref_test.py",
    "chartpop_blank_test.py",
    "connector_first_test.py",
    "header_row_test.py",
    "marker_local_test.py",
    "marketview_test.py",
    "mobile_menu_test.py",
    "rows_test.py",
    "statusdot_test.py",
    "tip_layer_test.py",
    "tokencharts_test.py",
}

SMOKE = "smoke_test.py"


def load_all():
    with open(LIST_FILE, "r", encoding="utf-8") as f:
        tests = [ln.strip() for ln in f if ln.strip()]
    if not tests or tests[0] != SMOKE:
        raise SystemExit("ci_test_list.txt must start with smoke_test.py")
    if len(tests) != len(set(tests)):
        raise SystemExit("ci_test_list.txt has duplicate entries")
    return tests


def fast_rest(tests):
    # Non-browser tests in canonical order, smoke removed (it is run first as a
    # gate in every shard).
    return [t for t in tests if t != SMOKE and t not in BROWSER]


def parse_shard(arg):
    if arg == "browser":
        return ("browser", None, None)
    if "/" not in arg:
        raise SystemExit("shard must be i/n or 'browser'")
    i_s, n_s = arg.split("/", 1)
    i, n = int(i_s), int(n_s)
    if not (1 <= i <= n) or n < 1:
        raise SystemExit("shard i/n needs 1 <= i <= n")
    return ("fast", i, n)


def shard_slice(tests, i, n):
    rest = fast_rest(tests)
    # Contiguous, order-preserving split into n near-equal chunks.
    q, r = divmod(len(rest), n)
    start = (i - 1) * q + min(i - 1, r)
    size = q + (1 if (i - 1) < r else 0)
    return rest[start:start + size]


def tests_for(tests, kind, i, n):
    if kind == "browser":
        return [SMOKE] + [t for t in tests if t in BROWSER]
    return [SMOKE] + shard_slice(tests, i, n)


def run_one(name):
    env = dict(os.environ)
    if name in CI_ENV:
        env["CI"] = "true"
    return subprocess.run([sys.executable, os.path.join("tools", name)],
                          cwd=ROOT, env=env).returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shard")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--print", dest="print_only", action="store_true")
    args = ap.parse_args()

    tests = load_all()

    if args.list:
        print("\n".join(tests))
        return

    if args.plan:
        # Default plan matches deploy.yml: 4 fast legs plus the browser leg.
        for i in range(1, 5):
            sel = tests_for(tests, "fast", i, 4)
            print(f"shard {i}/4 ({len(sel)}): {' '.join(sel)}")
        bsel = tests_for(tests, "browser", None, None)
        print(f"shard browser ({len(bsel)}): {' '.join(bsel)}")
        return

    if not args.shard:
        raise SystemExit("one of --shard, --list or --plan is required")

    kind, i, n = parse_shard(args.shard)
    selected = tests_for(tests, kind, i, n)

    if args.print_only:
        print("\n".join(selected))
        return

    print(f"shard {args.shard}: {len(selected)} tests", flush=True)
    failed = []
    for name in selected:
        print(f"==> {name}", flush=True)
        if run_one(name) != 0:
            failed.append(name)
    if failed:
        print(f"shard {args.shard} FAILED: {', '.join(failed)}")
        sys.exit(1)
    print(f"shard {args.shard}: all {len(selected)} passed")


if __name__ == "__main__":
    main()
