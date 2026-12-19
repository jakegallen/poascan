// S5 (spec jakegallen/poascan#323): wallet-take stash helpers so a buyer who signed a payment and then closed the tab can finish
// the swap from any device with the same wallet, read My Swaps / pending-take status, and cancel a pending take.
// Unsigned only and noncustodial: nothing here signs, holds a key, or creates a payment. buildTakeStash packages the buyer's OWN
// already-signed payment bytes (payment_b64) into an unsigned request; the methods on SwapClient only read status and post/delete.
// Feature detected: the stash routes live behind POASwap's POASWAP_TAKE_FINISH flag, so a NotFound means they are off on that host.
// These wrap POASwap /api/v1/take/stash (the SwapClient base already carries /api/v1). Browser safe: no node: imports.
//   const req = buildTakeStash({ offer, taker, ref, paymentB64, intent }); // pure, no network
//   const r = await client.swap.stashTake({ offer, taker, ref, paymentB64, intent }); // r.status === "waiting_seller"
//   const s = await client.swap.takeStashStatus(ref);  // My Swaps / pending status for one take
//   await client.swap.cancelTakeStash(ref);            // item 25

/** The POASwap path of the wallet-take stash, relative to the /api/v1 base: /take/stash. */
export const TAKE_STASH_PATH = "/take/stash";
/** The states a stashed take moves through: waiting_seller, receipt_ready, broadcast, claim_ready, filled, expired, revoked. */
export const TAKE_STASH_STATES = Object.freeze(["waiting_seller", "receipt_ready", "broadcast", "claim_ready", "filled", "expired", "revoked"]);
/** The stash states that end a take: filled (done), expired and revoked (ended without a fill). */
export const TAKE_STASH_TERMINAL = Object.freeze(["filled", "expired", "revoked"]);

const OFFER_RE = /^[0-9a-f]{64}$/i;
const B64_RE = /^[A-Za-z0-9+/]+={0,2}$/;
const TERMINAL = new Set(TAKE_STASH_TERMINAL);

function str(v, name) {
  if (typeof v !== "string" || !v.trim()) throw new TypeError(`${name} is required`);
  return v.trim();
}
function count(v) {
  if (typeof v !== "number" || !Number.isInteger(v) || v < 0) return null;
  return v;
}

/** true when a stash status is terminal (filled, expired or revoked); false for any live or unknown state. */
export function isStashTerminal(status) {
  return TERMINAL.has(status);
}

/** Build the unsigned POST for stashing a wallet take (item 19a). PURE: no network, nothing signed, no key held.
 *  payment_b64 is the buyer's OWN already-signed Solana SOL payment; this only packages it. offer is the 64-hex offer id, taker the
 *  buyer's poa1 account, ref the take reference that must match the signed bytes, intent the intent the payment settles.
 *  Returns { method, path, body } to hand to your transport or to client.swap.stashTake. */
export function buildTakeStash({ offer, taker, ref, paymentB64, intent } = {}) {
  const o = str(offer, "offer");
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const t = str(taker, "taker");
  const r = str(ref, "ref");
  const p = str(paymentB64, "paymentB64");
  if (!B64_RE.test(p)) throw new TypeError("paymentB64 must be base64; this helper never signs, pass the wallet's own signed bytes");
  const body = { offer: o, taker: t, ref: r, payment_b64: p };
  if (intent !== undefined && intent !== null) body.intent = typeof intent === "string" ? str(intent, "intent") : intent;
  return { method: "POST", path: TAKE_STASH_PATH, body };
}

/** Normalize a stash reply (from POST /take/stash or GET /take/stash/{ref}): { ref, status, holdUntil, expiresTs, terminal, raw }.
 *  status is one of TAKE_STASH_STATES or null when the body carries one this SDK does not know; holdUntil and expiresTs are unix
 *  seconds or null. Status only: a stash reply never carries a payment, receipt body or key. */
export function parseTakeStash(body) {
  const d = body && typeof body === "object" ? body : {};
  const status = TAKE_STASH_STATES.includes(d.status) ? d.status : null;
  return {
    ref: typeof d.ref === "string" && d.ref ? d.ref : null,
    status,
    holdUntil: count(d.hold_until),
    expiresTs: count(d.expires_ts),
    terminal: status !== null && isStashTerminal(status),
    raw: d,
  };
}

/** S5: the normalized reply for a stash call on a POASwap where POASWAP_TAKE_FINISH is off (the /take/stash route is absent from the
 *  live spec): the same shape as a stash reply with unsupported true, so callers branch on reply.unsupported without a thrown NotFound. */
export function unsupportedStash(ref) {
  return { ref: typeof ref === "string" && ref ? ref : null, status: null, holdUntil: null, expiresTs: null, terminal: false, unsupported: true, raw: {} };
}

// S10 item 2 (spec jakegallen/poascan#323): a stashed take is an orders row, so its CANCEL is the orders revoke, not a DELETE of
// /take/stash. Revoke returns an UNSIGNED nonce advance that the caller's OWN wallet signs; the SDK never signs, holds a key, or
// retries a write. A stash ref IS its orders ref (the payment signature, confirmed by POASwap), so the same ref goes straight to the
// orders routes. The routes sit behind POASwap's POASWAP_ORDERS flag and need a poaswap-orders-auth-v1 session (item 3); when the flag
// is off they answer 404 and the helpers report unsupported. A revoke only works in a checked, registered or receipt_ready order; paying
// and any later state answer 409 too_late because the payment may already be on chain.

/** The POASwap orders base, relative to the /api/v1 base: /orders. A stash ref (the payment signature) is its orders ref. */
export const ORDERS_PATH = "/orders";
/** The order states where a revoke still works; paying and any later state answer 409 too_late (the payment may be on chain). */
export const ORDERS_REVOKABLE_STATES = Object.freeze(["checked", "registered", "receipt_ready"]);

function nonceAdvanceOf(d) {
  for (const k of ["nonce_advance", "nonceAdvance", "tx", "unsigned_tx", "advance"]) {
    const v = d[k];
    if ((typeof v === "string" && v) || (v && typeof v === "object")) return v;
  }
  return null;
}

/** S10: normalize POST /orders/{ref}/revoke: { ref, order, nonce_advance, raw }. nonce_advance is the UNSIGNED transaction the caller's
 *  OWN wallet signs and then sends with submitTakeStashCancel; the SDK never signs it. order is the server's order field as sent (object
 *  or state string), passed through untouched; raw keeps the whole body. A revoke reply never carries a key or a payment. */
export function parseOrdersRevoke(body) {
  const d = body && typeof body === "object" ? body : {};
  return { ref: typeof d.ref === "string" && d.ref ? d.ref : null, order: d.order ?? null, nonce_advance: nonceAdvanceOf(d), raw: d };
}

/** S10: normalize POST /orders/{ref}/revoke/submit (the wallet's already-signed advance): { ref, order, raw }. No further tx: the revoke
 *  is final once the signed advance lands. */
export function parseOrdersRevokeSubmit(body) {
  const d = body && typeof body === "object" ? body : {};
  return { ref: typeof d.ref === "string" && d.ref ? d.ref : null, order: d.order ?? null, raw: d };
}

/** S10: the normalized reply for a cancel on a POASwap where POASWAP_ORDERS is off (no /orders/{ref}/revoke in the live spec): the
 *  revoke shape with unsupported true, so callers branch on reply.unsupported without a thrown NotFound. */
export function unsupportedRevoke(ref) {
  return { ref: typeof ref === "string" && ref ? ref : null, order: null, nonce_advance: null, unsupported: true, raw: {} };
}

/** S10: the unsupported reply for the revoke submit (no nonce_advance leg): { ref, order, unsupported, raw }. */
export function unsupportedRevokeSubmit(ref) {
  return { ref: typeof ref === "string" && ref ? ref : null, order: null, unsupported: true, raw: {} };
}
