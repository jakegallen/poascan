// 0.6.9: trade timing helper (POASwap Dec 4 timings, 11 fills). Read only and pure: it records the per-step timestamps the caller
// already has and estimates when the trade reaches "both paid" from the observed medians. No route is called.
// Nothing here signs, holds a key or sends payment. Browser safe: no node: imports.
import { tsSeconds } from "./intents.js";

const isoOf = (s) => (s == null ? null : new Date(s * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"));
const round1 = (x) => Math.round(x * 10) / 10;

/** The steps of one trade, in order. broadcast and landed are the taker's payment on Solana (TIMINGS.md logs one column for both). */
export const TRADE_STEPS = Object.freeze(["take", "receipt", "broadcast", "landed", "fill", "att1", "released"]);

/**
 * Observed medians in seconds (POASwap TIMINGS.md, 11 fills, as of 07:45 PT Dec 4):
 * take to receipt 1:57, receipt to SOL landed 0:50, landed to fill 0:35, fill to first attestation 21:30,
 * fill to escrow/credit 42:13, take to both paid 1:18:45. The attestation and escrow steps are first-seen upper bounds (W6).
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
  released: ["released", "escrowReleased", "escrow_released", "credited", "poaCredited", "poa_credited", "bothPaid", "both_paid", "releasedAt", "released_at"],
};

const pick = (o, keys) => { for (const k of keys) if (o[k] !== undefined && o[k] !== null && o[k] !== "") return o[k]; return null; };

/**
 * tradeTiming({ take, receipt, broadcast, landed, fill, att1, released }, { now }): per-step timestamps, the observed durations between
 * steps, and an ETA for "both paid" (released: the seller has the SOL and the buyer has the POA). Pure.
 * Each step accepts unix seconds, unix ms or an ISO string; aliases such as takeAccepted, receiptSigned, solLanded, fillRecorded,
 * firstAttestation and escrowReleased are accepted. eta: from the latest recorded step, add the median chain to released
 * (take -> both paid uses the end-to-end median 1:18:45; later steps use receipt to landed 0:50, landed to fill 0:35 and
 * fill to escrow/credit 42:13). elapsedSinceAnchorSeconds and overdue say how far past the median the trade already is.
 */
export function tradeTiming(steps = {}, { now = Date.now } = {}) {
  const o = steps && typeof steps === "object" ? steps : {};
  const nowRaw = o.now ?? (typeof now === "function" ? now() : now);
  const nowS = tsSeconds(nowRaw) ?? Date.now() / 1000;
  const at = {};
  for (const s of TRADE_STEPS) at[s] = tsSeconds(pick(o, ALIASES[s]));
  const stepsOut = {};
  for (const s of TRADE_STEPS) stepsOut[s] = { at: at[s], atIso: isoOf(at[s]), recorded: at[s] != null };

  const dur = (a, b) => (at[a] != null && at[b] != null ? round1(at[b] - at[a]) : null);
  const durations = {
    takeToReceipt: dur("take", "receipt"),
    receiptToBroadcast: dur("receipt", "broadcast"),
    receiptToLanded: dur("receipt", "landed"),
    broadcastToLanded: dur("broadcast", "landed"),
    landedToFill: dur("landed", "fill"),
    takeToFill: dur("take", "fill"),
    fillToAtt1: dur("fill", "att1"),
    fillToReleased: dur("fill", "released"),
    takeToBothPaid: dur("take", "released"),
  };

  const M = TRADE_STEP_MEDIANS_S;
  const TO_RELEASED = {
    released: 0,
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
      elapsedSinceAnchorSeconds: round1(Math.max(0, nowS - at.released)), remainingSeconds: 0, overdue: false, basis: "released recorded" };
  } else if (anchor == null) {
    eta = { target: "both_paid", done: false, anchorStep: null, anchorAt: null, medianRemainingSeconds: null, etaAt: null, etaAtIso: null,
      elapsedSinceAnchorSeconds: null, remainingSeconds: null, overdue: null, basis: "no step recorded" };
  } else {
    const med = TO_RELEASED[anchor];
    const elapsed = Math.max(0, nowS - at[anchor]);
    const etaAt = at[anchor] + med;
    eta = { target: "both_paid", done: false, anchorStep: anchor, anchorAt: at[anchor], anchorAtIso: isoOf(at[anchor]), medianRemainingSeconds: med, etaAt, etaAtIso: isoOf(etaAt),
      elapsedSinceAnchorSeconds: round1(elapsed), remainingSeconds: round1(Math.max(0, med - elapsed)), overdue: elapsed > med,
      basis: anchor === "take" ? "observed median take to both paid (1:18:45)" : anchor === "att1" ? "derived: fill to escrow/credit median minus fill to first attestation median"
        : `observed medians chained from ${anchor} to escrow/credit` };
  }
  const outOfOrder = [];
  let prev = null;
  for (const s of TRADE_STEPS) {
    if (at[s] == null) continue;
    if (prev && at[s] < at[prev]) outOfOrder.push(`${s} is before ${prev}`);
    prev = s;
  }
  return { steps: stepsOut, order: [...TRADE_STEPS], latestStep: anchor, durations, medians: { ...M }, eta, outOfOrder,
    now: nowS, readOnly: true, note: "medians from POASwap TIMINGS.md (11 fills); attestation and escrow figures are first-seen upper bounds (W6). Pure: no route is called." };
}
