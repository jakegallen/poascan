"""WS31 (swap v2 Round 11) item 3b, the SDK side as a CI gate: the JS and Python version-notice suites run in unison,
SdkUpgradeRequired and the poascan-sdk User-Agent helper are exported from both package indexes, and the generated SDK
files and docs are clean (re-running sdk/gen.py and tools/gen_sdk_docs.py changes nothing). This is test 15's "gen
outputs are clean" plus the 12 to 14 unison. No network, no keys. Usage: python3 tools/swap_v2_round11_sdk_test.py"""
import hashlib, os, shutil, subprocess, sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SDKJS, SDKPY = os.path.join(ROOT, "sdk", "js"), os.path.join(ROOT, "sdk", "python")

fails = []
def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else "")); ok or fails.append(name)

env0 = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}

# ---- 12 to 14: the version-notice suites pass in both languages (in unison) ----
r = subprocess.run([sys.executable, "-m", "unittest", "tests.test_sdk_notice"], cwd=SDKPY,
                   env=dict(env0, PYTHONPATH=SDKPY), capture_output=True, text=True)
check("python SDK version-notice suite passes", r.returncode == 0, r.stderr.strip()[-300:])
if shutil.which("node"):
    r = subprocess.run(["node", "--test", "test/sdknotice.test.js"], cwd=SDKJS, env=env0, capture_output=True, text=True)
    check("js SDK version-notice suite passes", r.returncode == 0, r.stdout.strip()[-300:])
else:
    print("skip   js: no node on this runner")

# ---- the typed 426 error and the UA helper are exported from both package indexes ----
pyimp = subprocess.run([sys.executable, "-I", "-c",
                        "import sys; sys.path.insert(0, %r)\n"
                        "from poascan import SdkUpgradeRequired, sdk_user_agent, PoascanError\n"
                        "assert issubclass(SdkUpgradeRequired, PoascanError)\n"
                        "assert sdk_user_agent('x', '0.10.0') == 'x poascan-sdk/0.10.0'\n"
                        "print('ok')" % SDKPY], capture_output=True, text=True)
check("python index exports SdkUpgradeRequired (extends PoascanError) and sdk_user_agent", pyimp.returncode == 0 and "ok" in pyimp.stdout, pyimp.stderr.strip()[-300:])
if shutil.which("node"):
    js = ("import('./src/index.js').then(m => {"
          "if (typeof m.SdkUpgradeRequired !== 'function') { console.log('no SdkUpgradeRequired'); process.exit(2); }"
          "if (typeof m.sdkUserAgent !== 'function') { console.log('no sdkUserAgent'); process.exit(2); }"
          "const e = new m.SdkUpgradeRequired('x', { status: 426, body: { latest: '0.10.0', min_supported: '0.9.4', upgrade: { npm: 'n' } } });"
          "if (!(e instanceof m.PoascanError) || e.latest !== '0.10.0' || e.minSupported !== '0.9.4') { console.log('bad fields'); process.exit(2); }"
          "console.log('ok'); });")
    r = subprocess.run(["node", "--input-type=module", "-e", js], cwd=SDKJS, env=env0, capture_output=True, text=True)
    check("js index exports SdkUpgradeRequired (extends PoascanError, carries fields) and sdkUserAgent", r.returncode == 0 and "ok" in r.stdout, (r.stdout + r.stderr).strip()[-300:])

# ---- test 15: sdk/gen.py and tools/gen_sdk_docs.py outputs are clean (re-running changes nothing) ----
GEN_TOUCHED = ["sdk/js/src/scan.generated.js", "sdk/js/src/swap.generated.js", "sdk/js/src/generated.d.ts",
               "docs/sdk/operations.md", "docs/sdk/reference-js.md", "docs/sdk/reference-python.md", "poascan/sdk_docs.md"]
def digests():
    out = {}
    for p in GEN_TOUCHED:
        fp = os.path.join(ROOT, p)
        out[p] = hashlib.sha256(open(fp, "rb").read()).hexdigest() if os.path.exists(fp) else None
    return out
before = digests()
g1 = subprocess.run([sys.executable, os.path.join(ROOT, "sdk", "gen.py")], cwd=ROOT, env=env0, capture_output=True, text=True)
g2 = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "gen_sdk_docs.py")], cwd=ROOT, env=env0, capture_output=True, text=True)
check("sdk/gen.py runs clean", g1.returncode == 0, g1.stderr.strip()[-200:])
check("tools/gen_sdk_docs.py runs clean", g2.returncode == 0, g2.stderr.strip()[-200:])
after = digests()
drifted = [p for p in GEN_TOUCHED if before[p] != after[p]]
check("re-running the generators changes no committed output (clean)", not drifted, f"drifted: {drifted}")

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
