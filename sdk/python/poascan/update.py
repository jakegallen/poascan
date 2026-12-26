"""Quiet update notice. On first client construction it may GET https://poascan.io/api/v1 and, if sdk.version is a
newer stable release, print one line with the install command. It never installs or auto-updates.

Host-pinned, no redirects, short timeout, size capped; errors are swallowed. At most one check per process.
A 24 h cache is kept under $XDG_CACHE_HOME/poascan (or ~/.cache/poascan) when that directory is writable."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.request

UPDATE_CHECK_URL = "https://poascan.io/api/v1"
UPDATE_CHECK_TIMEOUT = 2.5
UPDATE_CHECK_MAX_BYTES = 256 * 1024
UPDATE_CHECK_TTL = 24 * 60 * 60
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_TRUTHY = {"1", "true", "yes", "on"}
_scheduled = False
_urlopen = urllib.request.urlopen  # tests may replace this


def parse_semver(v):
    """(major, minor, patch, pre_or_None) or None when the string is not a version."""
    m = _SEMVER.fullmatch(str(v or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)


def is_newer_release(latest, current):
    """True only when latest is a stable release newer than current. Pre-release and older advertised versions are never newer."""
    a, b = parse_semver(latest), parse_semver(current)
    if a is None or b is None or a[3]:
        return False
    if a[:3] != b[:3]:
        return a[:3] > b[:3]
    return bool(b[3])


def update_notice(latest, current, kind="python"):
    how = "pip install -U poascan" if kind == "python" else "npm i @poascan/sdk@latest"
    return f"poascan sdk: new version {latest} available (you have {current}). Update: {how}"


# WS31 item 3b: the exact upgrade commands and the upgrade_available line read from /api/v1/swaps/status on the client's
# base host. The command is the full "pip install -U poascan" / "npm install" the spec pins.
UPGRADE_NPM = "npm install @poascan/sdk@latest"
UPGRADE_PIP = "pip install -U poascan"


def upgrade_available_notice(latest, current, kind="python"):
    """WS35 item 4: return None whenever current == latest or latest is not a newer stable release than current (equal,
    an older advertised latest, a pre-release latest, or unparsable input). Only a genuinely newer release yields the
    upgrade line. The quiet check in check_for_update already gates on is_newer_release, but this helper is public API
    (agents call it directly), so it must not format a line when there is no upgrade."""
    if current == latest or not is_newer_release(latest, current):
        return None
    how = UPGRADE_PIP if kind == "python" else UPGRADE_NPM
    return f"poascan sdk: {latest} available (you have {current}). Update: {how}"


def swaps_status_url(base):
    return str(base or "").rstrip("/") + "/api/v1/swaps/status"


def fetch_status_versions(base, urlopen=None, timeout=UPDATE_CHECK_TIMEOUT, max_bytes=UPDATE_CHECK_MAX_BYTES, user_agent=None):
    """WS31 item 3b: GET {base}/api/v1/swaps/status and read sdk_latest + sdk_min_supported (valid semver only). Returns
    {"latest", "min_supported"} or None when the route fails, redirects, is too large, or the fields are missing or
    invalid. Never raises (the caller stays silent on a miss)."""
    hd = {"Accept": "application/json"}
    if user_agent:
        hd["User-Agent"] = user_agent
    req = urllib.request.Request(swaps_status_url(base), method="GET", headers=hd)
    try:
        opened = urlopen(req, timeout=timeout) if urlopen is not None else urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)
        with opened as r:
            if getattr(r, "status", None) not in (None, 200) and getattr(r, "code", 200) != 200:
                return None
            try:
                n = int(r.headers.get("Content-Length"))
            except (TypeError, ValueError):
                n = None
            if n is not None and n > max_bytes:
                return None
            raw = r.read(max_bytes + 1)
            if len(raw) > max_bytes:
                return None
        data = json.loads(raw.decode())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    latest, minsup = data.get("sdk_latest"), data.get("sdk_min_supported")
    if not isinstance(latest, str) or parse_semver(latest) is None:
        return None
    return {"latest": latest, "min_supported": minsup if isinstance(minsup, str) and parse_semver(minsup) else None}


def _runner_active():
    if "pytest" in sys.modules:
        return True
    # Loaded only when the unittest runner is actually running, not merely because a program imported unittest.
    if any(m in sys.modules for m in ("unittest.runner", "unittest.loader", "unittest.__main__")):
        return True
    argv0 = os.path.basename(sys.argv[0] if sys.argv else "")
    if argv0 in {"unittest", "pytest", "py.test"} or argv0.startswith("unittest"):
        return True
    if any(os.path.basename(a).startswith("test_") and a.endswith(".py") for a in (sys.argv or [])):
        return True
    return False


def is_update_check_disabled(env=None, update_check=True, check_runner=True):
    """Opt-out, CI, or a test runner: do not check."""
    if update_check is False:
        return True
    e = os.environ if env is None else env
    def flag(k):
        return str(e.get(k, "")).strip().lower()
    if flag("POASCAN_NO_UPDATE_CHECK") in _TRUTHY:
        return True
    if flag("CI") in _TRUTHY:
        return True
    if flag("NODE_ENV") == "test":
        return True
    if e.get("NODE_TEST_CONTEXT") or e.get("PYTEST_CURRENT_TEST"):
        return True
    if check_runner and _runner_active():
        return True
    return False


def cache_path(env=None):
    e = os.environ if env is None else env
    xdg, home = e.get("XDG_CACHE_HOME"), e.get("HOME") or e.get("USERPROFILE") or ""
    base = xdg or (os.path.join(home, ".cache") if home else tempfile.gettempdir())
    return os.path.join(base, "poascan", "update-check.json")


def default_read_cache(env=None):
    try:
        with open(cache_path(env), encoding="utf-8") as f:
            j = json.load(f)
        t = j.get("checked_at")
        if not isinstance(t, (int, float)):
            return None
        latest = j.get("latest")
        ms = j.get("min_supported")
        return {"checked_at": float(t), "latest": latest if isinstance(latest, str) else None,
                "min_supported": ms if isinstance(ms, str) else None}   # WS31 item 3b
    except (OSError, ValueError, TypeError):
        return None


def default_write_cache(entry, env=None):
    path = cache_path(env)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    body = json.dumps({"checked_at": int(entry["checked_at"]), "latest": entry.get("latest"), "min_supported": entry.get("min_supported")})
    fd, tmp = tempfile.mkstemp(prefix="update-check.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def fetch_latest_version(urlopen=None, timeout=UPDATE_CHECK_TIMEOUT, max_bytes=UPDATE_CHECK_MAX_BYTES, user_agent=None):
    """One GET of /api/v1. Raises on anything unexpected; the caller swallows."""
    hd = {"Accept": "application/json"}
    if user_agent:
        hd["User-Agent"] = user_agent
    req = urllib.request.Request(UPDATE_CHECK_URL, method="GET", headers=hd)
    if urlopen is not None:
        opened = urlopen(req, timeout=timeout)
    else:
        opened = urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)
    with opened as r:
        if getattr(r, "status", None) not in (None, 200) and getattr(r, "code", 200) != 200:
            raise RuntimeError("http")
        try:
            n = int(r.headers.get("Content-Length"))
        except (TypeError, ValueError):
            n = None
        if n is not None and n > max_bytes:
            raise RuntimeError("too large")
        raw = r.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise RuntimeError("too large")
    data = json.loads(raw.decode())
    v = (data.get("sdk") or {}).get("version") if isinstance(data, dict) else None
    if not isinstance(v, str) or parse_semver(v) is None:
        raise RuntimeError("no version")
    return v


def _print(line, file=None):
    print(line, file=file or sys.stderr, flush=True)


def check_for_update(current, kind="python", urlopen=None, env=None, now=None, print=None,
                     read_cache=None, write_cache=None, timeout=UPDATE_CHECK_TIMEOUT, user_agent=None,
                     base=None, on_notice=None):
    """Look up the advertised version (cache first, then the network) and print one line if it is newer.

    WS31 item 3b: with a base host, prefer sdk_latest / sdk_min_supported from {base}/api/v1/swaps/status and use the
    upgrade_available wording and exact command; fall back to today's /api/v1 sdk.version read (updateNotice wording) or
    stay silent when that route or those fields are absent. Also hands the notice to on_notice so the client can expose
    it as data (client.upgrade_notice). Returns the advertised version when a notice was printed, otherwise None. Never
    raises."""
    try:
        t = (now() if callable(now) else now) if now is not None else __import__("time").time()
        read, write = (read_cache or default_read_cache), (write_cache or default_write_cache)
        latest, min_supported, from_cache = None, None, False
        try:
            cached = read(env)
            if cached and (t - cached["checked_at"]) < UPDATE_CHECK_TTL:
                latest, from_cache = cached.get("latest"), True
                ms = cached.get("min_supported")
                min_supported = ms if isinstance(ms, str) else None
        except Exception:
            pass
        if not from_cache:
            fields = fetch_status_versions(base, urlopen=urlopen, timeout=timeout, user_agent=user_agent) if base else None
            if fields:
                latest, min_supported = fields["latest"], fields["min_supported"]
            else:
                latest, min_supported = fetch_latest_version(urlopen=urlopen, timeout=timeout, user_agent=user_agent), None
            try:
                write({"checked_at": t, "latest": latest, "min_supported": min_supported}, env)
            except Exception:
                pass
        if latest and is_newer_release(latest, current):
            notice = upgrade_available_notice(latest, current, kind) if base else update_notice(latest, current, kind)
            (print or _print)(notice)
            if callable(on_notice):
                try:
                    on_notice({"latest": latest, "min_supported": min_supported, "current": current, "kind": kind, "notice": notice})
                except Exception:
                    pass
            return latest
        return None
    except Exception:
        return None


def schedule_update_check(current, update_check=True, **opts):
    """Fire and forget on a daemon thread. No-ops when opted out, in CI or a test runner, or if a check already ran in this process."""
    global _scheduled
    if is_update_check_disabled(opts.get("env"), update_check):
        return None
    if _scheduled:
        return None
    _scheduled = True
    th = threading.Thread(target=lambda: check_for_update(current, **opts), name="poascan-update-check", daemon=True)
    th.start()
    return th


def reset_update_check():
    global _scheduled
    _scheduled = False
