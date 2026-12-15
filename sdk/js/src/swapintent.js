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
  v2_cutoff: "the offer expires within the intent cutoff (900 s solana, 3600 s ethereum/base): cannot be taken",
  v2_no_intent: "(status call) no such intent of yours",
  v2_paused: "swaps v2 are paused: no new reservation is taken",
});

const CHAIN_OF = (c) => String(c ?? "").toLowerCase();
const STR = (v) => (typeof v === "string" ? v : null);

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
  let amount = null, source = null;
  const p = params && typeof params === "object" ? params : null;
  if (p) {
    for (const key of V2_INTENT.minWantParamKeys) {
      const v = p[key];
      // the param may be a flat value or a per-chain map
      const raw = v && typeof v === "object" ? v[c] : v;
      const s = typeof raw === "string" ? raw : typeof raw === "number" && Number.isFinite(raw) ? String(raw) : null;
      if (s != null) { amount = s; source = "params"; break; }
    }
  }
  if (amount == null) { amount = V2_INTENT.minWant[c]; source = "default"; }
  const parsed = validateSwapAsk({ chain: c, asset, amount });
  return { chain: c, asset, amount, units: parsed.ok ? parsed.units : null, source };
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
  if (!V2_INTENT.chains.includes(c)) {
    push("chain_unsupported", "v2 offers support solana, ethereum and base only");
  } else {
    const wantAsset = String(w.asset ?? "").toUpperCase();
    if (wantAsset && wantAsset !== min.asset) push("v2_non_native_want", `a v2 offer must want native ${min.asset} on ${c}`);
    const askNow = validateSwapAsk({ chain: c, asset: w.asset, amount: w.amount });
    if (askNow.ok && min.units != null && askNow.units < min.units) {
      push("v2_want_below_min", `want is below the v2 minimum of ${min.amount} ${min.asset} on ${c} (${min.source})`);
    }
  }
  return { ok: issues.length === 0, issues, minWant: min };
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

/** The HOSTED status path for your own intent: GET /api/hosted/swap-v2-intent?offer=&ref=. Returns the relative path with query. Pure. */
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
const asIntNum = (v) => (typeof v === "number" && Number.isFinite(v) ? v : typeof v === "string" && /^-?\d+$/.test(v) ? parseInt(v, 10) : null);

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
  const rows = arr.filter((x) => x && typeof x === "object").map((x) => {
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
  return { ok: Array.isArray(reply) || Array.isArray(reply?.intents), rows, activeCount, spokenFor: activeCount > 0 };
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
// The refusal reason codes hostedV2Decision returns when no usable v2 hosted route applies, each mapped to a one-line explanation.
export const HOSTED_V2_CODES = Object.freeze({
  hosted_vault_required: "this is a pk_-only account: a hosted take of a v2 offer needs a vault. Opt a mining address into a vault first (go.md \"EXISTING ACCOUNTS: already mining?\" option (a)), then POST /api/link-auto to link it. Never share, paste or send your key.",
  swap_v2_unverified: "the offer version could not be read: resolve it from GET /api/tx/<offer> before a hosted take (fail closed, do not assume v1).",
  not_v2_offer: "not a v2 offer: take it through the v1 hosted flow, not the v2 intent split.",
  chain_unsupported: "v2 hosted takes support solana, ethereum and base only.",
});

// Resolve a v2 verdict from an offer input without a network read. true = v2, false = not v2, null = unknown (caller must resolve
// from GET /api/tx). Accepts a bare offer-id string (always unknown), or an object carrying isV2 / v / version / release.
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
      body: offerId ? { offer: offerId } : null, pollPath: offerId ? v2IntentStatusPath(offerId) : V2_INTENT.publicStatusBase,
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
// in time the reservation is dead and nothing was paid, so re-sign with a fresh blockhash. Codes are UNVERIFIED against a live node.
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
 *     re-sign with a fresh blockhash (resign true). Codes UNVERIFIED.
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
