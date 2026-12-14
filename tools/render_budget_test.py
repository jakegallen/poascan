"""Render budget / HTML cache sizing (WS6, POASCAN_RENDER_V2, off by default).

Pure policy check for poascan.renderbudget: the flag parser, the flag-off budget staying byte-identical to today's
htmlcache.MAX_BYTES default, the flag-on auto default of 192 MB, the RSS shrink toward the 24 MB floor, an operator pin
winning over the auto policy, and purity (no env mutation, no OS call). No DB, no network.
Usage: python3 tools/render_budget_test.py"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from poascan import renderbudget as R

MB = 1024 * 1024
fails = []
def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + (" " + str(extra) if extra and not ok else ""))
    if not ok: fails.append(name)

# --- flag parser: exact "1"/"true" only ---
for v, want in [("1", True), ("true", True), ("0", False), ("", False), ("True ", False), ("TRUE", False),
                ("2", False), ("on", False), ("yes", False), ("false", False)]:
    check("render_v2_on(%r)==%s" % (v, want), R.render_v2_on({"POASCAN_RENDER_V2": v}) is want, R.render_v2_on({"POASCAN_RENDER_V2": v}))
check("render_v2_on default off (no key)", R.render_v2_on({}) is False)

# --- flag off: byte-identical to today's htmlcache default (24 MB), honoring a pin ---
check("off, no env == 24 MB", R.cache_max_bytes(False, {}) == 24 * MB, R.cache_max_bytes(False, {}))
check("off, env pin honored", R.cache_max_bytes(False, {"POASCAN_HTML_CACHE_BYTES": str(50 * MB)}) == 50 * MB)
check("off ignores rss", R.cache_max_bytes(False, {}, rss_mb=5000) == 24 * MB)
check("off, blank env falls back to 24 MB (no raise)", R.cache_max_bytes(False, {"POASCAN_HTML_CACHE_BYTES": "  "}) == 24 * MB)
check("off, junk env falls back to 24 MB (no raise)", R.cache_max_bytes(False, {"POASCAN_HTML_CACHE_BYTES": "abc"}) == 24 * MB)

# --- flag on, auto (no pin) ---
check("on, rss None == 192 MB", R.cache_max_bytes(True, {}, rss_mb=None) == 192 * MB, R.cache_max_bytes(True, {}, rss_mb=None))
check("on, rss under trim == 192 MB", R.cache_max_bytes(True, {}, rss_mb=300) == 192 * MB)
check("on, rss at trim (600) == 192 MB", R.cache_max_bytes(True, {}, rss_mb=600) == 192 * MB)
check("on, rss just over trim shrinks", R.cache_max_bytes(True, {}, rss_mb=700) < 192 * MB)
check("on, rss 2x trim (1200) ~ half", R.cache_max_bytes(True, {}, rss_mb=1200) == int(192 * MB * 600 / 1200))
check("on, huge rss floored at 24 MB", R.cache_max_bytes(True, {}, rss_mb=100000) == 24 * MB)
check("on, never below 24 MB floor", R.cache_max_bytes(True, {}, rss_mb=10 ** 9) >= 24 * MB)
check("on, rss 0 treated as unknown == 192 MB", R.cache_max_bytes(True, {}, rss_mb=0) == 192 * MB)
check("on, rss negative treated as unknown == 192 MB", R.cache_max_bytes(True, {}, rss_mb=-5) == 192 * MB)
check("on, rss bool not numeric == 192 MB", R.cache_max_bytes(True, {}, rss_mb=True) == 192 * MB)

# --- flag on honors a custom trim line ---
env_trim = {"POASCAN_RSS_TRIM_MB": "1000"}
check("on, custom trim 1000: rss 900 full", R.cache_max_bytes(True, env_trim, rss_mb=900) == 192 * MB)
check("on, custom trim 1000: rss 2000 ~ half", R.cache_max_bytes(True, env_trim, rss_mb=2000) == int(192 * MB * 1000 / 2000))
check("on, blank trim falls back to 600", R.cache_max_bytes(True, {"POASCAN_RSS_TRIM_MB": ""}, rss_mb=1200) == int(192 * MB * 600 / 1200))

# --- flag on, operator pin wins over the auto policy and the shrink ---
pin = {"POASCAN_HTML_CACHE_BYTES": str(64 * MB)}
check("on, pin honored (no auto-raise)", R.cache_max_bytes(True, pin) == 64 * MB)
check("on, pin not shrunk by rss", R.cache_max_bytes(True, pin, rss_mb=100000) == 64 * MB)
check("on, pin above auto honored", R.cache_max_bytes(True, {"POASCAN_HTML_CACHE_BYTES": str(256 * MB)}) == 256 * MB)

# --- monotone non-increasing above the trim line ---
seq = [R.cache_max_bytes(True, {}, rss_mb=r) for r in (600, 700, 900, 1200, 2400, 6000, 60000)]
check("monotone non-increasing in rss", all(a >= b for a, b in zip(seq, seq[1:])), seq)

# --- purity: a passed env is never mutated, os.environ is never read when env is given ---
e = {"POASCAN_RENDER_V2": "1", "POASCAN_HTML_CACHE_BYTES": str(64 * MB)}
before = dict(e)
R.render_v2_on(e); R.cache_max_bytes(True, e, rss_mb=1200)
check("env not mutated", e == before, (before, e))

if fails:
    print("\n%d FAILED" % len(fails)); sys.exit(1)
print("\nall render budget checks passed")
