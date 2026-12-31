"""Swap v2 (attested release) read helpers (proposal workstream 9, POASCAN_SWAP_V2, off by default).

Pure, read-only building blocks for recognizing minepoa's attested swap v2 and computing its deadlines from
/api/params. Nothing here reads the database, calls minepoa or touches the public surface: it is wired into the swap
indexer and /api/v1/swaps behind POASCAN_SWAP_V2. With the flag off every helper is an identity pass through, so the
146 OpenAPI paths and 63 MCP tools and the /api/health and /api/protocol bodies are unchanged.

Live contract (minepoa v0.158.3-winb, swap_v2_from_ts 1797024600):
  * An offer is v2 when its swap-offer tx body carries "v": 2 and "release": "attested", for native SOL on solana or
    native ETH on ethereum or base only. /api/swaps rows carry no v and no release label, so detection reads the body.
  * Release needs external_final_k (3) distinct external-final attesters (neither maker nor taker), through
    attest-batch entries that are external-final. A loose {"kind": "att"} attestation never counts for v2.
  * Deadlines come from /api/params: fill by expires + settle_grace; attest by that + attest_window (D); a dead fill
    (fewer than k qualifying attestations by D) refunds to the maker after D + att_skew.
"""
import json
import math
import os
import re as _re


def swap_v2_on():
    """POASCAN_SWAP_V2 on. Off by default keeps /api/v1/swaps byte-identical and adds no version or release_mode field.

    Spec rule 3: a flag is on only for the exact strings "1" or "true" (no strip, no case fold), so "disabled",
    "flase", "True ", "2", "on" and every other value read off."""
    return os.environ.get("POASCAN_SWAP_V2", "0") in ("1", "true")


def round8_on():
    """WS27 (swap v2 Round 8 fixes): POASCAN_SWAP_V2_ROUND8_FIXES on AND POASCAN_SWAP_V2 on. Off by default keeps every
    response byte-identical (headers, taker/fill/takes, timeline, list membership). Same exact-string rule as
    swap_v2_on, and gated under swap_v2_on so the Round 8 display/caching fixes only apply where v2 itself is on."""
    return swap_v2_on() and os.environ.get("POASCAN_SWAP_V2_ROUND8_FIXES", "0") in ("1", "true")


def round9_on():
    """WS28 (swap v2 Round 9 fixes): POASCAN_SWAP_V2_ROUND9_FIXES on AND POASCAN_SWAP_V2 on. Off by default keeps every
    response byte-identical to d6cb5286 (list order, taker_credit, headers, 503s). Same exact-string rule as
    swap_v2_on, gated under swap_v2_on. Independent of round8_on, but items A and C touch Round 8 code, so Round 8
    behavior stays intact when both are on."""
    return swap_v2_on() and os.environ.get("POASCAN_SWAP_V2_ROUND9_FIXES", "0") in ("1", "true")


def round10_on():
    """WS29 (swap v2 Round 10 fixes): POASCAN_SWAP_V2_ROUND10_FIXES on AND POASCAN_SWAP_V2 on. Off by default keeps every
    response byte-identical to 5950071d (status fields, list bodies, headers, 503s, the /swaps HTML and /api/chains).
    Same exact-string rule as swap_v2_on, gated under swap_v2_on. Independent of round8_on and round9_on, but items touch
    their code, so Round 8 and Round 9 behavior stays intact when all are on (they are on in prod)."""
    return swap_v2_on() and os.environ.get("POASCAN_SWAP_V2_ROUND10_FIXES", "0") in ("1", "true")


def round11_on():
    """WS31 (swap v2 Round 11 fixes and SDK version notice): POASCAN_SWAP_V2_ROUND11_FIXES on AND POASCAN_SWAP_V2 on. Off
    by default keeps every response byte-identical to 8864e027 (price and cap, headers, 503s, the /swaps HTML and the
    status fields). Same exact-string rule as swap_v2_on, gated under swap_v2_on. Independent of round8_on, round9_on and
    round10_on, but items touch their code, so Round 8, Round 9 and Round 10 behavior stays intact when all are on (they
    are on in prod)."""
    return swap_v2_on() and os.environ.get("POASCAN_SWAP_V2_ROUND11_FIXES", "0") in ("1", "true")


def round12_on():
    """WS33 (swap v2 Round 12 fixes and SDK 0.10.1): POASCAN_SWAP_V2_ROUND12_FIXES on AND POASCAN_SWAP_V2 on. Off by
    default keeps every server response byte-identical to 639fd3e6 (status fields, headers, the SDK 426 behavior, detail
    bodies and last_trade). Same exact-string rule as swap_v2_on, gated under swap_v2_on. Independent of round8_on
    through round11_on, but items touch their code, so Rounds 8, 9, 10 and 11 behavior stays intact when all are on
    (they are on in prod). Covers every server and API change in Round 12 items 3 and 4; the SDK items 1 and 2 are
    client-side and ship in 0.10.1 regardless of this flag."""
    return swap_v2_on() and os.environ.get("POASCAN_SWAP_V2_ROUND12_FIXES", "0") in ("1", "true")


def hardening_on():
    """WS34 (pre-mainnet hardening and SDK 0.10.2): POASCAN_PRE_MAINNET_HARDENING on. UNLIKE the Round flags it is NOT
    gated under POASCAN_SWAP_V2, because items 1, 5 and 9 cover site-wide pages (the /tx and /address negative cache),
    the /swaps HTML pin and boot warm-up, not just the swap v2 surface. On ONLY for the exact string "1" (no strip, no
    case fold, and NOT "true"): "true", "0", "2", "on" and unset all read off. Off by default, so every server response,
    header, status code, cache entry and boot order is byte-identical to 405cd558. Covers every server and API change
    (items 1, 2, 3, 5, 6, 8 and 9); the SDK changes (items 4 and 7) are client-side and ship in 0.10.2 regardless."""
    return os.environ.get("POASCAN_PRE_MAINNET_HARDENING", "0") == "1"


def r15_mm_on():
    """WS35 (Round 15 autonomous-market-maker and fill-indexing follow-ups, SDK 0.10.3): POASCAN_R15_MM_AND_INDEXING on.
    Like the hardening flag it is NOT gated under POASCAN_SWAP_V2 (item 2 covers the site-wide /tx and /address negative
    cache). On ONLY for the exact string "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset
    all read off. Off by default, so every server response, header, status code, cache entry and boot order is
    byte-identical to 87447980. Covers every server and API change (items 1, 2, 3 server side and 5, plus Addendum 1 A,
    B and C); the SDK changes (item 3 helper, item 4 and all of Addendum 2) are client-side and ship in 0.10.3
    regardless of this flag."""
    return os.environ.get("POASCAN_R15_MM_AND_INDEXING", "0") == "1"


def r16_fixes_on():
    """WS36 (Round 16 fill-indexing, negative-cache and balance fixes, SDK 0.10.4): POASCAN_WS36_R16_FIXES on. Like the
    hardening and WS35 flags it is NOT gated under POASCAN_SWAP_V2 (items 3 and 4 cover the site-wide /tx and /address
    negative cache and the address balance). On ONLY for the exact string "1" (no strip, no case fold, and NOT "true"):
    "true", "0", "2", "on" and unset all read off. Off by default, so every server response, header, status code, cache
    entry and boot order is byte-identical to 708afa43. It assumes the WS35 flag POASCAN_R15_MM_AND_INDEXING is on, as it
    is live. Covers every server and API change (items 2, 3 and 4 server side, plus the SDK 0.10.4 advertisement); the
    SDK code itself ships in 0.10.4 under item 1 regardless of this flag."""
    return os.environ.get("POASCAN_WS36_R16_FIXES", "0") == "1"


def r16_item2_fills_on():
    """WS36 Addendum 1 (Item 2 Part 2, monotonic swap-fill projection and node-fill durability): POASCAN_WS36_R16_ITEM2_FILLS
    on. Like the WS36 flag it is NOT gated under POASCAN_SWAP_V2 (the projection and the durable evidence cover every swap
    read path). On ONLY for the exact string "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset
    all read off. Off by default, so every server response, header, status code, cache entry and boot order is byte-identical
    to origin/main (the additive swap_node_fills table is ensured on boot but stays empty and is never read when off). It
    assumes the WS35 and WS36 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS36_R16_ITEM2_FILLS", "0") == "1"


def r17_fixes_on():
    """WS37 (Round 17 balance-freshness, latency, fill-label, tx-404, filter and status fixes): POASCAN_WS37_R17_FIXES
    on. Like the WS35 and WS36 flags it is NOT gated under POASCAN_SWAP_V2 (the balance freshness, negative tx cache and
    status fields cover every read path). On ONLY for the exact string "1" (no strip, no case fold, and NOT "true"):
    "true", "0", "2", "on" and unset all read off. Off by default, so every server response, header, status code, cache
    entry and boot order is byte-identical to origin/main 8fe804c1 (any additive table is ensured on boot but stays empty
    and is never read when off). It assumes the WS35, WS36 and WS36 Addendum 1 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS37_R17_FIXES", "0") == "1"


def ws38_r18_fixes_on():
    """WS38 (Round 18 balance-freshness, latency/timeout, fill-projection and open-swap-filter fixes): POASCAN_WS38_R18_FIXES
    on. Like the WS35, WS36 and WS37 flags it is NOT gated under POASCAN_SWAP_V2 (the balance watermark, the non-blocking
    lists and the asset/side filters cover every read path). On ONLY for the exact string "1" (no strip, no case fold, and
    NOT "true"): "true", "0", "2", "on" and unset all read off. Off by default, so every server response, header, status
    code, cache entry and boot order is byte-identical to origin/main 816b8dd6 (the per-address balance watermark map stays
    empty and is never read when off). It assumes the WS35, WS36, WS36 Addendum 1 and WS37 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS38_R18_FIXES", "0") == "1"


def ws41_restart_swaps_on():
    """WS41 (swaps reads serve promptly after a restart): POASCAN_WS41_RESTART_SWAPS on. Like the WS35, WS36, WS37 and
    WS38 flags it is NOT gated under POASCAN_SWAP_V2 (the list pregate, the prebuilt full-list snapshot, the boot warm, the
    local-facts status and the cold page budget cover every read path). On ONLY for the exact string "1" (no strip, no case
    fold, and NOT "true"): "true", "0", "2", "on" and unset all read off. Off by default, so every server response, header,
    status code, cache entry and boot order is byte-identical to origin/main (the prebuilt snapshot stays empty and is never
    read, and the new boot phase is absent). It assumes the WS35, WS36, WS36 Addendum 1, WS37 and WS38 flags are on, as they
    are live."""
    return os.environ.get("POASCAN_WS41_RESTART_SWAPS", "0") == "1"


def ws43_swaps_freshness_on():
    """WS43 (keep the WS41 swaps snapshot current under load): POASCAN_WS43_SWAPS_FRESHNESS on. Like the WS35..WS41 flags
    it is NOT gated under POASCAN_SWAP_V2. On ONLY for the exact string "1" (no strip, no case fold, and NOT "true"):
    "true", "0", "2", "on" and unset all read off. This flag only ever takes effect WHEN POASCAN_WS41_RESTART_SWAPS is
    also on (the WS43 freshness work lives entirely inside the WS41 restart-swaps serving path); _ws43() in swap/api.py
    enforces that pairing. Off by default, so every server response, header, status code, cache entry and boot order is
    byte-identical to origin/main (the honest-freshness build, the serve-time last_open_seen overlay, the store fallback
    and the background refresh retry are all absent). It assumes the WS35..WS41 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS43_SWAPS_FRESHNESS", "0") == "1"


def ws44_enriched_rebuild_on():
    """WS44 (let the WS43 enriched swaps rebuild complete under live load): POASCAN_WS44_ENRICHED_REBUILD on. Like the
    WS35..WS43 flags it is NOT gated under POASCAN_SWAP_V2. On ONLY for the exact string "1" (no strip, no case fold, and
    NOT "true"): "true", "0", "2", "on" and unset all read off. This flag only ever takes effect WHEN BOTH
    POASCAN_WS41_RESTART_SWAPS and POASCAN_WS43_SWAPS_FRESHNESS are also on (the WS44 work lives entirely inside the WS43
    freshness path); _ws44() in swap/api.py enforces that pairing. Off by default, so every server response, header,
    status code, cache entry and boot order is byte-identical to origin/main (the light once-per-build epoch index, the
    shared-build page path, the upstream budget, the honest follow-up refresh and the ws44 counters are all absent). It
    assumes the WS35..WS43 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS44_ENRICHED_REBUILD", "0") == "1"


def ws45_reservation_checks_on():
    """WS45 (move the v2 reservation checks OUT of the swaps rebuild): POASCAN_WS45_RESERVATION_CHECKS on. Like the
    WS35..WS44 flags it is NOT gated under POASCAN_SWAP_V2. On ONLY for the exact string "1" (no strip, no case fold, and
    NOT "true"): "true", "0", "2", "on" and unset all read off. This flag only ever takes effect WHEN ALL of
    POASCAN_WS41_RESTART_SWAPS, POASCAN_WS43_SWAPS_FRESHNESS and POASCAN_WS44_ENRICHED_REBUILD are also on (the WS45 work
    lives entirely inside the WS44 enriched-rebuild path); _ws45() in swap/api.py enforces that pairing. Off by default,
    so every server response, header, status code, cache entry, thread count and boot order is byte-identical to
    origin/main (the decoupled rebuild, the dedicated reservation refresher threads, the serve-time reservation overlay
    and the /api/v1/swaps/diagnostics route are all absent). It assumes the WS35..WS44 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS45_RESERVATION_CHECKS", "0") == "1"


def ws46_missing_v2_fills_on():
    """WS46 (catch v2 fills before expiry and recover the ones stored as expired): POASCAN_WS46_MISSING_V2_FILLS on. On
    ONLY for the exact string "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset all read
    off. Unlike the pure round flags, WS46 IS gated under POASCAN_SWAP_V2 AND under POASCAN_WS37_R17_FIXES or
    POASCAN_WS36_R16_ITEM2_FILLS (the durable swap_node_fills projection WS46 writes to): with any of those off the flag
    reads off and every candidate selection, write, response, header, status code, cache entry, thread count and boot
    order is byte-identical to origin/main (the additive swap_ws46_checks table is created LAZILY only when WS46 is on, so
    with the flag off it never exists). Item 1 additionally needs POASCAN_SWAP_V2_ROUND12_FIXES and item 4 additionally
    needs POASCAN_SWAP_RECOVERY; each of those per-item prerequisites is checked at its own call site, so a part whose
    prerequisite is off keeps its existing behavior. It assumes the WS35..WS45 flags are on, as they are live."""
    if os.environ.get("POASCAN_WS46_MISSING_V2_FILLS", "0") != "1":
        return False
    if not swap_v2_on():
        return False
    return r17_fixes_on() or r16_item2_fills_on()


def ws47_retire_v1_swaps_on():
    """WS47 (retire and archive v1 swaps, serve v2 only): POASCAN_WS47_RETIRE_V1_SWAPS on. On ONLY for the exact string
    "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset all read off. It is EFFECTIVE only with
    POASCAN_SWAP_V2 on (the prerequisite): with POASCAN_SWAP_V2 off the flag reads off and every response, header, status
    code, cache entry, thread count and boot order is byte-identical to origin/main (the durable swap_offer_versions and
    swap_version_probe tables are created LAZILY only when WS47 is on, so with the flag off they never exist). Unknown is
    never archived; only a durable-confirmed version 1 is."""
    if os.environ.get("POASCAN_WS47_RETIRE_V1_SWAPS", "0") != "1":
        return False
    return swap_v2_on()


def ws49_fallback_taker_credit_on():
    """WS49 (keep taker credit on stored-copy fallbacks): POASCAN_WS49_FALLBACK_TAKER_CREDIT on. On ONLY for the exact
    string "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset all read off. It is EFFECTIVE
    only with POASCAN_SWAP_V2 on (the prerequisite): with POASCAN_SWAP_V2 off the flag reads off and every response,
    header, status code, cache entry, thread count and boot order is byte-identical to origin/main (no stored-copy
    fallback computes settlement, no field is added and no read is added). WS49 does NOT require WS48 and WS48 does NOT
    require WS49; the two share the swap API area but gate independently. It assumes the WS35..WS47 flags are on, as they
    are live."""
    if os.environ.get("POASCAN_WS49_FALLBACK_TAKER_CREDIT", "0") != "1":
        return False
    return swap_v2_on()


def ws50_tx_local_fallback_on():
    """WS50 (serve tx lookups from the local index when upstream is paused): POASCAN_WS50_TX_LOCAL_FALLBACK on. On ONLY
    for the exact string "1" (no strip, no case fold, and NOT "true"): "true", "0", "2", "on" and unset all read off.
    Unlike the swap-gated flags, WS50 is NOT gated under POASCAN_SWAP_V2: it applies to EVERY tx type (the local tx
    fallback and the not-yet-indexed response cover every tx lookup), and the swap-specific fields it may add still
    follow the swap flags at their own call sites. WS50 works with WS49 on or off and does NOT require WS48. Off by
    default, so every server response, header, status code, cache entry, ETag, thread count, boot order and page HTML is
    byte-identical to origin/main (the local fallback never fires, no field is added, no reverse index is built, and the
    page/API keep their existing paused behavior). It assumes the WS35..WS47 and WS49 flags are on, as they are live."""
    return os.environ.get("POASCAN_WS50_TX_LOCAL_FALLBACK", "0") == "1"


def ws47_classify(offer_body, fill_body=None, has_node_fill=False, intents_seen=False, v2_seen=False):
    """WS47 item 1 (pure, LOCAL evidence only): the durable version classification for one offer as (version, source) or
    (None, None) when it cannot be settled yet (unknown). CONFIRM v2 on ANY positive v2 signal: a clear v2 offer body
    (detect_version == 2); a thin or missing offer body upgraded by a v2 swap-fill body or a v2 intent read
    (detect_version_fallback); durable WS46 node-fill evidence on a thin/missing body; or the offer already remembered v2
    in this process (v2_seen). CONFIRM v1 ONLY when the offer's OWN body is present and NOT thin, detect_version reads 1,
    the body carries NO v2 marker (never confirm v1 for a body with v == 2 or release == "attested", e.g. a non-native
    pair or an attested body), and there is NO v2 evidence. Everything else is unknown (None); a missing body, a thin
    body, a failed read or a mere served version 1 is NOT a v1 confirmation. v2 is positive evidence and wins over a v1
    body (sticky). Pure, read-only."""
    v, _ = detect_version(offer_body)
    if v == 2:
        return (2, "offer_body")
    if is_thin_offer_body(offer_body):
        if detect_version_fallback(offer_body, fill_body, intents_seen)[0] == 2:
            return (2, "fill_body")
        if has_node_fill:
            return (2, "node_fill")
        if v2_seen:
            return (2, "v2_seen")
        return (None, None)   # thin or missing body, no v2 signal: unknown, NOT v1
    if isinstance(offer_body, dict) and (offer_body.get("v") == 2 or offer_body.get("release") == "attested"):
        return (None, None)   # a v2 marker on a non-native pair, or attested without a clear v2: never confirm v1
    if v2_seen:
        return (2, "v2_seen")   # a non-thin v1 body but independently confirmed v2: v2 wins (sticky)
    return (1, "offer_body")


def epoch_close_resolver(close_triples, cur_len, cur_last, epochs_closed, seen):
    """WS44 item 1 (pure, no DB and no upstream read): build a once-per-build resolver ts -> network epoch from the close
    archive, reproducing host_poascan.epoch_of_ts EXACTLY without touching _heavy / _bg_heavy / _epoch_rows_build.
    close_triples are (close_ts, g, epoch) across every segment, where g is the lifetime close number (segments.gkey) used
    only as the stable tiebreak so equal close seconds sort as epoch_rows_all sorts them. cur_len / cur_last are the
    current segment's close count and last epoch; epochs_closed is status.epochs_closed; seen is min(status.as_of,
    status read ts). The resolver: sorted (close_ts, g), bisect_right on close_ts, the epoch at that index (never 0 for a
    genesis/cut close -> None), and after the newest close the current OPEN epoch (cur_last + 1) only when
    epochs_closed == cur_len and seen >= ts, else None. A falsy ts or an empty archive is None."""
    import bisect
    triples = sorted(close_triples, key=lambda x: (x[0], x[1]))
    closes = [t[0] for t in triples]
    epochs = [t[2] for t in triples]
    def resolve(ts):
        if not ts:
            return None
        if not closes:
            return None
        k = bisect.bisect_right(closes, int(ts))
        if k < len(closes):
            ep = int(epochs[k])
            return ep if ep else None   # never 0: a genesis/cut close is not a fill epoch
        if cur_len == 0 or cur_last is None:
            return None
        return int(cur_last) + 1 if epochs_closed == cur_len and seen >= ts else None
    return resolve


# ---------------- WS31 item 3a: SDK/CLI version notice (the ONE place the version constants live) ----------------
# POASwap does not publish these live, so POAScan owns them. sdk_min_supported is the currently published SDK (0.9.4)
# so today's installs are never refused; sdk_latest is the version this PR ships (0.10.0). POAScan ships no separate CLI,
# so cli_latest / cli_min_supported equal the SDK values. Both the status-body fields and the HTTP 426 gate read these.
SDK_LATEST = "0.10.0"
SDK_MIN_SUPPORTED = "0.9.4"
# WS33 (Round 12): the SDK version this PR ships. The server advertises it (status sdk_latest and X-POA-SDK-Latest) ONLY
# with the Round 12 flag on; off, the advertised latest stays SDK_LATEST so the status body is byte-identical to
# 639fd3e6. The poascan-sdk 426 body is unchanged either way (it still names SDK_LATEST / SDK_MIN_SUPPORTED).
SDK_LATEST_R12 = "0.10.1"
# WS34 (pre-mainnet hardening): the SDK version this PR ships. The server advertises it (status sdk_latest, the 426 body
# latest and X-POA-SDK-Latest) ONLY with the hardening flag on; off, the advertised latest stays SDK_LATEST_R12 (0.10.1)
# with Round 12 on or SDK_LATEST (0.10.0) otherwise, byte-identical to 405cd558.
SDK_LATEST_R34 = "0.10.2"
# WS35 (Round 15 market-maker and fill indexing): the SDK version this PR ships. The server advertises it (status
# sdk_latest and X-POA-SDK-Latest) ONLY with the WS35 flag on; off, the advertised latest stays SDK_LATEST_R34 (0.10.2),
# byte-identical to 87447980.
SDK_LATEST_R35 = "0.10.3"
# WS36 (Round 16 fill-indexing, negative-cache and balance fixes): the SDK version this PR advertises. The server
# advertises it (status sdk_latest and X-POA-SDK-Latest) ONLY with the WS36 flag on; off, the advertised latest stays
# SDK_LATEST_R35 (0.10.3) with WS35 on, byte-identical to 708afa43. The SDK 0.10.4 code itself shipped under item 1 PR 424
# regardless of this flag; this constant only controls what the server advertises as latest.
SDK_LATEST_R36 = "0.10.4"
# WS40 (Round 20): the SDK version the server advertises once the live WS38 flag POASCAN_WS38_R18_FIXES is on. SDK 0.10.5
# shipped without an advertisement bump and SDK 0.10.6 shipped in PR 434; this constant moves the advertised latest to
# 0.10.6 (status sdk_latest, embedded quote status, X-POA-SDK-Latest and the 426 body) ONLY with WS38 on. With WS38 off,
# every older flag combination keeps its current value (0.10.4, 0.10.3, 0.10.2, 0.10.1 or 0.10.0), byte-identical to the
# base. No SDK code or version changes here; this only controls what the server advertises as latest.
# SDK 0.10.7 (documentation-only release) updates the advertised latest; the minimum stays 0.9.4.
SDK_LATEST_R40 = "0.10.7"


def sdk_latest_for(round12=False, hardening=False, r15=False, r16=False, r38=False):
    """The SDK latest version the SERVER advertises: SDK_LATEST_R40 with the WS38 flag on (WS40), else SDK_LATEST_R36
    with the WS36 flag on (WS36), else SDK_LATEST_R35 with the WS35 flag on (WS35), else SDK_LATEST_R34 with the
    hardening flag on (WS34), else SDK_LATEST_R12 with the Round 12 flag on, else SDK_LATEST. Pure."""
    if r38:
        return SDK_LATEST_R40
    if r16:
        return SDK_LATEST_R36
    if r15:
        return SDK_LATEST_R35
    if hardening:
        return SDK_LATEST_R34
    return SDK_LATEST_R12 if round12 else SDK_LATEST


_SEMVER_RX = _re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.\-]+))?(?:\+[0-9A-Za-z.\-]+)?$")
# A poascan-sdk/<ver> token in a User-Agent. Several tokens: the first VALID one wins. The raw UA is never echoed.
_SDK_UA_RX = _re.compile(r"poascan-sdk/([0-9A-Za-z.\-+]+)")
# WS33 (Round 12) item 4b: a join-with-anything/<ver> token in a User-Agent. First VALID one wins. The raw UA is never
# echoed; only the matched version is read (and never returned in a 426 body).
_CLI_UA_RX = _re.compile(r"join-with-anything/([0-9A-Za-z.\-+]+)")
# WS34 item 6: case-insensitive variants. With the hardening flag on the UA product token is matched IGNORECASE, so an
# upper-case product token (JOIN-WITH-ANYTHING/0.9.0, POASCAN-SDK/0.9.3) no longer skips the 426 gate. The version group
# is unchanged; the raw UA is still never echoed.
_SDK_UA_RX_CI = _re.compile(r"poascan-sdk/([0-9A-Za-z.\-+]+)", _re.IGNORECASE)
_CLI_UA_RX_CI = _re.compile(r"join-with-anything/([0-9A-Za-z.\-+]+)", _re.IGNORECASE)


def parse_semver(v):
    """(major, minor, patch, prerelease) for a valid semver string, else None. prerelease is None for a release, else a
    tuple of its dot identifiers (an all-digit identifier as an int for numeric ordering, else the string). Build
    metadata (+...) is ignored. A non-string, or anything not major.minor.patch[-pre][+build], reads None. Pure."""
    if not isinstance(v, str):
        return None
    m = _SEMVER_RX.match(v.strip())
    if not m:
        return None
    major, minor, patch, pre = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    if pre is None:
        return (major, minor, patch, None)
    ids = tuple(int(p) if p.isdigit() else p for p in pre.split("."))
    return (major, minor, patch, ids)


def _pre_cmp(a, b):
    """Compare two prerelease identifier tuples per semver (None means a release, which outranks any prerelease).
    Returns -1, 0 or 1. Numeric identifiers compare as ints and are lower than alphanumeric; a longer identifier list
    outranks a shorter one when all earlier fields are equal."""
    if a is None and b is None:
        return 0
    if a is None:
        return 1          # a release is greater than a prerelease of the same core
    if b is None:
        return -1
    for x, y in zip(a, b):
        xn, yn = isinstance(x, int), isinstance(y, int)
        if xn and yn:
            if x != y:
                return -1 if x < y else 1
        elif xn != yn:
            return -1 if xn else 1   # numeric identifiers have lower precedence than alphanumeric
        else:
            if x != y:
                return -1 if x < y else 1
    if len(a) != len(b):
        return -1 if len(a) < len(b) else 1
    return 0


def semver_cmp(a, b):
    """Compare two semver strings: -1 (a < b), 0 (equal), 1 (a > b), or None when either is not valid semver. A
    pre-release of a version is below the same version with no pre-release (1.0.0-rc.1 < 1.0.0). Pure."""
    pa, pb = parse_semver(a), parse_semver(b)
    if pa is None or pb is None:
        return None
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    return _pre_cmp(pa[3], pb[3])


def _valid_semver(v):
    return parse_semver(v) is not None


def sdk_version_fields(flag=None, round12=False, hardening=False, r15=False, r16=False, r38=False):
    """WS31 item 3a / WS33 item 4a: the four top-level SDK/CLI version-notice fields for the status routes: sdk_latest,
    sdk_min_supported, cli_latest, cli_min_supported.

    sdk_latest / sdk_min_supported: the POAScan constants (POASwap does not publish these live; a future POASwap flag
    dict carrying them as VALID semver passes through). With the Round 12 flag on sdk_latest defaults to SDK_LATEST_R12
    (0.10.1); off it stays SDK_LATEST (0.10.0), byte-identical to 639fd3e6. sdk_min_supported stays 0.9.4.

    cli_latest / cli_min_supported: with Round 12 OFF they MIRROR the SDK values (WS31: POAScan ships no separate CLI),
    unchanged. With Round 12 ON they come from POASwap's passthrough (the flag dict) when each is VALID semver, else
    null; they NEVER mirror sdk_latest / sdk_min_supported. Pure, read-only.

    WS34 item 6: with the hardening flag on sdk_latest advertises SDK_LATEST_R34 (0.10.2); off it is unchanged from WS33.
    sdk_min_supported stays 0.9.4; the cli fields are unchanged by the hardening flag.

    WS35: with the WS35 flag on sdk_latest advertises SDK_LATEST_R35 (0.10.3); off it is unchanged from WS34. The cli
    fields are unchanged by the WS35 flag.

    WS36: with the WS36 flag on sdk_latest advertises SDK_LATEST_R36 (0.10.4); off it is unchanged from WS35. The cli
    fields are unchanged by the WS36 flag.

    WS40: with the WS38 flag on (r38) sdk_latest advertises SDK_LATEST_R40 (0.10.6); off it is unchanged from WS36. With
    r38 on the POASwap passthrough can only RAISE sdk_latest, never lower it: a valid flag["sdk_latest"] replaces the
    constant only when it is strictly newer by semver precedence (a 0.10.6 prerelease is older, so it does not), and the
    passthrough flag["sdk_min_supported"] is ignored so sdk_min_supported stays SDK_MIN_SUPPORTED (0.9.4). With r38 off
    the passthrough behaves exactly as before. The cli fields are unchanged by the WS38 flag."""
    latest, minsup = sdk_latest_for(round12, hardening, r15, r16, r38), SDK_MIN_SUPPORTED
    if isinstance(flag, dict):
        if r38:
            ps = flag.get("sdk_latest")
            if _valid_semver(ps) and (semver_cmp(ps, latest) or 0) > 0:
                latest = ps
        else:
            if _valid_semver(flag.get("sdk_latest")):
                latest = flag.get("sdk_latest")
            if _valid_semver(flag.get("sdk_min_supported")):
                minsup = flag.get("sdk_min_supported")
    if not round12:
        return dict(sdk_latest=latest, sdk_min_supported=minsup, cli_latest=latest, cli_min_supported=minsup)
    # WS34 Addendum 1 D: the cli fields follow POASwap's passthrough, with the optional POASCAN_CLI_* env overrides when
    # the hardening flag is on (never below the passthrough for latest, never above the latest for min).
    cli_latest, cli_min = cli_versions_for(flag, hardening)
    return dict(sdk_latest=latest, sdk_min_supported=minsup, cli_latest=cli_latest, cli_min_supported=cli_min)


def cli_versions_for(flag=None, hardening=False):
    """WS34 Addendum 1 D: the advertised (cli_latest, cli_min_supported). The base is POASwap's passthrough from the flag
    dict (valid semver else None). With the hardening flag on, the optional env overrides apply:
      POASCAN_CLI_LATEST overrides cli_latest when it is valid semver AND not below the passthrough (POAScan never
        advertises a cli_latest below POASwap's own; a lower override is ignored and the passthrough stands).
      POASCAN_CLI_MIN_SUPPORTED overrides cli_min_supported when it is valid semver AND does not exceed the effective
        cli_latest (a min above the latest is ignored).
    Off, or an absent/invalid env, keeps the passthrough exactly (byte-identical to 405cd558). Reads only the two env
    vars; a future CLI bump needs an env change or POASwap's own bump, not a code PR."""
    cli_latest = flag.get("cli_latest") if isinstance(flag, dict) and _valid_semver(flag.get("cli_latest")) else None
    cli_min = flag.get("cli_min_supported") if isinstance(flag, dict) and _valid_semver(flag.get("cli_min_supported")) else None
    if hardening:
        env_latest = os.environ.get("POASCAN_CLI_LATEST", "").strip()
        if _valid_semver(env_latest) and (cli_latest is None or (semver_cmp(env_latest, cli_latest) or 0) >= 0):
            cli_latest = env_latest
        env_min = os.environ.get("POASCAN_CLI_MIN_SUPPORTED", "").strip()
        if _valid_semver(env_min) and (cli_latest is None or (semver_cmp(env_min, cli_latest) or 0) <= 0):
            cli_min = env_min
    return (cli_latest, cli_min)


def sdk_ua_version(user_agent):
    """The first VALID semver carried by a poascan-sdk/<ver> token in the User-Agent, else None. Several tokens: the
    first valid one wins. A non-string UA, no poascan-sdk/ token, or an unparsable version reads None (so the caller
    never 426s it). Pure; the raw User-Agent is never returned or echoed, only the matched version."""
    if not isinstance(user_agent, str):
        return None
    rx = _SDK_UA_RX_CI if hardening_on() else _SDK_UA_RX   # WS34 item 6: IGNORECASE under the hardening flag
    for m in rx.finditer(user_agent):
        if parse_semver(m.group(1)) is not None:
            return m.group(1)
    return None


def sdk_below_min(user_agent, min_supported=None):
    """True when the User-Agent carries a poascan-sdk/<ver> token whose valid semver is STRICTLY below min_supported
    (default SDK_MIN_SUPPORTED), the only case an HTTP 426 is sent. Equal to the minimum is allowed (False); a
    pre-release of the minimum is below it (True). No poascan-sdk/ token, an unparsable version, a browser UA, or the
    SDK's poascan-js/ or poascan-python/ agents (no poascan-sdk/ token) all read False. Pure, read-only.

    WS34 item 6: with the hardening flag on the poascan-sdk/<ver> token is matched case-insensitively, so an upper-case
    product token (POASCAN-SDK/0.9.3) is read and can 426 like its lower-case form. Flag off: case sensitive, unchanged."""
    v = sdk_ua_version(user_agent)
    if v is None:
        return False
    mn = min_supported if _valid_semver(min_supported) else SDK_MIN_SUPPORTED
    c = semver_cmp(v, mn)
    return c is not None and c < 0


def sdk_426_body(latest=None):
    """The HTTP 426 JSON body (dict) for a poascan-sdk below sdk_min_supported. No User-Agent or query value is echoed.
    latest is the advertised newest version: SDK_LATEST when not supplied (unchanged default), or the caller's value
    (WS34 item 6: the server passes sdk_latest_for(..., hardening=True) = 0.10.2 with the hardening flag on, so the 426
    body latest and the X-POA-SDK-Latest header match). An invalid value falls back to SDK_LATEST. Pure, read-only."""
    adv = latest if _valid_semver(latest) else SDK_LATEST
    return dict(error="upgrade required", code="sdk_upgrade_required", min_supported=SDK_MIN_SUPPORTED,
                latest=adv, upgrade=dict(npm="npm install @poascan/sdk@latest", pip="pip install -U poascan"))


# ---------------- WS33 (Round 12) item 4b: join-with-anything CLI upgrade gate ----------------
def cli_ua_version(user_agent):
    """The first VALID semver carried by a join-with-anything/<ver> token in the User-Agent, else None. Several tokens:
    the first valid one wins. A non-string UA, no join-with-anything/ token, or an unparsable version reads None (so the
    caller never 426s it). A bare join-with-anything with no version reads None. Pure; the raw User-Agent is never
    returned or echoed, only the matched version."""
    if not isinstance(user_agent, str):
        return None
    rx = _CLI_UA_RX_CI if hardening_on() else _CLI_UA_RX   # WS34 item 6: IGNORECASE under the hardening flag
    for m in rx.finditer(user_agent):
        if parse_semver(m.group(1)) is not None:
            return m.group(1)
    return None


def cli_below_min(user_agent, min_supported):
    """True when the User-Agent carries a join-with-anything/<ver> token whose valid semver is STRICTLY below
    min_supported, the only case a CLI HTTP 426 is sent. When min_supported is unknown (not valid semver) this is always
    False: an unknown minimum NEVER 426s a CLI. Equal to the minimum is allowed (False); a pre-release of the minimum is
    below it (True). No join-with-anything/ token, an unparsable version, or a bare agent with no version read False.
    Pure, read-only."""
    if not _valid_semver(min_supported):
        return False
    v = cli_ua_version(user_agent)
    if v is None:
        return False
    c = semver_cmp(v, min_supported)
    return c is not None and c < 0


def cli_426_body(min_supported, latest):
    """The HTTP 426 JSON body (dict) for a join-with-anything below cli_min_supported. latest is null when unknown. No
    User-Agent or query value is echoed. The documented install is a global npm install. Pure, read-only."""
    return dict(error="upgrade required", code="cli_upgrade_required", min_supported=min_supported,
                latest=latest if _valid_semver(latest) else None,
                upgrade=dict(npm="npm install -g join-with-anything@latest"))


# Native pay assets a v2 attested offer is allowed on: (asset, chain).
V2_PAIRS = frozenset({("SOL", "solana"), ("ETH", "ethereum"), ("ETH", "base")})


def real_bool(v):
    """v when it is a real bool (True or False), else None. A string, int, float or null reads None (so a POASwap
    v2_write_ok sent as a string or null is ignored and the caller falls back). Pure."""
    return v if isinstance(v, bool) else None


def v2_status_gate(flag, write_ok):
    """WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 1, pure: the additive v2 gate for GET /api/v1/swaps/status, as
    dict(v2_write_ok, v2_take_ok, v2_basis). flag is the POASwap flag as POAScan reads it, a dict with keys basis,
    status, code, swaps_live, v2_write_ok, v2_take_ok, take_paused (each may be absent or a wrong type). write_ok is
    POAScan's own local swap-write clearance (a stale or failed probe reads false), so a healthy POASwap read never
    reads v2_write_ok true while POAScan's own write route is down.

      * poaswap basis: when flag basis is "poaswap" AND POASwap sent BOTH v2_write_ok and v2_take_ok as real bools,
        v2_write_ok is the POASwap value ANDed with write_ok; v2_take_ok is the POASwap value as sent; v2_basis
        "poaswap".
      * fallback: v2_write_ok = write_ok AND basis "poaswap" AND swaps_live true AND (status "live" OR (status
        "paused" AND code "v1_off")); v2_take_ok = v2_write_ok AND take_paused is not True; v2_basis "fallback". Any
        other pause, coming_soon, an expired or fallback basis, or an unknown read is false.

    Pure: no DB, no upstream read, so it is testable with a synthetic flag."""
    f = flag if isinstance(flag, dict) else {}
    wok = bool(write_ok)
    basis = f.get("basis")
    pw = real_bool(f.get("v2_write_ok"))
    pt = real_bool(f.get("v2_take_ok"))
    if basis == "poaswap" and pw is not None and pt is not None:
        return dict(v2_write_ok=bool(pw and wok), v2_take_ok=bool(pt), v2_basis="poaswap")
    status = f.get("status")
    code = f.get("code")
    swaps_live = f.get("swaps_live") is True
    launch_ok = status == "live" or (status == "paused" and code == "v1_off")
    wr = bool(wok and basis == "poaswap" and swaps_live and launch_ok)
    tk = bool(wr and f.get("take_paused") is not True)
    return dict(v2_write_ok=wr, v2_take_ok=tk, v2_basis="fallback")


def detect_version(body):
    """(version, release_mode) for a swap-offer tx body: version 2 and release_mode "attested" when the body says
    "v": 2 and "release": "attested" for a native SOL or ETH pair (want.asset / want.chain), else version 1 and
    "receipt". A non-dict body, a non-native pair or a missing marker all read v1, never guessed up to v2."""
    if not isinstance(body, dict):
        return (1, "receipt")
    want = body.get("want") if isinstance(body.get("want"), dict) else {}
    pair = (want.get("asset"), want.get("chain"))
    if body.get("v") == 2 and body.get("release") == "attested" and pair in V2_PAIRS:
        return (2, "attested")
    return (1, "receipt")


def is_v2(body):
    """True when the swap-offer tx body is an attested v2 offer."""
    return detect_version(body)[0] == 2


def _i(params, key):
    """A finite numeric /api/params value, or None (a bool is not a number; Infinity and NaN read as absent so a
    flag-on detail falls back to the default instead of erroring on int())."""
    v = params.get(key) if isinstance(params, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _nonneg_int(v):
    """A non-negative int from v, else 0. A bool, None or non-numeric reads 0; a finite integral float (3.0) reads as
    that int; a fractional or non-finite float reads 0. Never raises."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return v if v >= 0 else 0
    if isinstance(v, float) and math.isfinite(v) and v >= 0 and v == int(v):
        return int(v)
    return 0


def _integral_k(params):
    """external_final_k from /api/params as an exact integer, or None when absent, non-numeric, a bool, non-finite OR
    fractional. A fractional k (2.5) is rejected rather than truncated: truncating would silently lower a quorum (2.5
    reading as 2), so a non-integral published k reads as absent and each caller falls back to its own safe direction
    (external_final_k() -> default 3, near_quorum_threshold_v2() -> None, slow cadence). Pure."""
    k = _i(params, "external_final_k")
    if k is None:
        return None
    if isinstance(k, float) and k != int(k):
        return None
    return int(k)


_NEAR_QUORUM_K_CAP = 10000   # a sane upper bound on the published k, so a bogus 1e300 cannot become a huge int


def external_final_k(params):
    """Distinct external-final attesters a v2 release needs: external_final_k from /api/params, default 3 when absent,
    below 1 or not an exact integer. A 0 or negative k would otherwise make release_eligible(0, ...) read true with no
    attesters, and a fractional k would truncate downward, so an invalid, missing or non-integral value reads as the
    safe default, never trivially eligible and never a silently lowered quorum. A usable but absurdly large k (e.g. a
    mis-published 1e300) is capped at _NEAR_QUORUM_K_CAP, matching near_quorum_threshold_v2(), so it can never become a
    runaway int; the cap is far above any real attester count, so a legitimate k is untouched."""
    k = _integral_k(params)
    if k is None or k < 1:
        return 3
    return min(k, _NEAR_QUORUM_K_CAP)


def near_quorum_threshold_v2(params):
    """The attestation count at which a held v2 fill is rechecked on the fast node cadence instead of the slow one, or
    None for no near-quorum speed-up. It is external_final_k from /api/params when that is a usable value (a finite
    number, not a bool, at least 1), else None. Unlike external_final_k(), a missing, non-numeric, bool or sub-1 value
    does NOT fall back to the default 3 and NEVER to v1's fixed 4: a v2 row with no published k is rechecked on the slow
    cadence only. A usable but absurdly large k (e.g. a mis-published 1e300) is capped at _NEAR_QUORUM_K_CAP so it can
    never become a runaway int; the cap is far above any real attester count, so a legitimate k is untouched. A
    fractional k is rejected (None), never truncated down to a lower quorum. Pure: no database, no upstream read."""
    k = _integral_k(params)
    if k is None or k < 1:
        return None
    return min(k, _NEAR_QUORUM_K_CAP)


def near_quorum_fast(is_v2_row, count, params, v1_threshold):
    """Whether a held fill qualifies for the fast near-quorum recheck at its current attestation count. A v1 row keeps
    today's rule, count >= v1_threshold (the indexer's NODE_NEAR_QUORUM). A v2 row uses near_quorum_threshold_v2(params):
    count >= external_final_k when that param is usable, and no speed-up at all (always False) when it is missing or
    invalid, never v1's 4. count is read as a non-negative int (a bool, None or non-numeric reads 0); an integral float
    such as 3.0 (a JSON number) reads as that int, a fractional or non-finite float reads 0. v1_threshold is read as a
    plain non-negative int, so a bad v1_threshold reads 0 and any count qualifies (the safe direction, never hides a
    release). Pure: no database, no upstream read, so it is testable with synthetic params."""
    c = _nonneg_int(count)
    if is_v2_row:
        k = near_quorum_threshold_v2(params)
        return k is not None and c >= k
    t = v1_threshold if isinstance(v1_threshold, int) and not isinstance(v1_threshold, bool) and v1_threshold >= 0 else 0
    return c >= t


def deadlines(expires_ts, params):
    """v2 timing from an offer's expires_ts and /api/params, or None when expires_ts is missing:
      fill_deadline_ts         = expires_ts + swap_v2_settle_grace_s
      attest_deadline_ts (D)   = fill_deadline_ts + swap_v2_attest_window_s
      deadfill_refund_after_ts = D + swap_v2_att_skew_s
    A missing param leaves its field and everything downstream of it None (never guessed)."""
    if not isinstance(expires_ts, (int, float)) or isinstance(expires_ts, bool):
        return None
    exp = int(expires_ts)
    grace = _i(params, "swap_v2_settle_grace_s")
    window = _i(params, "swap_v2_attest_window_s")
    skew = _i(params, "swap_v2_att_skew_s")
    fill = exp + int(grace) if grace is not None else None
    d = fill + int(window) if (fill is not None and window is not None) else None
    refund = d + int(skew) if (d is not None and skew is not None) else None
    return dict(fill_deadline_ts=fill, attest_deadline_ts=d, deadfill_refund_after_ts=refund)


def is_external_final(att):
    """A v2 payment attestation that counts toward release: an attest-batch entry whose kind is external-final. A loose
    {"kind": "att"} attestation, or anything that is not a dict, does not count."""
    return isinstance(att, dict) and att.get("kind") == "external-final"


def _att_id(att):
    """The attester identity of an attest-batch entry: its "attester" (or legacy "id") stripped of surrounding
    whitespace, as a non-empty string, else None, so a blank or missing identity is ignored rather than counted and
    " a" and "a" are the same attester. Case is kept as-is: Solana base58 ids are case-sensitive, so lowercasing
    would wrongly merge distinct attesters."""
    if not isinstance(att, dict):
        return None
    raw = att.get("attester")
    if not isinstance(raw, str) or not raw.strip():
        raw = att.get("id")
    return _s(raw.strip()) if isinstance(raw, str) else None


def qualifying_attesters(atts, maker=None, taker=None):
    """Count of distinct external-final attesters for a v2 release, over an iterable of attest-batch
    entries: keep only external-final ones (is_external_final), read each one's attester identity (_att_id), drop the
    maker and the taker by identity, and count the distinct remainder. A loose {"kind": "att"} attestation, a non-dict
    entry, an entry with no attester identity, and a repeat of the same attester are all ignored; a non-list input
    reads 0. maker and taker exclude only when they are non-empty strings (None or non-string bounds exclude nothing).
    This is the qualifying_count that release_view / release_eligible read; it is pure (no database, no upstream read),
    so it is testable with a synthetic attest-batch."""
    if not isinstance(atts, (list, tuple)):
        return 0
    excluded = {b.strip() for b in (maker, taker) if isinstance(b, str) and b.strip()}
    seen = set()
    for att in atts:
        if not is_external_final(att):
            continue
        who = _att_id(att)
        if who is None or who in excluded:
            continue
        seen.add(who)
    return len(seen)


# Container keys an attest-batch tx body may carry its entries under. The live node shape is not pinned in this branch
# (UNVERIFIED), so the reader is tolerant: the first non-empty list-valued key wins and a bare list body is its own
# entries. An unrecognized shape, or only empty lists, reads [], which counts 0 and so is never trivially eligible (the
# safe direction).
_BATCH_KEYS = ("atts", "attestations", "entries", "batch", "items")


def attest_batch_entries(body):
    """The attestation entries carried by an attest-batch tx body, as a list, for qualifying_attesters. A body that is
    itself a list is its own entries; a dict body reads the first recognized non-empty list-valued container key
    (_BATCH_KEYS), so an empty list under an earlier key does not shadow a populated later key
    ({"atts": [], "entries": [a]} reads [a]); anything else, or only empty lists, reads []. Entries pass through as
    stored (a non-dict or non-external-final entry is judged later by is_external_final / qualifying_attesters, not
    here), so this only locates the list. Pure: no database, no upstream read."""
    if isinstance(body, list):
        return list(body)
    if not isinstance(body, dict):
        return []
    for k in _BATCH_KEYS:
        v = body.get(k)
        if isinstance(v, list) and v:
            return list(v)
    return []


def qualifying_count_from_batches(bodies, maker=None, taker=None):
    """qualifying_count for a v2 release aggregated over one or more attest-batch tx bodies: flatten each body's entries
    (attest_batch_entries) and count the distinct qualifying attesters across all of them under qualifying_attesters
    semantics (external-final only, maker and taker excluded by identity, distinct, loose {"kind": "att"} ignored). A
    non-list bodies reads 0; an unrecognized batch shape contributes no entries, so the count can only read low, never
    trivially eligible. This is the qualifying_count an attest-batch ingest passes to release_view / _apply_release; it
    is pure (no database, no upstream read), so it is testable with synthetic batches."""
    if not isinstance(bodies, (list, tuple)):
        return 0
    entries = []
    for b in bodies:
        entries.extend(attest_batch_entries(b))
    return qualifying_attesters(entries, maker=maker, taker=taker)


def offer_qualifying_count(offer, body):
    """WS9 S11.2/S11.5: the qualifying external-final attester count for a v2 offer's release block, for _apply_release.

    Confirmed source order: the node-published ``qualified_attestations`` is the qualifying external-final count and is
    authoritative when present (a non-negative int). When the node has not published one, ingest it from the offer's
    attest-batch entries (``attest_batch_entries`` is tolerant to the UNVERIFIED live tx shape, reads [] on anything
    unrecognized) carried in the swap-fill body, counting only external-final attesters with the offer's maker and taker
    excluded (``qualifying_attesters``). Returns a non-negative int, or None when neither source yields one, so
    ``release_view`` leaves ``release_eligible`` out rather than read a missing count as not-eligible. Pure: no database,
    no upstream read, so it is testable with a synthetic offer and body."""
    if not isinstance(offer, dict):
        return None
    qa = offer.get("qualified_attestations")
    if isinstance(qa, int) and not isinstance(qa, bool) and qa >= 0:
        return qa
    ents = attest_batch_entries(body)
    if not ents:
        return None
    return qualifying_attesters(ents, maker=offer.get("maker"), taker=offer.get("taker"))


def release_eligible(qualifying_count, params):
    """True when the count of distinct qualifying external-final attesters reaches external_final_k. A non-int or
    negative count is never eligible."""
    if not isinstance(qualifying_count, int) or isinstance(qualifying_count, bool):
        return False
    return qualifying_count >= external_final_k(params)


def fill_outcome(has_escrow_refund, node_filled, now, expires_ts, params, qualifying_count=None):
    """Outcome of a v2 attested offer that already has a final swap-fill (S11.1), read-only and pure:
      "refunded_dead_fill"  a close recorded an escrow refund for the offer (a dead fill: too few qualifying external
                            final attesters by the deadline, so the maker's escrow went back). This wins over
                            everything: a refund and a late release cannot both happen, and the ledger's refund is
                            authoritative, so it is returned even when the node still reads filled.
      "released"            no escrow refund, the node says filled, and either the attest deadline D has passed or a
                            qualifying external-final attester count has reached external_final_k.
      None                  settling: a v2 fill that is neither refunded nor released yet (also a ledger fill the node
                            has not confirmed, which must never read released).
    has_escrow_refund is whether an escrow_refund join exists for the offer (close basis.escrow_refunds). node_filled is
    the node's own filled. now is epoch seconds. D is deadlines(expires_ts, params)["attest_deadline_ts"]; a missing
    param leaves D None and the deadline alone never releases (only a real qualifying count can). A non-int
    qualifying_count is ignored (release_eligible reads it false). No database, no upstream read, so it is testable with
    synthetic inputs."""
    if has_escrow_refund:
        return "refunded_dead_fill"
    if not node_filled:
        return None
    d = (deadlines(expires_ts, params) or {}).get("attest_deadline_ts")
    if d is not None and isinstance(now, (int, float)) and not isinstance(now, bool) and now >= d:
        return "released"
    if release_eligible(qualifying_count, params):
        return "released"
    return None


def release_view(expires_ts, params, qualifying_count=None):
    """Read-only v2 release summary for the per-offer detail: the external_final_k threshold a release needs, the
    deadline block (deadlines()), and release_eligible only when a qualifying external-final attester count is known.

    external_final_k always reads (default 3 when /api/params omits it). deadlines is the fill/attest/dead-fill block,
    None when expires_ts is missing and None in any field whose param is absent (never guessed). release_eligible is
    added only when qualifying_count is a real int (an attest-batch ingest sets it); until that count exists it is left
    out, never sent as false, so a client cannot read a missing count as "not eligible". Pure: no database, no upstream
    read, so it is testable with a synthetic expires_ts and params map."""
    out = dict(external_final_k=external_final_k(params), deadlines=deadlines(expires_ts, params))
    if isinstance(qualifying_count, int) and not isinstance(qualifying_count, bool):
        out["release_eligible"] = release_eligible(qualifying_count, params)
    return out


def attest_pair(qualified_count, params):
    """Read-only (qualified, required) attestation-progress pair for a v2 attested offer (S11.2), or None when no
    qualified external-final count is known.

    required is external_final_k from /api/params (default 3). qualified is the node-published qualified external-final
    count. A non-int, bool or negative qualified_count reads unknown and returns None: until the node publishes a
    qualified field no pair is shown, never a false "0 of k". payment_attestations is NOT this count: go.md says
    payment_attestations counts every attester except maker and taker whatever the check, so it is not the qualified
    external-final set and must not read as progress toward k. The node's qualified field name is UNVERIFIED (a
    poa_insights change is reported as coming); the caller feature-detects it (node_fields surfaces
    qualified_attestations) and passes the count here, or None when absent. Pure: no database, no upstream read, so it
    is testable with a synthetic count and params map."""
    if not isinstance(qualified_count, int) or isinstance(qualified_count, bool) or qualified_count < 0:
        return None
    return dict(qualified=qualified_count, required=external_final_k(params))


# ---------------- S11.3 reservation states for open v2 offers (POASCAN_SWAP_V2, off by default) ----------------
# An intent row holds the offer (one taker per offer, the node's rule) while its state is one of these. Any other state,
# including a dead intent, frees the offer so another taker can reserve it.
HOLD_STATES = frozenset({"reserved", "broadcast", "landed"})
# take_path values POAScan recognizes today (poascan/swap/indexer.py, poascan/takesview.py). A v2 intent's take_path is
# UNVERIFIED, so an unrecognized value passes through as None, never breaks the row.
TAKE_PATHS = frozenset({"hosted", "node", "self_custody"})
# Reservation ttl and the "expires inside the cutoff" window per chain, in seconds (go.md SWAPS v2: 900 s on solana,
# 3600 s on ethereum and base). The intent response's own ttl_s is preferred when present; this is the fallback ttl and
# the takeable cutoff. An offer on an unknown chain has no cutoff, so takeable reads unknown rather than guessed.
V2_CUTOFF_S = {"solana": 900, "ethereum": 3600, "base": 3600}

# Container keys the GET /api/swap-v2-intents/<offer_id> response may carry its rows under. The live shape is UNVERIFIED
# in this branch, so the reader is tolerant (mirroring attest_batch_entries): a bare list is its own rows, else the first
# non-empty list-valued key wins; anything else reads no rows (the safe direction: no phantom reservation).
_INTENT_KEYS = ("intents", "rows", "reservations", "items", "entries")


def intent_rows(body):
    """The intent rows carried by a GET /api/swap-v2-intents/<offer_id> response, as a list. A list body is its own
    rows; a dict body reads the first recognized non-empty list-valued key (_INTENT_KEYS), so an empty list under an
    earlier key does not shadow a populated later key; anything else, or only empty lists, reads []. Rows pass through as
    stored (a non-dict row, or a row with no hold state, is judged later by holding_intent, not here). Pure: no DB, no
    upstream read."""
    if isinstance(body, list):
        return list(body)
    if not isinstance(body, dict):
        return []
    for k in _INTENT_KEYS:
        v = body.get(k)
        if isinstance(v, list) and v:
            return list(v)
    return []


def _pos_int(v):
    """v as a positive int (finite and > 0), else None: a missing, bool, non-numeric, non-finite or non-positive value
    reads absent, never guessed."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return int(v) if v > 0 else None


def reservation_ttl_s(chain, intent=None):
    """The reservation ttl in seconds: the intent response's own ttl_s when it is a positive finite number, else the
    chain fallback (900 s solana, 3600 s ethereum and base), else None for an unknown chain. Pure."""
    if isinstance(intent, dict):
        t = _pos_int(intent.get("ttl_s"))
        if t is not None:
            return t
    return V2_CUTOFF_S.get(chain)


def _take_path(v):
    """A recognized take_path (hosted, node, self_custody), else None: an unverified v2 take_path passes through as null,
    never breaks the row."""
    return v if v in TAKE_PATHS else None


def holding_intent(intents):
    """The one intent row that holds an offer (state in HOLD_STATES: reserved, broadcast or landed), the newest by
    created when more than one somehow holds (one taker per offer is the node's rule; POAScan only reads, so it reports
    the latest). None when nothing holds or intents is not a list. A non-dict row, or a row with no hold state, is
    ignored. Pure: no DB, no upstream read."""
    if not isinstance(intents, (list, tuple)):
        return None
    held = [i for i in intents if isinstance(i, dict) and i.get("state") in HOLD_STATES]
    if not held:
        return None
    return max(held, key=lambda i: (_pos_int(i.get("created")) or 0))


def reservation_fields(intents, chain, expires_ts, now):
    """Additive reservation fields for an OPEN v2 offer row (S11.3), pure and read-only. Returns only the keys that
    apply, so a free offer carries no reservation_* fields and a reader never mistakes an absent read for a free offer:
      reservation_state      the holding intent's state (reserved, broadcast or landed) when an intent holds the offer.
                             A free offer (no holding intent) and a dead intent leave it out, never a null or made-up value.
      reserved_until         created + ttl of the holding intent (ttl prefers the intent's ttl_s, else the chain
                             fallback), when both are known; left out otherwise.
      reservation_take_path  the holding intent's take_path when recognized (hosted, node, self_custody), else null (an
                             unverified value passes through as null, never breaks the row). Present only when held.
      takeable               False when an intent holds the offer, or the offer expires within the chain cutoff (900 s
                             solana, 3600 s ethereum and base) of now; True when free and past the cutoff. Left out when
                             the chain cutoff or expires_ts is unknown (unknown, never guessed), unless an intent holds
                             the offer (then it is False regardless of the cutoff).
    The caller passes a pre-fetched intents list (the host read is separate), so this is testable with synthetic
    intents. No DB, no upstream read."""
    out = {}
    held = holding_intent(intents)
    if held is not None:
        out["reservation_state"] = held.get("state")
        created = _pos_int(held.get("created"))
        ttl = reservation_ttl_s(chain, held)
        if created is not None and ttl is not None:
            out["reserved_until"] = created + ttl
        out["reservation_take_path"] = _take_path(held.get("take_path"))
        out["takeable"] = False   # one taker per offer: a held offer is not takeable, whatever the cutoff
        return out
    cutoff = V2_CUTOFF_S.get(chain)
    exp = expires_ts if isinstance(expires_ts, (int, float)) and not isinstance(expires_ts, bool) else None
    if cutoff is not None and exp is not None and isinstance(now, (int, float)) and not isinstance(now, bool):
        out["takeable"] = (int(exp) - int(now)) > cutoff
    return out


def landed_intent_fills(intents, offer_id=None):
    """WS46 item 2 (pure): the DISTINCT landed fills a GET /api/swap-v2-intents/<id> response names, each as
    {"fill_txid", "taker", "ext_ref"}. ONLY a row with state == "landed" and a 64-hex "fill" counts (reserved and
    broadcast are holds, not fills, and never count here). When a row carries an "offer" or "offer_id" it must equal
    offer_id (when given), else the row is skipped. taker is the row's "taker" (a non-empty string else null); ext_ref is
    the row's "ref" (a non-empty string else null), left for the caller to validate against the chain. Deduped by fill
    txid, order preserved. Pure: no DB, no upstream read. So the caller can tell one landed fill from several naming
    different fills (a conflict)."""
    out = []
    seen = set()
    for row in intent_rows(intents):
        if not isinstance(row, dict) or row.get("state") != "landed":
            continue
        fid = _hexid(row.get("fill"))
        if not fid:
            continue
        if offer_id:
            ro = row.get("offer") or row.get("offer_id")
            if isinstance(ro, str) and ro and ro != offer_id:
                continue
        if fid in seen:
            continue
        seen.add(fid)
        out.append(dict(fill_txid=fid, taker=_s(row.get("taker")), ext_ref=_s(row.get("ref"))))
    return out


def _s(v):
    """A non-empty string, else None (so a blank or non-string proof field reads as absent, never guessed)."""
    return v if isinstance(v, str) and v else None


# Cap on proof.raw carried in the per-offer detail, so a hostile or oversized on-chain reference cannot bloat the
# /api/v1/swaps/<offer_id> response. Chosen to comfortably hold a real tx signature or a small raw dict; anything
# larger is bounded rather than dropped (the ref string still points at the on-chain proof).
RAW_MAX_CHARS = 2048


def _cap_raw(raw):
    """proof.raw bounded for the per-offer detail. A string longer than RAW_MAX_CHARS is truncated to that length with a
    trailing "...[truncated]" marker; a dict or list whose compact JSON form exceeds RAW_MAX_CHARS (or is not
    JSON-serializable) is replaced by a summary {"_truncated": True, "chars": n}; anything within bound, and any other
    type (including None), passes through as stored. Pure: no database, no upstream read."""
    if isinstance(raw, str):
        return raw[:RAW_MAX_CHARS] + "...[truncated]" if len(raw) > RAW_MAX_CHARS else raw
    if isinstance(raw, (dict, list)):
        try:
            n = len(json.dumps(raw, separators=(",", ":"), default=str))
        except (TypeError, ValueError):
            n = RAW_MAX_CHARS + 1
        return {"_truncated": True, "chars": n} if n > RAW_MAX_CHARS else raw
    return raw


def parse_fill(body, taker_chains=None):
    """Read-only proof and payer for a v2 attested swap-fill tx body, or None when there is nothing to read.

    A v2 fill settles external-chain and carries proof {"chain", "ref", "raw"} and no recv_sig: the receipt
    signature is the v1 model, so its absence must not fail this parse. Returns
    dict(chain, ref, raw, payer) when body is a dict with a proof dict, else None. chain and ref read as a
    non-empty string or None; raw is the on-chain payment reference bounded by _cap_raw (an oversized string is
    truncated, an oversized dict/list is summarized), None when absent. payer is the taker's verified chains-map
    address on the proof chain when taker_chains is a
    {chain: address} map that has that chain, else None (never inferred from anything but the map)."""
    if not isinstance(body, dict):
        return None
    proof = body.get("proof")
    if not isinstance(proof, dict):
        return None
    chain = _s(proof.get("chain"))
    ref = _s(proof.get("ref"))
    raw = _cap_raw(proof.get("raw"))
    payer = None
    if chain and isinstance(taker_chains, dict):
        payer = _s(taker_chains.get(chain))
    return dict(chain=chain, ref=ref, raw=raw, payer=payer)


# ---------------- WS25 swap v2 status polish (POASCAN_SWAP_V2, off by default) ----------------
# Pure, read-only helpers for the Round 7 status fixes (poascan issue 323): detect v2 when the archived swap-offer body is
# thin, read v/release and settlement from a minepoa GET /api/explorer/tx/<id> detail, and synthesize a read-only offer
# row for the on-miss ingest. Nothing here reads the database, calls minepoa or touches the public surface; the bounded,
# cached explorer READ lives in the host (host_poascan.swap_explorer_tx) and these only interpret its result. With the
# flag off none of this is reached, so /api/v1/swaps stays byte-identical.


def _num(v):
    """A finite float from v (an int, float or numeric string), else None. A bool or non-finite reads None. Pure."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str) and v.strip():
        try:
            f = float(v.strip())
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _num_int(v):
    """A plausible unix-seconds / integer value from v as an int, else None (via _num). Pure."""
    n = _num(v)
    return int(n) if n is not None else None


def is_thin_offer_body(body):
    """True when a swap-offer body cannot confirm the offer's version: not a dict, or a dict that carries neither a
    version marker ("v") nor the offer terms ("want" dict or "amount") (for example the {"epoch": null} placeholder
    archived while Tx lookup is halted). A real v1 offer body (offer terms, no "v") is NOT thin, so it is never guessed
    up to v2; a body that already names "v" is not thin either (detect_version reads it). Pure, read-only."""
    if not isinstance(body, dict):
        return True
    if "v" in body:
        return False
    return not (isinstance(body.get("want"), dict) or body.get("amount") is not None)


def fill_is_v2(fill_body):
    """True when an archived swap-fill body signals a v2 attested fill: body["v"] == 2, or (no explicit "v") a v2 proof
    shape, a proof dict with a non-empty chain and ref (a v2 fill settles external-chain and carries proof, no recv_sig).
    An explicit "v" == 1 is never a v2 signal; a placeholder, non-dict or absent body is no signal. Pure, read-only."""
    if not isinstance(fill_body, dict):
        return False
    v = fill_body.get("v")
    if v == 2:
        return True
    if v == 1:
        return False
    proof = fill_body.get("proof")
    return isinstance(proof, dict) and _s(proof.get("chain")) is not None and _s(proof.get("ref")) is not None


def detect_version_fallback(offer_body, fill_body=None, intents_seen=False):
    """(version, release_mode) with the WS25 fallback for a thin or missing archived swap-offer body. detect_version
    wins when the offer body is a clear v2. Otherwise, when the offer body is thin or missing (is_thin_offer_body) and
    an independent v2 signal exists, read (2, "attested"): the signal is a v2 swap-fill body (fill_is_v2) or a cached v2
    intent read that returned rows for the offer (intents_seen). A real v1 offer body, or a thin body with no v2 signal,
    stays (1, "receipt"); a non-thin body is never guessed up. Pure, read-only (the caller pre-fetches both bodies)."""
    version, release_mode = detect_version(offer_body)
    if version == 2:
        return (2, "attested")
    if not is_thin_offer_body(offer_body):
        return (1, "receipt")
    if fill_is_v2(fill_body) or bool(intents_seen):
        return (2, "attested")
    return (1, "receipt")


def tx_body(tx):
    """The inner body dict of a minepoa explorer tx detail (GET /api/explorer/tx/<id>), unwrapping a {"body": {...}}
    envelope; a dict tx with no body dict is its own body; anything else is None. Pure, read-only. UNVERIFIED: the live
    explorer body shape for swap txs is not pinned in this branch, so every reader below is tolerant."""
    if not isinstance(tx, dict):
        return None
    b = tx.get("body")
    if isinstance(b, dict):
        return b
    return tx


# Markers a minepoa explorer tx detail may carry to say a tx is final/landed (UNVERIFIED live shape, so the reader is
# tolerant: a truthy "final" OR a recognized finality word under "state"/"status"). An unrecognized shape reads not
# final, so a settlement is applied only on positive evidence (the safe direction).
_FINAL_WORDS = frozenset({"final", "finalized", "landed", "settled", "released", "confirmed", "filled"})


def tx_is_final(tx):
    """True when an explorer tx detail reads final/landed: tx["final"] is truthy (True, 1 or "1"), or a "state"/"status"
    value is a recognized finality word (_FINAL_WORDS). Anything else reads not final. Pure, read-only."""
    if not isinstance(tx, dict):
        return False
    if tx.get("final") in (True, 1, "1"):
        return True
    for k in ("state", "status"):
        v = tx.get(k)
        if isinstance(v, str) and v.strip().lower() in _FINAL_WORDS:
            return True
    return False


def settlement_kind(tx):
    """('fill'|'cancel'|None, final) for an explorer tx detail: 'fill' when its type is swap-fill, 'cancel' when
    swap-cancel, else None; final is tx_is_final(tx). A None kind or a not-final tx means the caller applies no
    settlement (the safe direction). Pure, read-only."""
    if not isinstance(tx, dict):
        return (None, False)
    typ = tx.get("type")
    kind = "fill" if typ == "swap-fill" else "cancel" if typ == "swap-cancel" else None
    return (kind, tx_is_final(tx))


def _book_status(expires_ts, now):
    """'expired' when expires_ts is a past time, else 'open' (the book status a synthesized offer starts at). Pure."""
    exp = _num(expires_ts)
    if exp is not None and isinstance(now, (int, float)) and not isinstance(now, bool) and exp <= now:
        return "expired"
    return "open"


def offer_row_from_tx(tx, now=None):
    """A read-only swaps-row dict synthesized from a minepoa explorer swap-offer tx detail, for the on-miss ingest
    (WS25 item 3): a new offer 404s on POAScan for minutes before the indexer archives it, so the per-offer detail reads
    this synthesized row instead. Returns None when tx is not a swap-offer detail or carries no offer id. Offer terms
    come from the tx body (amount, want.chain/asset/amount/to, expires_ts, memo); maker is the tx from_addr; created_ts
    is the tx ts; status is open or expired by expires_ts. No fill or taker is inferred here (the explorer settlement
    pass adds those). No DB write. Pure over the tx dict."""
    import time as _t
    if not isinstance(tx, dict):
        return None
    typ = tx.get("type")
    if typ not in (None, "swap-offer"):
        return None
    b = tx_body(tx) or {}
    oid = _s(tx.get("id")) or _s(b.get("offer")) or _s(b.get("offer_id"))
    if not oid:
        return None
    want = b.get("want") if isinstance(b.get("want"), dict) else None
    if typ != "swap-offer" and want is None and b.get("amount") is None:
        return None   # not recognizable as a swap offer: do not synthesize
    now = _t.time() if now is None else now
    exp = _num_int(b.get("expires_ts"))
    return dict(
        offer_id=oid,
        maker=_s(tx.get("from_addr")) or _s(b.get("maker")),
        poa=_num(b.get("amount") if b.get("amount") is not None else tx.get("amount")),
        chain=(want or {}).get("chain"),
        asset=(want or {}).get("asset"),
        want=_num((want or {}).get("amount")),
        pay_to=(want or {}).get("to"),
        expires_ts=exp,
        created_ts=_num_int(tx.get("ts")),
        last_open_seen=None,
        status=_book_status(exp, now),
        memo=b.get("memo") or tx.get("memo"),
    )


# The node per-offer read GET /api/swaps/<id> (the same endpoint the node-recheck job reads) carries the offer's
# authoritative state and, when settled, its fill or cancel txid, a taker and a takes count. These are the bounded
# second source the WS25 Round 2 fixes use to settle an offer with no stored fill/cancel event: a final fill or cancel
# here wins over a stale expired/open/delisted/held row (the late-fill and late-cancel requirement). Pure interpretation
# only; the bounded, cached read is host_poascan.swap_node_offer.
_NODE_STATES = frozenset({"open", "held", "filled", "expired", "cancelled", "refunded"})
_FILL_TXIDS_KEYS = ("fill_txids", "fill_tx_ids")
_CANCEL_TXIDS_KEYS = ("cancel_txids", "cancel_tx_ids")
_TAKER_KEYS = ("taker", "taker_addr", "taken_by", "filled_by")
_HEX64 = _re.compile(r"^[0-9a-f]{64}$")


def _hexid(v):
    """v as a lowercased 64-hex id, else None (so a blank, short or non-hex value is ignored, never used as a txid)."""
    if isinstance(v, str):
        s = v.strip().lower()
        if _HEX64.match(s):
            return s
    return None


def _last_hexid(v):
    """The last valid 64-hex id in v (a scalar id, or a list of them), else None. A list's last entry is the most
    recent landed fill/cancel; a scalar is itself. Anything else reads None. Pure."""
    if isinstance(v, str):
        return _hexid(v)
    if isinstance(v, (list, tuple)):
        ids = [h for h in (_hexid(x) for x in v) if h]
        return ids[-1] if ids else None
    return None


def node_settlement(body):
    """Read-only settlement facts from a minepoa GET /api/swaps/<id> per-offer body, or None when body is not a dict:
    dict(state, fill_txid, cancel_txid, taker). state is the node's own state (one of _NODE_STATES) or None when absent
    or unrecognized; fill_txid is the newest 64-hex in fill_txids (or a scalar fill_txid); cancel_txid likewise from
    cancel_txids / cancel_txid; taker is the taker address when the body names one (taker / taker_addr / taken_by /
    filled_by), else None (never inferred here, the caller may link it from the fill tx). The body's own "offer" wrapper
    is read when present (mirrors _node_doc). Pure: no database, no upstream read, so it is testable with a synthetic
    body."""
    if not isinstance(body, dict):
        return None
    o = body.get("offer") if isinstance(body.get("offer"), dict) else body
    st = o.get("state") if isinstance(o.get("state"), str) else body.get("state")
    st = st.strip().lower() if isinstance(st, str) else None
    if st not in _NODE_STATES:
        st = None
    fill = None
    for k in _FILL_TXIDS_KEYS:
        fill = _last_hexid(o.get(k)) or _last_hexid(body.get(k))
        if fill:
            break
    if not fill:
        fill = _hexid(o.get("fill_txid")) or _hexid(body.get("fill_txid"))
    cancel = None
    for k in _CANCEL_TXIDS_KEYS:
        cancel = _last_hexid(o.get(k)) or _last_hexid(body.get(k))
        if cancel:
            break
    if not cancel:
        cancel = _hexid(o.get("cancel_txid")) or _hexid(body.get("cancel_txid"))
    taker = next((_s(o.get(k)) for k in _TAKER_KEYS if _s(o.get(k))), None)
    return dict(state=st, fill_txid=fill, cancel_txid=cancel, taker=taker)


def node_cancel_txids(body):
    """WS29 (POASCAN_SWAP_V2_ROUND10_FIXES) item 4: every valid 64-hex cancel txid a minepoa GET /api/swaps/<id> body
    names (cancel_txids / cancel_tx_ids and a scalar cancel_txid), reading the body's own "offer" wrapper when present
    (mirrors node_settlement). Deduped, order preserved. [] when none or the body is not a dict. The orphan-cancel linker
    intersects this with the archived thin-body cancel txids to recover an offer link. Pure: no database, no upstream read."""
    if not isinstance(body, dict):
        return []
    o = body.get("offer") if isinstance(body.get("offer"), dict) else body
    ids = []
    for src in (o, body):
        for k in _CANCEL_TXIDS_KEYS:
            v = src.get(k)
            if isinstance(v, (list, tuple)):
                ids.extend(h for h in (_hexid(x) for x in v) if h)
        h = _hexid(src.get("cancel_txid"))
        if h:
            ids.append(h)
    seen, out = set(), []
    for h in ids:
        if h not in seen:
            seen.add(h); out.append(h)
    return out


def node_fill_count(body):
    """WS27 (POASCAN_SWAP_V2_ROUND8_FIXES) item 3: the number of DISTINCT valid 64-hex fill txids a minepoa GET
    /api/swaps/<id> body names (across fill_txids / fill_tx_ids and a scalar fill_txid), reading the body's own "offer"
    wrapper when present (mirrors node_settlement). 0 when none, so the caller can tell a single known fill (1, derive
    1/1 takes) from several (>1, do not derive). Kept separate from node_settlement so that helper's exact-equality shape
    is untouched. Pure: no database, no upstream read."""
    if not isinstance(body, dict):
        return 0
    o = body.get("offer") if isinstance(body.get("offer"), dict) else body
    ids = set()
    for src in (o, body):
        for k in _FILL_TXIDS_KEYS:
            v = src.get(k)
            if isinstance(v, (list, tuple)):
                ids.update(h for h in (_hexid(x) for x in v) if h)
        h = _hexid(src.get("fill_txid"))
        if h:
            ids.add(h)
    return len(ids)


# Unknown tx type tracking (WS9, POASCAN_SWAP_V2 off by default). minepoa v0.158 adds swap v2 tx types and may add more
# that a POAScan release does not yet recognize. The indexer already stores every tx under its own "type" (a new type is
# never dropped), so these pure helpers only classify stored types against a recognized vocabulary so a new on-chain type
# is surfaced generically rather than silently ignored: unknown_type_rows feeds /api/health indexer.unknown_types and
# engine_strings feeds /api/protocol engine_strings, both wired behind the flag via apply_health and apply_protocol (so
# with the flag off those two routes gain no key and 146 OpenAPI paths and 63 MCP tools are unchanged). ENGINE_TYPES is a
# conservative default taken from POAScan's own /chain/txs filter vocabulary plus the swap v2 pay types; the authoritative
# minepoa v0.158 type list is UNVERIFIED, so the recognized set is the caller's to pass and ENGINE_TYPES is only the
# fallback. Pure: no database, no upstream read, so every helper is testable with synthetic rows.
# _ENGINE_FLOOR pins the types POAScan indexes today, including every swap lifecycle key (swap-offer, swap-fill,
# swap-cancel) the swap package EVENT list carries, so the floor cannot fall behind that list. swapv2 does not reach
# into the swap package: it enters the explorer only via host.py (the smoke_test swap boundary), so pulling EVENT here
# would cross that boundary and is instead pinned in the floor and asserted by the drift guard in
# tools/swap_v2_unknown_test.py (tests may read EVENT directly). The one live-code source folded in is
# htmlcache.TX_TYPES (the /chain/txs type filter), a local guarded import so swapv2 stays importable standalone and
# pure; a stale or failed import can only read a real type unknown, never accept an unknown one as known (the safe
# direction, since an omitted known type surfaces as a false unknown rather than silently swallowing a new on-chain
# type). Pure: no database, no upstream read.
_ENGINE_FLOOR = frozenset({
    "challenge", "grade", "grade-sealed", "attest-batch", "join", "transfer",
    "beacon", "swap-offer", "swap-fill", "swap-cancel", "chains-update", "identity-link",
})


def _build_engine_types():
    types = set(_ENGINE_FLOOR)
    try:
        from .htmlcache import TX_TYPES
        types.update(t for t in TX_TYPES if isinstance(t, str) and t.strip())
    except Exception:
        pass
    return frozenset(types)


ENGINE_TYPES = _build_engine_types()


def _type_str(t):
    """A tx type as a non-empty string stripped of surrounding whitespace, else None, so a missing, blank or non-string
    type is never counted as a distinct unknown type and " join" and "join" are the same type."""
    return t.strip() if isinstance(t, str) and t.strip() else None


def _known_set(known):
    """The recognized vocabulary to classify against: the caller's set when given, else the ENGINE_TYPES fallback. A
    caller value is coerced to a frozenset of its stripped non-empty string members, so a bare string names the single
    type it is (known="join" means only "join"), never the set of its characters (which would let "jo" read known by
    substring); a dict names its keys, any other iterable (a generator, a set view) is materialized the same way, and a
    non-string, non-iterable (or bytes) value falls back to ENGINE_TYPES."""
    if known is None:
        return ENGINE_TYPES
    if isinstance(known, str):
        s = known.strip()
        return frozenset({s}) if s else frozenset()
    if isinstance(known, (bytes, bytearray)):
        return ENGINE_TYPES
    if isinstance(known, dict):
        known = known.keys()
    try:
        members = list(known)
    except TypeError:
        return ENGINE_TYPES
    return frozenset(m.strip() for m in members if isinstance(m, str) and m.strip())


def is_known_type(t, known=None):
    """True when a tx type string is in the recognized engine vocabulary (the caller's known set, or ENGINE_TYPES). A
    non-string, blank or unrecognized type reads False so it is surfaced as unknown rather than quietly accepted."""
    s = _type_str(t)
    return s is not None and s in _known_set(known)


def unknown_type_rows(by_type, known=None):
    """The unknown-type rows for /api/health indexer.unknown_types, from tx_counts()-style [{"type", "n"}] rows: keep
    only rows whose type is a non-empty string not in the recognized vocabulary, coerce each count to a non-negative int
    (a missing, bool, float, negative or garbage count reads 0), sum repeats of the same type, and return
    [{"type": t, "n": n}] sorted by count descending then type ascending (deterministic, stable output). A row that is
    not a dict, or whose type is blank or non-string, is dropped (it is not a distinct unknown type); a non-list input
    reads []. Pure: no database, no upstream read."""
    if not isinstance(by_type, (list, tuple)):
        return []
    ks = _known_set(known)
    agg = {}
    for r in by_type:
        if not isinstance(r, dict):
            continue
        s = _type_str(r.get("type"))
        if s is None or s in ks:
            continue
        n = r.get("n")
        n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0
        agg[s] = agg.get(s, 0) + n
    return [dict(type=t, n=agg[t]) for t in sorted(agg, key=lambda k: (-agg[k], k))]


def engine_strings(by_type=None, known=None):
    """The engine_strings summary for /api/protocol: the recognized tx-type vocabulary POAScan's engine understands, and
    (when tx_counts()-style [{"type", "n"}] rows are given) the distinct types actually seen in the archive split into
    recognized and unknown. Returns {"known": [...recognized types, sorted...], "seen": [...distinct non-empty types
    seen, sorted...], "unknown": [...seen types not recognized, sorted...]}; with no rows, seen and unknown are empty.
    Pure: no database, no upstream read, so it is testable with synthetic rows."""
    ks = _known_set(known)
    seen = set()
    if isinstance(by_type, (list, tuple)):
        for r in by_type:
            if isinstance(r, dict):
                s = _type_str(r.get("type"))
                if s is not None:
                    seen.add(s)
    return dict(known=sorted(ks), seen=sorted(seen), unknown=sorted(s for s in seen if s not in ks))


def apply_health(body, by_type, known=None):
    """The /api/health wiring. With POASCAN_SWAP_V2 off, return body unchanged (identity), so /api/health stays
    byte-identical and gains no indexer key. With the flag on, set body["indexer"]["unknown_types"] from
    tx_counts()-style by_type rows (unknown_type_rows), preserving any existing indexer keys. The server passes the
    by_type it already has from the one cached tx_counts(), so this adds no database or minepoa read. Pure otherwise:
    mutates and returns the given body, no upstream read."""
    if not swap_v2_on():
        return body
    ind = body.get("indexer")
    if not isinstance(ind, dict):
        ind = {}
    ind["unknown_types"] = unknown_type_rows(by_type, known)
    body["indexer"] = ind
    return body


def apply_protocol(out, by_type, known=None):
    """The /api/protocol wiring. With POASCAN_SWAP_V2 off, return out unchanged (identity), so /api/protocol stays
    byte-identical and gains no engine_strings key. With the flag on, set out["engine_strings"] (engine_strings) from
    tx_counts()-style by_type rows. Pure otherwise: mutates and returns the given out, no upstream read."""
    if not swap_v2_on():
        return out
    out["engine_strings"] = engine_strings(by_type, known)
    return out
