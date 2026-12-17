// Swap v2 node error map (S11.5 item 1). Pure and read-only: no network, no key, no money, no broadcast. Takes a node
// error (a PoascanError, a parsed error body, or a bare code string) and sorts a known swap v2 refusal code into a typed
// descriptor the caller routes on, carrying only the code's own safe fields (min_want and chain, min_give, cancel_after_ts,
// next_nonce). An unknown code passes through with a kind derived from the HTTP status, never from the node's untrusted
// message. This maps codes to intent; it never decides to send, retry or sign anything on its own.
import { cleanText } from "./errors.js";

// The SDK's own routing vocabulary for a v2 error, independent of the HTTP status:
//   hard      the request is wrong as sent; fix it, do not resend as is.
//   resign    the signed envelope is stale or wrong (ts, nonce or signature); re-sign with the same proof and resend.
//   conflict  a write for this offer is already in flight or the state forbids it now; read state, do not resend.
//   reserved  another taker holds the offer; wait for the reservation to end, nothing was paid.
//   mine      the caller's own intent already holds the offer; read it, do not open a second.
//   paused    the operator paused v2; new reservations are refused; wait, do not loop.
//   retryable safe to try again as sent (the node reports a transient internal failure).
//   reauth    the credential was refused; get a fresh one from the owner.
export const V2_ERROR_KINDS = Object.freeze(["hard", "resign", "conflict", "reserved", "mine", "paused", "retryable", "reauth"]);

// code -> { kind, retry, fields, guidance }. retry is true only when the node itself reports a transient, safe-to-resend
// failure. fields is the frozen list of the code's own extra fields this map surfaces. guidance is a fixed, link-free
// sentence (never the node's message). Codes and their carried fields are from minepoa go.md "SWAPS v2" and the S11 audit;
// the exact field names the node sends are UNVERIFIED and read by presence (a missing field is simply absent).
export const V2_ERROR_CODES = Object.freeze({
  v2_fill_node_only:     { kind: "hard",     retry: false, fields: [],               guidance: "the node writes the v2 fill: take through the intent path and never build or broadcast a fill yourself" },
  v2_offer_needs_v2_fill:{ kind: "hard",     retry: false, fields: [],               guidance: "this offer needs a v2 fill, which this SDK version does not build; take through the node intent path" },
  v2_want_below_min:     { kind: "hard",     retry: false, fields: ["min_want", "chain"], guidance: "the want is below the chain minimum; raise it to at least min_want" },
  v2_cancel_in_grace:    { kind: "conflict", retry: false, fields: ["cancel_after_ts"], guidance: "a v2 offer cannot be cancelled during the settle grace; wait until cancel_after_ts" },
  v2_paused:             { kind: "paused",   retry: false, fields: [],               guidance: "v2 is paused: new reservations are refused; wait for the operator, do not loop" },
  v2_release_without_v:  { kind: "hard",     retry: false, fields: [],               guidance: "a release was sent without v=2; rebuild the offer as v2" },
  v2_bad_request:        { kind: "hard",     retry: false, fields: [],               guidance: "the v2 request was rejected; fix the request, do not resend as is" },
  stale_ts:              { kind: "resign",   retry: false, fields: [],               guidance: "the signed timestamp is stale; re-sign with a fresh ts and the same proof" },
  bad_nonce:             { kind: "resign",   retry: false, fields: ["next_nonce"],   guidance: "the nonce was rejected; re-sign with next_nonce" },
  bad_sig:               { kind: "resign",   retry: false, fields: [],               guidance: "the signature was rejected; re-sign the envelope" },
  v2_pending_payment:    { kind: "conflict", retry: false, fields: [],               guidance: "a payment is already pending for this offer; read state before acting" },
  v2_payer_changed:      { kind: "hard",     retry: false, fields: [],               guidance: "the payer address changed; re-sign from the same address that reserved the offer" },
  take_in_progress:      { kind: "conflict", retry: false, fields: [],               guidance: "a take is already in progress for this offer; read state, do not resend" },
  vault_sign_failed:     { kind: "retryable",retry: true,  fields: [],               guidance: "the vault signer failed; safe to retry as sent" },
  v2_offer_reserved:     { kind: "reserved", retry: false, fields: [],               guidance: "another taker holds this offer; wait for the reservation to end, nothing was paid" },
  v2_intent_yours:       { kind: "mine",     retry: false, fields: [],               guidance: "your own intent already holds this offer; read it, do not open a second" },
  v2_ref_spent:          { kind: "hard",     retry: false, fields: [],               guidance: "this payment ref is single-use and is already spent by a fill or held by a live reservation on another offer; nothing was reserved or broadcast, sign a new payment and retry with the new ref" },
  v2_give_below_min:     { kind: "hard",     retry: false, fields: ["min_give"],     guidance: "a new v2 offer must give at least min_give; raise the give before signing (existing offers are not re-checked)" },
  // S11.5 item 11: the go.md "SWAPS v2" door codes 0.9.1 still passed through as unknown. All carry no field and never retry.
  // Reservation table doors:
  not_v2_offer:          { kind: "hard",     retry: false, fields: [],               guidance: "this is not an open v2 offer; take v1 offers through the v1 flow" },
  taker_no_verified_link:{ kind: "hard",     retry: false, fields: [],               guidance: "you have no verified link for the want chain; link first, then reserve" },
  payment_mismatch:      { kind: "hard",     retry: false, fields: [],               guidance: "the signed payment does not pay want exactly or is not from your verified address; nothing was reserved, re-sign a correct payment" },
  chain_unsupported:     { kind: "hard",     retry: false, fields: [],               guidance: "v2 intents support solana, ethereum and base only; this chain is unsupported" },
  v2_offer_has_fill:     { kind: "conflict", retry: false, fields: [],               guidance: "this offer already has a fill awaiting attestation; never pay again, read the intent state" },
  v2_ref_known:          { kind: "hard",     retry: false, fields: [],               guidance: "this payment ref was already used on this offer; sign a new payment with a fresh ref" },
  v2_cutoff:             { kind: "conflict", retry: false, fields: [],               guidance: "the offer expires within the intent cutoff and cannot be taken; pick another offer" },
  v2_no_intent:          { kind: "hard",     retry: false, fields: [],               guidance: "no such intent of yours on this offer; nothing is reserved" },
  // Offer door:
  v2_unknown_version:    { kind: "hard",     retry: false, fields: [],               guidance: "the offer version is not recognized; rebuild the offer as v2" },
  v2_inactive:           { kind: "hard",     retry: false, fields: [],               guidance: "this v2 offer is not active; it cannot be taken" },
  // Fill doors (the node writes the fill; keep polling the intent):
  v2_unregistered_ref:   { kind: "hard",     retry: false, fields: [],               guidance: "the node has not registered this ref yet; the node writes the fill, keep polling the intent" },
  v2_ref_other_taker:    { kind: "hard",     retry: false, fields: [],               guidance: "this ref belongs to another taker's intent; sign your own payment with a fresh ref" },
  v2_not_landed:         { kind: "hard",     retry: false, fields: [],               guidance: "the payment has not landed yet; the node writes the fill, keep polling the intent" },
});

const CODE_RE = /^[a-z0-9_]{3,40}$/;

// kind for an unrecognized code, from the HTTP status alone (never the node message). Mirrors classifyError's status map.
function kindForStatus(status) {
  if (status === 401) return "reauth";
  if (status === 409) return "conflict";
  if (status === 429 || status === 503) return "retryable";
  if (typeof status === "number" && status >= 500) return "retryable";
  return "hard";
}

// A whole integer from an int or an all-digit string, else null. No float: a ts or nonce is a count. A value outside the
// safe integer range is dropped, not silently rounded, so a resign never carries a wrong next_nonce (parseInt of a long
// digit string loses precision above 2**53); Python drops the same values, so the two SDKs agree.
// [0-9] not \d, and a fixed ASCII trim set (space, tab, CR, LF) via INT_WS_RE rather than String.trim(), so a resign
// field parses identically in both SDKs: String.trim() strips the BOM (﻿) that Python str.strip() keeps, and
// Python str.strip() strips C0 whitespace (\x1c) and \d accepts Unicode digits that JS does not. Pinning both to ASCII
// removes every such divergence (a next_nonce or cancel_after_ts must never differ between SDKs).
const INT_RE = /^-?[0-9]{1,19}$/;
const INT_WS_RE = /^[ \t\r\n]+|[ \t\r\n]+$/g;
function asInt(v) {
  if (typeof v === "number") return Number.isSafeInteger(v) ? v : null;
  if (typeof v === "string") {
    const s = v.replace(INT_WS_RE, "");
    if (INT_RE.test(s)) {
      const n = parseInt(s, 10);
      return Number.isSafeInteger(n) ? n : null;
    }
  }
  return null;
}

// min_want/min_give is money and must arrive as a string. A string is cleaned and kept. An integer-valued number within
// the safe integer range is accepted and written as plain integer digits (BigInt, so a large value never becomes
// "1e+21"). Any other number (fractional, NaN, Infinity, or an integer outside +/-(2**53 - 1)) is dropped: above the safe
// range a JSON number is already rounded at parse, so only a string can carry a large amount without loss, and the two
// SDKs agree. A money field is thus never lossy, exponential or non-finite.
function asAmount(v) {
  if (typeof v === "string") return cleanText(v, 40);
  if (typeof v === "number" && Number.isSafeInteger(v)) {
    try { return BigInt(v).toString(); } catch { return null; }
  }
  return null;
}

function readField(name, body) {
  const raw = body && typeof body === "object" ? body[name] : undefined;
  if (raw === undefined || raw === null) return undefined;
  if (name === "min_want" || name === "min_give") return asAmount(raw);
  if (name === "cancel_after_ts" || name === "next_nonce") return asInt(raw);
  if (name === "chain") return typeof raw === "string" ? cleanText(raw, 20) : undefined;
  return undefined;
}

// Pull code, status and body from a PoascanError, a parsed error body object, or a bare code string.
function unpack(e) {
  if (e && typeof e === "object") {
    // PoascanError-shaped: has its own code/status/body. A plain body object: read code from code or a code-shaped error.
    const body = e.body && typeof e.body === "object" ? e.body : e;
    const status = typeof e.status === "number" ? e.status : null;
    let code = typeof e.code === "string" && e.code ? e.code : null;
    if (!code && body && typeof body.code === "string" && body.code) code = body.code;
    if (!code && body && typeof body.error === "string" && CODE_RE.test(body.error)) code = body.error;
    // Never carry an unbounded or mis-shaped code from the untrusted body; an unrecognized one routes by status instead.
    if (code && !CODE_RE.test(code)) code = null;
    return { code, status, body };
  }
  if (typeof e === "string") return { code: CODE_RE.test(e) ? e : null, status: null, body: {} };
  return { code: null, status: null, body: {} };
}

/**
 * Sort a node error into a typed swap v2 descriptor. Returns:
 *   { code, known, kind, retry, status, fields, guidance }
 * known is true for a recognized v2 code (kind, retry and guidance come from V2_ERROR_CODES, fields carries only that
 * code's own fields when present). For an unknown code known is false, kind comes from the HTTP status, retry is true only
 * when that kind is "retryable", fields is empty and guidance is a fixed sentence. Pure: it reads, it never acts.
 */
export function v2ErrorOf(e) {
  const { code, status, body } = unpack(e);
  const spec = code && Object.prototype.hasOwnProperty.call(V2_ERROR_CODES, code) ? V2_ERROR_CODES[code] : null;
  if (spec) {
    const fields = {};
    for (const name of spec.fields) {
      const v = readField(name, body);
      if (v !== undefined && v !== null) fields[name] = v;
    }
    return { code, known: true, kind: spec.kind, retry: spec.retry, status, fields, guidance: spec.guidance };
  }
  const kind = kindForStatus(status);
  return { code, known: false, kind, retry: kind === "retryable", status, fields: {},
    guidance: "unrecognized swap v2 error code: route by status and read state before any resend" };
}

/** True when a code is a recognized swap v2 error code. */
export function isV2ErrorCode(code) {
  return typeof code === "string" && Object.prototype.hasOwnProperty.call(V2_ERROR_CODES, code);
}
