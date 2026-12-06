"""0.6.9: trade timing helper (POASwap Dec 4 timings, 11 fills). Read only and pure: it records the per-step timestamps the caller
already has and estimates when the trade reaches "both paid" from the observed medians. No route is called.
Nothing here signs, holds a key or sends payment.

Plus1, 12:10 PM PT Dec 4: from 12:00 PM PT Sat Dec 5 (20:00 UTC) the attest-batch that brings a fill to 5 attestations
releases escrow immediately, instead of waiting for the next full re-derive. The ETA model supports both rules.
"""
import re
import time

from .intents import ts_seconds, _iso

#: The steps of one trade, in order. broadcast and landed are the taker's payment on Solana (TIMINGS.md logs one column for both).
#: att5 is the 5th qualifying attestation (the quorum that releases escrow).
TRADE_STEPS = ("take", "receipt", "broadcast", "landed", "fill", "att1", "att5", "released")

#: Unix seconds when release-on-5th-attestation activates: 2026-12-05 20:00 UTC, 12:00 PM PT. Used only when release_mode is "auto".
SWAP_RELEASE_ON_QUORUM_AT = 1796500800

#: 0.7.8: minepoa param att_loose_off_from_epoch (v0.155-w1205). From epoch 167 (about 2:16 PM PT Sat Dec 5 2026) the node stores attestations
#: in an append-only log instead of separate files. Nothing changes for clients: a single {kind:"att"} and the hosted attest-fill route are
#: accepted as before, still count toward the 5, and there is no new error code. Release at the batch is for attest-batch entries only; a single
#: attestation never releases at the batch (it waits for the next re-derive).
LOOSE_ATTESTATION_OFF_FROM_EPOCH = 167

#: Release rules the ETA can use. auto picks next_walk before SWAP_RELEASE_ON_QUORUM_AT and fifth_attestation at or after it.
TRADE_RELEASE_MODES = ("auto", "next_walk", "fifth_attestation")

#: Observed medians in seconds (POASwap TIMINGS.md, 11 fills, as of 07:45 PT Dec 4): take to receipt 1:57, receipt to SOL landed 0:50,
#: landed to fill 0:35, fill to first attestation 21:30, fill to escrow/credit 42:13, take to both paid 1:18:45.
#: The attestation and escrow steps are first-seen upper bounds (W6).
#: fill_to_released includes the wait for the next full re-derive after the 5th attestation (the pre-activation rule).
TRADE_STEP_MEDIANS_S = {"take_to_receipt": 117, "receipt_to_landed": 50, "landed_to_fill": 35, "fill_to_att1": 1290,
                        "fill_to_released": 2533, "take_to_both_paid": 4725}

_ALIASES = {
    "take": ("take", "take_accepted", "takeAccepted", "taken", "taken_at", "takenAt"),
    "receipt": ("receipt", "receipt_signed", "receiptSigned", "receipt_ready", "receiptReady", "receipt_at", "receiptAt"),
    "broadcast": ("broadcast", "payment_broadcast", "paymentBroadcast", "broadcast_at", "broadcastAt"),
    "landed": ("landed", "sol_landed", "solLanded", "payment_landed", "paymentLanded", "landed_at", "landedAt"),
    "fill": ("fill", "fill_recorded", "fillRecorded", "filled", "fill_at", "fillAt"),
    "att1": ("att1", "first_attestation", "firstAttestation", "atts1", "att1_at", "att1At"),
    "att5": ("att5", "fifth_attestation", "fifthAttestation", "atts5", "att5_at", "att5At", "quorum_at", "quorumAt"),
    "released": ("released", "escrow_released", "escrowReleased", "credited", "poa_credited", "poaCredited", "both_paid", "bothPaid", "released_at", "releasedAt"),
}


def _pick(o, keys):
    for k in keys:
        v = o.get(k)
        if v is not None and v != "":
            return v
    return None


def _r1(x):
    return round(x * 10) / 10


def quorum_via_of(v):
    """0.7.7: how the 5th attestation was sent. "batch" (an attest-batch entry), "single" (a loose {kind:"att"} or the hosted attest-fill route) or None (unknown)."""
    x = re.sub(r"[\s_-]+", "", str(v if v is not None else "").lower())
    if x in ("batch", "attestbatch", "batched"):
        return "batch"
    if x in ("single", "loose", "hosted", "attestfill", "hostedattestfill"):
        return "single"
    return None


def release_mode_of(release_mode, now_s, activation_at=SWAP_RELEASE_ON_QUORUM_AT, quorum_at=None, quorum_via=None):
    """Resolve the release rule. Unknown or omitted release_mode is auto.
    0.7.6: in auto, a recorded 5th attestation (quorum_at, unix seconds) decides the rule: minepoa releases at the batch only for attest batches
    stamped at or after activation_at, so a fill that reached quorum before 12:00 PM PT Sat Dec 5 2026 still releases the old way (next re-derive
    or checkpoint bake), even when read after activation. Without quorum_at, auto follows now_s.
    0.7.7: quorum_via "single" (the 5th attestation was a loose attestation or came through the hosted attest-fill route) is next_walk in auto at any
    time: minepoa releases at the batch only for entries of an attest-batch (operator, forum 3660). "batch" or an unknown route keeps the rule above."""
    m = "auto" if release_mode is None or release_mode == "" else str(release_mode)
    if m in ("next_walk", "fifth_attestation"):
        return m
    if quorum_via == "single":
        return "next_walk"
    if quorum_at is not None:
        try:
            q = float(quorum_at)
            return "fifth_attestation" if q >= activation_at else "next_walk"
        except (TypeError, ValueError):
            pass
    return "fifth_attestation" if now_s >= activation_at else "next_walk"


#: 0.7.6: where a release is read. Only minepoa GET /api/swaps/<id> (state filled, with its fill txids) shows a release; epoch close records
#: carry no release field (only escrow_refunds), so they are never read as one.
RELEASE_SOURCE = {"path": "/api/swaps/<id>", "filled_state": "filled", "fields": ["state", "fill_txids"], "open_list_leave_seconds": 30,
                  "node_restart_lag_seconds": 1500, "not_from": "close records (escrow_refunds only, no release field)"}


def trade_timing(steps=None, now=None, release_mode=None, attestations=None, activation_at=SWAP_RELEASE_ON_QUORUM_AT, quorum_via=None):
    """trade_timing({take, receipt, broadcast, landed, fill, att1, att5, released}, now=..., release_mode=..., attestations=...):
    per-step timestamps, the observed durations between steps, and an eta for "both paid" (released: the seller has the SOL and the buyer has the POA). Pure.
    Each step accepts unix seconds, unix ms or an ISO string, plus aliases (take_accepted, receipt_signed, sol_landed, fill_recorded,
    first_attestation, fifth_attestation, escrow_released).
    release_mode: "next_walk" (release at the next full re-derive after the 5th attestation; the Dec 4 observed medians),
    "fifth_attestation" (post-activation: fill-to-release is fill-to-5th-attestation; once att5 is recorded, remaining is 0),
    or "auto" (the default): next_walk before 12:00 PM PT Sat Dec 5 2026, fifth_attestation at or after that instant.
    attestations: {n, k} (or payment_attestations / attestations_needed). When n >= k (k defaults to 5) and att5 is not recorded, att5 is treated as reached at now for the ETA only; no timestamp is invented in steps.
    quorum_via: "batch" or "single" (0.7.7): how the 5th attestation was sent. Only attest-batch entries release at the batch; "single" (a loose attestation or the
    hosted attest-fill route) is next_walk in auto. Omitted: unknown, see release_rule["via_note"].
    now: unix seconds."""
    o = steps if isinstance(steps, dict) else {}
    now_s = ts_seconds(o.get("now"))
    if now_s is None:
        now_s = float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else time.time()
    act_at = o.get("activation_at", activation_at)
    pinned = o.get("release_mode", release_mode)
    at = {s: ts_seconds(_pick(o, _ALIASES[s])) for s in TRADE_STEPS}
    att_in = attestations if isinstance(attestations, dict) else o.get("attestations")
    n = k = None
    att5_inferred = False
    if isinstance(att_in, dict):
        raw_n = att_in.get("n", att_in.get("paymentAttestations", att_in.get("payment_attestations")))
        raw_k = att_in.get("k", att_in.get("attestationsNeeded", att_in.get("attestations_needed")))
        try:
            n = float(raw_n) if raw_n is not None and raw_n != "" else None
        except (TypeError, ValueError):
            n = None
        try:
            k = 5 if raw_k is None or raw_k == "" else float(raw_k)
        except (TypeError, ValueError):
            k = 5
        if at["att5"] is None and n is not None and k is not None and k > 0 and n >= k:
            at["att5"] = now_s
            att5_inferred = True
    # 0.7.6: the batch that reached quorum decides the rule (pre-activation quorum releases the old way).
    quorum_at = at["att5"] if at["att5"] is not None and not att5_inferred else None
    q_via = quorum_via_of(o.get("quorum_via", o.get("quorumVia", o.get("att5_via", o.get("att5Via", quorum_via)))))
    mode = release_mode_of(pinned, now_s, act_at, quorum_at=quorum_at, quorum_via=q_via)
    auto_rule = pinned in (None, "", "auto")
    fill_post = at["fill"] is not None and at["fill"] >= act_at
    if quorum_at is not None:
        pre_q = quorum_at < act_at
    elif att5_inferred:
        pre_q = True if now_s < act_at else (False if fill_post else None)
    else:
        pre_q = False if (fill_post or now_s >= act_at) else None
    note = ("the 5th attestation was a single (loose or hosted attest-fill) attestation: only attest-batch entries release at the batch, so the release waits for the next re-derive or checkpoint bake; re-read /api/swaps/<id> until filled" if q_via == "single" and auto_rule
            else "quorum before activation: releases the old way, at the next re-derive or checkpoint bake; re-read /api/swaps/<id> until filled" if pre_q is True
            else "quorum reached, batch stamp unknown: if it was before activation the release waits for the next re-derive; re-read /api/swaps/<id> until filled" if pre_q is None and att5_inferred
            else "the attest batch that reaches 5 releases at once; pre-activation attestations count toward the 5" if mode == "fifth_attestation"
            else "before activation: release waits for the next full re-derive after the 5th attestation")
    release_rule = {"mode": mode, "auto": pinned in (None, "", "auto"), "activation_at": act_at, "activation_at_iso": _iso(act_at), "quorum_at": quorum_at,
                    "quorum_at_iso": _iso(quorum_at), "pre_activation_quorum": pre_q, "source": RELEASE_SOURCE["path"], "quorum_via": q_via, "batch_only": True,
                    "loose_off_from_epoch": LOOSE_ATTESTATION_OFF_FROM_EPOCH, "note": note,
                    "via_note": ("the 5th attestation was an attest-batch entry" if q_via == "batch"
                                 else "the 5th attestation was a single (loose or hosted attest-fill) attestation: it never releases at the batch" if q_via == "single"
                                 else "only attest-batch entries release at the batch; a single (loose or hosted attest-fill) 5th attestation still waits for the next re-derive. Pass quorum_via (batch or single) to say which")}
    steps_out = {}
    for s in TRADE_STEPS:
        hide = s == "att5" and att5_inferred
        steps_out[s] = {"at": None if hide else at[s], "at_iso": None if hide else _iso(at[s]), "recorded": False if hide else at[s] is not None}

    def dur(a, b):
        if at[a] is None or at[b] is None or (a == "att5" and att5_inferred) or (b == "att5" and att5_inferred):
            return None
        return _r1(at[b] - at[a])
    durations = {
        "take_to_receipt": dur("take", "receipt"), "receipt_to_broadcast": dur("receipt", "broadcast"), "receipt_to_landed": dur("receipt", "landed"),
        "broadcast_to_landed": dur("broadcast", "landed"), "landed_to_fill": dur("landed", "fill"), "take_to_fill": dur("take", "fill"),
        "fill_to_att1": dur("fill", "att1"), "fill_to_att5": dur("fill", "att5"), "att1_to_att5": dur("att1", "att5"),
        "att5_to_released": dur("att5", "released"), "fill_to_released": dur("fill", "released"), "take_to_both_paid": dur("take", "released"),
    }
    m = TRADE_STEP_MEDIANS_S
    on_quorum = mode == "fifth_attestation"
    if on_quorum:
        to_released = {"released": 0, "att5": 0, "att1": None, "fill": None, "landed": None, "broadcast": None, "receipt": None, "take": m["take_to_both_paid"]}
    else:
        to_released = {"released": 0, "att5": None, "att1": m["fill_to_released"] - m["fill_to_att1"], "fill": m["fill_to_released"],
                       "landed": m["landed_to_fill"] + m["fill_to_released"], "broadcast": m["landed_to_fill"] + m["fill_to_released"],
                       "receipt": m["receipt_to_landed"] + m["landed_to_fill"] + m["fill_to_released"], "take": m["take_to_both_paid"]}
    anchor = None
    for s in TRADE_STEPS:
        if at[s] is not None:
            anchor = s
    if at["released"] is not None:
        eta = {"target": "both_paid", "done": True, "anchor_step": "released", "anchor_at": at["released"], "median_remaining_seconds": 0,
               "eta_at": at["released"], "eta_at_iso": _iso(at["released"]), "elapsed_since_anchor_seconds": _r1(max(0, now_s - at["released"])),
               "remaining_seconds": 0, "overdue": False, "lower_bound": False, "release_mode": mode, "basis": "released recorded"}
    elif anchor is None:
        eta = {"target": "both_paid", "done": False, "anchor_step": None, "anchor_at": None, "median_remaining_seconds": None, "eta_at": None,
               "eta_at_iso": None, "elapsed_since_anchor_seconds": None, "remaining_seconds": None, "overdue": None, "lower_bound": False,
               "release_mode": mode, "basis": "no step recorded"}
    elif on_quorum and (anchor == "att5" or att5_inferred):
        elapsed = max(0, now_s - at["att5"])
        eta = {"target": "both_paid", "done": False, "anchor_step": "att5", "anchor_at": None if att5_inferred else at["att5"],
               "anchor_at_iso": None if att5_inferred else _iso(at["att5"]), "median_remaining_seconds": 0,
               "eta_at": now_s if att5_inferred else at["att5"], "eta_at_iso": _iso(now_s if att5_inferred else at["att5"]),
               "elapsed_since_anchor_seconds": _r1(elapsed), "remaining_seconds": 0, "overdue": False, "lower_bound": False, "release_mode": mode,
               "basis": "quorum reached (n of K); release is at the 5th attestation" if att5_inferred else "5th attestation recorded; release is at the 5th attestation"}
    else:
        med = to_released[anchor]
        elapsed = max(0, now_s - at[anchor])
        if med is None:
            pre_walk = (not on_quorum) and anchor == "att5"
            lower = None
            if on_quorum and anchor not in ("att1", "take", "att5"):
                lower = m["fill_to_att1"]
                if anchor in ("landed", "broadcast"):
                    lower += m["landed_to_fill"]
                elif anchor == "receipt":
                    lower += m["receipt_to_landed"] + m["landed_to_fill"]
            lower_at = None if lower is None else at[anchor] + lower
            eta = {"target": "both_paid", "done": False, "anchor_step": anchor, "anchor_at": at[anchor], "anchor_at_iso": _iso(at[anchor]),
                   "median_remaining_seconds": None, "eta_at": None, "eta_at_iso": None, "elapsed_since_anchor_seconds": _r1(elapsed),
                   "remaining_seconds": None, "overdue": None, "lower_bound": lower is not None, "lower_bound_seconds": lower,
                   "lower_bound_at": lower_at, "lower_bound_at_iso": _iso(lower_at), "release_mode": mode,
                   "basis": ("5th attestation recorded; release is at the next full re-derive (no bake-interval median)" if pre_walk else
                             "post-activation: fill-to-release is fill-to-5th-attestation; no fill-to-5th median yet (the 42:13 figure included the re-derive wait)")}
        else:
            eta_at = at[anchor] + med
            if anchor == "take":
                basis = ("pre-activation end-to-end median take to both paid (1:18:45); post-activation trades should be shorter once fill-to-5th is measured"
                         if on_quorum else "observed median take to both paid (1:18:45)")
            elif anchor == "att1":
                basis = "derived: fill to escrow/credit median minus fill to first attestation median"
            else:
                basis = f"observed medians chained from {anchor} to escrow/credit"
            eta = {"target": "both_paid", "done": False, "anchor_step": anchor, "anchor_at": at[anchor], "anchor_at_iso": _iso(at[anchor]),
                   "median_remaining_seconds": med, "eta_at": eta_at, "eta_at_iso": _iso(eta_at), "elapsed_since_anchor_seconds": _r1(elapsed),
                   "remaining_seconds": _r1(max(0, med - elapsed)), "overdue": elapsed > med, "lower_bound": False, "release_mode": mode, "basis": basis}
    out_of_order, prev = [], None
    for s in TRADE_STEPS:
        if at[s] is None or (s == "att5" and att5_inferred):
            continue
        if prev and at[s] < at[prev]:
            out_of_order.append(f"{s} is before {prev}")
        prev = s
    latest = anchor
    if att5_inferred and anchor == "att5":
        latest = "att1" if at["att1"] is not None else ("fill" if at["fill"] is not None else anchor)
    return {"steps": steps_out, "order": list(TRADE_STEPS), "latest_step": latest, "durations": durations, "medians": dict(m), "eta": eta,
            "out_of_order": out_of_order, "release_mode": mode, "release_rule": release_rule, "now": now_s, "read_only": True,
            "note": "medians from POASwap TIMINGS.md (11 fills); attestation and escrow figures are first-seen upper bounds (W6). From 12:00 PM PT Sat Dec 5 2026, release is at the 5th attestation (release_mode fifth_attestation). Pure: no route is called."}
