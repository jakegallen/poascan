"""0.7.4 swap event feed: offer, intent (node held), payment_landed, fill, release, cancel, expire events derived from the swap rows
POAScan already indexes. No minepoa reads on this path. A speed hint for agents: the SDK still verifies signatures and terms against
minepoa before it signs or pays.

GET /api/v1/swaps/events?since=<id>&offer=<id,...>&agent=<poa1>&limit=  JSON {events, next, as_of}
GET /api/v1/swaps/events/stream (Last-Event-ID)                         emit-and-close SSE catch-up, same events."""
import json, os, re, threading, time
from . import host as H

TYPES = ("offer", "intent", "payment_landed", "fill", "release", "cancel", "expire")
WINDOW_S = 24 * 3600          # events from the last 24 h only
LIMIT_MAX = 500
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_POA = re.compile(r"^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$")

# perf-memory-hotpath (fix 4). Off by default the feed query is SELECT * ... LIMIT 5000 with NO ORDER BY: the
# unindexable MAX(COALESCE(...)) scans the whole swaps table, and an arbitrary 5000-row cut can silently drop rows
# newer than the page, so the cursor skips them for good (a correctness bug under load). With
# POASCAN_SWAP_EVENTS_FAST=1 the query selects only the columns _row_events reads, ORDERs by the change watermark
# ASC (deterministic) before LIMIT so truncation is contiguous and the cursor never skips, and the result is held
# in a 1.5 s single-flight micro-cache keyed by (since, offers, agent). Off by default the original query runs,
# byte-identical to origin/main.
_EVENTS_FAST = os.environ.get("POASCAN_SWAP_EVENTS_FAST", "") not in ("", "0", "false", "False")
# the greatest of an offer's change timestamps; backed by idx_swaps_change_ts (an expression index added in store.init).
_CHANGE_TS = ("MAX(COALESCE(created_ts,0), COALESCE(node_state_ts,0), COALESCE(payment_landed_at,0), "
              "COALESCE(fill_ts,0), COALESCE(cancel_ts,0), COALESCE(expires_ts,0))")
# exactly the columns _row_events reads, no SELECT *.
_EV_COLS = ("offer_id, maker, taker, poa, chain, asset, want, created_ts, expires_ts, pay_to, node_state, "
            "node_state_ts, payment_landed, payment_landed_at, fill_ts, fill_txid, cancel_ts, cancel_txid, status")
_EVENTS_TTL = 1.5
_ev_cache = {}            # key -> (built_at, result)
_ev_cache_lock = threading.Lock()
_ev_build_locks = {}      # key -> Lock (single-flight per key)


class BadQuery(ValueError):
    pass


def _cursor(s):
    """'<ts>|<type>|<offer>' -> (ts, type, offer). Raises BadQuery."""
    if not s:
        return None
    p = str(s).split("|")
    if len(p) != 3 or not p[0].isdigit() or p[1] not in TYPES or not _HEX64.match(p[2]):
        raise BadQuery("since must be an event id from this feed (ts|type|offer)")
    return (int(p[0]), p[1], p[2])


def _row_events(r, now):
    oid = r.get("offer_id")
    base = {"offer": oid, "maker": r.get("maker"), "taker": r.get("taker"), "poa": r.get("poa"), "want_chain": r.get("chain"),
            "want_asset": r.get("asset"), "want_amount": r.get("want")}
    out = []

    def add(t, ts, **extra):
        if ts:
            out.append(dict(base, id=f"{int(ts)}|{t}|{oid}", type=t, ts=int(ts), **extra))
    add("offer", r.get("created_ts"), expires_ts=r.get("expires_ts"), pay_to=r.get("pay_to"))
    ns = r.get("node_state")
    if ns in ("held", "filled"):
        # the node's held state is the closest indexed proxy for an intent; the exact ref is on minepoa only
        add("intent", r.get("node_state_ts") if ns == "held" else None, source="node_held")
    if r.get("payment_landed"):
        add("payment_landed", r.get("payment_landed_at") or r.get("node_state_ts"))
    add("fill", r.get("fill_ts"), fill_txid=r.get("fill_txid"))
    if ns == "filled":
        add("release", r.get("node_state_ts"), source="node_filled")
    add("cancel", r.get("cancel_ts"), cancel_txid=r.get("cancel_txid"))
    exp = r.get("expires_ts")
    if exp and int(exp) <= now and r.get("status") in ("open", "expired") and not r.get("fill_ts") and not r.get("cancel_ts"):
        add("expire", exp)
    return out


def events(since=None, offers=None, agent=None, limit=200, now=None):
    """Events newer than since (an event id), oldest first, at most limit. offers: list of offer ids; agent: maker or taker."""
    now = int(time.time() if now is None else now)
    cur = _cursor(since)
    floor = now - WINDOW_S
    lim = max(1, min(LIMIT_MAX, int(limit or 200)))
    if offers:
        offers = [o.lower() for o in offers]
        bad = [o for o in offers if not _HEX64.match(o)]
        if bad or len(offers) > 50:
            raise BadQuery("offer must be up to 50 comma-separated 64-hex offer ids")
    if agent and not _POA.match(agent):
        raise BadQuery("agent must be a poa1 address")
    if _EVENTS_FAST:
        return _events_cached(since, cur, offers, agent, lim, floor, now)
    sql = ("SELECT * FROM swaps WHERE MAX(COALESCE(created_ts,0), COALESCE(node_state_ts,0), COALESCE(payment_landed_at,0), COALESCE(fill_ts,0), "
           "COALESCE(cancel_ts,0), COALESCE(expires_ts,0)) >= ?")
    args = [max(floor, cur[0]) if cur else floor]
    if offers:
        sql += f" AND offer_id IN ({','.join('?' * len(offers))})"
        args += offers
    if agent:
        sql += " AND (maker=? OR taker=?)"
        args += [agent, agent]
    evs = []
    for r in H.q(sql + " LIMIT 5000", tuple(args)):
        for e in _row_events(dict(r), now):
            if e["ts"] < floor or e["ts"] > now + 300:   # small clock skew tolerated
                continue
            if cur and (e["ts"], e["type"], e["offer"]) <= cur:
                continue
            evs.append(e)
    evs.sort(key=lambda e: (e["ts"], TYPES.index(e["type"]), e["offer"]))
    page = evs[:lim]
    return {"events": page, "next": page[-1]["id"] if page else since, "more": len(evs) > lim, "as_of": now,
            "note": "speed hint only: verify signatures and terms against minepoa before signing or paying"}


def _events_build(since, cur, offers, agent, lim, floor, now):
    """POASCAN_SWAP_EVENTS_FAST on: select only the needed columns, ORDER by the change watermark ASC before LIMIT so a
    5000-row cut is the OLDEST contiguous slice (the cursor can never skip a newer un-returned row), then expand/filter."""
    sql = f"SELECT {_EV_COLS} FROM swaps WHERE {_CHANGE_TS} >= ?"
    args = [max(floor, cur[0]) if cur else floor]
    if offers:
        sql += f" AND offer_id IN ({','.join('?' * len(offers))})"
        args += offers
    if agent:
        sql += " AND (maker=? OR taker=?)"
        args += [agent, agent]
    sql += f" ORDER BY {_CHANGE_TS} ASC, offer_id ASC LIMIT 5000"
    evs = []
    for r in H.q(sql, tuple(args)):
        for e in _row_events(dict(r), now):
            if e["ts"] < floor or e["ts"] > now + 300:
                continue
            if cur and (e["ts"], e["type"], e["offer"]) <= cur:
                continue
            evs.append(e)
    evs.sort(key=lambda e: (e["ts"], TYPES.index(e["type"]), e["offer"]))
    page = evs[:lim]
    return {"events": page, "next": page[-1]["id"] if page else since, "more": len(evs) > lim, "as_of": now,
            "note": "speed hint only: verify signatures and terms against minepoa before signing or paying"}


def _events_cached(since, cur, offers, agent, lim, floor, now):
    """A 1.5 s single-flight micro-cache keyed by (since, offers, agent, lim) so a burst of identical polls builds once.
    The cached copy's as_of may trail real time by up to the TTL (bounded staleness, only when the flag is on)."""
    key = (since, tuple(offers) if offers else None, agent, lim)
    t = time.time()
    with _ev_cache_lock:
        hit = _ev_cache.get(key)
        if hit and t - hit[0] < _EVENTS_TTL:
            return hit[1]
        lk = _ev_build_locks.setdefault(key, threading.Lock())
    with lk:   # single-flight: one builder per key; a waiter re-reads the just-built copy
        with _ev_cache_lock:
            hit = _ev_cache.get(key)
            if hit and time.time() - hit[0] < _EVENTS_TTL:
                return hit[1]
        res = _events_build(since, cur, offers, agent, lim, floor, now)
        with _ev_cache_lock:
            _ev_cache[key] = (time.time(), res)
            if len(_ev_cache) > 256:   # bound the cache: drop the oldest keys, never an unbounded grow
                for k0 in list(_ev_cache)[:len(_ev_cache) - 256]:
                    _ev_cache.pop(k0, None); _ev_build_locks.pop(k0, None)
        return res


def _qs_list(qs, k):
    v = (qs or {}).get(k) or []
    out = []
    for x in v:
        out += [s.strip() for s in str(x).split(",") if s.strip()]
    return out


def events_api(qs, last_event_id=None):
    qs = qs or {}
    since = last_event_id or (qs.get("since") or [None])[0]
    lim = (qs.get("limit") or [200])[0]
    try:
        lim = int(lim)
    except (TypeError, ValueError):
        raise BadQuery("limit must be a number")
    return events(since=since, offers=_qs_list(qs, "offer") or None, agent=(qs.get("agent") or [None])[0], limit=lim)


def events_sse(qs, last_event_id=None):
    try:
        d = events_api(qs, last_event_id)
    except BadQuery as e:
        return "retry: 5000\nevent: error\ndata: %s\n\n" % json.dumps({"error": str(e)})
    out = ["retry: 5000\n", ": swap events catch-up; reconnect with Last-Event-ID for more\n\n"]
    for e in d["events"]:
        out.append("id: %s\nevent: %s\ndata: %s\n\n" % (e["id"], e["type"], json.dumps(e, separators=(",", ":"), default=str)))
    return "".join(out)
