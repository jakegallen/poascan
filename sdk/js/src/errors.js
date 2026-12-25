// Typed errors. API error bodies are {"error": "<message>", "code": "<word>"}, plus retry_after_s on 429 and 503.
// The server's message is untrusted text: cleanText() strips links before it reaches error.message. error.body is the raw
// parsed answer, also untrusted; never render it as HTML or follow anything in it.

const URL_RES = [
  /\[([^\]\n]{0,200})\]\((?:[^)\s]|\s)*\)/g,                                   // [text](link) keeps only the text
  /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s<>"')\]]*/gi,                               // scheme://anything
  /\b(?:mailto|javascript|data|file|tel|vbscript):[^\s<>"']*/gi,
  /(?:^|(?<=[\s(]))\/\/[a-z0-9][^\s<>"')\]]*/gi,                                // //host/path
  /\bwww\.[^\s<>"')\]]*/gi,
  /\b(?:[a-z0-9-]+\.)+[a-z]{2,24}(?::\d+)?\/[^\s<>"')\]]*/gi,                   // host.tld/path
  /\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|xyz|ai|app|dev|co|me|info|link|click|top|site|online|cc|ly|gg|sh|to|tk|ru|cn|biz|club|live|pro|cloud|store|shop|wtf|fun|cfd|vip)\b(?::\d+)?/gi,
];

/** Remove links and URLs, control characters and runs of space; cut to max characters. */
export function cleanText(s, max = 300) {
  let t = String(s ?? "").replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+/g, " ");
  for (const re of URL_RES) t = t.replace(re, (m, g1) => (typeof g1 === "string" && m.startsWith("[") ? g1 : "[link removed]"));
  t = t.replace(/\s+/g, " ").trim();
  return t.length > max ? t.slice(0, max - 1) + "…" : t;
}

export class PoascanError extends Error {
  constructor(message, { status = null, code = null, retryAfter = null, body = null, warming = false } = {}) {
    super(cleanText(message));
    this.name = new.target.name;
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.body = body;
    this.warming = warming;
  }
}
export class BadRequest extends PoascanError {}
export class Forbidden extends PoascanError {}
/** 401: a missing or refused token. Not retried. */
export class Unauthorized extends PoascanError {}
export class NotFound extends PoascanError {}
export class RateLimited extends PoascanError {}
export class Unavailable extends PoascanError {}
/** The request would have gone to a host other than the client's configured base URL. Nothing was sent. */
export class HostNotAllowed extends PoascanError {}
/** The answer was bigger than maxResponseBytes. The rest was not read. */
export class ResponseTooLarge extends PoascanError {}
/** The server asked to wait longer than maxWaitS. Nothing was waited for; error.retryAfter says how long it asked. */
export class RetryAfterTooLong extends PoascanError {}
/** The server answered with a redirect and redirects are refused (the default). */
export class RedirectRefused extends PoascanError {}
/** 409: a duplicate or a write already in flight. Never retried: read the offer first. */
export class Conflict extends PoascanError {}
/** A "slot latched" or duplicate-slot answer. Hard stop: never resend into a used slot. */
export class SlotLatched extends PoascanError {}
/** A credential was refused (401). Stop writes, get a fresh credential from the owner, then start again. */
export class ReauthRequired extends Unauthorized {}
/** A write may or may not have landed (timeout, 5xx, 524, 408 job_expired). Read state; at most one retry, with the SAME Idempotency-Key. */
export class OutcomeUnknown extends PoascanError {}
/** A wait ran out before the thing it waited for happened. Nothing was written because of it. */
export class WaitTimeout extends PoascanError {}
/** A helper refused to go on (a safety check failed, a step would repeat, a check-only helper was asked to send). Nothing was sent. */
export class FlowStopped extends PoascanError {}
/** HTTP 426: the server refuses this SDK version because it is below sdk_min_supported. Never retried. Read `latest`,
 * `minSupported` and `upgrade` (the npm and pip commands) and install the update. Extends PoascanError so existing catch
 * blocks still catch it. */
export class SdkUpgradeRequired extends PoascanError {
  constructor(message, opts = {}) {
    super(message, opts);
    const b = opts.body && typeof opts.body === "object" ? opts.body : {};
    this.latest = typeof b.latest === "string" ? b.latest : null;
    this.minSupported = typeof b.min_supported === "string" ? b.min_supported : null;
    this.upgrade = b.upgrade && typeof b.upgrade === "object" ? b.upgrade : null;
  }
}
export const BY_STATUS = { 400: BadRequest, 401: Unauthorized, 403: Forbidden, 404: NotFound, 409: Conflict, 413: BadRequest, 414: BadRequest, 426: SdkUpgradeRequired, 429: RateLimited, 503: Unavailable };

/**
 * A swap ask, TTL or offer the builders refuse to sign. Extends TypeError so existing catch blocks that expect a thrown
 * TypeError from the builders still catch it. .code is "swap_validation"; .issues is the list of { code, msg } problems.
 */
export class SwapValidationError extends TypeError {
  constructor(message, { issues = [] } = {}) {
    super(cleanText(message));
    this.name = "SwapValidationError";
    this.code = "swap_validation";
    this.issues = issues;
  }
}
/**
 * A swap v2 (attested release) flow this SDK version does not build. Extends PoascanError so existing catch blocks still catch it.
 * .code is "swap_v2_unsupported". Take a v2 offer through the node intent path (POST /api/swap-v2-intent); this SDK version does not build the v2 fill yet.
 */
export class SwapV2UnsupportedError extends PoascanError {
  constructor(message = "swap v2 take goes through the node intent path (POST /api/swap-v2-intent); this SDK version does not build the v2 fill yet", { reason = null } = {}) {
    super(message, { code: "swap_v2_unsupported" });
    this.name = "SwapV2UnsupportedError";
    if (reason) this.reason = reason;
  }
}
/** True for a SwapV2UnsupportedError or any error whose code is "swap_v2_unsupported". */
export function isSwapV2Unsupported(e) {
  return e instanceof SwapV2UnsupportedError || (e && typeof e === "object" && e.code === "swap_v2_unsupported");
}

/** True when an error body or message says a slot is latched or a duplicate slot. */
export function isLatched(x) {
  const t = typeof x === "string" ? x : x && typeof x === "object" ? `${x.error ?? ""} ${x.code ?? ""} ${x.message ?? ""}` : "";
  return /slot[\s_-]*latched|latched[\s_-]*slot|nonce[_ -]?slot[_ -]?used|duplicate[\s_-]*slot/i.test(t);
}

// found:false and warming helpers

/** True for a result or error that means "no such thing": an answer with found:false, a 404, or an error whose body says found:false. */
export function isMissing(x) {
  if (x instanceof NotFound) return true;
  const b = x instanceof PoascanError ? x.body : x;
  return !!b && typeof b === "object" && b.found === false;
}

const warmOf = (o) => {
  if (!o || typeof o !== "object") return null;
  const n = o.meta?.node_warming ?? o.node_warming ?? (o.node && o.node.warming === true ? o.node : null) ?? (o.warming === true ? o : null);
  return n && typeof n === "object" ? n : n ? {} : null;
};

/** True while minepoa.com is warming up after a restart: a 503 warming error, or an answer whose meta.node_warming is set
 *  (POAScan is serving its archive). Wait for it; do not retry in a loop. */
export function isWarming(x) {
  if (x instanceof PoascanError) return !!x.warming || warmOf(x.body) !== null;
  return warmOf(x) !== null;
}

/** { phase, readyEtaSeconds, readyAt } (each null when unknown) for a warming error or answer, else null. */
export function warmingInfo(x) {
  if (!isWarming(x)) return null;
  const w = warmOf(x instanceof PoascanError ? x.body : x) || (x instanceof PoascanError ? x.body : null) || {};
  const pick = (v) => (typeof v === "string" ? cleanText(v, 60) : Number.isFinite(v) ? v : null);
  return { phase: pick(w.phase), readyEtaSeconds: pick(w.ready_eta_seconds), readyAt: pick(w.ready_at) };
}

/** Resolve a promise to null when the thing is missing (isMissing); rethrow every other error. */
export async function orNull(promise) {
  try {
    const r = await promise;
    return isMissing(r) ? null : r;
  } catch (e) {
    if (isMissing(e)) return null;
    throw e;
  }
}

const num = (v, lo = 0, hi = 86400 * 7) => {
  const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
  return typeof n === "number" && Number.isFinite(n) && n >= lo ? Math.min(n, hi) : null;
};

/**
 * Defensive reader for a minepoa or POASwap warm-up answer. Takes a 503 body (object, JSON string, plain text), an error, or a
 * { status, headers, body } shape. Never throws. Returns { warming, phase, readyEtaSeconds, retryAfterSeconds, startedAt, code }.
 * Accepts error, phase, ready_eta_seconds, retry_after_seconds (or retry_after_s), started_at, and the nested meta.node_warming form.
 * Numbers may be strings; negative or non-finite values are dropped; a huge value is capped at 7 days.
 */
export function parseWarming(x) {
  const out = { warming: false, phase: null, readyEtaSeconds: null, retryAfterSeconds: null, startedAt: null, code: null };
  try {
    let b = x instanceof PoascanError ? x.body : x && typeof x === "object" && "body" in x && !("error" in x) ? x.body : x;
    if (typeof b === "string") { try { b = JSON.parse(b); } catch { b = { error: b }; } }
    if (!b || typeof b !== "object") return x instanceof PoascanError && x.warming ? { ...out, warming: true } : out;
    const w = warmOf(b) || b;
    const text = `${b.error ?? ""} ${b.code ?? ""} ${b.phase ?? ""} ${w.phase ?? ""}`;
    const flagged = (x instanceof PoascanError && !!x.warming) || b.warming === true || !!b.node_warming || !!b.meta?.node_warming || (b.node && b.node.warming === true)
      || /loading_ledger|warming|epoch_closing|replaying|syncing/i.test(text);
    out.warming = !!flagged;
    const ph = w.phase ?? b.phase; out.phase = typeof ph === "string" ? cleanText(ph, 60) : null;
    out.code = typeof b.code === "string" ? cleanText(b.code, 60) : typeof b.error === "string" && /^[a-z_]{3,40}$/.test(b.error) ? b.error : null;
    out.readyEtaSeconds = num(w.ready_eta_seconds ?? b.ready_eta_seconds);
    out.retryAfterSeconds = num(w.retry_after_seconds ?? b.retry_after_seconds ?? w.retry_after_s ?? b.retry_after_s ?? (x instanceof PoascanError ? x.retryAfter : null));
    const st = w.started_at ?? b.started_at; out.startedAt = typeof st === "string" ? cleanText(st, 40) : num(st, 0, 1e12);
  } catch { /* never throws */ }
  return out;
}

/**
 * Sort an error into what to do next. kind is one of:
 *   "retryable"  503 warming, loading_ledger or epoch_closing, a 429, a read timeout. Wait retryAfterS (when given), then try again. Nothing was accepted.
 *   "reauth"     401: stop, get a fresh credential from the owner. Do not retry with the same one.
 *   "latched"    slot latched or duplicate slot: hard stop, never resend.
 *   "conflict"   409: do not retry, read the offer.
 *   "unknown"    a write that may have landed (timeout, 5xx other than 503, 524, 408): read state first (a grade or answer: submissionLanded), resend only if it did not land, at most once, with the SAME key.
 *   "hard"       any other 4xx or a local error: fix the request.
 * write: true means the call was a write, so a timeout is "unknown" and not "retryable".
 */
export function classifyError(e, { write = false } = {}) {
  const base = (kind, reason, extra = {}) => ({ kind, retry: kind === "retryable", retryAfterS: null, reason, ...extra });
  const body = e instanceof PoascanError ? e.body : null;
  if (e instanceof SlotLatched || isLatched(body) || isLatched(e?.message)) return base("latched", "slot latched: stop, never resend into a used slot");
  if (e instanceof Unauthorized || e?.status === 401) return base("reauth", "the credential was refused: stop writes and get a fresh one from the owner");
  const w = parseWarming(e);
  if (e?.status === 503 || w.warming) return base("retryable", w.warming ? `minepoa is warming${w.phase ? ` (${w.phase})` : ""}` : "service unavailable", { retryAfterS: w.retryAfterSeconds ?? w.readyEtaSeconds ?? num(e?.retryAfter), warming: w });
  if (e?.status === 429) return base("retryable", "rate limited or queue full: not accepted", { retryAfterS: num(e.retryAfter) });
  if (e?.status === 408) return base("unknown", "job expired or timed out: the result is unknown, read state, do not resubmit");
  if (e?.status === 409) return base("conflict", "duplicate or in flight: do not retry, read the offer");
  const net = e?.status == null && (e instanceof PoascanError || e?.name === "AbortError" || e?.name === "TimeoutError" || /timeout|timed out|network|fetch failed|ECONN|EAI_AGAIN/i.test(String(e?.message || "")));
  if (net) return write ? base("unknown", "network error or timeout on a write: it may have landed") : base("retryable", "network error or timeout");
  if (typeof e?.status === "number" && e.status >= 500) return write ? base("unknown", `HTTP ${e.status} on a write: it may have landed`) : base("retryable", `HTTP ${e.status}`);
  return base("hard", cleanText(e?.message || "request refused", 120));
}

const feeNum = (v) => { const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v; return typeof n === "number" && Number.isFinite(n) ? n : null; };

/**
 * One fee object from a reply that may carry two (a top-level fee and fill.fee) or flat fee_bp, fee_pct, fee_poa fields.
 * Returns { bp, pct, poa, usd, paidBy, basis, sources, mismatch }. Unknown parts are null. mismatch lists fields where two sources disagree.
 */
export function normalizeFee(reply) {
  const cands = [];
  const add = (src, f) => { if (f && typeof f === "object") cands.push([src, f]); };
  add("fee", reply?.fee); add("fill.fee", reply?.fill?.fee); add("summary.fee", reply?.summary?.fee); add("quote.fee", reply?.quote?.fee);
  if (reply && typeof reply === "object" && (reply.fee_bp != null || reply.fee_poa != null || reply.fee_pct != null)) add("flat", { bp: reply.fee_bp, pct: reply.fee_pct, poa: reply.fee_poa });
  if (reply && typeof reply.fee === "number") add("fee", { poa: reply.fee });
  const out = { bp: null, pct: null, poa: null, usd: null, paidBy: null, basis: null, sources: cands.map((c) => c[0]), mismatch: [] };
  for (const [, f] of cands) {
    const got = { bp: feeNum(f.bp ?? f.fee_bp), pct: feeNum(f.pct ?? f.fee_pct), poa: feeNum(f.poa ?? f.fee_poa ?? f.amount), usd: feeNum(f.usd) };
    for (const k of ["bp", "pct", "poa", "usd"]) {
      if (got[k] === null) continue;
      if (out[k] === null) out[k] = got[k]; else if (out[k] !== got[k] && !out.mismatch.includes(k)) out.mismatch.push(k);
    }
    if (!out.paidBy && typeof f.paid_by === "string") out.paidBy = cleanText(f.paid_by, 20);
    if (!out.basis && typeof f.basis === "string") out.basis = cleanText(f.basis, 200);
  }
  if (out.bp === null && out.pct !== null) out.bp = Math.round(out.pct * 100);
  if (out.pct === null && out.bp !== null) out.pct = out.bp / 100;
  return out;
}
