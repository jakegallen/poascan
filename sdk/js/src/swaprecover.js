// WS30 item 4 (WS26 items 2 and 3, spec jakegallen/poascan#323): recovery readers that never let the SDK sign a second payment.
//   item 2: a placeholder swap-fill / swap-cancel body (for example { epoch: null } with no offer) is re-read from minepoa
//           GET /api/explorer/tx/<id>, bounded and cached; a final swap-cancel reads cancelled, never expired-by-guess.
//   item 3: before re-signing a take that hung past settling, read GET /api/swap-v2-intents/<offer> (and the stored take:<offer>
//           record); if this taker already holds an intent or a fill, adopt it and never sign a second payment.
// PURE helpers do no I/O; the one client helper reads minepoa once (bounded) and caches. The SDK never signs or broadcasts. Browser safe.

import { readV2IntentList } from "./swapintent.js";

const isObj = (x) => x && typeof x === "object" && !Array.isArray(x);
const lc = (v) => (typeof v === "string" ? v.trim().toLowerCase() : "");
const str = (v) => (typeof v === "string" ? v.trim() : "");

/**
 * True when a swap-fill / swap-cancel tx body is a placeholder with no real content: not an object, or an { epoch: null } (or
 * epoch-absent) body with no offer id, state, kind or cancelled/filled signal. A placeholder must be re-read from the explorer. PURE.
 */
export function swapTxPlaceholder(body) {
  if (!isObj(body)) return true;
  const hasOffer = !!(str(body.offer) || str(body.offer_id));
  const hasState = !!(lc(body.state) || lc(body.kind) || lc(body.type) || body.cancelled === true || body.filled === true || body.refunded === true);
  const epochMissing = body.epoch === null || body.epoch === undefined;
  return epochMissing && !hasOffer && !hasState;
}

/**
 * Normalize a swap-fill / swap-cancel tx body. Returns { kind, state, offer, epoch, placeholder, final }. A swap-cancel reads state
 * "cancelled" (never "expired" by guess); a swap-fill reads "filled". An unrecognized body is state null (unknown), never expired. PURE.
 */
export function readSwapTx(body) {
  const r = isObj(body) ? body : {};
  const kind = lc(r.kind || r.type) || null;
  const offer = str(r.offer) || str(r.offer_id) || null;
  const epoch = Number.isFinite(r.epoch) ? r.epoch : null;
  let state = lc(r.state) || null;
  if (!state) {
    if (r.cancelled === true || (kind && kind.includes("cancel"))) state = "cancelled";
    else if (r.filled === true || (kind && kind.includes("fill"))) state = "filled";
    else if (r.refunded === true) state = "refunded";
  }
  const final = r.final === true || ["cancelled", "filled", "refunded"].includes(state || "");
  return { kind, state, offer, epoch, placeholder: swapTxPlaceholder(r), final };
}

/**
 * WS26 item 2: resolve a placeholder swap-fill / swap-cancel body. When the body is NOT a placeholder, returns readSwapTx(body) with
 * resolved:false. When it IS a placeholder, reads minepoa GET /api/explorer/tx/<id> once (bounded), caches it in `cache` by id, and
 * returns the resolved reading. A failed or missing explorer read leaves state unknown (never expired-by-guess). Never throws.
 * Returns readSwapTx(...) plus { resolved, cached, unreadable }.
 */
export async function resolveSwapTx(minepoa, id, body, { cache = {}, signal } = {}) {
  const read = readSwapTx(body);
  if (!read.placeholder) return { ...read, resolved: false, cached: false, unreadable: false };
  const key = str(id);
  if (key && cache[key]) return { ...readSwapTx(cache[key]), resolved: true, cached: true, unreadable: false };
  let fetched = null;
  try { if (key && minepoa && typeof minepoa.read === "function") fetched = await minepoa.read(`/api/explorer/tx/${encodeURIComponent(key)}`, { signal }); }
  catch (e) { if (signal?.aborted) throw e; fetched = null; }
  if (isObj(fetched)) { if (key) cache[key] = fetched; return { ...readSwapTx(fetched), resolved: true, cached: false, unreadable: false }; }
  return { ...read, resolved: false, cached: false, unreadable: true };
}

/**
 * WS26 item 3: decide whether a hung take may be re-signed, or whether this taker already holds an intent or a fill to adopt. PURE: no
 * network; pass the GET /api/swap-v2-intents/<offer> reply and the stored take:<offer> record you already read. Rules:
 *   - a stored fill (fillTxid / fill) or a stored ref that matches an active intent row => adopt, never re-sign.
 *   - an active intent row by this taker => adopt, never re-sign.
 *   - an active intent row by ANOTHER taker and nothing of ours => do not re-sign (spoken for by someone else).
 *   - no active intent and nothing stored => safe to re-sign (nothing was paid).
 * Returns { adopt, resign, reason, ref, state, byYou }.
 */
export function v2HungTakeRecovery({ intentList, stored, taker } = {}) {
  const list = readV2IntentList(intentList);
  const me = str(taker);
  const st = isObj(stored) ? stored : {};
  const storedRef = str(st.ref || st.paymentRef || st.payment_ref);
  const storedFill = str(st.fillTxid || st.fill_txid) || (st.fill != null);

  if (storedFill) return { adopt: true, resign: false, reason: "a fill is already stored for this take: adopt it, never sign a second payment", ref: storedRef || null, state: "fill_stored", byYou: true };

  const mineRow = me ? list.rows.find((r) => r.active && str(r.taker) === me) : null;
  if (mineRow) return { adopt: true, resign: false, reason: "this taker already holds an active intent for the offer: adopt it, never re-sign", ref: mineRow.ref || storedRef || null, state: mineRow.state, byYou: true };

  const refRow = storedRef ? list.rows.find((r) => r.active && str(r.ref) === storedRef) : null;
  if (refRow) return { adopt: true, resign: false, reason: "an active intent matches the stored take ref: adopt it, never re-sign", ref: storedRef, state: refRow.state, byYou: true };

  if (list.activeCount > 0) return { adopt: false, resign: false, reason: "an active intent is held by another taker: do not re-sign", ref: null, state: "spoken_for", byYou: false };

  return { adopt: false, resign: true, reason: "no active intent and nothing stored: nothing was paid, a re-sign is safe", ref: null, state: "free", byYou: false };
}
