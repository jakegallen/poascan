"""WS4 edge staleness guard for the health and status probes (POASCAN_HEALTH_EDGE, default off).

Evidence (Dec 11): an edge served a 2.9 h old 200 OK copy of /api/v1/health while the origin said Partial, because a
CDN cache rule or serve-stale ignored the origin no-store header. The origin side of the fix is here: on the read only
probe paths, send the full no-store family (browser, CDN, Cloudflare, legacy surrogate, Pragma) plus an additive
X-Generated-At header, and stamp an additive generated_at onto the health body so a monitor can tell a fresh answer
from a stale one. The Cloudflare side (a Bypass cache rule and serve-stale off for these paths) is for Jake; Emblem
Build does not touch Cloudflare.

Flag off: every function here is a pure pass through, so the public surface stays byte identical. The flag is read at
call time so a test can toggle it without reimporting.
"""
import os
import datetime

# Normalized probe paths (server._norm folds /api/v1/* to /api/*). /readyz is not served by this origin, so it is not
# listed; add it here if one is ever added. /api/swaps/status is the normal form of /api/v1/swaps/status.
PATHS = ("/api/health", "/healthz", "/api/swaps/status", "/api/routes")

# No cached copy at any layer. Cloudflare-CDN-Cache-Control and Surrogate-Control cover edges that ignore CDN-Cache-Control.
_NOSTORE = {
    "Cache-Control": "no-store",
    "CDN-Cache-Control": "no-store",
    "Cloudflare-CDN-Cache-Control": "no-store",
    "Surrogate-Control": "no-store",
    "Pragma": "no-cache",
}


def on():
    """True when POASCAN_HEALTH_EDGE is exactly 1 or true (same parse as the other POASCAN flags)."""
    return os.environ.get("POASCAN_HEALTH_EDGE", "") in ("1", "true")


def matches(norm_path):
    return norm_path in PATHS


def now_iso():
    """ISO 8601 UTC to the second, Z suffixed."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def apply_headers(norm_path, hdr, generated_at=None):
    """Return hdr merged with the no-store family and X-Generated-At when the flag is on and the path is a probe.
    Pure pass through (returns the same object) otherwise, so flag off is byte identical. Covers 200 and 503 alike:
    the caller passes every response's headers through this one chokepoint."""
    if not on() or not matches(norm_path):
        return hdr
    out = dict(hdr or {})
    out.update(_NOSTORE)
    out["X-Generated-At"] = generated_at or now_iso()
    # When CORS is open on the path, let a browser monitor read the new header.
    if "Access-Control-Allow-Origin" in out:
        ex = out.get("Access-Control-Expose-Headers")
        if not ex:
            out["Access-Control-Expose-Headers"] = "X-Generated-At"
        elif "X-Generated-At" not in ex:
            out["Access-Control-Expose-Headers"] = ex + ", X-Generated-At"
    return out


def stamp(body):
    """Add an additive generated_at (ISO UTC) to a health dict body when the flag is on. Pure pass through otherwise,
    so flag off keeps the body byte identical. Never overwrites an existing key."""
    if not on() or not isinstance(body, dict) or "generated_at" in body:
        return body
    out = dict(body)
    out["generated_at"] = now_iso()
    return out
