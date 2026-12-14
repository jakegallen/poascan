"""WS4 edge staleness guard (poascan/healthedge.py, flag POASCAN_HEALTH_EDGE). No network, no database.

Checks the pure helper that server.send() and the /api/health builder call: with the flag on, every probe path
(/api/health, /healthz, /api/swaps/status, /api/routes, and the /api/v1 aliases that _norm folds in) gains the full
no-store family and an X-Generated-At header, on both the 200 and the 503 header sets, and the health body gains an
additive generated_at; a non-probe path is untouched. With the flag off every call is a byte-identical pass through.
Usage: python3 tools/health_edge_test.py"""
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import healthedge as HE   # noqa: E402

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    ok or fails.append(name)


ISO = "2026-12-13T00:00:00Z"   # pinned stamp so assertions are exact
NOSTORE = {"Cache-Control": "no-store", "CDN-Cache-Control": "no-store",
           "Cloudflare-CDN-Cache-Control": "no-store", "Surrogate-Control": "no-store", "Pragma": "no-cache"}
PROBES = ["/api/health", "/healthz", "/api/swaps/status", "/api/routes"]
# What the server passes through _norm before calling the helper (the /api/v1 forms fold to these).
NON_PROBES = ["/api/txs", "/api/swaps", "/", "/api/summary", "/healthz/x", "/api/health/extra"]


# --- flag off: pure pass through, byte identical ---
os.environ["POASCAN_HEALTH_EDGE"] = ""
check("off: on() false", HE.on() is False)
for p in PROBES + NON_PROBES:
    base = {"X-API-Version": "1", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
    out = HE.apply_headers(p, base, generated_at=ISO)
    check("off: headers unchanged " + p, out is base and out == {"X-API-Version": "1", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})
body = {"ok": True, "state": "OK"}
out = HE.stamp(body)
check("off: body unchanged identity", out is body and "generated_at" not in out)

# --- flag on ---
for flag in ("1", "true"):
    os.environ["POASCAN_HEALTH_EDGE"] = flag
    check(flag + ": on() true", HE.on() is True)

os.environ["POASCAN_HEALTH_EDGE"] = "1"

# probe paths, 200-style header set (CORS open) and 503-style header set (with Retry-After, CORS open)
for p in PROBES:
    h200 = HE.apply_headers(p, {"X-API-Version": "1", "Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=15"}, generated_at=ISO)
    ok = all(h200.get(k) == v for k, v in NOSTORE.items())
    check("on 200: no-store family on " + p, ok)
    check("on 200: X-Generated-At set " + p, h200.get("X-Generated-At") == ISO)
    check("on 200: exposed to CORS " + p, "X-Generated-At" in (h200.get("Access-Control-Expose-Headers") or ""))
    h503 = HE.apply_headers(p, {"X-API-Version": "1", "Retry-After": "60", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}, generated_at=ISO)
    check("on 503: no-store family on " + p, all(h503.get(k) == v for k, v in NOSTORE.items()))
    check("on 503: Retry-After kept " + p, h503.get("Retry-After") == "60")
    check("on 503: X-Generated-At set " + p, h503.get("X-Generated-At") == ISO)

# a probe with no CORS header does not invent an expose header
hz = HE.apply_headers("/healthz", {"Cache-Control": "no-store"}, generated_at=ISO)
check("on: /healthz no expose header without CORS", "Access-Control-Expose-Headers" not in hz)
check("on: /healthz gets no-store family", all(hz.get(k) == v for k, v in NOSTORE.items()))

# non-probe paths are left exactly as they came in, flag on or off
for p in NON_PROBES:
    base = {"Cache-Control": "max-age=15", "Access-Control-Allow-Origin": "*"}
    out = HE.apply_headers(p, base, generated_at=ISO)
    check("on: non-probe untouched " + p, out is base and "X-Generated-At" not in out and out.get("Cache-Control") == "max-age=15")

# health body stamped, additive, never overwriting an existing key
body = {"ok": False, "state": "Partial", "core_not_ok": ["Tx list"]}
out = HE.stamp(body)
check("on: body gains generated_at", "generated_at" in out and out["ok"] is False and out["state"] == "Partial")
check("on: body stamp is additive copy", body == {"ok": False, "state": "Partial", "core_not_ok": ["Tx list"]})
pre = {"ok": True, "generated_at": "keep"}
check("on: existing generated_at kept", HE.stamp(pre)["generated_at"] == "keep")
check("on: non-dict body passes through", HE.stamp("ok\n") == "ok\n")

# now_iso shape
check("now_iso ends Z and has T", HE.now_iso().endswith("Z") and "T" in HE.now_iso() and len(HE.now_iso()) == 20)

print(("FAIL " + str(len(fails)) + " checks: " + ", ".join(fails)) if fails else "PASS health_edge_test")
sys.exit(1 if fails else 0)
