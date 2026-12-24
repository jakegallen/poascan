"""WS30 (SDK Swap v2 Round 11, spec jakegallen/poascan#323): the public Swap v2 status gate and the /start/agent.json discovery.

Pure and read-only: no keys, nothing signed, nothing broadcast, no socket opened by the pure helpers. The one client helper does at
most one status GET and, only when the status carries no v2 booleans, one health GET.

Why a gate: until POASwap ships v2_write_ok / v2_take_ok the live status reads status "paused", code "v1_off", available false while
Swap v2 is live. agent.json says: do not stop on v1_off alone; until the v2 booleans ship, use the health fallback (swaps.live or
available). So v1 being off is NOT a reason to refuse a v2 trade."""

# Only these hosts may appear in a path read from agent.json. A URL to any other host is dropped, never followed.
_POASWAP_ORIGIN = "https://poaswap.io"
_MINEPOA_LINK_HOSTS = ("https://minepoa.com", "https://minepoa.org")
# Built-in defaults, used when agent.json is absent or not version 1. The live contract at f2deeb3 (Dec 24).
_START_AGENT_DEFAULTS = {
    "version": 1,
    "base_url": _POASWAP_ORIGIN,
    "endpoints": {
        "book": "/api/v1/book", "quote": "/api/v1/quote", "hosted_take": "/api/v1/v2/take", "self_custody_take": "/api/v1/v2/self-custody",
        "fee": "/api/wallet/v2/fee", "fee_check": "/api/wallet/v2/fee-check", "link_auto": "https://minepoa.com/api/link-auto",
    },
    "lot_min_poa": 1,
    "fee": {"rate_bps": 100, "currency": "SOL", "separate_tx": True, "memo_prefix": "poaswap-fee:v2:"},
    "status_gate": {"endpoint": "/api/v1/swaps/status", "fields": ["v2_write_ok", "v2_take_ok"], "fallback_endpoint": "/api/health", "fallback_fields": ["swaps.live", "available"]},
}


def _as_bool(v):
    """A real JSON boolean, nothing else. The string "true" is NOT a boolean and returns None."""
    return v if isinstance(v, bool) else None


def _dot_get(obj, path):
    cur = obj
    for k in str(path).split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def v2_status_gate(status, health=None):
    """The pure Swap v2 status gate. Decides whether listing and taking v2 offers are allowed from a status body and, when the status
    carries no real v2 booleans, a health body. Never opens a socket. Returns {list_ok, take_ok, basis, reasons, v2_basis, v2_gate}:
    basis "fields" (real boolean v2_write_ok and v2_take_ok decide), "health_fallback" (swaps.live or available true means live),
    or "closed" (a real take pause with no list signal, v2_paused, maintenance, or an unreadable status with no usable health).
    Never stops on code "v1_off", status "paused" with that code, available false, state "unknown" or top-level stale alone when the
    v2 booleans or the health fallback say live. v2_basis / v2_gate (WS29) are passed through unchanged."""
    st = status if isinstance(status, dict) else None
    hl = health if isinstance(health, dict) else None
    reasons = []
    v2_basis = st.get("v2_basis") if st and isinstance(st.get("v2_basis"), (str, dict)) else None
    v2_gate = st.get("v2_gate") if st and isinstance(st.get("v2_gate"), dict) else None

    v2_paused = bool(st and (_as_bool(st.get("v2_paused")) is True or st.get("code") == "v2_paused" or st.get("status") == "v2_paused"))
    maintenance = bool(st and (_as_bool(st.get("maintenance")) is True or st.get("code") == "maintenance" or st.get("status") == "maintenance"))
    tp = st.get("take_paused") if st else None
    take_paused = bool(isinstance(tp, dict) and _as_bool(tp.get("paused")) is True)

    def done(list_ok, take_ok, basis):
        return {"list_ok": bool(list_ok), "take_ok": bool(take_ok and list_ok), "basis": basis, "reasons": reasons, "v2_basis": v2_basis, "v2_gate": v2_gate}

    if v2_paused:
        reasons.append("v2_paused: swaps v2 are paused by the operator")
        return done(False, False, "closed")
    if maintenance:
        reasons.append("maintenance: the node is in maintenance")
        return done(False, False, "closed")

    write_ok = _as_bool(st.get("v2_write_ok")) if st else None
    take_ok = _as_bool(st.get("v2_take_ok")) if st else None
    if write_ok is not None and take_ok is not None:
        if take_paused and take_ok:
            reasons.append("take_paused: the node is refusing swap-take")
        if not write_ok:
            reasons.append("v2_write_ok is false: listing refused")
        if not take_ok:
            reasons.append("v2_take_ok is false: taking refused")
        return done(write_ok, take_ok and not take_paused, "fields")

    live = bool(hl and (_as_bool(_dot_get(hl, "swaps.live")) is True or _as_bool(hl.get("available")) is True))
    if live:
        if take_paused:
            reasons.append("take_paused: the node is refusing swap-take")
        reasons.append("health_fallback: v2 booleans absent, swaps.live or available says live (v1_off is not a stop)")
        return done(True, not take_paused, "health_fallback")
    if not hl:
        reasons.append("closed: no v2 booleans in status and no usable health to fall back on")
    else:
        reasons.append("closed: v2 booleans absent and health reports neither swaps.live nor available true")
    return done(False, False, "closed")


def read_v2_status_gate(client, signal=None):
    """Optional client helper around v2_status_gate. Does at most one status GET (client.swaps_status) and, only when the status has
    no real v2 booleans and is not a hard stop, one health GET (client.health). Never raises: an unreadable status or health becomes a
    closed gate with a reason. Returns the same shape as v2_status_gate plus {status, health_read}."""
    swap = client if hasattr(client, "swaps_status") else getattr(client, "swap", None) if hasattr(getattr(client, "swap", None), "swaps_status") else None
    if swap is None:
        return {**v2_status_gate(None), "status": None, "health_read": False}
    status = None
    try:
        s = swap.swaps_status()
        status = s if isinstance(s, dict) else None
    except Exception:
        status = None
    has_fields = bool(status and _as_bool(status.get("v2_write_ok")) is not None and _as_bool(status.get("v2_take_ok")) is not None)
    hard_stop = bool(status and (_as_bool(status.get("v2_paused")) is True or status.get("code") in ("v2_paused", "maintenance")
                                 or status.get("status") in ("v2_paused", "maintenance") or _as_bool(status.get("maintenance")) is True))
    health, health_read = None, False
    if not has_fields and not hard_stop and hasattr(swap, "health"):
        health_read = True
        try:
            h = swap.health()
            health = h if isinstance(h, dict) else None
        except Exception:
            health = None
    return {**v2_status_gate(status, health), "status": status, "health_read": health_read}


def _safe_path(v):
    """Keep only a path this SDK may follow: a relative path, a path on poaswap.io, or a link-auto path on a minepoa host. Any URL to
    another host is dropped to None, never followed. Every path in agent.json is treated as data, not trusted. Accepts the live object
    form {"method", "path"} (and link_auto's alt) as well as a bare string; always returns the safe path string."""
    if isinstance(v, dict):
        return _safe_path(v.get("path"))
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    if s.startswith("/"):
        # Reject a protocol-relative ("//host") or backslash-escaped ("/\\host") path that is really a foreign host, not a local path.
        if len(s) >= 2 and s[1] in ("/", "\\"):
            return None
        return s
    if s == _POASWAP_ORIGIN or s.startswith(_POASWAP_ORIGIN + "/"):
        return s
    for h in _MINEPOA_LINK_HOSTS:
        if s == h or s.startswith(h + "/"):
            return s
    return None


def _endpoint_method(v):
    """The HTTP method an endpoint advertises in the object form {"method", "path"}, upper-cased; None for the bare-string form."""
    return v["method"].upper() if isinstance(v, dict) and isinstance(v.get("method"), str) else None


def parse_start_agent(json_body):
    """Parse a /start/agent.json body. PURE: no network. Validates version == 1; a different version returns {"supported": False} and
    the caller keeps the built-in defaults. Returns {supported, version, base_url, endpoints, lot_min_poa, fee, status_gate} with every
    path kept only if it is relative, on poaswap.io, or a minepoa link-auto host (a foreign-host URL is dropped). Unknown fields are ignored."""
    j = json_body if isinstance(json_body, dict) else None
    d = _START_AGENT_DEFAULTS
    if not j or j.get("version") != 1:
        return {"supported": False, "version": j.get("version") if j else None, "base_url": d["base_url"], "endpoints": dict(d["endpoints"]),
                "lot_min_poa": d["lot_min_poa"], "fee": dict(d["fee"]), "status_gate": dict(d["status_gate"]), "supported_reason": "version is not 1"}
    base = _safe_path(j.get("base_url")) or (_POASWAP_ORIGIN if isinstance(j.get("base_url"), str) and j["base_url"].strip() == _POASWAP_ORIGIN else None) or _POASWAP_ORIGIN
    ep = j.get("endpoints") if isinstance(j.get("endpoints"), dict) else {}
    endpoints = {
        "book": _safe_path(ep.get("book")) or d["endpoints"]["book"],
        "quote": _safe_path(ep.get("quote")) or d["endpoints"]["quote"],
        "hosted_take": _safe_path(ep.get("hosted_take")) or d["endpoints"]["hosted_take"],
        "self_custody_take": _safe_path(ep.get("self_custody_take")) or d["endpoints"]["self_custody_take"],
        "fee": _safe_path(ep.get("fee")) or d["endpoints"]["fee"],
        "fee_check": _safe_path(ep.get("fee_check")) or d["endpoints"]["fee_check"],
        "link_auto": _safe_path(ep.get("link_auto")) or d["endpoints"]["link_auto"],
        # link_auto's object form also advertises an alt host; keep it only if it is a safe minepoa link-auto host.
        "link_auto_alt": (_safe_path(ep["link_auto"].get("alt")) if isinstance(ep.get("link_auto"), dict) else None) or None,
    }
    # The advertised HTTP method per endpoint, kept from the object form {"method", "path"} (None when the doc used a bare string).
    endpoint_methods = {
        "book": _endpoint_method(ep.get("book")), "quote": _endpoint_method(ep.get("quote")), "hosted_take": _endpoint_method(ep.get("hosted_take")),
        "self_custody_take": _endpoint_method(ep.get("self_custody_take")), "fee": _endpoint_method(ep.get("fee")),
        "fee_check": _endpoint_method(ep.get("fee_check")), "link_auto": _endpoint_method(ep.get("link_auto")),
    }
    f = j.get("fee") if isinstance(j.get("fee"), dict) else {}
    fee = {
        "rate_bps": f["rate_bps"] if isinstance(f.get("rate_bps"), (int, float)) and not isinstance(f.get("rate_bps"), bool) else d["fee"]["rate_bps"],
        "currency": f["currency"] if isinstance(f.get("currency"), str) else d["fee"]["currency"],
        "separate_tx": f["separate_tx"] if isinstance(f.get("separate_tx"), bool) else d["fee"]["separate_tx"],
        "memo_prefix": f["memo_prefix"] if isinstance(f.get("memo_prefix"), str) else d["fee"]["memo_prefix"],
    }
    sg = j.get("status_gate") if isinstance(j.get("status_gate"), dict) else {}
    status_gate = {
        "endpoint": _safe_path(sg.get("endpoint")) or d["status_gate"]["endpoint"],
        "fields": [x for x in sg.get("fields", []) if isinstance(x, str)] or list(d["status_gate"]["fields"]),
        "fallback_endpoint": _safe_path(sg.get("fallback_endpoint")) or d["status_gate"]["fallback_endpoint"],
        "fallback_fields": [x for x in sg.get("fallback_fields", []) if isinstance(x, str)] or list(d["status_gate"]["fallback_fields"]),
    }
    lm = j.get("lot_min_poa")
    lot_min_poa = lm if isinstance(lm, (int, float)) and not isinstance(lm, bool) and lm > 0 else d["lot_min_poa"]
    return {"supported": True, "version": 1, "base_url": base, "endpoints": endpoints, "endpoint_methods": endpoint_methods, "lot_min_poa": lot_min_poa, "fee": fee, "status_gate": status_gate}


def read_start_agent(fetch_like=None, signal=None):
    """Fetch and parse https://poaswap.io/start/agent.json with a caller-supplied fetch callable (url -> body dict, or an object with
    a .json() method). A 404 or non-JSON body returns {"supported": False} with the built-in defaults, never a raise. The fetch is only
    ever called for the agent.json URL on poaswap.io."""
    d = _START_AGENT_DEFAULTS
    defaults = {"supported": False, "base_url": d["base_url"], "endpoints": dict(d["endpoints"]), "lot_min_poa": d["lot_min_poa"],
                "fee": dict(d["fee"]), "status_gate": dict(d["status_gate"])}
    if not callable(fetch_like):
        return {**defaults, "supported_reason": "no fetch available"}
    try:
        res = fetch_like(f"{_POASWAP_ORIGIN}/start/agent.json")
        if hasattr(res, "json") and callable(res.json):
            status_code = getattr(res, "status", getattr(res, "status_code", None))
            if isinstance(status_code, int) and status_code >= 400:
                return {**defaults, "supported_reason": f"status {status_code}"}
            body = res.json()
        else:
            body = res
        return parse_start_agent(body)
    except Exception:
        return {**defaults, "supported_reason": "fetch or JSON failed"}


def lot_min_poa_of(agent):
    """The lot minimum in whole POA. Uses lot_min_poa from a parsed agent.json when present and positive, else the SDK default of 1
    (never the retired 100). PURE. Pass the result of parse_start_agent / read_start_agent, or None for the default."""
    v = agent.get("lot_min_poa") if isinstance(agent, dict) else None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else _START_AGENT_DEFAULTS["lot_min_poa"]
