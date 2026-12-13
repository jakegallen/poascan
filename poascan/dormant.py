"""Dead-upstream dormant mode (proposal workstream 5, POASCAN_UPSTREAM_DORMANT, off by default).

Pure read helpers that decide, from an endpoint's fetch_log row, when a long dead upstream endpoint goes dormant so the
indexer stops spending a worker thread and the read budget on it. After DORMANT_FAILS failures in a row with no good read
for DORMANT_S, the endpoint is dormant: callers get Busy("dormant") at once and take their fallback, except one probe read
per DORMANT_PROBE_S (the caller adds jitter). One good read clears it, because fetch_log resets fails to 0 and moves last_ok
on success, so is_dormant reads False again on the next look.

Nothing here reads the database, calls minepoa or touches the public surface. It is wired into the fetch gate, the
/api/txs read timeout and /api/health behind POASCAN_UPSTREAM_DORMANT in later commits on this branch. While this module is
not yet wired, the 146 OpenAPI paths, the 63 MCP tools and every response body are unchanged whether the flag is off or on.
"""
import os


def dormant_on():
    """POASCAN_UPSTREAM_DORMANT on. Off by default: the fetch gate, the timeout drop and the health fields all stay off, so
    the public surface is byte-identical. Spec rule 3: a flag is on only for the exact strings "1" or "true"."""
    return os.environ.get("POASCAN_UPSTREAM_DORMANT", "0") in ("1", "true")


def _env_i(k, d, lo, hi):
    """A clamped integer env value, or the default when unset or unparseable (same shape as fastindex._env_i)."""
    try:
        v = int(os.environ.get(k, d))
    except (TypeError, ValueError):
        v = d
    return max(lo, min(hi, v))


# Failures in a row (fetch_log.fails) with no good read for DORMANT_S before an endpoint is dormant. 50 failures is well past
# the normal backoff, so a flapping endpoint that still answers now and then never trips it.
DORMANT_FAILS = _env_i("POASCAN_DORMANT_FAILS", 50, 1, 100000)
# No good read (fetch_log.last_ok) for this long is the other half of the dormant test. Default one day.
DORMANT_S = _env_i("POASCAN_DORMANT_S", 86400, 60, 30 * 86400)
# While dormant, at most one probe read this often (the caller adds jitter). Default one hour, so /api/txs is tried at most
# about 24 times a day while it keeps failing instead of every indexer tick.
DORMANT_PROBE_S = _env_i("POASCAN_DORMANT_PROBE_S", 3600, 60, 86400)
# While dormant, a probe read uses this timeout instead of the caller's longer one, so a dead endpoint never holds a worker
# thread for a full minute.
DORMANT_READ_TIMEOUT_S = _env_i("POASCAN_DORMANT_READ_TIMEOUT_S", 20, 2, 60)


def _n(v):
    """A non-negative number, else 0 (a NULL fetch_log column, or a bad value, reads as 0: never succeeded / never tried)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    return v if v > 0 else 0


def is_dormant(fails, last_ok, now, *, fails_n=None, dormant_s=None):
    """True when an endpoint has failed fails_n or more times in a row (DORMANT_FAILS) and has had no good read for
    dormant_s (DORMANT_S). fails is fetch_log.fails (reset to 0 on any good read); last_ok is the unix time of the last good
    read (NULL or 0 means never). A read that succeeded within dormant_s is never dormant however high fails is, because a
    good read resets fails to 0; an endpoint that has never answered goes dormant once it reaches fails_n failures."""
    fn = DORMANT_FAILS if fails_n is None else fails_n
    ds = DORMANT_S if dormant_s is None else dormant_s
    if _n(fails) < fn:
        return False
    return (now - _n(last_ok)) >= ds


def dormant_since(last_ok, now, *, dormant_s=None):
    """Approximate unix time an endpoint went dormant, for /api/health, or None when it never had a good read (unknown).
    This is last_ok + dormant_s: the moment the no good read window elapsed. It is a lower bound, since the failure count may
    have crossed DORMANT_FAILS later; the health field is labeled approximate. Only meaningful when is_dormant is True."""
    lo = _n(last_ok)
    if lo <= 0:
        return None
    ds = DORMANT_S if dormant_s is None else dormant_s
    return int(lo + ds)


def probe_due(last_try, now, *, probe_s=None, jitter=0):
    """True when a dormant endpoint is due for its one probe read: no attempt (good or failed) for probe_s (DORMANT_PROBE_S),
    minus a small caller-supplied jitter so probes across endpoints do not line up. last_try is max(last_ok, last_err), 0
    when never tried (then a probe is always due)."""
    ps = DORMANT_PROBE_S if probe_s is None else probe_s
    return (now - _n(last_try)) >= (ps - _n(jitter))


def read_timeout(default_timeout, fails, last_ok, now, *, fails_n=None, dormant_s=None):
    """The read timeout to use: DORMANT_READ_TIMEOUT_S when the endpoint is dormant (so a probe never holds a worker thread
    for the caller's full minute), else default_timeout unchanged. default_timeout is returned as-is when not dormant, so a
    healthy endpoint is never shortened."""
    if is_dormant(fails, last_ok, now, fails_n=fails_n, dormant_s=dormant_s):
        return min(default_timeout, DORMANT_READ_TIMEOUT_S)
    return default_timeout


def health_fields(fails, last_ok, now, *, fails_n=None, dormant_s=None):
    """Additive /api/health endpoints[] fields for one endpoint: {"dormant": True, "dormant_since": ts|None} when dormant,
    else {} (nothing added, so a non-dormant endpoint's row is unchanged). The caller only merges this when the flag is on,
    so flag-off health is byte-identical."""
    if not is_dormant(fails, last_ok, now, fails_n=fails_n, dormant_s=dormant_s):
        return {}
    return {"dormant": True, "dormant_since": dormant_since(last_ok, now, dormant_s=dormant_s)}
