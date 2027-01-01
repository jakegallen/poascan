#!/usr/bin/env python3
"""WS15 (poascan #323): pin the sharded test runner.

Pure and keyless: imports tools/run_tests.py and reads tools/ci_test_list.txt
and .github/workflows/deploy.yml as files. No server, no DB, no network.

It proves:
  - the canonical list has 305 unique tests, smoke_test.py first, every file on
    disk in tools/ (this is the list the PR diffs against today's deploy.yml);
  - the browser set is exactly the Playwright-launching tests and every browser
    and CI-env test is in the canonical list;
  - the four fast shards plus the browser shard partition the list: their union
    (smoke counted once) is exactly the canonical list and the non-smoke tests
    never overlap, so nothing is dropped or run twice;
  - deploy.yml drives the runner: a shard matrix of 1/4..4/4 and browser, the
    Playwright install gated to the browser shard, and deploy still needs test.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import run_tests as R  # noqa: E402

EXPECTED_COUNT = 392   # WS41 restart (#436), WS42 overload relief (#437), WS43 swaps freshness, WS44 enriched rebuild, WS45 reservation checks, WS46 missing v2 fills, WS47 retire v1 swaps, WS49 fallback taker credit, WS50 tx local fallback, WS51 warm-stale + meta-busy, WS52 reserved budget + start persist, WS53 epoch-records persist + prebuild

fails = []


def check(ok, msg):
    if not ok:
        fails.append(msg)


def read(path):
    with open(os.path.join(ROOT, path), "r", encoding="utf-8") as f:
        return f.read()


def imports_playwright(name):
    try:
        c = read(os.path.join("tools", name))
    except OSError:
        return False
    for line in c.splitlines():
        s = line.lstrip()
        if s.startswith("from playwright") or s.startswith("import playwright"):
            return True
    return False


def main():
    tests = R.load_all()

    check(len(tests) == EXPECTED_COUNT,
          f"canonical list has {EXPECTED_COUNT} tests ({len(tests)})")
    check(len(tests) == len(set(tests)), "canonical list has no duplicates")
    check(tests[0] == "smoke_test.py", "smoke_test.py is first")
    missing = [t for t in tests if not os.path.exists(os.path.join(ROOT, "tools", t))]
    check(not missing, f"every listed test exists ({missing[:5]})")

    check(R.BROWSER <= set(tests), "browser set is within the canonical list")
    check(R.CI_ENV <= set(tests), "CI-env set is within the canonical list")
    # Browser tests are exactly the ones that launch Playwright.
    pw = {t for t in tests if imports_playwright(t)}
    # Two Playwright tests (mobile_render, node_warming) run before the browser
    # install today and skip the browser part, so they stay off the browser
    # shard; the browser set is the rest.
    check(R.BROWSER == pw - {"mobile_render_test.py", "node_warming_test.py"},
          f"browser set is the real browser tests ({sorted(R.BROWSER ^ (pw - {'mobile_render_test.py', 'node_warming_test.py'}))})")

    # Partition: four fast shards plus browser cover everything, once.
    union = []
    for i in range(1, 5):
        union += R.tests_for(tests, "fast", i, 4)
    union += R.tests_for(tests, "browser", None, None)
    smoke_runs = union.count("smoke_test.py")
    check(smoke_runs == 5, f"smoke runs once per shard as a gate (5, got {smoke_runs})")
    non_smoke = [t for t in union if t != "smoke_test.py"]
    check(len(non_smoke) == len(set(non_smoke)), "no non-smoke test runs twice")
    check(set(union) == set(tests), "every canonical test lands on some shard")
    check(set(non_smoke) | {"smoke_test.py"} == set(tests), "union equals the canonical list")

    wf = read(".github/workflows/deploy.yml")
    check("tools/run_tests.py --shard" in wf, "deploy.yml drives the runner")
    for s in ("1/4", "2/4", "3/4", "4/4", "browser"):
        check(f"'{s}'" in wf or f'"{s}"' in wf, f"shard {s} in the matrix")
    check("matrix.shard == 'browser'" in wf,
          "Playwright install gated to the browser shard")
    check("\n    needs: test\n" in wf, "deploy still needs the test job")

    if fails:
        print("run_tests_shape_test FAILED:")
        for m in fails:
            print("  -", m)
        sys.exit(1)
    print("run_tests_shape_test: all checks passed")


if __name__ == "__main__":
    main()
