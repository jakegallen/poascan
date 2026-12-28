// S9 part 2: pure, offline helpers for the swap v2 (attested release) INTENT PATH, the only way a v2 offer is taken.
// The SDK holds no keys and signs nothing here either: the caller hands in an already-signed, NOT-broadcast fill (self-custody) or
// signed payment bytes (hosted bring-your-own), and these helpers only shape the request the node reserves and read the intent
// status the node returns. No network and no broadcast in this module: every function is a pure transform a client layer sends.
// Never submit a v2 fill directly and never broadcast a v2 payment yourself: a payment made outside the intent path cannot
// release any v2 escrow and PoA cannot reverse it. Browser safe: no node: imports. See go.md "Taking a v2 offer (the intent path)".
import { SwapValidationError } from "./errors.js";
import { validateSwapAsk, validateSwapOffer } from "./swapguard.js";
import { v2ErrorOf, isV2ErrorCode } from "./swapv2errors.js";

/**
 * Constants for the v2 intent path. Paths are relative to BASE. minWant are the DOCUMENTED defaults in WHOLE asset units; the node
 * value in force is operator-tunable and read from GET /api/params (see v2MinWant). intentCutoffS is the minimum lifetime that must
 * remain for a reservation (a shorter offer can never be taken); reservationTtlS is how long a reservation holds. maxSignedTxChars is
 * the hosted signed_tx limit. settleGraceParam is the /api/params key for the cancel grace; there is NO documented numeric default,
 * so when it is absent the cancel guard reports the grace as unknown rather than guessing. Per-chain values are UNVERIFIED against a
 * live node (go.md text only).
 */
export const V2_INTENT = Object.freeze({
  selfCustodyPath: "/api/swap-v2-intent",
  hostedReservePath: "/api/hosted/swap-v2-intent",
  publicStatusBase: "/api/swap-v2-intents",
  minWant: Object.freeze({ solana: "0.001", ethereum: "0.0001", base: "0.00001" }),
  nativeAsset: Object.freeze({ solana: "SOL", ethereum: "ETH", base: "ETH" }),
  chains: Object.freeze(["solana", "ethereum", "base"]),
  intentCutoffS: Object.freeze({ solana: 900, ethereum: 3600, base: 3600 }),
  reservationTtlS: Object.freeze({ solana: 900, ethereum: 3600, base: 3600 }),
  maxSignedTxChars: 12000,
  // /api/params keys this module reads. min want has no single documented key name; the refusal names the value as min_want, so we
  // try these in order and fall back to the documented default. settle grace has no documented numeric default.
  minWantParamKeys: Object.freeze(["swap_v2_min_want", "v2_min_want", "min_want"]),
  settleGraceParam: "swap_v2_settle_grace_s",
  // the v2 minimum POA GIVE a new offer must lock. minGive is the DOCUMENTED default in WHOLE POA; the node value in force is
  // operator-tunable and read from GET /api/params (see v2MinGive). The refusal names the value as min_give.
  minGive: "1",
  minGiveParamKeys: Object.freeze(["swap_v2_min_give", "v2_min_give", "min_give"]),
});

// Reservation refusal codes from go.md (reference only, no logic): the intent is NOT registered on these, so nothing is broadcast.
export const V2_RESERVE_CODES = Object.freeze({
  not_v2_offer: "not an open v2 offer (take v1 offers through the v1 flow)",
  taker_no_verified_link: "you have no verified link for the want chain: LINK first",
  payment_mismatch: "the signed payment does not pay want exactly, or is not from your verified address",
  chain_unsupported: "v2 intents support solana, ethereum and base only",
  v2_offer_reserved: "another taker holds the offer (one payment per v2 offer): read the intent list, do not resend",
  v2_intent_yours: "you already hold the active intent on this offer: poll it, do not reserve again",
  v2_offer_has_fill: "the offer already has a fill awaiting attestation",
  v2_ref_known: "this payment ref was already used on this offer",
  v2_ref_spent: "the payment ref is single-use across ALL offers: it was spent by a fill, or is held by a live reservation on another offer. Nothing was reserved or broadcast: sign a NEW payment (a fresh ref) and retry, never reuse this ref.",
  v2_cutoff: "the offer expires within the intent cutoff (900 s solana, 3600 s ethereum/base): cannot be taken",
  v2_no_intent: "(status call) no such intent of yours",
  v2_paused: "swaps v2 are paused: no new reservation is taken",
});

const CHAIN_OF = (c) => String(c ?? "").toLowerCase();
const STR = (v) => (typeof v === "string" ? v : null);
// A poa1 address (the fill's from) and a base58 ed25519 signature (the fill's sig). Used by the signed-fill envelope check only.
// The sig is checked for the base58 alphabet and a plausible length for a 64-byte ed25519 signature; the node verifies the bytes.
const POA1_ADDR_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
const B58_SIG_RE = /^[1-9A-HJ-NP-Za-km-z]{64,120}$/;
const INT = (v) => typeof v === "number" && Number.isInteger(v);

// POA is a 6-decimal money string. Parse a plain decimal POA string to base units (a BigInt), or null when it is not a plain
// decimal with at most 6 places. Used by the v2 minimum-give check so money stays Decimal/string and never a float.
const POA_DECIMALS = 6;
const POA_DEC_RE = /^[0-9]+(\.[0-9]{1,6})?$/;
function poaUnits(s) {
  if (typeof s !== "string" || !POA_DEC_RE.test(s)) return null;
  const [intPart, fracPart = ""] = s.split(".");
  return BigInt(intPart + (fracPart + "000000").slice(0, POA_DECIMALS));
}

/** Read a code from a reply, an error, or a string. Never throws. */
function codeOf(x) {
  if (x == null) return null;
  if (typeof x === "string") return x;
  if (typeof x === "object") {
    if (typeof x.code === "string") return x.code;
    const b = x.body;
    if (b && typeof b === "object" && typeof b.code === "string") return b.code;
    if (typeof x.error === "string" && /^[a-z0-9_]{3,40}$/.test(x.error)) return x.error;
  }
  return null;
}

/** True when a reply or error says swaps v2 are paused (code v2_paused). Pure, never throws. */
export function isV2Paused(x) {
  return codeOf(x) === "v2_paused";
}

/**
 * The v2 minimum want for a chain. Reads the value in force from a GET /api/params object when present (operator-tunable), else the
 * documented default. Returns { chain, asset, amount, units, source } where amount is a Decimal STRING (never a float), units is the
 * base-unit BigInt, and source is "params", "default" or null for an unsupported chain. Pure: no network.
 */
export function v2MinWant(chain, params) {
  const c = CHAIN_OF(chain);
  const asset = V2_INTENT.nativeAsset[c] || null;
  if (!asset) return { chain: c, asset: null, amount: null, units: null, source: null };
  let amount = null, units = null, source = null;
  const p = params && typeof params === "object" ? params : null;
  if (p) {
    for (const key of V2_INTENT.minWantParamKeys) {
      const v = p[key];
      // the param may be a flat value or a per-chain map
      const raw = v && typeof v === "object" ? v[c] : v;
      const s = typeof raw === "string" ? raw : typeof raw === "number" && Number.isFinite(raw) ? String(raw) : null;
      if (s == null) continue;
      // only accept a params value that parses to valid units; a present but unparseable value must NOT disable the floor
      const parsed = validateSwapAsk({ chain: c, asset, amount: s });
      if (parsed.ok && parsed.units != null) { amount = s; units = parsed.units; source = "params"; break; }
    }
  }
  if (amount == null) {
    amount = V2_INTENT.minWant[c]; source = "default";
    const parsed = validateSwapAsk({ chain: c, asset, amount });
    units = parsed.ok ? parsed.units : null;
  }
  return { chain: c, asset, amount, units, source };
}

/**
 * The v2 minimum POA GIVE a new offer must lock. Reads the value in force from a GET /api/params object when present
 * (operator-tunable), else the documented default (1 POA). Returns { asset:"POA", amount, units, source } where amount is a Decimal
 * STRING (never a float), units is the base-unit BigInt at 6 decimals, and source is "params" or "default". A present but
 * unparseable params value falls back to the default so the floor is never silently disabled. Pure: no network.
 */
export function v2MinGive(params) {
  let amount = null, units = null, source = null;
  const p = params && typeof params === "object" ? params : null;
  if (p) {
    for (const key of V2_INTENT.minGiveParamKeys) {
      const v = p[key];
      const s = typeof v === "string" ? v : typeof v === "number" && Number.isFinite(v) ? String(v) : null;
      if (s == null) continue;
      const u = poaUnits(s);
      if (u != null && u > 0n) { amount = s; units = u; source = "params"; break; }
    }
  }
  if (amount == null) { amount = V2_INTENT.minGive; units = poaUnits(amount); source = "default"; }
  return { asset: "POA", amount, units, source };
}

/**
 * Guard a v2 offer a maker is about to post (the "offer" guard). On top of validateSwapOffer it enforces the v2 rules: the want chain
 * must be a supported v2 chain, the want asset must be the chain's native asset (SOL, or ETH on ethereum/base), and want.amount must
 * be at least the v2 minimum (from params, else the documented default). Returns { ok, issues:[{code,msg}], minWant }. Pure: no
 * network, no keys, nothing signed. params is an optional GET /api/params object.
 */
export function validateV2Offer({ amount, want, expiresTs, ts, params } = {}) {
  const base = validateSwapOffer({ amount, want, expiresTs, ts });
  const issues = base.issues.slice();
  const push = (code, msg) => issues.push({ code, msg });
  const w = want || {};
  const c = CHAIN_OF(w.chain);
  const min = v2MinWant(c, params);
  const give = v2MinGive(params);
  if (!V2_INTENT.chains.includes(c)) {
    push("chain_unsupported", "v2 offers support solana, ethereum and base only");
  } else {
    // the native asset must be PRESENT and the chain's native asset; a missing asset must not pass the rule
    const wantAsset = String(w.asset ?? "").toUpperCase();
    if (wantAsset !== min.asset) push("v2_non_native_want", `a v2 offer must want native ${min.asset} on ${c}`);
    const askNow = validateSwapAsk({ chain: c, asset: w.asset, amount: w.amount });
    if (askNow.ok && min.units != null && askNow.units < min.units) {
      push("v2_want_below_min", `want is below the v2 minimum of ${min.amount} ${min.asset} on ${c} (${min.source})`);
    }
  }
  // the POA give must lock at least the v2 minimum (only checked when the POA amount itself parsed; a bad amount is already flagged)
  const giveUnits = poaUnits(typeof amount === "string" ? amount : "");
  if (giveUnits != null && give.units != null && giveUnits < give.units) {
    push("v2_give_below_min", `POA give is below the v2 minimum of ${give.amount} POA (${give.source})`);
  }
  return { ok: issues.length === 0, issues, minWant: min, minGive: give };
}

/**
 * Guard a maker cancel of an unfilled v2 offer (the "cancel" guard). A v2 offer can be cancelled only AFTER
 * expires_ts + swap_v2_settle_grace_s; an earlier cancel is refused with v2_cancel_in_grace. Reads the grace from a GET /api/params
 * object; there is no documented numeric default, so when the grace is absent this returns ok:null with reason "grace_unknown" rather
 * than guessing. Returns { ok, code, cancelAfterTs, graceS, reason }. ok:true = past the grace, ok:false = still in grace, ok:null =
 * grace unknown. Pure: no network.
 */
export function v2CancelGuard({ expiresTs, nowTs, params } = {}) {
  if (!Number.isInteger(expiresTs)) return { ok: null, code: null, cancelAfterTs: null, graceS: null, reason: "bad_expires_ts" };
  const p = params && typeof params === "object" ? params : null;
  const g = p ? p[V2_INTENT.settleGraceParam] : null;
  const graceS = typeof g === "number" && Number.isFinite(g) && Number.isInteger(g) && g >= 0 ? g
    : typeof g === "string" && /^\d+$/.test(g) ? parseInt(g, 10) : null;
  if (graceS == null) return { ok: null, code: null, cancelAfterTs: null, graceS: null, reason: "grace_unknown: read swap_v2_settle_grace_s from /api/params" };
  const cancelAfterTs = expiresTs + graceS;
  if (!Number.isInteger(nowTs)) return { ok: null, code: null, cancelAfterTs, graceS, reason: "bad_now_ts" };
  if (nowTs < cancelAfterTs) return { ok: false, code: "v2_cancel_in_grace", cancelAfterTs, graceS, reason: "still in the settle grace: cancel is refused until cancelAfterTs" };
  return { ok: true, code: null, cancelAfterTs, graceS, reason: "past the settle grace" };
}

/**
 * Validate a signed swap-fill v2 the caller built and signed themselves (NOT broadcast). Shape per go.md:
 * { type:"swap-fill", offer, v:2, proof:{ chain, ref, raw } }. This never signs and never inspects key material; it only checks the
 * envelope so the reserve builder fails closed instead of sending a misshaped body. Returns { ok, issues:[{code,msg}] }. Pure.
 */
export function validateV2Fill(signedFill) {
  const issues = [];
  const push = (code, msg) => issues.push({ code, msg });
  if (!signedFill || typeof signedFill !== "object" || Array.isArray(signedFill)) {
    push("v2_bad_request", "the signed fill must be an object");
    return { ok: false, issues };
  }
  if (signedFill.type !== "swap-fill") push("v2_bad_request", 'the signed fill type must be "swap-fill"');
  if (signedFill.v !== 2) push("v2_unknown_version", "a v2 fill must carry v: 2 (number)");
  if (!STR(signedFill.offer)) push("v2_bad_request", "the signed fill must carry the offer id as a string");
  const proof = signedFill.proof;
  if (!proof || typeof proof !== "object" || Array.isArray(proof)) {
    push("v2_bad_request", "the signed fill must carry proof { chain, ref, raw }");
  } else {
    if (!V2_INTENT.chains.includes(CHAIN_OF(proof.chain))) push("chain_unsupported", "proof.chain must be solana, ethereum or base");
    if (!STR(proof.ref)) push("v2_bad_request", "proof.ref (the payment signature / tx hash) must be a string");
    if (!STR(proof.raw)) push("v2_bad_request", "proof.raw (the base64 payment bytes) must be a string");
  }
  return { ok: issues.length === 0, issues };
}

// WS39 Round 19 round-2 (addendum 1 item 2, spec test 2): reject key-like field NAMES anywhere in the fill the SDK builds, so a
// nested proof.seed (or any key / seed / priv / secret / mnemonic / password field) can never ride along. Public-key field names
// are allowed. This reads only KEYS, never values, so nothing secret is ever inspected, logged or echoed. Returns the first
// offending key name, or null. Pure, recursive, depth-bounded by the input.
const FILL_KEYLIKE_RE = /(key|seed|priv|secret|mnemonic|password)/i;
const PUBLIC_KEY_RE = /pub(?:lic)?[_-]?key/i;
export function scanFillForKeylike(value) {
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

/**
 * Validate a FULLY SIGNED swap-fill v2 self-custody envelope, the shape the minepoa node actually verifies (go.md "Taking a v2 offer",
 * Round 10 cs_take): the validateV2Fill shape plus the signed PoA tx envelope { from, nonce, parents, ts, cid, sig }. from is a poa1
 * address, nonce an integer >= 1, parents an array (normally []), ts an integer (unix seconds), cid a non-empty chain id string
 * ("poa-mainnet-1" on mainnet) and sig a base58 ed25519 signature. Build and sign the envelope with buildV2FillEnvelope + signTx; a bare
 * { type, offer, v, proof } fill (what the old README and examples built) fails here, because the node rejects it. This never signs and
 * never inspects key material or the values of proof.raw / sig; it only checks the envelope so a take builder fails closed instead of
 * sending a body the node cannot verify. Returns { ok, issues:[{code,msg}] }. Pure.
 */
export function validateV2SignedFill(signedFill) {
  const base = validateV2Fill(signedFill);
  const issues = base.issues.slice();
  // only inspect envelope fields when the fill is an object (validateV2Fill already flagged a non-object fill)
  if (signedFill && typeof signedFill === "object" && !Array.isArray(signedFill)) {
    const push = (code, msg) => issues.push({ code, msg });
    if (!POA1_ADDR_RE.test(String(signedFill.from ?? ""))) push("v2_unsigned_fill", "the signed fill must carry from (your poa1 address)");
    if (!INT(signedFill.nonce) || signedFill.nonce < 1) push("v2_unsigned_fill", "the signed fill must carry an integer nonce >= 1");
    if (!Array.isArray(signedFill.parents)) push("v2_unsigned_fill", "the signed fill must carry parents (an array, normally [])");
    if (!INT(signedFill.ts)) push("v2_unsigned_fill", "the signed fill must carry an integer ts (unix seconds)");
    if (!STR(signedFill.cid) || signedFill.cid.length === 0) push("v2_unsigned_fill", "the signed fill must carry cid (a non-empty chain id string, poa-mainnet-1 on mainnet)");
    if (!B58_SIG_RE.test(String(signedFill.sig ?? ""))) push("v2_unsigned_fill", "the signed fill must carry sig (a base58 ed25519 signature)");
    // addendum 1 item 2: a key-like field name ANYWHERE in the fill (for example a nested proof.seed) is rejected; names only, no values.
    const keylike = scanFillForKeylike(signedFill);
    if (keylike) push("v2_keylike_field", `a key-like field name "${keylike}" is not allowed anywhere in the fill (the SDK never carries a key, seed or secret)`);
  }
  return { ok: issues.length === 0, issues };
}

/**
 * Build the self-custody reservation request: POST /api/swap-v2-intent with body { fill: <your signed swap-fill v2> }. The signed fill
 * is your authentication; the node broadcasts the payment once and writes YOUR signed fill as-is on landed. This helper neither signs
 * nor broadcasts: it only wraps an already-signed, not-broadcast fill. Throws SwapValidationError on a misshaped fill (nothing is
 * sent). Returns { method, path, body } for the client to POST. Pure: no network, no keys.
 */
export function buildV2IntentReserve(signedFill) {
  const v = validateV2Fill(signedFill);
  if (!v.ok) throw new SwapValidationError("will not reserve a v2 intent with a misshaped signed fill", { issues: v.issues });
  return { method: "POST", path: V2_INTENT.selfCustodyPath, body: { fill: signedFill } };
}

/**
 * Build the hosted bring-your-own-bytes reservation request: POST /api/hosted/swap-v2-intent with body { offer, signed_tx }. The
 * caller signs the payment from their verified address and does NOT broadcast it; the node reserves the offer and broadcasts once.
 * This helper does not sign. Throws SwapValidationError on a missing offer or a missing/oversized signed_tx (over maxSignedTxChars).
 * Returns { method, path, body }. Pure: no network, no keys.
 */
export function buildHostedV2IntentReserve({ offer, signedTx } = {}) {
  const issues = [];
  if (!STR(offer)) issues.push({ code: "v2_bad_request", msg: "offer id must be a string" });
  if (!STR(signedTx) || signedTx.length === 0) issues.push({ code: "v2_bad_request", msg: "signed_tx must be a non-empty string" });
  else if (signedTx.length > V2_INTENT.maxSignedTxChars) issues.push({ code: "v2_bad_request", msg: `signed_tx must be at most ${V2_INTENT.maxSignedTxChars} characters` });
  if (issues.length) throw new SwapValidationError("will not reserve a hosted v2 intent with a misshaped request", { issues });
  return { method: "POST", path: V2_INTENT.hostedReservePath, body: { offer, signed_tx: signedTx } };
}

// Encode one path segment for a URL (offer id). Keeps it to an ASCII-safe segment.
const seg = (s) => encodeURIComponent(String(s ?? ""));

/** The PUBLIC status path for an offer: GET /api/swap-v2-intents/<offer_id>. Returns the relative path string. Pure. */
export function v2IntentStatusPath(offerId) {
  return `${V2_INTENT.publicStatusBase}/${seg(offerId)}`;
}

/** The HOSTED status path for your own intent: GET /api/hosted/swap-v2-intent with the offer id and payment reference as query parameters. Returns the relative path with query. Pure. */
export function hostedV2IntentStatusPath({ offer, ref } = {}) {
  const q = new URLSearchParams();
  if (offer != null) q.set("offer", String(offer));
  if (ref != null) q.set("ref", String(ref));
  const s = q.toString();
  return s ? `${V2_INTENT.hostedReservePath}?${s}` : V2_INTENT.hostedReservePath;
}

// A v2 intent state holds the offer while it is reserved, broadcast or landed. dead and unknown release it.
const ACTIVE_STATES = Object.freeze(new Set(["reserved", "broadcast", "landed"]));
const KNOWN_STATES = Object.freeze(new Set(["reserved", "broadcast", "landed", "dead"]));
const asBool = (v) => v === true;
const asStr = (v, max = 200) => (typeof v === "string" ? v.slice(0, max) : null);
// Integer-strict, matching Python _as_int: a finite INTEGER number or a digit string; a fractional number (e.g. a float ttl_s) is
// rejected to null, so a malformed funds-related field never coerces to a usable value in JS when Python would drop it.
const asIntNum = (v) => (typeof v === "number" && Number.isInteger(v) ? v : typeof v === "string" && /^-?\d+$/.test(v) ? parseInt(v, 10) : null);
// A plain object (not null, not an array), matching Python isinstance(x, dict): an array reply must not read as a status object.
const isPlainObject = (v) => v != null && typeof v === "object" && !Array.isArray(v);

/** Normalize one attestations block from a status reply. Returns the shape or null. Numbers only; no float coercion of strings. */
function readAttestations(a) {
  if (!a || typeof a !== "object") return null;
  return {
    externalFinalSigners: asIntNum(a.external_final_signers),
    k: asIntNum(a.k),
    deadlineTs: asIntNum(a.deadline_ts),
    escrowOpen: typeof a.escrow_open === "boolean" ? a.escrow_open : null,
  };
}

/**
 * Normalize a single v2 intent status reply (self-custody POST answer or hosted GET answer). Returns
 * { ok, offer, ref, state, active, release, fill, fillTxid, next, why, ttlS, idempotentReplay, fillError, fillErrorKind,
 *   attestations, paused }. The raw fill is passed through UNTOUCHED (never shown or logged by this SDK). active is true while the
 *   state holds the offer (reserved/broadcast/landed). Pure, never throws.
 */
export function readV2Intent(reply) {
  const r = reply && typeof reply === "object" ? reply : {};
  const state = asStr(r.state, 20);
  const feKind = asStr(r.fill_error_kind, 20);
  return {
    ok: r.ok === true || (r.ok == null && KNOWN_STATES.has(state)),
    offer: asStr(r.offer, 200),
    ref: asStr(r.ref, 200),
    state,
    active: ACTIVE_STATES.has(state),
    release: asStr(r.release, 20),
    fill: r.fill != null ? r.fill : null, // untouched; never render or log
    fillTxid: asStr(r.fill_txid, 200),
    next: r.next != null ? r.next : null,
    why: asStr(r.why, 200),
    ttlS: asIntNum(r.ttl_s),
    idempotentReplay: asBool(r.idempotent_replay),
    fillError: asStr(r.fill_error, 200),
    fillErrorKind: feKind === "temporary" || feKind === "permanent" ? feKind : null,
    attestations: readAttestations(r.attestations),
    paused: isV2Paused(r),
  };
}

/**
 * Normalize the PUBLIC intent list reply for an offer (GET /api/swap-v2-intents/<offer_id>): an array of
 * [{ ref, taker, state, created, why?, fill? }]. Returns { ok, rows:[{ref, taker, state, active, created, why, hasFill}],
 * activeCount, spokenFor }. spokenFor is true when any row holds the offer. The raw fill is never exposed. Pure, never throws.
 */
export function readV2IntentList(reply) {
  const arr = Array.isArray(reply) ? reply : Array.isArray(reply?.intents) ? reply.intents : [];
  const objRows = arr.filter((x) => x && typeof x === "object");
  const droppedCount = arr.length - objRows.length; // non-object rows the SDK could not classify
  const rows = objRows.map((x) => {
    const state = asStr(x.state, 20);
    return {
      ref: asStr(x.ref, 200),
      taker: asStr(x.taker, 200),
      state,
      active: ACTIVE_STATES.has(state),
      created: asIntNum(x.created) ?? asStr(x.created, 40),
      why: asStr(x.why, 200),
      hasFill: x.fill != null,
    };
  });
  const activeCount = rows.filter((r) => r.active).length;
  return { ok: Array.isArray(reply) || Array.isArray(reply?.intents), rows, activeCount, spokenFor: activeCount > 0, droppedCount };
}

/**
 * True when a normalized intent list has a row the SDK cannot classify: a non-object row that was dropped, or a row whose state is not
 * in KNOWN_STATES (reserved, broadcast, landed, dead) including a missing or wrong-case state. The pre-sign guards fail closed (ok:null)
 * on such a list: one unreadable row means the "is this offer/ref free" question cannot be answered, and a false pass signs a wasted
 * v2 payment. On a normalized result that predates droppedCount the field is undefined and treated as 0 (no non-object evidence).
 */
function hasUnclassifiableRows(norm) {
  if (typeof norm.droppedCount === "number" && norm.droppedCount > 0) return true;
  return norm.rows.some((r) => !KNOWN_STATES.has(r.state));
}

/**
 * Sort a v2 fill error (from a status reply's fill_error_kind, or an error) into what to do next, per go.md:
 *   "temporary"  a halt, a busy or frozen node, a rate limit, or an operator pause: the node retries by itself (backing off up to
 *                10 min). Keep polling; do NOT re-sign.
 *   "permanent"  the nonce is used, the fill is too old (past max_tx_age_s) or past the latest checkpoint cutoff: re-SIGN the fill
 *                (same proof, your next nonce, a fresh ts) and POST it to the same route.
 *   null         no fill error on this reply.
 * Returns { kind, retry, resign, paused, reason }. retry = keep polling, resign = sign a new fill. A pause reports paused:true and is
 * treated as temporary unless the reply itself carries fill_error_kind:"permanent" (a pause longer than max_tx_age_s). Pure.
 */
export function classifyV2FillError(x) {
  const paused = isV2Paused(x);
  let kind = null;
  if (x && typeof x === "object") {
    const k = typeof x.fill_error_kind === "string" ? x.fill_error_kind : typeof x.body === "object" && x.body ? x.body.fill_error_kind : null;
    if (k === "temporary" || k === "permanent") kind = k;
  }
  if (kind === "permanent") return { kind, retry: false, resign: true, paused, reason: "permanent: re-sign the fill (same proof, next nonce, fresh ts) and POST it again" };
  if (kind === "temporary") return { kind, retry: true, resign: false, paused, reason: "temporary: the node retries by itself, keep polling, do not re-sign" };
  if (paused) return { kind: "temporary", retry: true, resign: false, paused: true, reason: "swaps v2 are paused: the node resumes by itself, keep polling, do not re-sign" };
  return { kind: null, retry: false, resign: false, paused: false, reason: "no fill error" };
}

/**
 * S11.5 item 6, the blocking default before building: never sign a v2 payment for an offer whose intents already hold a reserved,
 * broadcast or landed row (one payment per v2 offer). Decide from a FRESH public intent list, GET /api/swap-v2-intents/<offer_id>.
 * Pass the raw list reply (an array, or { intents: [...] }) or an already-normalized readV2IntentList result as list, plus the
 * prospective taker address and, if you already hold one, your own payment ref. Returns
 *   { ok, code, reason, spokenFor, byYou, activeCount, heldRefs }:
 *   ok true   no active intent holds the offer: safe to build and sign.
 *   ok false  code v2_offer_reserved  another taker holds it: read the list, do not sign or resend.
 *   ok false  code v2_intent_yours    an active intent is already yours: poll it, do not reserve again.
 *   ok null   the list could not be read: read GET /api/swap-v2-intents/<offer_id> before signing; never sign on an unreadable list.
 * Fail closed: an unreadable list is never a pass. Pure, never throws. The raw fill is never read. See go.md "Taking a v2 offer".
 */
export function v2PreSignGuard({ list, taker, ref } = {}) {
  const norm = list && Array.isArray(list.rows) && typeof list.activeCount === "number" ? list : readV2IntentList(list);
  if (!norm.ok) {
    return { ok: null, code: null, spokenFor: null, byYou: false, activeCount: null, heldRefs: [],
      reason: "cannot confirm the offer is free: read GET /api/swap-v2-intents/<offer_id> before signing; never sign on an unreadable intent list" };
  }
  if (hasUnclassifiableRows(norm)) {
    return { ok: null, code: null, spokenFor: null, byYou: false, activeCount: null, heldRefs: [],
      reason: "an intent row has an unknown, missing or wrong-case state (or a non-object row was dropped): read the list again before signing; never sign on an unclassifiable intent list" };
  }
  const active = norm.rows.filter((r) => r.active);
  const heldRefs = active.map((r) => r.ref).filter((r) => typeof r === "string");
  if (active.length === 0) {
    return { ok: true, code: null, spokenFor: false, byYou: false, activeCount: 0, heldRefs: [],
      reason: "no reserved, broadcast or landed intent holds this offer: safe to build and sign" };
  }
  const t = typeof taker === "string" && taker ? taker : null;
  const rf = typeof ref === "string" && ref ? ref : null;
  const byYou = active.some((r) => (t !== null && r.taker === t) || (rf !== null && r.ref === rf));
  if (byYou) {
    return { ok: false, code: "v2_intent_yours", reason: V2_RESERVE_CODES.v2_intent_yours, spokenFor: true, byYou: true, activeCount: active.length, heldRefs };
  }
  return { ok: false, code: "v2_offer_reserved", reason: V2_RESERVE_CODES.v2_offer_reserved, spokenFor: true, byYou: false, activeCount: active.length, heldRefs };
}

/**
 * S11.5 item 6, R1 (minepoa v0.159.0-ceiling-2283, poascan #323): a v2 payment ref is single-use ACROSS ALL offers. Where
 * v2PreSignGuard asks "is THIS offer free", this asks "is THIS ref unspent". Before signing a v2 payment, check a FRESH intent view
 * (which may span offers) for the payment ref you are about to use. A ref already spent by a fill, or held by a live reservation
 * (reserved, broadcast or landed) on ANY offer, must not be reused: the node refuses it with 409 v2_ref_spent and reserves nothing,
 * so the taker signs a NEW payment and retries with a fresh ref. Pass the raw list reply (an array, or { intents: [...] }) or an
 * already-normalized readV2IntentList result as list, plus the prospective payment ref. Returns
 *   { ok, code, reason, spent, newRef, matchCount }:
 *   ok true    the ref is not spent or held in this view: safe to use (the node is authoritative via the submit-path 409).
 *   ok false   code v2_ref_spent, spent true, newRef true: the ref is single-use and already spent or held; sign a NEW payment and
 *              retry with a fresh ref. Nothing is reserved by this check.
 *   ok null    the ref is missing or the list could not be read: read the intent list before signing; never sign on an unreadable
 *              list or an unknown ref.
 * Fail closed: an unreadable list or a missing ref is never a pass, and no reservation state is created (pure, reads nothing). The
 * raw fill is never read. Pure, never throws. See go.md "Taking a v2 offer" and the #366 error map (v2_ref_spent).
 */
export function v2RefSpentGuard({ list, ref } = {}) {
  const rf = typeof ref === "string" && ref ? ref : null;
  const norm = list && Array.isArray(list.rows) && typeof list.activeCount === "number" ? list : readV2IntentList(list);
  if (rf === null || !norm.ok) {
    return { ok: null, code: null, spent: null, newRef: false, matchCount: null,
      reason: rf === null
        ? "no payment ref to check: pass the ref you are about to sign, and read the fresh intent list before signing"
        : "cannot confirm the ref is unspent: read the intent list before signing; never sign on an unreadable list" };
  }
  if (hasUnclassifiableRows(norm)) {
    return { ok: null, code: null, spent: null, newRef: false, matchCount: null,
      reason: "an intent row has an unknown, missing or wrong-case state (or a non-object row was dropped): read the intent list again before signing; never sign on an unclassifiable list" };
  }
  const matches = norm.rows.filter((r) => r.ref === rf);
  const spent = matches.some((r) => r.active || r.hasFill);
  if (spent) {
    return { ok: false, code: "v2_ref_spent", reason: V2_RESERVE_CODES.v2_ref_spent, spent: true, newRef: true, matchCount: matches.length };
  }
  return { ok: true, code: null, spent: false, newRef: false, matchCount: matches.length,
    reason: "this payment ref is not spent or held in the given intent view: safe to use (the node is authoritative via the submit path)" };
}

// S11.5 item 4: reservation lifetime. A reservation holds the offer for ttl_s; a dead intent, an unknown state or a lapsed reservation
// frees it with nothing paid. A late payment can still land for up to this window, so re-reading balances before re-signing avoids a
// double pay. go.md "Taking a v2 offer (the intent path)": late-payment detection.
export const V2_LATE_PAYMENT_WINDOW_S = 259200; // 72 h

/**
 * The reservation lifetime (seconds) for a chain. Reads ttl_s from an intent reply when present (the node value in force), else the
 * per-chain documented default (900 s solana, 3600 s ethereum/base). Returns { ttlS, source } where source is "reply", "default" or
 * null for an unsupported chain. Pure: no network.
 */
export function v2ReservationTtl(chain, reply) {
  const c = CHAIN_OF(chain);
  const fromReply = isPlainObject(reply) ? asIntNum(reply.ttl_s) : null;
  if (fromReply != null && fromReply >= 0) return { ttlS: fromReply, source: "reply" };
  const def = V2_INTENT.reservationTtlS[c];
  return def == null ? { ttlS: null, source: null } : { ttlS: def, source: "default" };
}

/**
 * BLOCKER guard for taking a v2 offer: an offer whose remaining life is at or below the per-chain intent cutoff can never be reserved,
 * so a taker must refuse BEFORE signing any payment (nothing is paid). This is a hard block (ok:false, code v2_cutoff), not a soft
 * warning. cutoffS is V2_INTENT.intentCutoffS for the chain (900 s solana, 3600 s ethereum/base). takeableUntilTs is the latest nowTs at
 * which a reservation can still be made (expiresTs - cutoffS). Returns { ok, code, chain, cutoffS, remainingS, takeableUntilTs, reason }.
 * ok:true = takeable, ok:false = inside the cutoff (code v2_cutoff), ok:null = unsupported chain or a bad timestamp. Pure: no network.
 */
export function v2CutoffGuard({ expiresTs, nowTs, chain } = {}) {
  const c = CHAIN_OF(chain);
  const cutoffS = V2_INTENT.intentCutoffS[c];
  if (cutoffS == null) return { ok: null, code: "chain_unsupported", chain: c, cutoffS: null, remainingS: null, takeableUntilTs: null, reason: "v2 intents support solana, ethereum and base only" };
  if (!Number.isInteger(expiresTs)) return { ok: null, code: null, chain: c, cutoffS, remainingS: null, takeableUntilTs: null, reason: "bad_expires_ts" };
  const takeableUntilTs = expiresTs - cutoffS;
  if (!Number.isInteger(nowTs)) return { ok: null, code: null, chain: c, cutoffS, remainingS: null, takeableUntilTs, reason: "bad_now_ts" };
  const remainingS = expiresTs - nowTs;
  if (remainingS <= cutoffS) return { ok: false, code: "v2_cutoff", chain: c, cutoffS, remainingS, takeableUntilTs, reason: `the offer expires within the ${cutoffS} s intent cutoff on ${c}: it cannot be taken` };
  return { ok: true, code: null, chain: c, cutoffS, remainingS, takeableUntilTs, reason: "takeable: more than the intent cutoff remains" };
}

/**
 * The reservation LIFECYCLE view of a v2 intent, from a status reply (self-custody POST answer, hosted GET answer or one public list
 * row) plus the chain and the current time. Computes reservedUntilTs = created + ttl_s (ttl from the reply, else the per-chain default),
 * the seconds left, whether the reservation has expired and whether it still holds the offer. A dead intent, an unknown state or a
 * lapsed reservation (state "reserved" past its ttl) FREES the offer: nothing was paid and the caller may sign a fresh payment. FUNDS
 * SAFETY: even a freed or dead intent can gain a late fill for up to V2_LATE_PAYMENT_WINDOW_S (72 h), so the freed guidance tells the
 * caller to re-read balances and the intent list before re-signing, to avoid paying twice. A broadcast or landed intent is NOT freed by
 * ttl expiry (the payment is already out): poll it to settlement, never re-sign. createdTs may be passed explicitly or read from the
 * reply (created / reserved_at / created_ts). Returns { ok, state, active, holdsOffer, freed, createdTs, ttlS, ttlSource,
 * reservedUntilTs, remainingS, expired, lateFillWindowS, lateFillPossible, guidance }. Pure: no network, no keys, nothing signed.
 */
export function v2ReservationLife({ reply, chain, nowTs, createdTs } = {}) {
  const r = isPlainObject(reply) ? reply : null;
  const state = asStr(r?.state, 20);
  const { ttlS, source: ttlSource } = v2ReservationTtl(chain, r);
  const created = Number.isInteger(createdTs) ? createdTs
    : r ? (asIntNum(r.created) ?? asIntNum(r.reserved_at) ?? asIntNum(r.created_ts)) : null;
  const reservedUntilTs = created != null && ttlS != null ? created + ttlS : null;
  const now = Number.isInteger(nowTs) ? nowTs : null;
  const remainingS = reservedUntilTs != null && now != null ? reservedUntilTs - now : null;
  const expired = remainingS != null ? remainingS <= 0 : null;
  const active = ACTIVE_STATES.has(state);
  // A reserved intent lapses when its ttl passes; broadcast/landed keep the offer regardless of ttl (the payment is already out).
  const reservedLapsed = state === "reserved" && expired === true;
  const holdsOffer = active && !reservedLapsed;
  const freed = state === "dead" || reservedLapsed || (state != null && !KNOWN_STATES.has(state)) || (!active && expired === true);
  const reread = "Re-read balances and the intent list first (a prior payment can still land for up to 72 h), then sign a fresh payment.";
  let guidance;
  if (state === "dead") guidance = `dead: offer released, nothing paid. ${reread}`;
  else if (reservedLapsed) guidance = `reservation lapsed: offer released, nothing paid. ${reread}`;
  else if (state === "reserved") guidance = "reserved: you hold the offer until reservedUntilTs. Broadcast your signed payment through the intent path before then; do not broadcast it yourself.";
  else if (state === "broadcast" || state === "landed") guidance = `${state}: your payment is out. Poll the intent to settlement; never re-sign (that would pay twice).`;
  else if (freed) guidance = `no active reservation: the offer is free. ${reread}`;
  else guidance = "unknown reservation state: poll the intent list before acting.";
  return {
    ok: r != null,
    state, active, holdsOffer, freed,
    createdTs: created ?? null, ttlS, ttlSource,
    reservedUntilTs, remainingS, expired,
    lateFillWindowS: V2_LATE_PAYMENT_WINDOW_S,
    lateFillPossible: freed === true,
    guidance,
  };
}

// S11.5 item 3: the HOSTED take split for a swap v2 (attested release) offer. go.md "Taking a v2 offer" and operator comment 42881.
// Two hosted ways to take a v2 offer, by how the account authenticates, plus one that cannot: a vault (bearer) account lets the node
// build and pay, an own-verified-address account brings its own signed (NOT broadcast) payment, and a pk_-only account must opt a
// mining address into a vault first. These are the fixed paths this split names. intentPath is the same route as
// V2_INTENT.hostedReservePath (kept here so the split reads whole). PURE: no network, no keys, nothing signed or broadcast.
export const HOSTED_V2 = Object.freeze({
  takePath: "/api/hosted/swap-take",        // vault (bearer) account: the node builds the payment and pays it; a pk_ key alone 401s
  intentPath: "/api/hosted/swap-v2-intent", // own verified address: POST { offer, signed_tx }, then poll this route (bring your bytes)
  linkAutoPath: "/api/link-auto",           // pk_-only: opt the mining address into a vault first (go.md "already mining?" option a)
});

// The route labels hostedV2Decision returns. A route is a label, not a refusal; a refusal instead carries a HOSTED_V2_CODES reason.
export const HOSTED_V2_ROUTES = Object.freeze({
  vaultTake: "hosted_vault_take",   // POST /api/hosted/swap-take { offer }, bearer
  byoIntent: "hosted_byo_intent",   // POST /api/hosted/swap-v2-intent { offer, signed_tx }, then poll
  v1Hosted: "v1_hosted",            // not a v2 offer: take it through the v1 hosted flow (not this split)
});
// The refusal reason codes the hostedV2Decision and buildHostedV2SwapTake refusals return, each mapped to a one-line explanation.
export const HOSTED_V2_CODES = Object.freeze({
  hosted_vault_required: "this is a pk_-only account: a hosted take of a v2 offer needs a vault. Opt a mining address into a vault first (go.md \"EXISTING ACCOUNTS: already mining?\" option (a)), then POST /api/link-auto to link it. Never share, paste or send your key.",
  own_verified_use_byo_intent: "an own verified-address account does NOT use the bearer-only /api/hosted/swap-take: it signs its own payment (do NOT broadcast) and reserves via POST /api/hosted/swap-v2-intent. Route with hostedV2Decision and build the body with buildHostedV2IntentReserve.",
  swap_v2_unverified: "the offer version could not be read: resolve it from GET /api/explorer/tx/<offer> before a hosted take (fail closed, do not assume v1).",
  not_v2_offer: "not a v2 offer: take it through the v1 hosted flow, not the v2 intent split.",
  chain_unsupported: "v2 hosted takes support solana, ethereum and base only.",
});

// Resolve a v2 verdict from an offer input without a network read. true = v2, false = not v2, null = unknown (caller must resolve
// from GET /api/explorer/tx). Accepts a bare offer-id string (always unknown), or an object carrying isV2 / v / version / release.
function offerIsV2(offer) {
  if (offer == null || typeof offer === "string") return null;
  if (typeof offer !== "object") return null;
  if (typeof offer.isV2 === "boolean") return offer.isV2;
  const v = offer.v ?? offer.version;
  if (v === 2 || v === "2") return true;
  if (typeof v === "number" || (typeof v === "string" && /^\d+$/.test(v))) return false; // a known non-2 version
  if (typeof offer.release === "string" && offer.release) return true; // a release label only exists on a v2 offer
  return null;
}

function offerIdOf(offer) {
  if (typeof offer === "string") return offer || null;
  if (offer && typeof offer === "object") return asStr(offer.id ?? offer.offer ?? offer.offer_id, 200);
  return null;
}

function offerChainOf(offer) {
  if (!offer || typeof offer !== "object") return null;
  const c = offer.chain ?? (offer.want && typeof offer.want === "object" ? offer.want.chain : null);
  return c == null ? null : CHAIN_OF(c);
}

/**
 * Decide the hosted take route for a swap v2 (attested release) offer from the account's auth capability, or refuse with guidance.
 * account = { vault?, verifiedWantLink?, auth? } where vault:true is a hosted custody (bearer) account, verifiedWantLink:true means
 * the account has a verified own address for the offer's want chain, and auth is "bearer" | "pk" | null. offer is the offer-id string
 * or an object { id, isV2 | v | version | release, chain | want:{chain} }.
 *
 * Returns { ok, route, method, path, body, pollPath, needsSignedTx, reasonCode, guidance, offerId, isV2, chain, reason }:
 *   - vault (bearer): route hosted_vault_take, POST /api/hosted/swap-take { offer }; the node builds and pays. pollPath is the public
 *     intent list. A pk_ auth on a vault account still 401s on this route, so an explicit auth:"pk" downgrades to the pk_-only refusal.
 *   - own verified address: route hosted_byo_intent, POST /api/hosted/swap-v2-intent { offer, signed_tx }. needsSignedTx is true (the
 *     caller signs the payment from the verified address and does NOT broadcast it; build the body with buildHostedV2IntentReserve),
 *     pollPath is the hosted status route.
 *   - pk_-only (neither): refuse with reasonCode hosted_vault_required and the opt-in guidance. Never asks for or prints a key.
 *   - not a v2 offer: route v1_hosted (informational). Unknown version: refuse with swap_v2_unverified (fail closed). Unsupported want
 *     chain: refuse with chain_unsupported.
 * ok is true only for a usable v2 hosted route. PURE: no network, no keys, nothing signed.
 */
export function hostedV2Decision({ offer, account } = {}) {
  const offerId = offerIdOf(offer);
  const isV2 = offerIsV2(offer);
  const chain = offerChainOf(offer);
  const a = account && typeof account === "object" ? account : {};
  const auth = typeof a.auth === "string" ? a.auth.toLowerCase() : null;
  // a vault account authenticates with a bearer token; a raw pk_ key alone cannot use swap-take (401), so auth:"pk" is never a vault
  const vault = a.vault === true && auth !== "pk";
  const verifiedWantLink = a.verifiedWantLink === true;
  const base = { ok: false, route: null, method: null, path: null, body: null, pollPath: null, needsSignedTx: false,
    reasonCode: null, guidance: null, offerId, isV2, chain };
  if (isV2 === false) {
    return { ...base, route: HOSTED_V2_ROUTES.v1Hosted, reasonCode: "not_v2_offer", reason: HOSTED_V2_CODES.not_v2_offer };
  }
  if (isV2 == null) {
    return { ...base, reasonCode: "swap_v2_unverified", reason: HOSTED_V2_CODES.swap_v2_unverified };
  }
  if (chain != null && !V2_INTENT.chains.includes(chain)) {
    return { ...base, reasonCode: "chain_unsupported", reason: HOSTED_V2_CODES.chain_unsupported };
  }
  if (vault) {
    return { ...base, ok: true, route: HOSTED_V2_ROUTES.vaultTake, method: "POST", path: HOSTED_V2.takePath,
      // WS24 leftover: with no offer id there is no per-offer status to poll. The bare /api/swap-v2-intents base is 404 on minepoa,
      // so return null rather than a path that cannot be read. Only a per-offer path is a real poll target.
      body: offerId ? { offer: offerId } : null, pollPath: offerId ? v2IntentStatusPath(offerId) : null,
      reason: "vault (bearer) account: the node builds and pays via POST /api/hosted/swap-take, then poll the intent status" };
  }
  if (verifiedWantLink) {
    return { ...base, ok: true, route: HOSTED_V2_ROUTES.byoIntent, method: "POST", path: HOSTED_V2.intentPath, needsSignedTx: true,
      pollPath: offerId ? hostedV2IntentStatusPath({ offer: offerId }) : HOSTED_V2.intentPath,
      reason: "own verified address: sign the payment yourself (do NOT broadcast), build the body with buildHostedV2IntentReserve, POST /api/hosted/swap-v2-intent, then poll it" };
  }
  return { ...base, reasonCode: "hosted_vault_required", guidance: HOSTED_V2.linkAutoPath, reason: HOSTED_V2_CODES.hosted_vault_required };
}

// Codes that say a hosted v2 reservation did not register, so nothing was broadcast and nothing was paid (safe to retry or re-sign).
const HOSTED_V2_NOTHING_PAID = Object.freeze(new Set([
  "v2_offer_reserved", "v2_intent_yours", "v2_offer_has_fill", "v2_ref_known", "v2_cutoff", "v2_paused",
  "chain_unsupported", "taker_no_verified_link", "payment_mismatch", "not_v2_offer",
  "stage_reserve_refused", "reserve_refused",
]));
// Blockhash-expiry codes: a signed Solana payment's recent blockhash lives about 1 to 2 minutes; if the hosted reserve did not go out
// in time the reservation is dead and nothing was paid, so re-sign with a fresh blockhash. The Round 17 live buys exercised the happy
// path, not an expiry, so these blockhash-expiry codes stay UNVERIFIED against a live node.
const HOSTED_V2_BLOCKHASH_EXPIRED = Object.freeze(new Set([
  "blockhash_expired", "tx_expired", "sol_blockhash_expired", "v2_blockhash_expired", "stale_blockhash",
]));

function hostedStageOf(x) {
  if (!x || typeof x !== "object") return null;
  const s = x.stage ?? (x.body && typeof x.body === "object" ? x.body.stage : null);
  return asStr(s, 40);
}

function hostedFlagOf(x, key) {
  if (!x || typeof x !== "object") return false;
  if (x[key] === true) return true;
  return !!(x.body && typeof x.body === "object" && x.body[key] === true);
}

/**
 * Classify a hosted v2 take reply or error for the three cases go.md calls out, so a caller never double-pays or re-sends blindly.
 * Returns { idempotentReplay, code, stage, nothingPaid, blockhashExpired, dead, resign, reason }:
 *   - idempotentReplay: a re-POST of swap-take for the same offer returned the same reservation (idempotent_replay true). Not a second
 *     payment: read the returned intent, do not resend.
 *   - nothingPaid: a reservation-stage refusal (a known reserve code, or stage "reserve" with ok:false): the payment never went out.
 *   - blockhashExpired / dead: a Solana blockhash expiry on a bring-your-own payment: the reservation is dead and nothing was paid;
 *     re-sign with a fresh blockhash (resign true). The blockhash-expiry codes stay UNVERIFIED (Round 17 exercised only the happy path).
 * PURE, never throws.
 */
export function classifyHostedV2Reply(x) {
  const code = codeOf(x);
  const stage = hostedStageOf(x);
  const okFalse = x && typeof x === "object" && (x.ok === false || (x.body && typeof x.body === "object" && x.body.ok === false));
  const idempotentReplay = hostedFlagOf(x, "idempotent_replay");
  const blockhashExpired = code != null && HOSTED_V2_BLOCKHASH_EXPIRED.has(code);
  const reserveRefused = (code != null && HOSTED_V2_NOTHING_PAID.has(code)) || (stage === "reserve" && okFalse === true);
  const nothingPaid = blockhashExpired || reserveRefused;
  const dead = blockhashExpired;
  const resign = blockhashExpired;
  let reason;
  if (idempotentReplay) reason = "idempotent replay: the same reservation came back, this is not a second payment, read it and do not resend";
  else if (blockhashExpired) reason = "the Solana blockhash expired before the reserve landed: the reservation is dead and nothing was paid, re-sign with a fresh blockhash";
  else if (reserveRefused) reason = "a reservation-stage refusal: nothing was broadcast and nothing was paid, it is safe to read the intent list and retry";
  else reason = "no reserve-stage, replay or blockhash-expiry signal on this reply";
  return { idempotentReplay, code, stage, nothingPaid, blockhashExpired, dead, resign, reason };
}

/**
 * S11.5 extension item 8: build the HOSTED VAULT v2 take request, POST /api/hosted/swap-take { offer }, bearer. A vault (hosted
 * custody) account lets the node build and pay the v2 payment and reserve the offer; this helper signs nothing and sends nothing, it
 * only shapes the request a bearer client POSTs. This route serves a VAULT account only: pass account to have the builder refuse a
 * non-vault account with a typed reason and no request body, never asking for or printing a key. A pk_-only account (no vault, no
 * verified want link) is refused with hosted_vault_required and the vault opt-in guidance; an own verified-address account
 * (verifiedWantLink:true, no vault) is refused with own_verified_use_byo_intent, which points at hostedV2Decision and
 * buildHostedV2IntentReserve (that account reserves via POST /api/hosted/swap-v2-intent, not this take). Use hostedV2Decision to
 * route first; call this for the vault_take branch. offer is the offer-id string or an object carrying id / offer / offer_id.
 * Returns, on a usable request,
 *   { ok:true, method:"POST", path:"/api/hosted/swap-take", body:{ offer }, auth:"bearer" }
 * and on a refused account,
 *   { ok:false, method:null, path:null, body:null, auth:"bearer", reasonCode, guidance, reason }.
 * Throws SwapValidationError on a missing offer id (nothing is sent). PURE: no network, no keys, nothing signed or broadcast.
 */
export function buildHostedV2SwapTake({ offer, account } = {}) {
  const offerId = offerIdOf(offer);
  if (!STR(offerId)) {
    throw new SwapValidationError("will not build a hosted v2 swap-take without an offer id", {
      issues: [{ code: "v2_bad_request", msg: "offer id must be a non-empty string" }],
    });
  }
  const a = account && typeof account === "object" ? account : null;
  if (a) {
    const auth = typeof a.auth === "string" ? a.auth.toLowerCase() : null;
    const vault = a.vault === true && auth !== "pk";
    const verifiedWantLink = a.verifiedWantLink === true;
    // only a vault (bearer) account uses this route: the node builds and pays. Refuse every non-vault account with a typed reason.
    if (!vault) {
      // own verified address: it reserves with its OWN signed bytes via /api/hosted/swap-v2-intent, not this bearer-only take.
      if (verifiedWantLink) {
        return { ok: false, method: null, path: null, body: null, auth: "bearer",
          reasonCode: "own_verified_use_byo_intent", guidance: HOSTED_V2.intentPath, reason: HOSTED_V2_CODES.own_verified_use_byo_intent };
      }
      // pk_-only: neither a vault nor a verified own address can take a v2 offer; refuse with the vault opt-in guidance.
      return { ok: false, method: null, path: null, body: null, auth: "bearer",
        reasonCode: "hosted_vault_required", guidance: HOSTED_V2.linkAutoPath, reason: HOSTED_V2_CODES.hosted_vault_required };
    }
  }
  return { ok: true, method: "POST", path: HOSTED_V2.takePath, body: { offer: offerId }, auth: "bearer" };
}

/**
 * S11.5 extension item 8: read a hosted vault v2 swap-take reply (POST /api/hosted/swap-take answer), the gap readV2Intent leaves. It
 * keeps stage and note, and it tells a v2 reservation from a v1 held payment so a caller never drives the v1 receipt flow on a v2 take.
 * reply may be the node body or a wrapped { status, body }; pass { status } to supply the HTTP status for an unknown refusal code.
 * Returns { ok, version, stage, state, offer, ref, release, idempotentReplay, fill, fillTxid, next, note, why, paid, refusal, guidance }:
 *   - version is "v2" when release === "attested" (or a reserved stage carries a v2 state), "v1" when stage is pending_receipt or
 *     filled with broadcast_sig, otherwise "unknown". A v1 reply is returned with version "v1" and is NEVER a v2 reservation.
 *   - idempotentReplay true: the same intent came back (never a second payment).
 *   - paid is true only when the payment is on-chain (state broadcast or landed, or a v1 held payment). A reserve-stage refusal, the
 *     three sign/take codes (take_in_progress, v2_payer_changed, vault_sign_failed) and a Solana dead state all give paid:false
 *     (nothing was broadcast, or the blockhash expired): a new take is allowed.
 *   - why is the node's dead/refusal reason kept verbatim. FUNDS: when a dead intent's why says the single-use ref was spent by a
 *     fill on ANOTHER offer, guidance says that earlier payment went to the other offer (NOT nothing) and a new take needs a fresh ref.
 *   - refusal carries the v2ErrorOf classification (kind from the code, else the HTTP status) when the reply is a refusal, else null.
 *     A bare 401 (a pk_ key on the bearer-only take route, no recognized node code) maps to the hosted_vault_required refusal with the
 *     vault opt-in guidance.
 *   - the raw fill is passed through UNTOUCHED and is never rendered or logged; the poll path for step 3 stays hostedV2IntentStatusPath.
 * PURE, never throws.
 */
export function readHostedV2SwapTake(reply, { status } = {}) {
  const outer = isPlainObject(reply) ? reply : {};
  // a wrapped { status, body } reply: read the inner body, prefer the explicit status option then the wrapper's status
  const wrapped = isPlainObject(outer.body);
  const r = wrapped ? outer.body : outer;
  const httpStatus = Number.isInteger(status) ? status : (wrapped && Number.isInteger(outer.status) ? outer.status : null);
  const stage = asStr(r.stage, 40);
  const state = asStr(r.state, 20);
  const release = asStr(r.release, 20);
  const note = asStr(r.note, 400);
  const why = asStr(r.why, 200);
  const broadcastSig = asStr(r.broadcast_sig, 200);
  const idempotentReplay = asBool(r.idempotent_replay);
  let version = "unknown";
  if (release === "attested") version = "v2";
  else if (stage === "reserved" && KNOWN_STATES.has(state)) version = "v2";
  else if (stage === "pending_receipt") version = "v1";
  else if (stage === "filled" && broadcastSig != null) version = "v1";
  else if (release != null && release !== "") version = "v2"; // a release label only exists on a v2 offer
  const code = codeOf(r);
  const nodeOkFalse = r.ok === false;
  const signStageFail = stage === "sign" || code === "vault_sign_failed" || code === "v2_payer_changed" || code === "take_in_progress";
  const reserveStageRefusal = stage === "reserve" && (nodeOkFalse || code != null);
  // a bare 401 on the bearer-only take route (a pk_ key, no recognized node code) is a vault-required refusal, not an unknown reauth.
  const is401VaultRequired = httpStatus === 401 && !(code != null && isV2ErrorCode(code));
  const isRefusal = is401VaultRequired || nodeOkFalse || reserveStageRefusal || signStageFail || (code != null && isV2ErrorCode(code));
  // map the 401 to the hosted_vault_required refusal with the vault opt-in guidance; every other refusal keeps its v2ErrorOf kind.
  const refusal = !isRefusal ? null
    : is401VaultRequired
      ? { code: "hosted_vault_required", known: true, kind: "reauth", retry: false, status: 401, fields: [], guidance: HOSTED_V2_CODES.hosted_vault_required }
      : v2ErrorOf({ code, status: httpStatus, body: r });
  // paid: the taker's payment is on-chain only when broadcast/landed (v2) or a v1 held payment (pending_receipt/filled). A reserved
  // stage holds a signed payment that is NOT broadcast; a refusal and a dead (blockhash-expired) intent paid nothing.
  let paid = false;
  if (!isRefusal && state !== "dead") {
    if (state === "broadcast" || state === "landed") paid = true;
    else if (version === "v1" && (stage === "pending_receipt" || (stage === "filled" && broadcastSig != null))) paid = true;
  }
  // FUNDS: a dead intent whose `why` says the single-use ref was spent by a fill on ANOTHER offer means that earlier payment went to
  // the other offer (it was NOT nothing); never say nothing was paid and never invite a new take without flagging where it went.
  const whyL = why ? why.toLowerCase() : "";
  const spentElsewhere = state === "dead" && why != null && why !== ""
    && (whyL.includes("spent") || whyL.includes("filled") || whyL.includes("another offer") || whyL.includes("other offer"));
  const guidance = refusal ? refusal.guidance
    : state === "dead"
      ? (spentElsewhere
          ? "this reservation is dead because the payment ref was already spent by a fill on another offer: that earlier payment went to the other offer (it was NOT nothing). To take this offer sign a NEW payment with a fresh ref."
          : "the reservation is dead (nothing was paid): a new take is allowed")
      : null;
  const ok = isRefusal ? false : (typeof r.ok === "boolean" ? r.ok : version !== "unknown");
  return {
    ok, version, stage, state,
    offer: asStr(r.offer, 200), ref: asStr(r.ref, 200), release,
    idempotentReplay,
    fill: r.fill != null ? r.fill : null, // untouched; never render or log
    fillTxid: asStr(r.fill_txid, 200),
    next: r.next != null ? r.next : null,
    note, why, paid, refusal, guidance,
  };
}

// ---------- S11.5 extension item 10: dead-fill outcome reader (released, refunded_dead_fill, settling, unknown) ----------
// go.md: a closed v2 offer reads "filled" at the node AFTER a release AND after a dead-fill refund, so filled alone is not a
// release. releaseOf / release_of calls any filled row released, which is wrong once a dead fill has refunded the maker. v2Outcome
// combines the close-record escrow refund with the node fill and the attest deadline the way #335's S11.1 fill_outcome does on the
// POAScan side, so a caller never reads a refunded dead fill as a release. Pure: no network, no keys, no money, never throws.
const _OUTCOME_CAP = 10000; // sane upper bound on a published external_final_k, matching #335 _NEAR_QUORUM_K_CAP

// A finite numeric /api/params value, or null (a bool is not a number; a non-finite float reads as absent). Mirrors #335 _i.
function _paramNum(params, key) {
  const v = params && typeof params === "object" && !Array.isArray(params) ? params[key] : undefined;
  if (typeof v !== "number" || typeof v === "boolean" || !Number.isFinite(v)) return null;
  return v;
}
// external_final_k from params as an exact integer, or null when absent, a bool, non-finite OR fractional. Mirrors #335 _integral_k:
// a fractional k is rejected (never truncated down, which would silently lower a quorum).
function _integralK(params) {
  const k = _paramNum(params, "external_final_k");
  if (k == null) return null;
  if (!Number.isInteger(k)) return null;
  return k;
}
// Distinct external-final attesters a v2 release needs: external_final_k, default 3 when absent, below 1 or non-integral; a usable
// but absurd value is capped. Mirrors #335 external_final_k (never trivially eligible, never a silently lowered quorum).
function _externalFinalK(params) {
  const k = _integralK(params);
  if (k == null || k < 1) return 3;
  return Math.min(k, _OUTCOME_CAP);
}
// True when a count of distinct qualifying external-final attesters reaches external_final_k. A non-int or negative count is never
// eligible. Mirrors #335 release_eligible.
function _releaseEligible(qualifyingCount, params) {
  if (!Number.isInteger(qualifyingCount)) return false;
  return qualifyingCount >= _externalFinalK(params);
}
// D = expires_ts + swap_v2_settle_grace_s + swap_v2_attest_window_s (the attest deadline), or null when expires_ts or a param is
// absent (never guessed). Mirrors #335 deadlines()["attest_deadline_ts"]. The intent attestations.deadline_ts is the FILL deadline,
// not D, so it is never used here.
function _attestDeadlineTs(expiresTs, params) {
  if (!Number.isInteger(expiresTs)) return null;
  const grace = _paramNum(params, "swap_v2_settle_grace_s");
  const window = _paramNum(params, "swap_v2_attest_window_s");
  if (grace == null || window == null) return null;
  return expiresTs + Math.trunc(grace) + Math.trunc(window);
}

// Does a close-record escrow refund exist for the offer? Accepts an array of refund rows, a refundsByOffer result ({ refunds }),
// a { refunds: [...] } wrapper, or a POAScan swaps row carrying { escrow_refund }. A cancel refund (source "status_refund", which
// carries its own txid) is NOT a dead fill and does not count. When offer is null, any dead-fill refund row counts.
function _hasEscrowRefund(refunds, offer) {
  let rows = [];
  if (Array.isArray(refunds)) rows = refunds;
  else if (refunds && typeof refunds === "object") {
    if (Array.isArray(refunds.refunds)) rows = refunds.refunds;
    else if (refunds.escrow_refund && typeof refunds.escrow_refund === "object") {
      rows = [{ offer: asStr(refunds.offer, 200) ?? asStr(refunds.offer_id, 200), source: "swaps_row" }];
    }
  }
  const want = offer != null ? String(offer).toLowerCase() : null;
  for (const r of rows) {
    if (!r || typeof r !== "object") continue;
    if (r.source === "status_refund") continue; // a cancel refund, not a dead fill
    const ro = r.offer ?? r.offer_id;
    const rid = ro != null ? String(ro).toLowerCase() : null;
    if (want == null) return true;
    if (rid === want) return true;
    if (rid == null && (r.source === "swaps_row" || r.source === "close_record")) return true; // keyed to the queried offer
  }
  return false;
}

// Was a refund source actually passed and checked, vs omitted? A deadline-based release is only sound when a dead-fill refund can be
// ruled out, which needs a supplied source; a missing source reads refunds_unknown, never "no refund". Accepts the same shapes as
// _hasEscrowRefund: an array (even empty, meaning checked with none for the offer), a { refunds: [...] } wrapper, or a swaps row with
// escrow_refund.
function _refundsSupplied(refunds) {
  if (Array.isArray(refunds)) return true;
  if (refunds && typeof refunds === "object") {
    if (Array.isArray(refunds.refunds)) return true;
    if (refunds.escrow_refund && typeof refunds.escrow_refund === "object") return true;
  }
  return false;
}

// Is the intent a v1 (receipt-path) read rather than a v2 attested one? A v2 read has release "attested" (or no release field on a
// bare swaps row); a v1 read carries release other than attested, a broadcast_sig, or an explicit v:1 / version 1.
function _looksV1(intent) {
  if (!intent || typeof intent !== "object") return false;
  const rel = asStr(intent.release, 20);
  if (rel != null && rel.toLowerCase() !== "attested") return true;
  if (typeof intent.broadcast_sig === "string" && intent.broadcast_sig) return true;
  const v = intent.v ?? intent.version;
  if (v === 1 || v === "1" || v === "v1") return true;
  return false;
}

// Node "filled" from a swaps row (state === "filled"), a releaseOf result (released === true) or a top-level filled flag.
function _nodeFilled(intent) {
  if (!intent || typeof intent !== "object") return false;
  const state = asStr(intent.state, 20);
  if (state != null && state.toLowerCase() === "filled") return true;
  if (intent.released === true) return true;
  if (intent.filled === true) return true;
  return false;
}
// Fill txids off the intent: fillTxids / fill_txids (an array of non-empty strings), or a single fill_txid / fillTxid.
function _fillTxids(intent) {
  if (!intent || typeof intent !== "object") return [];
  const a = Array.isArray(intent.fillTxids) ? intent.fillTxids : Array.isArray(intent.fill_txids) ? intent.fill_txids : null;
  if (a) return a.filter((x) => typeof x === "string" && x);
  const one = asStr(intent.fill_txid, 200) ?? asStr(intent.fillTxid, 200);
  return one ? [one] : [];
}
// The qualified external-final attester count (NOT payment_attestations, which counts every non-maker/taker attester whatever the
// check: go.md). Read from a published qualified field or an attestations block. An exact integer, else null.
function _qualifyingCount(intent) {
  if (!intent || typeof intent !== "object") return null;
  const direct = asIntNum(intent.qualified_attestations ?? intent.qualifiedAttestations);
  if (direct != null) return direct;
  const att = intent.attestations;
  if (att && typeof att === "object") {
    return asIntNum(att.qualified_attestations ?? att.external_final_signers ?? att.externalFinalSigners);
  }
  return null;
}

/**
 * S11.5 extension item 10: the outcome of a v2 attested offer that already carries a final fill, read-only and pure. Tells a true
 * release from a dead-fill refund, which releaseOf cannot: a closed v2 offer reads "filled" at the node after BOTH. Mirrors #335's
 * S11.1 fill_outcome and uses the same outcome names.
 *
 * Inputs (all optional): offer (64-hex id, matches the refund rows); intent (a minepoa /api/swaps/<id> row, a releaseOf result, or a
 * readV2Intent result: supplies node fill, fill txids, expires_ts and a qualified external-final count); refunds (an array of refund
 * rows, a refundsByOffer result, or a swaps row with escrow_refund); balances (optional maker/taker balance view, corroboration only,
 * NEVER overrides the close-record evidence); params (GET /api/params, for external_final_k and the settle/attest windows); nowTs
 * (epoch seconds).
 *
 * Returns { outcome, released, refunded, settling, deadlineTs, source, reason } where outcome is "released", "refunded_dead_fill",
 * "settling" or "unknown".
 *  - "refunded_dead_fill": a close escrow_refund names the offer. Wins over everything: a refund and a late release cannot both
 *    happen, and the ledger refund is authoritative even while the node still reads filled.
 *  - "released": v2, node filled WITH fill txids, and EITHER the qualified external-final count reached external_final_k (direct
 *    proof, no refund source needed) OR the attest deadline D plus swap_v2_att_skew_s passed AND a checked refund source was supplied
 *    and named no refund. attestations.escrow_open false alone is NOT proof. A stale node read (filled, no fill txids) never releases.
 *  - "settling": a v2 fill neither refunded nor released yet. Missing params (D or skew unknown, count unknown) give settling, not
 *    released; and a deadline-based release with no refund source passed reads settling (reason refunds_unknown), never released.
 *  - "unknown": a v1 offer (reason not_v2) or no usable intent (reason no_intent).
 * releaseOf is unchanged; for a v2 offer it must not be used alone (see its doc note).
 */
export function v2Outcome({ offer = null, intent = null, refunds = null, balances = null, params = null, nowTs = null } = {}) {
  void balances; // corroboration only; the close-record evidence is authoritative and balances never override it
  const deadlineTs = intent && typeof intent === "object" ? _attestDeadlineTs(asIntNum(intent.expires_ts ?? intent.expiresTs), params) : null;
  const base = { deadlineTs };
  if (_looksV1(intent)) {
    return { outcome: "unknown", released: false, refunded: false, settling: false, ...base, source: "version", reason: "not_v2" };
  }
  if (_hasEscrowRefund(refunds, offer)) {
    return { outcome: "refunded_dead_fill", released: false, refunded: true, settling: false, ...base, source: "close_record", reason: "escrow refunded to the maker (dead fill: too few qualifying external-final attesters by the deadline)" };
  }
  if (!intent || typeof intent !== "object") {
    return { outcome: "unknown", released: false, refunded: false, settling: false, ...base, source: "no_intent", reason: "no_intent: pass a swaps row, a releaseOf result or a readV2Intent result" };
  }
  if (!_nodeFilled(intent)) {
    return { outcome: "settling", released: false, refunded: false, settling: true, ...base, source: "node", reason: "not filled yet" };
  }
  if (_fillTxids(intent).length === 0) {
    return { outcome: "settling", released: false, refunded: false, settling: true, ...base, source: "node", reason: "filled but no fill txids yet (a stale node read never reads released)" };
  }
  const now = asIntNum(nowTs);
  // Quorum first: a qualifying external-final count reaching external_final_k is direct proof of a release (a dead fill is too FEW
  // qualifying attesters by the deadline), so it stands on its own and needs no refund source.
  if (_releaseEligible(_qualifyingCount(intent), params)) {
    return { outcome: "released", released: true, refunded: false, settling: false, ...base, source: "attestations", reason: "qualified external-final count reached external_final_k: released" };
  }
  // Deadline path: a release inferred from "nobody refunded by the deadline". go.md lands a dead-fill refund at the first close later
  // than D plus swap_v2_att_skew_s, so between D and that close a filled row with no refund row yet can still be a pending dead-fill
  // refund. Clear the deadline only at D + swap_v2_att_skew_s; the skew is read from params and a missing skew keeps settling (never
  // guessed). The quorum path above is unaffected by the skew. (Fail-closed reading, stricter than #335 fill_outcome which releases
  // at plain D; the spec owner can confirm the intended mirror.)
  const skew = _paramNum(params, "swap_v2_att_skew_s");
  const deadlinePassed = deadlineTs != null && skew != null && now != null && now >= deadlineTs + Math.trunc(skew);
  if (deadlinePassed) {
    // The inference "released because nobody refunded" is only sound with a checked refund source. Without one we cannot rule out a
    // dead-fill refund that the node still reads as filled, so fail closed to settling rather than read a refunded dead fill as a
    // release.
    if (!_refundsSupplied(refunds)) {
      return { outcome: "settling", released: false, refunded: false, settling: true, ...base, source: "refunds", reason: "refunds_unknown: pass a checked refund source (refundsByOffer or the close escrow_refunds); a deadline release cannot be read without one" };
    }
    return { outcome: "released", released: true, refunded: false, settling: false, ...base, source: "deadline", reason: "attest deadline D plus swap_v2_att_skew_s passed with a checked refund source and no refund: released" };
  }
  return { outcome: "settling", released: false, refunded: false, settling: true, ...base, source: "node", reason: "filled, no refund, deadline (D plus skew) not passed or unknown and no qualifying quorum yet" };
}

// S11.5 item 7 (operator pause). go.md: an operator pause (code v2_paused) stops NEW reservations (no reserve, no broadcast, no fill
// while paused). A held fill the node is still retrying stays temporary until it ages past max_tx_age_s (documented 1800 s, the value
// in force is operator-tunable via GET /api/params max_tx_age_s), at which point it is permanent and must be RE-SIGNED while the offer
// is still open. swap_v2_paused is the optional /api/params flag that reports a pause before any error reply comes back.
export const V2_MAX_TX_AGE_S = 1800;
export const V2_MAX_TX_AGE_PARAM = "max_tx_age_s";
export const V2_PAUSED_PARAM = "swap_v2_paused";

// Shared operator-pause read: a pause reported either by a status/error reply (code v2_paused) or by the swap_v2_paused flag on a GET
// /api/params object. v2ReservePauseGuard and v2PauseHeldDecision both read it so the params flag is honored identically. Pure.
function v2PausedFrom(state, params) {
  const p = isPlainObject(params) ? params : null;
  const flag = p ? p[V2_PAUSED_PARAM] : undefined;
  const paramPaused = flag === true || flag === "true" || flag === 1 || flag === "1";
  return isV2Paused(state) || paramPaused;
}

/**
 * The v2 held-fill max age in seconds: the value in force from a GET /api/params object when present (operator-tunable), else the
 * documented default (1800). A held fill older than this is stale and the node reports it permanent. Pure: no network.
 */
export function v2MaxTxAgeS(params) {
  const p = isPlainObject(params) ? params : null;
  const g = p ? p[V2_MAX_TX_AGE_PARAM] : null;
  const n = typeof g === "number" && Number.isFinite(g) && Number.isInteger(g) && g > 0 ? g
    : typeof g === "string" && /^\d+$/.test(g) && parseInt(g, 10) > 0 ? parseInt(g, 10) : null;
  return n != null ? n : V2_MAX_TX_AGE_S;
}

/**
 * Pre-reserve operator-pause guard: while swaps v2 are paused the node takes NO new reservation, so a taker must not build or sign a
 * payment for a new reservation. state is an optional status/error reply (or the paused code string) and params an optional GET
 * /api/params object carrying swap_v2_paused. Returns { ok, code, paused, reason }: ok:false (do not reserve) when paused, ok:true
 * otherwise. Pure: no network, no keys, nothing signed.
 */
export function v2ReservePauseGuard({ state, params } = {}) {
  const paused = v2PausedFrom(state, params);
  if (paused) return { ok: false, code: "v2_paused", paused: true, reason: "swaps v2 are paused: no new reservation is taken, do not build or sign a payment" };
  return { ok: true, code: null, paused: false, reason: "not paused: a new reservation may be built" };
}

/**
 * Decide what a taker who already HOLDS an in-flight v2 fill should do while swaps v2 are paused, from the fill's age. Per go.md the
 * node resumes a paused swap by itself and keeps retrying a held fill, so a fresh held fill is temporary (keep polling, never re-sign).
 * But a held fill at or past max_tx_age_s (documented 1800 s, operator-tunable) goes stale: the node reports it permanent and it must
 * be re-signed (same proof, next nonce, fresh ts) WHILE THE OFFER IS STILL OPEN; a closed offer can no longer be taken. Inputs:
 * { state, fillTs, nowTs, offerExpiresTs?, params? } where state is a status/error reply (or the paused code), fillTs is when the held
 * fill was signed and nowTs is the caller's clock (both unix seconds). Returns
 * { paused, ageS, maxTxAgeS, stale, resign, retry, offerOpen, code, reason }. Fail closed: when paused but the age is unknown, resign
 * is false and retry is true (keep polling, never re-sign blind); and a stale fill is only re-signed when the offer is confirmed open
 * (offerOpen true), so an omitted or invalid offerExpiresTs (offerOpen null) returns resign false, retry false. This never signs. Pure.
 */
export function v2PauseHeldDecision({ state, fillTs, nowTs, offerExpiresTs, params } = {}) {
  const paused = v2PausedFrom(state, params);
  const maxTxAgeS = v2MaxTxAgeS(params);
  const ft = asIntNum(fillTs), nt = asIntNum(nowTs);
  const ageS = ft != null && nt != null && nt >= ft ? nt - ft : null;
  const et = asIntNum(offerExpiresTs);
  const offerOpen = et != null && nt != null ? nt < et : null; // null = unknown
  if (!paused) {
    return { paused: false, ageS, maxTxAgeS, stale: false, resign: false, retry: false, offerOpen, code: null, reason: "swaps v2 are not paused on this reply" };
  }
  const stale = ageS != null ? ageS >= maxTxAgeS : null;
  if (stale === true) {
    if (offerOpen === true) {
      return { paused: true, ageS, maxTxAgeS, stale: true, resign: true, retry: false, offerOpen: true, code: "v2_paused", reason: `held fill is at or past max_tx_age_s (${maxTxAgeS} s) and the offer is open: re-sign (same proof, next nonce, fresh ts)` };
    }
    if (offerOpen === false) {
      return { paused: true, ageS, maxTxAgeS, stale: true, resign: false, retry: false, offerOpen: false, code: "v2_paused", reason: "held fill is past max_tx_age_s but the offer has closed: it can no longer be taken, stop" };
    }
    return { paused: true, ageS, maxTxAgeS, stale: true, resign: false, retry: false, offerOpen: null, code: "v2_paused", reason: "held fill is past max_tx_age_s but the offer's open state is unknown (no valid offerExpiresTs): fail closed, do not re-sign until the offer is confirmed open" };
  }
  return { paused: true, ageS, maxTxAgeS, stale, resign: false, retry: true, offerOpen, code: "v2_paused", reason: stale == null ? "paused and the held fill age is unknown: keep polling, do not re-sign" : "paused but the held fill is within max_tx_age_s: the node retries by itself, keep polling" };
}
