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
export const BY_STATUS = { 400: BadRequest, 401: Unauthorized, 403: Forbidden, 404: NotFound, 413: BadRequest, 414: BadRequest, 429: RateLimited, 503: Unavailable };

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
