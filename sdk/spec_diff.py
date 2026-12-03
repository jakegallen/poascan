"""Diff a live OpenAPI spec against the pinned SDK snapshot and fail on breaking changes.

    python3 sdk/spec_diff.py --side swap                  # live https://poaswap.io/api/v1/openapi.json
    python3 sdk/spec_diff.py --side scan                  # live https://poascan.io/openapi.json
    python3 sdk/spec_diff.py --side scan --live repo      # this repo's spec (poascan.agentapi.openapi())
    python3 sdk/spec_diff.py --side swap --live FILE

Breaking, for an operation the SDK exposes: the operation is gone, a parameter the SDK sends is gone or moved,
or a new required parameter appeared. Added operations and optional parameters are listed, not failed.
Exit 0 when nothing breaks, 1 when something does, 2 when the live spec can't be read."""
import json, os, sys, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gen  # noqa: E402

LIVE = {"scan": "https://poascan.io/openapi.json", "swap": gen.SWAP_SPEC_URL}

def fetch(src, side):
    if src == "repo":
        sys.path.insert(0, gen.ROOT)
        from poascan import agentapi as AG
        return AG.openapi()
    if src.startswith("https://"):
        req = urllib.request.Request(src, headers={"User-Agent": "poascan-sdk-spec-diff/1", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read(10_000_000))
    return json.load(open(src))

def params(spec, method, path):
    op = (spec.get("paths", {}).get(path) or {}).get(method.lower())
    if op is None: return None
    return {p["name"]: (p["in"], bool(p.get("required"))) for p in op.get("parameters") or []}

def diff(side, pinned, live):
    breaking, added = [], []
    mine = gen.ops(pinned, side)
    for o in mine:
        now = params(live, o["method"], o["path"])
        tag = f'{o["method"]} {o["path"]}'
        if now is None: breaking.append(f"{tag}: operation removed"); continue
        was = params(pinned, o["method"], o["path"])
        for n, (where, _) in was.items():
            if n not in now: breaking.append(f"{tag}: parameter {n} removed")
            elif now[n][0] != where: breaking.append(f"{tag}: parameter {n} moved from {where} to {now[n][0]}")
        for n, (where, req) in now.items():
            if n not in was and req: breaking.append(f"{tag}: new required {where} parameter {n}")
            elif n not in was: added.append(f"{tag}: new optional parameter {n}")
    if side == "swap":
        for path, need in gen.SWAP_STREAMS.items():   # the stream helpers: path still there, GET, and the query names they send
            now = params(live, "GET", path)
            if now is None: breaking.append(f"GET {path}: stream removed"); continue
            for n in need:
                if n not in now: breaking.append(f"GET {path}: parameter {n} removed")
            for n, (where, req) in now.items():
                if req and n not in need: breaking.append(f"GET {path}: new required {where} parameter {n}")
        pm, lm = pinned.get("components", {}).get("schemas", {}), live.get("components", {}).get("schemas", {})
        for name in gen.SWAP_MODELS:   # additive only: a model or a field the SDK types must not disappear or change type
            if name not in lm: breaking.append(f"model {name}: removed"); continue
            for f, sc in (pm.get(name, {}).get("properties") or {}).items():
                now_sc = (lm[name].get("properties") or {}).get(f)
                if now_sc is None: breaking.append(f"model {name}: field {f} removed")
                elif now_sc.get("type") != sc.get("type") or now_sc.get("$ref") != sc.get("$ref"): breaking.append(f"model {name}: field {f} changed type")
            for f in (lm[name].get("properties") or {}):
                if f not in (pm.get(name, {}).get("properties") or {}): added.append(f"model {name}: new field {f}")
    have = {(o["method"], o["path"]) for o in mine}
    for o in gen.ops(live, side):
        if (o["method"], o["path"]) not in have: added.append(f'{o["method"]} {o["path"]}: new operation (regenerate to add it)')
    return breaking, added

def main():
    a = sys.argv
    side = a[a.index("--side") + 1] if "--side" in a else "swap"
    src = a[a.index("--live") + 1] if "--live" in a else LIVE[side]
    pinned = gen.load(side)
    try: live = fetch(src, side)
    except Exception as e:
        print(f"{side}: could not read the live spec ({type(e).__name__})"); return 2
    breaking, added = diff(side, pinned, live)
    print(f'{side}: pinned {pinned["info"]["version"]}, live {live.get("info", {}).get("version")} ({src})')
    for x in added: print("  added    " + x)
    for x in breaking: print("  BREAKING " + x)
    print(f"{side}: {len(breaking)} breaking, {len(added)} added")
    return 1 if breaking else 0

if __name__ == "__main__": sys.exit(main())
