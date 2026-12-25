// Hands-off helpers for POASwap and minepoa: timing window, waits, settlement view, and the resumable take flow.
// READ FIRST: minepoa's own docs (https://minepoa.com/go.md and https://minepoa.com/skill.md) are the source of truth for every write.
// Reread the section for a call before each write, field by field. Do not skim. These helpers only fill gaps. Then see https://poaswap.io/docs/sdk/ (alerts.md, timing.md, recovery.md).
// The SDK never signs and never holds a key. A write helper builds an unsigned request and hands it to YOUR signer callback; the callback
// returns the credential headers to attach (or you pass `send` and transport it yourself). Nothing is sent without approve(). Browser safe: no node: imports.
import { PoascanError, Unauthorized, FlowStopped, WaitTimeout, ReauthRequired, SlotLatched, OutcomeUnknown, classifyError, parseWarming, normalizeFee, cleanText, isMissing } from "./errors.js";
import { newIdempotencyKey, quoteToTake, preflight, fillConfirmed, fillIdOf, stuckClock, attestationsOf, isIdempotencyKey, awaitingAttestationOf, askPricePer1M, bestSameSideAskPx, offMarketCheck, makerAddr, bookReadState, swapOf } from "./plan.js";
import { validateSwapAsk } from "./swapguard.js";
import { receiptPayGate } from "./swappayv1.js";
import { v2MinWant, v2CancelGuard } from "./swapintent.js";
import { v2StatusGate } from "./swapgate.js";
import { resolveOfferVersion } from "./selfcustody.js";
import { alertEvents } from "./alerts.js";
import { readOfferIntents, multiIntentView, otherTakerIntentCheck, orphanPayment as orphanPaymentImpl, reconcileReceiptSigned, fillEvidence, offerStateOfRow, fillOwnerOf, SCOPED_RECEIPT_ROUTE, ORPHAN_REFUND_PATH,
  receiptAge, dedupePendingReceipts, takePath } from "./intents.js";
export { orderIntents, normalizeIntent, tsSeconds, reconcileReceiptSigned, readOfferState, offerOpenOf, checkinOutcome, pollCheckinOutcome, fillEvidence, fillOwnerOf, offerStateOfRow, SCOPED_RECEIPT_ROUTE, ORPHAN_REFUND_PATH,
  receiptAge, spokenForOf, dedupePendingReceipts, nextTakeReady, takePath, DURABLE_SLOT_TTL_S, DURABLE_SLOT_OBSERVED_MAX_S, SELF_CUSTODY_TAKE_UNSUPPORTED } from "./intents.js";
export { tradeTiming, TRADE_STEPS, TRADE_STEP_MEDIANS_S, TRADE_RELEASE_MODES, SWAP_RELEASE_ON_QUORUM_AT, releaseModeOf, quorumViaOf, LOOSE_ATTESTATION_OFF_FROM_EPOCH } from "./timing.js";

const isHex64 = (s) => /^[0-9a-f]{64}$/i.test(String(s));
const iso = (ms) => new Date(ms).toISOString();
const abortError = (signal) => signal?.reason instanceof Error ? signal.reason : Object.assign(new Error("aborted"), { name: "AbortError" });
const nap = async (client, s, signal) => { if (signal?.aborted) throw abortError(signal); await client._sleep(Math.max(0, s)); if (signal?.aborted) throw abortError(signal); };
/** A sleep that can be cancelled: a real timer on the default clock, the client's own sleep when you injected one. */
function timer(client, s) {
  if (client._customSleep) return { promise: client._sleep(s).then(() => "timeout"), cancel() {} };
  let t; const promise = new Promise((r) => { t = setTimeout(() => r("timeout"), s * 1000); });
  return { promise, cancel() { clearTimeout(t); } };
}

// ---------- stages ----------
/** The offer stages the SDK reports, in order. fill_pending: a take/fill reply said filled but no fill id has landed yet. attesting: filled, payment confirmations in progress, POA not credited yet. settled: POA credited. */
export const OFFER_STAGES = Object.freeze(["open", "taken", "payment_held_awaiting_receipt", "payment_held", "pending_receipt", "receipt_ready", "awaiting_taker_broadcast", "fill_pending", "filled", "attesting", "settled"]);
/** Stages that end an offer without a fill. */
export const END_STAGES = Object.freeze(["expired", "cancelled", "refunded", "delisted"]);
const lc = (v) => String(v ?? "").toLowerCase();
const pos = (v) => typeof v === "number" && v > 0;
/** Payment / take ref from a status row, take reply, or minepoa intent. */
export function paymentRefFrom(obj) {
  if (!obj || typeof obj !== "object") return null;
  for (const v of [obj.ref, obj.payment_ref, obj.paymentRef, obj.ext_ref,
    obj.take?.ref, obj.take?.payment_ref, obj.payment?.ref, obj.payment?.payment_ref,
    obj.broadcast_sig, obj.txid, obj.sig, obj.signature]) {
    if (typeof v === "string" && v) return v;
  }
  return null;
}

/**
 * WS30 item 4 / WS26 item 6: read a payment_landed value by the strict rule. Returns true only for a real landed signal (the boolean
 * true, the number 1, the string "1", "true"/"yes"/"landed", a unix-time number, or an ISO or unix-time string); false for an explicit
 * not-landed (false, 0, "0", "false", "no", "none", "null", "pending", "not_landed"); and null for anything unrecognized or absent.
 * This fixes the old bug where the strings "false" and "no" (any non-empty string) read as landed. PURE.
 */
export function paymentLandedMark(raw) {
  if (raw === true) return true;
  if (raw === false) return false;
  if (raw === 1) return true;
  if (raw === 0) return false;
  if (typeof raw === "number") return Number.isFinite(raw) && raw > 0 ? true : null;
  if (typeof raw === "string") {
    const s = raw.trim().toLowerCase();
    if (s === "") return null;
    if (["false", "no", "0", "none", "null", "pending", "not_landed"].includes(s)) return false;
    if (["true", "yes", "1", "landed"].includes(s)) return true;
    if (/^\d{10,}$/.test(s)) return true;                 // a unix-time marker (seconds or ms)
    if (!Number.isNaN(Date.parse(raw))) return true;      // an ISO time marker
    return null;                                          // an unrecognized string is unknown, never landed
  }
  return null;
}

/** true / false / null. Explicit minepoa `broadcast` wins; payment_seen implies on-chain. */
export function broadcastOf(intent, status) {
  const cands = [intent?.broadcast, intent?.broadcasted, status?.broadcast, status?.payment_broadcast, status?.payment?.broadcast];
  for (const v of cands) {
    if (v === true || v === "true") return true;
    if (v === false || v === "false") return false;
  }
  if (status && (status.payment_seen === true || status.payment_landed === true || status.payment_broadcast === true)) return true;
  return null;
}

export function receiptSignedOf(status, intent) {
  const s = status && typeof status === "object" ? status : {};
  const rs = lc(s.receipt?.state ?? s.receipt_state ?? intent?.receipt_state);
  return s.receipt_ready === true || s.receipt_seen === true || intent?.receipt_ready === true || intent?.receipt_seen === true || /^(signed|ready|seen)$/.test(rs);
}

/** A fill transaction id from a minepoa swap row, intent, complete reply or status. Never treats broadcast_sig / payment refs as a fill. Prefers a 64-hex id. */
export function fillTxidOf(...objs) {
  const take = (obj) => {
    if (typeof obj === "string") return /^[0-9a-f]{64}$/i.test(obj.trim()) ? obj.trim() : null;
    if (!obj || typeof obj !== "object") return null;
    for (const k of ["fill_txid", "fillTxid", "fill_id", "fillId"]) if (typeof obj[k] === "string" && obj[k]) return obj[k];
    const fill = obj.fill;
    if (typeof fill === "string" && fill) return /^[0-9a-f]{64}$/i.test(fill) ? fill : (fill.startsWith("0x") ? fill : null);
    if (fill && typeof fill === "object") {
      for (const k of ["fill_txid", "fillTxid", "txid", "id", "hash"]) if (typeof fill[k] === "string" && fill[k]) return fill[k];
    }
    const list = Array.isArray(obj.fills) ? obj.fills : (obj.fills && typeof obj.fills === "object" && Array.isArray(obj.fills.items) ? obj.fills.items : []);
    for (const f of list) { const v = take(f); if (v) return v; }
    // 0.6.7 (A): minepoa /api/swaps/<id> lists fills as fill_txids: ["<64-hex>"].
    const list2 = Array.isArray(obj.fill_txids) ? obj.fill_txids : Array.isArray(obj.fillTxids) ? obj.fillTxids : [];
    for (const f of list2) { const v = take(f); if (v) return v; }
    // POAScan swaps rows and POASwap /status carry per-fill fill_attestations: [{ id: <fill txid>, payment_attestations }].
    let fa = obj.fill_attestations ?? obj.fillAttestations;
    if (typeof fa === "string" && fa.trim().startsWith("[")) { try { fa = JSON.parse(fa); } catch { fa = null; } }
    if (Array.isArray(fa)) for (const f of fa) { if (f && typeof f === "object" && typeof f.id === "string" && /^[0-9a-f]{64}$/i.test(f.id)) return f.id; }
    const evs = Array.isArray(obj.events) ? obj.events : [];
    for (const e of evs) {
      const kind = String(e?.kind ?? e?.type ?? e?.event ?? "").toLowerCase();
      if (kind.includes("fill") || kind.includes("swap-fill")) { const v = take(e) || (typeof e?.txid === "string" ? e.txid : null); if (v) return v; }
    }
    if (obj.offer && typeof obj.offer === "object") { const v = take(obj.offer); if (v) return v; }
    return null;
  };
  for (const o of objs) { const v = take(o); if (v) return v; }
  return null;
}

/** Classify a 409 take body: hint is in_flight (code duplicate_in_flight or in_flight), offer_settling, taker_has_open_intent, or unknown. Uses only what the body says. Never auto-retries. */
export function takeConflictOf(body, error) {
  const raw = body != null ? body : (error && typeof error === "object" ? (error.body ?? error.data ?? null) : null);
  const code = (raw && typeof raw === "object" ? (raw.code ?? raw.error ?? raw.reason ?? raw.err) : null) ?? (typeof error?.code === "string" ? error.code : null) ?? null;
  const text = `${typeof raw === "string" ? raw : JSON.stringify(raw ?? "")} ${code ?? ""} ${error?.message ?? ""}`.toLowerCase();
  const codeStr = String(code ?? "").toLowerCase();
  let hint = "unknown", message = "offer busy or taken; do not retry in a loop";
  // 0.6.7 (W12): the minepoa durable nonce slot holds one build at a time. "409-durable-in-flight: you already have an open durable build (<id>)".
  const durable = /durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single/.test(text);
  // duplicate_in_flight / in_flight: hint in_flight. Do not use /\\b/: a regular string would turn it into a backspace byte.
  // Unrecognized bodies stay unknown.
  if (durable) {
    hint = "durable_in_flight"; message = "you have an open durable build on minepoa (single nonce slot); wait for it to free (BUILD_TTL_S 15 min from its create), do not retry the take in a loop";
  } else if (/duplicate[_ ]?in[_ ]?flight/.test(codeStr) || codeStr === "in_flight" || /(?:^|[^a-z0-9_])in[_ ]flight(?:$|[^a-z0-9_])/.test(codeStr) || /duplicate[_ ]in[_ ]flight|(?:^|[^a-z0-9_])in[_ ]flight(?:$|[^a-z0-9_])/.test(text)) {
    hint = "in_flight"; message = "a take is already in flight; wait, do not retry";
  } else if (/open[_ ]?intent|existing intent|already.{0,40}(take|intent)|one (open )?take per|taker.{0,40}(pending|open|unsettled)|pending.{0,30}(take|intent)|unsettled (trade|intent|take)/.test(text)) {
    hint = "taker_has_open_intent"; message = "wait for your unsettled trade";
  } else if (/settling|not (yet )?ready|not yet (available|open|listed)|try again|retry.{0,20}(in|after)|still (being )?(created|indexed|settled|ingested)|offer.{0,30}(pending|warming|settling)/.test(text)) {
    hint = "offer_settling"; message = "retry after about 60s, once";
  }
  const snap = takeErrorOf(error, { body: raw, httpStatus: 409 });
  const out = { hint, code: code == null ? null : String(code), body: snap.body, status: 409, httpStatus: snap.httpStatus || 409, message };
  if (durable) {
    const rawText = `${typeof raw === "string" ? raw : JSON.stringify(raw ?? "")} ${error?.message ?? ""}`;
    const m = rawText.match(/open durable build \(?([0-9a-zA-Z_-]{6,})/i);
    const rb = raw && typeof raw === "object" ? raw : {};
    const build = (typeof rb.build_id === "string" && rb.build_id) || (typeof rb.open_build === "string" && rb.open_build) || (m ? m[1] : null);
    const exp = rb.expires_at ?? rb.expiresAt ?? rb.build_expires_at ?? rb.free_at ?? null;
    const offer = rb.build_offer ?? rb.open_build_offer ?? rb.offer ?? null;
    out.durableBuild = { buildId: build ? String(build).replace(/\.+$/, "") : null, offer: typeof offer === "string" && isHex64(offer) ? offer : null, expiresAt: exp ?? null,
      ttlSeconds: DURABLE_BUILD_TTL_S, note: "minepoa exposes no read of the open build; the id comes from the 409 body. The slot frees after BUILD_TTL_S (15 min from create) via lazyAdvanceExpired on the next swap-take. There is no public cancel route." };
    out.retryAfterS = asNum(rb.retry_after_seconds ?? rb.retry_after_s);
  }
  return out;
}

/** minepoa BUILD_TTL_S: a signed durable build occupies the nonce slot for 15 min from create (documented by the operator; no read exposes it). */
export const DURABLE_BUILD_TTL_S = 900;

const BOOK_UNCONFIRMED = "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later";

/** A <=0.6.3 taking store: a take went out, but no takeConflict flag or lastTakeError was saved. */
export function isLegacyTakingStore(rec) {
  if (!rec || typeof rec !== "object") return false;
  if (rec.stage !== "taking") return false;
  const attempts = Number(rec.takeAttempts ?? rec.take_attempts ?? 0);
  if (!(attempts >= 1)) return false;
  if (rec.takeConflict === true || rec.take_conflict === true || rec.unresolvedTake === true || rec.unresolved_take === true) return false;
  const err = rec.lastTakeError || rec.last_take_error;
  return !(err && typeof err === "object");
}

/**
 * Mark a legacy taking store as unresolved_take so resume will not auto-send a take.
 * Pass a record, or (store, offerId) to read and write the flow store. Does not send or sign.
 * takeFlow still checks minepoa for an intent or fill first and adopts one if found.
 */
export async function migrateTakeStore(recOrStore, offerId) {
  const isStore = recOrStore && typeof recOrStore.get === "function";
  let rec = recOrStore;
  let rkey = null;
  if (isStore) {
    if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
    rkey = `take:${offerId}`;
    rec = await recOrStore.get(rkey);
    if (typeof rec === "string") { try { rec = JSON.parse(rec); } catch { rec = null; } }
  }
  if (!rec || typeof rec !== "object") return { record: rec, changed: false, status: null, reason: null };
  if (isLegacyTakingStore(rec)) {
    const record = { ...rec, unresolvedTake: true, unresolved_take: true };
    if (isStore && typeof recOrStore.set === "function") await recOrStore.set(rkey, record);
    return { record, changed: true, status: "unresolved_take", reason: "legacy taking store (no takeConflict or lastTakeError); marked unresolved_take. takeFlow first checks minepoa for an intent or fill by this taker; if none, it stays terminal unless resetConflict is passed (prefer a fresh key)." };
  }
  const status = (rec.unresolvedTake === true || rec.unresolved_take === true) ? "unresolved_take" : ((rec.takeConflict === true || rec.take_conflict === true) ? "take_conflict" : null);
  return { record: rec, changed: false, status, reason: null };
}

function takerAddrOf(x) {
  if (!x || typeof x !== "object") return null;
  const v = x.taker ?? x.taker_addr ?? x.takerAddr ?? x.agent ?? x.addr ?? x.address ?? (x.taker && typeof x.taker === "object" ? (x.taker.addr ?? x.taker.address) : null);
  return typeof v === "string" && v ? v : null;
}

function intentsOf(got) {
  if (!got || typeof got !== "object") return [];
  if (Array.isArray(got.intents) && got.intents.length) return got.intents.filter((x) => x && typeof x === "object");
  const fromRow = listOf(got.row?.intents ? got.row.intents : null);
  if (fromRow.length) return fromRow;
  return got.intent && typeof got.intent === "object" ? [got.intent] : [];
}

function intentByTaker(got, rec, opts = {}) {
  const list = intentsOf(got);
  if (!list.length) return { intent: null, how: null };
  const want = takerAddrOf(opts) || takerAddrOf(rec) || takerAddrOf(rec?.intent);
  if (want) {
    const hit = list.find((it) => takerAddrOf(it) === want) || null;
    return { intent: hit, how: hit ? "taker" : null };
  }
  const pref = rec?.paymentRef || rec?.payment_ref;
  if (pref) {
    const hit = list.find((it) => (it.ref || it.payment_ref || it.paymentRef) === pref);
    if (hit) return { intent: hit, how: "ref" };
  }
  return list.length === 1 ? { intent: list[0], how: "single" } : { intent: null, how: null };
}

function statusFillHint(st) {
  const hint = fillTxidOf(st);
  if (!hint) return {};
  return { fillTxidHint: hint, fillTxidHintSource: "poaswap_status" };
}

async function takeBookGate(swap, minepoa, offerId, signal, cache) {
  try {
    const book = await swap.book({ signal });
    const br = bookReadState(book);
    if (br.unconfirmed) return BOOK_UNCONFIRMED;
  } catch (e) {
    const br = bookReadState(e?.body ?? null, e);
    if (br.unconfirmed || e?.status === 503) return BOOK_UNCONFIRMED;
    return `could not read the book to confirm a take resume: ${cleanText(e?.message || e, 80)}`;
  }
  if (minepoa && typeof minepoa.read === "function") {
    try {
      const body = cache?.list?.items ? { swaps: cache.list.items } : await minepoa.read("/api/swaps", minepoaReadOpts(signal));
      const st = cache?.list && cache.list.items ? { warming: !!cache.list.warming, unconfirmed: !!cache.list.warming } : readStateOf(body);
      if (st.warming || st.unconfirmed) return BOOK_UNCONFIRMED;
    } catch (e) {
      const st = readStateOf(e?.body, e);
      if (st.warming || st.unconfirmed || e?.status === 503) return BOOK_UNCONFIRMED;
    }
  }
  return null;
}


const SIGISH = /\b[1-9A-HJ-NP-Za-km-z]{86,88}\b/g;
const TAKE_SECRET_KEYS = /^(authorization|token|secret|signing_secret|password|private_key|privkey|mnemonic|seed|api_key|apikey|bearer|job_id|poll_url|x-poaswap-token|x-poascan-secret|guid|authtoken|signature|signatures|sig|broadcast_sig|signed_tx|signedTx|tx_sig|txSig|payment_sig|credential)$/i;

/** Redact tokens and signatures from a take-error body before it is returned or saved. */
export function redactTakeError(v, depth = 0) {
  if (typeof v === "string") return redact(v).replace(SIGISH, "[redacted sig]");
  if (v === null || typeof v !== "object" || depth > 6) return v;
  if (Array.isArray(v)) return v.map((x) => redactTakeError(x, depth + 1));
  const o = {};
  for (const [k, x] of Object.entries(v)) o[k] = TAKE_SECRET_KEYS.test(k) ? "[redacted]" : redactTakeError(x, depth + 1);
  return o;
}

/** Raw HTTP status and redacted body from a take (or other write) error. Never invents a body. */
export function takeErrorOf(error, extra) {
  const x = extra && typeof extra === "object" ? extra : {};
  let status = typeof x.httpStatus === "number" ? x.httpStatus : (typeof error?.status === "number" ? error.status : null);
  let body = error?.body ?? x.body ?? x.data ?? null;
  if (typeof body === "string") { try { body = JSON.parse(body); } catch {} }
  return { httpStatus: status, body: body == null ? null : redactTakeError(body) };
}

/** One stage name from a POASwap /status reply (and optionally a POAScan swaps row or settlement view). Never throws; "unknown" for anything unrecognized.
 *  Any minepoa fill evidence (fills list or fill_txid) overrides hold/receipt stages. */
export function offerStageOf(status, extra) {
  const s = status && typeof status === "object" ? status : {}, x = extra && typeof extra === "object" ? extra : {};
  const st = lc(s.state || x.status || x.node_state);
  const xs = lc(x.status || x.node_state);
  const refunded = st === "refunded" || xs === "refunded" || (s.refund && lc(s.refund.state) && !["none", "unknown", ""].includes(lc(s.refund.state)));
  if (refunded) return "refunded";
  // 0.6.7 (C): minepoa fill evidence always beats an end state (delisted, closed, expired) reported elsewhere.
  const mineFillEarly = fillTxidOf(x, x.intent, x.minepoa, x.row);
  if (mineFillEarly && (/^expired/.test(st) || /^expired/.test(xs) || ["delisted", "closed"].includes(st) || ["delisted", "closed"].includes(xs))) {
    const paE = attestationsOf(s.payment_attestations ?? x.payment_attestations ?? x.paymentAttestations).count;
    const faE = attestationsOf(s.fill_attestations ?? x.fill_attestations ?? x.fillAttestations).count;
    const takerE = s.taker_credit ?? s.takerCredit ?? x.taker_credit ?? x.takerCredit;
    const tStateE = takerE && typeof takerE === "object" ? lc(takerE.state ?? takerE.status) : "";
    if (takerE && /^(credited|done|final|released)$/.test(tStateE)) return "settled";
    return paE > 0 || faE > 0 || s.payment_landed === true || x.payment_landed === true ? "attesting" : "filled";
  }
  if (/^expired/.test(st) && !s.take_pending) return "expired";
  if (st === "cancelled" || st === "canceled" || xs === "cancelled") return "cancelled";
  if (st === "delisted" || st === "closed") return "delisted";
  // Settled only when taker_credit.state is a credit state and taker_credit is present.
  // poa_credit.final / poa_credit.txid / poa_credit.state refer to the fill tx and must not mark it settled.
  const taker = s.taker_credit ?? s.takerCredit ?? x.taker_credit ?? x.takerCredit;
  const takerState = (taker && typeof taker === "object") ? lc(taker.state ?? taker.status) : "";
  const creditState = /^(credited|done|final|released)$/.test(takerState);
  const takerPresent = taker != null && taker !== "";
  const credited = creditState && takerPresent;
  const pa = attestationsOf(s.payment_attestations ?? x.payment_attestations ?? x.paymentAttestations).count;
  const fa = attestationsOf(s.fill_attestations ?? x.fill_attestations ?? x.fillAttestations).count;
  const landed = s.payment_landed === true || x.payment_landed === true || x.paymentLanded === true;
  const fillId = fillTxidOf(s, x, x.intent, x.minepoa, x.row);
  const confirmed = fillConfirmed(s, x) || !!fillId;
  const paid = st === "paid" || xs === "paid" || st === "attesting" || xs === "attesting";
  // A node "filled" (or "broadcast") with no fill id / payment evidence is fill_pending, not filled.
  // "paid" (Paid, waiting for release) and a held offer with attestations below K are attesting, never receipt_ready.
  // A minepoa fill (fills: [txid] on a still-held row) overrides hold/receipt stages.
  if (st === "filled" || xs === "filled" || st === "broadcast" || xs === "broadcast" || paid || confirmed) {
    if (credited) return "settled";
    if (!confirmed && !paid) return "fill_pending";
    return pa > 0 || fa > 0 || landed || paid ? "attesting" : "filled";
  }
  if (credited) return "settled";
  const early = new Set(["", "held", "taken", "open", "live", "pending_receipt", "receipt_ready", "receipt", "payment_held_awaiting_receipt", "payment_held"]);
  const intent = x.intent && typeof x.intent === "object" ? x.intent : null;
  const broadcast = Object.prototype.hasOwnProperty.call(x, "broadcast") ? x.broadcast : broadcastOf(intent, s);
  const takeInProgress = x.takeInProgress === true || x.take_in_progress === true || !!intent;
  const takeSeen = s.take_pending === true || s.receipt_waiting === true || st === "held" || xs === "held" || s.payment_seen === true || s.receipt_seen === true || takeInProgress;
  if ((takeSeen || st === "taken") && early.has(st) && early.has(xs || st)) {
    if (receiptSignedOf(s, intent)) return broadcast === false ? "awaiting_taker_broadcast" : "receipt_ready";
    // Hosted hold: payment signed and held on minepoa, broadcast after the maker receipt. Not an error.
    if (s.receipt_waiting === true) return broadcast === true ? "pending_receipt" : "payment_held_awaiting_receipt";
    if (s.payment_seen === true || broadcast === true || /^(held|seen|landed|final)$/.test(lc(s.payment?.state))) return "payment_held";
    if (broadcast === false || takeInProgress) return "payment_held_awaiting_receipt";
    return "taken";
  }
  if ((st === "open" || st === "live" || !st) && takeInProgress) return receiptSignedOf(s, intent) ? (broadcast === false ? "awaiting_taker_broadcast" : "receipt_ready") : (broadcast === true ? "payment_held" : "payment_held_awaiting_receipt");
  if (st === "open" || st === "live") return "open";
  // An unknown live state must never stall as receipt_ready or unknown: keep watching from "taken".
  if (st || xs) return "taken";
  return "unknown";
}

// ---------- timing ----------
/**
 * The trade window, read from POASwap /swaps/status (trade_window). Never throws on a read failure: it returns state "unknown" (or "warming" for a 503 warm-up).
 * { state, light, phase, readyEtaSeconds, nextCloseInS, safeMinSecondsLeft, message, available, ready, defer, caution, notice, known }.
 * An epoch close takes about 15 min and an upgrade about 30 min today (shrinking to 2 to 5 min); the API stops accepting writes in those windows. Every number comes from the API, none is a constant.
 * Pass notices: true to also read minepoa's public notices (/api/notices) once, optional, additive: a pause or planned restart shows as window.notice.
 */
/**
 * 0.6.7 (W15/W9): reads lag writes. Read a stage with `read()` until two reads in a row agree, bounded by maxReads (default 3) and a short gap
 * (gapMs, default 750). Returns { stage, consistent, reads, values, warming }. READS ONLY: pass a read function, never a write.
 */
export async function consistentStage(read, { maxReads = 3, gapMs = 750, sleep } = {}) {
  const wait = sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
  const values = [];
  let warming = false, prev;
  for (let i = 0; i < Math.max(2, maxReads); i++) {
    let v;
    try { v = await read(); } catch (e) { v = { error: cleanText(String(e?.message || e), 120), warming: !!(parseWarming(e?.body, e) || {}).warming }; }
    if (v && typeof v === "object" && v.warming) warming = true;
    const key = v && typeof v === "object" ? JSON.stringify([v.stage ?? null, v.fillTxid ?? v.fill_txid ?? null]) : JSON.stringify(v ?? null);
    values.push(v);
    if (i > 0 && key === prev && !(v && typeof v === "object" && v.warming)) return { stage: v && typeof v === "object" ? v.stage ?? null : v, consistent: true, reads: i + 1, values, warming };
    prev = key;
    if (i < Math.max(2, maxReads) - 1) await wait(gapMs);
  }
  const last = values[values.length - 1];
  return { stage: last && typeof last === "object" ? last.stage ?? null : last, consistent: false, reads: values.length, values, warming };
}

/** 0.6.7 (item 4): epoch / warm state from a POASwap /swaps/status body: warming flag, epoch (epochs_closed or epoch, if reported), and the warm-up phase detail. */
export function epochWarmOf(st) {
  const out = { warming: null, epoch: null, warm: null };
  if (!st || typeof st !== "object") return out;
  const tw = st.trade_window && typeof st.trade_window === "object" ? st.trade_window : {};
  const wm = st.warming && typeof st.warming === "object" ? st.warming : null;
  const state = lc(tw.state);
  if (wm) out.warming = true;
  else if (st.warming === true || state === "warming") out.warming = true;
  else if (state) out.warming = false;
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : (typeof v === "string" && /^\d+$/.test(v) ? Number(v) : null));
  const ep = num(st.epoch) ?? num(st.epochs_closed) ?? num(tw.epoch) ?? num(wm?.last_checkpoint?.epoch) ?? num(wm?.epoch);
  out.epoch = ep;
  const src = wm || tw;
  const warm = { phase: typeof src.phase === "string" ? cleanText(src.phase, 60) : null, elapsedS: num(src.elapsed_s), typicalWarmS: num(src.typical_warm_s),
    readyEtaSeconds: num(src.ready_eta_seconds) ?? num(tw.ready_eta_seconds), checkpointHeight: num(wm?.last_checkpoint?.height) ?? num(st.checkpoint_height) };
  out.warm = (out.warming || warm.phase || warm.elapsedS != null || warm.typicalWarmS != null) ? warm : null;
  return out;
}

export async function window(swap, { signal, notices = false, v2 = false } = {}) {
  const w = { state: "unknown", light: null, phase: null, readyEtaSeconds: null, nextCloseInS: null, safeMinSecondsLeft: null, message: null, note: null, available: null,
    ready: false, defer: false, caution: false, notice: null, known: false, readError: null,
    // 0.6.7 (item 4): epoch / warm state, from the same /swaps/status read (no extra calls).
    warming: null, epoch: null, warm: null,
    // WS30 item 1: the Swap v2 status gate, filled only when v2:true is passed. available === false alone does not defer a v2 window.
    v2Gate: null };
  try {
    // 0.6.8 (round 2 b): read the live window from the swap side even when the caller passes a PoascanClient (which has .swap, not swapsStatus).
    const st = await swapOf(swap).swapsStatus({ signal });
    w.available = st?.available === true ? true : st?.available === false ? false : null;
    if (v2) {
      let gate = v2StatusGate(st, {});
      if (gate.basis === "closed" && !(st && (st.v2_paused === true || st.code === "v2_paused" || st.status === "v2_paused" || st.maintenance === true || st.code === "maintenance"))) {
        let health = null;
        try { const sw = swapOf(swap); if (sw && typeof sw.health === "function") { const h = await sw.health({ signal }); health = h && typeof h === "object" ? h : null; } }
        catch (e) { if (signal?.aborted) throw e; health = null; }
        gate = v2StatusGate(st, { health });
      }
      w.v2Gate = gate;
    }
    Object.assign(w, epochWarmOf(st));
    const tw = st?.trade_window;
    if (tw && typeof tw === "object") {
      w.known = true; w.state = lc(tw.state) || "unknown"; w.light = tw.light ?? null; w.phase = typeof tw.phase === "string" ? cleanText(tw.phase, 60) : null;
      const n = (v) => (typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null);
      w.readyEtaSeconds = n(tw.ready_eta_seconds); w.nextCloseInS = n(tw.next_close_in_s); w.safeMinSecondsLeft = n(tw.safe_min_seconds_left);
      w.message = typeof tw.message === "string" ? cleanText(tw.message, 300) : null;
      w.note = typeof tw.note === "string" ? cleanText(tw.note, 300) : null;
    }
  } catch (e) {
    const p = parseWarming(e);
    w.readError = cleanText(e?.message || e, 120);
    if (p.warming) { w.state = "warming"; w.phase = p.phase; w.readyEtaSeconds = p.readyEtaSeconds ?? p.retryAfterSeconds; w.known = true; w.warming = true; }
  }
  if (w.warming == null) w.warming = w.state === "warming";
  if (notices) {
    try {
      const r = await swap.minepoa.read("/api/notices", { signal });
      const list = Array.isArray(r) ? r : Array.isArray(r?.active) ? r.active : Array.isArray(r?.notices) ? r.notices : [];
      const hit = list.find((x) => x && /pause|restart|upgrade|maint|outage|critical|reboot/i.test(`${x.type ?? ""} ${x.kind ?? ""} ${x.title ?? ""} ${x.msg ?? x.text ?? x.message ?? ""}`));
      if (hit) w.notice = { text: cleanText(hit.msg ?? hit.text ?? hit.message ?? hit.title ?? "", 300), starts: hit.starts_at ?? hit.start ?? hit.issued_ts ?? null, ends: hit.ends_at ?? hit.end ?? hit.expires_ts ?? null };
    } catch { /* optional */ }
  }
  // WS30 item 1: for a v2 window the status gate (v2_take_ok or the health fallback) decides the availability dimension, not the v1
  // available flag; the live status reads available false while v2 is live, so available === false alone must not defer a v2 window.
  const availBlocks = w.v2Gate ? w.v2Gate.takeOk !== true : w.available === false;
  w.ready = w.state === "ready" && !availBlocks && !(w.notice && /pause/i.test(w.notice.text));
  w.defer = ["epoch_closing", "closing", "warming"].includes(w.state) || availBlocks;
  w.caution = w.state === "recovering" || !!(w.notice && !w.defer);
  return w;
}

/**
 * Wait until the window is ready (a close, an upgrade or a warm-up is over). Polls /swaps/status gently, longer between reads when readyEtaSeconds is large.
 * Returns the ready window. Throws WaitTimeout after timeoutMs (default 45 min) unless throwOnTimeout is false (then returns { ready: false, window }).
 * Options: timeoutMs, minIntervalS (15), maxIntervalS (120), signal, onWait(window), now, throwOnTimeout, notices.
 */
export async function waitUntilReady(swap, { timeoutMs = 45 * 60000, minIntervalS = 15, maxIntervalS = 120, signal, onWait, now = Date.now, throwOnTimeout = true, notices = false } = {}) {
  const t0 = now(); let n = 0, w = null;
  for (;;) {
    w = await window(swap, { signal, notices });
    if (w.ready) return w;
    try { onWait?.(w); } catch {}
    if (now() - t0 >= timeoutMs) {
      if (throwOnTimeout) throw new WaitTimeout(`the window was not ready after ${Math.round(timeoutMs / 1000)} s (state ${w.state})`, { body: w });
      return { ready: false, window: w };
    }
    const hint = w.readyEtaSeconds !== null ? Math.max(minIntervalS, Math.min(maxIntervalS, w.readyEtaSeconds / 4)) : Math.min(maxIntervalS, minIntervalS * 2 ** Math.min(n, 4));
    n++;
    await nap(swap, Math.min(hint, Math.max(0, (timeoutMs - (now() - t0)) / 1000)), signal);
  }
}

// ---------- waiting ----------
const idx = (s) => OFFER_STAGES.indexOf(s);
/**
 * Wait until an offer reaches a stage (OFFER_STAGES order; reaching a later stage counts). Alert driven when you pass alerts: { id, token }: every alert for this
 * offer wakes one /status read, and polling (every pollS, default 30) is only the fallback and the heartbeat. An end stage (expired, cancelled, refunded, delisted)
 * returns early with ended set. Errors are classified: retryable (503 warming, timeouts, 429) back off and go on, reauth on the alert stream falls back to polling
 * (alertsError set), latched throws SlotLatched, anything hard throws. Returns { reached, stage, ended, via: "alerts" | "poll", timedOut, elapsedMs, reply, alertsError }.
 * Options: alerts, pollS, timeoutMs (default 24 h), signal, onUpdate({ stage, via, reply }), also (async () => truthy marks reached via "also"), throwOnTimeout, now.
 */
/** Per-request timeout (ms) for minepoa enrichment reads. Settlement and fill checks use this so a warming 503 does not block for the client default. */
export const MINEPOA_READ_TIMEOUT_MS = 8000;

function offerKeyOf(x) {
  if (x == null || typeof x !== "object") return null;
  const v = x.offer_id ?? x.id ?? x.offer;
  return typeof v === "string" ? v : null;
}

function readStateOf(body, error) {
  const w = parseWarming(error) || parseWarming(body);
  const confirmed = body && typeof body === "object" ? (body.book_confirmed ?? body.confirmed ?? body.evidence?.book_confirmed) : undefined;
  const warming = !!(w.warming || (body && body.warming === true) || error?.status === 503);
  const unconfirmed = !!(warming || confirmed === false || (body && (body.unconfirmed === true || body.book_unconfirmed === true)));
  return { warming, unconfirmed, retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? (typeof body?.retry_after_seconds === "number" ? body.retry_after_seconds : null) };
}

function pickSwapRow(r, offerId) {
  if (Array.isArray(r)) return r.find((x) => offerKeyOf(x) === offerId) || r[0] || null;
  if (r && typeof r === "object") {
    const items = Array.isArray(r.swaps) ? r.swaps : Array.isArray(r.offers) ? r.offers : null;
    if (items) return items.find((x) => offerKeyOf(x) === offerId) || null;
    if (offerKeyOf(r) === offerId || r.fills || r.fill_txid || r.fillTxid || r.state || r.status) return r;
  }
  return r && typeof r === "object" ? r : null;
}

const minepoaReadOpts = (signal, timeoutMs = MINEPOA_READ_TIMEOUT_MS) => ({ signal, maxRetries: 0, failover: false, timeoutMs });

/**
 * Read minepoa fill evidence for one offer. Tries /api/swaps/<id> and /api/swap-intents/<id> in parallel with a short timeout and no retries.
 * When the per-id row is 503 or warming, falls back to GET /api/swaps and filters to the id (and reuses `cache.list` within one call).
 * A warming body is returned quickly as { warming, retryAfterSeconds } and is never treated as not-found. Never throws.
 * Third argument may be an AbortSignal or { signal, cache, timeoutMs }.
 */
export async function readMinepoaFill(minepoa, offerId, signal, opts) {
  if (signal && typeof signal === "object" && !("aborted" in signal) && (signal.cache || signal.timeoutMs != null || signal.signal || signal.failover === false)) {
    opts = signal; signal = opts.signal;
  }
  opts = opts || {};
  const timeoutMs = Number.isFinite(Number(opts.timeoutMs)) && Number(opts.timeoutMs) > 0 ? Number(opts.timeoutMs) : MINEPOA_READ_TIMEOUT_MS;
  const cache = opts.cache || {};
  const ro = minepoaReadOpts(signal, timeoutMs);
  const out = { row: null, intent: null, intents: [], fillTxid: null, warming: false, retryAfterSeconds: null, source: null };
  if (!minepoa || typeof minepoa.read !== "function") return out;

  const loadList = async () => {
    if (cache.list !== undefined) return cache.list;
    try {
      const r = await minepoa.read("/api/swaps", ro);
      const st = readStateOf(r);
      cache.list = { items: Array.isArray(r) ? r : (Array.isArray(r?.swaps) ? r.swaps : (Array.isArray(r?.offers) ? r.offers : [])), warming: st.warming || st.unconfirmed, retryAfterSeconds: st.retryAfterSeconds };
    } catch (e) {
      const st = readStateOf(e?.body, e);
      cache.list = { items: [], warming: st.warming || e?.status === 503, retryAfterSeconds: st.retryAfterSeconds };
    }
    return cache.list;
  };

  const readId = async () => {
    if (cache.id instanceof Map && cache.id.has(offerId)) return cache.id.get(offerId);
    let got;
    try {
      const r = await minepoa.read(`/api/swaps/${offerId}`, ro);
      const st = readStateOf(r);
      got = { row: pickSwapRow(r, offerId), warming: st.warming || st.unconfirmed, retryAfterSeconds: st.retryAfterSeconds, source: "id" };
    } catch (e) {
      const st = readStateOf(e?.body, e);
      got = { row: null, warming: st.warming || e?.status === 503, retryAfterSeconds: st.retryAfterSeconds, source: null };
    }
    (cache.id ??= new Map()).set(offerId, got);
    return got;
  };

  const readIntent = async () => {
    if (cache.intent instanceof Map && cache.intent.has(offerId)) {
      const v = cache.intent.get(offerId);
      return Array.isArray(v) ? v : (v ? [v] : []);
    }
    let intents = [];
    try {
      const ir = await minepoa.read(`/api/swap-intents/${offerId}`, ro);
      const st = readStateOf(ir);
      const list = listOf(ir?.intents ? ir.intents : ir);
      if (!(st.warming && !list.length)) intents = list;
    } catch { /* intents are optional enrichment */ }
    (cache.intent ??= new Map()).set(offerId, intents);
    return intents;
  };

  const [idGot, intents] = await Promise.all([readId(), readIntent()]);
  out.intents = Array.isArray(intents) ? intents.filter((x) => x && typeof x === "object") : [];
  out.intent = out.intents[0] ?? null;
  out.row = idGot.row && typeof idGot.row === "object" ? idGot.row : null;
  out.source = idGot.source;
  out.warming = !!idGot.warming;
  out.retryAfterSeconds = idGot.retryAfterSeconds ?? null;
  out.fillTxid = fillTxidOf(out.row, out.row?.offer, out.intent);
  const rowIntents = listOf(out.row?.intents ? out.row.intents : null);
  if (rowIntents.length && !out.intents.length) {
    out.intents = rowIntents;
    out.intent = out.intents[0] ?? out.intent;
  }

  if (!out.fillTxid && (out.warming || !out.row)) {
    const list = await loadList();
    const found = (list.items || []).find((x) => offerKeyOf(x) === offerId) || null;
    if (found) {
      out.row = found;
      out.source = "list";
      out.fillTxid = fillTxidOf(found, found.offer, out.intent);
    }
    if (!out.fillTxid) {
      out.warming = out.warming || !!list.warming;
      out.retryAfterSeconds = out.retryAfterSeconds ?? list.retryAfterSeconds ?? null;
    } else {
      out.warming = false;
    }
  } else if (out.fillTxid) {
    out.warming = false;
  }
  return out;
}

function swapsRowMissing(e) {
  if (!e) return false;
  if (isMissing(e) || e.status === 404) return true;
  return /unknown endpoint|offer not found|not found/i.test(String(e.message || e.body?.error || e));
}

async function fillExtra(swap, offerId, status, ev, signal, cache) {
  const extra = ev && typeof ev === "object" ? { ...ev } : {};
  const evFill = fillTxidOf(status, extra);
  if (evFill) { extra.fill_txid = evFill; return extra; }
  const got = await readMinepoaFill(swap.minepoa ?? swap, offerId, { signal, cache, timeoutMs: MINEPOA_READ_TIMEOUT_MS });
  if (got.row) Object.assign(extra, got.row.offer && typeof got.row.offer === "object" ? { ...got.row, ...got.row.offer } : got.row);
  if (got.intent) extra.intent = extra.intent || got.intent;
  if (got.fillTxid) extra.fill_txid = got.fillTxid;
  return extra;
}

export async function waitFor(swap, offerId, stage, opts = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  if (idx(stage) < 0 && !END_STAGES.includes(stage)) throw new TypeError(`stage must be one of ${[...OFFER_STAGES, ...END_STAGES].join(", ")}`);
  const { alerts, pollS = 30, timeoutMs = 86400000, signal, onUpdate, also, throwOnTimeout = false, now = Date.now, stuckAfterMs = 20 * 60 * 1000, onStuck, onAwaitingAttestation } = opts;
  const t0 = now(), ctl = new AbortController();
  const onAbort = () => ctl.abort(signal.reason);
  if (signal) { if (signal.aborted) throw abortError(signal); signal.addEventListener("abort", onAbort, { once: true }); }
  let it = alerts?.id && alerts?.token ? alertEvents(swap, alerts.id, { token: alerts.token, since: alerts.since, signal: ctl.signal, maxReconnects: 3, includeHeartbeats: false })[Symbol.asyncIterator]() : null;
  let pull = null, alertsError = null, last = null, lastStage = null, via = it ? "alerts" : "poll", errs = 0, woke = "poll", lastAlert = null;
  const watch = stuckClock({ stuckAfterMs, onStuck, onAwaitingAttestation, now });
  let lastAwait = { awaitingAttestation: false, awaitingAttestationReason: null, paymentAttestations: 0, attestationsNeeded: null };
  const result = (o) => ({ reached: false, stage: lastStage, ended: null, via: woke, timedOut: false, elapsedMs: now() - t0, reply: last, alertsError: alertsError ? cleanText(alertsError.message || alertsError, 120) : null, ...lastAwait, ...o });
  const wake = async (s) => {
    if (!it) { await nap(swap, s, ctl.signal); woke = "poll"; return; }
    const tm = timer(swap, s);
    try {
      for (;;) {
        pull ??= it.next().then((r) => ({ r }), (e) => ({ e }));
        const got = await Promise.race([pull, tm.promise]);
        if (got === "timeout") { woke = "poll"; return; }
        pull = null;
        if (got.e) { if (ctl.signal.aborted) throw abortError(ctl.signal); alertsError = got.e; it = null; woke = "poll"; return; }
        if (got.r.done) { it = null; woke = "poll"; return; }
        const ev = got.r.value;
        if (ev?.offerId === offerId || ev?.network || ev?.type === "gap") { lastAlert = ev; woke = "alerts"; return; }
      }
    } finally { tm.cancel(); }
  };
  try {
    for (;;) {
      try {
        const r = await swap.statusByOfferId(offerId, { signal: ctl.signal });
        errs = 0; last = r;
        const extra = r?.found === false ? {} : await fillExtra(swap, offerId, r, lastAlert, ctl.signal);
        const cur = r?.found === false ? "unknown" : offerStageOf(r, extra);
        const pa = attestationsOf(r?.payment_attestations ?? extra?.payment_attestations).count;
        const aw = awaitingAttestationOf({ credited: cur === "settled", paymentAttestations: pa, attestationsNeeded: extra?.attestations_needed ?? r?.attestations_needed, stage: cur });
        lastAwait = { awaitingAttestation: aw.awaiting, awaitingAttestationReason: aw.reason, paymentAttestations: aw.n, attestationsNeeded: aw.k };
        if (cur !== lastStage) { lastStage = cur; try { onUpdate?.({ stage: cur, via: woke, reply: r, extra, awaitingAttestation: aw.awaiting, reason: aw.reason }); } catch {} }
        if (idx(stage) >= idx("filled") || stage === "attesting" || stage === "settled") watch.observe(cur, { offer: offerId, awaitingAttestation: aw.awaiting, n: aw.n, k: aw.k });
        if (cur === stage || (idx(cur) >= 0 && idx(stage) >= 0 && idx(cur) >= idx(stage))) return result({ reached: true, via: woke });
        if (END_STAGES.includes(cur)) return result({ ended: cur, via: woke });
        if (also && (await also(r))) return result({ reached: true, via: "also" });
      } catch (e) {
        if (ctl.signal.aborted) throw abortError(ctl.signal);
        if (e?.status === 404 || e?.body?.found === false) { /* not ingested yet */ } else {
          const k = classifyError(e);
          if (k.kind === "latched") throw e;
          if (k.kind === "reauth") throw e instanceof Unauthorized ? e : new ReauthRequired("credential refused", { status: 401 });
          if (k.kind !== "retryable") throw e;
          errs++;
          await nap(swap, k.retryAfterS ?? Math.min(60, 2 ** Math.min(errs, 6)), ctl.signal);
        }
      }
      if (now() - t0 >= timeoutMs) { const why = lastAwait.awaitingAttestationReason ? ` (${lastAwait.awaitingAttestationReason})` : ""; if (throwOnTimeout) throw new WaitTimeout(`${stage} not reached in ${Math.round(timeoutMs / 1000)} s${why}`); return result({ timedOut: true }); }
      await wake(Math.max(1, Math.min(pollS, (timeoutMs - (now() - t0)) / 1000)));
    }
  } finally { if (signal) signal.removeEventListener("abort", onAbort); ctl.abort(new Error("wait finished")); try { await it?.return?.(); } catch {} }
}

// ---------- settlement and refunds ----------
const asNum = (v) => { const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v; return typeof n === "number" && Number.isFinite(n) ? n : null; };
const firstDef = (...v) => v.find((x) => x !== undefined && x !== null);
/** Unwrap POAScan's { offer, events, meta } envelope so payment fields, fill_txid and taker_credit are on the row. */
export function unwrapSwapRow(row) {
  if (row && typeof row === "object" && row.offer && typeof row.offer === "object" && ("events" in row || "meta" in row)) {
    return { ...row.offer, events: row.events, meta: row.meta };
  }
  return row && typeof row === "object" ? row : null;
}
/** Cancel and other refunds carried on POASwap /status.refund (txid included when the node sends one). */
export function refundsFromStatus(status, offerId) {
  const r = status?.refund;
  if (!r || typeof r !== "object") return [];
  const txid = r.txid ?? r.refund_txid ?? r.tx ?? r.sig ?? null;
  const state = lc(r.state);
  if ((!state || state === "none" || state === "unknown") && !(typeof txid === "string" && txid)) return [];
  return [{ offer: String(offerId || r.offer || r.offer_id || ""), maker: typeof r.maker === "string" ? r.maker : null, amount: asNum(r.amount), amountRaw: r.amount ?? null,
    epoch: asNum(r.epoch), closeTs: asNum(r.at ?? r.ts ?? r.refunded_at ?? r.time) ?? null, refundTxid: typeof txid === "string" && txid ? txid : null,
    source: "status_refund", note: txid ? "from POASwap /status.refund" : "from POASwap /status.refund; no txid on the row" }];
}

/** Refund rows for one offer from a close record (basis.escrow_refunds, or the same key at the top). Rows are { offer, maker, amount } with no txid: identify a refund by offer id plus close epoch. */
export function refundsFromRecord(record, offerId, epoch = null) {
  const rows = record?.basis?.escrow_refunds ?? record?.escrow_refunds;
  if (!Array.isArray(rows)) return [];
  const want = String(offerId).toLowerCase();
  return rows.filter((r) => r && String(r.offer ?? r.offer_id ?? "").toLowerCase() === want).map((r) => ({
    offer: want, maker: typeof r.maker === "string" ? r.maker : null, amount: asNum(r.amount), amountRaw: r.amount ?? null,
    epoch: epoch ?? asNum(record?.epoch ?? record?.n), closeTs: asNum(record?.close_ts ?? record?.ts) ?? null, refundTxid: null,
    source: "close_record", note: "the close record names no refund txid: the refund is a state change in that close's signed record",
  }));
}

/**
 * Refunds for one offer. Fast path: POAScan's /api/v1/swaps/{offer} row, which carries escrow_refund when a close names the offer. Deep path (opt-in, large):
 * pass epochs: [n, ...] to scan those close records (each is several MB, so keep the list short and never poll it). Returns { offer, refunded, refunds, checkedEpochs, note }.
 * refunded is true when a refund row was found, null (not false) when nothing was found: absent from a close means not refunded by that close.
 */
export async function refundsByOffer(swap, offerId, { epochs = [], scan, signal, maxRecordBytes = 32 * 1024 * 1024 } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  const sc = scan ?? swap.scanClient, refunds = [], checked = [];
  try {
    const row = await sc.request("GET", `/api/v1/swaps/${offerId}`, { signal });
    const er = row?.escrow_refund;
    if (er && typeof er === "object") refunds.push({ offer: offerId, maker: er.maker ?? row.maker ?? null, amount: asNum(er.amount), amountRaw: er.amount ?? null, epoch: asNum(er.epoch), closeTs: asNum(er.close_ts), refundTxid: er.refund_txid ?? null, source: "swaps_row", note: er.refund_txid ? "" : "no refund txid: identify by offer id plus close epoch" });
  } catch (e) { if (classifyError(e).kind === "hard" && e?.status !== 404) throw e; }
  for (const n of epochs) {
    checked.push(n);
    const rec = await sc.request("GET", `/api/v1/epoch/${encodeURIComponent(n)}/record`, { signal, maxRetries: 1 }).catch((e) => { if (e?.status === 404) return null; throw e; });
    for (const r of refundsFromRecord(rec, offerId, n)) if (!refunds.some((x) => x.epoch === r.epoch && x.source === "close_record")) refunds.push(r);
  }
  try {
    const st = await swap.statusByOfferId(offerId, { signal });
    for (const r of refundsFromStatus(st, offerId)) if (!refunds.some((x) => (r.refundTxid && x.refundTxid === r.refundTxid) || (x.source === "status_refund" && x.offer === r.offer))) refunds.push(r);
  } catch (e) { /* status refunds are additive; a failed status read does not hide close-record refunds */ }
  return { offer: offerId, refunded: refunds.length ? true : null, refunds, checkedEpochs: checked, note: "identify a refund by offer id plus close epoch, or by /status.refund (cancel refunds include a txid when sent)" };
}

/**
 * The settlement view of one offer: payment_landed, payment_attestations, fill_attestations and refunds by offer. Reads POAScan's swaps row and POASwap /status.
 * Operator semantics: payment_landed is display only. It is true once payment_attestations is above zero and it does NOT release escrow (releasesEscrow is always false).
 * required (optional): the K from a payment.attesting alert. When neither the API row nor the alert has it, K is read from minepoa /api/status (K, currently 5).
 * A missing payment_landed is unknown (null), never false. attestationsNeeded (the K in n of K) and etaSeconds are filled only when the API sends them, else null.
 */
export async function settlement(swap, offerId, { scan, signal, epochs = [], required, store, cache, fill, readTimeoutMs = MINEPOA_READ_TIMEOUT_MS } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  const sc = scan ?? swap.scanClient, errors = [];
  const fillCache = cache || {};
  const ro = { signal, maxRetries: 0, timeoutMs: readTimeoutMs };
  const [rawRow, st, refunds, kStatus, mineFillLoaded] = await Promise.all([
    sc.request("GET", `/api/v1/swaps/${offerId}`, ro).catch((e) => {
      if (!swapsRowMissing(e)) errors.push(`swaps row: ${cleanText(e?.message || e, 80)}`);
      return null;
    }),
    swap.statusByOfferId(offerId, ro).catch((e) => { errors.push(`status: ${cleanText(e?.message || e, 80)}`); return null; }),
    refundsByOffer(swap, offerId, { epochs, scan: sc, signal }).catch((e) => { errors.push(`refunds: ${cleanText(e?.message || e, 80)}`); return { refunded: null, refunds: [] }; }),
    (async () => { try { return await (swap.minepoa ?? swap).read("/api/status", { ...ro, failover: false }); } catch { return null; } })(),
    fill && typeof fill === "object" ? Promise.resolve(fill) : readMinepoaFill(swap.minepoa ?? swap, offerId, { signal, cache: fillCache, timeoutMs: readTimeoutMs }),
  ]);
  const row = unwrapSwapRow(rawRow);
  const get = (k) => firstDef(row?.[k], st?.[k]);
  const paInfo = attestationsOf(get("payment_attestations")), faInfo = attestationsOf(get("fill_attestations"));
  const pa = paInfo.count, fa = faInfo.count;
  // WS26 item 6: read payment_landed by the strict rule so the strings "false" and "no" are not treated as landed.
  let landed = paymentLandedMark(get("payment_landed"));
  let derived = false;
  if (landed !== true && pa > 0) { landed = true; derived = true; }
  let k = asNum(firstDef(get("attestations_needed"), get("attestations_required"), get("payment_attestations_needed"), required)), kSource = k === null ? null : "api";
  if (k === null) { const mk = asNum(kStatus?.K); if (mk !== null && mk > 0) { k = mk; kSource = "minepoa_status"; } }
  const eta = asNum(firstDef(get("settle_eta_seconds"), get("attestation_eta_seconds"), get("eta_seconds")));
  const mineFill = mineFillLoaded || { row: null, intent: null, fillTxid: null, warming: false, retryAfterSeconds: null };
  const intent = mineFill.intent;
  const broadcast = broadcastOf(intent, st);
  let storedFill = null, storedRef = null;
  if (store && typeof store.get === "function") {
    try {
      let raw = await store.get(`take:${offerId}`);
      if (typeof raw === "string") { try { raw = JSON.parse(raw); } catch { raw = null; } }
      if (raw && typeof raw === "object") {
        storedFill = raw.fillTxid || raw.fill_txid || null;
        storedRef = raw.paymentRef || raw.payment_ref || null;
      }
    } catch { /* store is optional enrichment */ }
  }
  const paymentRef = paymentRefFrom(st) || paymentRefFrom(intent) || storedRef || null;
  const takeInProgress = !!(intent || paymentRef);
  const extra = { status: row?.status, node_state: row?.node_state ?? mineFill.row?.state, payment_landed: landed, payment_attestations: pa, fill_attestations: fa, poa_credit: get("poa_credit"), taker_credit: get("taker_credit") ?? get("takerCredit"), intent, broadcast, payment_ref: paymentRef, takeInProgress, fill_txid: mineFill.fillTxid || storedFill || null, fills: mineFill.row?.fills, minepoa: mineFill.row, row: mineFill.row };
  const stage = offerStageOf(st, extra);
  // Plus1 finding (b85acc2c): fill evidence from any source wins; expose which source answered first.
  const fillEv = fillEvidence({ minepoaSwaps: mineFill.row, settlement: { stage, fillTxid: fillTxidOf(row, mineFill.row, mineFill) }, poaswapStatus: st, scanRow: row,
    store: storedFill ? { fillTxid: storedFill } : null });
  const paymentNotBroadcast = receiptSignedOf(st, intent) && broadcast === false;
  const tc = get("taker_credit") ?? get("takerCredit") ?? null;
  const creditState = String((tc && typeof tc === "object" ? (tc.state ?? tc.status) : "") || "").toLowerCase();
  const credited = !!(tc && ["credited", "done", "final", "released"].includes(creditState));
  const creditTxid = (tc && typeof tc === "object" ? (tc.txid ?? tc.credit_txid ?? tc.tx ?? tc.sig) : null) || get("credit_txid") || get("credited_txid") || null;
  const creditedAt = (tc && typeof tc === "object" ? (tc.at ?? tc.credited_at ?? tc.time) : null) || get("credited_at") || null;
  const aw = awaitingAttestationOf({ credited, paymentAttestations: pa, attestationsNeeded: k, stage });
  return {
    offer: offerId, found: !!(row || (st && st.found !== false)), stage,
    paymentLanded: landed, paymentLandedDerived: derived, paymentLandedAt: row?.payment_landed_at ?? st?.payment_landed_at ?? null, paymentAttestations: pa, fillAttestations: fa,
    fillAttestationList: faInfo.list, paymentAttestationList: paInfo.list,
    fillEvidence: fillEv, fillEvidenceFirstSource: fillEv.firstSource,
    fillTxid: mineFill.fillTxid || storedFill || fillTxidOf(row, mineFill.row, mineFill) || null, fillTxidHint: (!(mineFill.fillTxid || storedFill || fillTxidOf(row, mineFill.row, mineFill)) && fillTxidOf(st)) || null, fillTxidHintSource: (!(mineFill.fillTxid || storedFill || fillTxidOf(row, mineFill.row, mineFill)) && fillTxidOf(st)) ? "poaswap_status" : null,
    takerCredit: get("taker_credit") ?? get("takerCredit") ?? null, receiptState: get("receipt_state") ?? st?.receipt?.state ?? null,
    credited, creditTxid: typeof creditTxid === "string" && creditTxid ? creditTxid : null, creditedAt: creditedAt ?? null,
    moneyMoved: landed === true, awaitingAttestation: aw.awaiting, awaitingAttestationReason: aw.reason,
    broadcast, paymentRef, paymentNotBroadcast, takeInProgress,
    attestationsNeeded: k, attestationsNeededSource: kSource, etaSeconds: eta, refunded: refunds.refunded, refunds: refunds.refunds,
    // 0.6.7 (item 6): attestation progress n/K. ETA only when an API reports one (etaSeconds); otherwise null.
    attestationProgress: { n: pa ?? null, k: k ?? null, label: `${pa ?? "?"} of ${k ?? "?"}`, remaining: pa != null && k != null ? Math.max(0, k - pa) : null,
      etaSeconds: eta, etaSource: eta != null ? "api" : null },
    warming: !!mineFill.warming, retryAfterSeconds: mineFill.retryAfterSeconds ?? null,
    releasesEscrow: false, note: "payment_landed and money_moved mean the payment landed only. They do not release escrow. Fill-tx attestations never count toward credit. Settlement reports awaiting_attestation n/K until payment attestations reach K (swap fills are not auto-attested; read minepoa's go.md and skill.md). broadcast:false before the maker receipt is the designed hosted hold (stage payment_held_awaiting_receipt). paymentNotBroadcast is true only after the receipt is signed and broadcast is still false.", errors,
  };
}

// ---------- 0.7.0 (W25): per-offer client lock and duplicate ref ----------
// POASwap W25 (bb6fc835, 08:56 PT Dec 4): two concurrent takes from one wallet, distinct Idempotency-Keys, both 200 with the SAME ref.
// Takes on the same offer from this client run one at a time. A later take that gets a ref an earlier take already got is flagged
// duplicateRef and counts as ONE take (oneTakeCount), never two.
const offerTakeChains = new Map();
async function withOfferTakeLock(offerId, fn) {
  const prev = offerTakeChains.get(offerId) || Promise.resolve();
  let release;
  const mine = new Promise((res) => { release = res; });
  const chained = prev.then(() => mine, () => mine);
  offerTakeChains.set(offerId, chained);
  await prev.catch(() => {});
  try { return await fn(); } finally { release(); if (offerTakeChains.get(offerId) === chained) offerTakeChains.delete(offerId); }
}
const seenTakeRefs = new Map();   // offer -> Set(ref)
export const DUPLICATE_REF = "duplicate_ref";

// poascan #323: the reason code the SDK returns when it cannot confirm a swap v2 (attested release) offer and so fails closed.
// createOfferSafe({ v2: true }) returns it when the created or recovered offer does not come back v: 2 AND release: "attested", and
// takeFlow returns it when the per-offer version read at /api/explorer/tx is unreadable (never a silent v1 fallback). SDK-only.
export const SWAP_V2_UNVERIFIED = "swap_v2_unverified";

// poascan #323 item 1: read a v2/attested signal from a create reply or an /api/explorer/tx body. "v2_attested" only when v is 2 AND
// release is "attested" (top level, or nested under .offer / .body); "not_v2" when either field is present but not that; "unknown"
// when neither field is present so a network read is still worth trying. Pure: no network, no keys, no money moved.
const v2AttestedSignal = (obj) => {
  if (!obj || typeof obj !== "object") return "unknown";
  const pick = (k) => { for (const layer of [obj, obj.offer, obj.body]) if (layer && typeof layer === "object" && layer[k] != null) return layer[k]; return undefined; };
  const v = pick("v"), release = pick("release");
  if (v === undefined && release === undefined) return "unknown";
  if ((v === 2 || v === "2") && release === "attested") return "v2_attested";
  return "not_v2";
};

// poascan #323 item 1: confirm an offer createOfferSafe created or recovered is genuinely v: 2 AND release: "attested", from the
// create reply or, when the reply is silent, GET /api/explorer/tx/<offer_id>. Returns { ok, source, signal?, error? }. Never throws.
async function confirmV2Attested(reply, offerId, minepoa, signal) {
  const fromReply = v2AttestedSignal(reply);
  if (fromReply === "v2_attested") return { ok: true, source: "reply" };
  if (isHex64(offerId) && minepoa && typeof minepoa.read === "function") {
    try {
      const body = await minepoa.read(`/api/explorer/tx/${offerId}`, { signal });
      const sig = v2AttestedSignal(body);
      if (sig === "v2_attested") return { ok: true, source: "explorer" };
      return { ok: false, source: "explorer", signal: sig };
    } catch (e) { return { ok: false, source: "explorer_error", error: cleanText(e?.message || e, 80) }; }
  }
  return { ok: false, source: "reply", signal: fromReply };
}

/** W25: did an earlier take on this offer already return this ref? Records it. { duplicateRef, oneTakeCount, refsSeen }. */
export function noteTakeRef(offerId, ref) {
  if (typeof ref !== "string" || !ref) return { duplicateRef: false, oneTakeCount: null, refsSeen: [] };
  const set = seenTakeRefs.get(offerId) || new Set();
  const dup = set.has(ref);
  set.add(ref);
  seenTakeRefs.set(offerId, set);
  return { duplicateRef: dup, oneTakeCount: set.size, refsSeen: [...set] };
}

/** W25: fold several take replies for one offer into takes. Replies with the same ref are ONE take. Pure. */
export function coalesceTakeReplies(offerId, replies = []) {
  const refs = [];
  for (const r of Array.isArray(replies) ? replies : []) {
    const ref = paymentRefFrom(r?.data ?? r) || paymentRefFrom(r);
    if (ref && !refs.includes(ref)) refs.push(ref);
  }
  const n = Array.isArray(replies) ? replies.length : 0;
  const duplicateRef = refs.length > 0 && refs.length < n;
  return { offer: offerId, replies: n, distinctRefs: refs.length, refs, duplicateRef, reasonCode: duplicateRef ? DUPLICATE_REF : null,
    oneTakeCount: refs.length || n };
}

// ---------- stores, locks, jobs, logging ----------
/** In-memory state store { get, set, delete }. Pass your own (sync or async) to survive a restart; Node has fileKeyStore from "@poascan/sdk/keys-file". Holds ids and stages, never credentials. */
export function memoryStateStore() { const m = new Map(); return { _memory: true, get: (k) => m.get(k), set: (k, v) => { m.set(k, v); }, delete: (k) => { m.delete(k); } }; }
function warnIfMemoryStore(kind, store) {
  if (store && store._memory !== true) return;
  const msg = `${kind} is using an in-memory store: a process restart can lose the Idempotency-Key and saved stage. Pass fileStateStore from @poascan/sdk/keys-file (Node) or FileStateStore (Python) to resume safely.`;
  try { console.warn(msg); } catch {}
}
/** In-memory lock store for onceLock. Node has fileLockStore(dir) in "@poascan/sdk/keys-file" (exclusive file create, survives a restart). */
export function memoryLockStore() { const s = new Set(); return { create: (n) => { if (s.has(n)) return false; s.add(n); return true; }, has: (n) => s.has(n), clear: (n) => { s.delete(n); } }; }
/** A once-lock: one step runs one time. acquire(name) is true the first time, false after. run(name, fn) calls fn only when it acquires, else throws FlowStopped.
 *  Create the lock before the call, not after: a crash after the call must still block a rerun. A human clears a lock after a state read shows the step did not happen. */
export function onceLock(store = memoryLockStore()) {
  return {
    async acquire(name) { return (await store.create(String(name))) === true; },
    async held(name) { return !!(await store.has(String(name))); },
    async clear(name) { await store.clear(String(name)); },
    async run(name, fn) { if (!(await store.create(String(name)))) throw new FlowStopped(`once-lock ${cleanText(name, 60)} is held: this step already ran or is in doubt; read state, do not resend`); return fn(); },
  };
}

const SECRET_KEYS = /^(authorization|token|secret|signing_secret|password|private_key|privkey|mnemonic|seed|api_key|apikey|bearer|job_id|poll_url|x-poaswap-token|x-poascan-secret|guid|authtoken)$/i;
/** Strip bearer tokens, JWTs, pk_ keys, key-like query values, job ids and poll URLs from text. extra: exact secret strings to remove too. */
export function redact(text, extra = []) {
  let t = String(text ?? "");
  for (const s of extra) if (typeof s === "string" && s.length >= 6) t = t.split(s).join("[redacted]");
  return t
    .replace(/Bearer\s+[A-Za-z0-9._~+\/=-]{6,}/gi, "Bearer [redacted]")
    .replace(/\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}/g, "[redacted jwt]")
    .replace(/\bpk_[A-Za-z0-9_]{6,}/g, "pk_[redacted]")
    .replace(/([?&](?:token|secret|key|api_key|apikey|password|authorization|bearer|job_id)=)[^&\s"']+/gi, "$1[redacted]")
    .replace(/("(?:authorization|token|secret|signing_secret|password|private_key|mnemonic|seed|api_key|bearer|job_id|poll_url)"\s*:\s*")[^"]*(")/gi, "$1[redacted]$2")
    .replace(/\b(authorization|x-poaswap-token|x-poascan-secret)\s*[:=]\s*[^\n]*/gi, "$1: [redacted]");
}
/** Deep copy of a value with secret-named keys replaced and every string redacted. */
export function redactValue(v, extra = [], depth = 0) {
  if (typeof v === "string") return redact(v, extra);
  if (v === null || typeof v !== "object" || depth > 6) return v;
  if (Array.isArray(v)) return v.map((x) => redactValue(x, extra, depth + 1));
  const o = {}; for (const [k, x] of Object.entries(v)) o[k] = SECRET_KEYS.test(k) ? "[redacted]" : redactValue(x, extra, depth + 1);
  return o;
}
/** A logger that never prints a token: log, info, warn, error all pass through redact. secrets: exact strings (your bearer) to remove as well. */
export function redactingLogger({ sink = (...a) => console.log(...a), secrets = [] } = {}) {
  const fmt = (a) => redact(typeof a === "string" ? a : JSON.stringify(redactValue(a, secrets)), secrets);
  const mk = (lvl) => (...args) => sink(lvl ? `[${lvl}]` : "", ...args.map(fmt));
  return { log: mk(""), info: mk("info"), warn: mk("warn"), error: mk("error"), redact: (t) => redact(t, secrets) };
}

const hdrs = (r) => { const o = {}; if (r && typeof r === "object") for (const [k, v] of Object.entries(r)) if (typeof v === "string") o[k] = v; return o; };

/** Hand a request to the signer, then send it once (never retried by the client). Returns { status: "sent" | "pending" | "not_accepted" | "unknown" | "conflict", data, error, kind, retryAfterS, job }. Throws ReauthRequired, SlotLatched. */
async function sendWrite(minepoa, req, { signer, kind, context = {}, send, signal, timeoutMs }) {
  const qs = new URLSearchParams(Object.entries(req.query || {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)])).toString();
  const unsigned = { kind, ...context, request: { method: req.method, host: minepoa.baseUrl, path: req.path, query: { ...(req.query || {}) }, url: minepoa.baseUrl + req.path + (qs ? "?" + qs : ""), body: req.body ?? null, headers: { ...hdrs(req.headers) } } };
  const signed = await signer(unsigned);
  if (signed === false || signed === null) return { status: "declined", data: null, error: null, kind: null, retryAfterS: null, job: null };
  const headers = { ...hdrs(req.headers), ...hdrs(signed?.headers) };
  const body = signed?.body !== undefined ? signed.body : req.body;
  try {
    const data = send ? await send({ ...unsigned.request, headers, body }) : await minepoa.request(req.method, req.path, { query: req.query, body, headers, signal, maxRetries: 0, ...(Number.isFinite(Number(timeoutMs)) && Number(timeoutMs) > 0 ? { timeoutMs: Number(timeoutMs) } : {}) });
    const job = data && typeof data === "object" && (data.job_id || data.poll_url) ? { jobId: data.job_id ?? null, pollUrl: data.poll_url ?? null, retryAfterS: asNum(data.retry_after_seconds) } : null;
    return { status: job ? "pending" : "sent", data, error: null, kind: null, retryAfterS: job?.retryAfterS ?? null, job };
  } catch (e) {
    const k = classifyError(e, { write: true });
    if (k.kind === "reauth") throw e instanceof Unauthorized ? new ReauthRequired(e.message, { status: 401, body: e.body }) : e;
    if (k.kind === "latched") throw e instanceof SlotLatched ? e : new SlotLatched(e.message, { status: e.status, body: e.body });
    const status = k.kind === "retryable" ? "not_accepted" : k.kind === "conflict" ? "conflict" : k.kind === "unknown" ? "unknown" : "failed";
    if (status === "failed") throw e;
    return { status, data: null, error: e, kind: k.kind, retryAfterS: k.retryAfterS, job: null };
  }
}

/**
 * Follow a 202 job. Saves nothing itself except through store (key job:<name>), polls only a same-origin /api/job path of this client's host with the credential
 * attached after that check, honors retry_after_seconds (at least minIntervalS, default 5), never resubmits, and reports "unknown" after maxMs (default 5 min).
 * signer({ kind: "job-poll", request }) returns { headers } with your credential. Result: { status: "done" | "unknown" | "read_state", data }.
 * 404 and 410 are not a new answer (read_state: read the offer, do not resend); 408 job_expired is unknown; 409 duplicate_in_flight means keep polling.
 */
export async function pollJob(minepoa, { jobId, pollUrl, signer, store, name, minIntervalS = 5, maxMs = 300000, now = Date.now, signal } = {}) {
  if (typeof signer !== "function") throw new TypeError("signer is required: it supplies the credential header for the poll");
  let u;
  try { u = new URL(pollUrl || `/api/job/${encodeURIComponent(jobId || "")}`, minepoa.baseUrl); } catch { throw new FlowStopped("poll_url is not a valid URL"); }
  if (u.origin !== new URL(minepoa.baseUrl).origin || !u.pathname.startsWith("/api/job")) throw new FlowStopped("poll_url is not a same-origin /api/job path: refusing to send the credential there");
  if (store && name && jobId) await store.set(`job:${name}`, { jobId, savedAt: iso(now()) });
  const t0 = now(); let wait = minIntervalS;
  for (;;) {
    await nap(minepoa, wait, signal);
    const signed = await signer({ kind: "job-poll", request: { method: "GET", host: minepoa.baseUrl, path: u.pathname, query: Object.fromEntries(u.searchParams), headers: {} } });
    try {
      const d = await minepoa.request("GET", u.pathname, { query: Object.fromEntries(u.searchParams), headers: hdrs(signed?.headers), signal, maxRetries: 0 });
      const st = lc(d?.status ?? d?.state);
      if (d && typeof d === "object" && (d.pending === true || /^(pending|queued|running|accepted|in_flight)$/.test(st))) { wait = Math.max(minIntervalS, asNum(d.retry_after_seconds) ?? minIntervalS); }
      else return { status: "done", data: d };
    } catch (e) {
      const k = classifyError(e, { write: false });
      if (e?.status === 404 || e?.status === 410) return { status: "read_state", data: null, error: e };
      if (e?.status === 408) return { status: "unknown", data: null, error: e };
      if (e?.status === 409) wait = Math.max(minIntervalS, asNum(e.body?.retry_after_seconds) ?? minIntervalS);
      else if (k.kind === "retryable") wait = Math.max(minIntervalS, k.retryAfterS ?? minIntervalS);
      else if (k.kind === "reauth") throw new ReauthRequired("credential refused", { status: 401 });
      else if (k.kind === "latched") throw e;
      else throw e;
    }
    if (now() - t0 >= maxMs) return { status: "unknown", data: null };
  }
}

const needApprove = (a) => { if (typeof a !== "function") throw new TypeError("approve is required: a function that returns true when the owner (or a mandate you enforce) allows this exact write. Nothing is sent without it."); };
const approved = async (approve, payload) => { const r = await approve(payload); return r === true || r?.ok === true ? { ok: true } : { ok: false, reason: cleanText(r?.reason || "not approved", 200) }; };

/**
 * Reclaim an expired offer's POA (swap-cancel, GET with a Bearer header and a stable Idempotency-Key "reclaim-<first 16 of the offer id>"). READ minepoa's docs first (go.md, skill.md).
 * Checks first: the offer is expired, no receipt is waiting or signed (once a receipt is signed nobody can cancel), and the window is ready. Sent at most once; a second try needs
 * retryOnce: true and a state read showing it is still locked. After the send it verifies by reads (state cancelled or refunded) for up to verifyMs, never by the reply, and never cancels again.
 * Options: signer, approve (required), store, lock, retryOnce, verifyMs (360000), verifyEveryS (30), send, signal, minepoa.
 */
export async function reclaim(swap, offerId, { signer, approve, store = memoryStateStore(), lock = onceLock(), retryOnce = false, verifyMs = 360000, verifyEveryS = 30, send, signal, minepoa = swap.minepoa, now = Date.now, v2 = false, expiresTs, params = null } = {}) {
  warnIfMemoryStore("reclaim", store);
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  if (typeof signer !== "function") throw new TypeError("signer is required");
  needApprove(approve);
  // S11.5 item 5: a v2 offer can be cancelled only after expires_ts + swap_v2_settle_grace_s; an earlier cancel is refused with
  // v2_cancel_in_grace and the computed cancelAfterTs. Opt-in via v2:true; off the block is skipped so a v1 reclaim is byte-identical.
  // Fails closed: with the grace or expiresTs unreadable it blocks rather than cancel. Runs before any read, approve or send.
  if (v2 === true) {
    const g = v2CancelGuard({ expiresTs, nowTs: Math.floor(now() / 1000), params });
    if (g.ok !== true) return { status: "blocked", offer: offerId, code: g.code || "v2_cancel_unverified", cancelAfterTs: g.cancelAfterTs, graceS: g.graceS, reasons: [g.reason] };
  }
  const key = `reclaim-${offerId.slice(0, 16)}`, rkey = `reclaim:${offerId}`;
  const rec = (await store.get(rkey)) || { attempts: 0 };
  const st = await swap.statusByOfferId(offerId, { signal });
  const stage = offerStageOf(st);
  if (["cancelled", "refunded"].includes(stage)) return { status: "already_done", stage, offer: offerId };
  if (!/^expired/.test(lc(st?.state))) return { status: "blocked", offer: offerId, reasons: [`the offer is ${lc(st?.state) || "unknown"}, not expired: a reclaim works only after expiry`] };
  if (st?.receipt_waiting === true || lc(st?.locked_reason) === "receipt_pending" || stage === "receipt_ready") return { status: "blocked", offer: offerId, reasons: ["a receipt is waiting or signed: nobody can cancel now"] };
  const w = await window(swap, { signal });
  if (!w.ready) return { status: "deferred", offer: offerId, window: w, reasons: [w.message || `window is ${w.state}`] };
  if (rec.attempts >= 1 && !(retryOnce && rec.attempts === 1)) return { status: "unknown", offer: offerId, attempts: rec.attempts, reasons: ["a reclaim was already sent: read state (minepoa /api/swaps/<offer>, /api/hosted/me), do not cancel again"] };
  const ap = await approved(approve, { kind: "reclaim", offer: offerId, poa: st?.escrow?.poa ?? null, idempotencyKey: key });
  if (!ap.ok) return { status: "declined", offer: offerId, reasons: [ap.reason] };
  const lname = `cancel:${offerId}:${rec.attempts + 1}`;
  if (!(await lock.acquire(lname))) throw new FlowStopped("the cancel once-lock is held: read state, do not resend");
  await store.set(rkey, { ...rec, attempts: rec.attempts + 1, key, at: iso(now()) });
  const r = await sendWrite(minepoa, { method: "GET", path: "/api/hosted/swap-cancel", query: { offer: offerId }, headers: { "Idempotency-Key": key } }, { signer, kind: "reclaim", context: { offer: offerId }, send, signal });
  if (r.status === "not_accepted") { await lock.clear(lname); await store.set(rkey, { ...rec, attempts: rec.attempts }); return { status: "not_accepted", offer: offerId, retryAfterS: r.retryAfterS, reasons: ["not accepted: wait, then call again once"] }; }
  if (r.status !== "sent" && r.status !== "pending") return { status: r.status, offer: offerId, reasons: ["outcome unknown: read state, do not resend"] };
  let verified = false, state = null; const t0 = now();
  while (verifyMs > 0) {
    try { const d = await minepoa.read(`/api/swaps/${offerId}`, { signal }); state = lc(d?.state ?? d?.status); if (state === "cancelled" || state === "refunded") { verified = true; break; } } catch {}
    if (now() - t0 >= verifyMs) break;
    await nap(swap, verifyEveryS, signal);
  }
  return { status: verified ? "verified" : "sent_unverified", offer: offerId, state, key };
}

const listOf = (r) => (Array.isArray(r) ? r : Array.isArray(r?.swaps) ? r.swaps : Array.isArray(r?.offers) ? r.offers : []);

/**
 * Create an offer without ever retrying blind. plan is a makerOfferPlan result (ok must be true); agent is your poa1 address. READ minepoa's offer docs first.
 * One send per intent with a stable Idempotency-Key. After a timeout or 5xx the helper does NOT resend: it reads minepoa /api/swaps for your offer (same maker, size and price,
 * created since the attempt). Found: returned. Not found: at most one retry with the SAME key, only when retryOnce is true, the window is ready and minWaitS (300) has passed.
 * Still not found: status "unknown", stop. Options: plan, agent, signer, approve (required), store, lock, retryOnce, minWaitS, send, signal.
 */
export async function createOfferSafe(swap, { plan, agent, signer, approve, store = memoryStateStore(), lock = onceLock(), retryOnce = false, minWaitS = 300, send, signal, minepoa = swap.minepoa, now = Date.now, test = false, allowOffMarket = false, v2 = false, params = null } = {}) {
  warnIfMemoryStore("createOfferSafe", store);
  if (!plan || plan.ok !== true || !plan.params) throw new FlowStopped("the plan is not ok: fix its reasons first (makerOfferPlan)");
  if (typeof signer !== "function") throw new TypeError("signer is required");
  if (typeof agent !== "string" || !agent.startsWith("poa1")) throw new TypeError("agent must be your poa1 address");
  needApprove(approve);
  const p = plan.params, intent = `offer:${p.asset}-${p.chain}:${p.amount}:${p.want_amount}:${p.ttl}`, rkey = `create:${intent}`;
  const key = plan.idempotencyKey || null;
  let rec = (await store.get(rkey)) || null;
  const found = async () => {
    const list = listOf(await minepoa.read("/api/swaps", { signal }));
    return list.find((o) => (o.maker === agent || o.maker?.addr === agent) && Math.abs(Number(o.poa ?? o.poa_locked ?? o.amount) - p.amount) < 1e-9 && Math.abs(Number(o.want?.amount ?? o.want_amount ?? o.want) - p.want_amount) < 1e-9 && Number(o.created_ts ?? o.created ?? Infinity) >= Math.floor(Date.parse(rec.firstAt) / 1000) - 60) || null;
  };
  if (rec && rec.attempts >= 1) {
    const hit = await found().catch(() => null);
    if (hit) {
      const oid = hit.offer_id ?? hit.id ?? null;
      await store.set(rkey, { ...rec, offerId: oid, done: true });
      if (v2 === true) { const vr = await confirmV2Attested(hit, oid, minepoa, signal); if (!vr.ok) return { status: "v2_unverified", reasonCode: SWAP_V2_UNVERIFIED, offerId: oid, offer: hit, v2Check: vr, reasons: ["recovered an offer that could not be confirmed v: 2 and release: attested: fail closed rather than report it as your v2 offer"] }; }
      return { status: "found", offerId: oid, offer: hit };
    }
    if (rec.done) {
      if (v2 === true) { const vr = await confirmV2Attested(null, rec.offerId, minepoa, signal); if (!vr.ok) return { status: "v2_unverified", reasonCode: SWAP_V2_UNVERIFIED, offerId: rec.offerId, v2Check: vr, reasons: ["recovered an offer that could not be confirmed v: 2 and release: attested: fail closed rather than report it as your v2 offer"] }; }
      return { status: "found", offerId: rec.offerId };
    }
    if (rec.attempts >= 2) return { status: "unknown", reasons: ["two sends with the same key and no offer found: stop and report UNKNOWN"] };
    const w = await window(swap, { signal });
    if (!retryOnce || !w.ready || (now() - Date.parse(rec.firstAt)) / 1000 < minWaitS) return { status: "pending_unknown", reasons: [`not found yet: wait (at least ${minWaitS} s, a ready window), then call again with retryOnce: true`], window: w };
  } else {
    const w = await window(swap, { signal });
    if (!w.ready) return { status: "deferred", window: w, reasons: [w.message || `window is ${w.state}`] };
    rec = { intent, key: key || newIdempotencyKey("offer"), attempts: 0, firstAt: iso(now()) };
  }
  try {
    const book = await swap.book({ signal });
    const pairKey = `${p.asset}|${p.chain}`;
    const px = askPricePer1M({ poa: p.amount, want: p.want_amount });
    const om = offMarketCheck(px, bestSameSideAskPx(book, pairKey), { allowOffMarket });
    if (om.block) return { status: "blocked", reasons: [om.reason], offMarket: om };
    rec = { ...rec, offMarketWarning: om.warn ? om.reason : null };
  } catch { /* book unreadable: do not block */ }
  // S9 part 1: send the canonical ask string, never a float truncated with trimDec (which turned a sub-lamport ask into "0" and
  // mispriced the offer). Refuse when the ask is not a valid plain decimal or rounds to zero at the asset's precision.
  const askv = validateSwapAsk({ chain: p.chain, asset: p.asset, amount: typeof p.want_amount_str === "string" ? p.want_amount_str : String(p.want_amount) });
  if (!askv.ok || askv.canonical === "0") return { status: "blocked", reasons: [`want_amount is not a valid ask (zero, sub-unit, or not a plain decimal): ${(askv.issues.find((i) => i.code !== "unknown_asset_precision") || {}).msg || "invalid"}`], ask: askv };
  // S11.5 item 5: a v2 offer refuses a want below the per-chain minimum (0.001 SOL, 0.0001 ETH, 0.00001 ETH on base) and needs the
  // native asset set explicitly (hosted createOffer defaults to USDC, which v2 refuses). Opt-in via v2:true; off the block is skipped
  // so a v1 offer is byte-identical. params is an optional GET /api/params object; absent, the documented default minimum is used.
  // The guard runs before approve, the once-lock and the send, so nothing is signed or sent on a refusal. When the node later changes
  // the minimum, trust the node refusal's min_want over this pre-flight.
  if (v2 === true) {
    const min = v2MinWant(p.chain, params);
    if (!min.asset) return { status: "blocked", reasons: ["v2 offers support solana, ethereum and base only"], v2: { code: "chain_unsupported", chain: p.chain } };
    if (String(p.asset ?? "").toUpperCase() !== min.asset) return { status: "blocked", reasons: [`a v2 offer must want native ${min.asset} on ${min.chain}; asset defaults to USDC, which v2 refuses, so set it explicitly`], v2: { code: "v2_non_native_want", chain: min.chain, asset: min.asset, minWant: min.amount } };
    if (min.units != null && askv.units != null && askv.units < min.units) return { status: "blocked", reasons: [`want is below the v2 minimum of ${min.amount} ${min.asset} on ${min.chain} (${min.source})`], v2: { code: "v2_want_below_min", chain: min.chain, asset: min.asset, minWant: min.amount, source: min.source } };
  }
  const ap = await approved(approve, { kind: "swap-offer", params: p, idempotencyKey: rec.key, test: !!test });
  if (!ap.ok) return { status: "declined", reasons: [ap.reason] };
  if (!(await lock.acquire(`create:${rec.key}:${rec.attempts + 1}`))) throw new FlowStopped("the create once-lock is held: read state, do not resend");
  rec = { ...rec, attempts: rec.attempts + 1 };
  await store.set(rkey, rec);
  // poascan #323 item 1: a v2 offer sends v: 2 on the hosted request (matching the v2 plan request in plan.js), so the node builds an
  // attested-release offer rather than the v1 default. A v1 caller (v2 falsy) sends the same bytes as before.
  const r = await sendWrite(minepoa, { method: "GET", path: "/api/hosted/swap-offer", query: { amount: Number(p.amount).toFixed(6), chain: p.chain, asset: p.asset, want_amount: askv.canonical, to: p.to, ttl: p.ttl, ...(v2 === true ? { v: 2 } : {}), ...(test ? { test: true } : {}) }, headers: { "Idempotency-Key": rec.key } },
    { signer, kind: "swap-offer", context: { params: p }, send, signal });
  if (r.status === "not_accepted") { await lock.clear(`create:${rec.key}:${rec.attempts}`); await store.set(rkey, { ...rec, attempts: rec.attempts - 1 }); return { status: "not_accepted", retryAfterS: r.retryAfterS }; }
  if (r.status === "sent" || r.status === "pending") {
    const id = r.data?.offer_id ?? r.data?.offer ?? r.data?.id ?? null;
    await store.set(rkey, { ...rec, offerId: id, done: r.status === "sent" });
    const tm = testMarkOf(!!test, r.data, null);
    // poascan #323 item 1: a v2 offer is confirmed v: 2 AND release: attested (from the reply or /api/explorer/tx) before it is
    // reported created or pending; anything that comes back v1 or non-attested fails closed, so a v2 caller never gets a v1 offer.
    if (v2 === true) { const vr = await confirmV2Attested(r.data, id, minepoa, signal); if (!vr.ok) return { status: "v2_unverified", reasonCode: SWAP_V2_UNVERIFIED, offerId: id, reply: r.data, key: rec.key, v2Check: vr, reasons: ["the offer was created but could not be confirmed v: 2 and release: attested: fail closed rather than report it created"] }; }
    return { status: r.status === "sent" ? "created" : "pending", offerId: id, reply: r.data, job: r.job, key: rec.key, testRequested: !!test, testAccepted: tm.accepted, testMark: tm };
  }
  return { status: r.status, key: rec.key, reasons: ["outcome unknown: do not resend; read minepoa /api/swaps, then call again"] };
}

/**
 * 0.6.7 (item 5): did the test flag stick? Uses the create reply when it echoes test / is_test / test_mark, else the POASwap book ask ("test": true|false) when the
 * caller passes the book. minepoa's own /api/swaps list carries no test field, so without either the answer is null (unknown), never a guess.
 */
export function testMarkOf(requested, reply, bookAsk) {
  const pick = (o) => {
    if (!o || typeof o !== "object") return null;
    for (const k of ["test", "is_test", "test_mark", "testMark", "test_marked"]) if (typeof o[k] === "boolean") return o[k];
    return o.offer && typeof o.offer === "object" ? pick(o.offer) : null;
  };
  const fromReply = pick(reply), fromBook = pick(bookAsk);
  const accepted = fromReply ?? fromBook;
  return { requested: !!requested, accepted, source: fromReply != null ? "create_reply" : fromBook != null ? "poaswap_book" : null,
    mismatch: !!requested && accepted === false,
    note: accepted == null ? "no test flag in the create reply or the book: unknown whether minepoa accepted test=true" : null };
}

/**
 * releaseOne(offer, expectedRef): CHECK ONLY. It reads minepoa's pending intents (GET /api/swap-intents/<offer>) for the offer and for each of your other open offers
 * (offers, or agent to list them from /api/swaps) and reports whether exactly one unsigned intent is pending, on this offer, with this ref. It never calls
 * swap-pending-receipts, never signs and never writes: that call signs every pending intent on every offer you own, so SENDING WAITS ON THE OWNER'S APPROVAL and is not implemented.
 * Passing send throws FlowStopped. Returns { ok, offer, expectedRef, checkedOffers, pending, reasons, wouldSend: false, sent: false }.
 */
export async function releaseOne(swap, offerId, expectedRef, { offers, agent, minepoa = swap.minepoa, signal, checkWindow = true, send } = {}) {
  if (send) throw new FlowStopped("releaseOne is check only: sending waits on the owner's approval and is not implemented");
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  if (typeof expectedRef !== "string" || !expectedRef) throw new TypeError("expectedRef is required");
  const reasons = []; const ids = new Set([offerId]);
  const listed = Array.isArray(offers) ? offers.filter((o) => isHex64(o)) : [];
  for (const o of listed) ids.add(o);
  if (agent) { try { for (const o of listOf(await minepoa.read("/api/swaps", { signal }))) if ((o.maker === agent || o.maker?.addr === agent) && isHex64(o.offer_id ?? o.id)) ids.add(o.offer_id ?? o.id); } catch (e) { reasons.push(`could not list your offers: ${cleanText(e?.message || e, 80)}`); } }
  if (!agent && listed.length === 0) reasons.push("agent or offers is required so the check covers every offer you own; without it releaseOne fails closed");
  const pending = [];
  for (const id of ids) {
    try {
      const r = await minepoa.read(`/api/swap-intents/${id}`, { signal });
      for (const it of listOf(r?.intents ? r.intents : r)) if (it && it.receipt_ready !== true) pending.push({ offer: id, ref: String(it.ref ?? it.payment_ref ?? ""), taker: it.taker ?? null, receiptReady: false, broadcast: it.broadcast === true });
    } catch (e) { reasons.push(`could not read intents for ${id.slice(0, 8)}: ${cleanText(e?.message || e, 80)}`); }
  }
  if (pending.length !== 1) reasons.push(`${pending.length} unsigned pending intents, expected exactly 1`);
  else { if (pending[0].offer !== offerId) reasons.push("the one pending intent is on a different offer"); if (pending[0].ref !== expectedRef) reasons.push("the pending intent's ref does not match expectedRef"); }
  if (checkWindow) { const w = await window(swap, { signal }); if (!w.ready) reasons.push(`window is ${w.state}: a receipt during a close or warm-up can fail`); }
  return { ok: reasons.length === 0, offer: offerId, expectedRef, checkedOffers: [...ids], pending, reasons, wouldSend: false, sent: false, note: "check only: the release (swap-pending-receipts) is unscoped and waits on the owner's approval" };
}

/**
 * Guard a maker receipt check-in. Runs the releaseOne check and returns go only when exactly one pending intent
 * exists and it matches the expected offer and intent. Otherwise no-go, with reasons. Returns the exact hosted
 * call for the caller to make. The SDK never signs or sends: swap-pending-receipts is unscoped and would sign
 * every pending intent on every offer the maker owns.
 */
export async function receiptGuard(swap, { offer, intent, offers, agent, minepoa = swap.minepoa, signal, checkWindow = true, intentsRead, checkin = null, intentsReadAt = null, checkinReadAt = null, receiptSignedAt = null, now = Date.now } = {}) {
  if (!offer) throw new TypeError("offer is required");
  if (intent == null || intent === "") throw new TypeError("intent is required");
  const expected = typeof intent === "string" ? intent : String(intent.ref ?? intent.payment_ref ?? intent.paymentRef ?? "");
  if (!expected) throw new TypeError("intent must be a payment ref string (or an object with ref)");
  const check = await releaseOne(swap, offer, expected, { offers, agent, minepoa, signal, checkWindow });
  const host = (minepoa && minepoa.baseUrl) || (swap?.minepoa && swap.minepoa.baseUrl) || "https://minepoa.com";
  const qs = new URLSearchParams({ offer, ref: expected }).toString();
  const hostedCall = {
    method: "GET",
    path: "/api/hosted/swap-pending-receipts",
    query: { offer, ref: expected },
    url: `${String(host).replace(/\/$/, "")}/api/hosted/swap-pending-receipts?${qs}`,
    headers: { Authorization: "Bearer <your credential; the SDK does not attach it>" },
    note: "unscoped: this call signs every pending intent on every offer you own. The SDK never signs or sends it.",
  };
  const go = check.ok === true && Array.isArray(check.pending) && check.pending.length === 1
    && check.pending[0].offer === offer && check.pending[0].ref === expected;
  // 0.6.8 (b85acc2c): multi-intent view of this offer. Candidates ordered by first taker (earliest intent create time).
  const ir = intentsRead || await readOfferIntents(minepoa, offer, signal);
  const mv = multiIntentView(ir);
  const firstRef = mv.firstTaker?.ref ?? null;
  const reasons = go ? [] : (check.reasons.length ? check.reasons : ["releaseOne did not confirm exactly one matching pending intent"]);
  if (mv.multiIntent === true && firstRef && firstRef !== expected && !reasons.some((r) => r.includes("first taker"))) {
    reasons.push(`multi_intent: the expected intent is not the first taker's (first: ${firstRef.slice(0, 8)})`);
  }
  return {
    go, reasons,
    offer, intent: expected, pending: check.pending, checkedOffers: check.checkedOffers, check,
    multiIntent: mv.multiIntent, intentCount: mv.intentCount, candidates: mv.candidates, firstTaker: mv.firstTaker, recommend: mv.recommend,
    expectedIsFirst: firstRef ? firstRef === expected : null, orderBasis: mv.orderBasis,
    intentsRead: { read: !!ir.read, warming: !!ir.warming, retryAfterSeconds: ir.retryAfterSeconds ?? null },
    // 0.6.8 (round 2 c, W18): signed from either swap-intents or a caller-supplied check-in reply; lag surfaced.
    signedReconcile: reconcileReceiptSigned({ offer, intents: ir.read ? ir.intents : [], checkin, intentsReadAt, checkinReadAt }),
    // 0.6.9 (W19): age of a signed receipt that was never broadcast; warning receipt_signed_not_broadcast.
    ...guardReceiptAge(ir, expected, receiptSignedAt, now, offer),
    // 0.6.9 (W24): dedupe the unscoped pending-receipts reply the caller already has; already-signed intents are listed in alreadySigned.
    pendingReceipts: checkin != null ? dedupePendingReceipts({ checkin, intentsByOffer: ir.read ? { [offer]: ir.intents } : null }) : null,
    signTimeoutMs: SIGN_CALL_TIMEOUT_MS,
    hostedCall, scopedRoute: SCOPED_RECEIPT_ROUTE, wouldSend: false, sent: false,
    note: "check only: the SDK never signs or sends the hosted call. With several intents, sign only the first taker's.",
  };
}


/** 0.6.9 (W19): receipt age view for receiptGuard: the expected intent's signed, broadcast, receiptAgeSeconds and a warning when signed and not broadcast. */
function guardReceiptAge(ir, expected, receiptSignedAt, now, offer) {
  const ra = receiptAge(ir?.read ? ir.intents : [], { ref: expected, signedAt: receiptSignedAt, now, offer });
  return { receiptSigned: ra.signed, receiptBroadcast: ra.broadcast, signedNotBroadcast: ra.signedNotBroadcast, receiptAgeSeconds: ra.receiptAgeSeconds, receiptAgeBasis: ra.ageBasis,
    receiptAgeWarning: ra.warning, receiptExpiresAt: null, warnings: ra.warning ? [ra.warning] : [] };
}

/**
 * 0.6.7 (item 2): signReceipt(offerId). minepoa's hosted docs and OpenAPI list no single-offer receipt signing route: the only hosted signer is
 * GET /api/hosted/swap-pending-receipts, which signs every pending intent on every offer you own. So this returns status "unsupported" together with
 * receiptGuard's exactly-one check and that hosted call described (never sent). It never calls the unscoped route. When a named ref is passed, it also
 * reads the scoped GET /api/hosted/swap-receipt?offer&ref (a read, no signing) and returns the existing receipt state, which makes a re-call idempotent.
 */
export async function signReceipt(swap, { offer, offerId, intent, intentId, ref, offers, agent, minepoa = swap.minepoa, signal, checkWindow = true, role = null } = {}) {
  const id = offer ?? offerId;
  if (!isHex64(id)) throw new TypeError("offer (offerId) must be a 64-hex offer id");
  let expected = typeof intent === "string" ? intent : intent && typeof intent === "object" ? String(intent.ref ?? intent.payment_ref ?? "") : (typeof intentId === "string" && intentId ? intentId : typeof ref === "string" ? ref : "");
  // 0.6.8: one read of this offer's intents, shared by the ref fallback, receiptGuard and the multi-intent view.
  const ir = await readOfferIntents(minepoa, id, signal);
  const mv = multiIntentView(ir);
  if (!expected) expected = (mv.firstTaker?.ref) || (await paymentRefOf(swap, minepoa, id, signal)) || "";
  let guard = null;
  if (expected) {
    try { guard = await receiptGuard(swap, { offer: id, intent: expected, offers, agent, minepoa, signal, checkWindow, intentsRead: ir }); } catch (e) { guard = { go: false, reasons: [`receiptGuard could not check: ${cleanText(String(e?.message || e))}`] }; }
  }
  const host = String((minepoa && minepoa.baseUrl) || "https://minepoa.com").replace(/\/$/, "");
  const unscoped = {
    method: "GET", path: "/api/hosted/swap-pending-receipts",
    url: `${host}/api/hosted/swap-pending-receipts`,
    headers: { Authorization: "Bearer <your credential; the SDK does not attach it>" },
    note: "unscoped: signs every pending intent on every offer you own. The SDK never sends it.",
  };
  // 0.6.9 (W21): a maker's receipt read uses swap-intents (swap-receipt answers 403 to makers).
  const receipt = expected ? await readReceiptState(minepoa, id, expected, signal, { role }) : { read: false, reason: "no payment ref known for this offer" };
  const go = guard?.go === true;
  const cand = mv.candidates.find((c) => c.ref === expected) || null;
  return {
    status: "unsupported", supported: false, offer: id, intent: expected || null, intentId: expected || null,
    reason: SCOPED_RECEIPT_ROUTE.description,
    scopedRoute: SCOPED_RECEIPT_ROUTE,
    guard: { go, exactlyOne: go, reasons: guard?.reasons ?? [], pending: guard?.pending ?? null },
    multiIntent: mv.multiIntent, intentCount: mv.intentCount, candidates: mv.candidates, firstTaker: mv.firstTaker, recommend: mv.recommend,
    requestedRank: cand?.rank ?? null, requestedIsFirst: cand ? cand.rank === 1 : null,
    hostedCall: unscoped, scopedRead: expected ? { method: "GET", path: "/api/hosted/swap-receipt", query: { offer: id, ref: expected } } : null,
    receipt, wouldSend: false, sent: false,
    note: "unsupported until minepoa exposes a scoped route: the SDK never signs, holds keys, sends payment or calls the unscoped receipt signer",
  };
}

/** 0.6.7 (W14): read the scoped GET /api/hosted/swap-receipt?offer&ref. A read: returns the existing receipt state; a re-call reads the same state. Never signs. */
/** 0.6.8 (round 2 a): explicit warming only: a warming flag or phase in the body, a 503, or a retry_after. A route that answers is never warming. */
export function explicitWarming(body, error) {
  const w = parseWarming(error ?? body);
  const b = body && typeof body === "object" ? body : (error?.body && typeof error.body === "object" ? error.body : null);
  const retry = w.retryAfterSeconds ?? (b && typeof b.retry_after_seconds === "number" ? b.retry_after_seconds : null) ?? (typeof error?.retryAfter === "number" ? error.retryAfter : null);
  const flagged = b ? (b.warming === true || !!b.node_warming || !!b.meta?.node_warming || (b.node && b.node.warming === true) || /^(loading_ledger|warming)$/i.test(String(b.phase ?? ""))) : false;
  const status = error?.status ?? null;
  const warming = !!(flagged || status === 503 || (retry != null && status != null && status >= 500));
  return { warming, retryAfterSeconds: retry ?? null };
}

/** 0.6.9 (W14): sign calls took up to 99 s (aa17a7a4, 07:20:26 to 07:22:05 PT Dec 4). The default per-request timeout for receipt reads is 120 s
 * (was 60 s in 0.6.8). On a timeout the SDK does one idempotent re-read of public swap-intents; it never resends a sign. */
export const RECEIPT_READ_TIMEOUT_MS = 120000;
/** 0.6.9 (W14): recommended client timeout for a maker sign / check-in the caller sends itself (at least 90 s; 120 s preferred). The SDK never sends it. */
export const SIGN_CALL_TIMEOUT_MS = 120000;
export const SIGN_CALL_MIN_TIMEOUT_MS = 90000;

const fromIntents = (ir, ref, extra = {}) => {
  const it = ir.read ? ir.intents.find((x) => x.ref === ref) || null : null;
  return { read: !!ir.read && !!it, source: "swap_intents", warming: !!ir.warming, retryAfterSeconds: ir.retryAfterSeconds ?? null,
    receiptReady: it ? it.receiptReady === true : null, broadcast: it ? it.broadcast === true : null, intent: it ? { ref: it.ref, taker: it.taker, created: it.created } : null,
    reason: !ir.read ? (ir.warming ? "swap-intents is warming; retry later" : "could not read swap-intents") : !it ? "swap-intents lists no intent with this ref" : null, ...extra };
};

/**
 * Read the receipt state of one intent. Default: the scoped GET /api/hosted/swap-receipt?offer&ref (a read; a re-call reads the same state; never signs).
 * 0.6.8 (round 2 a): warming only on an explicit warming body, a 503, or a retry_after on a 5xx.
 * 0.6.9 (W21): swap-receipt is taker-only and answers 403 "not your intent" to the maker. With role: "maker" the read goes straight to public
 * minepoa GET /api/swap-intents/<offer> (receipt_ready / broadcast of the ref); a 403 from swap-receipt also falls back to that read.
 * 0.6.9 (W14): default timeout 120 s. When swap-receipt times out, one idempotent re-read of swap-intents is done (reread); nothing is resent.
 * Options: timeoutMs, role ("maker" | "taker"), signal, rereadOnTimeout (default true).
 */
export async function readReceiptState(minepoa, offer, ref, signal, opts = {}) {
  if (signal && typeof signal === "object" && !("aborted" in signal)) { opts = signal; signal = opts.signal; }
  const timeoutMs = Number.isFinite(Number(opts.timeoutMs)) && Number(opts.timeoutMs) > 0 ? Number(opts.timeoutMs) : RECEIPT_READ_TIMEOUT_MS;
  const role = typeof opts.role === "string" ? opts.role.toLowerCase() : null;
  const makerRead = { method: "GET", path: `/api/swap-intents/${offer}`, note: "maker-side read: public, no bearer; swap-receipt is taker-only (403 for makers, W21)" };
  // WS32: the pure pay gate reads the swap-receipt body for do_not_pay and (when expiresTs is supplied) the v1 900 s cutoff. The
  // swap-intents fallback (maker role, 403 or timeout) carries no do_not_pay, so doNotPay is null there and the gate uses the cutoff only.
  const gateOpts = { expiresTs: Number.isInteger(opts.expiresTs) ? opts.expiresTs : undefined, nowTs: Number.isInteger(opts.nowTs) ? opts.nowTs : undefined, offerVersion: opts.offerVersion };
  const gateOf = (body) => receiptPayGate(body && typeof body === "object" ? body : {}, gateOpts);
  if (role === "maker") {
    const ir = await readOfferIntents(minepoa, offer, signal);
    return { ...fromIntents(ir, ref), status: null, timedOut: false, role: "maker", makerRead, swapReceipt: "skipped: swap-receipt is taker-only (403 for makers)", doNotPay: null, doNotPayReason: null, payGate: gateOf({}) };
  }
  try {
    const r = await minepoa.read(`/api/hosted/swap-receipt?${new URLSearchParams({ offer, ref }).toString()}`, { signal, timeoutMs, maxRetries: 0, failover: false });
    const w = explicitWarming(r, null);
    const dnp = !!(r && typeof r === "object" && r.do_not_pay === true);
    const gate = gateOf(r);
    if (w.warming) return { read: false, status: 200, source: "swap_receipt", warming: true, retryAfterSeconds: w.retryAfterSeconds, receiptReady: null, broadcast: null, state: r && typeof r === "object" ? r : null, reason: "swap-receipt answered with a warming body; retry later", doNotPay: dnp, doNotPayReason: dnp ? gate.reason : null, payGate: gate };
    return { read: true, status: 200, source: "swap_receipt", warming: false, retryAfterSeconds: null, receiptReady: receiptSignedOf(r) === true, broadcast: broadcastOf(r), state: r && typeof r === "object" ? r : null, doNotPay: dnp, doNotPayReason: dnp ? gate.reason : null, payGate: gate };
  } catch (e) {
    const w = explicitWarming(e?.body, e);
    const status = e?.status ?? null;
    const timedOut = status == null && /timeout|timed out|aborted/i.test(String(e?.name || "") + " " + String(e?.message || ""));
    const forbidden = status === 403;
    const base = { read: false, status, source: "swap_receipt", warming: w.warming, retryAfterSeconds: w.retryAfterSeconds, timedOut, receiptReady: null,
      reason: w.warming ? "swap-receipt is warming; retry later" : forbidden ? "swap-receipt is taker-only (403, not your intent): makers read receipt state from swap-intents" : status === 401 ? "swap-receipt needs your hosted bearer (401): the route answered, not warming" : timedOut ? `swap-receipt did not answer within ${Math.round(timeoutMs / 1000)} s (client timeout, not warming)` : cleanText(String(e?.message || e)) };
    if (forbidden || (timedOut && opts.rereadOnTimeout !== false)) {
      const ir = await readOfferIntents(minepoa, offer, signal);
      const fb = fromIntents(ir, ref);
      return { ...base, ...fb, status, swapReceiptStatus: status, timedOut, reread: timedOut ? "idempotent re-read of swap-intents after the swap-receipt timeout; nothing resent" : null,
        makerRead: forbidden ? makerRead : null, resend: false, doNotPay: null, doNotPayReason: null, payGate: gateOf({}),
        reason: fb.read ? (forbidden ? base.reason : `${base.reason}; read from swap-intents instead`) : `${base.reason}; swap-intents: ${fb.reason}` };
    }
    return { ...base, doNotPay: null, doNotPayReason: null, payGate: gateOf(e?.body) };
  }
}

async function paymentRefOf(swap, minepoa, offerId, signal) {
  try { const v = paymentRefFrom(await swap.statusByOfferId(offerId, { signal })); if (v) return v; } catch {}
  try {
    const row = await minepoa.read(`/api/swap-intents/${offerId}`, { signal });
    const v = paymentRefFrom(listOf(row?.intents ? row.intents : row)[0]);
    if (v) return v;
  } catch {}
  return null;
}

async function firstTakeIntent(minepoa, offerId, signal) {
  try {
    const row = await minepoa.read(`/api/swap-intents/${offerId}`, { signal });
    return listOf(row?.intents ? row.intents : row)[0] ?? null;
  } catch { return null; }
}

/**
 * 0.6.8: orphan-payment detection. orphanPayment({ offer | offerId, paymentRef | ref | intentId, taker, record, broadcast, minepoa, scan }).
 * orphan true when your payment was broadcast but the offer's fill cites another intent's ref. Read only; the refund path is a request to the maker or operator.
 */
export async function orphanPayment(swap, opts = {}) {
  return orphanPaymentImpl(swap, opts);
}

// ---------- the resumable take flow ----------
/** The stages a take flow saves, in order. */
export const FLOW_STAGES = Object.freeze(["new", "preflighted", "intent", "approved", "taking", "taken", "payment_held_awaiting_receipt", "receipt_ready", "awaiting_taker_broadcast", "completing", "fill_pending", "filled", "settled", "ended"]);
const fi = (s) => FLOW_STAGES.indexOf(s);
const TAKEN_STAGES = new Set(["taken", "payment_held_awaiting_receipt", "payment_held", "pending_receipt", "receipt_ready", "fill_pending", "filled", "attesting", "settled"]);

// S11.4(b): the reasonCode takeFlow returns when it refuses a hosted take of a swap v2 (attested release) offer because its v1
// /api/swap-intents receipt poll does not apply to v2 (a v2 take goes through the intent path: buildV2IntentReserve /
// buildHostedV2IntentReserve). Not a server flag: an SDK-only, read-only, fail-safe refusal.
export const HOSTED_V2_POLL_UNAVAILABLE = "hosted_v2_poll_unavailable";

/**
 * The hands-off buy: window, preflight, intent (pinned and rechecked), approve, signer, take, wait for the receipt, complete, wait for the fill (and settlement when until is "settled").
 * READ minepoa's docs (go.md, skill.md) before relying on this. The SDK never signs and never holds a key: signer({ kind: "take" | "complete" | "job-poll", request, intent }) gets the
 * unsigned request and returns { headers } with your credential (or pass send to transport it yourself). approve(intent) must return true: put your mandate checks (caps, pairs,
 * price bounds, expiry) there. The Idempotency-Key and the stage are saved to store BEFORE each send, so a crash resumes with the same key and never takes twice: a take is sent at
 * most twice, always with the same key, and never once the offer shows a take. Run it again with the same store to resume.
 * dryRun never writes to the store. A resume re-runs the window check, preflight, the fair-price check and approve before every write, unless a take or payment already went out for that key (then follow that one, never re-send).
 * Wake path: pass alerts { id, token } and every wait is alert driven (take, held, receipt, filled, settled) with polling only as the fallback.
 * notify({ kind: "filled" | "settled" | "exception" | "stuck", line }) gives two notifications per trade, one for each exception, and a stuck warning if a take stays in fill_pending (or broadcast) longer than stuckAfterMs (default 20 min). The warning never retries a write.
 * After a take, paymentRef is saved from the take reply. broadcast:false before the maker receipt is the designed hosted hold: stage payment_held_awaiting_receipt, not an error.
 * 0.6.7: if broadcast stays false after the receipt is signed, the status is awaiting_taker_broadcast, or awaiting_taker_broadcast_timeout past the watchdog (stuckAfterMs, default 20 min). Never re-sign or create a new payment; re-broadcast the same signed tx.
 * A store whose last take ended in take_conflict is terminal: dryRun and resume do not report would: take. Pass resetConflict (or reset_conflict) to clear it and try again (prefer a fresh key).
 * A <=0.6.3 store at stage taking with takeAttempts >= 1 and no takeConflict or lastTakeError is not auto-resumed: takeFlow first checks minepoa for an intent or fill by this taker, adopts one if found, and otherwise returns terminal unresolved_take (would: null) unless resetConflict is passed. migrateTakeStore(record) or migrateTakeStore(store, offerId) marks that store. A taking resume (dry or live) applies the same book_unconfirmed gate as a fresh take. mark_filled is returned only with minepoa fill evidence; if /api/swaps/<id> and the list are both warming, would is wait_fill_evidence. A POASwap /status txid is fillTxidHint (source poaswap_status), never fillTxid.
 * Returns { status: "settled" | "filled" | "declined" | "blocked" | "deferred" | "not_accepted" | "waiting" | "unknown" | "ended" | "dry_run" | "payment_not_broadcast" | "take_conflict" | "failed" | "unresolved_take", stage, offer, key, intent, settlement, record, reasons, paymentRef, broadcast }.
 */
export async function takeFlow(swap, opts = {}) {
  const { offerId, signer, approve, store = memoryStateStore(), minepoa = swap.minepoa, send, signal, alerts, until = "filled", notify, onStage, recheck = true, waitReady = true,
    readyTimeoutMs = 45 * 60000, receiptTimeoutMs = 24 * 3600000, fillTimeoutMs = 3600000, settleTimeoutMs = 3600000, pollS = 30, now = Date.now,
    stuckAfterMs = 20 * 60 * 1000, onStuck, key, dryRun = false, allowOffMarket = false, resetConflict = false, autoComplete = false, takeTimeoutMs = TAKE_TIMEOUT_MS,
    intentSettleMs = INTENT_SETTLE_MS, intentSettlePollMs = INTENT_SETTLE_POLL_MS, settleSleep: settleSleepOpt = null } = opts;
  const resetTakeConflict = resetConflict === true || opts.reset_conflict === true;
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  // 0.6.9 (W23): no take path for a self-custody wallet. Typed unsupported, before any read or write.
  const tp = takePath({ custody: opts.custody ?? null, hostedBearer: opts.hostedBearer ?? null, offer: offerId });
  if (tp.status === "unsupported") return { status: "unsupported", stage: "new", offer: offerId, key: null, intent: null, settlement: null, record: null, reasons: [tp.reason], paymentRef: null, broadcast: null, would: null, takePath: tp, reasonCode: tp.reasonCode };
  if (typeof signer !== "function") throw new TypeError("signer is required: a function that returns { headers } with your credential");
  needApprove(approve);
  warnIfMemoryStore("takeFlow", store);
  if (key != null && !isIdempotencyKey(key)) throw new TypeError("key must be a valid Idempotency-Key (1 to 128 of letters, digits, . _ : -)");
  const rkey = `take:${offerId}`;
  let raw = await store.get(rkey); if (typeof raw === "string") { try { raw = JSON.parse(raw); } catch { raw = null; } }
  let rec = raw && raw.v === 1 ? raw : { v: 1, offer: offerId, key: key || newIdempotencyKey(`take-${offerId.slice(0, 8)}`), stage: "new", takeAttempts: 0, completeAttempts: 0, history: [], paymentRef: null };
  const save = async (patch) => {
    rec = { ...rec, ...patch, updated: iso(now()) };
    if (patch.stage) rec.history = [...rec.history, { stage: patch.stage, at: rec.updated }].slice(-40);
    if (!dryRun) await store.set(rkey, rec);
    if (patch.stage) { try { onStage?.({ stage: patch.stage, offer: offerId, at: rec.updated }); } catch {} }
  };
  const takeSent = () => (Number(rec.takeAttempts) > 0) || !!(rec.paymentRef) || fi(rec.stage) >= fi("taking");
  const say = (kind, line) => { try { notify?.({ kind, line, offer: offerId }); } catch {} };
  const fillCache = opts.cache || {};
  let takeRefNote = null;   // W25
  const out = async (status, extra = {}) => {
    let settle = null;
    if (["filled", "settled"].includes(status) || extra.withSettlement) settle = await settlement(swap, offerId, { signal, store, cache: fillCache }).catch(() => null);
    return { status, stage: rec.stage, offer: offerId, key: rec.key, intent: rec.intent ?? null, settlement: settle, record: rec, reasons: [], paymentRef: rec.paymentRef ?? null, broadcast: rec.broadcast ?? null, ...extra,
      duplicateRef: takeRefNote ? takeRefNote.duplicateRef : false, oneTakeCount: takeRefNote ? takeRefNote.oneTakeCount : null,
      ...(takeRefNote?.duplicateRef ? { reasonCode: DUPLICATE_REF } : {}) }
  };
  const takeConflicted = () => {
    if (rec.takeConflict === true || rec.take_conflict === true) return true;
    const err = rec.lastTakeError || rec.last_take_error;
    return !!(err && typeof err === "object" && (err.httpStatus === 409 || err.http_status === 409));
  };
  // S11.4(b): the hosted take (POST /api/hosted/swap-take, then the v1 /api/swap-intents receipt poll) does not apply to a swap v2
  // (attested release) offer. takeFlow does not drive a v2 hosted take (that goes through the intent path: buildV2IntentReserve /
  // buildHostedV2IntentReserve), so a FRESH hosted take on a positively detected v2 offer is refused here, read-only, with nothing
  // written and nothing sent, so the SDK never runs the v1 receipt flow against a v2 offer. The /api/swaps row carries no v/release,
  // so the version is read from /api/explorer/tx (cached, one read per offer, shared with the self-custody guard). poascan #323 item 2:
  // an unreadable version now fails closed with swap_v2_unverified (matching the self-custody builder) rather than proceeding as v1,
  // so the SDK never runs the v1 receipt flow against an offer whose version it could not confirm. A take already out is never blocked on resume.
  if (!takeSent()) {
    const ver = await resolveOfferVersion(minepoa, offerId, opts.offerVersionCache);
    if (!ver.read) return out("unsupported", { would: null, reasonCode: SWAP_V2_UNVERIFIED, swapV2: null,
      reasons: ["could not read the offer version at /api/explorer/tx to confirm swap v1: refusing a hosted take that could run the v1 receipt flow against a v2 (attested release) offer. Retry when minepoa is reachable, or take it through the v2 intent path (buildHostedV2IntentReserve for hosted bring-your-own-bytes, or buildV2IntentReserve around a swap-fill you signed)."] });
    if (ver.isV2) return out("unsupported", { would: null, reasonCode: HOSTED_V2_POLL_UNAVAILABLE, swapV2: true,
      reasons: ["hosted take of a swap v2 (attested release) offer does not run through takeFlow: the SDK would poll the v1 receipt flow, which does not apply to v2. Take it through the v2 intent path (buildHostedV2IntentReserve for hosted bring-your-own-bytes, or buildV2IntentReserve around a swap-fill you signed)."] });
  }
  if (!raw) await save({});
  if (takeConflicted()) {
    if (resetTakeConflict) {
      await save({ takeConflict: false, take_conflict: false, conflict: null, lastTakeError: null, last_take_error: null, unresolvedTake: false, unresolved_take: false });
    } else {
      return out("take_conflict", { would: null, needsReset: true, conflict: rec.conflict ?? null, lastTakeError: rec.lastTakeError || rec.last_take_error || null, reasons: ["last take ended in take_conflict; pass resetConflict to clear and try again (prefer a fresh key)"] });
    }
  }
  if (rec.stage === "settled" || (rec.stage === "filled" && until !== "settled") || rec.stage === "ended") {
    if (rec.stage === "ended") return out("ended");
    // 0.6.7 (B): a store already at filled still reports its fill: from the store, else confirmed from minepoa.
    let fill = rec.fillTxid || rec.fill_txid || null, fillSource = fill ? "store" : null;
    if (!fill) {
      const got = await readMinepoaFill(minepoa, offerId, { signal, cache: opts.cache || {}, timeoutMs: MINEPOA_READ_TIMEOUT_MS });
      if (got.fillTxid) { fill = got.fillTxid; fillSource = "minepoa"; if (!dryRun) await save({ fillTxid: fill }); }
    }
    return out(rec.stage, { fillTxid: fill, fillTxidSource: fillSource, ...(dryRun ? { would: null } : {}) });
  }
  const waitOpts = { alerts, pollS, signal, now };
  const request = (kind) => ({ method: "POST", path: "/api/hosted/swap-take", body: { offer: offerId }, headers: { "Idempotency-Key": rec.key } });

  // 0.7.0 (W8): a take that gets HTTP 503 origin_timeout has an unknown outcome. Read minepoa swap-intents: if this taker has no intent on the
  // offer and the read succeeded, retry ONCE with the SAME Idempotency-Key (never a new key). If an intent exists, adopt it (no resend).
  const isOriginTimeout = (r) => {
    const st = r?.error?.status ?? null;
    const txt = (() => { try { return JSON.stringify(r?.error?.body ?? r?.data ?? "") + " " + String(r?.error?.message || ""); } catch { return ""; } })();
    return st === 503 && /origin_timeout/i.test(txt);
  };
  const settleSleep = settleSleepOpt || ((ms) => nap(minepoa && typeof minepoa._sleep === "function" ? minepoa : swap, ms / 1000, signal));
  const settleIntentAfter503 = async () => {
    const windowMs = Math.max(0, Number(intentSettleMs) || 0);
    const pollMs = Math.max(1000, Number(intentSettlePollMs) || INTENT_SETTLE_POLL_MS);
    const t0 = now();
    let reads = 0, goodRead = false;
    const maxReads = Math.ceil(windowMs / pollMs) + 1;
    while (reads < maxReads) {
      reads += 1;
      const ir = await readOfferIntents(minepoa, offerId, signal);
      if (ir.read && !ir.warming) {
        goodRead = true;
        const found = intentByTaker({ intents: ir.intents }, rec, opts);
        if (found.intent) return { found, reads, goodRead };
      }
      const elapsed = now() - t0;
      if (elapsed >= windowMs) break;
      await settleSleep(Math.min(pollMs, windowMs - elapsed));
    }
    return { found: null, reads, goodRead };
  };
  const sendTakeWithOriginTimeoutRetry = async () => {
    const r = await send1("take", "takeAttempts");
    if (!isOriginTimeout(r)) return r;   // a plain 503 (loading_ledger, warming) is not accepted: no settle, no adopt
    // 0.7.4 (POASwap W9, 73b388ad): the intent can be created at the 503 time yet swap-intents reads empty for a while (created 1:02:18 PM PT,
    // empty at 1:02:34). Poll swap-intents for intentSettleMs (default 30 s, every intentSettlePollMs 5 s) with the SAME Idempotency-Key
    // before the one same-key retry. Found: adopt it, no resend.
    const settle = await settleIntentAfter503();
    if (settle.found) {
      await save({ stage: "taken", paymentRef: rec.paymentRef || paymentRefFrom(settle.found.intent) || null });
      return { status: "sent", data: { intent: settle.found.intent }, error: null, originTimeout: true, adopted: true, settleReads: settle.reads };
    }
    if (!settle.goodRead) return r;   // cannot tell applied from not applied: no retry
    if (rec.takeAttempts >= 2) return r;
    say("exception", "take got 503 origin_timeout and no intent is visible: one retry with the same Idempotency-Key");
    return send1("take", "takeAttempts");
  };
  const send1 = async (kind, attemptsField) => {
    if (dryRun) return { status: "dry_run", data: null, would: kind, error: null };
    await save({ stage: kind === "take" ? "taking" : "completing", [attemptsField]: rec[attemptsField] + 1 });
    try {
      const r = await sendWrite(minepoa, request(kind), { signer, kind, context: { offer: offerId, intent: rec.intent }, send, signal, timeoutMs: takeTimeoutMs });
      if (r.status === "pending" && r.job) {
        await save({ jobId: r.job.jobId ?? null });
        const j = await pollJob(minepoa, { jobId: r.job.jobId, pollUrl: r.job.pollUrl, signer, store, name: rec.key, now, signal });
        return { ...r, status: j.status === "done" ? "sent" : j.status === "read_state" ? "unknown" : "unknown", data: j.data };
      }
      return r;
    } catch (e) {
      const k = classifyError(e, { write: true });
      if (kind === "take" && k.kind !== "reauth" && k.kind !== "latched") {
        return { status: "failed", data: null, error: e, kind: k.kind, retryAfterS: k.retryAfterS ?? null, job: null };
      }
      if (kind === "take") await rememberTakeError({ error: e, data: null });
      throw e;
    }
  };
  const rememberTakeError = async (r) => {
    const snap = takeErrorOf(r.error, { body: r.error?.body ?? r.data, httpStatus: r.error?.status });
    await save({ lastTakeError: snap });
    return snap;
  };
  const stuck = async (r, kind) => {
    const snap = kind === "take" ? await rememberTakeError(r) : null;
    const errExtra = snap ? { error: snap, lastTakeError: snap, httpStatus: snap.httpStatus } : {};
    if (r.status === "not_accepted") {
      const back = kind === "take" ? "approved" : "receipt_ready";
      await save({ stage: back, [kind === "take" ? "takeAttempts" : "completeAttempts"]: rec[kind === "take" ? "takeAttempts" : "completeAttempts"] - 1 });
      return out("not_accepted", { retryAfterS: r.retryAfterS, reasons: ["not accepted: wait, then run again with the same store"], ...errExtra });
    }
    if (r.status === "conflict" && kind === "take") {
      const info = takeConflictOf(r.error?.body ?? r.data ?? r.error, r.error);
      await save({ stage: "approved", takeAttempts: Math.max(0, rec.takeAttempts - 1), lastTakeError: snap, takeConflict: true, conflict: info });
      return out("take_conflict", { conflict: info, needsReset: true, reasons: [`take conflict (409): ${info.hint}: ${info.message}`], paymentRef: rec.paymentRef, ...errExtra });
    }
    if (r.status === "failed" && kind === "take") {
      await save({ stage: "approved", takeAttempts: Math.max(0, rec.takeAttempts - 1) });
      return out("failed", { reasons: ["the take was refused; the raw status and body are saved"], ...errExtra });
    }
    say("exception", `${kind} outcome ${r.status}: read the offer, do not resend`);
    return out("unknown", { reasons: [`the ${kind} outcome is ${r.status}: run again with the same store to read state and resume; the key is saved`], ...errExtra });
  };
  // 0.6.7: watchdog clock for awaiting_taker_broadcast. Saves receiptReadyAtMs the first time the signed receipt is seen.
  const takerWatch = async (intent, st) => {
    let t0 = rec.receiptReadyAtMs ?? null;
    if (t0 == null) { t0 = now(); if (!dryRun) await save({ receiptReadyAtMs: t0, receiptReadyAt: iso(t0) }); }
    const waitedMs = Math.max(0, now() - t0);
    const timedOut = waitedMs >= stuckAfterMs;
    if (timedOut) { const msg = "awaiting_taker_broadcast past the watchdog: the maker receipt is signed but the taker's held payment is not broadcast"; say("stuck", msg); try { onStuck?.({ kind: "awaiting_taker_broadcast", offer: offerId, waitedMs, message: msg }); } catch {} }
    return { receiptReady: true, broadcast: false, waitedMs, timedOut, paymentRef: rec.paymentRef || paymentRefFrom(intent) || paymentRefFrom(st) || null, completeCall: completeCall(minepoa, offerId, rec.key) };
  };
  const alreadyFilled = async () => {
    const got = await readMinepoaFill(minepoa, offerId, { signal, cache: fillCache, timeoutMs: MINEPOA_READ_TIMEOUT_MS });
    const pref = rec.paymentRef || paymentRefFrom(got.intent);
    // Plus1 finding (b85acc2c): a fill that went to another taker's broadcast intent is not this taker's fill; never save it as filled.
    if (got.fillTxid && fillOwnerOf(got.intents, { ref: pref, taker: opts.taker || rec.taker || null }) === "other") return { ...got, fillTxid: null, otherTakerFill: got.fillTxid };
    if (got.fillTxid) {
      if (!dryRun) await save({ stage: "filled", fillTxid: got.fillTxid, paymentRef: pref || rec.paymentRef });
      return got;
    }
    return got;
  };
  const markTaken = async (r) => {
    const fromReply = paymentRefFrom(r?.data) || paymentRefFrom(r?.data?.take) || paymentRefFrom(r);
    takeRefNote = noteTakeRef(offerId, fromReply);   // W25
    const pref = rec.paymentRef || fromReply || await paymentRefOf(swap, minepoa, offerId, signal);
    const it = await firstTakeIntent(minepoa, offerId, signal);
    const bc = broadcastOf(it, null);
    await save({ stage: "taken", paymentRef: pref, broadcast: bc });
    // Hosted hold: payment signed and held, waiting on the maker receipt. Not an error.
    if (!receiptSignedOf(null, it) && bc !== true) await save({ stage: "payment_held_awaiting_receipt", paymentRef: pref, broadcast: bc });
  };
  const checkBroadcastAfterReceipt = async () => {
    const t0 = rec.receiptReadyAtMs ?? now();
    if (rec.receiptReadyAtMs == null) await save({ receiptReadyAtMs: t0, receiptReadyAt: rec.receiptReadyAt || iso(t0) });
    const it = await firstTakeIntent(minepoa, offerId, signal);
    let st = null;
    try { st = await swap.statusByOfferId(offerId, { signal }); } catch {}
    const bc = broadcastOf(it, st);
    const pref = rec.paymentRef || paymentRefFrom(it) || paymentRefFrom(st);
    await save({ paymentRef: pref || rec.paymentRef, broadcast: bc });
    if (bc !== false) return null; // true or unknown: proceed (do not treat a missing flag as an error)
    if (now() - (rec.receiptReadyAtMs ?? t0) < stuckAfterMs) {
      return out("waiting", { reasons: ["the maker's receipt is signed; the payment is still held on minepoa (broadcast:false). This is the designed hosted hold until it broadcasts. Run again to keep watching; payment_not_broadcast is only flagged after the watchdog."], paymentRef: rec.paymentRef, broadcast: false });
    }
    const msg = "the maker's receipt is signed but the payment tx is still not broadcast, past the watchdog. Re-broadcast the same signed tx; never re-sign or create a new payment.";
    say("stuck", msg);
    try { onStuck?.({ kind: "payment_not_broadcast", offer: offerId, paymentRef: rec.paymentRef, message: msg }); } catch {}
    return out("payment_not_broadcast", { reasons: [msg], paymentRef: rec.paymentRef, broadcast: false });
  };

  const fillTxidFromComplete = (data) => {
    if (!data || typeof data !== "object") return null;
    for (const k of ["fill_txid", "fillTxid", "fill_id", "fillId"]) if (typeof data[k] === "string" && data[k]) return data[k];
    const fill = data.fill;
    if (fill && typeof fill === "object") {
      for (const k of ["fill_txid", "fillTxid", "txid", "id"]) if (typeof fill[k] === "string" && fill[k]) return fill[k];
    }
    return null; // never treat broadcast_sig as a fill id
  };
  const applyCompleteReply = async (r) => {
    const data = r?.data && typeof r.data === "object" ? r.data : {};
    const fill = fillTxidFromComplete(data);
    const pref = rec.paymentRef || paymentRefFrom(data) || paymentRefFrom(data.payment) || paymentRefFrom(data.take) || null;
    const bc = broadcastOf(data, null);
    const patch = {};
    if (pref) patch.paymentRef = pref;
    if (fill) patch.fillTxid = fill;
    if (bc != null) patch.broadcast = bc;
    if (fill) { await save({ ...patch, stage: "filled" }); return true; }
    if (Object.keys(patch).length) await save(patch);
    return false;
  };

  // A. before any write: re-run window, preflight, fair-price and approve unless a take or payment already went out for this key.
  if (!takeSent()) {
    let w = await window(swap, { signal });
    if (!w.ready) {
      if (!waitReady) return out("deferred", { window: w, reasons: [w.message || `window is ${w.state}`] });
      say("exception", `window is ${w.state}: waiting`);
      try { w = await waitUntilReady(swap, { timeoutMs: readyTimeoutMs, signal, now }); } catch (e) { if (e instanceof WaitTimeout) return out("deferred", { window: e.body, reasons: ["the window was not ready in time"] }); throw e; }
    }
    const pf = await preflight(swap, { offerId, signal, allowOffMarket });
    if (!pf.ok) return out("blocked", { reasons: pf.blockers, preflight: pf });
    await save({ stage: "preflighted" });
    const q = await quoteToTake(swap, offerId, { signal, allowOffMarket });
    if (!q.ok) return out("blocked", { reasons: q.reasons.map((r) => r.msg) });
    const a = q.offer, fee = normalizeFee(q.quote?.summary ?? q.quote ?? {});
    const payTo = a.payTo ?? a.pay_to ?? null;
    const expiresTs = a.expiresTs ?? a.expires_ts ?? q.quote?.summary?.deadline_ts ?? null;
    const amount = a.amount ?? a.want;
    if (payTo == null || payTo === "" || amount == null || expiresTs == null) {
      return out("blocked", { reasons: ["refuse to pay: the intent must pin payTo, amount and expiresTs (one or more is missing)"] });
    }
    const offMarketWarning = (q.warnings || []).find((x) => x.code === "off_market")?.msg ?? null;
    const intent = { offer: offerId, pair: a.pair, poa: a.poa, want: a.want, amount, payTo, pay_to: payTo, payoutState: a.payoutState, expiresTs, quoteId: q.quote?.quote_id ?? null, fee, idempotencyKey: rec.key,
      maker: a.maker ?? makerAddr(a), warnings: q.warnings || [], offMarketWarning, off_market_warning: offMarketWarning };
    if (recheck) {
      const bad = await recheckOnMinepoa(minepoa, offerId, { ...a, payTo, want: amount, expiresTs }, signal, fillCache);
      if (bad) return out("blocked", { reasons: [bad] });
    }
    await save({ stage: "intent", intent });
    const ap = await approved(approve, { kind: "take", ...intent });
    if (!ap.ok) return out("declined", { reasons: [ap.reason] });
    await save({ stage: "approved" });
    if (dryRun) return out("dry_run", { would: "take", reasons: ["dryRun: nothing was sent"] });
    const r = await withOfferTakeLock(offerId, () => sendTakeWithOriginTimeoutRetry());
    if (r.status !== "sent") return stuck(r, "take");
    await markTaken(r);
  }
  // B. a take was sent but its outcome was never confirmed: read state before anything else.
  // dryRun walks this path read-only (send1 will not send).
  if (rec.stage === "taking") {
    const got = await alreadyFilled();
    const st = await swap.statusByOfferId(offerId, { signal }).catch(() => null);
    const hint = statusFillHint(st);
    const found = intentByTaker(got, rec, opts);
    const ours = found.intent;
    const takenVisible = TAKEN_STAGES.has(offerStageOf(st, { fill_txid: got.fillTxid, fills: got.row?.fills }));
    const adopt = !!(ours && (found.how === "taker" || found.how === "ref" || takenVisible || isLegacyTakingStore(rec) || rec.unresolvedTake === true || rec.unresolved_take === true));
    if (got.fillTxid) {
      if (dryRun) return out("dry_run", { would: "mark_filled", fillTxid: got.fillTxid, reasons: ["dryRun: minepoa already has a fill; would not re-take or re-complete"] });
    } else if (adopt && (dryRun || autoComplete !== true) && receiptSignedOf(st, ours) && broadcastOf(ours, st) === false && !got.warming) {
      // 0.6.7 (D): paused 'taking' store, minepoa intent receipt_ready true and broadcast false (a780f044): awaiting_taker_broadcast.
      const wd = await takerWatch(ours, st);
      if (dryRun) return out("dry_run", { would: "complete", stage: "awaiting_taker_broadcast", fillTxid: null, ...wd, reasons: ["dryRun: the take is on minepoa, the maker receipt is signed and the held payment is not broadcast; would complete (same key); nothing was sent"] });
      return out(wd.timedOut ? "awaiting_taker_broadcast_timeout" : "awaiting_taker_broadcast", { would: "complete", stage: "awaiting_taker_broadcast", fillTxid: null, ...wd,
        reasons: ["the take is on minepoa, the maker receipt is signed and the held payment is not broadcast; would complete (same key). Pass autoComplete: true to send it"] });
    } else if (adopt && autoComplete === true && receiptSignedOf(st, ours) && broadcastOf(ours, st) === false) {
      await save({ stage: "receipt_ready", paymentRef: rec.paymentRef || paymentRefFrom(ours) || null, broadcast: false });
    } else if (adopt) {
      if (dryRun) return out("dry_run", { would: "mark_taken", fillTxid: null, ...hint, reasons: ["dryRun: a minepoa intent for this taker is already visible; would mark taken and walk receipt/complete"] });
      await markTaken({ data: st });
    } else if ((isLegacyTakingStore(rec) || rec.unresolvedTake === true || rec.unresolved_take === true) && !resetTakeConflict) {
      if (got.warming) {
        if (dryRun) return out("dry_run", { would: "wait_fill_evidence", fillTxid: null, ...hint, warming: true, retryAfterSeconds: got.retryAfterSeconds ?? null, reasons: ["dryRun: minepoa intent/fill reads are warming; would not resume a take or mark filled from POASwap /status"] });
        return out("waiting", { fillTxid: null, ...hint, warming: true, retryAfterSeconds: got.retryAfterSeconds ?? null, reasons: ["minepoa intent/fill reads are warming; retry later, do not resend the take"] });
      }
      if (!dryRun) await save({ unresolvedTake: true, unresolved_take: true });
      return out("unresolved_take", { would: null, needsReset: true, fillTxid: null, ...hint, reasons: ["a take was sent (legacy store has no takeConflict or lastTakeError) but minepoa has no intent or fill for this taker on this offer; pass resetConflict to try again (prefer a fresh key)"] });
    } else {
      const gated = await takeBookGate(swap, minepoa, offerId, signal, fillCache);
      if (gated) return out("blocked", { would: null, reasons: [gated] });
      if (dryRun) return out("dry_run", { would: "take", reasons: ["dryRun: would resume the take (same key); nothing was sent"] });
      if (rec.takeAttempts >= 2) return out("unknown", { reasons: ["two takes were sent with the same key and no take is visible: stop and tell the human"] });
      const w = await window(swap, { signal });
      if (!w.ready) return out("deferred", { window: w, reasons: ["a take is in doubt and the window is not ready: wait, then run again"] });
      const r = await withOfferTakeLock(offerId, () => sendTakeWithOriginTimeoutRetry());   // same key: a replay returns the original result, never a second take
      if (r.status !== "sent") return stuck(r, "take");
      await markTaken(r);
    }
  }
  // C. wait for the maker's receipt
  if (rec.stage === "taken" || rec.stage === "payment_held_awaiting_receipt") {
    if (dryRun) {
      const got = await alreadyFilled();
      const ready = !!got.fillTxid || receiptSignedOf(null, got.intent) || got.intent?.receipt_ready === true;
      if (!got.fillTxid && got.warming) {
        const stHeld = await swap.statusByOfferId(offerId, { signal }).catch(() => null);
        return out("dry_run", { would: "wait_fill_evidence", fillTxid: null, ...statusFillHint(stHeld), warming: true, retryAfterSeconds: got.retryAfterSeconds ?? null, reasons: ["dryRun: minepoa fill evidence is warming; would not mark filled from POASwap /status"] });
      }
      return out("dry_run", { would: got.fillTxid ? "mark_filled" : (ready ? "complete" : "wait_receipt"), fillTxid: got.fillTxid || null, reasons: [got.fillTxid ? "dryRun: minepoa already has a fill; would not re-complete" : (ready ? "dryRun: would send complete; nothing was sent" : "dryRun: would wait for the maker receipt; nothing was sent")] });
    }
    const early = await alreadyFilled();
    if (early.fillTxid) { /* skip receipt wait; already filled */ }
    else {
      const w = await waitFor(swap, offerId, "receipt_ready", { ...waitOpts, timeoutMs: receiptTimeoutMs, also: async () => (await receiptReady(minepoa, offerId, signal)) });
      if (w.ended) { await save({ stage: "ended", endedAs: w.ended }); say("exception", `offer ended as ${w.ended} before the receipt`); return out("ended", { reasons: [`the offer ended as ${w.ended}`], withSettlement: true }); }
      if (!w.reached) return out("waiting", { reasons: ["the maker's receipt is not ready yet: run again to keep waiting"] });
      await save({ stage: "receipt_ready" });
    }
  }
  // D. complete once; never re-complete a trade that already has a minepoa fill
  if (rec.stage === "completing" || rec.stage === "receipt_ready" || rec.stage === "filled") {
    const got = rec.stage === "filled" ? { fillTxid: rec.fillTxid } : await alreadyFilled();
    if (got.fillTxid) {
      if (dryRun) return out("dry_run", { would: "mark_filled", fillTxid: got.fillTxid, reasons: ["dryRun: minepoa already has a fill; would not re-complete"] });
    } else if (rec.stage === "completing" || rec.stage === "receipt_ready") {
      const st = await swap.statusByOfferId(offerId, { signal }).catch(() => null);
      const hint = statusFillHint(st);
      if (got.warming || (idx(offerStageOf(st, { fill_txid: got.fillTxid, fills: got.row?.fills, intent: got.intent })) >= idx("filled") && !got.fillTxid)) {
        if (dryRun) return out("dry_run", { would: "wait_fill_evidence", fillTxid: null, ...hint, warming: !!got.warming, retryAfterSeconds: got.retryAfterSeconds ?? null, reasons: ["dryRun: minepoa fill evidence is warming or missing; would not mark filled from POASwap /status"] });
        return out("waiting", { fillTxid: null, ...hint, warming: !!got.warming, retryAfterSeconds: got.retryAfterSeconds ?? null, reasons: ["minepoa fill evidence is warming or missing; retry later, do not re-complete"] });
      } else if (dryRun) {
        return out("dry_run", { would: "complete", reasons: ["dryRun: would send complete; nothing was sent"] });
      } else if (rec.stage === "completing" && rec.completeAttempts >= 2) return out("unknown", { reasons: ["two completes were sent with the same key and no fill is visible: stop and tell the human"] });
      else {
        if (rec.stage === "receipt_ready" && autoComplete !== true) {
          const it = got.intent || await firstTakeIntent(minepoa, offerId, signal);
          if (broadcastOf(it, st) === false) {
            const wd = await takerWatch(it, st);
            return out(wd.timedOut ? "awaiting_taker_broadcast_timeout" : "awaiting_taker_broadcast", { would: "complete", stage: "awaiting_taker_broadcast", ...wd,
              reasons: ["the maker receipt is signed and the held payment is not broadcast (awaiting_taker_broadcast); would complete (same key). Pass autoComplete: true to send it"] });
          }
        }
        if (rec.stage === "receipt_ready" && autoComplete === true) {
          await save({ receiptReadyAtMs: rec.receiptReadyAtMs ?? now() });
        }
        const w = await window(swap, { signal });
        if (!w.ready) {
          if (rec.stage === "receipt_ready") {
            try { await waitUntilReady(swap, { timeoutMs: readyTimeoutMs, signal, now }); } catch (e) { if (e instanceof WaitTimeout) return out("deferred", { window: e.body, reasons: ["the receipt is ready but the window is not: run again"] }); throw e; }
          } else {
            return out("deferred", { window: w, reasons: ["a complete is in doubt and the window is not ready: wait, then run again"] });
          }
        }
        // 0.6.8: never complete (broadcast the held payment) when another taker's intent on this offer is signed or broadcast.
        {
          let arr = Array.isArray(got.intents) ? got.intents : [], okRead = arr.length > 0, warming = !!got.warming;
          if (!okRead) { const ir = await readOfferIntents(minepoa, offerId, signal); arr = ir.intents; okRead = ir.read; warming = ir.warming; }
          const otc = otherTakerIntentCheck(arr, { ref: rec.paymentRef || null, taker: opts.taker || rec.taker || null, read: okRead, warming, offerState: offerStateOfRow(got.row, offerId) });
          if (!otc.ok && otc.hint === "other_taker_intent") return out("blocked", { would: null, hint: "other_taker_intent", otherTakerIntent: otc, reasons: [otc.detail] });
        }
        const r = await send1("complete", "completeAttempts");
        if (r.status !== "sent") {
          // 0.7.0 (W2): a fill/complete client timeout can still have applied server-side (953918c6). Re-read the offer for the fill id; never resubmit.
          if (r.status === "unknown") {
            fillCache && Object.keys(fillCache).forEach((k) => { delete fillCache[k]; });
            const g2 = await alreadyFilled();
            if (g2.fillTxid) { await save({ stage: "filled", fillTxid: g2.fillTxid }); return out("filled", { fillTxid: g2.fillTxid, reread: true, reasons: ["the complete outcome was unknown, but minepoa shows the fill; not resent"] }); }
            return out("unknown", { reread: true, reasons: ["the complete outcome is unknown and no fill is visible on the offer yet: poll the offer, never resubmit blind"] });
          }
          return stuck(r, "complete");
        }
        await applyCompleteReply(r);
      }
    }
  }
  // E. wait for the fill, then settlement. A 200 "filled" with no fill id is fill_pending: keep the key, keep watching, never take again with a new key.
  if (fi(rec.stage) < fi("filled")) {
    const warn = (ev) => { const kind = ev?.kind === "awaiting_attestation" ? "awaiting_attestation" : "stuck"; say(kind, ev.message); try { if (kind === "awaiting_attestation") opts.onAwaitingAttestation?.(ev); else onStuck?.(ev); } catch {} };
    const f = await waitFor(swap, offerId, "filled", { ...waitOpts, timeoutMs: fillTimeoutMs, stuckAfterMs, onStuck: warn, onAwaitingAttestation: warn,
      onUpdate: (e) => { if (e.stage === "fill_pending" && rec.stage !== "fill_pending") { try { save({ stage: "fill_pending" }); } catch {} } } });
    if (f.ended) { await save({ stage: "ended", endedAs: f.ended }); say("exception", `offer ended as ${f.ended}`); return out("ended", { withSettlement: true }); }
    if (!f.reached) {
      if (f.stage === "fill_pending") await save({ stage: "fill_pending" });
      return out("waiting", { reasons: [f.stage === "fill_pending" ? "fill pending: the node said filled but no fill id has landed yet; run again with the same store to keep waiting" : "not filled yet: run again to keep waiting"] });
    }
    await save({ stage: "filled" });
    say("filled", `Offer ${offerId.slice(0, 8)} filled. POA is credited after the network confirms the payment.`);
  }
  if (until === "settled") {
    const s = await waitFor(swap, offerId, "settled", { ...waitOpts, timeoutMs: settleTimeoutMs, stuckAfterMs, onStuck: warn, onAwaitingAttestation: warn });
    if (!s.reached) return out("filled", { reasons: ["filled, not settled yet: run again with until: \"settled\" to keep waiting"] });
    await save({ stage: "settled" });
    say("settled", `Offer ${offerId.slice(0, 8)} settled: POA credited.`);
    return out("settled");
  }
  return out("filled");
}

// ---------- 0.6.7: taker broadcast watchdog ----------
/** Default per-request timeout for the hosted take / complete call. 0.6.9 (W14): 120 s (was 90 s): hosted sign and take calls took up to 99 s. A timeout is an unknown outcome: read state, never resend. */
/** 0.7.4 (W9): after a 503 / origin_timeout on take, poll swap-intents this long before the one same-key retry. */
export const INTENT_SETTLE_MS = 30000;
export const INTENT_SETTLE_POLL_MS = 5000;
export const TAKE_TIMEOUT_MS = 180000;   // 0.7.0 (W14): takes took 87 s and 106 s; at least 180 s
/** Default watchdog for awaiting_taker_broadcast: the maker receipt is signed but the taker's held payment is not broadcast. */
export const TAKER_BROADCAST_TIMEOUT_MS = 20 * 60 * 1000;

/**
 * The hosted complete call for a taker: POST /api/hosted/swap-take with the SAME offer and the SAME Idempotency-Key as the take.
 * minepoa go.md and openapi (swapTake) describe this re-call after the maker signs as the step that broadcasts the held payment. A second take can broadcast the held payment, so the SDK sends it at most once and only with autoComplete.
 * The SDK never signs: your signer returns the credential header.
 */
export function completeCall(minepoa, offerId, key) {
  const host = String((minepoa && minepoa.baseUrl) || "https://minepoa.com").replace(/\/$/, "");
  return { method: "POST", path: "/api/hosted/swap-take", body: { offer: offerId }, headers: { "Idempotency-Key": key || "<the take's Idempotency-Key>" },
    url: `${host}/api/hosted/swap-take`, note: "hosted complete: re-call of swap-take with the take's key. After the maker receipt it broadcasts the held payment and fills. The SDK never signs." };
}

async function loadTakeRecord(store, offerId) {
  if (!store || typeof store.get !== "function") return null;
  let raw = await store.get(`take:${offerId}`);
  if (typeof raw === "string") { try { raw = JSON.parse(raw); } catch { raw = null; } }
  return raw && typeof raw === "object" ? raw : null;
}

/**
 * Taker broadcast watchdog (a780f044 shape: a paused 'taking' store whose minepoa intent shows receipt_ready true and broadcast false).
 * Reads minepoa fill evidence and the intent (read only). Reports stage awaiting_taker_broadcast when the receipt is signed and the held
 * payment is not broadcast, with waitedMs since the receipt was first seen and timedOut past timeoutMs (default 20 min).
 * The complete call (POST /api/hosted/swap-take, same key) is made ONLY when autoComplete is true (and dryRun is false), at most once per
 * offer per store, and never when minepoa shows a fill or when an earlier complete is saved. By default it returns would: "complete".
 * Never re-takes, never re-signs, never creates a new payment. The SDK never signs and never holds a key.
 * Options: store, signer, approve, autoComplete (false), dryRun (false), timeoutMs (20 min), takeTimeoutMs (90 s), key, send, signal, now, lock, cache.
 */
export async function broadcastHeld(swap, offerId, opts = {}) {
  const { store = null, signer, approve, autoComplete = false, dryRun = false, timeoutMs = TAKER_BROADCAST_TIMEOUT_MS, takeTimeoutMs = TAKE_TIMEOUT_MS,
    send, signal, now = Date.now, lock } = opts;
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  const minepoa = opts.minepoa ?? swap.minepoa ?? swap;
  const rec = await loadTakeRecord(store, offerId);
  const key = opts.key || rec?.key || null;
  const got = await readMinepoaFill(minepoa, offerId, { signal, cache: opts.cache || {}, timeoutMs: MINEPOA_READ_TIMEOUT_MS });
  let st = null;
  try { st = await swap.statusByOfferId(offerId, { signal }); } catch { /* optional */ }
  const intents = Array.isArray(got.intents) ? got.intents : [];
  const found = intentByTaker(got, rec, opts);
  const intent = found.intent || (intents.length === 1 ? intents[0] : null);
  const storedFill = rec?.fillTxid || rec?.fill_txid || null;
  const fill = got.fillTxid || storedFill || null;
  const receipt = receiptSignedOf(st, intent) || intent?.receipt_ready === true;
  const bc = broadcastOf(intent, st);
  const pref = rec?.paymentRef || rec?.payment_ref || paymentRefFrom(intent) || paymentRefFrom(st) || null;
  const reasons = [];
  const call = completeCall(minepoa, offerId, key);
  const base = { offer: offerId, storeStage: rec?.stage ?? null, fillTxid: fill, fillTxidSource: got.fillTxid ? "minepoa" : storedFill ? "store" : null,
    paymentRef: pref, receiptReady: !!receipt, broadcast: bc, intentsSeen: intents.length, warming: !!got.warming, retryAfterSeconds: got.retryAfterSeconds ?? null,
    completeCall: call, sent: false, would: null, key, reasons };
  // Plus1 finding (b85acc2c): the offer's fill went to another taker's broadcast intent; ours is signed and not broadcast. A late broadcast would be an orphan payment.
  const otherFill = fill ? fillOwnerOf(intents, { ref: pref, taker: opts.taker || rec?.taker || null }) === "other" : false;
  if (otherFill) {
    const otc = otherTakerIntentCheck(intents, { ref: pref, taker: opts.taker || rec?.taker || null, read: true, warming: false, offerState: "filled" });
    return { ...base, status: "blocked", would: null, hint: "other_taker_intent", otherTakerIntent: otc, orphanRisk: true,
      reasons: ["the offer's fill went to another taker's intent and your payment is not broadcast: do not broadcast it (it would be an orphan payment)"] };
  }
  if (fill) return { ...base, status: "filled", stage: "filled", reasons: ["minepoa (or the store) has a fill: nothing to complete"] };
  // 0.6.8: never broadcast when another taker's intent on this offer is signed or broadcast.
  const otc = otherTakerIntentCheck(intents, { ref: pref, taker: opts.taker || rec?.taker || null, read: !got.warming || intents.length > 0, warming: !!got.warming, offerState: offerStateOfRow(got.row, offerId) });
  if (!otc.ok && otc.hint === "other_taker_intent") {
    return { ...base, status: "blocked", would: null, hint: "other_taker_intent", otherTakerIntent: otc, reasons: [otc.detail] };
  }
  if (!intent && !receipt) {
    if (got.warming) return { ...base, status: "waiting", stage: rec?.stage ?? "unknown", would: "wait_fill_evidence", reasons: ["minepoa reads are warming; retry later, do not complete"] };
    return { ...base, status: "no_intent", stage: rec?.stage ?? "unknown", reasons: ["no minepoa intent for this offer is visible; nothing to complete"] };
  }
  if (!receipt) return { ...base, status: "waiting", stage: "payment_held_awaiting_receipt", would: "wait_receipt", reasons: ["the maker receipt is not ready; the held payment waits for it"] };
  if (bc === true) return { ...base, status: "waiting", stage: "receipt_ready", would: "wait_fill", reasons: ["the payment is broadcast; wait for the fill, do not complete again"] };
  // receipt signed, payment still held: awaiting_taker_broadcast
  const seenMs = rec?.receiptReadyAtMs ?? (rec?.receipt_ready_at != null ? Number(rec.receipt_ready_at) * (Number(rec.receipt_ready_at) < 1e11 ? 1000 : 1) : null);
  const waitedMs = seenMs != null && Number.isFinite(seenMs) ? Math.max(0, now() - seenMs) : null;
  const timedOut = waitedMs != null && waitedMs >= timeoutMs;
  const priorComplete = Number(rec?.completeAttempts ?? rec?.complete_attempts ?? 0) >= 1 || rec?.stage === "completing";
  const view = { ...base, stage: "awaiting_taker_broadcast", waitedMs, timedOut, timeoutMs };
  if (timedOut) {
    const msg = "awaiting_taker_broadcast past the watchdog: the maker receipt is signed but the taker's held payment is not broadcast";
    reasons.push(msg);
    try { opts.onStuck?.({ kind: "awaiting_taker_broadcast", offer: offerId, waitedMs, message: msg }); } catch {}
  }
  if (priorComplete) return { ...view, status: "unknown", reasons: [...reasons, "a complete was already sent for this offer (store): read minepoa, do not send another"] };
  if (dryRun || autoComplete !== true) {
    return { ...view, status: timedOut ? "awaiting_taker_broadcast_timeout" : "awaiting_taker_broadcast", would: "complete",
      reasons: [...reasons, dryRun ? "dryRun: would complete (re-call swap-take with the same key); nothing was sent" : "would complete (re-call swap-take with the same key); pass autoComplete: true to send it"] };
  }
  if (typeof signer !== "function") throw new TypeError("signer is required to complete: a function that returns { headers } with your credential");
  needApprove(approve);
  if (!key) return { ...view, status: "blocked", reasons: [...reasons, "no Idempotency-Key: pass the take's key or a store that saved it; a new key is never minted for a complete"] };
  const ap = await approved(approve, { kind: "complete", offer: offerId, paymentRef: pref, idempotencyKey: key });
  if (!ap.ok) return { ...view, status: "declined", reasons: [...reasons, ap.reason] };
  if (lock && typeof lock.acquire === "function" && !(await lock.acquire(`complete:${offerId}`))) throw new FlowStopped("the complete once-lock is held: read state, do not resend");
  const saveStore = async (patch) => { if (store && typeof store.set === "function") { const cur = (await loadTakeRecord(store, offerId)) || rec || { v: 1, offer: offerId, key }; await store.set(`take:${offerId}`, { ...cur, ...patch, updated: iso(now()) }); } };
  await saveStore({ stage: "completing", completeAttempts: Number(rec?.completeAttempts ?? 0) + 1 });
  const r = await sendWrite(minepoa, { method: "POST", path: "/api/hosted/swap-take", body: { offer: offerId }, headers: { "Idempotency-Key": key } },
    { signer, kind: "complete", context: { offer: offerId }, send, signal, timeoutMs: takeTimeoutMs });
  if (r.status !== "sent" && r.status !== "pending") {
    const snap = takeErrorOf(r.error, { body: r.error?.body ?? r.data, httpStatus: r.error?.status });
    return { ...view, status: r.status === "not_accepted" ? "not_accepted" : "unknown", sent: true, error: snap, reasons: [...reasons, `complete outcome ${r.status}: read minepoa, do not resend`] };
  }
  const data = r.data && typeof r.data === "object" ? r.data : {};
  const fillReply = fillTxidOf({ fill_txid: data.fill_txid, fillTxid: data.fillTxid, fill: data.fill });
  if (fillReply) await saveStore({ stage: "filled", fillTxid: fillReply });
  return { ...view, status: fillReply ? "filled" : "completed", stage: fillReply ? "filled" : "completing", sent: true, fillTxid: fillReply || null,
    fillTxidSource: fillReply ? "complete_reply" : null, broadcastSig: typeof data.broadcast_sig === "string" ? data.broadcast_sig : null, reply: redactTakeError(data),
    reasons: [...reasons, fillReply ? "complete reply carried the fill" : "complete sent once; run again to read the fill"] };
}

async function receiptReady(minepoa, offerId, signal) {
  try {
    const r = await minepoa.read(`/api/swap-intents/${offerId}`, minepoaReadOpts(signal));
    const list = listOf(r?.intents ? r.intents : r);
    return list.length === 1 && list[0].receipt_ready === true;
  } catch { return false; }
}

async function recheckOnMinepoa(minepoa, offerId, ask, signal, cache) {
  const bookUnconfirmed = "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later";
  let body, list;
  try {
    body = await minepoa.read("/api/swaps", minepoaReadOpts(signal));
    const st = readStateOf(body);
    if (st.warming || st.unconfirmed) return bookUnconfirmed;
    list = listOf(body);
    if (cache && cache.list === undefined) cache.list = { items: list, warming: false, retryAfterSeconds: st.retryAfterSeconds };
  } catch (e) {
    const st = readStateOf(e?.body, e);
    if (st.warming || st.unconfirmed || e?.status === 503) return bookUnconfirmed;
    return `could not re-read minepoa /api/swaps to confirm the offer: ${cleanText(e?.message || e, 80)}`;
  }
  const o = list.find((x) => (x.offer_id ?? x.id ?? x.offer) === offerId);
  if (!o) return "the offer is not on minepoa /api/swaps any more";
  const wantAmt = asNum(o.want?.amount ?? o.want_amount ?? o.want), wantTo = o.want?.to ?? o.pay_to ?? o.payTo ?? null;
  const pinAmt = ask.amount ?? ask.want;
  const pinTo = ask.payTo ?? ask.pay_to;
  const pinExp = ask.expiresTs ?? ask.expires_ts;
  if (pinTo == null || pinTo === "" || pinAmt == null || pinExp == null) return "refuse to pay: the intent must pin payTo, amount and expiresTs";
  if (wantTo == null || wantTo === "") return "the payout address is missing on minepoa";
  if (wantAmt === null) return "the amount is missing on minepoa";
  if (wantTo !== pinTo) return "the payout address on minepoa differs from the pinned value";
  if (Math.abs(wantAmt - Number(pinAmt)) > 1e-12) return "the offer's price on minepoa differs from the pinned value";
  const poaAmt = asNum(o.poa_locked ?? o.poa ?? o.amount);
  if (poaAmt !== null && ask.poa !== undefined && Math.abs(poaAmt - Number(ask.poa)) > 1e-9) return "the POA size on minepoa differs from the pinned value";
  const exp = o.expires_ts ?? o.exp ?? o.expiresTs;
  if (exp != null && pinExp != null && Number(exp) !== Number(pinExp) && Math.abs(Number(exp) - Number(pinExp)) > 1) return "the expiry on minepoa differs from the pinned value";
  return null;
}

