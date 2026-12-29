"""Fast /api/v1/swaps/status (1.26.278).

The request path never reads SQLite and never calls minepoa.com. It returns the pinned
copy, or an UNKNOWN body when none exists yet, and asks one background thread to refresh.
A refresh that hangs does not block the response.

Freshness follows the probe that produced each row, not the pin's build time.
The pin is rebuilt every 20s. A pin older than PIN_STALE_S (300s) is a dead refresher:
the whole copy is UNKNOWN, so it cannot keep serving open.
stale_after_s is hosted.WRITE_STALE_S (1920s): the swap-offer probe's steady gap.
That probe runs every 600s, plus or minus 60s, and every 1200s plus or minus 60s after
three identical reads. The indexer-writes thread notices the stored next_at on its 60s tick,
so a slow-loop pass cannot age the read past WRITE_STALE_S.
1200 + 60 + 60 = 1320, so 1920 is at least 1.5x the longest gap (1.26.451; the 1800 s backoff sat right at 1920). The same constant ages swap_route, so a read cannot be Down on
one surface and unknown on another. A 300s cutoff would mark that healthy probe UNKNOWN
for most of each cycle. Join-pow and
notices refresh every 300s, so those rows go UNKNOWN after JOIN_STALE_S (420s).
A row older than its limit is UNKNOWN, not DOWN. DOWN is only a fresh halt or failure.

Join clearance (route, notices, maintenance) is a separate block from swap write clearance.
Neither fails open. Mining does not use this endpoint. Swap writes gate on write_ok.
"""
import threading, time
from ..hosted import WRITE_STALE_S as STALE_AFTER_S

def _r17():
    """WS37: whether the Round 17 fixes are on, via the swap host door (a host without the hook reads off, so render()
    stays byte-identical to origin/main 8fe804c1)."""
    try:
        from . import host as _H
        f = getattr(_H, "swap_r17_fixes_on", None)
        return bool(f()) if f else False
    except Exception:
        return False
# join-pow and /api/notices are scheduled every 300s. 420s covers one late loop.
JOIN_STALE_S = 420
# The pin thread rebuilds every _REFRESH_S. Past this, the copy is not being refreshed.
PIN_STALE_S = 300
WRITE_ROUTES = ("swap_offer",)
_REFRESH_S = 20

_lock = threading.Lock()
_pin = {"facts": None, "extra": None, "built_at": None}
_building = [False]

# PR 436 round 2 M5: single-flight + brief pin for the cold local-facts status body, so concurrent cold
# /api/swaps/status polls during a restart do not each run _facts + swap_health against SQLite. One builder fills the
# pin; the others serve the pinned copy (or wait briefly on the single-flight), never a second concurrent SQLite build.
_ws41_local = {"body": None, "ts": 0.0}
_ws41_local_lock = threading.Lock()
_ws41_local_flight = threading.Lock()
_WS41_LOCAL_WAIT = 1.0


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t))) if t else None


def _age(ts, now):
    if ts is None: return None
    return max(0, int(now - ts))


def _row(kind, ts, now, limit):
    """One OK / DOWN / UNKNOWN row. Missing or older than this probe's limit is UNKNOWN, never DOWN.
    Returns (row, too_old). too_old is not part of the public row."""
    age = _age(ts, now)
    # No timestamp yet is UNKNOWN, not a stale copy of a real read.
    too_old = age is not None and age > limit
    if ts is None or age is None or too_old or kind not in ("OK", "DOWN"):
        return dict(state="UNKNOWN", as_of=_iso(ts), age_s=age), too_old
    return dict(state=kind, as_of=_iso(ts), age_s=age), False


def _agg(rows):
    """Fail closed: DOWN if any part is DOWN, else UNKNOWN if any part is not OK, else OK.
    as_of and age_s follow the oldest part that has a time, so a stale input is visible."""
    states = [r["state"] for r in rows]
    if "DOWN" in states: st = "DOWN"
    elif any(s != "OK" for s in states): st = "UNKNOWN"
    else: st = "OK"
    aged = [r for r in rows if r.get("age_s") is not None]
    if len(aged) != len(rows):
        return st, None, None
    old = max(aged, key=lambda r: r["age_s"])
    return st, old.get("as_of"), old.get("age_s")


def _blank_join():
    u = dict(state="UNKNOWN", as_of=None, age_s=None)
    return dict(state="UNKNOWN", as_of=None, age_s=None, route=dict(u, name="joining"), notices=dict(u), maintenance=dict(u))


def _blank_writes():
    routes = {n: dict(state="UNKNOWN", as_of=None, age_s=None) for n in WRITE_ROUTES}
    return dict(state="UNKNOWN", as_of=None, age_s=None, routes=routes)


def _force_unknown(block):
    """A stale copy must not keep OK or DOWN."""
    out = dict(block, state="UNKNOWN")
    if "route" in block:
        out["route"] = dict(block["route"], state="UNKNOWN")
        out["notices"] = dict(block["notices"], state="UNKNOWN")
        out["maintenance"] = dict(block["maintenance"], state="UNKNOWN")
    if "routes" in block:
        out["routes"] = {k: dict(v, state="UNKNOWN") for k, v in block["routes"].items()}
    return out


def _iso_any(v):
    """Unix seconds or an ISO string to ISO UTC, else None."""
    if v is None: return None
    if isinstance(v, str):
        return v if "T" in v else _iso(v) if str(v).isdigit() else v
    return _iso(v)

def _chain_from_archive(now):
    """Last block and last close from the stored /api/status copy. No minepoa.com read."""
    now = int(now)
    try:
        from .. import analytics as A
        st = A.status() or {}
    except Exception:
        st = {}
    last_block = st.get("height")
    last_close = st.get("epochs_closed")
    as_of = st.get("as_of") or st.get("fetched_at") or st.get("ts")
    as_of_iso = _iso_any(as_of)
    try:
        as_of_i = int(as_of) if as_of is not None and not isinstance(as_of, str) else None
    except (TypeError, ValueError):
        as_of_i = None
    if as_of_i is None and isinstance(as_of, str):
        # ISO
        try:
            as_of_i = int(__import__("calendar").timegm(__import__("time").strptime(as_of[:19], "%Y-%m-%dT%H:%M:%S")))
        except Exception:
            as_of_i = None
    age = (now - as_of_i) if as_of_i else None
    stale = bool(age is None or age > 15 * 60)
    return dict(last_block=last_block, last_close=last_close, last_close_ts=None,
                as_of=as_of_iso, age_s=age, stale=stale)

def _last_incident_from(facts, now):
    """Newest current route halt, else None. Local facts only; no probe scan on the request path."""
    rows = list((facts or {}).get("halted_routes") or [])
    best = None
    for r in rows:
        if not isinstance(r, dict): continue
        since = r.get("since") or r.get("start")
        if not since: continue
        if best is None or str(since) > str(best.get("start") or ""):
            best = dict(start=since, end=None, what=r.get("label") or r.get("id") or "route halt",
                        id=r.get("id"), state=r.get("state"), as_of=r.get("as_of"), source="route_halts", ongoing=True)
    return best

def render(facts, extra, built_at, now):
    """Public body from stored facts. Pure: no database and no network."""
    now = now if now is not None else time.time()
    age = _age(built_at, now)
    # A dead pin is stale on its own. Probe rows are judged by their own timestamps.
    pin_stale = built_at is None or age is None or age > PIN_STALE_S
    if not facts:
        join, writes = _blank_join(), _blank_writes()
        write_ok = False
        probe_stale = True
        join_old = write_old = True
    else:
        jr, jr_old = _row(facts["join_route"]["kind"], facts["join_route"]["ts"], now, JOIN_STALE_S)
        jr["name"] = "joining"
        # Notices are a MANDATORY security signal and stay FAIL-CLOSED: a stale notices fetch goes
        # UNKNOWN (via _agg below), which blocks join clearance. We deliberately do NOT degrade a stale
        # notices fetch to last-known-clear: during a notices-endpoint outage minepoa could publish a
        # NEW critical pause/migration we cannot see, so "last we knew it was clear" is not safe for a
        # security notice (reviewed 2026-11-07). A known-critical row stays DOWN, a never-read row stays
        # UNKNOWN, and a transient false-"unknown" during an outage is the accepted, safe trade.
        nt, nt_old = _row(facts["notices"]["kind"], facts["notices"]["ts"], now, JOIN_STALE_S)
        mt, mt_old = _row(facts["maintenance"]["kind"], facts["maintenance"]["ts"], now, PIN_STALE_S)
        jst, jas, jag = _agg([jr, nt, mt])
        join = dict(state=jst, as_of=jas, age_s=jag, route=jr, notices=nt, maintenance=mt)
        routes = {}
        sw_old = False
        for name in WRITE_ROUTES:
            src = (facts.get("writes") or {}).get(name) or {"kind": "UNKNOWN", "ts": None}
            routes[name], old = _row(src["kind"], src["ts"], now, STALE_AFTER_S)
            sw_old = sw_old or old
            if src.get("probe"): routes[name]["probe"] = src["probe"]
        wst, was, wag = _agg(list(routes.values()))
        writes = dict(state=wst, as_of=was, age_s=wag, routes=routes)
        probe_stale = jr_old or nt_old or mt_old or sw_old
        join_old, write_old = bool(jr_old or nt_old or mt_old), bool(sw_old)
        write_ok = wst == "OK" and not pin_stale and not sw_old
    if pin_stale:
        join, writes = _force_unknown(join), _force_unknown(writes)
        write_ok = False
    if _r17():
        # WS37 item 6 (flag off: unchanged, stale = pin_stale or probe_stale): the top-level stale reflects SWAP data
        # (the write routes and the status pin), not joining data. Live swaps with a stale join, notices or maintenance
        # read still report stale: false; join_stale below stays accurate and the joining security gates stay
        # fail-closed. A dead pin, a stale swap write, or no facts still reports stale: true.
        stale = bool(pin_stale or write_old or (not facts))
    else:
        stale = pin_stale or probe_stale
    # 1.26.451: which side is stale, so a consumer can tell an old swap write read from an old join read. Additive;
    # stale above keeps its meaning (either side, or a dead pin or no facts). A row never read is UNKNOWN, not stale.
    write_stale, join_stale = bool(pin_stale or write_old), bool(pin_stale or join_old)
    flag = (facts or {}).get("flag_status")
    # 1.26.314 (POASwap): swaps are available when the order placement read is open and fresh (write_ok already needs a
    # fresh pin and a fresh write row) and POASwap has not paused them. A stale join route or notices read is a join fact,
    # it no longer makes swaps read unavailable or unknown.
    available = bool(write_ok) and flag != "paused"
    if writes["state"] == "DOWN":
        message = "Order placement is failing on the network."
    elif not write_ok:
        # No usable write read (UNKNOWN or a stale copy), not a confirmed halt: say the read is stale,
        # never "paused". A real pause is the flag branch below. Message only; gating is unchanged.
        message = "Swap status unavailable (stale read)."
    elif flag == "paused":
        # A CONFIRMED pause from POASwap's flag, with a fresh OK write read: this is paused, not unknown.
        message = "Swaps are paused. Check back soon."
    else:
        message = None
    body = dict(extra or {})
    body.update(as_of=_iso(built_at), age_s=age, stale=bool(stale), write_stale=write_stale, join_stale=join_stale, stale_after_s=STALE_AFTER_S,
                available=available, write_ok=bool(write_ok), join=join, swap_writes=writes,
                gate={"mining": "do not use this endpoint", "join": "join.state", "swap_write": "write_ok"})
    if available:
        body["state"] = "available"
    elif writes["state"] == "DOWN" and not stale:
        body["state"] = "upgrading"
    else:
        body["state"] = "unknown"
    _apply_v2_gate(body, facts, write_ok, flag, writes)   # WS29 item 1 (off by default): additive v2_write_ok / v2_take_ok / v2_basis / v2_gate and the v1_off state polish
    _apply_sdk_notice(body, facts)   # WS31 item 3a (off by default): additive sdk_latest / sdk_min_supported / cli_latest / cli_min_supported
    body["message"] = message if message is not None else body.get("message")
    # Keys the book and the upstream read own. Absent until that build runs, never omitted.
    if "open_offers" not in body: body["open_offers"] = None
    if "last_good_read" not in body: body["last_good_read"] = None
    body["swaps_writable"] = True if write_ok else (False if writes["state"] == "DOWN" and not stale else None)
    # 1.26.314: halted join, join PoW and tx lookup routes live here (POAScan's probes, with since and as_of), not in
    # maintenance_active, so nothing is lost and a halted join route does not stop trading.
    body["halted_routes"] = list((facts or {}).get("halted_routes") or [])
    # 1.26.320: bot trading snapshot. Additive aliases and chain/incident fields from the local archive.
    body["swap_writes_up"] = bool(write_ok)
    ch = (extra or {}).get("chain")
    if isinstance(ch, dict) and ("last_block" in ch or "last_close" in ch or "as_of" in ch):
        body["chain"] = dict(ch)
    else:
        body["chain"] = dict(last_block=None, last_close=None, last_close_ts=None, as_of=None, age_s=None, stale=True)
    if "last_incident" in (extra or {}) and extra.get("last_incident") is not None:
        body["last_incident"] = extra.get("last_incident")
    else:
        body["last_incident"] = _last_incident_from(facts, now)
    _legacy(body)
    _apply_status_consistency(body, flag)   # WS34 item 8 (off by default): never state "available" while available is false
    return body


def _round10():
    try:
        from .. import swapv2 as _V2
        return _V2.round10_on()
    except Exception:
        return False


def _round11():
    try:
        from .. import swapv2 as _V2
        return _V2.round11_on()
    except Exception:
        return False


def _round12():
    try:
        from .. import swapv2 as _V2
        return _V2.round12_on()
    except Exception:
        return False


def _hardening():
    try:
        from .. import swapv2 as _V2
        return _V2.hardening_on()
    except Exception:
        return False


def _r15():
    try:
        from .. import swapv2 as _V2
        return _V2.r15_mm_on()
    except Exception:
        return False


def _r16():
    try:
        from .. import swapv2 as _V2
        return _V2.r16_fixes_on()
    except Exception:
        return False


def _ws41():
    """WS41: whether restart-swaps serving is on, via the shared helper (a host without it reads off, so serve() stays
    byte-identical to origin/main: a cold status returns the unknown body)."""
    try:
        from .. import swapv2 as _V2
        return _V2.ws41_restart_swaps_on()
    except Exception:
        return False


def _ws41_local_body(now):
    """WS41 item 3 (flag on only): a cold /api/swaps/status body built from LOCAL facts and the local swap health
    (open_offers, last_good_read) WITHOUT the market computation, so a status poll right after a restart reports
    availability from local facts instead of the unknown body. render() derives available/state/write_ok from the stored
    write-route probe, so it NEVER reports available true from a copy that is not known good. Returns the body, or None to
    keep the unknown body when local facts cannot be read. Status does not depend on the market block finishing."""
    try:
        facts = _facts(now)
    except Exception:
        return None
    if not facts:
        return None
    # PR 436 (round 4 nit): only report availability from local facts when there is a REAL local swap-write read. On a
    # truly cold/empty store (no write probe yet) _facts() still returns a dict (every row UNKNOWN), and render() with
    # built_at=now would treat the pin as fresh and emit stale false / maintenance_active false / swaps_writable set,
    # i.e. NOT fail-closed. Fall back to the canonical unknown body in that case (the flag-off cold behavior), so a cold
    # status is byte-identical with the flag on or off. A persisted write read (the post-restart case this path exists
    # for) has kind OK/DOWN and still gets the local-facts body.
    wk = (((facts.get("writes") or {}).get("swap_offer") or {}).get("kind"))
    if wk not in ("OK", "DOWN"):
        return None
    extra = {}
    try:
        from . import market as MK
        h = MK.swap_health()
        extra.update(open_offers=h.get("open_offers"), last_good_read=_iso(h.get("last_good_read")),
                     last_good_read_age_s=h.get("last_good_read_age_s"))
    except Exception:
        pass
    try:
        return render(facts, extra, now, now)
    except Exception:
        return None


def _ws41_local_body_pinned(now):
    """PR 436 round 2 M5 (flag on only): the cold /api/swaps/status local-facts body, single-flighted and briefly pinned
    (within _REFRESH_S), so concurrent cold status polls do not each run _facts + swap_health against SQLite. A hit on the
    pin returns it; a cold miss lets ONE caller build and pin while the others wait briefly on the single-flight and serve
    whatever is pinned. Returns the body or None (then serve() keeps the unknown body). Never raises."""
    with _ws41_local_lock:
        b, ts = _ws41_local["body"], _ws41_local["ts"]
    if b is not None and (now - ts) < _REFRESH_S:
        return b
    got = _ws41_local_flight.acquire(blocking=False)
    if not got:
        if _ws41_local_flight.acquire(timeout=_WS41_LOCAL_WAIT):
            _ws41_local_flight.release()
        with _ws41_local_lock:
            return _ws41_local["body"]
    try:
        body = _ws41_local_body(now)
        if body is not None:
            with _ws41_local_lock:
                _ws41_local["body"], _ws41_local["ts"] = body, now
        return body
    finally:
        _ws41_local_flight.release()


def ws41_warm_local(now=None):
    """PR 436 round 2 M5 (flag on only): warm the local-facts status pin OFF the request path (called from the server
    boot warm), so the first cold /api/swaps/status polls after a restart hit the pin instead of stacking on SQLite.
    Returns the warmed body or None. Never raises."""
    now = time.time() if now is None else now
    try:
        return _ws41_local_body_pinned(now)
    except Exception:
        return None


def _r38():
    """WS40: the live WS38 flag POASCAN_WS38_R18_FIXES gates advertising SDK 0.10.6 as sdk_latest. hoststatus has no WS38
    helper of its own, so read swapv2.ws38_r18_fixes_on() here."""
    try:
        from .. import swapv2 as _V2
        return _V2.ws38_r18_fixes_on()
    except Exception:
        return False


def _apply_status_consistency(body, flag):
    """WS34 item 8 (hardening flag, off by default): the status body never emits state "available" when available is
    false (the live contradiction on 405cd558: available false, state "available", status "paused", from the Round 10
    v1_off state polish). In that case state is "paused" when the flag is paused or body status is "paused", else
    "upgrading". available, v2_write_ok, v2_take_ok and status are untouched; v2 availability stays on v2_write_ok /
    v2_take_ok. Off, the body is byte-identical to 405cd558 (the Round 10 polish stands)."""
    if not _hardening():
        return
    if body.get("state") == "available" and not body.get("available"):
        paused = (flag == "paused") or (body.get("status") == "paused")
        body["state"] = "paused" if paused else "upgrading"


def _apply_sdk_notice(body, facts):
    """WS31 (POASCAN_SWAP_V2_ROUND11_FIXES) item 3a / WS33 (POASCAN_SWAP_V2_ROUND12_FIXES) item 4a: add the four additive
    top-level SDK/CLI version-notice fields (sdk_latest, sdk_min_supported, cli_latest, cli_min_supported) to the status
    body. Off (round11 off) this adds nothing, so the body is byte-identical to 8864e027. With round11 on and round12 off
    cli_* MIRROR the SDK values (unchanged). With round12 on sdk_latest advertises 0.10.1 and cli_* pass through from
    POASwap (null when absent), never mirrored. The constants live in swapv2 (the one place); no new POASwap read."""
    if not _round11():
        return
    from .. import swapv2 as _V2
    body.update(_V2.sdk_version_fields((facts or {}).get("flag_gate") or {}, round12=_round12(), hardening=_hardening(), r15=_r15(), r16=_r16(), r38=_r38()))


def _apply_v2_gate(body, facts, write_ok, flag, writes):
    """WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 1: add the additive top-level v2_write_ok and v2_take_ok booleans (the
    v2 launch gate, separate from v1 write_ok), v2_basis, and v2_gate {"list": "v2_write_ok", "take": "v2_take_ok"} to
    the status body, and polish state. Off by default this adds nothing and does not touch state, so the body is
    byte-identical to 5950071d. status, available, message, reason, stale and write_stale are never changed here.

    The booleans come from swapv2.v2_status_gate over the POASwap flag POAScan already holds (the existing 60 s poll, no
    new POASwap read) ANDed with POAScan's own write_ok. When v2_write_ok is true and state is "unknown" only because
    the flag is POASwap's v1_off launch pause (a fresh, healthy OK write route, not a real DOWN), emit state
    "available"; a real DOWN write route keeps today's value."""
    if not _round10():
        return
    from .. import swapv2 as _V2
    gate = _V2.v2_status_gate((facts or {}).get("flag_gate") or {}, write_ok)
    body["v2_write_ok"] = gate["v2_write_ok"]
    body["v2_take_ok"] = gate["v2_take_ok"]
    body["v2_basis"] = gate["v2_basis"]
    body["v2_gate"] = {"list": "v2_write_ok", "take": "v2_take_ok"}
    g = (facts or {}).get("flag_gate") or {}
    if (gate["v2_write_ok"] and body.get("state") == "unknown" and flag == "paused"
            and g.get("code") == "v1_off" and writes.get("state") != "DOWN"):
        body["state"] = "available"   # a confirmed v1_off launch pause with healthy writes is available for v2, not unknown


def _legacy(body):
    """Fields POASwap already reads. Same names. A stale or unknown copy is never OK or open.
    active true means stop. join_state open only when join.state is OK and the copy is fresh.
    swap_route.state and writes.swap_offer.state are open only when that write route is OK and fresh."""
    offer = body["swap_writes"]["routes"]["swap_offer"]
    sw = offer["state"]
    if sw == "UNKNOWN":
        leg, writable = "unknown", None
    elif sw == "DOWN":
        leg, writable = ("paused" if offer.get("probe") == "paused" else "down"), False
    else:
        leg, writable = "open", True
    checked = offer.get("as_of")
    # stale means the read is too old to trust. A fresh halt or failure stays stale false.
    sw_stale = not body["write_ok"] and sw == "OK"   # an OK row that write_ok refused (old pin or old write read)
    if sw_stale: leg, writable = "unknown", None
    leg_stale = bool(sw_stale or sw == "UNKNOWN")
    def honest(obj):
        return isinstance(obj, dict) and obj.get("state") == leg and not (leg == "open" and sw_stale)
    prev_w = body.get("writes") if isinstance(body.get("writes"), dict) else {}
    prev_offer = prev_w.get("swap_offer") if isinstance(prev_w.get("swap_offer"), dict) else None
    if honest(prev_offer):
        body["writes"] = prev_w
    else:
        body["writes"] = {"swap_offer": {"state": leg, "http": None, "checked_at": checked, "since": None, "stale": leg_stale}}
    body["swaps_writable"] = writable
    prev_r = body.get("swap_route") if isinstance(body.get("swap_route"), dict) else None
    if not honest(prev_r):
        body["swap_route"] = dict(state=leg, display=leg, writable=writable, probe_state=leg, http=None,
                                  checked_at=checked, since=None, stale=leg_stale,
                                  feed={"open": "OK", "down": "Down"}.get(leg), label=leg.capitalize() if leg != "unknown" else "Unknown",
                                  basis="write_check")
    js = body["join"]["state"]
    if body["stale"] or js == "UNKNOWN":
        body["join_state"] = "unknown"
    elif body["join"]["route"]["state"] == "DOWN":
        body["join_state"] = "halted"
    elif js == "DOWN":
        body["join_state"] = "paused"
    else:
        body["join_state"] = "open"
    # active true means stop. 1.26.314 (POASwap): with swap writes open and fresh it is false; halted routes are listed in
    # halted_routes. Otherwise fail closed as before: a stale copy or a maintenance row that is not OK reads active.
    if body["write_ok"]:
        body["maintenance_active"] = False
    else:
        maint_unknown = body["stale"] or body["join"]["maintenance"]["state"] != "OK"
        body["maintenance_active"] = bool(maint_unknown or body["join"]["maintenance"]["state"] == "DOWN")
    if "status" not in body: body["status"] = "unknown"
    return body


def _unknown(now):
    return render(None, {"status": "unknown", "message": "Swap status unavailable (stale read)."}, None, now)


def _kind_join(state):
    """Routwatch joining: open is OK, a 503 halt is DOWN, anything else (timeout, unread) is UNKNOWN."""
    if state == "open": return "OK"
    if state == "halted": return "DOWN"
    return "UNKNOWN"


def _kind_write(state):
    """Write probe: open is OK, paused (503 halt) or down (failure answer) is DOWN, else UNKNOWN."""
    if state == "open": return "OK"
    if state in ("paused", "down"): return "DOWN"
    return "UNKNOWN"


def _facts(now):
    """Local blobs only. No minepoa.com call."""
    from .. import db, hosted as HO
    now = int(now)
    rw = (db.get_blob("routewatch")[0] or {}).get("routes") or {}
    j = rw.get("joining") or {}
    join_route = {"kind": _kind_join(j.get("state")), "ts": j.get("as_of")}
    fl = db.q1("SELECT last_ok FROM fetch_log WHERE endpoint=?", ("/api/notices",)) or {}
    nt = fl.get("last_ok")
    notices_kind = "UNKNOWN"
    try:
        blob = db.get_blob("notices")[0]
        if isinstance(blob, dict) and nt:
            active = [x for x in (blob.get("active") or []) if isinstance(x, dict)
                      and not (isinstance(x.get("expires_ts"), (int, float)) and x["expires_ts"] < now)]
            crit = any(str(x.get("severity") or "").lower() == "critical" for x in active)
            notices_kind = "DOWN" if crit else "OK"
    except Exception:
        notices_kind = "UNKNOWN"
    notices = {"kind": notices_kind, "ts": nt}
    try:
        from .. import maint as M
        done = M.complete()
        active = bool(M.MAINTENANCE) and not done
        # The completion record is permanent. as_of is this local read, not the notice time,
        # so a weeks-old completion does not look too old.
        maintenance = {"kind": "DOWN" if active else "OK", "ts": now}
    except Exception:
        maintenance = {"kind": "UNKNOWN", "ts": None}
    w = db.get_blob(HO.WRITE_BLOB)[0] or {}
    wst = w.get("state") if w.get("state") in ("open", "paused", "down", "unknown") else None
    writes = {"swap_offer": {"kind": _kind_write(wst), "ts": w.get("checked_at"), "probe": wst}}
    flag_status, flag_basis, flag_gate = None, None, None
    try:
        from . import market as MK
        flg = MK._flag()
        if flg:
            flag_status, flag_basis = flg.get("status"), flg.get("basis")
            # WS29 item 1: the inputs the pure v2 status gate reads (swapflag.current carries code / v2_write_ok /
            # v2_take_ok / take_paused only when the Round 10 flag is on). Stored for render; internal only.
            _gate_keys = ("basis", "status", "code", "swaps_live", "v2_write_ok", "v2_take_ok", "take_paused")
            if _round11():
                # WS31 nice-to-have A: carry POASwap's own sdk_latest / sdk_min_supported through too, so the passthrough
                # in swapv2.sdk_version_fields() can use them when POASwap publishes valid semver. Gated under round11 so
                # with the flag off flag_gate is byte-identical (the two keys are absent) and _apply_v2_gate is unaffected.
                _gate_keys = _gate_keys + ("sdk_latest", "sdk_min_supported")
            if _round12():
                # WS33 item 4a: carry POASwap's cli_latest / cli_min_supported (swapflag.current copies them only under
                # the Round 12 flag), so sdk_version_fields passes them through. Gated under round12 so with the flag off
                # flag_gate is byte-identical (the two keys are absent).
                _gate_keys = _gate_keys + ("cli_latest", "cli_min_supported")
            flag_gate = {k: flg.get(k) for k in _gate_keys}
    except Exception:
        pass
    halted_routes = []
    try:
        from .. import routewatch as RW
        for r in RW.halted(now) or []:
            halted_routes.append(dict(id=r.get("id"), label=r.get("label"), state=r.get("state"), since=r.get("since"), as_of=r.get("as_of")))
    except Exception:
        halted_routes = []
    return dict(join_route=join_route, notices=notices, maintenance=maintenance, writes=writes,
                flag_status=flag_status, flag_basis=flag_basis, flag_gate=flag_gate, halted_routes=halted_routes)


def _extra():
    """Existing status fields (market, flag, offers). Local only. Failures leave them out."""
    try:
        from . import market as M
        d = M.swap_status_api()
        if not isinstance(d, dict): return {}
        return d
    except Exception:
        return {}


def build(now=None):
    """Refresh the pin. Called off the request path. Returns the public body."""
    now = time.time() if now is None else now
    facts, extra = _facts(now), _extra()
    extra = dict(extra or {})
    if "chain" not in extra:
        try: extra["chain"] = _chain_from_archive(now)
        except Exception: pass
    if "last_incident" not in extra:
        extra["last_incident"] = _last_incident_from(facts, now)
    body = render(facts, extra, now, now)
    with _lock:
        _pin.update(facts=facts, extra=extra, built_at=now)
    return body


def _refresh():
    try: build()
    except Exception: pass
    finally:
        with _lock: _building[0] = False


def refresh_bg(now=None):
    """One background rebuild when the pin is missing or older than _REFRESH_S."""
    now = time.time() if now is None else now
    with _lock:
        built = _pin["built_at"]
        if _building[0]: return
        if built and now - built < _REFRESH_S: return
        _building[0] = True
    threading.Thread(target=_refresh, daemon=True, name="swapstatus").start()


def serve(now=None):
    """The request body. Does not wait for a rebuild and does not touch the database."""
    now = time.time() if now is None else now
    with _lock:
        facts, extra, built = _pin["facts"], _pin["extra"], _pin["built_at"]
    refresh_bg(now)
    if not facts or built is None:
        if _ws41():   # WS41 item 3 (flag off: the unknown body below, byte-identical): a cold status reports availability from local facts without waiting on the market block
            body = _ws41_local_body_pinned(now)   # PR 436 round 2 M5: single-flighted + pinned so concurrent cold polls do not stack on SQLite
            if body is not None:
                return body
        return _unknown(now)
    return render(facts, extra, built, now)


def reset():
    """Tests: drop the pin."""
    with _lock:
        _pin.update(facts=None, extra=None, built_at=None)
        _building[0] = False   # PR 436 (carried nit): _building is guarded by _lock, so reset it under _lock
    with _ws41_local_lock:   # PR 436 round 2 M5: drop the cold local-facts status pin too, so a test's next cold serve rebuilds
        _ws41_local["body"], _ws41_local["ts"] = None, 0.0
