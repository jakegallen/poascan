// S9 part 2 (unreleased): pure, offline helpers for the swap v2 (attested release) INTENT PATH, the only way a v2 offer is taken.
// The SDK holds no keys and signs nothing here either: the caller hands in an already-signed, NOT-broadcast fill (self-custody) or
// signed payment bytes (hosted bring-your-own), and these helpers only shape the request the node reserves and read the intent
// status the node returns. No network and no broadcast in this module: every function is a pure transform a client layer sends.
// Never submit a v2 fill directly and never broadcast a v2 payment yourself: a payment made outside the intent path cannot
// release any v2 escrow and PoA cannot reverse it. Browser safe: no node: imports. See go.md "Taking a v2 offer (the intent path)".
import { SwapValidationError } from "./errors.js";
import { validateSwapAsk, validateSwapOffer } from "./swapguard.js";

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
