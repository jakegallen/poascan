"""Swap v2 reservation states for open v2 offers (docs/specs/emblem-build-proposal.md workstream 9 S11.3,
POASCAN_SWAP_V2, off by default).

Pure, in-process, no network and no database. Covers:
  * swapv2.intent_rows: a bare list, a wrapped list under each recognized key, an empty-list shadow, a non-list body.
  * swapv2.reservation_ttl_s: the intent's own ttl_s wins, else the chain fallback, else None on an unknown chain.
  * swapv2.holding_intent: the one holding row (reserved/broadcast/landed), newest by created, dead/other ignored.
  * swapv2.reservation_fields: reservation_state, reserved_until, reservation_take_path (held only, unknown -> null) and
    takeable (held -> false; free past the cutoff -> true; free inside the cutoff -> false; unknown chain/expiry -> absent).
  * api._apply_v2_reservation: open v2 rows get the fields; a v1 row and a non-open v2 row are untouched; the read is
    capped; an absent host hook or a None read leaves the row unchanged (so with the flag off /api/v1/swaps is byte-identical).
  * host.swap_v2_intents: returns None with the flag off (no upstream read), and rejects a bad offer id.

Run: python3 tools/swap_v2_reservation_test.py"""
import os
import sys

os.environ.setdefault("POASCAN_SEGMENTS", "1")
os.environ["POASCAN_INDEXER"] = "0"
os.environ.pop("POASCAN_SWAP_V2", None)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)

from poascan import swapv2 as V2
import poascan.swap.api  # noqa: F401  (the package re-exports api(); fetch the module from sys.modules)
A = sys.modules["poascan.swap.api"]
import poascan.swap.host as H

# ---------------- swapv2.intent_rows ----------------
check("intent_rows: bare list is its own rows", V2.intent_rows([{"state": "reserved"}]) == [{"state": "reserved"}])
check("intent_rows: wrapped under 'intents'", V2.intent_rows({"intents": [{"a": 1}]}) == [{"a": 1}])
check("intent_rows: wrapped under 'reservations'", V2.intent_rows({"reservations": [{"a": 1}]}) == [{"a": 1}])
check("intent_rows: empty earlier key does not shadow a later one", V2.intent_rows({"intents": [], "rows": [{"a": 1}]}) == [{"a": 1}])
check("intent_rows: non-list body reads []", V2.intent_rows("x") == [] and V2.intent_rows(None) == [] and V2.intent_rows(5) == [])
check("intent_rows: dict with no list key reads []", V2.intent_rows({"state": "reserved"}) == [])

# ---------------- swapv2.reservation_ttl_s ----------------
check("ttl: intent ttl_s wins", V2.reservation_ttl_s("solana", {"ttl_s": 120}) == 120)
check("ttl: fallback solana 900", V2.reservation_ttl_s("solana", {}) == 900)
check("ttl: fallback ethereum 3600", V2.reservation_ttl_s("ethereum", None) == 3600)
check("ttl: fallback base 3600", V2.reservation_ttl_s("base") == 3600)
check("ttl: unknown chain is None", V2.reservation_ttl_s("bitcoin", {}) is None)
check("ttl: bad ttl_s falls back", V2.reservation_ttl_s("solana", {"ttl_s": 0}) == 900 and V2.reservation_ttl_s("solana", {"ttl_s": True}) == 900 and V2.reservation_ttl_s("solana", {"ttl_s": "x"}) == 900)

# ---------------- swapv2.holding_intent ----------------
check("holding: none when empty", V2.holding_intent([]) is None)
check("holding: none when not a list", V2.holding_intent({"state": "reserved"}) is None)
check("holding: reserved holds", V2.holding_intent([{"state": "reserved", "ref": "r1"}])["ref"] == "r1")
check("holding: dead/other do not hold", V2.holding_intent([{"state": "dead"}, {"state": "expired"}]) is None)
check("holding: newest by created wins", V2.holding_intent([
    {"state": "reserved", "ref": "old", "created": 100},
    {"state": "landed", "ref": "new", "created": 200}])["ref"] == "new")
check("holding: non-dict rows ignored", V2.holding_intent([None, "x", {"state": "broadcast", "ref": "b"}])["ref"] == "b")

# ---------------- swapv2.reservation_fields ----------------
NOW = 1_000_000
# held, solana, intent ttl_s present
f = V2.reservation_fields([{"state": "reserved", "created": 999_000, "ttl_s": 900, "take_path": "self_custody"}], "solana", NOW + 10_000, NOW)
check("held: reservation_state reserved", f.get("reservation_state") == "reserved")
check("held: reserved_until = created + ttl", f.get("reserved_until") == 999_000 + 900)
check("held: take_path recognized", f.get("reservation_take_path") == "self_custody")
check("held: not takeable", f.get("takeable") is False)
# held but unknown take_path -> null, never breaks
f2 = V2.reservation_fields([{"state": "landed", "created": 999_000, "take_path": "node_v2_new"}], "ethereum", NOW + 999_999, NOW)
check("held: unknown take_path passes through as null", "reservation_take_path" in f2 and f2["reservation_take_path"] is None)
check("held eth: reserved_until uses 3600 fallback", f2.get("reserved_until") == 999_000 + 3600)
check("held: not takeable regardless of far expiry", f2.get("takeable") is False)
# held but no created -> no reserved_until, still not takeable
f3 = V2.reservation_fields([{"state": "broadcast"}], "solana", NOW + 10_000, NOW)
check("held no created: no reserved_until", "reserved_until" not in f3)
check("held no created: still not takeable", f3.get("takeable") is False)
# free, past the cutoff -> takeable true, no reservation_* fields
f4 = V2.reservation_fields([{"state": "dead"}], "solana", NOW + 1000, NOW)   # 1000 s > 900 cutoff
check("free past cutoff: takeable true", f4.get("takeable") is True)
check("free: no reservation_state", "reservation_state" not in f4 and "reserved_until" not in f4 and "reservation_take_path" not in f4)
# free, inside the cutoff -> not takeable
f5 = V2.reservation_fields([], "solana", NOW + 500, NOW)   # 500 s < 900 cutoff
check("free inside cutoff: not takeable", f5.get("takeable") is False)
f6 = V2.reservation_fields([], "ethereum", NOW + 1800, NOW)   # 1800 s < 3600 cutoff
check("free inside eth cutoff: not takeable", f6.get("takeable") is False)
# unknown chain or missing expiry -> takeable absent (free), never guessed
f7 = V2.reservation_fields([], "bitcoin", NOW + 10_000, NOW)
check("free unknown chain: takeable absent", "takeable" not in f7)
f8 = V2.reservation_fields([], "solana", None, NOW)
check("free no expiry: takeable absent", "takeable" not in f8)

# ---------------- api._apply_v2_reservation ----------------
INTENTS = {
    "openv2a": [{"state": "reserved", "created": 999_000, "ttl_s": 300, "take_path": "hosted"}],
    "openv2b": [{"state": "dead"}],   # free
}
def fake_intents(oid):
    return INTENTS.get(oid)   # None for ids not in the map (a failed/absent read)

_orig_get = getattr(H, "swap_v2_intents", None)
_orig_fields = getattr(H, "swap_v2_reservation_fields", None)
H.swap_v2_intents = fake_intents
# swap_v2_reservation_fields is the real pure helper; keep it as the host already provides it

def row(**kw):
    base = dict(status="open", version=2, chain="solana", expires_ts=NOW + 10_000)
    base.update(kw); return base

r_held = row(offer_id="openv2a")
r_free = row(offer_id="openv2b", expires_ts=NOW + 1000)
r_noread = row(offer_id="missing")                 # fake_intents returns None -> row untouched
r_v1 = row(offer_id="v1off", version=1)            # v1: never read
r_closed = row(offer_id="filledv2", status="filled")  # not open: never read
rows = [r_held, r_free, r_noread, r_v1, r_closed]
try:
    A._apply_v2_reservation(rows, now=NOW)
    check("open v2 held: reservation_state set", r_held.get("reservation_state") == "reserved")
    check("open v2 held: reserved_until set", r_held.get("reserved_until") == 999_000 + 300)
    check("open v2 held: take_path hosted", r_held.get("reservation_take_path") == "hosted")
    check("open v2 held: not takeable", r_held.get("takeable") is False)
    check("open v2 free: takeable true", r_free.get("takeable") is True and "reservation_state" not in r_free)
    check("open v2 no read: untouched", "takeable" not in r_noread and "reservation_state" not in r_noread)
    check("v1 row untouched", "takeable" not in r_v1 and "reservation_state" not in r_v1)
    check("non-open v2 row untouched", "takeable" not in r_closed and "reservation_state" not in r_closed)

    # cap: with the reads capped at 2, only the first two open v2 rows are read
    A.V2_INTENTS_MAX = 2
    big = [row(offer_id="openv2a"), row(offer_id="openv2a"), row(offer_id="openv2a")]
    A._apply_v2_reservation(big, now=NOW)
    check("cap honoured: third open v2 row not read", "reservation_state" in big[0] and "reservation_state" in big[1] and "reservation_state" not in big[2])
    A.V2_INTENTS_MAX = 25

    # NTH: POASCAN_V2_RESERVE_BUDGET_S stops starting new reads past a wall-clock budget; the first open v2 row is always read
    _rt = A.time.monotonic
    try:
        os.environ.pop("POASCAN_V2_RESERVE_BUDGET_S", None)   # budget off (default): all open v2 rows read, up to the cap
        trio = [row(offer_id="openv2a"), row(offer_id="openv2a"), row(offer_id="openv2a")]
        A._apply_v2_reservation(trio, now=NOW)
        check("budget off: all open v2 rows read", all("reservation_state" in r for r in trio))
        os.environ["POASCAN_V2_RESERVE_BUDGET_S"] = "1.0"   # budget on, clock jumps past it right after the first read
        ticks = iter([0.0, 1.5, 2.0, 2.5])
        A.time.monotonic = lambda: next(ticks)
        trio2 = [row(offer_id="openv2a"), row(offer_id="openv2a"), row(offer_id="openv2a")]
        A._apply_v2_reservation(trio2, now=NOW)
        check("budget on: first row always read", "reservation_state" in trio2[0])
        check("budget on: later rows skipped past the budget", "reservation_state" not in trio2[1] and "reservation_state" not in trio2[2])
    finally:
        A.time.monotonic = _rt
        os.environ.pop("POASCAN_V2_RESERVE_BUDGET_S", None)

    # absent host hook: no fields, no error
    H.swap_v2_intents = None
    r_x = row(offer_id="openv2a")
    A._apply_v2_reservation([r_x], now=NOW)
    check("absent host hook: row untouched", "takeable" not in r_x and "reservation_state" not in r_x)
finally:
    if _orig_get is not None: H.swap_v2_intents = _orig_get
    else:
        try: del H.swap_v2_intents
        except AttributeError: pass

# ---------------- host.swap_v2_intents guards ----------------
os.environ.pop("POASCAN_SWAP_V2", None)
check("flag off: swap_v2_intents returns None (no upstream read)", (_orig_get or H.swap_v2_intents)("a" * 64) is None)
os.environ["POASCAN_SWAP_V2"] = "1"
try:
    check("bad offer id rejected without a read", (_orig_get or H.swap_v2_intents)("../etc/passwd") is None)
finally:
    os.environ.pop("POASCAN_SWAP_V2", None)
    if _orig_fields is not None: H.swap_v2_reservation_fields = _orig_fields

print(("FAIL %d" % len(fails)) if fails else "ALL OK")
sys.exit(1 if fails else 0)
