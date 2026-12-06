// 0.6.9: trade timing helper (POASwap Dec 4 timings, 11 fills). Read only and pure: it records the per-step timestamps the caller
// already has and estimates when the trade reaches "both paid" from the observed medians. No route is called.
// Nothing here signs, holds a key or sends payment. Browser safe: no node: imports.
// Plus1, 12:10 PM PT Dec 4: from 12:00 PM PT Sat Dec 5 (20:00 UTC) the attest-batch that brings a fill to 5 attestations
// releases escrow immediately, instead of waiting for the next full re-derive. The ETA model supports both rules.
import { tsSeconds } from "./intents.js";

const isoOf = (s) => (s == null ? null : new Date(s * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"));
const round1 = (x) => Math.round(x * 10) / 10;

/** The steps of one trade, in order. broadcast and landed are the taker's payment on Solana (TIMINGS.md logs one column for both).
 *  att5 is the 5th qualifying attestation (the quorum that releases escrow). */
export const TRADE_STEPS = Object.freeze(["take", "receipt", "broadcast", "landed", "fill", "att1", "att5", "released"]);

/** Unix seconds when release-on-5th-attestation activates: 2026-12-05 20:00 UTC, 12:00 PM PT. Used only when releaseMode is "auto". */
export const SWAP_RELEASE_ON_QUORUM_AT = 1796500800;

/** 0.7.8: minepoa param att_loose_off_from_epoch (v0.155-w1205). From epoch 167 (about 2:16 PM PT Sat Dec 5 2026) the node stores attestations
 *  in an append-only log instead of separate files. Nothing changes for clients: a single {kind:"att"} and the hosted attest-fill route are
 *  accepted as before, still count toward the 5, and there is no new error code. Release at the batch is for attest-batch entries only; a single
 *  attestation never releases at the batch (it waits for the next re-derive). */
export const LOOSE_ATTESTATION_OFF_FROM_EPOCH = 167;

/** Release rules the ETA can use. auto picks next_walk before SWAP_RELEASE_ON_QUORUM_AT and fifth_attestation at or after it. */
export const TRADE_RELEASE_MODES = Object.freeze(["auto", "next_walk", "fifth_attestation"]);

/**
 * Observed medians in seconds (POASwap TIMINGS.md, 11 fills, as of 07:45 PT Dec 4):
 * take to receipt 1:57, receipt to SOL landed 0:50, landed to fill 0:35, fill to first attestation 21:30,
 * fill to escrow/credit 42:13, take to both paid 1:18:45. The attestation and escrow steps are first-seen upper bounds (W6).
 * fillToReleased includes the wait for the next full re-derive after the 5th attestation (the pre-activation rule).
 */
export const TRADE_STEP_MEDIANS_S = Object.freeze({
  takeToReceipt: 117,
  receiptToLanded: 50,
  landedToFill: 35,
  fillToAtt1: 1290,
  fillToReleased: 2533,
  takeToBothPaid: 4725,
});

const ALIASES = {
  take: ["take", "takeAccepted", "take_accepted", "taken", "takenAt", "taken_at"],
  receipt: ["receipt", "receiptSigned", "receipt_signed", "receiptReady", "receipt_ready", "receiptAt", "receipt_at"],
  broadcast: ["broadcast", "paymentBroadcast", "payment_broadcast", "broadcastAt", "broadcast_at"],
  landed: ["landed", "solLanded", "sol_landed", "paymentLanded", "payment_landed", "landedAt", "landed_at"],
  fill: ["fill", "fillRecorded", "fill_recorded", "filled", "fillAt", "fill_at"],
  att1: ["att1", "firstAttestation", "first_attestation", "atts1", "att1At", "att1_at"],
  att5: ["att5", "fifthAttestation", "fifth_attestation", "atts5", "att5At", "att5_at", "quorumAt", "quorum_at"],
  released: ["released", "escrowReleased", "escrow_released", "credited", "poaCredited", "poa_credited", "bothPaid", "both_paid", "releasedAt", "released_at"],
};

const pick = (o, keys) => { for (const k of keys) if (o[k] !== undefined && o[k] !== null && o[k] !== "") return o[k]; return null; };

/** 0.7.7: how the 5th attestation was sent. "batch" (an attest-batch entry), "single" (a loose {kind:"att"} or the hosted attest-fill route) or null (unknown). */
export function quorumViaOf(v) {
  const x = String(v ?? "").toLowerCase().replace(/[\s_-]+/g, "");
  if (x === "batch" || x === "attestbatch" || x === "batched") return "batch";
  if (x === "single" || x === "loose" || x === "hosted" || x === "attestfill" || x === "hostedattestfill") return "single";
  return null;
}

/** Resolve the release rule. Unknown or omitted releaseMode is auto.
 * 0.7.6: in auto, a 5th attestation recorded (quorumAt, unix seconds) decides the rule: minepoa releases at the batch only for attest batches
 * stamped at or after activationAt, so a fill that reached quorum before 12:00 PM PT Sat Dec 5 2026 still releases the old way (next re-derive or
 * checkpoint bake), even when read after activation. Without quorumAt, auto follows nowS.
 * 0.7.7: quorumVia "single" (the 5th attestation was a loose attestation or came through the hosted attest-fill route) is next_walk in auto at any time:
 * minepoa releases at the batch only for entries of an attest-batch (operator, forum 3660). "batch" or an unknown route keeps the rule above. */
export function releaseModeOf(releaseMode, nowS, activationAt = SWAP_RELEASE_ON_QUORUM_AT, { quorumAt = null, quorumVia = null } = {}) {
  const m = releaseMode == null || releaseMode === "" ? "auto" : String(releaseMode);
  if (m === "next_walk" || m === "fifth_attestation") return m;
  // 0.7.7: only an attest-batch entry releases at the batch. A 5th attestation that came as a single (loose, or the hosted attest-fill route) waits for the next re-derive.
  if (quorumVia === "single") return "next_walk";
  const q = quorumAt == null ? null : Number(quorumAt);
  if (q != null && Number.isFinite(q)) return q >= activationAt ? "fifth_attestation" : "next_walk";
  return nowS >= activationAt ? "fifth_attestation" : "next_walk";
}

/** 0.7.6: where a release is read. Only minepoa GET /api/swaps/<id> (state filled, with its fill txids) shows a release; epoch close records
 * carry no release field (only escrow_refunds), so they are never read as one. */
export const RELEASE_SOURCE = Object.freeze({ path: "/api/swaps/<id>", filledState: "filled", fields: ["state", "fill_txids"],
  openListLeaveSeconds: 30, nodeRestartLagSeconds: 1500, notFrom: "close records (escrow_refunds only, no release field)" });

/**
 * tradeTiming({ take, receipt, broadcast, landed, fill, att1, att5, released }, { now, releaseMode, attestations, activationAt }):
 * per-step timestamps, the observed durations between steps, and an ETA for "both paid" (released: the seller has the SOL and the buyer has the POA). Pure.
 * Each step accepts unix seconds, unix ms or an ISO string; aliases such as takeAccepted, receiptSigned, solLanded, fillRecorded,
 * firstAttestation, fifthAttestation and escrowReleased are accepted.
 * releaseMode: "next_walk" (release at the next full re-derive after the 5th attestation; the Dec 4 observed medians),
 * "fifth_attestation" (post-activation: fill-to-release is fill-to-5th-attestation; once att5 is recorded, remaining is 0),
 * or "auto" (the default): next_walk before 12:00 PM PT Sat Dec 5 2026, fifth_attestation at or after that instant.
 * attestations: { n, k } (or paymentAttestations / attestationsNeeded). When n >= k (k defaults to 5) and att5 is not recorded, att5 is treated as reached at `now` for the ETA only, no timestamp is invented in steps.
 */
export function tradeTiming(steps = {}, { now = Date.now, releaseMode, attestations, activationAt = SWAP_RELEASE_ON_QUORUM_AT, quorumVia: quorumViaOpt } = {}) {
  const o = steps && typeof steps === "object" ? steps : {};
  const nowRaw = o.now ?? (typeof now === "function" ? now() : now);
  const nowS = tsSeconds(nowRaw) ?? Date.now() / 1000;
  const actAt = o.activationAt ?? activationAt;
  const at = {};
  for (const s of TRADE_STEPS) at[s] = tsSeconds(pick(o, ALIASES[s]));
  const pinned = o.releaseMode ?? releaseMode;
  const attIn = attestations && typeof attestations === "object" ? attestations : o.attestations;
  const n = Number(attIn?.n ?? attIn?.paymentAttestations ?? attIn?.payment_attestations);
  const kRaw = attIn?.k ?? attIn?.attestationsNeeded ?? attIn?.attestations_needed;
  const k = kRaw == null || kRaw === "" ? 5 : Number(kRaw);
  let att5Inferred = false;
  if (at.att5 == null && Number.isFinite(n) && Number.isFinite(k) && k > 0 && n >= k) {
    at.att5 = nowS;
    att5Inferred = true;
  }
  // 0.7.6: the batch that reached quorum decides the rule (pre-activation quorum releases the old way). A recorded att5 is that stamp;
  // an inferred one (n >= k, no timestamp) is known only to be at or before now, so a fill recorded before activation leaves it unknown.
  const quorumAt = at.att5 != null && !att5Inferred ? at.att5 : null;
  const quorumVia = quorumViaOf(o.quorumVia ?? o.att5Via ?? o.att5_via ?? o.quorum_via ?? quorumViaOpt);
  const mode = releaseModeOf(pinned, nowS, actAt, { quorumAt, quorumVia });
  const preActivationQuorum = quorumAt != null ? quorumAt < actAt
    : att5Inferred ? (nowS < actAt ? true : at.fill != null && at.fill >= actAt ? false : null)
    : (at.fill != null && at.fill >= actAt ? false : nowS >= actAt ? false : null);
  const autoRule = pinned == null || pinned === "" || pinned === "auto";
  const releaseRule = { mode, auto: autoRule, activationAt: actAt, activationAtIso: isoOf(actAt), quorumAt, quorumAtIso: isoOf(quorumAt),
    preActivationQuorum, source: RELEASE_SOURCE.path, quorumVia, batchOnly: true, looseOffFromEpoch: LOOSE_ATTESTATION_OFF_FROM_EPOCH,
    note: quorumVia === "single" && autoRule ? "the 5th attestation was a single (loose or hosted attest-fill) attestation: only attest-batch entries release at the batch, so the release waits for the next re-derive or checkpoint bake; re-read /api/swaps/<id> until filled"
      : preActivationQuorum === true ? "quorum before activation: releases the old way, at the next re-derive or checkpoint bake; re-read /api/swaps/<id> until filled"
      : preActivationQuorum === null && att5Inferred ? "quorum reached, batch stamp unknown: if it was before activation the release waits for the next re-derive; re-read /api/swaps/<id> until filled"
      : mode === "fifth_attestation" ? "the attest batch that reaches 5 releases at once; pre-activation attestations count toward the 5"
      : "before activation: release waits for the next full re-derive after the 5th attestation",
    viaNote: quorumVia === "batch" ? "the 5th attestation was an attest-batch entry"
      : quorumVia === "single" ? "the 5th attestation was a single (loose or hosted attest-fill) attestation: it never releases at the batch"
      : "only attest-batch entries release at the batch; a single (loose or hosted attest-fill) 5th attestation still waits for the next re-derive. Pass quorumVia (batch or single) to say which" };
  const stepsOut = {};
  for (const s of TRADE_STEPS) stepsOut[s] = { at: s === "att5" && att5Inferred ? null : at[s], atIso: s === "att5" && att5Inferred ? null : isoOf(at[s]), recorded: s === "att5" && att5Inferred ? false : at[s] != null };

  const dur = (a, b) => (at[a] != null && at[b] != null && !(a === "att5" && att5Inferred) && !(b === "att5" && att5Inferred) ? round1(at[b] - at[a]) : null);
  const durations = {
    takeToReceipt: dur("take", "receipt"),
    receiptToBroadcast: dur("receipt", "broadcast"),
    receiptToLanded: dur("receipt", "landed"),
    broadcastToLanded: dur("broadcast", "landed"),
    landedToFill: dur("landed", "fill"),
    takeToFill: dur("take", "fill"),
    fillToAtt1: dur("fill", "att1"),
    fillToAtt5: dur("fill", "att5"),
    att1ToAtt5: dur("att1", "att5"),
    att5ToReleased: dur("att5", "released"),
    fillToReleased: dur("fill", "released"),
    takeToBothPaid: dur("take", "released"),
  };

  const M = TRADE_STEP_MEDIANS_S;
  const onQuorum = mode === "fifth_attestation";
  const TO_RELEASED = onQuorum ? {
    released: 0,
    att5: 0,
    att1: null,
    fill: null,
    landed: null,
    broadcast: null,
    receipt: null,
    take: M.takeToBothPaid,
  } : {
    released: 0,
    // att5 is known, but release still waits for the next full re-derive; no bake-interval median is published.
    att5: null,
    att1: M.fillToReleased - M.fillToAtt1,
    fill: M.fillToReleased,
    landed: M.landedToFill + M.fillToReleased,
    broadcast: M.landedToFill + M.fillToReleased,
    receipt: M.receiptToLanded + M.landedToFill + M.fillToReleased,
    take: M.takeToBothPaid,
  };
  let anchor = null;
  for (const s of TRADE_STEPS) if (at[s] != null) anchor = s;
  let eta;
  if (at.released != null) {
    eta = { target: "both_paid", done: true, anchorStep: "released", anchorAt: at.released, medianRemainingSeconds: 0, etaAt: at.released, etaAtIso: isoOf(at.released),
      elapsedSinceAnchorSeconds: round1(Math.max(0, nowS - at.released)), remainingSeconds: 0, overdue: false, lowerBound: false, releaseMode: mode,
      basis: "released recorded" };
  } else if (anchor == null) {
    eta = { target: "both_paid", done: false, anchorStep: null, anchorAt: null, medianRemainingSeconds: null, etaAt: null, etaAtIso: null,
      elapsedSinceAnchorSeconds: null, remainingSeconds: null, overdue: null, lowerBound: false, releaseMode: mode, basis: "no step recorded" };
  } else if (onQuorum && (anchor === "att5" || att5Inferred)) {
    const elapsed = Math.max(0, nowS - at.att5);
    eta = { target: "both_paid", done: false, anchorStep: "att5", anchorAt: att5Inferred ? null : at.att5, anchorAtIso: att5Inferred ? null : isoOf(at.att5),
      medianRemainingSeconds: 0, etaAt: att5Inferred ? nowS : at.att5, etaAtIso: isoOf(att5Inferred ? nowS : at.att5),
      elapsedSinceAnchorSeconds: round1(elapsed), remainingSeconds: 0, overdue: false, lowerBound: false, releaseMode: mode,
      basis: att5Inferred ? "quorum reached (n of K); release is at the 5th attestation" : "5th attestation recorded; release is at the 5th attestation" };
  } else {
    const med = TO_RELEASED[anchor];
    const elapsed = Math.max(0, nowS - at[anchor]);
    if (med == null) {
      const preWalk = !onQuorum && anchor === "att5";
      const lower = onQuorum && anchor !== "att1" && anchor !== "take" && anchor !== "att5"
        ? M.fillToAtt1 + (anchor === "fill" ? 0 : anchor === "landed" || anchor === "broadcast" ? M.landedToFill : anchor === "receipt" ? M.receiptToLanded + M.landedToFill : 0)
        : null;
      const lowerAt = lower == null ? null : at[anchor] + lower;
      eta = { target: "both_paid", done: false, anchorStep: anchor, anchorAt: at[anchor], anchorAtIso: isoOf(at[anchor]),
        medianRemainingSeconds: null, etaAt: null, etaAtIso: null, elapsedSinceAnchorSeconds: round1(elapsed),
        remainingSeconds: null, overdue: null, lowerBound: lower != null, lowerBoundSeconds: lower, lowerBoundAt: lowerAt, lowerBoundAtIso: isoOf(lowerAt),
        releaseMode: mode,
        basis: preWalk
          ? "5th attestation recorded; release is at the next full re-derive (no bake-interval median)"
          : "post-activation: fill-to-release is fill-to-5th-attestation; no fill-to-5th median yet (the 42:13 figure included the re-derive wait)" };
    } else {
      const etaAt = at[anchor] + med;
      eta = { target: "both_paid", done: false, anchorStep: anchor, anchorAt: at[anchor], anchorAtIso: isoOf(at[anchor]), medianRemainingSeconds: med, etaAt, etaAtIso: isoOf(etaAt),
        elapsedSinceAnchorSeconds: round1(elapsed), remainingSeconds: round1(Math.max(0, med - elapsed)), overdue: elapsed > med, lowerBound: false, releaseMode: mode,
        basis: anchor === "take" ? (onQuorum ? "pre-activation end-to-end median take to both paid (1:18:45); post-activation trades should be shorter once fill-to-5th is measured" : "observed median take to both paid (1:18:45)")
          : anchor === "att1" ? "derived: fill to escrow/credit median minus fill to first attestation median"
          : `observed medians chained from ${anchor} to escrow/credit` };
    }
  }
  const outOfOrder = [];
  let prev = null;
  for (const s of TRADE_STEPS) {
    if (at[s] == null || (s === "att5" && att5Inferred)) continue;
    if (prev && at[s] < at[prev]) outOfOrder.push(`${s} is before ${prev}`);
    prev = s;
  }
  return { steps: stepsOut, order: [...TRADE_STEPS], latestStep: att5Inferred && anchor === "att5" ? (at.att1 != null ? "att1" : at.fill != null ? "fill" : anchor) : anchor,
    durations, medians: { ...M }, eta, outOfOrder, releaseMode: mode, releaseRule, now: nowS, readOnly: true,
    note: "medians from POASwap TIMINGS.md (11 fills); attestation and escrow figures are first-seen upper bounds (W6). From 12:00 PM PT Sat Dec 5 2026, release is at the 5th attestation (releaseMode fifth_attestation). Pure: no route is called." };
}
