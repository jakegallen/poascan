"""API contract pins for the /api/v1 surface (WS12 part 1, spec emblem-build-proposal.md section 12).

Pure and keyless: it calls agentapi.openapi() and reads agentapi.TOOLS in-process, with no server, no DB and no
network. It pins the public contract that every change must keep (path and tool counts, operationId uniqueness,
responses present, per-route x-cost, the shared Error body and the list-response freshness headers), and it reports
the pagination and header gaps that WS12 part 2 fills behind POASCAN_API_V2_HEADERS (X-Next-Cursor, RateLimit-*,
ETag/304). The report lines never fail the build; only the pinned invariants do.

Usage: python3 tools/api_contract_test.py"""
import os, sys
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import agentapi

METHODS = ("get", "post", "put", "delete")
# documented exemptions: liveness and the MCP envelope carry no per-route cost
XCOST_EXEMPT = {("/healthz", "get"), ("/mcp", "post")}
PINNED_PATHS = 146
PINNED_TOOLS = 63


def _ops(paths):
    for path, item in paths.items():
        for method, op in item.items():
            if method in METHODS and isinstance(op, dict):
                yield path, method, op


def _params(op):
    return [p for p in op.get("parameters", []) if isinstance(p, dict)]


def main():
    doc = agentapi.openapi()
    paths = doc["paths"]
    fails = []

    def check(ok, msg):
        print(("ok   " if ok else "FAIL ") + msg)
        if not ok:
            fails.append(msg)

    def report(msg):
        print("info " + msg)

    check(doc.get("openapi") == "3.1.0", f"openapi version is 3.1.0 ({doc.get('openapi')})")
    check(len(paths) == PINNED_PATHS, f"path count pinned at {PINNED_PATHS} ({len(paths)})")
    check(len(agentapi.TOOLS) == PINNED_TOOLS, f"MCP tool count pinned at {PINNED_TOOLS} ({len(agentapi.TOOLS)})")

    oids = [op["operationId"] for _, _, op in _ops(paths) if "operationId" in op]
    missing_oid = [f"{p}:{m}" for p, m, op in _ops(paths) if "operationId" not in op]
    check(not missing_oid, f"every operation has an operationId ({missing_oid[:5]})")
    check(len(oids) == len(set(oids)), f"operationIds are unique ({len(oids)} total, {len(set(oids))} distinct)")

    no_resp = [f"{p}:{m}" for p, m, op in _ops(paths) if not op.get("responses")]
    check(not no_resp, f"every operation declares responses ({no_resp[:5]})")

    no_cost = [(p, m) for p, m, op in _ops(paths) if m in ("get", "post") and "x-cost" not in op]
    unexpected = [f"{p}:{m}" for (p, m) in no_cost if (p, m) not in XCOST_EXEMPT]
    check(not unexpected, f"every /api GET/POST op carries x-cost except liveness and /mcp ({unexpected[:5]})")

    err = doc.get("components", {}).get("schemas", {}).get("Error", {})
    check("error" in err.get("required", []), "shared Error body requires 'error'")
    check(err.get("properties", {}).get("code", {}).get("enum") == sorted(agentapi.ERROR_CODES),
          "Error.code enum matches ERROR_CODES")
    check(err.get("properties", {}).get("retry_after_s", {}).get("type") == "integer",
          "Error.retry_after_s is an integer (429 and 503)")

    # list reads carry the freshness header family (Meta goes on object reads, X- headers on lists and CSV)
    freshness = [p for p, m, op in _ops(paths)
                 if m == "get" and "X-API-Version" in op.get("responses", {}).get("200", {}).get("headers", {})]
    check(len(freshness) >= 140, f"list GETs carry X-API-Version freshness header ({len(freshness)})")

    # keyset pagination: when a cursor op declares a limit it must be a bounded integer (ops with a fixed page
    # size and no limit are reported below, not failed)
    cursor_ops = [(p, m, op) for p, m, op in _ops(paths) if any(q.get("name") == "cursor" for q in _params(op))]
    bad_limit = []
    for p, m, op in cursor_ops:
        lim = next((q for q in _params(op) if q.get("name") == "limit"), None)
        if lim is None:
            continue
        sch = lim.get("schema", {})
        if sch.get("type") != "integer" or not isinstance(sch.get("maximum"), int):
            bad_limit.append(f"{p}:{m}")
    check(not bad_limit, f"cursor ops that declare a limit bound it as an integer ({bad_limit[:5]})")

    # WS12 part 2 gaps (report only, filled behind POASCAN_API_V2_HEADERS):
    no_xnc = [p for p, m, op in cursor_ops
              if "X-Next-Cursor" not in op.get("responses", {}).get("200", {}).get("headers", {})]
    report(f"{len(no_xnc)} cursor ops do not yet document X-Next-Cursor (WS12 part 2): {no_xnc[:3]}...")
    no_limit = [p for p, m, op in cursor_ops if not any(q.get("name") == "limit" for q in _params(op))]
    report(f"{len(no_limit)} cursor ops have no limit param (fixed page size): {no_limit[:3]}...")
    limit_maxima = sorted(v for v in {next((q.get('schema', {}).get('maximum') for q in _params(op) if q.get('name') == 'limit'), None)
                          for _, _, op in cursor_ops} if v is not None)
    report(f"cursor-op limit maxima in use: {limit_maxima} (spec target is default 20 / max 100)")
    has_rl = any("RateLimit-Limit" in op.get("responses", {}).get("200", {}).get("headers", {}) for _, _, op in _ops(paths))
    report(f"RateLimit-* response headers present in spec: {has_rl} (WS12 part 2, flag on)")

    print(f"\n{'PASS' if not fails else 'FAIL'}: {len(fails)} failing invariant(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
