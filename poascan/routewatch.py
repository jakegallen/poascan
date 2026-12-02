"""Route halts from POAScan's existing probes (1.26.188). No new request to minepoa.com: this job reads only what other
jobs already store, once a minute, off the database.
Sources, per route (each a read another job already makes):
  pulse      the private live prober's per-endpoint answers (pulse.py, every 5 min, off the node)
  route      the hosted route check (hosted.py, every 15 min, only while maintenance is on)
  writes     the swap write check (hosted.write_job, about every 10 min; hosted.swap_route() is its resolver)
  fetch_log  POAScan's own reads of lookup endpoints (tx, address, keyless assignments), with their consecutive failures
  seals      grade seals landing in POAScan's archive (maint.grading_state, 1.26.200): a good read for Grading at the newest
             seal's time while grading is confirmed open
  seal gap   1.26.201: no grade seal for 15 min while 20+ answers landed is Stale; 30 min gives failing reads (Down since
             the newest seal). See GAP_* below
  route      also the always-on keyless grade route read (hosted.grade_job, 1.26.201, about every 15 min) for Grading
A read is ok, halt (HTTP 503 with the halt text) or fail (5xx, timeout, no answer, a notice in place of data). 401, 404,
429 and sheds are not route reads. Hysteresis: a route turns Halted (or Down, with no halt text) after BAD_N bad reads in
a row, and back to Open after GOOD_N good reads in a row, so one failed or one good probe never flips it. Joining is the
exception (1.26.276): one HTTP 200 from GET /api/join-pow opens it, one HTTP 503 halt read halts that route only, and a
timeout is not a read that flips it or keeps an older halt. 'since' is the first bad read of the run that turned it.
Stored in the routewatch blob; public through state(), /api/v1/health, meta.maintenance.route_halts, MCP get_route_status,
the header status note, Network > Health and /upgrade."""
import time, logging
from . import db

log = logging.getLogger("poascan.routewatch")
BLOB = "routewatch"
BAD_N, GOOD_N = 2, 2          # bad reads in a row to turn Halted or Down; good reads in a row to clear
STALE_S = 2 * 3600            # a route whose newest read is older than this is shown with a Stale tag
KEEP_ENDED = 10               # ended halts kept for the API (newest first)
# id, label, sources. fetch_log keys are the indexer's endpoint keys; pulse ids come from pulse.ROUTE_MAP; route ids from hosted.ROUTES.
ROUTES = [
    ("hosted_mining", "Hosted mining", dict(pulse="hosted_mining", route="mining")),
    ("assignments", "Assignments", dict(pulse="assignments", fetch=("/api/assignments/:addr",))),
    ("grading", "Grading", dict(pulse="grading", route="grading", seals=True)),
    ("path_actions", "Path actions", dict(pulse="path_actions")),
    ("swap_writes", "Swap writes", dict(writes=True)),
    ("tx_lookup", "Tx lookup", dict(fetch=("/api/explorer/tx/:id", "/api/explorer/tx/:id (on demand)", "/api/explorer/tx/:id (swaps)"))),
    # 1.26.283: minepoa's address read is intermittently slow (measured ~12 s), so a bare timeout is upstream slowness, not
    # a 503. soft_timeout reads a lone/transient timeout as slow (does not flip), and only a sustained run (timeout_bad_n)
    # reads Down, so the feed stops flapping to a scary Down. A non-timeout failure answer still goes Down after BAD_N.
    ("address_lookup", "Address lookup", dict(fetch=("/api/explorer/address/:addr",), soft_timeout=True, timeout_bad_n=4)),
    # 1.26.276: one HTTP 200 opens Joining. One 503 halt read still halts that route only. A timeout is not a halt and
    # does not keep the Oct 30 latch (good_n=1, ignore_fail). Other routes keep BAD_N / GOOD_N.
    ("joining", "Joining", dict(fetch=("/api/join-pow",), halt_n=1, good_n=1, ignore_fail=True)),
]
LABEL = {i: l for i, l, _ in ROUTES}
WORD = {"open": "Open", "halted": "Halted", "down": "Down", "unknown": "No read"}   # word is Degraded for a covered Tx lookup (state())

def _timeout(err):
    """True when a fetch_log error text is a bare upstream read timeout (minepoa.com slow), not a 503 halt or an HTTP status."""
    e = str(err or "").lower()
    return "timeout" in e or "timed out" in e

def _err_kind(err, soft_timeout=False):
    """halt, fail, slow or None (not a route read) for one fetch_log error text. 1.26.283: with soft_timeout a bare
    upstream timeout reads 'slow' (a degraded read that never flips a route on its own) instead of 'fail', so an
    intermittently slow minepoa.com does not flap the route to a scary Down; a sustained run still does (timeout_bad_n)."""
    e = str(err or "")
    if e.endswith(" halted"): return "halt"
    if e.startswith("HTTP 4"): return None   # 401 under load, 404 missing, 429 rate limit: not the route failing
    if soft_timeout and _timeout(e): return "slow"
    return "fail"

def _fetch_obs(keys, seen, soft_timeout=False, bad_cap=BAD_N):
    """New reads since the last pass, from fetch_log rows: [(ts, kind, source)]. seen holds each key's last row.
    soft_timeout maps a bare timeout to 'slow'; bad_cap caps the bad reads emitted per pass (raised for a soft-timeout
    route so a sustained timeout run can still reach its higher threshold)."""
    out = []
    for k in keys:
        r = db.q1("SELECT last_ok, last_err, err, fails FROM fetch_log WHERE endpoint=?", (k,))
        if not r: continue
        lo, le, fl = r["last_ok"] or 0, r["last_err"] or 0, r["fails"] or 0
        p = seen.get(k)
        if p is None:   # first pass: take the row as it stands (its last good read, then its failure run after it)
            if lo: out.append((lo, "ok", k))
            kd = _err_kind(r["err"], soft_timeout) if le > lo and fl else None
            if kd: out += [(le, kd, k)] * min(fl, bad_cap)
        else:
            plo, ple, pfl = p
            if lo > plo and lo >= le: out.append((lo, "ok", k))
            if le > ple and le > lo:
                kd = _err_kind(r["err"], soft_timeout)
                n = fl - pfl if fl > pfl and lo <= plo else max(fl, 1)
                if kd: out += [(le, kd, k)] * max(1, min(n, bad_cap))
        seen[k] = (lo, le, fl)
    return out

def _pulse_obs(rid, seen):
    from . import pulse as P
    d = db.get_blob(P.BLOB)[0] or {}
    ts, kd = d.get("ts") or 0, (d.get("routes") or {}).get(rid)
    if not kd or ts <= seen.get("pulse:" + rid, 0): return []
    seen["pulse:" + rid] = ts
    return [(ts, kd, "pulse")]

def _route_obs(rid, seen):
    from . import hosted as HO
    r = ((db.get_blob(HO.BLOB)[0] or {}).get("routes") or {}).get(rid) or {}
    t = r.get("tried") or 0
    if t <= seen.get("route:" + rid, 0): return []
    seen["route:" + rid] = t
    if r.get("checked") == t and r.get("state") in ("open", "paused"): return [(t, "ok" if r["state"] == "open" else "halt", "route")]
    if r.get("slow_since") and r.get("checked") != t: return [(t, "fail", "route")]
    return []

def _writes_obs(seen):
    from . import hosted as HO
    w = db.get_blob(HO.WRITE_BLOB)[0] or {}
    t = w.get("tried") or 0
    if t <= seen.get("writes", 0): return []
    seen["writes"] = t
    if w.get("checked_at") != t: return []   # an unclear try (404, 429, edge page): not a read
    return [(t, {"open": "ok", "paused": "halt", "down": "fail"}.get(w.get("state")), "writes")] if w.get("state") in ("open", "paused", "down") else []

def _seal_obs(seen):
    """A good Grading read at the newest seal's time, once per new seal, while maint.grading_state() is open (seals landed
    in the last 30 min after the completion notice and no halt was observed). Local only: the archive POAScan already keeps."""
    from . import maint as M
    try: g = M.grading_state()
    except Exception: return []
    t = int(g.get("last_seal_at") or 0) if str(g.get("last_seal_at") or "").isdigit() else 0
    if g.get("state") != "open" or not t or t <= seen.get("seals", 0): return []
    seen["seals"] = t
    return [(t, "ok", "seals")]

# 1.26.201: the seal gap rule. Grade seals normally land every few minutes while answers land; a run with none is the
# clearest public sign that grading stopped (the 503 since about 1:18 AM PT Oct 28 never reached a probe). From the
# archive only, once a minute: with GAP_MIN_ANSWERS or more answers archived since the newest seal (so the tx feed is
# live and there is work to grade), a gap of GAP_STALE_S marks the Grading row Stale ("No grade seals for N min") and a
# gap of GAP_DOWN_S gives it two failing reads, the first at the newest seal, so it reads Down since that seal. A new
# seal is a good read again only through the seals source (grading confirmed open), so Open needs seals to resume.
GAP_STALE_S, GAP_DOWN_S, GAP_MIN_ANSWERS = 15 * 60, 30 * 60, 20

def seal_gap(now=None):
    """dict(last_seal_at, gap_s, answers) from the archive: the newest grade seal and the answers archived after it."""
    now = int(now or time.time())
    r = db.q1("SELECT MAX(ts) AS t FROM txs WHERE type='grade-sealed' AND ts <= ?", (now,)) or {}
    t = int(r["t"] or 0) if r.get("t") is not None else 0
    if not t: return dict(last_seal_at=None, gap_s=None, answers=0)
    a = db.q1("SELECT COUNT(*) AS n FROM txs WHERE type='challenge' AND ts > ? AND ts <= ?", (t, now)) or {}
    return dict(last_seal_at=t, gap_s=now - t, answers=int(a["n"] or 0))

def gap_level(g):
    """None, 'stale' or 'down' for a seal_gap() reading."""
    if not g or not g.get("last_seal_at") or (g.get("answers") or 0) < GAP_MIN_ANSWERS: return None
    return "down" if g["gap_s"] >= GAP_DOWN_S else "stale" if g["gap_s"] >= GAP_STALE_S else None

def _gap_obs(g, now, seen):
    """Two failing reads for a down-level gap: one at the newest seal (so since is when seals stopped), one now."""
    if gap_level(g) != "down": return []
    out = []
    if seen.get("gap_from") != g["last_seal_at"]: out.append((g["last_seal_at"] + 1, "fail", "seal gap")); seen["gap_from"] = g["last_seal_at"]
    out.append((now, "fail", "seal gap"))
    return out

def step(r, ts, kind, src, halt_n=None, good_n=None, ignore_fail=False, timeout_bad_n=None):
    """One read into a route's record (hysteresis). r: dict(state, since, bad, good, first_bad, halt_seen, as_of, last_ok_at, last_bad_at).
    good_n overrides GOOD_N (Joining opens on one HTTP 200). ignore_fail: a timeout is not a route read (Joining).
    timeout_bad_n (1.26.283): a 'slow' read (a bare upstream timeout on a soft-timeout route) flips to Down only after this
    many in a row, never on its own, so a transient slow read does not flap the route; a 'fail' answer still flips at BAD_N."""
    if ignore_fail and kind in ("fail", "slow"):
        # A timeout is not a 503. Touch as_of so the row does not go Stale, and leave state, bad and good alone.
        if ts >= (r.get("as_of") or 0) - 3600:
            r["as_of"] = max(r.get("as_of") or 0, ts); r.setdefault("sources", [])
            if src not in r["sources"]: r["sources"] = sorted(set(r["sources"]) | {src})
        return r
    if ts < (r.get("as_of") or 0) - 3600: return r   # far older than what we have: ignore
    if kind == "ok" and ts < (r.get("last_bad_at") or 0): return r   # sources arrive out of order: an older good read never breaks a newer bad run
    if kind != "ok" and ts < (r.get("last_ok_at") or 0): return r    # nor an older bad read a newer good run
    r["as_of"] = max(r.get("as_of") or 0, ts); r.setdefault("sources", [])
    if src not in r["sources"]: r["sources"] = sorted(set(r["sources"]) | {src})
    bad = r.get("state") in ("halted", "down")
    gn = GOOD_N if good_n is None else good_n
    if kind == "ok":
        r["last_ok_at"] = max(r.get("last_ok_at") or 0, ts); r["bad"] = 0; r["first_bad"] = None; r["halt_seen"] = False
        if bad:
            r["good"] = (r.get("good") or 0) + 1
            if r["good"] >= gn:
                r.setdefault("ended", []).insert(0, dict(state=r["state"], since=r["since"], until=ts)); r["ended"] = r["ended"][:KEEP_ENDED]
                r.update(state="open", since=ts, good=0)
        elif r.get("state") != "open": r.update(state="open", since=ts, good=0)
        return r
    r["good"] = 0; r["last_bad_at"] = max(r.get("last_bad_at") or 0, ts)
    r["bad"] = (r.get("bad") or 0) + 1; r["first_bad"] = r.get("first_bad") or ts; r["halt_seen"] = bool(r.get("halt_seen")) or kind == "halt"
    if bad:
        if r["state"] == "down" and kind == "halt": r["state"] = "halted"   # the halt text names it: same run, same since
    elif kind == "slow":   # 1.26.283: a bare upstream timeout only reads Down in a sustained run, never on one transient read
        if r["bad"] >= (timeout_bad_n or BAD_N): r.update(state="down", since=r["first_bad"])
    elif r["bad"] >= BAD_N or (halt_n and r["halt_seen"] and r["bad"] >= halt_n):
        r.update(state="halted" if r["halt_seen"] else "down", since=r["first_bad"])
    return r

def _joining_follow(r):
    """Joining follows the latest decisive GET /api/join-pow in fetch_log (1.26.276).
    One HTTP 503 whose text ends in ' halted', newer than last_ok, halts that route only.
    One HTTP 200 at or after the current halt's since opens it. A later timeout does not
    keep the old halt: fetch_log keeps the timeout text, and that is not a 503.
    A 200 from before the halt began does not clear a 503 that is still the latest error."""
    row = db.q1("SELECT last_ok, last_err, err FROM fetch_log WHERE endpoint=?", ("/api/join-pow",))
    if not row: return r
    lo, le = int(row["last_ok"] or 0), int(row["last_err"] or 0)
    err = str(row["err"] or "")
    r["sources"] = sorted(set(r.get("sources") or []) | {"/api/join-pow"})
    if le and le > lo and err.endswith(" halted"):
        if r.get("state") != "halted":
            r.update(state="halted", since=le, bad=max(int(r.get("bad") or 0), 1), good=0, halt_seen=True, first_bad=r.get("first_bad") or le)
        else:
            r["halt_seen"] = True; r["good"] = 0
        r["as_of"] = max(r.get("as_of") or 0, le); r["last_bad_at"] = max(r.get("last_bad_at") or 0, le)
        return r
    if not lo: return r
    prev = r.get("state") or "unknown"
    if prev == "open":
        r["as_of"] = max(r.get("as_of") or 0, lo); r["last_ok_at"] = max(r.get("last_ok_at") or 0, lo)
        return r
    # Halted: only a 200 at or after this 503 run began clears it (a later timeout does not keep it).
    # Down is timeouts, not a 503, so any 200 on the books opens it. Unknown: the 200 is the first decisive read.
    if prev == "halted" and lo < (r.get("since") or 0): return r
    if prev in ("halted", "down"):
        r.setdefault("ended", []).insert(0, dict(state=prev, since=r.get("since"), until=lo)); r["ended"] = r["ended"][:KEEP_ENDED]
    r.update(state="open", since=lo, good=0, bad=0, first_bad=None, halt_seen=False)
    r["as_of"] = max(r.get("as_of") or 0, lo); r["last_ok_at"] = max(r.get("last_ok_at") or 0, lo)
    return r

def job(now=None):
    """Indexer job: fold every new read into the per-route records. Local only."""
    now = int(now or time.time())
    d = db.get_blob(BLOB)[0] or {}; recs = d.get("routes") or {}; seen = {k: tuple(v) if isinstance(v, list) else v for k, v in (d.get("seen") or {}).items()}
    for rid, _, src in ROUTES:
        obs = []
        if src.get("pulse"): obs += _pulse_obs(src["pulse"], seen)
        if src.get("route"): obs += _route_obs(src["route"], seen)
        if src.get("writes"): obs += _writes_obs(seen)
        if src.get("fetch"):
            st_soft = bool(src.get("soft_timeout")); cap = max(BAD_N, src.get("timeout_bad_n") or 0) if st_soft else BAD_N
            obs += _fetch_obs(src["fetch"], seen, soft_timeout=st_soft, bad_cap=cap)
        if src.get("seals"):
            obs += _seal_obs(seen)
            try: g = seal_gap(now)
            except Exception: g = None
            obs += _gap_obs(g, now, seen)
        r = recs.get(rid) or dict(state="unknown")
        if src.get("seals"): r["gap"] = g
        for ts, kd, s in sorted(o for o in obs if o[1]): r = step(r, ts, kd, s, src.get("halt_n"), src.get("good_n"), src.get("ignore_fail"), src.get("timeout_bad_n"))
        if rid == "joining": r = _joining_follow(r)
        if src.get("seals") and r.get("state") == "down" and gap_level(g) == "down" and (r.get("since") or 0) > g["last_seal_at"]:
            r["since"] = g["last_seal_at"]   # a seal gap run: Down since the newest seal, even when a later route read broke the first bad read
        recs[rid] = r
    hist = _hist_add(d.get("hist") or {}, recs, now)
    db.put_blob(BLOB, dict(routes=recs, seen=seen, ts=now, hist=hist))

# 1.26.201: a 24 h strip per route. One cell per HIST_S (15 min) holding the worst state the route was in during that
# slot (down or halted over unknown over open), from this job's own passes; kept HIST_N slots. No new read.
HIST_S, HIST_N = 900, 96
_RANK = {"open": 0, "unknown": 1, "halted": 2, "down": 3}
def _hist_add(hist, recs, now):
    b = now - now % HIST_S; lo = b - (HIST_N - 1) * HIST_S; out = {}
    for rid, _, _ in ROUTES:
        h = {int(k): v for k, v in (hist.get(rid) or {}).items() if int(k) >= lo}
        st = (recs.get(rid) or {}).get("state") or "unknown"
        if _RANK.get(st, 1) >= _RANK.get(h.get(b), -1): h[b] = st
        out[rid] = {str(k): v for k, v in h.items()}
    return out

def history(rid, now=None):
    """[(slot_start_ts, state or None)] for the last 24 h, oldest first; None where the job has no pass."""
    now = int(now or time.time()); b = now - now % HIST_S
    h = ((db.get_blob(BLOB)[0] or {}).get("hist") or {}).get(rid) or {}
    return [(t, h.get(str(t))) for t in range(b - (HIST_N - 1) * HIST_S, b + 1, HIST_S)]

def _iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t))) if t else None

def state(now=None):
    """Public view: dict(as_of, routes [{id, label, state, since, as_of, stale, sources, ...}], halted [ids], method).
    state: open, halted (503 with the halt text), down (failing without it) or unknown (no read yet)."""
    now = now or time.time(); d = db.get_blob(BLOB)[0] or {}; recs = d.get("routes") or {}; out = []
    for rid, lab, _ in ROUTES:
        r = recs.get(rid) or {}; st = r.get("state") or "unknown"; ao = r.get("as_of")
        g = r.get("gap") if rid == "grading" else None; gl = gap_level(g)
        sr = (f"No grade seals for {int(g['gap_s'] // 60)} min while {g['answers']:,} answers landed" if gl else None)
        out.append(dict(id=rid, label=lab, state=st, word=WORD[st], since=_iso(r.get("since")) if st != "unknown" else None, since_ts=r.get("since") if st != "unknown" else None,
                        as_of=_iso(ao), as_of_ts=ao, stale=bool(ao and now - ao > STALE_S) or (gl == "stale" and st == "open"), stale_reason=sr if gl == "stale" and st == "open" else ("No read in over 2 h" if ao and now - ao > STALE_S else None),
                        seal_gap=(dict(last_seal_at=_iso(g["last_seal_at"]), gap_s=g["gap_s"], answers=g["answers"], level=gl) if g else None) if rid == "grading" else None,
                        down_reason=sr if gl == "down" and st == "down" else None,
                        bad_reads=r.get("bad") or 0, good_reads=r.get("good") or 0,
                        last_ok_at=_iso(r.get("last_ok_at")), last_bad_at=_iso(r.get("last_bad_at")), sources=r.get("sources") or [],
                        ended=[dict(state=e["state"], since=_iso(e["since"]), until=_iso(e["until"])) for e in r.get("ended") or []]))
    for r in out:   # 1.26.201: a Tx lookup outage the fast index answers for reads Degraded (state keeps the minepoa.com read).
        r["covered_by"] = None   # 1.26.283: Address lookup too, since the fast index serves addresses from its indexed cache
        if r["id"] in ("tx_lookup", "address_lookup") and r["state"] in ("halted", "down"):
            try:
                from . import fastindex as FX
                f = FX.feed(now) if FX.enabled() else None
            except Exception: f = None
            if f and f.get("state") == "OK": r.update(covered_by="fast index", word="Degraded")
    ts = [r["as_of_ts"] for r in out if r["as_of_ts"]]
    return dict(as_of=_iso(max(ts)) if ts else None, as_of_ts=max(ts) if ts else None, checked_at=_iso(d.get("ts")), routes=out,
                halted=[r["id"] for r in out if r["state"] in ("halted", "down")],
                rule=f"Halted or Down after {BAD_N} bad reads in a row, Open after {GOOD_N} good reads in a row. Joining: one HTTP 503 halt read turns Halted, one HTTP 200 opens it, a timeout does not. Address lookup: a bare upstream timeout is a slow read and only a sustained run of them reads Down, a failure answer still after {BAD_N}. Stale when the newest read is over {STALE_S // 3600} h old",
                method="https://poascan.io/about#route-halts")

def halted(now=None):
    """[route dicts] currently Halted or Down."""
    return [r for r in state(now)["routes"] if r["state"] in ("halted", "down")]

def meta():
    """Compact block for meta.maintenance.route_halts: as_of and the routes Halted or Down now (id, label, state, since)."""
    d = state()
    return dict(as_of=d["as_of"], halted=[dict(id=r["id"], label=r["label"], state=r["state"], since=r["since"], stale=r["stale"]) for r in d["routes"] if r["state"] in ("halted", "down")],
                url="https://poascan.io/api/v1/routes")

def public():
    """/api/v1/routes and MCP get_route_status: every route, plus the swap order placement resolver."""
    from . import hosted as HO, upstream as UP
    d = state()
    for r in d["routes"]: r["upstream_host"] = UP.route_host(r["id"])   # 1.26.459: additive; null when no read this run
    return dict(d, swap_route=HO.swap_route(), upstream_host=UP.current_host(), upstream=UP.public())

def halted_ids():
    try: return {r["id"] for r in halted()}
    except Exception: return set()

def names(rs):
    ls = [r["label"] for r in rs]
    return ls[0] if len(ls) == 1 else ", ".join(ls[:-1]) + " and " + ls[-1]
