// S5 (spec jakegallen/poascan#323, POASwap items 15 and 20): build an UNSIGNED, idempotent Quick Buy prepare request and
// normalize its reply, including the concurrent-buy payment slots. Keyless and noncustodial: nothing here signs, holds a key,
// creates a payment, or carries an amount. The offer's listed amount is the only amount POASwap prices, so a prepare takes just
// the offer id and the buyer's two public addresses; the wallet signs the unsigned transactions the prepare returns.
// Feature detected: the idempotent prepare lives behind POASwap's POASWAP_QUICK_BUY_PREP (item 15) and the second payment slot
// behind POASWAP_TAKE_SLOTS (item 20), so a host without them answers 404 and the client reads unsupported instead of throwing.
// Wraps POASwap POST /buy/prepare (the item 15 alias of /api/wallet/take/prep; the SwapClient base already carries /api/v1).
// UNVERIFIED until the backend lands: that the deployed POASwap exposes the /buy/prepare alias (vs only /api/wallet/take/prep),
// and the exact reply field names below. Confirm against minepoa and the live openapi before relying on it.
//   const req = buildBuyPrepare({ offer, taker, payer, idempotencyKey }); // pure, no network, nothing signed
//   const r = await client.swap.prepareBuy({ offer, taker, payer, idempotencyKey }); // r.txs are unsigned; your wallet signs them
//   const slots = r.slots;                                   // item 20: [{ slot, address, ready, busy_ref }]
//   const refused = prepareRefused(err);                     // on a throw: { code: "slots_full", busyUntil, retryAfterS } or null

import { SWAP_FEE_BP } from "./market.js";

/** The POASwap path of the idempotent Quick Buy prepare, relative to the /api/v1 base: /buy/prepare (item 15 alias of /api/wallet/take/prep). */
export const BUY_PREPARE_PATH = "/buy/prepare";
/** The unsigned transaction kinds a prepare returns, in sign order: setup (one-time nonce account, only when it does not exist) then payment. */
export const PREPARE_TX_KINDS = Object.freeze(["setup", "payment"]);
/** The refusal codes a prepare reuses from /api/wallet/take/prep: the offer is not open, it is about to expire, the pair is unsupported,
 *  swaps are paused, both payment slots are busy, or the caller is rate limited. */
export const PREPARE_REFUSAL_CODES = Object.freeze(["not_open", "expiring", "unsupported", "paused", "slots_full", "rate_limited"]);

// An Idempotency-Key as MCP documents it: 1 to 128 of letters, digits and . _ : - . The same key with the same body returns the
// same reply bytes and the same nonce slot within 10 minutes; the same key with a different body is refused 409 idempotency_conflict.
const IDEMPOTENCY_KEY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const OFFER_RE = /^[0-9a-f]{64}$/i;
// The buyer's poa1 taker account.
const TAKER_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
// The buyer's paying public address: a Solana base58 pubkey (no 0, O, I or l).
const PAYER_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
// A field that names an amount: the prepare never accepts one, the listed amount is the only amount.
const AMOUNT_RE = /amount|lamports|poa$|qty|quantity|size|total/i;
// A field that looks like a key, seed, secret or a signed payment: the prepare is unsigned and keyless, so it is refused outright.
const KEYLIKE_RE = /key|seed|secret|mnemonic|passphrase|private|signature|signed|payment/i;

function str(v, name) {
  if (typeof v !== "string" || !v.trim()) throw new TypeError(`${name} is required`);
  return v.trim();
}
// Keep a money value as the server's string (or stringify a plain integer/bigint), else null. Never returns a float.
const money = (v) => {
  if (v === null || v === undefined) return null;
  if (typeof v === "string") return v;
  if (typeof v === "bigint") return v.toString();
  if (typeof v === "number" && Number.isInteger(v)) return String(v);
  return v === v ? String(v) : null;
};
const flag = (v) => v === true;
const intOrNull = (v) => (typeof v === "number" && Number.isInteger(v) && v >= 0 ? v : null);

/** Build the unsigned POST for an idempotent Quick Buy prepare (items 15 and 20). PURE: no network, nothing signed, no key held, no
 *  amount carried. offer is the 64-hex offer id; taker is the buyer's poa1 account; payer is the buyer's base58 paying pubkey.
 *  idempotencyKey (optional) travels in the Idempotency-Key header, never the URL or body, so a retry never builds a second payment.
 *  slot (optional, item 20) asks for a specific payment slot. Any amount, key, seed, secret or signed-payment field is refused.
 *  Returns { method, path, headers, body } to hand to your transport or to client.swap.prepareBuy. */
export function buildBuyPrepare({ offer, taker, payer, idempotencyKey, slot, ...rest } = {}) {
  const o = str(offer, "offer");
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const t = str(taker, "taker");
  if (!TAKER_RE.test(t)) throw new TypeError("taker must be a poa1 account");
  const p = str(payer, "payer");
  if (!PAYER_RE.test(p)) throw new TypeError("payer must be a base58 Solana pubkey");
  for (const k of Object.keys(rest)) {
    if (AMOUNT_RE.test(k)) throw new TypeError(`${k} is not allowed: a prepare never takes an amount, the offer's listed amount is the only amount`);
    if (KEYLIKE_RE.test(k)) throw new TypeError(`${k} is not allowed: a prepare is unsigned and keyless, never pass a key, seed, secret or signed payment`);
    throw new TypeError(`${k} is not a prepare field: pass only offer, taker, payer, idempotencyKey and slot`);
  }
  const body = { offer: o, taker: t, payer: p };
  if (slot !== undefined && slot !== null) {
    if (!Number.isInteger(slot) || slot < 0) throw new TypeError("slot must be a non-negative integer");
    body.slot = slot;
  }
  const headers = {};
  if (idempotencyKey !== undefined && idempotencyKey !== null) {
    const key = str(idempotencyKey, "idempotencyKey");
    if (!IDEMPOTENCY_KEY_RE.test(key)) throw new TypeError("idempotencyKey must be 1 to 128 of letters, digits and . _ : -");
    headers["Idempotency-Key"] = key;
  }
  return { method: "POST", path: BUY_PREPARE_PATH, headers, body };
}

/** One payment slot (item 20) normalized: { slot, address, ready, busy_ref }. address is the nonce account's public address; ready is
 *  whether its one-time setup is done; busy_ref is the take holding it, or null when free. No key, never a float. */
function parseSlot(s) {
  const d = s && typeof s === "object" ? s : {};
  return { slot: intOrNull(d.slot), address: typeof d.address === "string" ? d.address : null, ready: flag(d.ready), busy_ref: typeof d.busy_ref === "string" && d.busy_ref ? d.busy_ref : null };
}

/** One unsigned transaction to sign (item 15): { kind, tx }. kind is "setup" or "payment" (or null when the host sends one this SDK does
 *  not know); tx is the opaque unsigned transaction the wallet signs, passed through untouched and never signed here. */
function parseTx(x) {
  const d = x && typeof x === "object" ? x : {};
  return { kind: PREPARE_TX_KINDS.includes(d.kind) ? d.kind : null, tx: d.tx ?? null };
}

/** Normalize a Quick Buy prepare reply (items 15 and 20). Every money field stays a Decimal/integer string through money(), never a
 *  float. txs are the unsigned transactions to sign in order, [{ kind, tx }]; the 1% fee is the server's solfee.leg, charged once and
 *  surfaced here, never added again; slots carries the item 20 payment slots. A prepare reply holds no key and no signed payment. */
export function parseBuyPrepare(reply) {
  const d = reply && typeof reply === "object" ? reply : {};
  const offer = d.offer && typeof d.offer === "object" ? d.offer : null;
  const fee = d.fee && typeof d.fee === "object" ? d.fee : {};
  const txs = Array.isArray(d.txs) ? d.txs.filter((x) => x && typeof x === "object").map(parseTx) : [];
  const slots = Array.isArray(d.slots) ? d.slots.filter((x) => x && typeof x === "object").map(parseSlot) : [];
  return {
    prepare_id: d.prepare_id ?? null,
    offer: offer ? {
      offer_id: offer.offer_id ?? offer.id ?? null,
      poa: money(offer.poa),
      pay: money(offer.pay),
      pay_atomic: money(offer.pay_atomic),
      price_per_1m_poa: money(offer.price_per_1m_poa),
      asset: offer.asset ?? null,
      chain: offer.chain ?? null,
      expires_ts: offer.expires_ts ?? null,
    } : null,
    lamports: money(d.lamports),
    // The 1% swap fee leg POASwap set and applied once, server-side; the SDK only surfaces it. bp defaults to the anchored 100.
    fee: { bp: fee.bp ?? SWAP_FEE_BP, lamports: money(fee.lamports), poa: money(fee.poa), applied: fee.applied ?? null, paid_by: fee.paid_by ?? null },
    total_lamports: money(d.total_lamports),
    txs,
    nonce: d.nonce ?? null,
    expires_at: d.expires_at ?? null,
    slot: intOrNull(d.slot),
    slots,
    flow: d.flow ?? null,
    never: d.never ?? null,
    raw: d,
  };
}

/** The normalized reply for a prepare on a POASwap where POASWAP_QUICK_BUY_PREP is off (no /buy/prepare in the live spec): the same
 *  shape with unsupported true, so callers branch on reply.unsupported without a thrown NotFound. */
export function unsupportedBuyPrepare() {
  return { prepare_id: null, offer: null, lamports: null, fee: { bp: SWAP_FEE_BP, lamports: null, poa: null, applied: null, paid_by: null }, total_lamports: null, txs: [], nonce: null, expires_at: null, slot: null, slots: [], flow: null, never: null, unsupported: true, raw: {} };
}

/** Read a prepare refusal off a thrown PoascanError (or its body). Returns { code, busyUntil, retryAfterS, raw } when the throw is a
 *  known prepare refusal (PREPARE_REFUSAL_CODES), else null. busyUntil is the earliest free time for slots_full (unix seconds); retryAfterS
 *  is the wait for rate_limited. PURE: reads only, no network. Use it to branch Quick Buy on slots_full without parsing messages. */
export function prepareRefused(error) {
  const body = error && typeof error === "object" && error.body && typeof error.body === "object" ? error.body
    : error && typeof error === "object" ? error : {};
  const code = typeof (error && error.code) === "string" ? error.code : typeof body.code === "string" ? body.code : null;
  if (!code || !PREPARE_REFUSAL_CODES.includes(code)) return null;
  const retryAfterS = typeof (error && error.retryAfter) === "number" ? error.retryAfter : intOrNull(body.retry_after_s);
  return { code, busyUntil: intOrNull(body.busy_until), retryAfterS: retryAfterS ?? null, raw: body };
}
