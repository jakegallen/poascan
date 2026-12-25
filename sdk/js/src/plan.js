// Planning and watching helpers for POASwap. Read only: they return plans as data and read public endpoints.
// Nothing here signs, holds keys or sends payment, and no step runs by itself. Browser safe: no node: imports.
import { PoascanError, parseWarming } from "./errors.js";
import { validateSwapAsk, validateSwapTtl } from "./swapguard.js";
import { readOfferIntents, otherTakerIntentCheck, readOfferState, receiptAge, spokenForOf, nextTakeReady } from "./intents.js";
import { validateV2Offer, v2MinGive, V2_INTENT } from "./swapintent.js";
import { v2StatusGate } from "./swapgate.js";

/** The stages /track reports, in order. A swap moves through them; the middle ones are not exposed publicly until a fill. */
export const SWAP_STAGES = Object.freeze(["offered", "taken", "intent", "payment_held", "receipt", "broadcast", "fill_pending", "filled"]);
/** offer_state values on /swaps and /get_swap_offer. */
export const OFFER_STATES = Object.freeze(["live", "held", "expired_locked", "expired_unlisted", "filled", "cancelled", "refunded", "delisted", "unknown"]);
/** The named POA unit. Offer sizes and sell amounts are whole POA, never a smaller unit. */
export const POA_UNIT = Object.freeze({ name: "POA", symbol: "POA", note: "whole POA, not base units" });
export const OFFER_TTL = Object.freeze({ default: 86400, recommended: 86400, shortBelow: 21600, min: 61, max: 30 * 86400 });
// S11.5 (poascan #323 R2): the node's default minimum give on a NEW swap v2 offer, in whole POA. A new v2 offer that locks
// less fails the post with v2_give_below_min. The SDK mirrors the value; POASwap/minepoa sets and enforces it. Off here unless a
// caller passes minGive to makerOfferPlan, so the generic offer builder (and the ladder, which may split into sub-1-POA rungs) is unchanged.
export const V2_MIN_GIVE_POA = 1;
// S11.5 extension item 9 (poascan #323): ttl bounds for a hosted swap v2 maker offer. Hosted offers default to 1 h and are capped
// at 24 h (the maker relist limit; the node enforces the cap, the SDK mirrors it); a self-custody v2 offer keeps the engine's 30-day
// max (OFFER_TTL.max). Module-private: not a public export, so it adds no reference row. The intent cutoff (V2_INTENT.intentCutoffS)
// is a separate, shorter lifetime below which a v2 offer can never be taken; it is surfaced as a warning, not a hard floor here.
const V2_HOSTED_TTL = Object.freeze({ default: 3600, max: 86400 });
// The validateV2Offer issue codes that makerOfferPlan({ v2: true }) folds into its own reasons. The envelope codes (bad_poa_amount,
// bad_expiry, bad_ts and the ask codes) are already reported by the structural checks above, so only the v2-specific ones are taken.
const V2_OFFER_REASON_CODES = new Set(["chain_unsupported", "v2_non_native_want", "v2_want_below_min", "v2_give_below_min"]);
// A v2 POA give must be a six-decimal POA string (money is a string, never a float, so no float enters a signable body or the hosted
// query). A positive whole-POA integer number is accepted as its exact string; a fractional number is refused (pass it as a string).
function v2GiveStr(size) {
  if (typeof size === "number" && Number.isInteger(size) && size > 0) return String(size);
  if (typeof size === "string") { const s = size.trim(); if (/^\d+(\.\d{1,6})?$/.test(s)) return s; }
  return null;
}
const KEY_RE = /^[A-Za-z0-9._:-]{1,128}$/;

/** Whether a book or offer read is warming or unconfirmed. Fail closed: do not treat it as a maker or payTo mismatch.
 *  Returns { unconfirmed, warming, retryAfterSeconds, reason }. reason is "book_unconfirmed" when unconfirmed. */
export function bookReadState(book, error) {
  const w = parseWarming(error) || parseWarming(book);
  const body = book && typeof book === "object" ? book : null;
  const confirmed = body ? (body.book_confirmed ?? body.confirmed ?? body.evidence?.book_confirmed ?? body.guard?.book_confirmed) : undefined;
  const flagged = !!(body && (body.unconfirmed === true || body.book_unconfirmed === true || body.warming === true));
  const unconfirmed = !!(w.warming || flagged || confirmed === false);
  return {
    unconfirmed,
    warming: !!(w.warming || body?.warming === true),
    retryAfterSeconds: w.retryAfterSeconds ?? w.readyEtaSeconds ?? (typeof body?.retry_after_seconds === "number" ? body.retry_after_seconds : null),
    reason: unconfirmed ? "book_unconfirmed" : null,
  };
}

const PAIR_RE = /^([A-Za-z0-9]+)-([a-z0-9]+)$/;

/** poa(25000) is { amount: 25000, unit: "POA" }. Throws on a non-positive or non-finite number. */
export function poa(amount) {
  const n = Number(amount);
  if (!Number.isFinite(n) || n <= 0) throw new TypeError("POA amount must be a positive number of whole POA");
  return { amount: n, unit: POA_UNIT.name };
}

/** Typed stage of a /track step list or a stage name. Returns one of SWAP_STAGES, or null for a name this version does not know.
 *  A "filled" object with no fill id (and no payment_landed / payment_attestations / verified payout) maps to fill_pending. */
export function stageOf(x) {
  const raw = x && typeof x === "object" ? x : null;
  const s = String(raw ? (raw.stage ?? raw.state ?? "") : (x ?? "")).toLowerCase();
  if (raw && (s === "filled" || raw.filled === true) && !fillConfirmed(raw)) return "fill_pending";
  if (raw && s === "broadcast" && fillConfirmed(raw)) return "filled";
  return SWAP_STAGES.includes(s) ? s : null;
}

const _idish = (v) => {
  if (v == null) return null;
  if (typeof v === "number" && Number.isFinite(v) && v !== 0) return String(v);
  if (typeof v === "string") {
    const t = v.trim();
    return t && t !== "null" && t !== "undefined" && t !== "0" ? t : null;
  }
  return null;
};
const _FILL_KEYS = ["fill_txid", "fill_id", "fillTxid", "fillId", "broadcast_sig"];

/** A fill transaction id from a take/fill reply, a /api/swaps row (the fills list), or an offer.filled / offer.settled alert. Empty, null or missing is null. */
export function fillIdOf(x) {
  if (!x || typeof x !== "object") return typeof x === "string" ? _idish(x) : null;
  for (const k of _FILL_KEYS) { const v = _idish(x[k]); if (v) return v; }
  const fill = x.fill;
  if (typeof fill === "string") { const v = _idish(fill); if (v) return v; }
  if (fill && typeof fill === "object") {
    for (const k of ["id", "txid", "tx_id", "hash", "sig", "fill_txid", "fill_id"]) { const v = _idish(fill[k]); if (v) return v; }
  }
  const list = Array.isArray(x.fills) ? x.fills : (x.fills && typeof x.fills === "object" && Array.isArray(x.fills.items) ? x.fills.items : []);
  for (const f of list) { const v = typeof f === "string" ? _idish(f) : fillIdOf(f); if (v) return v; }
  for (const c of [x.data, x.watch, x.event, x.payload, x.offer]) {
    if (c && typeof c === "object" && c !== x) { const v = fillIdOf(c); if (v) return v; }
  }
  return null;
}

/** Parse payment_attestations / fill_attestations when they arrive as a number, a JSON string or an array. Returns { count, list }. count is never null. */
export function attestationsOf(v) {
  const empty = { count: 0, list: [] };
  if (v == null || v === "") return empty;
  if (typeof v === "number" && Number.isFinite(v) && v >= 0) return { count: v, list: [] };
  if (typeof v === "boolean") return empty;
  if (typeof v === "string") {
    const s = v.trim();
    if (!s) return empty;
    if (/^\d+(\.\d+)?$/.test(s)) return { count: Number(s), list: [] };
    try { return attestationsOf(JSON.parse(s)); } catch { return empty; }
  }
  if (Array.isArray(v)) return { count: v.length, list: v };
  if (typeof v === "object") {
    if (Array.isArray(v.items)) return { count: v.items.length, list: v.items };
    const n = v.count ?? v.n ?? v.length;
    if (typeof n === "number" && Number.isFinite(n) && n >= 0) return { count: n, list: Array.isArray(v.list) ? v.list : [] };
  }
  return empty;
}

const _alertType = (x) => String(x?.type ?? x?.event ?? "").toLowerCase();

/** True when a fill has landed: a fill id is present, payment_landed is true, payment_attestations > 0, payout.state is verified, or an offer.filled / offer.settled alert carries a fill id. */
export function fillConfirmed(status, extra) {
  const s = status && typeof status === "object" ? status : {};
  const x = extra && typeof extra === "object" ? extra : {};
  const pa = attestationsOf(s.payment_attestations ?? s.paymentAttestations ?? x.payment_attestations ?? x.paymentAttestations).count;
  if (s.payment_landed === true || s.paymentLanded === true || x.payment_landed === true || x.paymentLanded === true || pa > 0) return true;
  if (fillIdOf(s) || fillIdOf(x)) return true;
  const typ = _alertType(s) || _alertType(x);
  if ((typ === "offer.filled" || typ === "offer.settled") && (fillIdOf(s) || fillIdOf(x) || fillIdOf(s.data) || fillIdOf(x.data))) return true;
  return false;
}

/** Watchdog for a take stuck in broadcast or fill_pending. Emits one stuck event after stuckAfterMs (default 20 min); never retries a write. stuckAfterMs <= 0 disables it. */
export function awaitingAttestationReason(n, k) {
  const nn = Number.isFinite(Number(n)) ? Number(n) : 0;
  const kk = Number.isFinite(Number(k)) && Number(k) > 0 ? Number(k) : null;
  const nk = kk != null ? `${nn}/${kk}` : `${nn}/K`;
  return `awaiting_attestation ${nk}: payment attestations have not reached K. Swap fills are not auto-attested; read minepoa's go.md and skill.md for attesting. This is not a failed or stuck take.`;
}
export function awaitingAttestationOf({ credited = false, paymentAttestations = 0, attestationsNeeded = null, stage = null } = {}) {
  if (credited) return { awaiting: false, n: paymentAttestations || 0, k: attestationsNeeded, reason: null };
  const n = Number.isFinite(Number(paymentAttestations)) ? Number(paymentAttestations) : 0;
  const k = Number.isFinite(Number(attestationsNeeded)) && Number(attestationsNeeded) > 0 ? Number(attestationsNeeded) : null;
  const awaiting = stage === "attesting" || stage === "paid" || (k != null ? n < k : n > 0 || stage === "filled");
  return { awaiting: !!awaiting, n, k, reason: awaiting ? awaitingAttestationReason(n, k) : null };
}
/** Watchdog for a take stuck in broadcast or fill_pending, or waiting on payment attestations (awaiting_attestation, never "stuck" or "failed"). Emits one event after stuckAfterMs (default 20 min); never retries a write. stuckAfterMs <= 0 disables it. */
export function stuckClock({ stuckAfterMs = 20 * 60 * 1000, onStuck, onAwaitingAttestation, now = Date.now } = {}) {
  let since = null, fired = false, mode = null;
  return {
    observe(stage, extra = {}) {
      const awaiting = stage === "attesting" || extra.awaitingAttestation === true;
      const stuck = stage === "fill_pending" || stage === "broadcast";
      const kind = awaiting ? "awaiting_attestation" : stuck ? "stuck" : null;
      if (!kind) { since = null; mode = null; return null; }
      if (mode !== kind) { since = now(); mode = kind; fired = false; }
      const elapsedMs = now() - since;
      if (!fired && stuckAfterMs > 0 && elapsedMs >= stuckAfterMs) {
        fired = true;
        const n = extra.n ?? extra.paymentAttestations, k = extra.k ?? extra.attestationsNeeded;
        const ev = kind === "awaiting_attestation"
          ? { kind, stage, elapsedMs, at: new Date(now()).toISOString(), n: n ?? 0, k: k ?? null,
              message: `${awaitingAttestationReason(n, k)} Still watching, not retrying any write.`, ...extra }
          : { kind: "stuck", stage, elapsedMs, at: new Date(now()).toISOString(),
              message: `the take has been ${stage} for ${Math.max(1, Math.round(elapsedMs / 60000))} min; still watching, not retrying any write`, ...extra };
        try { (kind === "awaiting_attestation" ? onAwaitingAttestation : onStuck)?.(ev); } catch {}
        return ev;
      }
      return null;
    },
  };
}

/** Maker address from a book ask or offer row (string or { addr }). */
export function makerAddr(row) {
  if (!row || typeof row !== "object") return null;
  const m = row.maker ?? row.maker_addr ?? row.makerAddr;
  if (typeof m === "string" && m) return m;
  if (m && typeof m === "object") {
    const a = m.addr ?? m.address ?? m.poa1;
    if (typeof a === "string" && a) return a;
  }
  return null;
}

/** SOL per 1M POA from an ask (px, or want/poa). */
export function askPricePer1M(ask) {
  if (!ask || typeof ask !== "object") return null;
  const px = Number(ask.px);
  if (Number.isFinite(px) && px > 0) return px;
  const poa = Number(ask.poa ?? ask.amount);
  const want = Number(ask.want && typeof ask.want === "object" ? ask.want.amount : ask.want);
  if (Number.isFinite(poa) && poa > 0 && Number.isFinite(want) && want > 0) return (want / poa) * 1e6;
  return null;
}
/** Best (lowest) same-side ask price on the pair, excluding excludeId. */
export function bestSameSideAskPx(book, pairKey, { excludeId } = {}) {
  const want = String(pairKey || "").replace("-", "|");
  let best = null;
  for (const p of book?.pairs || []) {
    const key = String(p?.key || "");
    if (want && key !== want && key.replace("|", "-") !== String(pairKey || "")) continue;
    for (const a of p.asks || []) {
      if (excludeId && (a.id === excludeId || a.offer_id === excludeId)) continue;
      const px = askPricePer1M(a);
      if (px != null && (best == null || px < best)) best = px;
    }
  }
  return best;
}
/** Warn when a price is more than 3x the best same-side ask; block past 10x unless allowOffMarket. */
export function offMarketCheck(px, bestPx, { allowOffMarket = false, warnAt = 3, blockAt = 10 } = {}) {
  if (px == null || bestPx == null || !(bestPx > 0)) return { multiple: null, bestPx, px, warn: false, block: false, reason: null };
  const multiple = px / bestPx;
  const warn = multiple > warnAt;
  const block = multiple > blockAt && !allowOffMarket;
  const reason = (warn || (multiple > blockAt)) ? `this price is ${multiple.toFixed(1)}x the best same-side ask (${bestPx} SOL per 1M POA)` : null;
  return { multiple, bestPx, px, warn, block, reason };
}

const SMALLEST_MSG_RE = /smallest offer is\s+([+-]?(?:\d[\d,]*(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z][A-Za-z0-9_%-]*)?/i;
const finiteNum = (v) => {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string" && v.trim() !== "") { const n = Number(v.replace(/,/g, "").trim()); return Number.isFinite(n) ? n : null; }
  return null;
};

/** Read /quote output as a result: { kind: "route" | "below_minimum" | "none", ... }. below_minimum carries the smallest whole offer. */
export function quoteResult(q) {
  const flags = Array.isArray(q?.guard?.flags) ? q.guard.flags : [];
  const evidence = q?.evidence && typeof q.evidence === "object" ? q.evidence : {};
  const guard = q?.guard && typeof q.guard === "object" ? q.guard : {};
  const confirmed = evidence.book_confirmed ?? guard.book_confirmed;
  const stale = flags.some((f) => f && (f.code === "stale" || f.code === "book_stale")) || guard.stale === true;
  // Fail closed like the CLI: an unconfirmed or stale book is not a usable route.
  if (confirmed === false || stale) {
    return { kind: "none", belowMinimum: false, message: confirmed === false ? "the book is not confirmed" : "the book guard is stale", quote: q };
  }
  const below = flags.find((f) => f && f.code === "below_min");
  const route = q?.route?.type, count = Number(q?.route?.count ?? (q?.route?.offers?.length ?? 0));
  if (below) {
    // 0.8.1 (POA Tools F13): the structured quote.min_poa (whole POA) wins; the message is only a fallback and may use exponent
    // notation ("Smallest offer is 1e+06 POA"), which the old regex read as smallest 1, unit "e".
    const m = SMALLEST_MSG_RE.exec(String(below.msg || ""));
    const structured = finiteNum(q?.min_poa) ?? finiteNum(below.min_poa);
    const fromMsg = m ? finiteNum(m[1].replace(/,/g, "")) : null;
    const smallest = structured ?? fromMsg;
    const unit = structured != null ? "POA" : (m?.[2] || q?.pair?.asset || null);
    return { kind: "below_minimum", belowMinimum: true, smallest, unit,
      message: String(below.msg || "below the smallest whole offer"), quote: q };
  }
  if (!route || route === "none" || !count) return { kind: "none", belowMinimum: false, message: "no route", quote: q };
  return { kind: "route", belowMinimum: false, route, count, quote: q };
}

/** A valid Idempotency-Key (1 to 128 of letters, digits, . _ : -). label is a short readable prefix. */
export function newIdempotencyKey(label = "poascan") {
  const bytes = new Uint8Array(12);
  // Keys are identifiers, not secrets. Node 18 has no global WebCrypto, so fall back to time plus Math.random for uniqueness.
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes);
  else { let t = Date.now(); for (let i = 0; i < bytes.length; i++) { bytes[i] = Math.floor(Math.random() * 256) ^ (t & 255); t = Math.floor(t / 7); } }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  const clean = String(label).replace(/[^A-Za-z0-9._:-]/g, "-").slice(0, 100) || "poascan";
  return `${clean}:${hex}`;
}
export const isIdempotencyKey = (k) => typeof k === "string" && KEY_RE.test(k);

/** In-memory key store. Pass your own { get(intent), set(intent, key), delete(intent) } (sync or async) to survive a restart;
 *  Node has fileKeyStore(path) from "@poascan/sdk/keys-file", a small on-disk store. */
export function memoryKeyStore() {
  const m = new Map();
  return { get: (i) => m.get(i), set: (i, k) => { m.set(i, k); }, delete: (i) => { m.delete(i); } };
}

/**
 * Crash-safe Idempotency-Key helper. keyFor("offer:SOL:25000") returns the same key every time until you call done(intent), so a
 * retry after a timeout, a 524 or a restart reuses the key and a replay returns the original result. Never make a new key for a retry.
 * The SDK only makes and remembers keys: it never sends the write.
 */
export function idempotencyKeys(store = memoryKeyStore(), { label = "poascan" } = {}) {
  return {
    async keyFor(intent) {
      if (!intent || typeof intent !== "string") throw new TypeError("intent must be a non-empty string");
      const have = await store.get(intent);
      if (isIdempotencyKey(have)) return have;
      const k = newIdempotencyKey(label);
      await store.set(intent, k);
      return k;
    },
    async done(intent) { await store.delete(intent); },
  };
}

/** True for an error after which a write may or may not have landed (timeout, network, 5xx, 524). Retry once with the SAME key. */
export function isUnknownWriteOutcome(e) {
  if (!e) return false;
  if (e instanceof PoascanError) return e.status == null || e.status >= 500 || e.status === 408 || e.status === 524;
  return e?.name === "AbortError" || e?.name === "TimeoutError" || /timeout|timed out|network|fetch failed/i.test(String(e?.message || ""));
}

/**
 * Plan for posting one sell offer, as data. Pure: no reads, no writes. Your own Agent runs the wallet steps.
 * Input: { pair: "SOL-solana", poa, wantAmount | pricePer1M, ttlSeconds (default 24 h, max 30 days), verifiedAddress (your verified payout
 *   address on that chain, from your own chains map), idempotencyKey }.
 * Fails closed: ok is false, with reasons, when there is no verified payout address, a bad size or an out of range expiry.
 * Warns on a short expiry (under 6 h): a take can wait on the maker's receipt through a minepoa warmup.
 */
export function makerOfferPlan(opts = {}) {
  const { pair, poa: size, wantAmount, pricePer1M, verifiedAddress, idempotencyKey, minGive = 0 } = opts;
  // S11.5 ext item 9: opt in to swap v2. v2 false (default) is byte-identical to before. custody picks the request shape (hosted,
  // the default, or self_custody); nowTs (unix seconds) sets the self-custody body's expires_ts and is required for self_custody.
  const isV2 = opts.v2 === true;
  const custody = opts.custody === "self_custody" ? "self_custody" : "hosted";
  const nowTs = opts.nowTs;
  const ttlSeconds = opts.ttlSeconds === undefined ? (isV2 ? V2_HOSTED_TTL.default : OFFER_TTL.default) : opts.ttlSeconds;
  const ttlMax = isV2 && custody === "hosted" ? V2_HOSTED_TTL.max : OFFER_TTL.max;
  const reasons = [], warnings = [];
  const m = PAIR_RE.exec(String(pair || ""));
  if (!m) reasons.push({ code: "bad_pair", msg: "pair must look like SOL-solana" });
  const [asset, chain] = m ? [m[1], m[2]] : [null, null];
  const n = Number(size);
  if (!Number.isFinite(n) || n <= 0) reasons.push({ code: "bad_size", msg: "poa must be a positive number of whole POA" });
  // S11.5 (poascan #323 R2): opt-in pre-flight of the swap v2 minimum give, so a doomed new v2 offer is refused before you sign.
  // minGive defaults to 0 (off); pass V2_MIN_GIVE_POA for a v2 offer. Never fires on a bad size (handled above) or on an existing offer.
  // v1 opt-in numeric floor. With v2: true, validateV2Offer below owns the v2_give_below_min check (reading the node minimum from
  // params), so the numeric floor is skipped to avoid a duplicate reason.
  const floor = Number(minGive) > 0 ? Number(minGive) : 0;
  if (!isV2 && floor > 0 && Number.isFinite(n) && n > 0 && n < floor) reasons.push({ code: "v2_give_below_min", msg: `a new v2 offer must lock at least ${floor} POA before it will list`, detail: "v2_give_below_min", min_give: floor });
  let want = wantAmount !== undefined ? Number(wantAmount) : pricePer1M !== undefined && Number.isFinite(n) ? (n / 1e6) * Number(pricePer1M) : NaN;
  if (!Number.isFinite(want) || want <= 0) { reasons.push({ code: "bad_price", msg: "give wantAmount, or pricePer1M" }); want = null; }
  // S9 part 1: validate an explicit ask against the shared swap limits and carry the canonical signed string (want_amount_str).
  // A price-derived ask is canonicalized best-effort; the self-custody builder is the hard gate that validates every offer before signing.
  let wantAmountStr = null;
  if (want != null && asset) {
    const src = wantAmount !== undefined ? (typeof wantAmount === "string" ? wantAmount : String(wantAmount)) : String(want);
    const askv = validateSwapAsk({ chain, asset, amount: src });
    if (askv.ok) wantAmountStr = askv.canonical;
    else if (wantAmount !== undefined) reasons.push({ code: "bad_price", msg: "wantAmount is not a valid ask (zero, sub-unit, exponent form, or too many decimals): pass a plain decimal string", detail: (askv.issues.find((i) => i.code !== "unknown_asset_precision") || {}).code || null });
  }
  const ttl = Number(ttlSeconds);
  if (!Number.isInteger(ttl) || ttl < OFFER_TTL.min || ttl > ttlMax) reasons.push({ code: "bad_ttl", msg: isV2 && custody === "hosted" ? `ttlSeconds must be a whole number from ${OFFER_TTL.min} to ${ttlMax} (24 h hosted v2 cap)` : `ttlSeconds must be a whole number from ${OFFER_TTL.min} to ${OFFER_TTL.max} (30 days)`, detail: !Number.isInteger(ttl) ? "bad_ttl" : (validateSwapTtl(ttl).issues[0] || {}).code || null });
  else if (!isV2 && ttl < OFFER_TTL.shortBelow) warnings.push({ code: "short_expiry", msg: `expiry is ${Math.round(ttl / 60)} min; a take can wait on your receipt through a node warmup. Use ${OFFER_TTL.recommended} (24 h) unless you will be online.` });
  else if (!isV2 && ttl < OFFER_TTL.recommended) warnings.push({ code: "under_24h", msg: "expiry is under 24 h" });
  if (typeof verifiedAddress !== "string" || !verifiedAddress.trim()) {
    reasons.push({ code: "no_verified_payout_address", msg: `no verified payout address for ${chain || "the chain"}: add it to your chains map with ownership proof first. A swap-offer without it never lists, and the book shows nothing.` });
  }
  if (idempotencyKey !== undefined && !isIdempotencyKey(idempotencyKey)) reasons.push({ code: "bad_idempotency_key", msg: "Idempotency-Key must be 1 to 128 of letters, digits, . _ : -" });
  // S11.5 ext item 9: a v2 offer adds the node's v2 rules on top of the v1 structural checks above. The give is taken as a
  // six-decimal POA string and the want as the canonical ask string; validateV2Offer supplies the supported chain, native want
  // asset and the want/give minimums (folding only the v2-specific codes, since the envelope errors are already reported).
  let v2GiveS = null, v2Min = null;
  if (isV2) {
    v2GiveS = v2GiveStr(size);
    if (v2GiveS === null && Number.isFinite(n) && n > 0) reasons.push({ code: "v2_give_must_be_string", msg: "a v2 POA give must be a decimal string with at most 6 decimals (or a positive whole-POA integer); pass a fractional give as a string so no float is signed" });
    if (custody === "self_custody" && !Number.isInteger(nowTs)) reasons.push({ code: "no_offer_ts", msg: "a v2 self-custody offer needs nowTs (now, unix seconds) to set expires_ts in the signable body" });
    const v2chk = validateV2Offer({ amount: v2GiveS ?? "", want: { chain, asset, amount: wantAmountStr ?? (wantAmount !== undefined ? String(wantAmount) : null) }, expiresTs: Number.isInteger(nowTs) ? nowTs + ttl : undefined, ts: nowTs, params: opts.params });
    v2Min = { want: v2chk.minWant, give: v2chk.minGive };
    for (const i of v2chk.issues) if (V2_OFFER_REASON_CODES.has(i.code) && !reasons.some((r) => r.code === i.code)) reasons.push({ code: i.code, msg: i.msg });
    const cutoff = V2_INTENT.intentCutoffS[chain];
    if (cutoff != null && Number.isInteger(ttl) && ttl <= cutoff) warnings.push({ code: "v2_cutoff_unreachable", msg: `expiry ${ttl} s is within the ${cutoff} s intent cutoff on ${chain}: a v2 take can never reserve it` });
  }
  const ok = reasons.length === 0;
  const params = ok ? { amount: n, chain, asset, want_amount: want, want_amount_str: wantAmountStr, to: verifiedAddress, ttl } : null;
  const res = {
    ok, blocked: !ok, reasons, warnings, pair: m ? pair : null, unit: POA_UNIT.name, ttlSeconds: Number.isInteger(ttl) ? ttl : null,
    expiresInHours: Number.isFinite(ttl) ? Math.round((ttl / 3600) * 10) / 10 : null, params,
    steps: [
      { n: 0, kind: "wallet", step: "verify payout address", note: `your ${chain || "chain"} address is verified in your chains map (ownership proof)`, done: !!(verifiedAddress && String(verifiedAddress).trim()) },
      { n: 1, kind: "wallet", step: "funding", note: `spendable POA at your PoA address covers ${Number.isFinite(n) ? n : "the offer size"} POA` },
      { n: 2, kind: "wallet", step: "swap-offer", note: "use the swap-offer request that compose(side sell) returns; send an Idempotency-Key; after a timeout read state first, then retry once with the SAME key", params },
      { n: 3, kind: "read", step: "confirm", note: "GET /status/{offer_id} or /track?offer= until it is listed; a timeout does not mean it failed" },
    ],
    idempotencyKey: idempotencyKey ?? null,
    // 0.6.0: the wake path. Subscribe for this offer (subscribeAlerts, your signer signs), then waitFor(offerId, "taken") and onward; polling is only the fallback.
    alerts: ok ? { subscribeFor: "offer", events: ["offer.taken", "payment.held", "receipt.waiting", "receipt.signed", "offer.filled", "offer.expired", "offer.refunded"],
      waitFor: ["taken", "pending_receipt", "filled", "settled"], note: "READ minepoa's docs (go.md, skill.md) before each write; an alert never signs for you." } : null,
    custody: "The SDK never signs, holds keys or sends payment. Never send payment outside the network.",
  };
  if (!isV2) return res;
  // S11.5 ext item 9: a v2 plan carries the version, the attested release marker, the node minimums it checked, and a ready-to-send
  // request. The request is the hosted GET /api/hosted/swap-offer with asset set explicitly (v2 refuses the USDC default) and an
  // Idempotency-Key header slot, or the unsigned self-custody swap-offer body the caller's own signer signs. The SDK never signs it.
  res.version = 2;
  res.release = "attested";
  // Strip the internal units (a BigInt) so the plan is JSON-safe and parity-identical to Python; the decimal amount string is kept.
  const giveInfo = v2Min ? v2Min.give : v2MinGive(opts.params);
  res.minWant = v2Min && v2Min.want ? { chain: v2Min.want.chain, asset: v2Min.want.asset, amount: v2Min.want.amount, source: v2Min.want.source } : null;
  res.minGive = { asset: giveInfo.asset, amount: giveInfo.amount, source: giveInfo.source };
  res.custodyMode = custody;
  res.request = ok
    ? (custody === "self_custody"
        ? { custody: "self_custody", body: { type: "swap-offer", amount: v2GiveS, chain, asset, want_amount: wantAmountStr, to: verifiedAddress, expires_ts: nowTs + ttl, v: 2, release: "attested" } }
        : { custody: "hosted", method: "GET", path: "/api/hosted/swap-offer", query: { amount: v2GiveS, chain, asset, want_amount: wantAmountStr, to: verifiedAddress, ttl, v: 2 }, headers: { "Idempotency-Key": idempotencyKey ?? null } })
    : null;
  res.steps[2] = { n: 2, kind: "wallet", step: "swap-offer", note: "send `request` as given (hosted GET with your Idempotency-Key header, or sign and submit the self-custody body with your own signer); after a timeout read state first, then retry once with the SAME key", params };
  res.steps[3] = { n: 3, kind: "read", step: "confirm", note: "GET /api/explorer/tx/<offer_id>: the body has v: 2 and release: attested" };
  return res;
}

const BOOK_PAIR = (book, key) => (book?.pairs || []).find((p) => p.key === key);
const findAsk = (book, id) => { for (const p of book?.pairs || []) for (const a of p.asks || []) if (a.id === id) return { ask: a, pair: p }; return null; };
const isHex64 = (s) => /^[0-9a-f]{64}$/i.test(String(s));
const payoutVerified = (p) => p && typeof p === "object" && p.state === "verified" && p.routable !== false;

// ---------- 0.8.1 (POA Tools F14, F15): the offer verdict POASwap /status shows ----------
/**
 * 0.8.1: The take verdict (pure) for one offer, from the same source the /status page uses: POASwap GET /status/{offer_id}.
 * stuck: status.stuck.flag === true, or status.label "Stuck". contested: status.contested === true (or the book ask's contested === true),
 * or 2 or more pending intents when no contested flag is reported. Each one blocks a take: ok false with a blocker { code, msg }.
 * read is false when /status could not be read; then stuck is unknown (null) unless the book says otherwise, and a status_unreadable warning is added.
 */
export function offerStatusVerdict(status, bookAsk = null) {
  const s = status && typeof status === "object" && !Array.isArray(status) ? status : null;
  const read = !!s && s.found !== false && ("stuck" in s || "label" in s || "contested" in s || "state" in s);
  const ask = bookAsk && typeof bookAsk === "object" ? bookAsk : null;
  const stuckObj = s?.stuck && typeof s.stuck === "object" ? s.stuck : null;
  const label = typeof s?.label === "string" ? s.label : null;
  const stuckFlag = stuckObj ? stuckObj.flag === true : (s?.stuck === true);
  const stuck = stuckFlag || (label != null && label.trim().toLowerCase() === "stuck");
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : typeof v === "string" && v.trim() !== "" && Number.isFinite(Number(v)) ? Number(v) : null);
  const pendingStatus = num(s?.pending_intents), pendingBook = num(ask?.pending_intents);
  const pending = pendingStatus ?? pendingBook;
  const flagKnown = typeof s?.contested === "boolean" || typeof ask?.contested === "boolean";
  const contested = s?.contested === true || ask?.contested === true || (!flagKnown && pending != null && pending >= 2);
  const blockers = [], warnings = [];
  if (stuck) {
    const text = typeof stuckObj?.label === "string" && stuckObj.label ? stuckObj.label : "POASwap marks this offer Stuck: an earlier take timed out.";
    const body = text.replace(/^stuck:\s*/i, "");
    blockers.push({ code: "stuck", msg: `stuck: ${body}${/don't take it/i.test(body) ? "" : " Don't take it."}` });
  }
  if (contested) {
    const w = typeof s?.pending_intent_warning === "string" && s.pending_intent_warning
      ? s.pending_intent_warning
      : `contested: ${pending ?? "several"} intents are pending on this offer; only the first payment gets the POA. Don't pay.`;
    blockers.push({ code: "contested", msg: w });
  }
  if (!read) warnings.push({ code: "status_unreadable", msg: "could not read POASwap /status for this offer; Stuck is unchecked" });
  return { source: "poaswap_status", read, label, stuck: read || stuck ? stuck : null, stuckSince: stuckObj?.since ?? null,
    contested: read || flagKnown || pending != null ? contested : null, pendingIntents: pending, blockers, warnings };
}

/** One read of POASwap /status/{offer_id}. Never throws. */
async function readOfferStatus(swap, offerId, signal) {
  if (!swap || typeof swap.statusByOfferId !== "function") return null;
  try { const s = await swap.statusByOfferId(offerId, { signal }); return s && typeof s === "object" ? s : null; }
  catch (e) { if (signal?.aborted) throw e; return null; }
}

// WS30 item 1: the Swap v2 availability gate for a take plan. Runs v2StatusGate on the status already read; when that is closed only
// because the v2 booleans are absent (not a hard pause), reads /api/health once and re-runs the fallback. Returns the gate. For a v2
// offer this replaces the v1 `status.available !== true` stop: the live status reads paused / v1_off / available false while v2 is live.
async function v2GateFor(client, status, signal) {
  let gate = v2StatusGate(status, {});
  if (gate.basis === "closed" && !(status && (status.v2_paused === true || status.code === "v2_paused" || status.status === "v2_paused" || status.maintenance === true || status.code === "maintenance"))) {
    let health = null;
    try { const swap = swapOf(client); if (swap && typeof swap.health === "function") { const h = await swap.health({ signal }); health = h && typeof h === "object" ? h : null; } }
    catch (e) { if (signal?.aborted) throw e; health = null; }
    gate = v2StatusGate(status, { health });
  }
  return gate;
}

/**
 * Plan for taking one open offer, as data. Reads /swaps/status, /book and one pinned /quote. Fails closed: ok is false unless the offer is on
 * the book, not held, its payout is verified, and the quote routes it. Nothing is taken. For a v2 offer pass v2:true so availability is
 * decided by the WS30 status gate (v2_write_ok / v2_take_ok, or the health fallback) instead of the v1 available flag. Returns { ok, reasons, warnings, offer, quote, result, steps }.
 */
export async function quoteToTake(client, offerId, { signal, allowOffMarket = false, v2 = false } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  const reasons = [], warnings = [];
  let status = null, book = null, offerStatus = null;
  try {
    // 0.8.1: one extra read of POASwap /status/{offer_id}, the verdict source for Stuck and contested (F14, F15).
    [status, book, offerStatus] = await Promise.all([client.swapsStatus({ signal }), client.book({ signal }), readOfferStatus(swapOf(client), offerId, signal)]);
  } catch (e) {
    const br = bookReadState(e?.body ?? null, e);
    if (br.unconfirmed || e?.status === 503) {
      reasons.push({ code: "book_unconfirmed", msg: "the book or offer read is warming or unconfirmed; retry later" });
      return { ok: false, blocked: true, reasons, warnings, offer: null, quote: null, result: null, steps: [], custody: "The SDK never signs, holds keys or sends payment." };
    }
    throw e;
  }
  const br = bookReadState(book);
  if (br.unconfirmed) {
    reasons.push({ code: "book_unconfirmed", msg: "the book or offer read is warming or unconfirmed; retry later" });
    return { ok: false, blocked: true, reasons, warnings, offer: null, quote: null, result: null, steps: [], custody: "The SDK never signs, holds keys or sends payment." };
  }
  if (v2) {
    const gate = await v2GateFor(client, status, signal);
    if (!gate.takeOk) reasons.push({ code: "swaps_unavailable", msg: `swaps v2 are not available for taking right now (${gate.basis}): ${gate.reasons[0] || "closed"}` });
  } else if (status?.available !== true) reasons.push({ code: "swaps_unavailable", msg: "swaps are not available right now" });
  const hit = findAsk(book, offerId);
  if (!hit) reasons.push({ code: "not_on_book", msg: "the offer is not on the book (taken, expired, cancelled or not listed yet)" });
  let quote = null, result = null;
  if (hit) {
    const { ask, pair } = hit;
    if (ask.held) reasons.push({ code: "held", msg: "the offer is held: a take is pending, not takeable" });
    // 0.6.9: POASwap 1.1.21 spoken_for / reason_code (additive; absent on older POASwap). Warning only.
    const sf = spokenForOf(ask);
    if (sf.spokenFor === true) warnings.push({ code: "spoken_for", msg: `spoken_for: POASwap marks this offer spoken for${sf.reasonCode ? ` (${sf.reasonCode})` : ""}; another taker may hold the live receipt` });
    if (!payoutVerified(ask.payout)) reasons.push({ code: "payout_not_verified", msg: ask.payout?.state === "verified" && ask.payout?.routable === false ? "payout is verified but not routable" : `payout is ${ask.payout?.state ?? "not reported"}, not verified` });
    const om = offMarketCheck(askPricePer1M(ask), bestSameSideAskPx(book, pair.key, { excludeId: offerId }), { allowOffMarket });
    if (om.block) reasons.push({ code: "off_market", msg: om.reason });
    else if (om.warn) warnings.push({ code: "off_market", msg: om.reason });
    const left = Number(ask.exp ?? ask.expires_ts) - Math.floor(Date.now() / 1000);
    if (Number.isFinite(left) && left < 600) warnings.push({ code: "expiring", msg: `offer expires in ${Math.max(0, Math.round(left / 60))} min` });
    quote = await client.quote({ pair: pair.key.replace("|", "-"), side: "buy", amount: ask.want, offer: offerId, signal });
    result = quoteResult(quote);
    if (result.kind !== "route") reasons.push({ code: result.kind, msg: result.message });
  }
  const verdict = offerStatusVerdict(offerStatus, hit?.ask ?? null);
  for (const b of verdict.blockers) reasons.push(b);
  for (const w of verdict.warnings) if (!warnings.some((x) => x.code === w.code)) warnings.push(w);
  const ok = reasons.length === 0;
  const p = hit ? hit.pair.key.replace("|", "-") : null;
  const spokenInfo = spokenForOf(hit?.ask ?? null);
  return {
    ok, blocked: !ok, reasons, warnings, statusVerdict: verdict, spokenFor: spokenInfo.spokenFor, reasonCode: spokenInfo.reasonCode, offer: hit ? { id: offerId, pair: p, poa: hit.ask.poa, want: hit.ask.want, amount: hit.ask.want, payTo: hit.ask.payout?.address ?? hit.ask.pay_to ?? hit.ask.to ?? null, pay_to: hit.ask.payout?.address ?? hit.ask.pay_to ?? hit.ask.to ?? null, expiresTs: hit.ask.exp ?? hit.ask.expires_ts ?? null, held: !!hit.ask.held, payoutState: hit.ask.payout?.state ?? "unknown", maker: makerAddr(hit.ask) } : null,
    quote, result,
    steps: ok ? [
      { n: 1, kind: "read", step: "pre-flight", note: "preflight(client, { offerId }) right before you sign" },
      { n: 2, kind: "read", step: "compose", url: `${client.baseUrl}/compose?quote_id=${encodeURIComponent(quote.quote_id)}`, note: "the unsigned plan for your own Agent" },
      { n: 3, kind: "wallet", step: "take and pay", note: "your own Agent signs and pays; one take per offer; send an Idempotency-Key; never send payment outside the network" },
      { n: 4, kind: "read", step: "follow", url: `${client.baseUrl}/track?offer=${offerId}`, note: "watchFill(client, id): done only when filled and payout verified" },
    ] : [],
    custody: "The SDK never signs, holds keys or sends payment.",
  };
}

/**
 * One pre-flight: swaps available, the pinned offer still on the book and unheld with a verified payout (the pin re-check), time left, and
 * the funding need and nonce rent from a read-only compose. Fails closed: anything unreadable is a failed check.
 */
/** A SwapClient, or the .swap side of a PoascanClient. */
export function swapOf(client) {
  if (client && typeof client.swapsStatus === "function") return client;
  if (client?.swap && typeof client.swap.swapsStatus === "function") return client.swap;
  return client;
}

/** The ScanClient used for documented public address reads: a ScanClient, or client.scan / swap._scan. */
export function scanOf(client) {
  if (client && typeof client.getAddress === "function") return client;
  if (client?.scan && typeof client.scan.getAddress === "function") return client.scan;
  if (client?._scan && typeof client._scan.getAddress === "function") return client._scan;
  if (client?.scanClient && typeof client.scanClient.getAddress === "function") return client.scanClient;
  return null;
}

// 0.10.1 (WS33 item 1): a usable POA scalar is a finite number or a numeric string (commas allowed). A boolean, null,
// undefined, empty string or non-numeric string reads absent (null). 0 is a usable value here; whether it is a REAL 0
// or a stale 0 is decided by the caller from the row's stale markers, never fabricated.
function usablePoaNum(v) {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string" && v.trim() !== "") {
    const n = Number(v.replace(/,/g, ""));
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

// 0.10.1 (WS33 item 1): the spendable precedence, the ONE order both spendablePoa and asPoaAmount apply:
//   1 top-level spendable, 2 account.spendable (only when account is an object and neither account.stale nor
//   account.warming is true), 3 spendable_est, 4 spendable_poa / spendablePoa. The first USABLE value wins (usablePoaNum),
//   so a spendable_est of 0 no longer hides a populated spendable, and a null spendable_est no longer hides spendable.
// Returns { value, source } with source naming which field was used, or { value: null, source: null } when none is usable.
function pickSpendable(o) {
  if (!o || typeof o !== "object") return { value: null, source: null };
  let n = usablePoaNum(o.spendable);
  if (n != null) return { value: n, source: "spendable" };
  const acct = o.account;
  if (acct && typeof acct === "object" && !Array.isArray(acct) && acct.stale !== true && acct.warming !== true) {
    n = usablePoaNum(acct.spendable);
    if (n != null) return { value: n, source: "account.spendable" };
  }
  n = usablePoaNum(o.spendable_est);
  if (n != null) return { value: n, source: "spendable_est" };
  n = usablePoaNum(o.spendable_poa != null ? o.spendable_poa : o.spendablePoa);
  if (n != null) return { value: n, source: o.spendable_poa != null ? "spendable_poa" : "spendablePoa" };
  return { value: null, source: null };
}

function asPoaAmount(v) {
  if (v == null || v === "") return null;
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim()) {
    const n = Number(v.replace(/,/g, ""));
    return Number.isFinite(n) ? n : null;
  }
  if (typeof v === "object") {
    // 0.10.1 (WS33 item 1): apply the spendable precedence for nested objects, then fall back to poa / balance.
    const pick = pickSpendable(v);
    if (pick.value != null) return pick.value;
    for (const k of ["poa", "balance"]) {
      const n = asPoaAmount(v[k]);
      if (n != null) return n;
    }
  }
  return null;
}

/**
 * Spendable POA for a poa1 address, from the documented public POAScan address endpoint (GET /api/v1/address/<poa1>).
 * Returns { address, poa, spendable, source, asOf, stale, found, warning }. Never invents a balance: a missing or unreadable
 * read is null with a warning, not 0. A stale 0 is reported with stale: true so it is not treated as a real 0.
 */
export async function spendablePoa(client, address, { signal, scan } = {}) {
  const addr = String(address || "").trim();
  if (!/^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/.test(addr)) {
    return { address: addr || null, poa: null, spendable: null, source: null, asOf: null, stale: null, found: false, warning: "address must be a poa1 address" };
  }
  const sc = scan || scanOf(client);
  if (!sc || typeof sc.getAddress !== "function") {
    return { address: addr, poa: null, spendable: null, source: null, asOf: null, stale: null, found: false, warning: "no POAScan client: pass a PoascanClient, a ScanClient, or { scan }" };
  }
  let row;
  try { row = await sc.getAddress(addr, { signal }); }
  catch (e) {
    return { address: addr, poa: null, spendable: null, source: null, asOf: null, stale: null, found: false, warning: `could not read /api/v1/address: ${e?.message || e}` };
  }
  if (!row || typeof row !== "object") {
    return { address: addr, poa: null, spendable: null, source: null, asOf: null, stale: null, found: false, warning: "address response was empty" };
  }
  return spendableFromRow(addr, row);
}

/**
 * 0.10.1 (WS33 item 1): the pure row -> result projection spendablePoa uses once it has the /api/v1/address row. No
 * network. Applies the spendable precedence (top-level spendable, then a live account.spendable, then spendable_est,
 * then spendable_poa / spendablePoa), so a spendable_est of 0 or null no longer wins over a populated spendable.
 * spendableSource names which field was used (additive). A light copy (served: "light") reports its 0 as stale, never a
 * confirmed real 0. Returns { address, poa, spendable, source, spendableSource, asOf, stale, found, warning, raw }.
 */
export function spendableFromRow(address, row) {
  const addr = (String(address || "").trim()) || null;
  if (!row || typeof row !== "object") {
    return { address: addr, poa: null, spendable: null, source: null, spendableSource: null, asOf: null, stale: null, found: false, warning: "address response was empty" };
  }
  const pick = pickSpendable(row);
  const spendable = pick.value;
  const poa = spendable != null ? spendable : asPoaAmount(row.balance);
  const stale = row.stale === true || row.balance_stale === true || row.served === "light";
  const source = row.source ?? row.balance_source ?? (row.served === "light" ? "light" : null);
  const asOf = row.as_of ?? row.asOf ?? row.balance_as_of ?? row.read_at ?? null;
  const found = row.found !== false && (poa != null || spendable != null || row.address != null);
  // Never coerce a missing read to 0. A present 0 is returned as 0, with stale so a stale 0 is distinguishable.
  return { address: addr, poa, spendable, source: source ?? null, spendableSource: pick.source, asOf, stale, found: !!found, warning: poa == null && spendable == null ? "address response had no spendable or balance field" : null, raw: row };
}

const V2_TIME_CUTOFF_S = { solana: 900, ethereum: 3600, base: 3600 };   // WS34 item 7: v2 time_left uses the chain cutoff, not the v1 300 s

export async function preflight(client, { offerId, pair, side = "buy", amount, signal, allowOffMarket = false, address, size, lastTakeError, nonceAccountKnown = null, taker = null, paymentRef = null, minepoa = null, lastTakeAt = null, now = Date.now, v2 = false, allowStaleBalance = false } = {}) {
  const swap = swapOf(client);
  const checks = []; const warnings = [];
  const add = (name, ok, detail) => checks.push({ name, ok: !!ok, detail });
  let st = null;
  try {
    st = await swap.swapsStatus({ signal });
    if (v2) {
      // WS30 item 1: for a v2 offer the availability check is the status gate, not the v1 available flag.
      const gate = await v2GateFor(client, st, signal);
      add("swaps_available", gate.takeOk, gate.takeOk ? `v2 available for taking (${gate.basis})` : `v2 not available for taking (${gate.basis}): ${gate.reasons[0] || "closed"}`);
    } else add("swaps_available", st?.available === true, st?.available === true ? "available" : "swaps are not available");
  }
  catch (e) { add("swaps_available", false, `could not read: ${e?.message || e}`); }
  let ask = null, pairKey = pair ? pair.replace("-", "|") : null;
  if (offerId) {
    if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
    try {
      const book = await swap.book({ signal });
      const br = bookReadState(book);
      if (br.unconfirmed) {
        add("book_confirmed", false, "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later");
      } else {
      const hit = findAsk(book, offerId);
      ask = hit?.ask ?? null; if (hit) pairKey = hit.pair.key;
      add("offer_listed", !!hit, hit ? "on the book" : "not on the book");
      if (hit) {
        add("not_held", !hit.ask.held, hit.ask.held ? "held: a take is pending" : "not held");
        add("payout_verified", payoutVerified(hit.ask.payout), hit.ask.payout?.state === "verified" && hit.ask.payout?.routable === false ? "verified but not routable" : `payout ${hit.ask.payout?.state ?? "not reported"}`);
        const om = offMarketCheck(askPricePer1M(hit.ask), bestSameSideAskPx(book, hit.pair.key, { excludeId: offerId }), { allowOffMarket });
        if (om.block) add("on_market", false, om.reason);
        else if (om.warn) warnings.push({ code: "off_market", msg: om.reason });
        // WS34 item 7: a missing expiry fails closed (expiry_unknown), not passes; for v2 the floor is the chain cutoff
        // (900 s solana, 3600 s ethereum and base), v1 keeps 300 s.
        const expVal = hit.ask.exp ?? hit.ask.expires_ts;
        const left = Number(expVal) - Math.floor(Date.now() / 1000);
        const tlChain = String(hit.ask.chain ?? "").toLowerCase();
        const tlCutoff = v2 ? (V2_TIME_CUTOFF_S[tlChain] ?? 300) : 300;
        if (expVal == null || !Number.isFinite(left)) add("time_left", false, "expiry_unknown: the offer row has no expires_ts");
        else add("time_left", left >= tlCutoff, `${Math.round(left / 60)} min left`);
      }
      }
    } catch (e) {
      const br = bookReadState(e?.body ?? null, e);
      if (br.unconfirmed || e?.status === 503) add("book_confirmed", false, "book_unconfirmed: the book or offer read is warming or unconfirmed; retry later");
      else add("offer_listed", false, `could not read: ${e?.message || e}`);
    }
  }
  const p = pairKey ? pairKey.replace("|", "-") : null;
  const amt = amount ?? ask?.want;
  if (p && amt) {
    try {
      const c = await swap.compose({ pair: p, side, amount: Number(amt), signal });
      const sum = c?.summary || {};
      const sn = sum.sol_needed && typeof sum.sol_needed === "object" ? sum.sol_needed : {};
      const rent = sn.nonce_rent ?? null;
      add("compose_ready", c?.ready === true, c?.ready === true ? "ready" : String(c?.reason || "not ready"));
      checks.funding = sum.funding ?? null; checks.nonceRent = rent;
      checks.solNeeded = sn;
    } catch (e) { add("compose_ready", false, `could not read: ${e?.message || e}`); }
  }
  // 0.6.0: the trade window. Every number comes from the API: safe_min_seconds_left is never a constant. A close (about 15 min) or an upgrade (about 30 min today) stops writes.
  let defer = null;
  const tw = st?.trade_window;
  if (tw && typeof tw === "object") {
    const state = String(tw.state || "").toLowerCase();
    if (state && state !== "ready") {
      add("trade_window", state === "recovering", String(tw.message || `window is ${state}`));
      if (["warming", "epoch_closing", "closing"].includes(state)) defer = { state, readyEtaSeconds: Number.isFinite(tw.ready_eta_seconds) ? tw.ready_eta_seconds : null, nextCloseInS: Number.isFinite(tw.next_close_in_s) ? tw.next_close_in_s : null, message: tw.message ?? null };
      else warnings.push({ code: "recovering", msg: "the node warmed up in the last 15 min: read your offer before you act" });
    }
    const safe = Number(tw.safe_min_seconds_left);
    if (ask && Number.isFinite(safe) && safe > 0) {
      const left = Number(ask.exp ?? ask.expires_ts) - Math.floor(Date.now() / 1000);
      if (Number.isFinite(left)) add("safe_time_left", left >= safe, `${Math.round(left / 60)} min left, ${Math.round(safe / 60)} min needed to outlast a close plus a warm-up`);
      if (Number.isFinite(tw.next_close_in_s) && tw.next_close_in_s < safe) { add("close_not_due", false, `a close is due in about ${Math.round(tw.next_close_in_s / 60)} min`); defer ||= { state: "epoch_closing", readyEtaSeconds: null, nextCloseInS: tw.next_close_in_s, message: "a close is due" }; }
    }
  } else if (st) warnings.push({ code: "no_trade_window", msg: "the status did not report a trade_window: timing is unchecked" });
  const poaSize = size ?? (side === "sell" ? amount : (ask?.poa ?? null));
  const poaAddr = address || null;
  // WS34 item 7: only the maker (side "sell") locks POA, so only a sell preflight checks poa_balance; a taker (side
  // "buy") pays SOL/ETH and never fails on its POA balance (the old default side "buy" checked a taker's POA against the
  // offer size, which was wrong). A stale non-zero balance fails closed unless the caller opts in with allowStaleBalance.
  if (poaAddr && side === "sell") {
    try {
      const bal = await spendablePoa(client, poaAddr, { signal, scan: scanOf(client) || scanOf(swap) });
      if (bal.poa == null && bal.spendable == null) {
        warnings.push({ code: "poa_balance_unreadable", msg: bal.warning || "could not read spendable POA; balance was not assumed" });
      } else if (bal.stale && (bal.spendable ?? bal.poa) === 0) {
        warnings.push({ code: "poa_balance_stale", msg: "spendable POA read is a stale 0; not treated as a real 0" });
      } else if (poaSize != null && Number.isFinite(Number(poaSize))) {
        const have = bal.spendable ?? bal.poa;
        if (bal.stale && !allowStaleBalance) {
          add("poa_balance", false, `poa_balance_stale: spendable POA read is stale (as_of ${bal.asOf ?? "unknown"}); not trusted to cover size ${poaSize}. Pass allowStaleBalance to accept it with a warning.`);
          warnings.push({ code: "poa_balance_stale", msg: `spendable POA read is stale (as_of ${bal.asOf ?? "unknown"})` });
        } else {
          const enough = have >= Number(poaSize);
          add("poa_balance", enough, enough ? `spendable ${have} POA covers size ${poaSize}` : `spendable ${have} POA is below size ${poaSize}`);
          if (bal.stale) warnings.push({ code: "poa_balance_stale", msg: `spendable POA read is stale (as_of ${bal.asOf ?? "unknown"})` });
        }
      } else {
        if (bal.stale) warnings.push({ code: "poa_balance_stale", msg: `spendable POA read is stale (as_of ${bal.asOf ?? "unknown"})` });
      }
    } catch (e) {
      warnings.push({ code: "poa_balance_unreadable", msg: `could not read spendable POA: ${e?.message || e}` });
    }
  } else if (poaSize != null && side === "sell") {
    warnings.push({ code: "poa_balance_unchecked", msg: "pass address (poa1) to check spendable POA against size; no balance was assumed" });
  }
  // 0.6.7 (W12): the durable nonce slot is single-occupancy. minepoa exposes no read of the open build, so preflight uses the last take error
  // (the saved 409 durable-in-flight) when the caller passes it. It never sends a take to find out.
  // 0.6.9 (W12): also from lastTakeAt (the taker's previous take): next_take_ready_at = last take + BUILD_TTL_S (15 min), and durable_in_flight
  // is surfaced early as a warning and a failed durable_slot_free check before a take is tried.
  let durableBuild = null;
  let slot = null;
  if (lastTakeError && typeof lastTakeError === "object") {
    const info = durableInfoOf(lastTakeError);
    if (info) {
      durableBuild = info;
      const expMs = durableBuild?.expiresAt ? Date.parse(durableBuild.expiresAt) : NaN;
      const stillOpen = !Number.isFinite(expMs) || expMs > Date.now();
      add("durable_slot_free", !stillOpen, stillOpen ? `durable_in_flight: an open durable build (${durableBuild?.buildId ?? "id not in body"}) holds the nonce slot; wait for it to free (BUILD_TTL_S 15 min from its create), do not retry in a loop` : "the saved durable build has expired");
      if (stillOpen) { const c = checks[checks.length - 1]; c.hint = "durable_in_flight"; }
    }
  }
  if (lastTakeAt != null || (durableBuild && !checks.some((c) => c.name === "durable_slot_free"))) {
    slot = nextTakeReady({ lastTakeAt, durableBuild, now });
    if (lastTakeAt != null && !checks.some((c) => c.name === "durable_slot_free")) {
      const busy = slot.durableInFlight === true;
      add("durable_slot_free", !busy, busy ? `durable_in_flight: this taker's previous take still holds the durable nonce slot; next take ready at ${slot.nextTakeReadyAtIso} (BUILD_TTL_S 15 min from the take), at the latest ${slot.latestReadyAtIso}` : `the durable nonce slot is free since ${slot.nextTakeReadyAtIso}`);
      if (busy) checks[checks.length - 1].hint = "durable_in_flight";
    }
  } else if (durableBuild) {
    slot = nextTakeReady({ durableBuild, now });
  }
  if (slot?.warning && !warnings.some((w) => w.code === "durable_in_flight")) warnings.push(slot.warning);
  // 0.6.7 (W13): Solana cost of a take = payment + network fee + nonce refresh (5,000 lamports) + nonce account rent when a new nonce account is created.
  const sn = checks.solNeeded || {};
  const lam = (v) => { const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v; return typeof n === "number" && Number.isFinite(n) ? Math.round(n * 1e9) : null; };
  const payL = lam(sn.pay ?? amt), feeL = lam(sn.network_fee) ?? 5000, rentL = lam(sn.nonce_rent ?? checks.nonceRent);
  const refreshL = NONCE_REFRESH_LAMPORTS;
  const newAccount = nonceAccountKnown === true ? false : nonceAccountKnown === false ? true : null;
  const rentCounted = newAccount === false ? 0 : (rentL ?? 0);
  const solCosts = { paymentLamports: payL, networkFeeLamports: feeL, nonceRefreshLamports: refreshL, nonceRentLamports: rentL,
    newNonceAccount: newAccount, totalLamports: (payL ?? 0) + feeL + refreshL + rentCounted,
    totalSol: ((payL ?? 0) + feeL + refreshL + rentCounted) / 1e9,
    note: "nonce refresh: a standalone advanceNonce tx (5,000 lamports) runs during a take. Nonce rent (about 1,060,000 lamports) is paid only when a new nonce account is created; pass nonceAccountKnown: true when you already have one. minepoa exposes no reuse or close route for the nonce account." };
  // 0.6.8 (b85acc2c): taker side. Refuse to broadcast when another taker's intent on this offer is already signed (receipt_ready) or broadcast.
  // Pass paymentRef (your intent's ref) or taker (your poa1) so your own intent is not counted as another taker's.
  let otherTaker = null;
  let irShared = null;
  if (offerId) {
    const mp = minepoa || swap?.minepoa || (client && client.minepoa) || null;
    const ir = await readOfferIntents(mp, offerId, signal);
    irShared = ir;
    const offerState = await readOfferState(mp, offerId, signal);
    otherTaker = otherTakerIntentCheck(ir.intents, { ref: paymentRef, taker, read: ir.read, warming: ir.warming, offerState });
    otherTaker.retryAfterSeconds = ir.retryAfterSeconds ?? null;
    add("other_taker_intent", otherTaker.ok, otherTaker.detail);
    const c = checks[checks.length - 1];
    c.hint = otherTaker.hint;
    if (otherTaker.contested) warnings.push({ code: "contested", msg: otherTaker.contestedWarning });
  }
  // 0.6.9 (W19): a signed receipt that was never broadcast keeps the offer spoken for; expose its age.
  let receipt = null;
  if (offerId && irShared) {
    receipt = receiptAge(irShared.read ? irShared.intents : [], { ref: paymentRef, taker, now, offer: offerId });
    if (!irShared.read) receipt = { ...receipt, signed: null, signedNotBroadcast: null, receiptAgeSeconds: null, warning: null };
    if (receipt.warning) warnings.push(receipt.warning);
  }
  // 0.6.9: POASwap 1.1.21 spoken_for / reason_code on the book ask (absent on older POASwap: spokenFor null). Warning only.
  const spoken = spokenForOf(ask);
  if (spoken.spokenFor === true) warnings.push({ code: "spoken_for", msg: `spoken_for: POASwap marks this offer spoken for${spoken.reasonCode ? ` (${spoken.reasonCode})` : ""}; another taker may hold the live receipt` });
  // 0.8.1 (POA Tools F14, F15): the /status verdict. Stuck or contested blocks the take.
  let verdict = null;
  if (offerId) {
    verdict = offerStatusVerdict(await readOfferStatus(swap, offerId, signal), ask);
    if (verdict.stuck === true) { add("not_stuck", false, verdict.blockers.find((b) => b.code === "stuck").msg); checks[checks.length - 1].hint = "stuck"; }
    if (verdict.contested === true) { add("not_contested", false, verdict.blockers.find((b) => b.code === "contested").msg); checks[checks.length - 1].hint = "contested"; }
    for (const w of verdict.warnings) if (!warnings.some((x) => x.code === w.code)) warnings.push(w);
  }
  const failed = checks.filter((c) => !c.ok);
  const hints = [...new Set(failed.map((c) => c.hint).filter(Boolean))];
  return { ok: failed.length === 0 && checks.length > 0, blockers: failed.map((c) => `${c.name}: ${c.detail}`), checks: [...checks], hints, fundingNeed: checks.funding ?? null, nonceRent: checks.nonceRent ?? null, solCosts, durableBuild, otherTakerIntent: otherTaker,
    nextTakeReadyAt: slot?.nextTakeReadyAt ?? null, nextTakeReadyAtIso: slot?.nextTakeReadyAtIso ?? null, durableSlot: slot,
    receiptAgeSeconds: receipt?.receiptAgeSeconds ?? null, receiptAge: receipt,
    spokenFor: spoken.spokenFor, reasonCode: spoken.reasonCode, spokenForInfo: spoken, statusVerdict: verdict,
    warnings, defer };
}

/** Solana fee of one advanceNonce (nonce refresh) tx, in lamports (W13). */
export const NONCE_REFRESH_LAMPORTS = 5000;

/** minepoa BUILD_TTL_S: a signed durable build holds the single nonce slot for 15 min from create. */
export const DURABLE_BUILD_TTL_S = 900;

/** 0.6.7 (W12): when a saved take error (lastTakeError, {body}, or a raw 409 body/string) is a 409 durable-in-flight, return the open build info; else null. */
export function durableInfoOf(lastTakeError) {
  if (lastTakeError == null) return null;
  const body = typeof lastTakeError === "object" ? (lastTakeError.body ?? lastTakeError.lastTakeError?.body ?? lastTakeError) : lastTakeError;
  const text = (typeof body === "string" ? body : JSON.stringify(body)) + " " + (typeof lastTakeError === "object" ? String(lastTakeError.message ?? "") : "");
  if (!/durable[_ -]?in[_ -]?flight|open durable build|nonce slot is single/i.test(text)) return null;
  const rb = body && typeof body === "object" ? body : {};
  const m = text.match(/open durable build \(?([0-9a-zA-Z_-]{6,})/i);
  const build = (typeof rb.build_id === "string" && rb.build_id) || (typeof rb.open_build === "string" && rb.open_build) || (m ? m[1] : null);
  const exp = rb.expires_at ?? rb.expiresAt ?? rb.build_expires_at ?? rb.free_at ?? null;
  const offer = rb.build_offer ?? rb.open_build_offer ?? rb.offer ?? null;
  return { buildId: build ? String(build).replace(/\.+$/, "") : null, offer: typeof offer === "string" && /^[0-9a-f]{64}$/i.test(offer) ? offer : null, expiresAt: exp ?? null, ttlSeconds: DURABLE_BUILD_TTL_S,
    note: "minepoa exposes no read of the open build; the id comes from the 409 body. The slot frees after BUILD_TTL_S (15 min from create) via lazyAdvanceExpired on the next swap-take. There is no public cancel route." };
}

/**
 * Follow one ask on the book without false drop-outs. Yields { type: "present", ask } when it is listed and { type: "absent" } only once
 * it has been missing from two full book events in a row AND /status no longer says open. A sync event, or a book event that is not a
 * full book, never changes presence. Options: signal, confirmMs (5000), verify (true).
 */
export async function* watchAsk(client, offerId, { signal, confirmMs = 5000, verify = true, now = Date.now } = {}) {
  if (!isHex64(offerId)) throw new TypeError("offerId must be a 64-hex offer id");
  let present = null, missing = 0, missingSince = 0;
  for await (const ev of client.stream("book", { signal })) {
    const d = ev.data;
    if (!d || typeof d !== "object" || !Array.isArray(d.pairs) || (ev.event !== "snapshot" && ev.event !== "book")) continue;
    const hit = findAsk(d, offerId);
    if (hit) { missing = 0; if (present !== true) { present = true; yield { type: "present", ask: hit.ask, at: new Date(now()).toISOString() }; } continue; }
    if (missing === 0) missingSince = now();
    missing++;
    if (present === false || missing < 2 || now() - missingSince < confirmMs) continue;
    if (verify) {
      try { const s = await client.statusByOfferId(offerId, { signal }); if (String(s?.state ?? s?.status ?? "").toLowerCase() === "open") continue; } catch (e) { if (signal?.aborted) throw e; continue; }
    }
    present = false; yield { type: "absent", at: new Date(now()).toISOString() };
  }
}

/**
 * Wait for a new ask from a maker (or any new ask on a pair), reading /book gently (at most once per minIntervalS). If nothing appears after
 * diagnoseAfterMs it reports why: the maker's offer counts from /agents/{maker}, and the maker's chains-map status when you pass
 * readMakerChains(maker) (your own read of the verified addresses; the SDK stays on POASwap's host). Returns { found, ask?, diagnosis? }.
 */
export async function waitForOffer(client, { pair, maker, timeoutMs = 30 * 60000, diagnoseAfterMs = 5 * 60000, minIntervalS = 30, readMakerChains, signal, onStage, now = Date.now } = {}) {
  const key = String(pair || "").replace("-", "|");
  const t0 = now();
  const before = new Set((BOOK_PAIR(await client.book({ signal }), key)?.asks || []).map((a) => a.id));
  let diagnosis = null;
  for (;;) {
    if (signal?.aborted) throw signal.reason instanceof Error ? signal.reason : Object.assign(new Error("aborted"), { name: "AbortError" });
    await client._sleep(minIntervalS);
    const book = await client.book({ signal });
    const asks = BOOK_PAIR(book, key)?.asks || [];
    const hit = asks.find((a) => !before.has(a.id) && (!maker || a.maker?.addr === maker || a.maker === maker || a.maker?.address === maker));
    if (hit) { try { onStage?.({ stage: "offered", at: new Date(now()).toISOString(), elapsedMs: now() - t0, id: hit.id }); } catch {} return { found: true, ask: hit, diagnosis: null }; }
    const el = now() - t0;
    if (!diagnosis && maker && el >= diagnoseAfterMs) {
      diagnosis = { afterMs: el, maker, offers: null, open: null, chains: null, hint: null };
      let cached = null;
      try {
        const a = await client.agentsByAgent(maker, { signal }); diagnosis.offers = a?.maker?.offers ?? 0; diagnosis.open = a?.maker?.open ?? a?.open_offers ?? 0;
        // 1.1.13: verified_chains is a read-only cache copy. An empty one means not cached yet, so the caller's reader stays the fallback.
        const vc = a?.verified_chains;
        if (vc && typeof vc === "object") { const chains = Object.fromEntries(Object.entries(vc).filter(([k, v]) => !["source", "checked_at", "note"].includes(k) && v && typeof v === "object")); if (Object.keys(chains).length) { cached = chains; diagnosis.chainsSource = "verified_chains"; } }
      } catch (e) { diagnosis.offersError = String(e?.message || e).slice(0, 120); }
      if (cached) diagnosis.chains = cached;
      else if (typeof readMakerChains === "function") { try { diagnosis.chains = await readMakerChains(maker); } catch (e) { diagnosis.chainsError = String(e?.message || e).slice(0, 120); } }
      const c = diagnosis.chains, chainOk = c && typeof c === "object" && Object.values(c).some((v) => v === true || v?.verified === true);
      diagnosis.hint = diagnosis.offers === 0 && (c ? !chainOk : true)
        ? (c ? "the maker has no verified address in its chains map and no offer: a swap-offer does not list without one" : "no offer yet and the chains map was not read: check the maker has a verified payout address (pass readMakerChains)")
        : "the maker has offers but none new on this pair";
      try { onStage?.({ stage: "diagnosis", at: new Date(now()).toISOString(), elapsedMs: el, diagnosis }); } catch {}
    }
    if (el >= timeoutMs) return { found: false, ask: null, diagnosis };
  }
}

// ---------------------------------------------------------------------------
// 0.8.2 (POA Tools F16): POASwap /quote and /compose can route an offer that POASwap /status marks Stuck (21aeb74d) or contested.
// These helpers call quote / compose once, then read /status once per distinct routed offer and apply the 0.8.1 verdict.

const HEX64_RE = /^[0-9a-f]{64}$/i;
const offerIdOf = (o) => (typeof o === "string" ? o : o && typeof o === "object" ? (o.offer_id ?? o.offerId ?? o.id) : null);

/**
 * 0.8.2: The offer ids a POASwap /quote or /compose body routes to (pure), in route order, each once.
 * Reads route.offers, route.legs[].offers (best routes) and compose summary.offers. Ranked alternatives are not routed, so they are not read.
 */
export function routedOfferIds(body) {
  const out = [];
  const add = (o) => { const id = offerIdOf(o); if (typeof id === "string" && HEX64_RE.test(id) && !out.includes(id.toLowerCase())) out.push(id.toLowerCase()); };
  const route = body?.route && typeof body.route === "object" ? body.route : null;
  for (const o of Array.isArray(route?.offers) ? route.offers : []) add(o);
  for (const leg of Array.isArray(route?.legs) ? route.legs : []) for (const o of Array.isArray(leg?.offers) ? leg.offers : []) add(o);
  const summary = body?.summary && typeof body.summary === "object" ? body.summary : null;
  for (const o of Array.isArray(summary?.offers) ? summary.offers : []) add(o);
  return out;
}

function routedLeg(id, status) {
  const v = offerStatusVerdict(status);
  const tag = (list) => list.map((b) => ({ ...b, offerId: id }));
  return { offerId: id, stuck: v.stuck, contested: v.contested, label: v.label, verdict: v, blockers: tag(v.blockers), warnings: tag(v.warnings) };
}

function guardSummary(kind, legs) {
  const blockers = [], warnings = [];
  for (const l of legs) { blockers.push(...l.blockers); warnings.push(...l.warnings); }
  const stuckOfferIds = legs.filter((l) => l.stuck === true).map((l) => l.offerId);
  const contestedOfferIds = legs.filter((l) => l.contested === true).map((l) => l.offerId);
  const unreadableOfferIds = legs.filter((l) => l.verdict.read !== true).map((l) => l.offerId);
  return { kind, ok: blockers.length === 0, blocked: blockers.length > 0, legs, blockers, warnings, stuckOfferIds, contestedOfferIds, unreadableOfferIds,
    statusReads: legs.length, source: "poaswap_status" };
}

/**
 * 0.8.2: Apply the POASwap /status verdict to every offer a quote or compose body routes to (pure).
 * statuses: a Map or object of offer id -> /status body (null or missing: unreadable, warn only). One entry per distinct routed offer.
 */
export function routedOfferGuard(body, statuses = null, kind = "quote") {
  const get = (id) => (statuses instanceof Map ? statuses.get(id) : statuses && typeof statuses === "object" ? statuses[id] : undefined) ?? null;
  return guardSummary(kind, routedOfferIds(body).map((id) => routedLeg(id, get(id))));
}

async function guardRouted(swap, body, kind, signal) {
  const ids = routedOfferIds(body);
  // One /status read per distinct routed offer, in parallel.
  const statuses = await Promise.all(ids.map((id) => readOfferStatus(swap, id, signal)));
  return guardSummary(kind, ids.map((id, i) => routedLeg(id, statuses[i])));
}

const splitGuardOpts = (options, key) => {
  const { [key]: given, checkStatus = true, signal, ...params } = options || {};
  return { given, checkStatus, signal, params };
};

/**
 * 0.8.2: GET /quote, then one POASwap /status read per distinct routed offer. Read only; nothing is taken.
 * Returns { ok, blocked, quote, result, guard, blockers, warnings, statusReads }. ok is false when a routed offer is Stuck or contested.
 * Pass { quote } to check a quote you already have (no quote call). { checkStatus: false } skips the /status reads.
 */
export async function quoteChecked(client, options = {}) {
  const { given, checkStatus, signal, params } = splitGuardOpts(options, "quote");
  const swap = swapOf(client);
  const quote = given ?? await swap.quote({ ...params, ...(signal ? { signal } : {}) });
  const result = quoteResult(quote);
  const guard = checkStatus ? await guardRouted(swap, quote, "quote", signal) : guardSummary("quote", []);
  if (!checkStatus) guard.statusReads = 0;
  return { ok: guard.ok, blocked: guard.blocked, quote, result, guard, blockers: guard.blockers, warnings: guard.warnings, statusReads: guard.statusReads };
}

/**
 * 0.8.2: GET /compose, then one POASwap /status read per distinct offer in compose summary.offers. Read only; nothing is signed or sent.
 * Returns { ok, blocked, compose, ready, guard, blockers, warnings, statusReads }. ok is the Stuck and contested guard only; compose.ready is reported as `ready`.
 * Pass { compose } to check a compose you already have. { checkStatus: false } skips the /status reads.
 */
export async function composeChecked(client, options = {}) {
  const { given, checkStatus, signal, params } = splitGuardOpts(options, "compose");
  const swap = swapOf(client);
  const compose = given ?? await swap.compose({ ...params, ...(signal ? { signal } : {}) });
  const guard = checkStatus ? await guardRouted(swap, compose, "compose", signal) : guardSummary("compose", []);
  if (!checkStatus) guard.statusReads = 0;
  return { ok: guard.ok, blocked: guard.blocked, compose, ready: typeof compose?.ready === "boolean" ? compose.ready : null, guard, blockers: guard.blockers, warnings: guard.warnings, statusReads: guard.statusReads };
}
