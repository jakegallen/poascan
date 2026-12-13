"""Render budget and HTML cache sizing (proposal workstream 6, POASCAN_RENDER_V2, off by default).

Pure, side-effect-free sizing policy for the rendered-page cache (poascan/htmlcache.py MAX_BYTES). Nothing here reads
the environment at import time for a budget, calls the OS for RSS, touches the database or changes any route: a caller
passes the flag, the environment map and the current RSS, and gets back the byte budget to use. Because the module is
not yet wired into htmlcache.py, the rendered surface, the 146 OpenAPI paths and the 63 MCP tools are unchanged whether
the flag is off or on; the wiring (htmlcache reading cache_max_bytes, the indexer summary tables) lands in later commits
on this branch.

Today (1.26.x) htmlcache sizes MAX_BYTES from POASCAN_HTML_CACHE_BYTES, default 24 MB (24 * 1024 * 1024). On the 8 GB
VM the page cache runs at an 8.7% hit rate with 31k evictions against that 24 MB, so the flag-on policy raises the auto
default to 192 MB and shrinks it back toward the 24 MB floor as resident memory climbs past POASCAN_RSS_TRIM_MB
(guard.py, default 600 MB), so a larger cache never pushes the process toward the RSS_EXIT_MB ceiling.
"""
import os


# HTML cache byte budgets. OFF_DEFAULT is today's htmlcache.MAX_BYTES default, kept as the flag-off answer and the floor
# the flag-on policy never shrinks below. ON_DEFAULT is the larger budget the flag turns on when the operator has not
# pinned POASCAN_HTML_CACHE_BYTES. RSS_TRIM_MB_DEFAULT mirrors guard.RSS_TRIM_MB's default (the line past which guard
# already trims), so the shrink begins exactly where guard starts caring about resident size.
OFF_DEFAULT_BYTES = 24 * 1024 * 1024
ON_DEFAULT_BYTES = 192 * 1024 * 1024
RSS_TRIM_MB_DEFAULT = 600


def render_v2_on(env=None):
    """POASCAN_RENDER_V2 on. Off by default. A flag is on only for the exact strings "1" or "true" (no strip, no case
    fold), matching the WS9 flag rule, so "True ", "2", "on", "yes", "TRUE" and every other value read off. Reads the
    passed env map (os.environ when None)."""
    e = os.environ if env is None else env
    return e.get("POASCAN_RENDER_V2", "0") in ("1", "true")


def _env_int(env, key, default, lo=None):
    """A non-negative int env value, or default when absent, blank or not an int. A value below lo (when lo is given)
    reads as default, so a stray 0 or negative never shrinks a budget to nothing. Never raises."""
    raw = env.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if lo is not None and v < lo:
        return default
    return v


def _pinned(env):
    """True when the operator has set POASCAN_HTML_CACHE_BYTES to a non-blank value (any value, even one the int parse
    later rejects): a pin means do not auto-raise or shrink, honor the operator's chosen size."""
    raw = env.get("POASCAN_HTML_CACHE_BYTES")
    return raw is not None and not (isinstance(raw, str) and not raw.strip())


def cache_max_bytes(flag_on, env=None, rss_mb=None):
    """The HTML cache byte budget (htmlcache.MAX_BYTES) under WS6. Pure: reads only the passed env map (os.environ when
    None) and the passed rss_mb; no OS call, no database, no mutation.

    Flag off: exactly today's value, int(POASCAN_HTML_CACHE_BYTES) or the 24 MB default, so the cache is byte-for-byte
    unchanged when the module is wired in (a blank or non-int env reads the default rather than raising, the one
    deliberate difference from today's bare int()).

    Flag on, POASCAN_HTML_CACHE_BYTES pinned: that pinned value, unchanged. The operator chose it, so there is no
    auto-raise and no RSS shrink.

    Flag on, auto (POASCAN_HTML_CACHE_BYTES not set): ON_DEFAULT (192 MB), shrunk toward OFF_DEFAULT (24 MB) once rss_mb
    reaches POASCAN_RSS_TRIM_MB: budget = max(OFF_DEFAULT, ON_DEFAULT * trim_mb / rss_mb). At the trim line it is the
    full 192 MB, at twice the trim line about half, and it never drops below the 24 MB floor. rss_mb None, non-numeric,
    non-positive or at/under the trim line leaves the full ON_DEFAULT (an unknown or comfortable RSS does not shrink).
    The result is monotone non-increasing in rss_mb above the trim line."""
    e = os.environ if env is None else env
    if not flag_on:
        return _env_int(e, "POASCAN_HTML_CACHE_BYTES", OFF_DEFAULT_BYTES, lo=1)
    if _pinned(e):
        return _env_int(e, "POASCAN_HTML_CACHE_BYTES", ON_DEFAULT_BYTES, lo=1)
    base = ON_DEFAULT_BYTES
    trim_mb = _env_int(e, "POASCAN_RSS_TRIM_MB", RSS_TRIM_MB_DEFAULT, lo=1)
    if isinstance(rss_mb, bool) or not isinstance(rss_mb, (int, float)) or rss_mb <= 0 or rss_mb <= trim_mb:
        return base
    shrunk = int(base * trim_mb / rss_mb)
    return max(OFF_DEFAULT_BYTES, shrunk)
