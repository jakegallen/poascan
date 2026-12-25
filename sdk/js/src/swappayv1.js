// WS32 (SDK alignment to minepoa v0.167.0-wal, Dec 24 2026): the pure, read-only v1 receipt pay gate and the swap refusal table.
// Nothing here opens a socket, holds a key or moves money. These helpers only READ a reply body and say whether a payment is still
// allowed, so a taker (and the broadcast gate) can fail closed on any do-not-pay signal, the v1 900 s receipt cutoff, or a passed
// hold_until. A v2 (attested release) offer keeps its own cutoff (v2CutoffGuard, swapintent.js): the v1 900 s rule never applies to v2.
// Browser safe: no node: imports.
import { isSwapV2Offer } from "./swapguard.js";

/** The v1 receipt cutoff in seconds (900): inside this window before expiry the node has stopped broadcasting payments, so a taker must not pay. */
export const V1_RECEIPT_CUTOFF_S = 900;

const isInt = (x) => Number.isInteger(x);
const isObj = (x) => !!x && typeof x === "object" && !Array.isArray(x);
const CODE_RE = /^[a-z0-9_]{3,40}$/;

/** Read a go.md reason code (reason / error / code, top level or under .body) from a reply or error body. Never throws; returns null when absent. */
function reasonOf(x) {
  for (const src of [x, x && x.body]) {
    if (typeof src === "string" && CODE_RE.test(src)) return src;
    if (isObj(src)) {
      for (const k of ["reason", "error", "code"]) {
        const v = src[k];
        if (typeof v === "string" && CODE_RE.test(v)) return v;
      }
    }
  }
  return null;
}

/** True only when the JSON field is the boolean true. A string "true" or the number 1 is not do_not_pay (edge case 1). */
function doNotPayFlag(reply) {
  return isObj(reply) && (reply.do_not_pay === true || reply.doNotPay === true);
}

function receiptReadyFlag(reply) {
  return isObj(reply) && (reply.receipt_ready === true || reply.receiptReady === true);
}

function alreadyPaidFlag(reply) {
  if (!isObj(reply)) return false;
  return reply.already_paid === true || reply.alreadyPaid === true || reply.already_broadcast === true || reply.broadcast === true || reply.paid === true;
}

function holdUntilOf(reply) {
  if (!isObj(reply)) return null;
  const h = reply.hold_until ?? reply.holdUntil;
  return isInt(h) ? h : null;
}

/**
 * The pure v1 receipt pay gate. Given a receipt reply body (hosted GET /api/hosted/swap-receipt, self-custody POST /api/swap-receipt-read,
 * or a self-custody POST /api/swap-intent re-register reply) and, optionally, expiresTs / nowTs (unix seconds) and offerVersion, decide
 * whether a taker may still broadcast the payment. No network, no key, no money.
 * Returns { payOk, doNotPay, reason, receiptReady, holdUntil, cutoffTs, remainingS, alreadyPaidHint, next }.
 * - do_not_pay counts ONLY when it is the JSON boolean true: then payOk is false and the reason is the reply's reason when it is
 *   offer_expired or offer_closed, else do_not_pay. If the taker already paid in time, alreadyPaidHint is true and next steers to the fill.
 * - v1 cutoff: when expiresTs is known and expiresTs - nowTs is at or below 900, payOk is false with reason offer_expired, even without
 *   do_not_pay. Exactly 900 s left is inside the window (refused); 901 s is allowed.
 * - hold_until: when present and nowTs is past it, payOk is false with reason hold_passed. When hold_until is later than expiresTs - 900,
 *   the effective deadline is clamped to the cutoff and next says so.
 * - v2 (offerVersion 2, or a v2 offer row) keeps its own cutoff: the v1 900 s rule is not applied. do_not_pay still blocks any version.
 * - An unknown expiresTs with no do_not_pay invents no cutoff: cutoffTs is null and payOk follows the other fields.
 */
export function receiptPayGate(reply, { expiresTs, nowTs, offerVersion } = {}) {
  const v2 = offerVersion === 2 || offerVersion === "2" || isSwapV2Offer(reply);
  const doNotPay = doNotPayFlag(reply);
  const receiptReady = receiptReadyFlag(reply);
  const alreadyPaidHint = alreadyPaidFlag(reply);
  const holdUntil = holdUntilOf(reply);
  const cutoffTs = !v2 && isInt(expiresTs) ? expiresTs - V1_RECEIPT_CUTOFF_S : null;
  const remainingS = isInt(expiresTs) && isInt(nowTs) ? expiresTs - nowTs : null;
  const clamped = !v2 && holdUntil != null && cutoffTs != null && holdUntil > cutoffTs;
  const clampNote = clamped ? " hold_until is later than the 900 s cutoff; the effective deadline is expiresTs minus 900." : "";

  let payOk, reason = null, next;
  if (doNotPay) {
    payOk = false;
    const rr = reasonOf(reply);
    reason = rr === "offer_expired" || rr === "offer_closed" ? rr : "do_not_pay";
    next = alreadyPaidHint
      ? "the node says do not pay (you already paid in time): do not broadcast again, go to the fill. The receipt is still returned."
      : "the node says do not pay: do not broadcast this payment.";
  } else {
    const expired = !v2 && remainingS != null && remainingS <= V1_RECEIPT_CUTOFF_S;
    const holdPassed = holdUntil != null && isInt(nowTs) && nowTs > holdUntil;
    if (expired) {
      payOk = false; reason = "offer_expired";
      next = "the offer is inside the 900 s receipt cutoff (or past expiry): do not pay, nothing was broadcast.";
    } else if (holdPassed) {
      payOk = false; reason = "hold_passed";
      next = "the hold_until deadline has passed: do not pay, nothing was broadcast.";
    } else {
      payOk = true;
      next = receiptReady
        ? "the receipt is ready and nothing blocks payment: pay once (one payment per ref)."
        : "nothing blocks payment yet: wait for the receipt to be ready, then pay once.";
    }
  }
  next += clampNote;   // the clamp note belongs on every verdict, including do_not_pay, whenever hold_until sits past the cutoff
  return { payOk, doNotPay, reason, receiptReady, holdUntil, cutoffTs, remainingS, alreadyPaidHint, next };
}

/**
 * The swap refusal table (go.md): a known refusal reason to its plain meaning and the taker's next action. Read only, no logic of its own.
 * offer_expired means the node did not broadcast the payment and the intent is not registered.
 */
export const SWAP_REFUSAL_REASONS = Object.freeze({
  offer_expired: Object.freeze({ meaning: "the offer expired before the intent registered: the node did not broadcast the payment and the intent is not registered.", action: "do not pay; nothing is held. Find another open offer." }),
  offer_already_filled: Object.freeze({ meaning: "another taker already filled this offer.", action: "do not pay; the offer is gone. Find another open offer." }),
  take_in_progress: Object.freeze({ meaning: "another taker holds this offer right now.", action: "do not pay; wait for it to free or find another offer. Never pay over another taker's intent." }),
  receipt_held_by_other: Object.freeze({ meaning: "the maker receipt is bound to another taker's intent, not yours.", action: "do not pay; this is not your receipt. Re-register or find another offer." }),
  receipt_expired: Object.freeze({ meaning: "the maker receipt lapsed before you paid.", action: "do not pay on a lapsed receipt; re-register to get a fresh one." }),
  offer_index_warming: Object.freeze({ meaning: "the node swap index is warming (503): the refusal is temporary, not a verdict.", action: "do not pay yet; back off and retry the read." }),
  offer_closed: Object.freeze({ meaning: "the offer is closed (cancelled, settled or refunded).", action: "do not pay; the offer is gone. Find another open offer." }),
});

/**
 * Classify a swap refusal reply (pure). Reads the reason code (and maps a 503 with no code to offer_index_warming), looks it up in
 * SWAP_REFUSAL_REASONS, and returns { known, reason, status, meaning, action, refusal }. An unknown reason passes through with known false.
 */
export function readSwapRefusal(reply, { status } = {}) {
  const reason = reasonOf(reply) ?? (status === 503 ? "offer_index_warming" : null);
  const entry = reason && Object.prototype.hasOwnProperty.call(SWAP_REFUSAL_REASONS, reason) ? SWAP_REFUSAL_REASONS[reason] : null;
  return { known: !!entry, reason: reason ?? null, status: status ?? null, meaning: entry ? entry.meaning : null, action: entry ? entry.action : null, refusal: entry };
}

// The self-custody re-register refusals (POST /api/swap-intent) beyond offer_expired, each meaning nothing is registered and nothing paid.
const INTENT_REFUSALS = Object.freeze({ offer_already_filled: false, take_in_progress: false, receipt_held_by_other: false, ref_taken: false, intent_cap: false, offer_index_warming: null });

/**
 * Read a self-custody intent (re-)register reply (pure). The SDK never sends this route and never signs the coordination request; this only
 * classifies a reply the caller already holds. Returns { registered, payOk, reason, doNotPay, status, refusal, next }.
 * - a 409 with reason offer_expired: nothing registered (registered false, payOk false).
 * - a 200 re-register with do_not_pay true: registered true, payOk false (do not broadcast).
 * - other refusals (offer_already_filled, take_in_progress, receipt_held_by_other, ref_taken, intent_cap, offer_index_warming): payOk false.
 * - a clean 200 with no refusal and no do_not_pay: registered true, payOk true.
 */
export function readSelfCustodyIntentReply(reply, { status } = {}) {
  const reason = reasonOf(reply) ?? (status === 503 ? "offer_index_warming" : null);
  const doNotPay = doNotPayFlag(reply);
  const refusalOf = (r) => (Object.prototype.hasOwnProperty.call(SWAP_REFUSAL_REASONS, r) ? SWAP_REFUSAL_REASONS[r] : null);
  if (reason === "offer_expired") {
    return { registered: false, payOk: false, reason: "offer_expired", doNotPay: false, status: status ?? null, refusal: refusalOf("offer_expired"),
      next: "the offer expired at registration: nothing is registered and nothing was paid; do not pay." };
  }
  if (reason && Object.prototype.hasOwnProperty.call(INTENT_REFUSALS, reason)) {
    return { registered: INTENT_REFUSALS[reason], payOk: false, reason, doNotPay: false, status: status ?? null, refusal: refusalOf(reason),
      next: "the re-register was refused: nothing was paid; read the public intent state, do not pay." };
  }
  // Fail closed on any error status that is not a clean recognized reply: a 409 with an unknown or missing reason, or a 5xx, must not read
  // as registered and payOk. A 5xx is unknown (registered null); a 4xx is a refusal (registered false). Never invent a clean registration.
  if (typeof status === "number" && status >= 400) {
    return { registered: status >= 500 ? null : false, payOk: false, reason: reason ?? null, doNotPay: false, status, refusal: refusalOf(reason),
      next: "the re-register returned an error status (>= 400) with no clean reply: treat it as not registered and not paid; read the public intent state, do not pay." };
  }
  if (doNotPay) {
    const rr = reasonOf(reply);
    return { registered: true, payOk: false, reason: rr === "offer_expired" || rr === "offer_closed" ? rr : "do_not_pay", doNotPay: true, status: status ?? null, refusal: null,
      next: "registered, but the node says do not pay: do not broadcast this payment." };
  }
  return { registered: true, payOk: true, reason: null, doNotPay: false, status: status ?? null, refusal: null,
    next: "registered: pay once the receipt is ready (the SDK never sends this route or signs the coordination request)." };
}
