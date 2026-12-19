"""In-process API telemetry ring (POASCAN data ask 6a): per-UTC-minute request counts by surface (rest, mcp, csv),
success rate, p50 latency and the top endpoints by count. Keyed by route TEMPLATE only (never a raw path with an
address, hash or id) and with no client identifier. Fixed-size and reset on restart: at most KEEP_MIN minute buckets,
MAX_TMPL templates per bucket, and at most LAT_CAP latency samples per bucket. Recording never raises into a response."""
import threading, time, re

KEEP_MIN = 180          # minute buckets kept (3 h); old buckets pruned
MAX_TMPL = 300          # distinct route templates tracked per minute bucket
LAT_CAP = 256           # latency samples kept per minute bucket (bounded, for p50)

_lock = threading.Lock()
_mins = {}              # minute_ts -> dict(n, ok, surf{}, tmpl{}, lat[])

_POA = re.compile(r"/poa1[a-z0-9]{6,}")   # a poa1 bech32 address in a path is collapsed to a template token
_HEX = re.compile(r"/[0-9a-fA-F]{16,}")
_NUM = re.compile(r"/\d+")

def template(path):
    """Collapse a concrete path to its route template so no address, hash or id is ever stored as a key."""
    p = (path or "").split("?", 1)[0].rstrip("/") or "/"
    p = _POA.sub("/{addr}", p)
    p = _HEX.sub("/{hash}", p)
    p = _NUM.sub("/{n}", p)
    return p[:80]

# A 503 on these routes is a health REPORT (server answers 503 when the core feed is Degraded/Down), not a request the
# server turned away. Counting them would let uptime monitors dominate the busy sheds. Excluded from busy sheds.
_HEALTH_STATUS = ("/api/health", "/api/v1/health")


def _shed_endpoint(path):
    """A privacy/security-safe key for the shed top-endpoints. sheds are recorded for EVERY route on a 503/429, including
    pages and paths the key guard never saw (a reserve 503 answers before key_guard runs), so the raw path must never be
    echoed in the public /api/status block. Mirrors the server's own log redaction: check-ins collapse to /j/[check-in],
    a key-shaped or GUID path becomes [redacted], and an unrecognized long token (e.g. a pasted address) buckets as other."""
    from . import keysafe as KS
    p = (path or "").split("?", 1)[0]
    if p == "/j" or p.startswith("/j/"): return "/j/[check-in]"          # never store a check-in version/client (server.py log redaction)
    if KS.has_key(p) or KS.has_guid_value(p) or KS.GUID_PRE.search(p): return "[redacted]"
    t = template(p)
    # any segment longer than a normal route word or placeholder is an unnormalized id/address (base58, raw hash, ...): bucket it.
    if any(len(seg) > 24 for seg in t.split("/")): return "other"
    return t


def _surface(path, ctype):
    p = path or ""
    if p.startswith("/mcp"): return "mcp"
    if not (p.startswith("/api/") or p == "/api"): return None   # only API surfaces are counted
    if "format=csv" in p or p.split("?", 1)[0].endswith(".csv") or "text/csv" in (ctype or ""): return "csv"
    return "rest"

def record(path, code, ms, ctype=""):
    try:
        try: ic = int(code)
        except (TypeError, ValueError): ic = 0
        # A shed is a request the server turned away: 503 is a busy / warming / heavy-slot shed, 429 a per-client rate
        # cap. Counted for EVERY route, pages included, because the heaviest sheds are on the address and tx PAGES, not
        # the JSON API, so the API-surface gate below must not hide them.
        shed = "busy" if ic == 503 else "rate_limited" if ic == 429 else None
        # A health-report 503 (/api/health, /api/v1/health answer 503 when the core feed is Degraded/Down) is not a shed.
        if shed == "busy" and (path or "").split("?", 1)[0].rstrip("/") in _HEALTH_STATUS: shed = None
        surf = _surface(path, ctype)
        if surf is None and shed is None: return
        tmpl = template(path)
        m = (int(time.time()) // 60) * 60
        with _lock:
            b = _mins.get(m)
            if b is None:
                if len(_mins) >= KEEP_MIN:
                    for old in sorted(_mins)[:len(_mins) - KEEP_MIN + 1]: _mins.pop(old, None)
                b = _mins[m] = dict(n=0, ok=0, surf={}, tmpl={}, lat=[], shed={}, shed_ep={})
            if shed is not None:
                b["shed"][shed] = b["shed"].get(shed, 0) + 1
                sk = _shed_endpoint(path)   # redacted/bucketed key: never the raw path (keys, GUIDs, check-in ids, addresses)
                if sk in b["shed_ep"] or len(b["shed_ep"]) < MAX_TMPL:
                    b["shed_ep"][sk] = b["shed_ep"].get(sk, 0) + 1
                else:   # cap reached: keep total and top_endpoints consistent instead of silently dropping
                    b["shed_ep"]["other"] = b["shed_ep"].get("other", 0) + 1
            if surf is None: return   # a page shed: counted in shed / shed_ep only, never in the API request totals
            b["n"] += 1
            if 200 <= ic < 400: b["ok"] += 1
            b["surf"][surf] = b["surf"].get(surf, 0) + 1
            if tmpl in b["tmpl"] or len(b["tmpl"]) < MAX_TMPL:
                b["tmpl"][tmpl] = b["tmpl"].get(tmpl, 0) + 1
            if ms is not None and len(b["lat"]) < LAT_CAP:
                b["lat"].append(float(ms))
    except Exception:
        pass   # telemetry never breaks a response

def _p(sorted_xs, q):
    if not sorted_xs: return None
    i = min(len(sorted_xs) - 1, int(q * len(sorted_xs)))
    return round(sorted_xs[i], 1)

def snapshot(minutes=60):
    try: minutes = max(1, min(KEEP_MIN, int(minutes)))
    except (ValueError, TypeError): minutes = 60
    now_m = (int(time.time()) // 60) * 60
    cut = now_m - (minutes - 1) * 60
    with _lock:
        buckets = [(m, b) for m, b in _mins.items() if m >= cut]
    per_min, surf, tmpl, lat = [], {}, {}, []
    shed, shed_ep = {}, {}
    tot = ok = 0
    for m, b in sorted(buckets):
        per_min.append([m, b["n"]])
        tot += b["n"]; ok += b["ok"]
        for k, v in b["surf"].items(): surf[k] = surf.get(k, 0) + v
        for k, v in b["tmpl"].items(): tmpl[k] = tmpl.get(k, 0) + v
        for k, v in b.get("shed", {}).items(): shed[k] = shed.get(k, 0) + v
        for k, v in b.get("shed_ep", {}).items(): shed_ep[k] = shed_ep.get(k, 0) + v
        lat.extend(b["lat"])
    lat.sort()
    top = sorted(tmpl.items(), key=lambda kv: -kv[1])[:5]
    shed_top = sorted(shed_ep.items(), key=lambda kv: -kv[1])[:5]
    return dict(window_minutes=minutes, requests=tot, success_rate=(round(ok / tot, 4) if tot else None),
                by_surface=surf, per_minute=per_min, p50_ms=_p(lat, 0.50), p95_ms=_p(lat, 0.95),
                top_endpoints=[dict(endpoint=k, count=v) for k, v in top], sampled_requests=len(lat),
                sheds=dict(total=sum(shed.values()), by_reason=shed, top_endpoints=[dict(endpoint=k, count=v) for k, v in shed_top]),
                note="in-process, route-template keys only, no client identifiers; resets on restart")


def sheds(minutes=60):
    """Shed-by-reason summary for /api/status diagnostics: how many requests the server turned away in the window and
    which route templates shed most. busy = 503 (heavy slot, warming, upstream), rate_limited = 429 (per-client cap).
    Pages are included (the heaviest sheds are on the address and tx pages). Counts only, template keys, no client ids."""
    try: minutes = max(1, min(KEEP_MIN, int(minutes)))
    except (ValueError, TypeError): minutes = 60
    now_m = (int(time.time()) // 60) * 60
    cut = now_m - (minutes - 1) * 60
    with _lock:
        buckets = [b for m, b in _mins.items() if m >= cut]
    by_reason, ep = {}, {}
    for b in buckets:
        for k, v in b.get("shed", {}).items(): by_reason[k] = by_reason.get(k, 0) + v
        for k, v in b.get("shed_ep", {}).items(): ep[k] = ep.get(k, 0) + v
    top = sorted(ep.items(), key=lambda kv: -kv[1])[:5]
    return dict(window_minutes=minutes, total=sum(by_reason.values()), by_reason=by_reason,
                top_endpoints=[dict(endpoint=k, count=v) for k, v in top],
                note="requests the server turned away in the window, by reason: busy=503 (heavy slot, warming, upstream; health-report 503s on /api/health are not counted), rate_limited=429 (per-client cap plus the upstream on-demand budget, webhook and live-connection limits). Distinct from diagnostics.mem_guard.sheds (slot sheds since boot). Endpoint keys are redacted route templates (check-ins as /j/[check-in]; keys, GUIDs and raw addresses bucketed), no client ids; resets on restart.")
