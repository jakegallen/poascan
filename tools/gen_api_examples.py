"""Build poascan/data/api_examples.json: an example body and an inferred typed schema for the top 20 API routes
(1.26.456, API review P8). Reads POAScan's own public API once per route (cached reads; no minepoa.com call).
Run: python3 tools/gen_api_examples.py [base]. Routes not reachable yet (new in this release) keep their hand-written entry."""
import json, os, sys, urllib.request

BASE = (([a for a in sys.argv[1:] if not a.startswith("--")] or ["https://poascan.io"])[0]).rstrip("/")
OUT = os.path.join(os.path.dirname(__file__), "..", "poascan", "data", "api_examples.json")
TOP = ["/summary?lite=1", "/health", "/status", "/txs?limit=2", "/tx/{hash}", "/address/{address}", "/address/{address}/txs",
       "/address/{address}/standing", "/earn/{address}", "/epochs", "/epoch/{n}", "/search?q={address}", "/richlist", "/params", "/routes",
       "/agents/{address}", "/addresses?ids={address}", "/network/warming", "/limits", "/atp20/tokens?limit=2"]

def get(p):
    r = urllib.request.Request(BASE + "/api/v1" + p, headers={"User-Agent": "poascan-docs-gen"})
    with urllib.request.urlopen(r, timeout=30) as f: return json.load(f)

DENY = ("plus1", "/api/swaps")   # never in the public spec: a private name, and the swap routes stay undocumented

def shrink(v, d=0):
    """Small and public: 2 list items, nested maps cut to 6 keys (address and endpoint maps), no html, no denied words."""
    if isinstance(v, list): return [shrink(x, d + 1) for x in v[:2]]
    if isinstance(v, dict):
        if d >= 4: return {}
        items = [(k, x) for k, x in v.items() if k != "html" and not k.endswith("_html") and not any(w in str(k).lower() for w in DENY)]
        many = d > 0 and (len(items) > 12 or sum(str(k).startswith(("poa1", "/")) for k, _ in items) > 3)
        return {k: shrink(x, d + 1) for k, x in items[:6 if many else 40] if not any(w in json.dumps(x).lower() for w in DENY)}
    if isinstance(v, str):
        if any(w in v.lower() for w in DENY): return "..."
        if len(v) > 160: return v[:157] + "..."
    return v

def schema(v, d=0):
    if v is None: return {}
    if isinstance(v, bool): return {"type": "boolean"}
    if isinstance(v, int): return {"type": "integer"}
    if isinstance(v, float): return {"type": "number"}
    if isinstance(v, str): return {"type": "string"}
    if isinstance(v, list): return {"type": "array", "items": schema(v[0], d + 1) if v and d < 3 else {}}
    if d >= 3: return {"type": "object"}
    return {"type": "object", "additionalProperties": True, "properties": {k: schema(x, d + 1) for k, x in v.items()}}

def main():
    old = json.load(open(OUT)) if os.path.exists(OUT) else {}
    if "--reshrink" in sys.argv:   # tidy the stored examples without reading the site
        out = old
        for k, v in out.items(): v["example"] = shrink(v["example"]); v["schema"] = schema(v["example"])
        assert not any(w in json.dumps(out).lower() for w in DENY)
        json.dump(out, open(OUT, "w"), indent=1, sort_keys=True); return
    rl = get("/richlist"); rows = rl if isinstance(rl, list) else rl.get("rows", [])
    addr = rows[0].get("addr") or rows[0].get("address")
    tx = get("/txs?limit=1"); tx = tx[0]["id"] if isinstance(tx, list) else tx["rows"][0]["id"]
    ep = get("/epochs"); ep = ep if isinstance(ep, list) else ep.get("rows", [])
    n = ep[0].get("epoch") if ep else 0
    out = {}
    for t in TOP:
        p = t.format(address=addr, hash=tx, n=n)
        key = "/api/v1" + t.split("?")[0]
        key = key.replace("/agents/{address}", "/agents/{agent}")
        try: body = get(p)
        except Exception as e:
            if key in old: out[key] = old[key]
            print("keep", key, type(e).__name__); continue
        if isinstance(body, dict): body.pop("meta", None)
        ex = shrink(body)
        out[key] = {"example": ex, "schema": schema(ex), "request": "/api/v1" + t.replace("{address}", "<poa1...>").replace("{hash}", "<64 hex>").replace("{n}", "<epoch>")}
        print("ok", key)
    for k, v in out.items():
        v["example"] = shrink(v["example"]); v["schema"] = schema(v["example"])
    blob = json.dumps(out).lower()
    assert not any(w in blob for w in DENY), "denied word in examples"
    json.dump(out, open(OUT, "w"), indent=1, sort_keys=True)

if __name__ == "__main__": main()
