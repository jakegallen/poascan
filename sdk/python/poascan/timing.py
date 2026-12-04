"""0.6.9: trade timing helper (POASwap Dec 4 timings, 11 fills). Read only and pure: it records the per-step timestamps the caller
already has and estimates when the trade reaches "both paid" from the observed medians. No route is called.
Nothing here signs, holds a key or sends payment."""
import time

from .intents import ts_seconds, _iso

#: The steps of one trade, in order. broadcast and landed are the taker's payment on Solana (TIMINGS.md logs one column for both).
TRADE_STEPS = ("take", "receipt", "broadcast", "landed", "fill", "att1", "released")

#: Observed medians in seconds (POASwap TIMINGS.md, 11 fills, as of 07:45 PT Dec 4): take to receipt 1:57, receipt to SOL landed 0:50,
#: landed to fill 0:35, fill to first attestation 21:30, fill to escrow/credit 42:13, take to both paid 1:18:45.
#: The attestation and escrow steps are first-seen upper bounds (W6).
TRADE_STEP_MEDIANS_S = {"take_to_receipt": 117, "receipt_to_landed": 50, "landed_to_fill": 35, "fill_to_att1": 1290,
                        "fill_to_released": 2533, "take_to_both_paid": 4725}

_ALIASES = {
    "take": ("take", "take_accepted", "takeAccepted", "taken", "taken_at", "takenAt"),
    "receipt": ("receipt", "receipt_signed", "receiptSigned", "receipt_ready", "receiptReady", "receipt_at", "receiptAt"),
    "broadcast": ("broadcast", "payment_broadcast", "paymentBroadcast", "broadcast_at", "broadcastAt"),
    "landed": ("landed", "sol_landed", "solLanded", "payment_landed", "paymentLanded", "landed_at", "landedAt"),
    "fill": ("fill", "fill_recorded", "fillRecorded", "filled", "fill_at", "fillAt"),
    "att1": ("att1", "first_attestation", "firstAttestation", "atts1", "att1_at", "att1At"),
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


def trade_timing(steps=None, now=None):
    """trade_timing({take, receipt, broadcast, landed, fill, att1, released}, now=...): per-step timestamps, the observed durations between
    steps, and an eta for "both paid" (released: the seller has the SOL and the buyer has the POA). Pure.
    Each step accepts unix seconds, unix ms or an ISO string, plus aliases (take_accepted, receipt_signed, sol_landed, fill_recorded,
    first_attestation, escrow_released). eta: from the latest recorded step, add the median chain to released (from take: the end-to-end
    median 1:18:45; from later steps: receipt to landed 0:50, landed to fill 0:35, fill to escrow/credit 42:13). now: unix seconds."""
    o = steps if isinstance(steps, dict) else {}
    now_s = ts_seconds(o.get("now"))
    if now_s is None:
        now_s = float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else time.time()
    at = {s: ts_seconds(_pick(o, _ALIASES[s])) for s in TRADE_STEPS}
    steps_out = {s: {"at": at[s], "at_iso": _iso(at[s]), "recorded": at[s] is not None} for s in TRADE_STEPS}

    def dur(a, b):
        return _r1(at[b] - at[a]) if at[a] is not None and at[b] is not None else None
    durations = {
        "take_to_receipt": dur("take", "receipt"), "receipt_to_broadcast": dur("receipt", "broadcast"), "receipt_to_landed": dur("receipt", "landed"),
        "broadcast_to_landed": dur("broadcast", "landed"), "landed_to_fill": dur("landed", "fill"), "take_to_fill": dur("take", "fill"),
        "fill_to_att1": dur("fill", "att1"), "fill_to_released": dur("fill", "released"), "take_to_both_paid": dur("take", "released"),
    }
    m = TRADE_STEP_MEDIANS_S
    to_released = {
        "released": 0,
        "att1": m["fill_to_released"] - m["fill_to_att1"],
        "fill": m["fill_to_released"],
        "landed": m["landed_to_fill"] + m["fill_to_released"],
        "broadcast": m["landed_to_fill"] + m["fill_to_released"],
        "receipt": m["receipt_to_landed"] + m["landed_to_fill"] + m["fill_to_released"],
        "take": m["take_to_both_paid"],
    }
    anchor = None
    for s in TRADE_STEPS:
        if at[s] is not None:
            anchor = s
    if at["released"] is not None:
        eta = {"target": "both_paid", "done": True, "anchor_step": "released", "anchor_at": at["released"], "median_remaining_seconds": 0,
               "eta_at": at["released"], "eta_at_iso": _iso(at["released"]), "elapsed_since_anchor_seconds": _r1(max(0, now_s - at["released"])),
               "remaining_seconds": 0, "overdue": False, "basis": "released recorded"}
    elif anchor is None:
        eta = {"target": "both_paid", "done": False, "anchor_step": None, "anchor_at": None, "median_remaining_seconds": None, "eta_at": None,
               "eta_at_iso": None, "elapsed_since_anchor_seconds": None, "remaining_seconds": None, "overdue": None, "basis": "no step recorded"}
    else:
        med = to_released[anchor]
        elapsed = max(0, now_s - at[anchor])
        eta_at = at[anchor] + med
        basis = ("observed median take to both paid (1:18:45)" if anchor == "take" else
                 "derived: fill to escrow/credit median minus fill to first attestation median" if anchor == "att1" else
                 f"observed medians chained from {anchor} to escrow/credit")
        eta = {"target": "both_paid", "done": False, "anchor_step": anchor, "anchor_at": at[anchor], "anchor_at_iso": _iso(at[anchor]),
               "median_remaining_seconds": med, "eta_at": eta_at, "eta_at_iso": _iso(eta_at), "elapsed_since_anchor_seconds": _r1(elapsed),
               "remaining_seconds": _r1(max(0, med - elapsed)), "overdue": elapsed > med, "basis": basis}
    out_of_order, prev = [], None
    for s in TRADE_STEPS:
        if at[s] is None:
            continue
        if prev and at[s] < at[prev]:
            out_of_order.append(f"{s} is before {prev}")
        prev = s
    return {"steps": steps_out, "order": list(TRADE_STEPS), "latest_step": anchor, "durations": durations, "medians": dict(m), "eta": eta,
            "out_of_order": out_of_order, "now": now_s, "read_only": True,
            "note": "medians from POASwap TIMINGS.md (11 fills); attestation and escrow figures are first-seen upper bounds (W6). Pure: no route is called."}
