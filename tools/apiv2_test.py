"""Pure unit tests for poascan/apiv2.py (WS12 part 2, spec emblem-build-proposal.md section 12).

Keyless and offline: imports the helpers in-process, no server, no DB, no network, no environment per call. Covers the
limit clamp edges, the X-Next-Cursor header, the IETF RateLimit-* math, ETag determinism and If-None-Match matching,
and that the flag defaults off.

Usage: python3 tools/apiv2_test.py"""
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import apiv2

fails = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        fails.append(msg)


def main():
    # flag defaults off
    check(apiv2.ENABLED is False, f"POASCAN_API_V2_HEADERS defaults off (ENABLED={apiv2.ENABLED})")

    # clamp_limit: default on None/blank/garbage/<1, pass through in range, cap at max
    check(apiv2.clamp_limit(None) == 20, "clamp_limit(None) is the default 20")
    check(apiv2.clamp_limit("") == 20, "clamp_limit('') is the default 20")
    check(apiv2.clamp_limit("abc") == 20, "clamp_limit('abc') is the default 20")
    check(apiv2.clamp_limit("0") == 20, "clamp_limit('0') falls back to the default (not below 1)")
    check(apiv2.clamp_limit("-5") == 20, "clamp_limit('-5') falls back to the default")
    check(apiv2.clamp_limit("1") == 1, "clamp_limit('1') is 1")
    check(apiv2.clamp_limit("20") == 20, "clamp_limit('20') is 20")
    check(apiv2.clamp_limit("50") == 50, "clamp_limit('50') passes through")
    check(apiv2.clamp_limit("100") == 100, "clamp_limit('100') is the max")
    check(apiv2.clamp_limit("101") == 100, "clamp_limit('101') is capped at 100")
    check(apiv2.clamp_limit("100000") == 100, "clamp_limit('100000') is capped at 100")
    check(apiv2.clamp_limit(" 30 ") == 30, "clamp_limit(' 30 ') strips whitespace")
    check(apiv2.clamp_limit(5, default=10, maximum=50) == 5, "clamp_limit honours custom default and max")

    # next_cursor_header: present only when there is a next page
    check(apiv2.next_cursor_header(None) == {}, "next_cursor_header(None) is empty")
    check(apiv2.next_cursor_header("") == {}, "next_cursor_header('') is empty")
    check(apiv2.next_cursor_header("abc123") == {"X-Next-Cursor": "abc123"}, "next_cursor_header sets X-Next-Cursor")
    check(apiv2.next_cursor_header(42) == {"X-Next-Cursor": "42"}, "next_cursor_header stringifies a non-str cursor")

    # ratelimit_headers: IETF family, clamped, reset = seconds to refill
    h = apiv2.ratelimit_headers(remaining=120, limit=120, rate_per_s=5)
    check(h == {"RateLimit-Limit": "120", "RateLimit-Remaining": "120", "RateLimit-Reset": "0"},
          f"full bucket resets to 0 ({h})")
    h = apiv2.ratelimit_headers(remaining=110, limit=120, rate_per_s=5)
    check(h["RateLimit-Reset"] == "2", f"10 token deficit at 5/s resets in 2 s ({h.get('RateLimit-Reset')})")
    h = apiv2.ratelimit_headers(remaining=119, limit=120, rate_per_s=5)
    check(h["RateLimit-Reset"] == "1", f"1 token deficit at 5/s rounds up to 1 s ({h.get('RateLimit-Reset')})")
    h = apiv2.ratelimit_headers(remaining=-3, limit=120, rate_per_s=5)
    check(h["RateLimit-Remaining"] == "0", "remaining is clamped to 0, never negative")
    h = apiv2.ratelimit_headers(remaining=500, limit=120, rate_per_s=5)
    check(h["RateLimit-Remaining"] == "120", "remaining is clamped to the limit")
    h = apiv2.ratelimit_headers(remaining=0, limit=120, rate_per_s=0)
    check(h["RateLimit-Reset"] == "0", "a zero rate resets to 0 rather than dividing by zero")
    check(apiv2.ratelimit_headers(remaining="x", limit=None, rate_per_s=5) == {}, "bad bucket numbers give no headers")

    # etag_for: deterministic, quoted, differs on different bodies, str and bytes agree
    e1 = apiv2.etag_for("hello")
    e2 = apiv2.etag_for(b"hello")
    e3 = apiv2.etag_for("world")
    check(e1 == e2, "etag_for is the same for str and equivalent bytes")
    check(e1 != e3, "etag_for differs for different bodies")
    check(e1.startswith('"') and e1.endswith('"'), f"etag is quoted ({e1})")
    check(apiv2.etag_for("hello") == e1, "etag_for is deterministic")

    # if_none_match: * matches, exact tag matches (weak compare), miss and empty do not
    check(apiv2.if_none_match("*", e1) is True, "If-None-Match * matches any etag")
    check(apiv2.if_none_match(e1, e1) is True, "If-None-Match with the same tag matches")
    check(apiv2.if_none_match('W/' + e1, e1) is True, "weak If-None-Match tag matches (weak comparison)")
    check(apiv2.if_none_match(e3, e1) is False, "a different tag does not match")
    check(apiv2.if_none_match("", e1) is False, "empty If-None-Match does not match")
    check(apiv2.if_none_match(None, e1) is False, "missing If-None-Match does not match")
    check(apiv2.if_none_match(e1, "") is False, "no etag means no 304")
    check(apiv2.if_none_match('"x", ' + e1 + ', "y"', e1) is True, "a tag inside a list matches")

    # list_headers convenience merge
    h = apiv2.list_headers(remaining=110, limit=120, rate_per_s=5, next_cursor="nc")
    check(h.get("X-Next-Cursor") == "nc" and h.get("RateLimit-Limit") == "120", f"list_headers merges both families ({h})")
    check(apiv2.list_headers(next_cursor=None) == {}, "list_headers with nothing is empty")
    check("RateLimit-Limit" not in apiv2.list_headers(next_cursor="nc"), "list_headers omits RateLimit when no bucket given")

    print(f"\n{'PASS' if not fails else 'FAIL'}: {len(fails)} failing check(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
