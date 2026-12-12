"""SDK cross-language parity (S8). Runs the JS and Python SDK parity runners over the shared vectors and
asserts every pure read-only export returns the same value in both languages once key casing is normalized,
and that the parity fixtures stay byte-identical to the SDK's own test fixtures so the vectors cannot drift.
No network, no keys, no money. Usage: python3 tools/sdk_parity_test.py (needs node on PATH)."""
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PARITY = os.path.join(ROOT, "sdk", "parity")
sys.path.insert(0, PARITY)
import parity  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        fails.append(name)


# Parity fixtures must match the SDK's own fixtures byte for byte, or the vectors would test stale data.
for name in os.listdir(os.path.join(PARITY, "fixtures")):
    with open(os.path.join(PARITY, "fixtures", name), "rb") as f:
        p = f.read()
    for sibling in ("js/test/fixtures", "python/tests/fixtures"):
        path = os.path.join(ROOT, "sdk", sibling, name)
        with open(path, "rb") as f:
            other = f.read()
        check(f"fixture {name} matches sdk/{sibling}", p == other)

js = parity._run(["node", "run_js.mjs"])
py = parity._run([sys.executable, "run_py.py"])
check("same case ids on both sides", [c["id"] for c in js["cases"]] == [c["id"] for c in py["cases"]])
for cid, ok, detail in parity.compare(js, py):
    check(f"parity {cid}", ok, detail)
check("at least 15 parity cases ran", len(js["cases"]) >= 15, f"{len(js['cases'])} cases")

print("all passed" if not fails else f"{len(fails)} failed")
sys.exit(1 if fails else 0)
