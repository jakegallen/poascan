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

import { V2_INTENT, validateV2SignedFill, v2IntentStatusPath } from "./swapintent.js";
import { paymentLandedMark } from "./flow.js";
import { expectedV2FeeLamports, checkV2BundledFeeShape } from "./swappay.js";
import { base58Decode, buildUnsignedTx } from "./selfcustody.js";
import { SwapValidationError } from "./errors.js";

// An Idempotency-Key: 1 to 128 of letters, digits and . _ : - (same rule as MCP and the other take builders).
const IDEMPOTENCY_KEY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const OFFER_RE = /^[0-9a-f]{64}$/i;
const POA1_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
// A key/seed/secret/signed-payment field name is never accepted on a request (defence in depth; these builders carry no key anyway).
const KEYLIKE_RE = /(priv|secret|seed|mnemonic|passphrase|phrase|wif|keypair|signing_?key|private)/i;
// The public fee memo prefix. A v2 fee tx memo must start with this and then name the offer.
const V2_FEE_MEMO_PREFIX = "poaswap-fee:v2:";
const WALLET_V2 = Object.freeze({ check: "/api/wallet/v2/check", payment: "/api/wallet/v2/payment", fee: "/api/wallet/v2/fee", feeCheck: "/api/wallet/v2/fee-check" });
const PREPARE_TAKE_PATH = "/api/wallet/v2/prepare-take";   // WS35 Addendum 2: POASwap prepare-take
const MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr";   // the SPL Memo program id named by the POASwap #56 bundled-fee contract
const SYSTEM_PROGRAM_ID = "11111111111111111111111111111111";   // the Solana System Program id: the from/to transfer owner
const PUBKEY_LEN = 32;
const SIG_LEN = 64;   // one zeroed signature placeholder leads the wire tx; the wallet fills it after signing
const FEE_CHECK_ROUTE = "POST /api/wallet/v2/fee-check";
const TAKE_V2 = Object.freeze({ hostedTake: "/api/v1/v2/take", selfCustody: "/api/v1/v2/self-custody" });
const EVM_CHAINS = new Set(["ethereum", "base"]);

const str = (v) => (typeof v === "string" ? v.trim() : "");
const isObj = (x) => x && typeof x === "object" && !Array.isArray(x);
const asBool = (v) => (v === true ? true : v === false ? false : null);
const INT = (v) => typeof v === "number" && Number.isInteger(v);
// Append ?wallet=live while the wallet switch is off (the default); callers drop it with walletLive:false once the switch is on.
function withWalletLive(path, walletLive) {
  return walletLive === false ? path : `${path}?wallet=live`;
}
function noKeylike(rest, where) {
  for (const k of Object.keys(rest || {})) {
    if (KEYLIKE_RE.test(k)) throw new TypeError(`${k} is not allowed on a ${where} request: it is keyless and the SDK never carries a key, seed or secret`);
  }
}

// WS39 Round 19: a self-custody take must carry a FULLY SIGNED fill envelope the node can verify, not the bare
// { type, offer, v, proof } shape the old README built. Validate with validateV2SignedFill and, by default, throw a clear
// error naming the missing envelope fields (NEVER the fill, proof.raw or sig values) and pointing at buildV2FillEnvelope.
// allowUnsigned opts out for a caller that knowingly sends a bare fill (documented as not accepted by the node).
// WS39 Round 19 round-2 (addendum 1 item 2): a key-like field name ANYWHERE in the fill (a nested proof.seed and the like) is
// refused before any request leaves, even under allowUnsignedEnvelope. Names only: the value is never read, logged or echoed.
// Mirror of the module-local scan in swapintent.js (kept internal so it is not re-exported onto the public SDK surface).
const FILL_KEYLIKE_RE = /(key|seed|priv|secret|mnemonic|password)/i;
const PUBLIC_KEY_RE = /pub(?:lic)?[_-]?key/i;
function scanFillForKeylike(value) {
  if (Array.isArray(value)) {
    for (const v of value) { const hit = scanFillForKeylike(v); if (hit) return hit; }
    return null;
  }
  if (value && typeof value === "object") {
    for (const k of Object.keys(value)) {
      if (FILL_KEYLIKE_RE.test(k) && !PUBLIC_KEY_RE.test(k)) return k;
      const hit = scanFillForKeylike(value[k]);
      if (hit) return hit;
    }
  }
  return null;
}
function assertNoKeylikeFill(fill, where) {
  const hit = scanFillForKeylike(fill);
  if (hit) throw new TypeError(`${where}: a key-like field name "${hit}" is not allowed anywhere in the fill; the SDK never carries a key, seed or secret`);
}

function assertSignedFill(fill, allowUnsigned, where) {
  if (allowUnsigned === true) return;
  const v = validateV2SignedFill(fill);
  if (v.ok) return;
  const named = v.issues.map((i) => i.msg).join("; ");
  throw new SwapValidationError(
    `${where}: the fill is not a signed self-custody envelope the node will accept. Build and sign it with buildV2FillEnvelope (type swap-fill, v 2, from, nonce, parents, ts, cid, sig) then signTx, or pass allowUnsignedEnvelope to send a bare fill knowingly. Missing or invalid: ${named}`,
    { issues: v.issues },
  );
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
 * Build POST /api/v1/v2/take with an Idempotency-Key header (1 to 128 of letters, digits, . _ : -).
 *
 * WS39 Round 19: two modes.
 *   - No fill (the 0.10.5 hosted body, BYTE-IDENTICAL): { offer, signed_tx, payer?, chain? }. signed_tx is the caller's OWN
 *     already-signed payment and stays REQUIRED. A hosted caller that attaches its own bearer header keeps working unchanged.
 *   - With fill (self-custody on this route, Round 18 on): { offer, fill, signed_tx?, payer?, chain? }. The signed fill is the
 *     node's authentication; POASwap forwards { fill } to minepoa's public intent. The fill is validated with validateV2SignedFill
 *     (throws by default, naming the missing envelope fields; opt out with allowUnsignedEnvelope for a knowingly bare fill),
 *     fill.offer must equal offer (case-insensitive hex), and when signedTx is also given fill.proof.raw must equal signedTx.
 *
 * The SDK neither signs nor inspects signed_tx / the fill for a key. PURE. Returns { method, path, headers, body }. Throws on a bad
 * offer id or idempotency key, a key-shaped extra field, a missing signed_tx without a fill, an unsigned fill, or an offer / raw
 * mismatch. The fill, proof.raw and signed_tx are never placed in an error message.
 */
export function buildV2Take({ offer, signedTx, fill, payer, chain, idempotencyKey, allowUnsignedEnvelope = false, ...rest } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  noKeylike(rest, "take");
  const sx = typeof signedTx === "string" ? signedTx : "";
  const hasFill = fill !== undefined && fill !== null;
  if (!hasFill && !sx) throw new TypeError("signedTx (your own signed payment bytes) is required");
  const key = str(idempotencyKey);
  if (!IDEMPOTENCY_KEY_RE.test(key)) throw new TypeError("idempotencyKey must be 1 to 128 of letters, digits and . _ : -");
  let body;
  if (hasFill) {
    assertNoKeylikeFill(fill, "buildV2Take");
    assertSignedFill(fill, allowUnsignedEnvelope, "buildV2Take");
    const fillOffer = isObj(fill) ? str(fill.offer) : "";
    if (fillOffer.toLowerCase() !== o.toLowerCase()) throw new TypeError("fill.offer must equal offer");
    if (sx) {
      const raw = isObj(fill.proof) ? fill.proof.raw : undefined;
      if (raw !== sx) throw new TypeError("when signedTx is given with a fill, fill.proof.raw must equal signedTx");
    }
    body = { offer: o, fill };
    if (sx) body.signed_tx = sx;
  } else {
    body = { offer: o, signed_tx: sx };
  }
  if (payer !== undefined && payer !== null) body.payer = str(payer);
  if (chain !== undefined && chain !== null) body.chain = str(chain);
  return { method: "POST", path: TAKE_V2.hostedTake, headers: { "Idempotency-Key": key }, body };
}

/**
 * Read a POST /api/v1/v2/take reply (WS39 Round 19). Returns
 * { ok, ref, state, idempotentReplay, paid, gated, sent, selfCustodyRequired, retryAfter, code, guidance }. state is reserved,
 * broadcast or landed; paid is true only on broadcast or landed. idempotent_replay marks a replay of the same take, which is never a
 * second payment. sent is the reply's own sent flag (else null); selfCustodyRequired is true on 401 self_custody_required (nothing was
 * sent, attach the signed fill and submit once on this one route, never the other route or the minepoa fallback). guidance maps the live error codes: 401 self_custody_required, 400
 * bad_fill, node_auth_required, 503 precheck_unavailable / book_unconfirmed / v2_unconfirmed each say nothing was sent; 502, 504 and a
 * timeout say the outcome is unknown, read the intent and offer state, never resend. The guidance NEVER advises an automatic resend.
 * PURE, never throws. The raw fill and signed_tx are never read or echoed.
 */
export function readV2Take(reply, { status, retryAfterHeader } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const sent = asBool(r.sent);
  const retryAfter = Number.isFinite(r.retry_after) ? r.retry_after : (Number.isFinite(retryAfterHeader) ? retryAfterHeader : null);
  const base = { ok: false, ref: null, state: null, idempotentReplay: false, paid: false, gated: false, sent, selfCustodyRequired: false, retryAfter, code, guidance: null };
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) {
    return { ...base, gated: true, code: code || "not_found", guidance: "the wallet route is gated: pass ?wallet=live (this is not a missing offer)" };
  }
  const state = str(r.state).toLowerCase() || null;
  const paid = state === "broadcast" || state === "landed";
  const selfCustodyRequired = code === "self_custody_required";
  const unknownOutcome = httpStatus === 502 || httpStatus === 504 || code === "upstream" || code === "node_timeout" || r.timeout === true;
  let guidance;
  if (selfCustodyRequired) guidance = "self_custody_required: nothing was sent. Attach the signed fill (buildV2FillEnvelope + signTx) and submit once. Pick ONE route and never retry the same offer on the other route or the minepoa fallback.";
  else if (code === "bad_fill") guidance = "bad_fill: nothing was sent. Rebuild and re-sign the fill envelope (fill.offer must equal offer; with a signed_tx, fill.proof.raw must equal it), then submit once.";
  else if (code === "node_auth_required") guidance = "node_auth_required: nothing was sent. The node needs the caller's signed fill or hosted bearer; attach one and submit once.";
  else if (code === "precheck_unavailable" || code === "book_unconfirmed" || code === "v2_unconfirmed") guidance = `${code}: nothing was sent. The node could not confirm yet; wait and submit once later, never resend blind.`;
  else if (unknownOutcome) guidance = "outcome unknown: read the intent (GET /api/swap-v2-intents/<offer>) and the offer state before doing anything else, never resend.";
  else if (r.ok === true) guidance = paid ? "the payment is out: poll the intent to settlement, never re-sign." : "reserved: the payment broadcasts through the intent path, poll it.";
  else guidance = base.guidance;
  return { ...base, ok: r.ok === true, ref: str(r.ref) || null, state, idempotentReplay: asBool(r.idempotent_replay) === true, paid, selfCustodyRequired, guidance };
}

/**
 * WS39 Round 19: build the signed swap-fill v2 envelope for a self-custody take, a thin async wrapper over buildUnsignedTx. The node
 * verifies the fill against { from, nonce, parents, ts, cid, sig }, so the bare { type, offer, v, proof } shape the old README built is
 * rejected. Pass the minepoa client plus { offer, from, proof: { chain, ref, raw }, nonce?, cid?, ts? }; the wrapper reads the next
 * nonce (GET /api/nonce/<from>) and chain id (GET /api/params) unless they are passed, and returns the buildUnsignedTx result UNCHANGED
 * ({ ok, unsigned, signingText, signingBytes, from, nonce, cid, submit, ... }, or { ok:false, reason } when a read fails) for the
 * caller's OWN signer hook (signTx, which returns { status, signed }). This NEVER signs and NEVER holds a key. The one difference from
 * buildUnsignedTx: the submit.path hint points at the POASwap self-custody route (/api/v1/v2/self-custody) for this wrapper, since the
 * signed envelope is submitted there (or via buildV2SelfCustodyTake). proof.raw is never logged.
 */
export async function buildV2FillEnvelope(minepoa, { offer, from, proof, nonce, cid, ts } = {}) {
  const p = isObj(proof) ? proof : {};
  const built = await buildUnsignedTx(minepoa, {
    type: "swap-fill", from, offer, v: 2,
    proof: { chain: p.chain, ref: p.ref, raw: p.raw },
    nonce, cid, ts,
  });
  // buildUnsignedTx points submit.path at minepoa's own intent route; for this POASwap self-custody wrapper point it at the POASwap
  // self-custody route instead. Everything else in the result is returned unchanged for the caller's signer hook.
  if (built && built.ok === true && isObj(built.submit)) {
    return { ...built, submit: { ...built.submit, path: TAKE_V2.selfCustody } };
  }
  return built;
}

/**
 * Build the POASwap self-custody proxy request, POST /api/v1/v2/self-custody { fill } with an Idempotency-Key. The fill must be a FULLY
 * SIGNED envelope (build it with buildV2FillEnvelope + signTx): WS39 Round 19 validates it with validateV2SignedFill and throws by
 * default, naming the missing envelope fields and pointing at buildV2FillEnvelope (the error never carries the fill, proof.raw or sig
 * values). A caller that knowingly sends a bare fill opts out with allowUnsignedEnvelope (documented as not accepted by the node). This
 * route is feature detected: a 404 not_found / unknown API route means it is unsupported and the caller falls back to minepoa POST
 * /api/swap-v2-intent with the SAME signed fill (never re-signed). The builder returns the proxy request AND the pre-built minepoa
 * fallback request, both carrying the same fill; the fallback is caller-decided, never sent automatically after an ambiguous reply.
 * PURE. Returns { method, path, headers, body, fallback }.
 */
export function buildV2SelfCustodyTake({ fill, idempotencyKey, allowUnsignedEnvelope = false } = {}) {
  if (fill === undefined || fill === null) throw new TypeError("fill (your own signed swap-fill v2) is required");
  assertNoKeylikeFill(fill, "buildV2SelfCustodyTake");
  assertSignedFill(fill, allowUnsignedEnvelope, "buildV2SelfCustodyTake");
  const key = str(idempotencyKey);
  if (key && !IDEMPOTENCY_KEY_RE.test(key)) throw new TypeError("idempotencyKey must be 1 to 128 of letters, digits and . _ : -");
  const headers = key ? { "Idempotency-Key": key } : {};
  // the minepoa fallback carries the SAME fill: the default self-custody path when the POASwap proxy is unsupported (no re-sign).
  const fallback = { method: "POST", path: V2_INTENT.selfCustodyPath, body: { fill } };
  return { method: "POST", path: TAKE_V2.selfCustody, headers, body: { fill }, fallback };
}

// WS39 Round 19: the fill ts must be within 120 s of the node clock (go.md "Taking a v2 offer"). The planner checks it when a node time
// is supplied, and skips it with a named reason otherwise (never a guess).
const V2_FILL_TS_WINDOW_S = 120;

/**
 * WS39 Round 19: ONE pure, no-network planner for a self-custody take. Inputs { offer, fill, signedTx?, payer?, chain?, idempotencyKey?,
 * maker?, verifiedPayer?, nodeTime?, route? } where route is "self-custody" (default, matching agent.json self_custody_take) or "take".
 * Output { ok, route, request, pollPaths:{ intent, offer }, fee, checks:{ makerDistinct, payerVerified, tsFresh }, envelope, fallback,
 * idempotencyKey }:
 *   - request is the request for the chosen POASwap route (built with the same validators as the builders), or null when the envelope
 *     is unsigned / the route inputs are incomplete (ok:false). It never auto-sends.
 *   - pollPaths.intent is GET /api/swap-v2-intents/<offer>; pollPaths.offer is GET /api/swaps/<offer>.
 *   - fee is the confirmed bundled-fee step: a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent
 *     fee on EITHER route, so /api/wallet/v2/fee is skipped after a bundled payment; confirm with buildV2FeeCheck (chain solana, the
 *     bundled signature as txid) and poll gently, never paying a second fee while fee-check is pending. The bundled-vs-separate
 *     layout for a Solana prepare-take is built by planV2TakePayment / serializeV2BundledTx and sequenced by v2FeeNextStep.
 *   - checks run only when the data is supplied: makerDistinct (taker fill.from is not the offer maker), payerVerified (payer is the
 *     taker's verified chains-map address), tsFresh (fill ts within 120 s of nodeTime). A missing input is ok:null with a named reason,
 *     never a guess.
 *   - fallback is ALWAYS null here: there is never an automatic minepoa fallback to send. buildV2SelfCustodyTake still carries its own
 *     caller-decided fallback field.
 * Pure: no network, no keys, nothing signed or broadcast. Never echoes the fill, proof.raw or signed_tx.
 */
export function planV2SelfCustodyTake({ offer, fill, signedTx, payer, chain, idempotencyKey, maker, verifiedPayer, nodeTime, route = "self-custody" } = {}) {
  const o = str(offer) || (isObj(fill) ? str(fill.offer) : "");
  const chosen = route === "take" ? "take" : "self-custody";
  const envelope = validateV2SignedFill(fill);
  const key = str(idempotencyKey) || null;

  const skip = (reason) => ({ ok: null, reason });
  const fromAddr = isObj(fill) ? str(fill.from) : "";
  const fillTs = isObj(fill) && INT(fill.ts) ? fill.ts : null;
  const makerDistinct = !fromAddr || !str(maker) ? skip("offer maker or fill.from not supplied: skipped")
    : { ok: fromAddr !== str(maker), reason: fromAddr !== str(maker) ? "taker fill.from is not the offer maker" : "taker fill.from equals the offer maker: a maker cannot take their own offer" };
  const payerVerified = !str(payer) || !str(verifiedPayer) ? skip("payer or verified chains-map payer not supplied: skipped")
    : { ok: str(payer) === str(verifiedPayer), reason: str(payer) === str(verifiedPayer) ? "payer is the taker's verified chains-map address" : "payer is not the taker's verified chains-map address for the chain" };
  const tsFresh = fillTs === null || !INT(nodeTime) ? skip("fill ts or node time not supplied: skipped")
    : { ok: Math.abs(fillTs - nodeTime) <= V2_FILL_TS_WINDOW_S, reason: Math.abs(fillTs - nodeTime) <= V2_FILL_TS_WINDOW_S ? `fill ts is within ${V2_FILL_TS_WINDOW_S} s of the node clock` : `fill ts is more than ${V2_FILL_TS_WINDOW_S} s from the node clock: re-sign with a fresh ts and your next nonce, only after confirming the payment state` };

  // Nit: maker equals taker is a hard block (a maker cannot take their own offer), so no request is built. Addendum 1 item 1:
  // route "take" records the fee-due row from payer, so a "take" plan refuses a missing payer (buildV2Take keeps payer optional).
  const makerBlocks = isObj(makerDistinct) && makerDistinct.ok === false;
  const takeNeedsPayer = chosen === "take" && !str(payer);
  let request = null;
  if (!makerBlocks && !takeNeedsPayer) {
    try {
      if (chosen === "take") request = buildV2Take({ offer: o, fill, signedTx, payer, chain, idempotencyKey });
      else request = buildV2SelfCustodyTake({ fill, idempotencyKey });
    } catch (e) {
      request = null;
    }
  }

  // Addendum 1 item 4 (confirmed): a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent fee on
  // EITHER route, so /api/wallet/v2/fee is skipped after a bundled payment. There is no open question any more.
  const fee = {
    next: "bundled_fee",
    reason: "a bundled Solana payment built from the prepare-take bundled_fee settles the 1 percent fee on either route (take or self-custody); after a bundled payment skip /api/wallet/v2/fee entirely",
    verify: "confirm the bundled payment with buildV2FeeCheck({ offer, payer, chain: \"solana\", txid }) using the bundled signature, then poll gently while pending; never pay a second fee while fee-check is pending, 503, timed out or unreadable",
  };

  return {
    ok: envelope.ok && request !== null,
    route: chosen,
    request,
    pollPaths: { intent: v2IntentStatusPath(o), offer: `/api/swaps/${encodeURIComponent(o)}` },
    fee,
    checks: { makerDistinct, payerVerified, tsFresh },
    envelope,
    fallback: null,
    idempotencyKey: key,
  };
}

/**
 * Read a POASwap self-custody proxy reply. A 404 not_found / unknown API route (or a GET that 404s today) means the proxy is
 * unsupported: useFallback is true and fallback is the minepoa POST /api/swap-v2-intent request with the same fill (no re-sign). A 200
 * returns { ok, ref, state }. Pass the builder's fallback (or a fill) so useFallback carries a ready request. PURE, never throws.
 * Returns { supported, useFallback, ok, ref, state, fallback, code, guidance }. addendum 1 item 3: /self-custody surfaces a node
 * 401/403 and a guard precheck failure alike as 502, so a 502 is OUTCOME UNKNOWN: guidance says read the intent and offer state
 * before any further action and never retry the same offer on the other route or the minepoa fallback.
 */
export function readV2SelfCustodyTake(reply, { status, fallback, fill } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const fb = fallback || (fill !== undefined && fill !== null ? { method: "POST", path: V2_INTENT.selfCustodyPath, body: { fill } } : null);
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) {
    return { supported: false, useFallback: true, ok: false, ref: null, state: null, fallback: fb, code: code || "not_found", guidance: null };
  }
  if (httpStatus === 502) {
    return { supported: true, useFallback: false, ok: false, ref: null, state: null, fallback: null, code,
      guidance: "a /self-custody 502 is OUTCOME UNKNOWN (the node auth or a guard precheck): read the intent (GET /api/swap-v2-intents/<offer>) and the offer state before any further action, and never retry the same offer on the other route or the minepoa fallback." };
  }
  const state = str(r.state).toLowerCase() || null;
  return { supported: true, useFallback: false, ok: r.ok === true, ref: str(r.ref) || null, state, fallback: null, code, guidance: null };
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
 * Read a POST /api/wallet/v2/fee-check reply. Returns { ok, state, paid, pending, unpaid, reused, badChain, stop, gated, unresolved,
 * chain, offer, code }. state paid is done; pending keeps polling gently; failed, short and missing report unpaid; 409 tx_reused stops;
 * 409 bad_chain stops. addendum 1 item 4: a 5xx, or a reply with no KNOWN state (paid / pending / failed / short / missing), is
 * UNRESOLVED (ok:false, unresolved:true): keep polling gently and NEVER pay a second fee while fee-check is pending, 503, timed out or
 * unreadable. Known states keep their existing results. PURE, never throws.
 */
export function readV2FeeCheck(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const base = { ok: false, state: null, paid: false, pending: false, unpaid: false, reused: false, badChain: false, stop: false, gated: false, unresolved: false, chain: str(r.chain) || null, offer: str(r.offer) || null, code };
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ...base, gated: true };
  if (code === "tx_reused") return { ...base, reused: true, stop: true };
  if (code === "bad_chain") return { ...base, badChain: true, stop: true };
  const state = str(r.state).toLowerCase() || null;
  const known = state === "paid" || state === "pending" || state === "failed" || state === "short" || state === "missing";
  // A 5xx (502/503/...), or any reply without a known state, is unresolved: ok false, unresolved true, keep polling, never pay again.
  if ((Number.isInteger(httpStatus) && httpStatus >= 500 && httpStatus <= 599) || !known) return { ...base, state, unresolved: true };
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
    // WS35 Addendum 2 G3: a bundled take's signature IS the main payment even though it carries the fee memo. With
    // takeRef.bundledFee true it unlocks on the want evidence below; without it, the fee-tx refusal stands.
    else if (tr.isFeeTx === true && tr.bundledFee !== true) takeRefReason = "the referenced signature is the fee tx itself, not the payment";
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

// ----- WS35 Addendum 2: the atomic Solana bundled-fee alignment (POASwap #56 contract) -----

// WS36 Round 16 item 1 (spec jakegallen/poascan#323): offer.want.amount is ALWAYS a SOL amount, while the explicit lamport
// fields (offer.want.lamports, bundled_fee.instructions[].lamports and fee.lamports) are integer lamports. u64Of parses those
// integer lamport fields; solToLamports converts the SOL want.amount exactly to integer lamports with no float drift. The
// low-level checkV2PaymentShape / checkV2BundledFeeShape keep their own documented contract where want.amount is lamports; a
// caller that has a SOL want must pass the parsed lamports as want.lamports to those checkers (see swappay.js).
const MAX_U64 = (1n << 64n) - 1n;
const LAMPORTS_PER_SOL = 1000000000n;
// A caller-supplied SOL amount string: ASCII digits with an optional single fractional part, no sign, no exponent, no
// whitespace, bounded length. Exponent notation is accepted ONLY when produced by a JSON number's own String().
const SOL_DECIMAL_RE = /^[0-9]+(\.[0-9]+)?$/;

// A finite non-negative JS number to its shortest plain decimal string, expanding any exponent form String() produced (for
// example "1e-7" from 0.0000001, or "1e+21" for a large number). Returns null for anything not a finite non-negative number.
function numberToDecimalString(n) {
  if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return null;
  const s = String(n);
  if (SOL_DECIMAL_RE.test(s)) return s;
  const m = /^([0-9]+)(?:\.([0-9]+))?e([+-]?[0-9]+)$/i.exec(s);
  if (!m) return null;
  const intPart = m[1], fracPart = m[2] || "", exp = parseInt(m[3], 10);
  const digits = intPart + fracPart;
  const point = intPart.length + exp;
  if (point <= 0) return "0." + "0".repeat(-point) + digits;
  if (point >= digits.length) return digits + "0".repeat(point - digits.length);
  return digits.slice(0, point) + "." + digits.slice(point);
}

// Convert a SOL amount (offer.want.amount) to an exact integer lamports BigInt, or null (fail closed, never throws). SOL is
// always x 1,000,000,000 lamports, whole numbers included: "1" and 1 are 1000000000. Accepts a decimal string matching
// SOL_DECIMAL_RE, and any finite non-negative number through its shortest decimal string. No rounding: any nonzero digit past
// the ninth fractional place is rejected, while extra trailing zeros are exact ("0.0120000000" is 12000000). Rejects zero,
// negatives, signs, whitespace, exponent strings, empty, ".5", "1.", booleans, objects, arrays, NaN, Infinity, and any result
// above 2**64 - 1.
function solToLamports(v) {
  let s;
  if (typeof v === "number") { s = numberToDecimalString(v); if (s === null) return null; }
  else if (typeof v === "string") { if (!SOL_DECIMAL_RE.test(v)) return null; s = v; }
  else return null;   // boolean, bigint, object, array, null, undefined
  if (s.length > 64) return null;
  const dot = s.indexOf(".");
  const whole = dot === -1 ? s : s.slice(0, dot);
  let frac = dot === -1 ? "" : s.slice(dot + 1);
  if (frac.length > 9) {
    if (/[1-9]/.test(frac.slice(9))) return null;   // a nonzero digit past the ninth place: no rounding
    frac = frac.slice(0, 9);
  }
  frac = frac.padEnd(9, "0");
  const lamports = BigInt(whole) * LAMPORTS_PER_SOL + BigInt(frac);
  if (lamports <= 0n || lamports > MAX_U64) return null;
  return lamports;
}

// Resolve offer.want to integer lamports. want.amount is SOL (solToLamports); want.lamports is explicit integer lamports
// (u64Of). Use want.lamports only when want.amount is absent or null; an invalid present want.amount is NOT allowed to fall
// back to want.lamports. If both are present they must be valid and equal. Returns a BigInt or null.
function wantLamportsOf(want) {
  const w = isObj(want) ? want : {};
  const hasAmount = w.amount !== undefined && w.amount !== null;
  const hasLamports = w.lamports !== undefined && w.lamports !== null;
  let fromAmount = null, fromLamports = null;
  if (hasAmount) { fromAmount = solToLamports(w.amount); if (fromAmount === null) return null; }
  if (hasLamports) { fromLamports = u64Of(w.lamports); if (fromLamports === null) return null; }
  if (hasAmount && hasLamports) return fromAmount === fromLamports ? fromAmount : null;
  if (hasAmount) return fromAmount;
  if (hasLamports) return fromLamports;
  return null;
}

// Generic integer u64 parser for the explicit lamport fields (instruction and fee lamports). Non-negative integers only,
// bounded by 2**64 - 1. A float, a decimal string, a boolean or junk is null.
function u64Of(v) {
  let n = null;
  if (typeof v === "bigint") n = v;
  else if (typeof v === "number") { if (!Number.isSafeInteger(v)) return null; n = BigInt(v); }
  else if (typeof v === "string" && /^[0-9]+$/.test(v.trim())) n = BigInt(v.trim());
  else return null;
  return n >= 0n && n <= MAX_U64 ? n : null;
}
function lamportsEq(a, b) {
  const sa = u64Of(a), sb = u64Of(b);
  return sa !== null && sb !== null && sa === sb;
}
function payerFromReply(r) {
  const funds = isObj(r.funds) ? r.funds : {};
  for (const k of ["payer", "from", "signer"]) { const v = funds[k]; if (typeof v === "string" && v.trim()) return v.trim(); }
  return null;
}

/**
 * WS35 Addendum 2 D1: build POST /api/wallet/v2/prepare-take { offer, taker, payer? } (adds ?wallet=live by default).
 * PURE: no network, no keys. Returns { method, path, headers, body }. body is { offer, taker } plus payer only when
 * given. The contract defines NO bundled_fee request field, so one is never sent; opt-in is the planner argument in
 * planV2TakePayment. Throws TypeError on a bad offer id or a missing taker (same messages as buildV2WalletCheck).
 */
export function buildV2PrepareTake({ offer, taker, payer, walletLive = true } = {}) {
  const o = str(offer);
  if (!OFFER_RE.test(o)) throw new TypeError("offer must be a 64 hex offer id");
  const t = str(taker);
  if (!t) throw new TypeError("taker is required");
  const body = { offer: o, taker: t };
  const p = str(payer);
  if (payer !== undefined && payer !== null && p) body.payer = p;
  return { method: "POST", path: withWalletLive(PREPARE_TAKE_PATH, walletLive), headers: {}, body };
}

/**
 * WS35 Addendum 2 E: parse the additive bundled_fee descriptor on a prepare-take reply. PURE, never throws. Returns
 * { supported, default, chain, txVersion, signer, wantTo, wantLamports, feeVault, feeLamports, memoProgramId, memo,
 * feeCheckRoute, reason }. Fail closed: any mismatch gives supported false with a reason. The want amount and the fee
 * vault are read from the SAME reply (offer.want and fee), never hardcoded; the fee must also equal
 * expectedV2FeeLamports(want). default is surfaced as sent and is NEVER treated as an opt-in.
 * WS36 Round 16 item 1: offer.want.amount is a SOL amount converted exactly to integer lamports (no float drift);
 * offer.want.lamports is explicit integer lamports, used only when amount is absent, and if both are present they must
 * convert to the same value. If offer.want.chain or offer.want.asset is present it must be solana and SOL.
 */
export function readV2BundledFee(prepareReply) {
  const r = isObj(prepareReply) ? prepareReply : {};
  const bf = isObj(r.bundled_fee) ? r.bundled_fee : null;
  const out = { supported: false, default: null, chain: null, txVersion: null, signer: null, wantTo: null, wantLamports: null,
    feeVault: null, feeLamports: null, memoProgramId: null, memo: null, feeCheckRoute: null, reason: null };
  if (!bf) { out.reason = "no bundled_fee descriptor"; return out; }
  out.default = bf.default ?? null;
  out.chain = str(bf.chain) || null;
  out.txVersion = str(bf.tx_version) || null;
  out.signer = str(bf.signer) || null;
  const fc = isObj(bf.fee_check) ? bf.fee_check : {};
  out.feeCheckRoute = str(fc.route) || null;
  const offer = isObj(r.offer) ? r.offer : {};
  const want = isObj(offer.want) ? offer.want : {};
  const fee = isObj(r.fee) ? r.fee : {};
  const offerId = str(offer.offer_id);
  const wantTo = str(want.to) || null;
  const wantLamports = wantLamportsOf(want);
  const feeTo = str(fee.to) || null;
  const feeLamports = u64Of(fee.lamports);
  out.wantTo = wantTo;
  out.wantLamports = wantLamports !== null ? wantLamports.toString() : null;
  out.feeVault = feeTo;
  out.feeLamports = feeLamports !== null ? feeLamports.toString() : null;
  const ins = bf.instructions;
  const i2 = Array.isArray(ins) && ins.length === 3 && isObj(ins[2]) ? ins[2] : null;
  out.memo = i2 && typeof i2.memo === "string" ? i2.memo : null;
  out.memoProgramId = i2 ? (str(i2.program_id) || null) : null;
  const bad = (reason) => { out.supported = false; out.reason = reason; return out; };
  if (bf.supported !== true) return bad("bundled_fee.supported is not true");
  if (out.chain !== "solana" || str(r.chain).toLowerCase() !== "solana") return bad("bundled_fee is not for Solana");
  if (out.txVersion !== "legacy") return bad("bundled_fee tx_version must be legacy");
  if (out.signer !== "payer") return bad("bundled_fee signer must be payer");
  if (out.feeCheckRoute !== FEE_CHECK_ROUTE) return bad("bundled_fee fee_check.route must be " + FEE_CHECK_ROUTE);
  if (want.chain !== undefined && want.chain !== null && str(want.chain).toLowerCase() !== "solana") return bad("offer.want.chain must be solana");
  if (want.asset !== undefined && want.asset !== null && (typeof want.asset !== "string" || want.asset.trim().toUpperCase() !== "SOL")) return bad("offer.want.asset must be SOL");
  if (!(Array.isArray(ins) && ins.length === 3)) return bad("bundled_fee must carry exactly 3 instructions");
  const [a0, a1, a2] = ins;
  if (!(isObj(a0) && str(a0.program) === "system" && str(a0.type) === "transfer")) return bad("instruction 1 must be a system transfer");
  if (!(wantTo && str(a0.to) === wantTo && wantLamports !== null && lamportsEq(a0.lamports, wantLamports))) return bad("instruction 1 must pay offer.want.to the want amount");
  if (!(isObj(a1) && str(a1.program) === "system" && str(a1.type) === "transfer")) return bad("instruction 2 must be a system transfer");
  const expFee = wantLamports !== null ? expectedV2FeeLamports(wantLamports.toString()) : null;
  if (!(feeTo && str(a1.to) === feeTo && feeLamports !== null && lamportsEq(a1.lamports, feeLamports) && expFee !== null && lamportsEq(feeLamports, expFee))) return bad("instruction 2 must pay fee.to the expected 1% fee");
  if (!(isObj(a2) && str(a2.program) === "spl-memo" && str(a2.program_id) === MEMO_PROGRAM_ID)) return bad("instruction 3 must be the SPL Memo program");
  const memoOk = verifyV2FeeMemo(out.memo, offerId);
  if (!memoOk.ok) return bad(memoOk.reason || "bundled_fee memo does not name this offer");
  out.supported = true; out.reason = null;
  return out;
}

/**
 * WS35 Addendum 2 D3: read a POST /api/wallet/v2/prepare-take reply. PURE, never throws. Returns { ok, gated,
 * unsupported, offer, chain, fee, method, feeAfterTake, takePlan, funds, intent, never, code, bundledFee,
 * bundledFeeSupported }. A 404 not_found / unknown API route is gated. A 409 offer_cancelled / offer_filled / paused
 * and a 503 are ok false with the code preserved and no bundling. bundledFee is the raw additive object when present,
 * else null; bundledFeeSupported is true only when the descriptor passes readV2BundledFee and the reply chain is solana.
 * A missing key is false, never an error. Every existing key is passed through.
 */
export function readV2PrepareTake(reply, { status } = {}) {
  const r = isObj(reply) ? reply : {};
  const httpStatus = Number.isInteger(status) ? status : (Number.isInteger(r.status) ? r.status : null);
  const code = str(r.code) || null;
  const bfRaw = isObj(r.bundled_fee) ? r.bundled_fee : null;
  const out = { ok: false, gated: false, unsupported: false, offer: r.offer ?? null, chain: str(r.chain).toLowerCase() || null,
    fee: r.fee ?? null, method: str(r.method) || null, feeAfterTake: asBool(r.fee_after_take), takePlan: r.take_plan ?? null,
    funds: r.funds ?? null, intent: r.intent ?? null, never: r.never ?? null, code, bundledFee: bfRaw, bundledFeeSupported: false };
  if (code === "not_found" || code === "unknown API route" || httpStatus === 404) return { ...out, gated: true };
  if (code === "offer_cancelled" || code === "offer_filled" || code === "paused" || httpStatus === 503) return out;
  out.bundledFeeSupported = !!readV2BundledFee(r).supported;
  out.ok = r.offer != null || !!r.take_plan;
  return out;
}

/**
 * WS35 Addendum 2 F1: plan how to pay a v2 take. PURE: builds no bytes, signs nothing, sends nothing; it returns a
 * description the caller's own wallet builds and signs. bundledFee false (default) is the 2-tx separate_fee flow;
 * bundledFee true and supported returns mode bundled_fee with the 3 validated instructions, submit { ref, raw },
 * fee_check and fee_step "none: do not call v2/fee"; bundledFee true but not supported falls back to separate_fee with
 * bundledFeeRequested true and a reason. Never guesses a bundled layout the server did not describe.
 *
 * WS37 Round 17 item 7 (spec jakegallen/poascan#323): accept an explicit payer option { bundledFee, payer }. The payer
 * sets fee_check.payer. If the reply names a payer in funds and the caller passes a different one, fail with a clear
 * error (a conflict is never guessed away). If no payer exists in the reply or the option, fee_check.payer stays null
 * and a plain payer_hint tells the caller to pass payer, rather than an opaque null with no explanation.
 */
export function planV2TakePayment(prepareReply, { bundledFee = false, payer } = {}) {
  const r = isObj(prepareReply) ? prepareReply : {};
  const offer = isObj(r.offer) ? r.offer : {};
  const offerId = str(offer.offer_id) || null;
  const separate = { mode: "separate_fee", instructions: null, fee_step: "v2/fee after the payment",
    submit: { ref: "the main payment signature", raw: "base64(signedTx)" }, fallback: null };
  if (!bundledFee) return separate;
  const desc = readV2BundledFee(r);
  if (!desc.supported) return { ...separate, bundled_fee_requested: true, bundled_fee_supported: false, reason: desc.reason };
  const ins = (isObj(r.bundled_fee) ? r.bundled_fee.instructions : null);
  const replyPayer = payerFromReply(r);
  if (payer !== undefined && payer !== null && !str(payer)) throw new TypeError("payer must be a non-empty string when supplied");
  const askPayer = str(payer) || null;
  if (askPayer && replyPayer && askPayer !== replyPayer) {
    throw new TypeError(`payer conflict: the reply names ${replyPayer} but you passed ${askPayer}. Pass the matching payer or omit it to use the reply's`);
  }
  const resolvedPayer = askPayer || replyPayer;
  const plan = { mode: "bundled_fee", tx_version: "legacy", signer: "payer", instructions: ins,
    submit: { ref: "bundled payment signature", raw: "base64(signedTx)" },
    fee_check: { offer: offerId, payer: resolvedPayer, chain: "solana", txid: "bundled payment signature" },
    fee_step: "none: do not call v2/fee", fallback: "separate_fee",
    bundled_fee_requested: true, bundled_fee_supported: true, reason: null };
  if (!resolvedPayer) plan.payer_hint = "no payer in the reply funds: pass payer to planV2TakePayment and serializeV2BundledTx so fee_check can name the paying wallet";
  return plan;
}

/**
 * WS35 Addendum 2 G1: the next step after a take. PURE. Returns { next, reason } where next is one of "fee_check",
 * "done", "wait", "separate_fee", "stop". Separate-fee plan -> separate_fee (today's v2/fee flow). Bundled plan: wait
 * until the bundled payment landed; then fee_check; paid -> done (never call v2/fee); pending -> wait; failed/short/
 * missing after landed -> stop (re-read status, the caller decides, never auto-send a separate fee); 409 tx_reused /
 * bad_chain -> stop.
 */
export function v2FeeNextStep({ plan, feeCheck, paymentLanded } = {}) {
  const p = isObj(plan) ? plan : {};
  if (p.mode !== "bundled_fee") return { next: "separate_fee", reason: "not a bundled plan: use the separate v2/fee flow (v2FeeUnlock, buildV2Fee, fee-check)" };
  const landed = paymentLandedMark(paymentLanded) === true;
  if (!landed) return { next: "wait", reason: "the bundled payment has not landed yet: never send a separate fee while it may still land" };
  const fc = isObj(feeCheck) ? feeCheck : null;
  if (fc === null) return { next: "fee_check", reason: "the bundled payment landed: verify it with fee-check (txid = the bundled signature, chain solana)" };
  if (fc.stop === true || fc.reused === true || fc.badChain === true || fc.bad_chain === true) return { next: "stop", reason: "fee-check returned tx_reused / bad_chain: stop and re-read status" };
  if (fc.paid === true) return { next: "done", reason: "fee-check reports paid: done, do not call v2/fee" };
  if (fc.pending === true) return { next: "wait", reason: "fee-check reports pending: poll gently, bounded" };
  if (fc.unresolved === true) return { next: "wait", reason: "fee-check is unresolved (a 5xx or no known state): keep polling gently, never pay a second fee" };
  if (fc.unpaid === true || fc.paid === false) return { next: "stop", reason: "fee-check is failed/short/missing after the bundled payment landed: re-read status, the vault may already be credited; the caller decides, never auto-send a separate fee" };
  return { next: "wait", reason: "fee-check state is not yet conclusive: wait and re-check" };
}

// ----- WS37 Round 17 item 7 (spec jakegallen/poascan#323): the unsigned bundled Solana serializer -----

// A base58 Solana pubkey to its 32 bytes, or null (fail closed). The serializer maps a null to a clear reject.
function pubkey32(s) {
  const v = str(s);
  if (!v) return null;
  try { const b = base58Decode(v); return b.length === PUBKEY_LEN ? b : null; } catch { return null; }
}
// A shortvec (compact-u16): 7 data bits per byte, little endian, high bit continues. Mirrors the Cursor.shortU16 decoder.
function encodeShortU16(n) {
  const out = [];
  let v = n >>> 0;
  for (;;) { const b = v & 0x7f; v >>>= 7; if (v) out.push(b | 0x80); else { out.push(b); break; } }
  return out;
}
// A non-negative BigInt to 8 little-endian lamport bytes.
function u64le(n) {
  const out = new Array(8);
  let v = n;
  for (let i = 0; i < 8; i++) { out[i] = Number(v & 0xffn); v >>= 8n; }
  return out;
}
// A System Transfer instruction's 12 data bytes: u32 little-endian index 2, then u64 little-endian lamports.
function systemTransferData(lamports) { return [2, 0, 0, 0, ...u64le(lamports)]; }
// Pure byte -> base64 (no Buffer, no btoa: browser safe and identical to the Python serializer). Matches swappay b64ToBytes.
const B64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
function bytesToBase64(bytes) {
  let out = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const b0 = bytes[i], b1 = i + 1 < bytes.length ? bytes[i + 1] : 0, b2 = i + 2 < bytes.length ? bytes[i + 2] : 0;
    out += B64_CHARS[b0 >> 2] + B64_CHARS[((b0 & 3) << 4) | (b1 >> 4)];
    out += i + 1 < bytes.length ? B64_CHARS[((b1 & 15) << 2) | (b2 >> 6)] : "=";
    out += i + 2 < bytes.length ? B64_CHARS[b2 & 63] : "=";
  }
  return out;
}

// The serializer funds every transfer from the payer. If a transfer instruction carries an explicit `from`, it must be
// the "payer" signer sentinel or the resolved payer address, else the built tx would silently redirect the source;
// reject it (fail closed). Instructions without a `from` are the canonical shape and pass. Checks the two transfers.
function assertBundledFrom(instructions, payer, where) {
  const ins = Array.isArray(instructions) ? instructions : [];
  for (let i = 0; i < 2; i++) {
    const f = str(ins[i] && ins[i].from);
    if (f && f !== "payer" && !(payer && f === payer)) {
      throw new TypeError(`bundled ${where} instruction ${i + 1} from must be the payer`);
    }
  }
}

// Normalize the serializer input to { offer, chain, wantTo, wantLamports, feeTo, feeLamports, memo, replyPayer } or
// throw a clear TypeError. Two inputs are accepted: a prepare-take reply (validated by readV2BundledFee) or a plan
// from planV2TakePayment (mode bundled_fee). Both carry the same 3 instructions; the reply is the richest source.
function normalizeBundled(input) {
  const r = isObj(input) ? input : {};
  if (isObj(r.bundled_fee)) {
    const desc = readV2BundledFee(r);
    if (!desc.supported) throw new TypeError(`not a supported bundled_fee prepare-take reply: ${desc.reason}`);
    const offer = isObj(r.offer) ? r.offer : {};
    // The serializer always funds from the payer. A transfer instruction that names a different `from` would be silently
    // redirected, so reject it (the only accepted `from` is the "payer" signer sentinel or the reply's payer address).
    const replyPayer = payerFromReply(r);
    assertBundledFrom(r.bundled_fee.instructions, replyPayer, "reply");
    return { offer: str(offer.offer_id), chain: desc.chain, wantTo: desc.wantTo, wantLamports: desc.wantLamports,
      feeTo: desc.feeVault, feeLamports: desc.feeLamports, memo: desc.memo, replyPayer };
  }
  if (str(r.mode) === "bundled_fee") {
    // WS37 R17 item 7 round 2 (spec jakegallen/poascan#323): the plan path must validate as rigorously as the reply
    // path (readV2BundledFee); a condensed plan is still fully checked before any bytes are built. The earlier version
    // only checked the memo and hardcoded the chain to Solana, so an altered plan (non-Solana fee_check.chain, a v0
    // tx_version, a non-payer signer, reordered or non-system / non-memo instructions, a changed fee, a zero payment)
    // still serialized because the final shape check compared the bytes against those same unvalidated values. Reject.
    if (str(r.tx_version) !== "legacy") throw new TypeError("bundled plan tx_version must be legacy");
    if (str(r.signer) !== "payer") throw new TypeError("bundled plan signer must be payer");
    if (r.chain !== undefined && r.chain !== null && str(r.chain).toLowerCase() !== "solana") throw new TypeError("bundled plan chain conflict: a top-level chain must be solana");
    const fc = isObj(r.fee_check) ? r.fee_check : {};
    if (str(fc.chain).toLowerCase() !== "solana") throw new TypeError("bundled plan is Solana only: fee_check.chain must be solana");
    const ins = r.instructions;
    if (!(Array.isArray(ins) && ins.length === 3)) throw new TypeError("bundled plan must carry exactly 3 instructions");
    // The serializer always funds from the payer: reject a transfer `from` that names a different source (see reply path).
    assertBundledFrom(ins, str(fc.payer) || null, "plan");
    const [a0, a1, a2] = ins;
    if (!(isObj(a0) && str(a0.program) === "system" && str(a0.type) === "transfer")) throw new TypeError("bundled plan instruction 1 must be a system transfer");
    const wantTo = str(a0.to);
    const wantLamports = u64Of(a0.lamports);
    if (!wantTo) throw new TypeError("bundled plan instruction 1 must name the seller address");
    if (wantLamports === null || wantLamports <= 0n) throw new TypeError("bundled plan instruction 1 payment must be a positive u64 lamports");
    if (!(isObj(a1) && str(a1.program) === "system" && str(a1.type) === "transfer")) throw new TypeError("bundled plan instruction 2 must be a system transfer");
    const feeTo = str(a1.to);
    const feeLamports = u64Of(a1.lamports);
    const expFee = expectedV2FeeLamports(wantLamports.toString());
    if (!feeTo) throw new TypeError("bundled plan instruction 2 must name the fee vault");
    if (feeLamports === null || expFee === null || !lamportsEq(feeLamports, expFee)) throw new TypeError("bundled plan instruction 2 must pay the exact 1% fee");
    if (!(isObj(a2) && str(a2.program) === "spl-memo" && str(a2.program_id) === MEMO_PROGRAM_ID)) throw new TypeError("bundled plan instruction 3 must be the SPL Memo program");
    const offer = str(fc.offer);
    const memo = typeof a2.memo === "string" ? a2.memo : null;
    const memoOk = verifyV2FeeMemo(memo, offer);
    if (!memoOk.ok) throw new TypeError(`bundled plan memo does not name this offer: ${memoOk.reason}`);
    return { offer, chain: "solana", wantTo, wantLamports: wantLamports.toString(),
      feeTo, feeLamports: feeLamports.toString(), memo, replyPayer: str(fc.payer) || null };
  }
  throw new TypeError("serializeV2BundledTx needs a supported prepare-take reply (with bundled_fee) or a bundled_fee plan from planV2TakePayment");
}

/**
 * WS37 Round 17 item 7 (spec jakegallen/poascan#323): serialize an UNSIGNED legacy Solana bundled take transaction for
 * the caller's own wallet to sign. PURE: no key, no network, no signing, no broadcast. The SDK never accepts, reads,
 * stores or requests a private key.
 *
 * Input: a supported prepare-take reply (carrying bundled_fee, validated by readV2BundledFee) or a bundled_fee plan from
 * planV2TakePayment, plus { recentBlockhash, payer }. recentBlockhash is the caller's own freshly read 32-byte base58
 * blockhash; payer is the paying (and sole signing) wallet. If the source names a payer and the caller passes a
 * different one it is rejected.
 *
 * Output: { ok:true, chain:"solana", transaction, message, numSignatures:1, payer, want:{to,lamports}, fee:{to,lamports},
 * memo, offer }. transaction is base64 of the ready-to-sign legacy wire bytes with one zeroed signature placeholder, and
 * message is base64 of the message bytes the wallet signs. The three instructions stay in order: the seller payment
 * (payer -> want.to of the exact want lamports), the fee vault transfer (payer -> fee vault of the exact 1 percent fee)
 * and the SPL Memo poaswap-fee:v2:<offer>. Lamports are exact integers (the 9-decimal SOL parsing from 0.10.4). The
 * payer is the first account and the only signer. The result is verified with checkV2BundledFeeShape before return.
 *
 * Rejects (throws TypeError) an unsupported input, an invalid or missing payer, an invalid or missing recentBlockhash,
 * invalid want or fee public keys, a non-Solana chain, or any altered instruction.
 */
export function serializeV2BundledTx(input, { recentBlockhash, payer } = {}) {
  const norm = normalizeBundled(input);
  if (norm.chain !== "solana") throw new TypeError("serializeV2BundledTx is Solana only");
  if (payer !== undefined && payer !== null && !str(payer)) throw new TypeError("payer must be a non-empty string when supplied");
  const askPayer = str(payer) || null;
  if (askPayer && norm.replyPayer && askPayer !== norm.replyPayer) {
    throw new TypeError(`payer conflict: the input names ${norm.replyPayer} but you passed ${askPayer}. Pass the matching payer or omit it to use the input's`);
  }
  const payerAddr = askPayer || norm.replyPayer;
  if (!payerAddr) throw new TypeError("payer is required: pass the paying wallet's Solana address");
  const payerKey = pubkey32(payerAddr);
  if (!payerKey) throw new TypeError("payer is not a 32-byte Solana pubkey");
  const blockhash = pubkey32(recentBlockhash);
  if (!blockhash) throw new TypeError("recentBlockhash is required and must be a 32-byte base58 blockhash");
  const wantKey = pubkey32(norm.wantTo);
  if (!wantKey) throw new TypeError("want.to is not a 32-byte Solana pubkey");
  const feeKey = pubkey32(norm.feeTo);
  if (!feeKey) throw new TypeError("fee vault is not a 32-byte Solana pubkey");
  const wantLamports = u64Of(norm.wantLamports);
  const feeLamports = u64Of(norm.feeLamports);
  if (wantLamports === null) throw new TypeError("want lamports is not an integer u64");
  if (feeLamports === null) throw new TypeError("fee lamports is not an integer u64");
  const memoOk = verifyV2FeeMemo(norm.memo, norm.offer);
  if (!memoOk.ok) throw new TypeError(`memo does not name this offer: ${memoOk.reason}`);
  const memoBytes = [...new TextEncoder().encode(norm.memo)];

  // Canonical account ordering: writable signers, readonly signers, writable non-signers, readonly non-signers, with
  // the program ids (system, memo) readonly non-signers. The payer signs and pays, so it leads the account list.
  const SYS = SYSTEM_PROGRAM_ID, MEMO = MEMO_PROGRAM_ID;
  const metas = [
    { key: payerAddr, bytes: payerKey, signer: true, writable: true },
    { key: norm.wantTo, bytes: wantKey, signer: false, writable: true },
    { key: SYS, bytes: pubkey32(SYS), signer: false, writable: false },
    { key: norm.feeTo, bytes: feeKey, signer: false, writable: true },
    { key: MEMO, bytes: pubkey32(MEMO), signer: false, writable: false },
  ];
  const seen = new Map();
  const order = [];
  for (const m of metas) {
    const cur = seen.get(m.key);
    if (cur) { cur.signer = cur.signer || m.signer; cur.writable = cur.writable || m.writable; }
    else { const e = { key: m.key, bytes: m.bytes, signer: m.signer, writable: m.writable, rank: order.length }; seen.set(m.key, e); order.push(e); }
  }
  const grp = (sg, wr) => order.filter((e) => e.signer === sg && e.writable === wr);
  const ordered = [...grp(true, true), ...grp(true, false), ...grp(false, true), ...grp(false, false)];
  const numRequiredSignatures = ordered.filter((e) => e.signer).length;
  const numReadonlySigned = ordered.filter((e) => e.signer && !e.writable).length;
  const numReadonlyUnsigned = ordered.filter((e) => !e.signer && !e.writable).length;
  const idx = new Map(ordered.map((e, i) => [e.key, i]));

  const ix = (programKey, accountKeys, data) => [idx.get(programKey), ...encodeShortU16(accountKeys.length),
    ...accountKeys.map((k) => idx.get(k)), ...encodeShortU16(data.length), ...data];
  const instructions = [
    ix(SYS, [payerAddr, norm.wantTo], systemTransferData(wantLamports)),
    ix(SYS, [payerAddr, norm.feeTo], systemTransferData(feeLamports)),
    ix(MEMO, [], memoBytes),
  ];
  const message = [
    numRequiredSignatures, numReadonlySigned, numReadonlyUnsigned,
    ...encodeShortU16(ordered.length), ...ordered.flatMap((e) => [...e.bytes]),
    ...blockhash, ...encodeShortU16(instructions.length), ...instructions.flat(),
  ];
  const tx = [...encodeShortU16(1), ...new Array(SIG_LEN).fill(0), ...message];
  const messageBytes = Uint8Array.from(message);
  const txBytes = Uint8Array.from(tx);
  const transaction = bytesToBase64(txBytes);

  // Defense in depth: the bytes we just built must pass the independent shape check before we hand them back.
  const verdict = checkV2BundledFeeShape({ paymentB64: transaction, want: { to: norm.wantTo, lamports: norm.wantLamports },
    feeLeg: { to: norm.feeTo, lamports: norm.feeLamports }, taker: payerAddr, offer: norm.offer });
  if (!verdict.ok) throw new TypeError(`the serialized bundled tx failed its own shape check: ${verdict.detail || verdict.reason}`);

  return { ok: true, chain: "solana", transaction, message: bytesToBase64(messageBytes), numSignatures: 1,
    payer: payerAddr, want: { to: norm.wantTo, lamports: norm.wantLamports }, fee: { to: norm.feeTo, lamports: norm.feeLamports },
    memo: norm.memo, offer: norm.offer };
}
