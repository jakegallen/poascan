// WS30 items 3 and 4 (spec jakegallen/poascan#323): pure request builders and reply readers for the POASwap public Swap v2 take
// routes and the 1% POASwap SOL fee flow. Noncustodial and keyless: every builder returns an UNSIGNED request for the caller's own
// wallet to sign and send; this SDK never signs, never holds a key, never broadcasts and never opens a socket here. Browser safe.
//
// Live contract (POASwap main f2deeb3, read Dec 24):
//   POST /api/wallet/v2/check   { offer, taker }                 -> { offer:{...}, chain, fee, method, fee_after_take, never }
//   POST /api/wallet/v2/payment { offer, chain?, ref? }          -> { sent, chain, offer, never }
//   POST /api/v1/v2/take        { offer, signed_tx, payer?, chain? } (Idempotency-Key) -> { ok, ref, state, idempotent_replay? }
//   POST /api/v1/v2/self-custody { fill } (Idempotency-Key)      -> { ok, ref, state }  (feature-detected; 404 today -> use minepoa)
//   POST /api/wallet/v2/fee      { offer, payer, chain?, ref? }  -> solana { fee, lamports, tx, send, never } | evm { fee, tx, send }
//   POST /api/wallet/v2/fee-check{ offer, payer, txid, chain? }  -> { state, chain, offer }
// All /api/wallet/v2/* routes answer 404 not_found unless ?wallet=live is on the request while POASWAP_WALLET_LIVE is off.

import { V2_INTENT } from "./swapintent.js";
import { paymentLandedMark } from "./flow.js";

// An Idempotency-Key: 1 to 128 of letters, digits and . _ : - (same rule as MCP and the other take builders).
const IDEMPOTENCY_KEY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const OFFER_RE = /^[0-9a-f]{64}$/i;
const POA1_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
// A key/seed/secret/signed-payment field name is never accepted on a request (defence in depth; these builders carry no key anyway).
const KEYLIKE_RE = /(priv|secret|seed|mnemonic|passphrase|phrase|wif|keypair|signing_?key|private)/i;
// The public fee memo prefix. A v2 fee tx memo must start with this and then name the offer.
const V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:";
const WALLET_V2 = Object.freeze({ check: "/api/wallet/v2/check", payment: "/api/wallet/v2/payment", fee: "/api/wallet/v2/fee", feeCheck: "/api/wallet/v2/fee-check" });
const TAKE_V2 = Object.freeze({ hostedTake: "/api/v1/v2/take", selfCustody: "/api/v1/v2/self-custody" });
const EVM_CHAINS = new Set(["ethereum", "base"]);

const str = (v) => (typeof v === "string" ? v.trim() : "");
const isObj = (x) => x && typeof x === "object" && !Array.isArray(x);
const asBool = (v) => (v === true ? true : v === false ? false : null);
// Append ?wallet=live while the wallet switch is off (the default); callers drop it with walletLive:false once the switch is on.
function withWalletLive(path, walletLive) {
  return walletLive === false ? path : `${path}?wallet=live`;
}
function noKeylike(rest, where) {
  for (const k of Object.keys(rest || {})) {
    if (KEYLIKE_RE.test(k)) throw new TypeError(`${k} is not allowed on a ${where} request: it is keyless and the SDK never carries a key, seed or secret`);
  }
}

// ----- WS35 item 3: the combined market-maker quote read -----

/**
 * WS35 item 3: build GET /api/v1/swaps/quote, the POAScan-hosted combined market-maker read. PURE: no network, no keys.
 * Returns { method, path, headers, query }. query carries only the parameters supplied, in a stable order
 * (maker, addr, limit, asset), so the URL both SDKs build is identical. Validation mirrors the server: maker and addr
 * must be poa1 addresses, limit an integer 1..50, asset one of SOL or ETH; a bad value throws with the server's message.
 * An omitted parameter is left off. The reply is { as_of, commit, status, market, open_offers, maker_offers?,
 * address_balance? }; this helper only shapes the request.
 */
export function buildSwapsQuote({ maker, addr, limit, asset } = {}) {
  const q = {};
  if (maker !== undefined && maker !== null) {
    const m = str(maker);
    if (!POA1_RE.test(m)) throw new TypeError("maker must be a poa1 address");
    q.maker = m;
  }
  if (addr !== undefined && addr !== null) {
    const a = str(addr);
    if (!POA1_RE.test(a)) throw new TypeError("addr must be a poa1 address");
    q.addr = a;
  }
  if (limit !== undefined && limit !== null) {
    if (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > 50) throw new TypeError("limit must be an integer 1..50");
    q.limit = String(limit);
  }
  if (asset !== undefined && asset !== null) {
    const s = (typeof asset === "string" ? asset.trim().toUpperCase() : "");
    if (s !== "SOL" && s !== "ETH") throw new TypeError("asset must be SOL or ETH");
    q.asset = s;
  }
  const order = ["maker", "addr", "limit", "asset"].filter((k) => k in q);
  let path = "/api/v1/swaps/quote";
  if (order.length) path += "?" + order.map((k) => `${k}=${q[k]}`).join("&");
  const query = {};
  for (const k of order) query[k] = q[k];
  return { method: "GET", path, headers: {}, query };
}

// ----- item 3: take builders and readers -----

/**
 * Build POST /api/wallet/v2/check { offer, taker } (adds ?wallet=live by default). Reads the offer terms a taker needs before signing.
 * PURE: no network, no keys. Returns { method, path, headers, body }. Throws on a bad offer id.
 */
export function buildV2WalletCheck({ offer, taker, walletLive = true } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const t = str(taker);
  if (!t) throw new TypeError("taker is required");
  return { method: "POST", path: withWalletLive(WALLET_V2.check, walletLive), headers: {}, body: { offer: o, taker: t } };
}

/**
 * Read a POST /api/wallet/v2/check reply. 200 returns the offer terms; a 404 not_found is the gated wallet route (pass ?wallet=live),
 * not a missing offer. PURE, never throws. Returns { ok, gated, offer, chain, fee, method, feeAfterTake, never, code }.
 */
export function readV2WalletCheck(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) {
    return { ok: false, gated: true, offer: null, chain: null, fee: null, method: null, feeAfterTake: null, never: r.never ?? null, code: code || "not_found" };
  }
  const offer = isObj(r.offer) ? r.offer : null;
  return { ok: !!offer, gated: false, offer, chain: str(r.chain) || null, fee: r.fee ?? null, method: str(r.method) || null, feeAfterTake: asBool(r.fee_after_take), never: r.never ?? null, code };
}

/**
 * Build POST /api/wallet/v2/payment { offer, chain?, ref? } (adds ?wallet=live by default). The node broadcasts the self-custody
 * payment; this only shapes the request. PURE. Returns { method, path, headers, body }.
 */
export function buildV2Payment({ offer, chain, ref, walletLive = true } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const body = { offer: o };
  if (chain !== undefined && chain !== null) body.chain = str(chain);
  if (ref !== undefined && ref !== null) body.ref = str(ref);
  return { method: "POST", path: withWalletLive(WALLET_V2.payment, walletLive), headers: {}, body };
}

/** Read a POST /api/wallet/v2/payment reply. Returns { ok, sent, chain, offer, gated, never }. sent:true is the server's own answer
 *  that the main payment went out (counts toward the fee unlock). A 404 not_found is the gated wallet route. PURE, never throws. */
export function readV2Payment(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ok: false, sent: null, chain: null, offer: null, gated: true, never: r.never ?? null };
  return { ok: true, sent: asBool(r.sent), chain: str(r.chain) || null, offer: str(r.offer) || null, gated: false, never: r.never ?? null };
}

/**
 * Build POST /api/v1/v2/take { offer, signed_tx, payer?, chain? } with an Idempotency-Key header (1 to 128 of letters, digits, . _ : -).
 * signed_tx is the caller's OWN already-signed payment; the SDK neither signs nor inspects it for a key. PURE. Returns { method, path,
 * headers, body }. Throws on a bad offer id or idempotency key, or a key-shaped extra field.
 */
export function buildV2Take({ offer, signedTx, payer, chain, idempotencyKey, ...rest } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  noKeylike(rest, "take");
  const sx = typeof signedTx === "string" ? signedTx : "";
  if (!sx) throw new TypeError("signedTx (your own signed payment bytes) is required");
  const key = str(idempotencyKey);
  if (!IDEMPOTENCY_KEY_RE.test(key)) throw new TypeError("idempotencyKey must be 1 to 128 of letters, digits and . _ : -");
  const body = { offer: o, signed_tx: sx };
  if (payer !== undefined && payer !== null) body.payer = str(payer);
  if (chain !== undefined && chain !== null) body.chain = str(chain);
  return { method: "POST", path: TAKE_V2.hostedTake, headers: { "Idempotency-Key": key }, body };
}

/** Read a POST /api/v1/v2/take reply. Returns { ok, ref, state, idempotentReplay, paid, gated, code }. state is reserved, broadcast or
 *  landed; paid is true only on broadcast or landed. idempotent_replay marks a replay of the same take, which is never a second
 *  payment. PURE, never throws. */
export function readV2Take(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ok: false, ref: null, state: null, idempotentReplay: false, paid: false, gated: true, code: code || "not_found" };
  const state = str(r.state).toLowerCase() || null;
  return { ok: r.ok === true, ref: str(r.ref) || null, state, idempotentReplay: asBool(r.idempotent_replay) === true, paid: state === "broadcast" || state === "landed", gated: false, code };
}

/**
 * Build the POASwap self-custody proxy request, POST /api/v1/v2/self-custody { fill } with an Idempotency-Key. This route is feature
 * detected: a 404 not_found / unknown API route means it is unsupported and the caller falls back to minepoa POST /api/swap-v2-intent
 * with the SAME signed fill (never re-signed). The builder returns the proxy request AND the pre-built minepoa fallback request, both
 * carrying the same fill, so the fallback needs no re-sign. PURE. Returns { method, path, headers, body, fallback }.
 */
export function buildV2SelfCustodyTake({ fill, idempotencyKey } = {}) {
  if (fill === undefined || fill === null) throw new TypeError("fill (your own signed swap-fill v2) is required");
  const key = str(idempotencyKey);
  if (key && !IDEMPOTENCY_KEY_RE.test(key)) throw new TypeError("idempotencyKey must be 1 to 128 of letters, digits and . _ : -");
  const headers = key ? { "Idempotency-Key": key } : {};
  // the minepoa fallback carries the SAME fill: the default self-custody path when the POASwap proxy is unsupported (no re-sign).
  const fallback = { method: "POST", path: V2_INTENT.selfCustodyPath, body: { fill } };
  return { method: "POST", path: TAKE_V2.selfCustody, headers, body: { fill }, fallback };
}

/**
 * Read a POASwap self-custody proxy reply. A 404 not_found / unknown API route (or a GET that 404s today) means the proxy is
 * unsupported: useFallback is true and fallback is the minepoa POST /api/swap-v2-intent request with the same fill (no re-sign). A 200
 * returns { ok, ref, state }. Pass the builder's fallback (or a fill) so useFallback carries a ready request. PURE, never throws.
 * Returns { supported, useFallback, ok, ref, state, fallback, code }.
 */
export function readV2SelfCustodyTake(reply, { status, fallback, fill } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const fb = fallback || (fill !== undefined && fill !== null ? { method: "POST", path: V2_INTENT.selfCustodyPath, body: { fill } } : null);
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) {
    return { supported: false, useFallback: true, ok: false, ref: null, state: null, fallback: fb, code: code || "not_found" };
  }
  const state = str(r.state).toLowerCase() || null;
  return { supported: true, useFallback: false, ok: r.ok === true, ref: str(r.ref) || null, state, fallback: null, code };
}

// ----- item 5: explorer and swap row fields -----

const V2_STATE_LABELS = Object.freeze(["Settling", "Released", "Refunded", "Filled", "Cancelled", "Expired"]);

/**
 * Read the WS30 item 5 v2 explorer / swap row fields. PURE. Surfaces fee_bp_basis ("offer" | "params"), taker_credit, state_label
 * (Settling | Released | Refunded | Filled | Cancelled | Expired), release_mode, node_state and chains_as_of / chains_age_s. Reads
 * Cancelled and Expired as distinct. A missing fee_bp_basis is unknown (feeBpBasisKnown:false), NOT an error: it is absent on open rows
 * and refunded dead fills, and WS29 (#408) adds it to Settling rows. Returns a normalized object; never throws.
 */
export function v2SwapRowFields(row) {
  const r = isObj(row) ? row : {};
  const has = (k) => Object.prototype.hasOwnProperty.call(r, k);
  const rawBasis = r.fee_bp_basis;
  const feeBpBasis = rawBasis === "offer" || rawBasis === "params" ? rawBasis : null;
  const feeBpBasisKnown = feeBpBasis !== null;                 // a missing fee_bp_basis is unknown, not an error
  const stateLabel = V2_STATE_LABELS.includes(r.state_label) ? r.state_label : null;
  const offerState = str(r.offer_state).toLowerCase();
  const labelLc = stateLabel ? stateLabel.toLowerCase() : "";
  const cancelled = offerState === "cancelled" || labelLc === "cancelled";
  const expired = offerState === "expired_locked" || offerState === "expired_unlisted" || labelLc === "expired";
  const chainsAgeS = Number.isFinite(r.chains_age_s) ? r.chains_age_s : null;
  return {
    feeBpBasis, feeBpBasisKnown,
    takerCredit: r.taker_credit ?? r.takerCredit ?? null,
    stateLabel,
    releaseMode: str(r.release_mode) || null,
    nodeState: str(r.node_state) || null,
    chainsAsOf: has("chains_as_of") ? r.chains_as_of : null,
    chainsAgeS,
    cancelled, expired,
  };
}

// ----- item 4: the 1% POASwap SOL fee flow -----

/**
 * Build POST /api/wallet/v2/fee { offer, payer, chain?, ref? } (adds ?wallet=live by default). The reply carries an UNSIGNED fee tx for
 * the caller's own wallet; the SDK signs and sends nothing. Build a fee request ONLY after the main payment was actually sent: gate the
 * call with v2FeeUnlock. PURE. Returns { method, path, headers, body }. Throws on a bad offer id or a key-shaped field.
 */
export function buildV2Fee({ offer, payer, chain, ref, walletLive = true, ...rest } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  noKeylike(rest, "fee");
  const p = str(payer);
  if (!p) throw new TypeError("payer (the paying wallet) is required");
  const body = { offer: o, payer: p };
  if (chain !== undefined && chain !== null) body.chain = str(chain);
  if (ref !== undefined && ref !== null) body.ref = str(ref);
  return { method: "POST", path: withWalletLive(WALLET_V2.fee, walletLive), headers: {}, body };
}

/**
 * Read a POST /api/wallet/v2/fee reply. The SDK returns the UNSIGNED tx and never signs or sends. Cases:
 *   200 solana -> { ok, feeDue:true, chain:"solana", offer, fee, lamports, tx, send, vault, never }
 *   200 evm    -> { ok, feeDue:true, chain:"ethereum"|"base", offer, fee, tx, send, vault, never }
 *   409 fee_paid  -> { ok, feeDue:false, paid:true, recovered:true } (idempotent already-paid: never build another fee tx)
 *   409 not_taken -> { feeDue:false, notTaken:true } (no fee due now)
 *   409 bad_chain -> { ok:false, badChain:true, stop:true }
 *   503 warming   -> { warming:true, retryAfterSeconds } (retry later, bounded; never build a fee another way)
 *   404 not_found -> { gated:true } (wallet route gated: pass ?wallet=live; NOT "offer missing")
 * The fee vault is read from the reply (tx.to on EVM, or left null on Solana where it lives inside the unsigned tx), never hardcoded.
 * PURE, never throws.
 */
export function readV2Fee(reply, { status, retryAfterHeader } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const base = { ok: false, feeDue: null, paid: false, recovered: false, notTaken: false, badChain: false, warming: false, gated: false, retryAfterSeconds: null, chain: null, offer: str(r.offer) || null, fee: r.fee ?? null, lamports: null, tx: null, send: null, vault: null, never: r.never ?? null, code };
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ...base, gated: true, feeDue: null };
  if (code === "fee_paid") return { ...base, ok: true, feeDue: false, paid: true, recovered: true };
  if (code === "not_taken") return { ...base, feeDue: false, notTaken: true };
  if (code === "bad_chain") return { ...base, badChain: true, stop: true };
  if (r.warming === true || code === "busy" || code === "offer_unreadable" || httpStatus === 503) {
    const ra = Number.isFinite(r.retry_after_seconds) ? r.retry_after_seconds : (Number.isFinite(retryAfterHeader) ? retryAfterHeader : null);
    return { ...base, warming: true, retryAfterSeconds: ra };
  }
  const chain = str(r.chain).toLowerCase() || null;
  const lamports = typeof r.lamports === "number" || typeof r.lamports === "string" ? r.lamports : null;
  const vault = EVM_CHAINS.has(chain) && isObj(r.tx) ? (str(r.tx.to) || null) : null;
  return { ...base, ok: !!r.tx || r.fee != null, feeDue: true, chain, fee: r.fee ?? null, lamports, tx: r.tx ?? null, send: str(r.send) || null, vault };
}

/**
 * Check that a decoded Solana fee-tx memo starts with poaswap-fee:v2: and names this offer. Pass the decoded memo STRING (the caller
 * decodes the bytes; this never signs or decodes a tx) and the offer id. Returns { ok, reason }. Refuses a memo that names another
 * offer, has no prefix, or is empty. PURE.
 */
export function verifyV2FeeMemo(memo, offer) {
  const m = typeof memo === "string" ? memo.trim() : "";
  const o = str(offer);
  if (!m) return { ok: false, reason: "no memo on the fee tx" };
  if (!m.startsWith(V2_FEE_MEMO_PREFIX)) return { ok: false, reason: `fee memo must start with ${V2_FEE_MEMO_PREFIX}` };
  const named = m.slice(V2_FEE_MEMO_PREFIX.length).trim();
  if (!o) return { ok: false, reason: "no offer id to check the memo against" };
  if (named !== o) return { ok: false, reason: `fee memo names ${named || "no offer"}, not this offer ${o}` };
  return { ok: true, reason: null };
}

/**
 * Build POST /api/wallet/v2/fee-check { offer, payer, txid, chain? } (adds ?wallet=live by default). PURE. Returns { method, path,
 * headers, body }. Throws on a bad offer id or a missing txid.
 */
export function buildV2FeeCheck({ offer, payer, txid, chain, walletLive = true } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const p = str(payer);
  if (!p) throw new TypeError("payer is required");
  const t = str(txid);
  if (!t) throw new TypeError("txid (the fee tx you sent) is required");
  const body = { offer: o, payer: p, txid: t };
  if (chain !== undefined && chain !== null) body.chain = str(chain);
  return { method: "POST", path: withWalletLive(WALLET_V2.feeCheck, walletLive), headers: {}, body };
}

/**
 * Read a POST /api/wallet/v2/fee-check reply. Returns { ok, state, paid, pending, unpaid, reused, badChain, stop, gated, chain, offer, code }.
 * state paid is done; pending keeps polling gently; failed, short and missing report unpaid; 409 tx_reused stops; 409 bad_chain stops.
 * PURE, never throws.
 */
export function readV2FeeCheck(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const base = { ok: false, state: null, paid: false, pending: false, unpaid: false, reused: false, badChain: false, stop: false, gated: false, chain: str(r.chain) || null, offer: str(r.offer) || null, code };
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ...base, gated: true };
  if (code === "tx_reused") return { ...base, reused: true, stop: true };
  if (code === "bad_chain") return { ...base, badChain: true, stop: true };
  const state = str(r.state).toLowerCase() || null;
  const paid = state === "paid";
  const pending = state === "pending";
  const unpaid = state === "failed" || state === "short" || state === "missing";
  return { ...base, ok: true, state, paid, pending, unpaid };
}

/**
 * WS26 item 1 as revised by the #274 addendum: decide whether it is safe to build a fee request, i.e. whether the MAIN payment was
 * actually sent. PURE: no network. It never reads a chain itself; pass the evidence you already read. Unlock only on a real
 * payment-sent signal, and always refuse a dead offer. Returns { unlock, basis, reason }.
 *
 * evidence fields (all optional, pass what you have):
 *   offerState     "open" | "reserved" | "held" | "filled" | "expired" | "cancelled" | "refunded" | "void" | ...
 *   paymentLanded  the raw payment_landed value (read by the strict rule: only true/1/"1"/landed-marker counts)
 *   intentState    "reserved" | "broadcast" | "landed" | "filled" | null (a reserved intent alone does NOT unlock)
 *   paymentSent    the /api/wallet/v2/payment answer's sent flag (true may count)
 *   takeRef        the result of reading the take-ref tx: { readable, successful, paidTo, paidAmount, isFeeTx } (null when none)
 *   want           { to, amount } the offer's want; a take ref unlocks only when it paid want.to the wanted amount
 */
export function v2FeeUnlock(evidence = {}) {
  const ev = isObj(evidence) ? evidence : {};
  const offerState = str(ev.offerState).toLowerCase();
  const DEAD = ["expired", "cancelled", "canceled", "refunded", "void"];
  if (DEAD.includes(offerState)) return { unlock: false, basis: "offer_dead", reason: `offer is ${offerState}: no fee is ever due, refuse` };

  const landed = paymentLandedMark(ev.paymentLanded) === true;
  const intentState = str(ev.intentState || (isObj(ev.intent) ? ev.intent.state : "")).toLowerCase();
  const intentSent = ["broadcast", "landed", "filled"].includes(intentState);
  const offerSent = ["filled", "held", "payment_held"].includes(offerState);
  const paymentSent = ev.paymentSent === true;

  let takeRefOk = false, takeRefReason = null;
  if (ev.takeRef !== undefined && ev.takeRef !== null) {
    const tr = ev.takeRef;
    if (!isObj(tr)) takeRefReason = "take ref is not a readable record";
    else if (tr.readable === false) takeRefReason = "the take-ref tx cannot be read: fail closed, treat as not paid";
    else if (tr.isFeeTx === true) takeRefReason = "the referenced signature is the fee tx itself, not the payment";
    else if (tr.successful !== true) takeRefReason = "the take-ref tx is not a successful payment";
    else {
      const want = isObj(ev.want) ? ev.want : null;
      if (!want || !str(want.to) || want.amount === undefined || want.amount === null) takeRefReason = "no want.to / want.amount to confirm the take-ref tx paid this offer";
      else if (str(tr.paidTo) !== str(want.to)) takeRefReason = "the take-ref tx paid a different address, not this offer's want.to";
      else if (String(tr.paidAmount) !== String(want.amount)) takeRefReason = "the take-ref tx paid a different amount than this offer's want";
      else takeRefOk = true;
    }
  }

  if (landed) return { unlock: true, basis: "payment_landed", reason: "payment_landed is a real landed signal" };
  if (intentSent) return { unlock: true, basis: "intent", reason: `an intent for this offer is ${intentState}` };
  if (offerSent) return { unlock: true, basis: "offer_state", reason: `the offer is ${offerState}` };
  if (paymentSent) return { unlock: true, basis: "payment_sent", reason: "/api/wallet/v2/payment reported sent:true" };
  if (takeRefOk) return { unlock: true, basis: "take_ref", reason: "a successful take-ref tx paid this offer's want.to the wanted amount" };

  const reason = takeRefReason || (offerState === "open" ? "the offer is open: no payment has been sent" : intentState === "reserved" ? "the intent is only reserved: no payment has been sent" : "no payment-sent signal: refuse until the main payment lands");
  return { unlock: false, basis: "no_payment_sent", reason };
}
