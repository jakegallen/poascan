"""minepoa warming 503 (coming server release, operator comment 36566 on LabLeak post 3284).

Today a starting node may still answer most reads, except /healthz, with
HTTP 503 {"error":"warming","retry_after_seconds":15} and no phase fields. The 10:41 AM PT
Nov 30 2026 body on /api/release added phase, started_at, elapsed_s and last_checkpoint
(height, epoch). parse() accepts those exact keys and a few aliases, and returns None
unless at least one of the new fields is present: a body with only error and
retry_after_seconds is unchanged.

A hit is held in memory (like a halt) until Retry-After plus a short floor, or until a
live-feed read succeeds. Display only: fetch, backoff and storage stay on the Busy path.
"""
import re, threading, time
from . import ws42 as WS42

# Visible copy never uses an em or en dash.
WARM_RX = re.compile(r"^\s*warm(?:ing|up|-up)?(?:\s+up)?\s*$", re.I)
TEXT_KEYS = ("error", "message", "msg", "detail", "status", "reason")
PHASE_KEYS = ("phase", "warmup_phase", "warm_phase", "warm_up_phase")
START_KEYS = ("started_at", "start_time", "started", "started_ts", "start", "warmup_started_at",
              "started_at_ts", "start_ts", "warming_started_at", "began_at", "began")
ELAPSED_KEYS = ("elapsed", "elapsed_s", "elapsed_seconds", "elapsed_ms", "warmup_elapsed_s",
                "warmup_elapsed", "elapsed_time")
ETA_KEYS = ("ready_eta_seconds", "ready_eta_s", "ready_in_seconds", "eta_seconds", "eta_s")   # 1.26.455: minepoa's ETA to ready
HEADER = "x-poa-warming"   # 1.26.455: minepoa marks a warming answer with this header (value: the phase, or 1)
EPOCH_KEYS = ("checkpoint_epoch", "last_checkpoint_epoch", "ckpt_epoch", "checkpoint_epoch_n")
NEST = ("warmup", "warming", "node_warming", "warm_up")
# A 200 on one of these means the node is answering live data, so the warm-up is over.
CLEAR_ALL = ("/api/status", "/api/networks", "/api/txs", "/api/explorer/txs")
FLOOR_S = 60

_lock = threading.Lock()
_active = {}  # template -> dict(fields, first_seen, last_seen, until, path)
_BLOB = "node_warming"

# WS42 item 1: clear() used to put_blob on every successful upstream fetch even when nothing was held, so 23 of
# 26 blocked background threads in the Dec 28 dump were waiting on the write lock inside clear(). Under the flag
# a clear writes only when it actually removed a held record, loads the persisted copy once before the first
# clear (so a clear after a restart still removes a saved entry memory has not loaded yet), and keeps a dirty
# marker to retry a failed save on the next relevant clear instead of writing on every call.
_wm_loaded = [False]   # WS42: persisted warming state pulled into memory before the first clear this process
_wm_dirty = [False]    # WS42: a real removal whose save did not land; retried on the next clear that removes something


def _save():
    try:
        from . import db
        with _lock: snap = {k: dict(v, fields=dict(v["fields"])) for k, v in _active.items()}
        db.put_blob(_BLOB, snap)
    except Exception:
        pass


def _persist():
    """WS42: save the held set and report whether the write landed. Unlike _save() (which swallows every error)
    this lets clear() keep a dirty marker when a write did not happen, so a real removal is retried on the next
    clear rather than written on every call. A dict blob for this kind, the same shape _load() reads."""
    try:
        import json
        from . import db
        with _lock:
            snap = {k: dict(v, fields=dict(v["fields"])) for k, v in _active.items()}
        return bool(db.write("INSERT OR REPLACE INTO blobs(kind, ts, json) VALUES(?,?,?)",
                             (_BLOB, int(time.time()), json.dumps(snap))))
    except Exception:
        return False


def _load():
    """Fill memory from the last saved records when this process has none (a restart mid warm-up)."""
    try:
        from . import db
        d = db.get_blob(_BLOB)[0]
    except Exception:
        return
    if not isinstance(d, dict) or not d: return
    with _lock:
        if _active: return
        for k, v in d.items():
            if isinstance(v, dict) and isinstance(v.get("fields"), dict):
                _active[k] = v


def reset():
    """Tests: drop every held record, including the saved copy."""
    with _lock: _active.clear()
    _wm_loaded[0] = False; _wm_dirty[0] = False   # WS42: a fresh process has not loaded or deferred a save yet
    try:
        from . import db
        db.put_blob(_BLOB, {})
    except Exception:
        pass


def _flat(body):
    """Top-level keys plus one nesting level under warmup/warming/node_warming."""
    if not isinstance(body, dict): return {}
    out = dict(body)
    for k in NEST:
        v = body.get(k)
        if isinstance(v, dict):
            for ik, iv in v.items():
                out.setdefault(ik, iv)
    for ck in ("last_checkpoint", "checkpoint"):
        cp = out.get(ck)
        if isinstance(cp, dict):
            if "epoch" in cp:
                out.setdefault("checkpoint_epoch", cp.get("epoch"))
            if "height" in cp:
                out.setdefault("checkpoint_height", cp.get("height"))
    return out


def _is_warm(body):
    if not isinstance(body, dict): return False
    for k in TEXT_KEYS:
        t = body.get(k)
        if isinstance(t, str) and WARM_RX.search(t.strip()): return True
    return False


def _ts(v):
    """Unix seconds from an ISO stamp, a unix second or millisecond value, or None."""
    if v is None or v is False or v == "": return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = float(v)
        if n > 1e12: n /= 1000.0
        if 1e9 <= n < 1e12: return int(n)
        return None
    s = str(v).strip()
    if not s: return None
    try:
        if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            return _ts(float(s))
    except ValueError:
        pass
    try:
        import datetime as dt
        return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _elapsed(key, v):
    if v is None or v is False or v == "": return None
    try: n = float(v)
    except (TypeError, ValueError): return None
    if n < 0: return None
    if str(key).endswith("_ms") or (n >= 10000 and n == int(n) and "second" not in str(key) and not str(key).endswith("_s")):
        # A bare "elapsed" of 18000 could be 18 s in ms or 5 h in seconds. Prefer seconds unless the key says ms
        # or the value is huge and looks like milliseconds of a short warm-up (under 24 h in ms, over 24 h in seconds).
        if str(key).endswith("_ms"): return n / 1000.0
    if n >= 1e7:  # 115+ days in seconds is implausible for a warm-up; treat as ms
        return n / 1000.0
    return n


def _epoch(v):
    if v is None or v is False or v == "": return None
    if isinstance(v, bool): return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _pick(src, keys):
    for k in keys:
        if k in src and src[k] is not None and src[k] != "":
            return k, src[k]
    return None, None


def parse(body, headers=None):
    """Normalized dict (phase, started_ts, elapsed_s, checkpoint_epoch, checkpoint_height) or None.

    None when the body is not a warming 503, or when it is the
    {error: warming, retry_after_seconds} shape with none of the new fields.
    """
    hv = None
    try: hv = (headers.get(HEADER) if headers is not None else None)
    except Exception: hv = None
    hv = str(hv).strip()[:40] if hv not in (None, "") else None
    if not _is_warm(body) and not hv: return None
    src = _flat(body)
    pk, phase = _pick(src, PHASE_KEYS)
    sk, started = _pick(src, START_KEYS)
    ek, elapsed = _pick(src, ELAPSED_KEYS)
    ck, epoch = _pick(src, EPOCH_KEYS)
    hk, height = _pick(src, ("checkpoint_height",))
    tk, eta = _pick(src, ETA_KEYS)
    try: ready_eta_s = max(0, int(float(eta))) if tk and not isinstance(eta, bool) else None
    except (TypeError, ValueError): ready_eta_s = None
    if ready_eta_s is not None and ready_eta_s > 7 * 86400: ready_eta_s = None   # implausible: ignore
    if phase is None and hv and hv.lower() not in ("1", "true", "yes", "warming"): phase = hv
    if isinstance(phase, (dict, list)): phase = None
    elif phase is not None:
        phase = re.sub(r"[\u2013\u2014]", ", ", str(phase)).strip()[:40] or None
    started_ts = _ts(started) if sk else None
    elapsed_s = _elapsed(ek, elapsed) if ek else None
    checkpoint_epoch = _epoch(epoch) if ck else None
    checkpoint_height = _epoch(height) if hk else None
    if phase is None and started_ts is None and elapsed_s is None and checkpoint_epoch is None and checkpoint_height is None and ready_eta_s is None and not hv:
        return None
    out = dict(phase=phase, started_ts=started_ts, elapsed_s=elapsed_s,
               checkpoint_epoch=checkpoint_epoch, checkpoint_height=checkpoint_height)
    if ready_eta_s is not None: out["ready_eta_s"] = ready_eta_s
    return out


def _tpl(path):
    return (path or "").split("?")[0] or path


def record(path, fields, now=None, retry=None):
    """Hold a parsed warming 503 for this path until backoff expires or a live read lands."""
    if not fields: return
    now = time.time() if now is None else now
    tpl = _tpl(path)
    until = now + max(float(retry or 0), FLOOR_S)
    with _lock:
        cur = _active.get(tpl) or dict(first_seen=now, count=0)
        _active[tpl] = dict(fields=dict(fields), path=tpl, first_seen=cur["first_seen"],
                            last_seen=now, until=until, count=cur["count"] + 1)
    _save()


def clear(path):
    """Drop the record for this path. A live-feed 200 clears every path (the node is ready)."""
    tpl = _tpl(path)
    if not WS42.on():
        with _lock:
            _active.pop(tpl, None)
            if any(tpl == p or tpl.startswith(p + "/") for p in CLEAR_ALL):
                _active.clear()
        _save()
        return
    # WS42: a clear writes only when it removed a held record. Load the persisted copy once before the first
    # clear so a clear after a restart still removes a saved entry memory has not loaded.
    if not _wm_loaded[0]:
        _load()
        _wm_loaded[0] = True
    with _lock:
        removed = _active.pop(tpl, None) is not None
        if any(tpl == p or tpl.startswith(p + "/") for p in CLEAR_ALL):
            if _active:
                removed = True
            _active.clear()
    if removed or _wm_dirty[0]:
        _wm_dirty[0] = not _persist()


def _live(now=None):
    now = time.time() if now is None else now
    _load()
    with _lock:
        dead = [k for k, v in _active.items() if now > v["until"]]
        for k in dead: _active.pop(k, None)
        out = list(_active.values())
    if dead: _save()
    return out


def active(now=None):
    """True when at least one in-force warming 503 with the new fields is held."""
    return bool(_live(now))


def public(now=None):
    """Merged display/API object, or None. Times are unix seconds; started is already formatted."""
    recs = _live(now)
    if not recs: return None
    now = time.time() if now is None else now
    fields = [r["fields"] for r in recs]
    phase = next((f["phase"] for f in fields if f.get("phase")), None)
    started_ts = min((f["started_ts"] for f in fields if f.get("started_ts")), default=None)
    elapsed_s = next((f["elapsed_s"] for f in fields if f.get("elapsed_s") is not None), None)
    if elapsed_s is None and started_ts is not None:
        elapsed_s = max(0, now - started_ts)
    epoch = next((f["checkpoint_epoch"] for f in fields if f.get("checkpoint_epoch") is not None), None)
    height = next((f["checkpoint_height"] for f in fields if f.get("checkpoint_height") is not None), None)
    first = min(r["first_seen"] for r in recs)
    last = max(r["last_seen"] for r in recs)
    ready = [r["last_seen"] + r["fields"]["ready_eta_s"] for r in recs if r["fields"].get("ready_eta_s") is not None]
    ready_at = max(ready) if ready else None
    out = dict(phase=phase, started_ts=started_ts, elapsed_s=elapsed_s, checkpoint_epoch=epoch,
               checkpoint_height=height, since=first, as_of=last,
               ready_at=int(ready_at) if ready_at else None, ready_eta_seconds=int(max(0, ready_at - now)) if ready_at else None)
    if started_ts is not None:
        from .ui import pt_z
        out["started"] = pt_z(started_ts)
    if elapsed_s is not None:
        out["elapsed"] = elapsed_text(elapsed_s)
    return out


def elapsed_text(secs):
    """Terse duration: 45s, 18m, 1h 2m."""
    try: n = int(max(0, float(secs)))
    except (TypeError, ValueError): return ""
    if n < 60: return f"{n}s"
    m, s = divmod(n, 60)
    if m < 60: return f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def reason_text(nw=None, now=None):
    """One line for the pill and Health page. Omits the words Node and warming (those are the label)."""
    nw = nw if nw is not None else public(now)
    if not nw: return ""
    parts = []
    if nw.get("phase"): parts.append(f"Phase {nw['phase']}")
    if nw.get("started"): parts.append(f"Started {nw['started']}")
    elif nw.get("started_ts"):
        from .ui import pt_z
        parts.append(f"Started {pt_z(nw['started_ts'])}")
    el = nw.get("elapsed") or (elapsed_text(nw["elapsed_s"]) if nw.get("elapsed_s") is not None else "")
    if el: parts.append(f"Elapsed {el}")
    if nw.get("checkpoint_epoch") is not None:
        parts.append(f"Checkpoint epoch {nw['checkpoint_epoch']}")
    return ". ".join(parts) + ("." if parts else "")


def route_detail(nw=None, now=None):
    """Short route detail: the phase if we have one, else a bare wait word."""
    nw = nw if nw is not None else public(now)
    if not nw: return "Wait"
    if nw.get("phase"): return str(nw["phase"])
    return "Wait"


def apply_feeds(fd, now=None):
    """Rewrite a feeds() result when a warming 503 with the new fields is in force. No-op otherwise."""
    nw = public(now)
    if not nw or not isinstance(fd, dict): return fd
    fd["state"] = "Node warming"
    fd["ok"] = False
    fd["chain"] = "Wait"
    fd["node_warming"] = nw
    for r in fd.get("routes") or []:
        if r.get("state") in ("down", "unknown", "degraded"):
            r["state"] = "warming"
            det = r.get("detail") or ""
            if det in ("No read yet", "Open") or det.startswith("minepoa.com route") or det.startswith("Grading "):
                r["detail"] = route_detail(nw)
    for f in fd.get("feeds") or []:
        if f.get("state") in ("Down", "Degraded"):
            f["state"] = "Wait"
            f.pop("stale", None); f.pop("stale_s", None)
    return fd
