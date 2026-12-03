"""Generate the SDK operation layers from the two pinned OpenAPI snapshots.

    python3 sdk/gen.py              # from sdk/specs/*.openapi.json, no network
    python3 sdk/gen.py --refresh    # first re-pin: POAScan from this repo, POASwap from its public spec URL

client.scan comes from POAScan's spec; client.swap comes only from POASwap's public spec
(https://poaswap.io/api/v1/openapi.json). Writes sdk/python/poascan/_scan.py and _swap.py, and
sdk/js/src/scan.generated.js, swap.generated.js and generated.d.ts. Hand layers live beside them."""
import json, keyword, os, re, sys, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SPECS = os.path.join(HERE, "specs")
SWAP_SPEC_URL = "https://poaswap.io/api/v1/openapi.json"

# POASwap side: reads, plus the dry run compose, the Relay quote and the public balance read. No other write, nothing that signs or pays.
SWAP_POSTS = {"/compose", "/relay/quote", "/balance"}
# Hand written layer (stream helpers): these GET paths and these models are part of the SDK surface and are watched by spec_diff.py.
SWAP_STREAMS = {"/stream": [], "/fills/stream": ["pair"], "/track/stream": ["offer"], "/agent/stream": [], "/swap-alerts/{id}/stream": ["since", "id", "Authorization"]}
SWAP_MODELS = ["Book", "BookLevel", "BookPair", "BookPayout", "Quote", "QuotePair", "QuoteOffer", "QuoteError"]
SWAP_SKIP = {"/stream", "/track/stream", "/agent/stream", "/fills/stream", "/beacon", "/swap-alerts/{id}/stream"}   # event streams are hand-written helpers; beacon is a page internal
SWAP_BETA = {"/balance", "/", "/limits", "/candles", "/fills", "/agents/{agent}", "/incidents", "/webhooks/{id}/deliveries"}
SWAP_UNSTABLE = {"/actions", "/actions/{action_id}"}   # write and builder status: shapes may change
SCAN_SKIP = {"/mcp", "/healthz"}
SECRET_HEADERS = {"X-POAScan-Secret": "secret", "X-POASwap-Token": "token", "Authorization": "token"}
SWAP_BEARER = ("/alerts/", "/price-alerts/")   # the public spec says these take Authorization: Bearer <secret>

def snake(s):
    s = re.sub(r"[^A-Za-z0-9]+", "_", s)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower().strip("_")
    return s + "_" if keyword.iskeyword(s) or s in ("self",) else s

def camel(s):
    w = [x for x in re.split(r"[^A-Za-z0-9]+", s) if x]
    return w[0][:1].lower() + w[0][1:] + "".join(x[:1].upper() + x[1:] for x in w[1:]) if w else s

def swap_id(method, path):
    """POASwap's spec has no operationIds: name from the path. GET /swaps/{offer_id} -> swaps_by_offer_id."""
    if path == "/": return "index"
    parts = []
    for seg in path.strip("/").split("/"):
        m = re.fullmatch(r"\{(.+)\}", seg)
        parts.append("by_" + m.group(1) if m else seg.replace(".", "_").replace("-", "_"))
    n = "_".join(parts)
    return n + ("_post" if method == "post" and path not in ("/relay/quote",) else "")

def stability(side, path):
    if side == "swap":
        if path in SWAP_UNSTABLE: return "unstable"
        if path in SWAP_BETA or path.startswith("/intents"): return "beta"
    return "stable"

def ops(spec, side):
    out = []
    for path, item in spec["paths"].items():
        if side == "scan" and path in SCAN_SKIP: continue
        if side == "swap" and path in SWAP_SKIP: continue
        for m, o in item.items():
            if m not in ("get", "post", "put", "delete", "patch"): continue
            if side == "swap" and not (m == "get" or (m == "post" and path in SWAP_POSTS)): continue
            ps = o.get("parameters") or []
            oid = o.get("operationId") if side == "scan" else swap_id(m, path)
            out.append(dict(id=oid, method=m.upper(), path=path, summary=(o.get("summary") or "").strip(),
                            path_params=[p["name"] for p in ps if p["in"] == "path"],
                            query=[p["name"] for p in ps if p["in"] == "query"],
                            headers=[p["name"] for p in ps if p["in"] == "header"] + (["Authorization"] if side == "swap" and path.startswith(SWAP_BEARER) else []), body="requestBody" in o or m == "post",
                            cost=o.get("x-cost"), deprecated=bool(o.get("deprecated")), stability=stability(side, path)))
    if side == "swap":
        rets, qts = swap_returns(spec), swap_query_types(spec)
        for o in out:
            o["ret"] = rets.get(o["id"])
            o["qparams"] = qts.get(o["id"], [])
            o["qdocs"] = [(p["name"], p["description"]) for p in o["qparams"] if p.get("description")]
    out.sort(key=lambda x: x["id"])
    seen = set()
    for o in out:
        assert o["id"], "missing operation id " + o["path"]
        assert o["id"] not in seen, "duplicate operation id " + o["id"]; seen.add(o["id"])
    return out


# ---- Models from the pinned POASwap spec (components.schemas): TypeScript interfaces and Python TypedDicts. Additive across spec versions.
def ref_name(r): return r.rsplit("/", 1)[-1]

def ts_type(sc, ind="  "):
    if not isinstance(sc, dict): return "unknown"
    if "$ref" in sc: t = ref_name(sc["$ref"])
    elif "allOf" in sc and len(sc["allOf"]) == 1: return ts_type({**sc["allOf"][0], "nullable": sc.get("nullable")}, ind)
    elif "enum" in sc: t = " | ".join(json.dumps(e) for e in sc["enum"])
    else:
        ty = sc.get("type")
        if ty in ("integer", "number"): t = "number"
        elif ty == "string": t = "string"
        elif ty == "boolean": t = "boolean"
        elif ty == "array": t = "Array<" + ts_type(sc.get("items", {}), ind) + ">"
        elif ty == "object" or "properties" in sc:
            props = sc.get("properties")
            if props:
                req = set(sc.get("required", []))
                body = "".join(f"{ind}  {json.dumps(k) if not re.fullmatch(r'[A-Za-z_]\w*', k) else k}{'' if k in req else '?'}: {ts_type(v, ind + '  ')};\n" for k, v in props.items())
                t = "{\n" + body + ind + "}"
            elif isinstance(sc.get("additionalProperties"), dict): t = "Record<string, " + ts_type(sc["additionalProperties"], ind) + ">"
            else: t = "Record<string, unknown>"
        else: t = "unknown"
    return t + (" | null" if sc.get("nullable") and "null" not in t else "")

def ts_models(spec):
    L = ["", "// Models from the pinned POASwap spec " + spec["info"]["version"] + ". Every field is optional unless the spec marks it required."]
    for name, sc in spec["components"]["schemas"].items():
        L.append(f"export interface {name} " + (ts_type(sc, "") if sc.get("properties") else "{ [key: string]: unknown }"))
    return "\n".join(L) + "\n"

def py_type(sc):
    if not isinstance(sc, dict): return "Any"
    if "$ref" in sc: t = repr(ref_name(sc["$ref"]))
    elif "allOf" in sc and len(sc["allOf"]) == 1: return py_type({**sc["allOf"][0], "nullable": sc.get("nullable")})
    elif "enum" in sc:
        t = "Literal[" + ", ".join(repr(e) for e in sc["enum"]) + "]"
    else:
        ty = sc.get("type")
        if ty == "integer": t = "int"
        elif ty == "number": t = "float"
        elif ty == "string": t = "str"
        elif ty == "boolean": t = "bool"
        elif ty == "array": t = "List[" + py_type(sc.get("items", {})) + "]"
        elif ty == "object" or "properties" in sc: t = "Dict[str, Any]"
        else: t = "Any"
    return f"Optional[{t}]" if sc.get("nullable") else t

def py_models(spec):
    L = ['"""Generated by sdk/gen.py from the pinned POASwap spec ' + spec["info"]["version"] + '. Do not edit; run python3 sdk/gen.py.',
         "", "Plain TypedDicts for type checkers: a reply is still an ordinary dict. Every key may be missing; a nullable one may be None.\"\"\"",
         "from typing import Any, Dict, List, Literal, Optional, TypedDict", ""]
    for name, sc in spec["components"]["schemas"].items():
        props = sc.get("properties") or {}
        L += ["", f"class {name}(TypedDict, total=False):"]
        d = (sc.get("description") or "").replace('"""', "'").replace("\\", "/").strip()
        L.append(f'    """{d or name}"""')
        for k, v in props.items():
            if k.isidentifier() and not keyword.iskeyword(k): L.append(f"    {k}: {py_type(v)}")
        if not props or not all(k.isidentifier() and not keyword.iskeyword(k) for k in props):
            L.append("    pass" if not props else "")
    L += ["", "", "__all__ = " + repr(list(spec["components"]["schemas"])), ""]
    return "\n".join(L)

# swap operations whose 200 answer is a named model, for typed returns
def swap_returns(spec):
    out = {}
    for path, item in spec["paths"].items():
        g = item.get("get")
        if not g: continue
        r = (((g.get("responses") or {}).get("200") or {}).get("content") or {}).get("application/json", {}).get("schema", {})
        if "$ref" in r: out[swap_id("get", path)] = ref_name(r["$ref"])
    return out

def swap_query_types(spec):
    """operation id -> TS members for its query parameters, with the spec's description as the doc."""
    out = {}
    for path, item in spec["paths"].items():
        for m, o in item.items():
            if m not in ("get", "post"): continue
            ps = [p for p in (o.get("parameters") or []) if p["in"] == "query"]
            if ps: out[swap_id(m, path)] = ps
    return out

def note(o):
    return (f' {o["method"]} {o["path"]}.' + (f' Cost {o["cost"]}.' if o["cost"] is not None else "")
            + (" Deprecated." if o["deprecated"] else "") + (" Beta: may change." if o["stability"] == "beta" else "")
            + (" Unstable: shape may change." if o["stability"] == "unstable" else ""))

def py(side, ops_, version):
    cls = "ScanOps" if side == "scan" else "SwapOps"
    L = ['"""Generated by sdk/gen.py from the pinned ' + side + ' spec. Do not edit; run python3 sdk/gen.py."""', "",
         f'SPEC_VERSION = "{version}"', "", "OPS = {"]
    for o in ops_: L.append(f'    {o["id"]!r}: ({o["method"]!r}, {o["path"]!r}),')
    L += ["}", "", "STABILITY = {"]
    for o in ops_:
        if o["stability"] != "stable": L.append(f'    {o["id"]!r}: {o["stability"]!r},')
    L += ["}", "", "", f"class {cls}:", '    """One method per operation. Each returns the parsed JSON body."""', ""]
    names = set()
    for o in ops_:
        n = snake(o["id"]); assert n not in names, n; names.add(n)
        pp = [snake(p) for p in o["path_params"]]
        qmap = {snake(q): q for q in o["query"]}
        hmap = {SECRET_HEADERS.get(h, snake(h)): h for h in o["headers"]}
        args = ["self"] + pp + (["body=None"] if o["body"] else [])
        kw = [f"{k}=None" for k in qmap] + [f"{k}=None" for k in hmap]
        sig = ", ".join(args + (["*"] + kw if kw else []) + ["**extra"])
        doc = ((o["summary"] or o["id"]) + note(o)).replace('"""', "'").replace("\\", "/")
        L.append(f"    def {n}({sig}):")
        L.append(f'        """{doc}"""' if not o.get("qdocs") else '        """' + doc + "\n\n" + "\n".join(f"        {snake(q)}: {d}".replace('"""', "'").replace("\\", "/") for q, d in o["qdocs"]) + '\n        """')
        L.append(f'        return self._op({o["id"]!r}, {{{", ".join(f"{p!r}: {snake(p)}" for p in o["path_params"])}}}, '
                 f'{{{", ".join(f"{q!r}: {k}" for k, q in qmap.items())}}}, extra, '
                 f'{"body" if o["body"] else "None"}, {{{", ".join(f"{h!r}: {k}" for k, h in hmap.items())}}})')
        L.append("")
    return "\n".join(L).rstrip() + "\n"

def js(side, ops_, version):
    fn = "installScanOps" if side == "scan" else "installSwapOps"
    L = [f"// Generated by sdk/gen.py from the pinned {side} spec. Do not edit; run python3 sdk/gen.py.", "",
         f'export const SPEC_VERSION = "{version}";', "", "export const OPS = {"]
    for o in ops_: L.append(f'  {json.dumps(camel(o["id"]))}: [{json.dumps(o["method"])}, {json.dumps(o["path"])}, {json.dumps(o["headers"])}],')
    L += ["};", "", "export const STABILITY = {"]
    for o in ops_:
        if o["stability"] != "stable": L.append(f'  {json.dumps(camel(o["id"]))}: {json.dumps(o["stability"])},')
    L += ["};", "", "/** Installs one method per operation on a client class. */", f"export function {fn}(Cls) {{"]
    iface = "ScanOps" if side == "scan" else "SwapOps"
    D = [f"export interface {iface} {{"]
    names = set()
    for o in ops_:
        n = camel(o["id"]); assert n not in names, n; names.add(n)
        args = [camel(p) for p in o["path_params"]] + (["body"] if o["body"] else []) + ["options = {}"]
        doc = ((o["summary"] or o["id"]) + note(o)).replace("*/", "*")
        L.append(f'  /** {doc} */')
        L.append(f'  Cls.prototype.{n} = function ({", ".join(args)}) {{')
        L.append(f'    return this._op({json.dumps(camel(o["id"]))}, {{{", ".join(f"{json.dumps(p)}: {camel(p)}" for p in o["path_params"])}}}, options, {"body" if o["body"] else "undefined"});')
        L.append("  };")
        qp = o.get("qparams") or []
        opt = "OpOptions" + (" & { " + " ".join(f'{json.dumps(q["name"]) if not re.fullmatch(r"[A-Za-z_]\w*", q["name"]) else q["name"]}{"" if q.get("required") else "?"}: {ts_type(q.get("schema", {}))};' for q in qp) + " }" if qp else "")
        dargs = [f"{camel(p)}: string | number" for p in o["path_params"]] + (["body?: Record<string, unknown>"] if o["body"] else []) + [f"options?: {opt}"]
        D.append("  /** " + doc + "".join(f'\n   * @param options.{q} {d.replace("*/", "*")}' for q, d in o.get("qdocs", [])) + " */")
        D.append(f'  {n}({", ".join(dargs)}): Promise<{o.get("ret") or "any"}>;')
    L += ["}", ""]; D += ["}", ""]
    return "\n".join(L), "\n".join(D)

def refresh():
    sys.path.insert(0, ROOT)
    from poascan import agentapi as AG
    json.dump(AG.openapi(), open(os.path.join(SPECS, "poascan.openapi.json"), "w"), indent=1, sort_keys=True)
    req = urllib.request.Request(SWAP_SPEC_URL, headers={"User-Agent": "poascan-sdk-gen/1", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r: sw = json.loads(r.read(10_000_000))
    json.dump(sw, open(os.path.join(SPECS, "poaswap.openapi.json"), "w"), indent=1, sort_keys=True)

def load(side):
    return json.load(open(os.path.join(SPECS, ("poascan" if side == "scan" else "poaswap") + ".openapi.json")))

def main():
    if "--refresh" in sys.argv: refresh()
    D = ["// Generated by sdk/gen.py. Do not edit.",
         "export interface OpOptions { signal?: AbortSignal; secret?: string; token?: string; [query: string]: unknown }"]
    for side in ("scan", "swap"):
        spec = load(side); version = spec["info"]["version"]; o = ops(spec, side)
        open(os.path.join(HERE, "python", "poascan", f"_{side}.py"), "w").write(py(side, o, version))
        a, d = js(side, o, version)
        open(os.path.join(HERE, "js", "src", f"{side}.generated.js"), "w").write(a)
        D.append(d)
        if side == "swap":
            D.append(ts_models(spec))
            open(os.path.join(HERE, "python", "poascan", "_swap_models.py"), "w").write(py_models(spec))
        print(f"{side}: {len(o)} operations from spec {version}")
    open(os.path.join(HERE, "js", "src", "generated.d.ts"), "w").write("\n".join(D))

if __name__ == "__main__": main()
