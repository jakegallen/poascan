"""Cross-language parity check for the POAScan SDK.

Runs run_js.mjs (Node) and run_py.py (Python) over the shared vectors.json, then compares the two results
case by case. The two SDKs name the same thing in two casings (camelCase in JS, snake_case in Python), so
before comparing we lower every dict key to snake_case; a key that is absent on one side and null on the
other is treated as equal (JS drops undefined keys, Python keeps None); numbers compare with a small
tolerance so a float printed by two languages still matches. Any structural or value difference fails.

Pure and read-only: no network, no keys, no money. Usage: python3 sdk/parity/parity.py (needs node on PATH).
Importable: compare(js_result, py_result) -> list of (case_id, ok, detail)."""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_CAMEL = re.compile(r"(?<=[a-z0-9])([A-Z])")
TOL = 1e-9


def to_snake(key):
    return _CAMEL.sub(r"_\1", key).lower()


def norm(x):
    """Lower dict keys to snake_case recursively and drop null/None values so absent == null."""
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if v is None:
                continue
            out[to_snake(k)] = norm(v)
        return out
    if isinstance(x, list):
        return [norm(v) for v in x]
    return x


def equal(a, b, path="out"):
    """Deep compare two normalized values. Returns (ok, detail)."""
    if isinstance(a, bool) or isinstance(b, bool):
        if a is b:
            return True, ""
        return False, f"{path}: {a!r} != {b!r}"
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if abs(a - b) <= TOL * max(1.0, abs(a), abs(b)):
            return True, ""
        return False, f"{path}: {a!r} != {b!r}"
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            ok, detail = equal(a.get(k), b.get(k), f"{path}.{k}")
            if not ok:
                return ok, detail
        return True, ""
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False, f"{path}: list length {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            ok, detail = equal(x, y, f"{path}[{i}]")
            if not ok:
                return ok, detail
        return True, ""
    if a == b:
        return True, ""
    return False, f"{path}: {a!r} != {b!r}"


def compare(js_result, py_result):
    """Compare the two runner results. Returns a list of (case_id, ok, detail)."""
    jc = {c["id"]: c for c in js_result["cases"]}
    pc = {c["id"]: c for c in py_result["cases"]}
    rows = []
    for cid in [c["id"] for c in js_result["cases"]]:
        if cid not in pc:
            rows.append((cid, False, "missing in Python result"))
            continue
        ok, detail = equal(norm(jc[cid]["out"]), norm(pc[cid]["out"]))
        rows.append((cid, ok, detail))
    for cid in pc:
        if cid not in jc:
            rows.append((cid, False, "missing in JS result"))
    return rows


def _run(cmd):
    p = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
    if p.returncode != 0:
        sys.stderr.write(p.stderr)
        raise SystemExit(f"runner failed: {' '.join(cmd)} (exit {p.returncode})")
    return json.loads(p.stdout)


def main():
    js = _run(["node", "run_js.mjs"])
    py = _run([sys.executable, "run_py.py"])
    rows = compare(js, py)
    fails = []
    for cid, ok, detail in rows:
        print(("ok   " if ok else "FAIL ") + cid + (f"  {detail}" if detail else ""))
        if not ok:
            fails.append(cid)
    if js.get("version") != py.get("version"):
        print(f"note: SDK versions differ js={js.get('version')} py={py.get('version')}")
    print(f"{len(rows) - len(fails)}/{len(rows)} cases match" if not fails else f"{len(fails)} mismatched")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
