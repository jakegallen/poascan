#!/usr/bin/env python3
"""WS15 (poascan #323): pin the CI shape for the gitleaks secret scan.

Pure and keyless: reads .github/workflows/deploy.yml and .gitleaks.toml as
files and imports poascan.agentapi in-process. No server, no DB, no network.

It proves:
  - a parallel gitleaks job exists, pinning the binary by version and sha256,
    checking the download with sha256sum and scanning redacted over --all;
  - the gitleaks job is informational this slice, i.e. deploy still needs only
    the test job (a first-run false positive cannot block a deploy);
  - the test and deploy jobs are intact and this test is wired into the test job;
  - .gitleaks.toml parses, extends the default rule set and carries an allowlist;
  - the served surface is byte-identical: 146 OpenAPI paths and 63 MCP tools,
    since this slice adds no runtime code.
"""
import os
import sys
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

GITLEAKS_VER = "8.30.1"
GITLEAKS_SHA256 = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
PINNED_PATHS = 146
PINNED_TOOLS = 63

fails = []


def check(ok, msg):
    if not ok:
        fails.append(msg)


def read(path):
    with open(os.path.join(ROOT, path), "r", encoding="utf-8") as f:
        return f.read()


def job_headers(wf):
    # Top-level job keys are indented exactly two spaces under "jobs:".
    out = []
    for line in wf.splitlines():
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            name = line.strip()[:-1]
            if name:
                out.append(name)
    return out


def main():
    wf = read(".github/workflows/deploy.yml")

    jobs = job_headers(wf)
    check("test" in jobs, "test job present")
    check("deploy" in jobs, "deploy job present")
    check("gitleaks" in jobs, "gitleaks job present")

    # deploy still gates on the test job only; gitleaks stays informational.
    check("\n    needs: test\n" in wf, "deploy needs the test job")
    check("needs: [test, gitleaks]" not in wf and "gitleaks]" not in wf,
          "gitleaks is not wired into deploy.needs this slice")

    # gitleaks step pins the binary by version and sha256 and verifies it.
    check(f"VER={GITLEAKS_VER}" in wf, f"gitleaks version pinned to {GITLEAKS_VER}")
    check(f"SHA256={GITLEAKS_SHA256}" in wf, "gitleaks sha256 pinned")
    check("sha256sum -c -" in wf, "gitleaks download is checksum verified")
    check("--redact" in wf, "gitleaks scans redacted")
    check('--log-opts="--all"' in wf, "gitleaks scans the full history")
    check("--exit-code 1" in wf, "gitleaks fails its job on a finding")

    # the sharded runner drives the suite and this test is in its canonical list.
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import run_tests
    check("tools/run_tests.py --shard" in wf, "the sharded runner drives the suite")
    check("ci_shape_test.py" in run_tests.load_all(),
          "ci_shape_test is in the canonical test list")

    # .gitleaks.toml parses, extends default, carries an allowlist.
    with open(os.path.join(ROOT, ".gitleaks.toml"), "rb") as f:
        cfg = tomllib.load(f)
    check(cfg.get("extend", {}).get("useDefault") is True,
          ".gitleaks.toml extends the default rule set")
    paths = cfg.get("allowlist", {}).get("paths")
    check(isinstance(paths, list) and len(paths) > 0,
          ".gitleaks.toml allowlist carries fixture paths")

    # byte-identical served surface: no runtime code added this slice.
    from poascan import agentapi
    doc = agentapi.openapi()
    check(len(doc.get("paths", {})) == PINNED_PATHS,
          f"OpenAPI paths pinned at {PINNED_PATHS} ({len(doc.get('paths', {}))})")
    check(len(agentapi.TOOLS) == PINNED_TOOLS,
          f"MCP tools pinned at {PINNED_TOOLS} ({len(agentapi.TOOLS)})")

    if fails:
        print("ci_shape_test FAILED:")
        for m in fails:
            print("  -", m)
        sys.exit(1)
    print("ci_shape_test: all checks passed")


if __name__ == "__main__":
    main()
