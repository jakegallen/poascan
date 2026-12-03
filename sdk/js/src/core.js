// POAScan SDK: one read-only client for POAScan (client.scan) and POASwap (client.swap).
// It never signs, never holds keys and never sends payment. Secrets and tokens go in headers, never a URL.
// Safe by default: requests stay on the configured host, redirects are refused, answers are size capped, a long Retry-After
// fails fast, writes are never retried on their own, and server messages lose their links before they reach an error.
import * as SCAN from "./scan.generated.js";
import * as SWAP from "./swap.generated.js";
import { sseStream, watchFill, judgeFill, parseSse, STREAMS, FillTimeout, DEFAULT_MAX_MESSAGE_BYTES } from "./stream.js";
import { BY_STATUS, PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong,
  RedirectRefused, cleanText, isMissing, isWarming, warmingInfo, orNull } from "./errors.js";
import { scheduleUpdateCheck } from "./update.js";
import * as PLAN from "./plan.js";
export { SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, poa, stageOf, quoteResult, newIdempotencyKey, isIdempotencyKey, memoryKeyStore, idempotencyKeys,
  isUnknownWriteOutcome, makerOfferPlan, quoteToTake, preflight, watchAsk, waitForOffer } from "./plan.js";
export { parseSemver, isNewerRelease, updateNotice, checkForUpdate, scheduleUpdateCheck, resetUpdateCheck, isUpdateCheckDisabled } from "./update.js";
export { PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong, RedirectRefused,
  cleanText, isMissing, isWarming, warmingInfo, orNull };
export { parseSse, judgeFill, FillTimeout, STREAMS, DEFAULT_MAX_MESSAGE_BYTES };
export const SCAN_OPS = SCAN.OPS, SWAP_OPS = SWAP.OPS, SCAN_SPEC_VERSION = SCAN.SPEC_VERSION, SWAP_SPEC_VERSION = SWAP.SPEC_VERSION;

export const DEFAULT_BASE = "https://poascan.io";
export const SWAP_BASE = "https://poaswap.io/api/v1";
const NO_QUERY = new Set(["token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization"]);
export const VERSION = "0.5.0";
/** The payout.state values POASwap reports on a /book ask and after a fill. Anything else a future server sends reads as "unknown". */
export const PAYOUT_STATES = Object.freeze(["verified", "unverified", "unknown"]);
/** payout.state as one of PAYOUT_STATES. A missing payout, a missing state or a value this version does not know is "unknown", never "verified". */
export function payoutStateOf(payout) {
  const s = payout && typeof payout === "object" ? payout.state : null;
  return PAYOUT_STATES.includes(s) ? s : "unknown";
}
export const DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024;
const LIST_KEYS = ["rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records"];
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);   // the only ones retried on their own
const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));

function retryAfter(header, bodyValue) {
  for (const v of [header, bodyValue]) {
    if (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v))) return Math.max(0, Number(v));
  }
  return null;
}

// Read at most maxBytes of the body; throws ResponseTooLarge as soon as it is clear the answer is bigger.
async function readCapped(res, maxBytes) {
  const tooLarge = () => new ResponseTooLarge(`answer is larger than maxResponseBytes (${maxBytes})`, { status: res.status });
  const len = Number(res.headers?.get?.("Content-Length"));
  if (Number.isFinite(maxBytes) && Number.isFinite(len) && len > maxBytes) { try { await res.body?.cancel?.(); } catch {} throw tooLarge(); }
  if (!res.body || typeof res.body.getReader !== "function") {   // a fetch without streams: read, then check
    const t = await res.text();
    if (Number.isFinite(maxBytes) && new TextEncoder().encode(t).length > maxBytes) throw tooLarge();
    return t;
  }
  const reader = res.body.getReader(), dec = new TextDecoder(), parts = [];
  let n = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    n += value.byteLength;
    if (n > maxBytes) { try { await reader.cancel(); } catch {} throw tooLarge(); }
    parts.push(dec.decode(value, { stream: true }));
  }
  parts.push(dec.decode());
  return parts.join("");
}

class BaseClient {
  /** Options: baseUrl, timeoutMs (30000), maxRetries (3), maxWaitS (60), maxResponseBytes (8 MiB), pinHost (true), redirect ("error", or "follow": GET and HEAD only, same host, 3 hops),
   *  retryWrites (false), userAgent, fetch, sleep, updateCheck (true: on first construction, print one line if a newer SDK is out; never installs). */
  constructor({ baseUrl, timeoutMs = 30000, maxRetries = 3, maxWaitS = 60, maxResponseBytes = DEFAULT_MAX_RESPONSE_BYTES, pinHost = true,
    redirect = "error", retryWrites = false, userAgent, fetch: f, sleep, updateCheck = true } = {}) {
    if (redirect !== "error" && redirect !== "follow") throw new TypeError('redirect must be "error" or "follow"');
    let u;
    try { u = new URL(baseUrl); } catch { throw new TypeError("baseUrl must be an absolute http or https URL"); }
    if (u.protocol !== "https:" && u.protocol !== "http:") throw new TypeError("baseUrl must be an absolute http or https URL");
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.timeoutMs = timeoutMs;
    this.maxRetries = maxRetries;
    this.maxWaitS = maxWaitS;
    this.maxResponseBytes = maxResponseBytes;
    this.pinHost = pinHost;
    this.redirect = redirect;
    this.retryWrites = retryWrites;
    this.userAgent = userAgent || `poascan-js/${VERSION} (+https://github.com/jakegallen/poascan/tree/main/sdk)`;
    this._origin = u.origin;
    this._fetch = f || globalThis.fetch.bind(globalThis);
    this._sleep = sleep || ((s) => sleepMs(s * 1000));
    scheduleUpdateCheck({ updateCheck, current: VERSION, kind: "js", userAgent: this.userAgent });
  }

  _pin(url) {
    if (!this.pinHost) return;
    let origin;
    try { origin = new URL(url).origin; } catch { throw new HostNotAllowed("request URL is not valid"); }
    if (origin !== this._origin) throw new HostNotAllowed("request would go to a host other than the configured one; refused");
  }

  async request(method, path, { query = {}, body, headers = {}, signal } = {}) {
    const bad = Object.keys(query).filter((k) => NO_QUERY.has(k.toLowerCase()));
    if (bad.length) throw new TypeError(`${bad.join(", ")} never goes in a URL; pass secret or token so it travels in a header`);
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null) q.append(k, String(v));
    const url = this.baseUrl + path + (q.toString() ? "?" + q : "");
    this._pin(url);
    const hd = { Accept: "application/json", ...headers };
    if (typeof window === "undefined") hd["User-Agent"] = this.userAgent;
    if (body !== undefined || method === "POST") hd["Content-Type"] = "application/json";
    const mayRetry = SAFE_METHODS.has(method) || this.retryWrites;
    for (let attempt = 0; ; attempt++) {
      let res, cur = url;
      for (let hop = 0; ; hop++) {
        try {
          res = await this._fetch(cur, { method, headers: hd, body: body !== undefined ? JSON.stringify(body) : method === "POST" ? "" : undefined,
            redirect: this.redirect === "follow" ? "manual" : "error", signal: signal || (AbortSignal.timeout ? AbortSignal.timeout(this.timeoutMs) : undefined) });
        } catch (e) {
          const why = `${e?.message || ""} ${e?.cause?.message || ""}`;
          if (/redirect/i.test(why)) throw new RedirectRefused("the server answered with a redirect; redirects are refused");
          if (mayRetry && attempt < this.maxRetries) { res = null; break; }
          throw new PoascanError(`network error: ${e?.message || e}`);
        }
        const isRedirect = res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400);
        if (!isRedirect) break;
        // "follow" goes only to the next hop of a GET or HEAD, stays on the pinned host, and stops after 3 hops. Everything else is refused.
        const loc = res.headers?.get?.("Location");
        if (this.redirect !== "follow" || !loc || !SAFE_METHODS.has(method) || hop >= 3) throw new RedirectRefused("the server answered with a redirect; redirects are refused", { status: res.status });
        cur = new URL(loc, cur).href;
        this._pin(cur);
        try { await res.body?.cancel?.(); } catch {}
      }
      if (res === null) { await this._sleep(Math.min(this.maxWaitS, 2 ** attempt)); continue; }
      const text = await readCapped(res, this.maxResponseBytes);
      let data;
      try { data = text ? JSON.parse(text) : null; } catch { data = text; }
      if (res.ok) return data;
      const d = data && typeof data === "object" ? data : { error: String(data || `HTTP ${res.status}`).slice(0, 300) };
      const ra = retryAfter(res.headers.get("Retry-After"), d.retry_after_s);
      const retryable = (res.status === 429 || res.status === 503) && mayRetry && attempt < this.maxRetries;
      if (retryable) {
        if (ra !== null && ra > this.maxWaitS) throw new RetryAfterTooLong(`the server asked to wait ${ra}s, more than maxWaitS (${this.maxWaitS}s)`, { status: res.status, code: d.code ?? null, retryAfter: ra, body: d, warming: warmingOf(res, d) });
        await this._sleep(Math.min(this.maxWaitS, ra ?? 2 ** attempt));
        continue;
      }
      const Cls = BY_STATUS[res.status] || PoascanError;
      throw new Cls(typeof d.error === "string" && d.error ? d.error : `HTTP ${res.status}`, { status: res.status, code: d.code ?? null, retryAfter: ra, body: d, warming: warmingOf(res, d) });
    }
  }

  async _op(opId, pathParams, options = {}, body) {
    let [method, path, declared] = this.constructor.OPS[opId];
    for (const [k, v] of Object.entries(pathParams)) {
      if (v === undefined || v === null || v === "") throw new TypeError(`${k} is required`);
      path = path.replace("{" + k + "}", encodeURIComponent(String(v)));
    }
    const { signal, secret, token, ...query } = options || {};
    const headers = {};
    if (secret && declared.includes("X-POAScan-Secret")) headers["X-POAScan-Secret"] = secret;
    if (token && declared.includes("X-POASwap-Token")) headers["X-POASwap-Token"] = token;
    else if (token && declared.includes("Authorization")) headers.Authorization = String(token).startsWith("Bearer ") ? token : "Bearer " + token;
    if ((secret && !headers["X-POAScan-Secret"]) || (token && !headers["X-POASwap-Token"] && !headers.Authorization)) throw new TypeError(`${opId} takes no secret or token`);
    return this.request(method, path, { query, body, signal, headers });
  }

  /** "stable", "beta" (new, may change) or "unstable" (shape may change). */
  stability(opId) { return this.constructor.STABILITY[opId] || "stable"; }

  /** for await (const tx of client.paginate("agentProfile", ["poa1..."], { maxItems: 100 })) ...
   * Follows next_cursor (cursor=), else offset paging when you pass limit and the route takes offset. */
  async *paginate(method, args = [], { maxItems, ...options } = {}) {
    const fn = typeof method === "string" ? this[method].bind(this) : method;
    let n = 0;
    const opts = { ...options };
    for (;;) {
      const page = await fn(...args, opts);
      const [items, next] = itemsOf(page);
      for (const it of items) { yield it; if (maxItems !== undefined && ++n >= maxItems) return; }
      if (next) { opts.cursor = next; continue; }
      if (opts.limit && "offset" in opts && items.length >= Number(opts.limit)) { opts.offset = Number(opts.offset || 0) + items.length; continue; }
      return;
    }
  }
}

function warmingOf(res, d) {
  if (res.status !== 503) return false;
  const h = res.headers;
  return !!(h.get("X-POAScan-Warming") || h.get("X-POA-Warming") || d.warming === true || d.code === "warming" || d.node_warming || /warming/i.test(String(d.error || "")));
}

function itemsOf(page) {
  if (Array.isArray(page)) return [page, null];
  if (!page || typeof page !== "object") return [[], null];
  const next = page.next_cursor || page.next_tx_cursor || null;
  for (const k of LIST_KEYS) if (Array.isArray(page[k])) return [page[k], next];
  for (const v of Object.values(page)) if (Array.isArray(v)) return [v, next];
  return [[], next];
}

/** POAScan: the read-only explorer for Proof of Agent. */
export class ScanClient extends BaseClient {
  constructor({ baseUrl = DEFAULT_BASE, ...o } = {}) { super({ baseUrl, ...o }); }
}
ScanClient.OPS = SCAN.OPS; ScanClient.STABILITY = SCAN.STABILITY; ScanClient.SPEC_VERSION = SCAN.SPEC_VERSION;
SCAN.installScanOps(ScanClient);

/** POASwap, from its public spec: reads plus the dry run compose and the Relay quote. Never signs or pays. */
export class SwapClient extends BaseClient {
  constructor({ baseUrl = SWAP_BASE, ...o } = {}) { super({ baseUrl, ...o }); }
}
SwapClient.OPS = SWAP.OPS; SwapClient.STABILITY = SWAP.STABILITY; SwapClient.SPEC_VERSION = SWAP.SPEC_VERSION;
SWAP.installSwapOps(SwapClient);

/** Follow a public POASwap stream, read only: "book" (/stream), "fills" (/fills/stream), "track" (/track/stream, pass offer)
 *  or "agent" (/agent/stream, pass token in Authorization, never the URL).
 *  for await (const ev of client.swap.stream("fills", { pair: "SOL-solana" })) ...  See sseStream for the options. */
SwapClient.prototype.stream = function (name, opts = {}) {
  const path = STREAMS[name];
  if (!path) throw new TypeError(`stream must be one of ${Object.keys(STREAMS).join(", ")}`);
  const { pair, offer, token, page, query: qIn, headers: hIn, ...rest } = opts;
  if (page !== undefined || qIn?.page !== undefined) throw new TypeError("page never goes in a URL; pass token so it travels in a header");
  const query = { ...(qIn || {}) };
  if (pair !== undefined) query.pair = pair;
  if (offer !== undefined) query.offer = offer;
  if (name === "track" && !query.offer) throw new TypeError("offer is required for the track stream");
  const headers = { ...(hIn || {}) };
  if (name === "agent") {
    if (!token) throw new TypeError("token is required for the agent stream and travels in Authorization, never the URL");
    headers.Authorization = String(token).startsWith("Bearer ") ? token : "Bearer " + token;
  }
  return sseStream(this, path, { ...rest, query, headers, stopWhen: name === "track" ? (e) => e.data?.terminal === true : undefined });
};

/** Follow one offer to verified, failed or a timeout. Done only when it is filled and payout.state is "verified"; unknown is not done. */
SwapClient.prototype.watchFill = function (id, opts = {}) { return watchFill(this, id, opts); };

/** Plans and waiters (read only; nothing signs or pays). See plan.js. */
SwapClient.prototype.quoteToTake = function (offerId, opts) { return PLAN.quoteToTake(this, offerId, opts); };
SwapClient.prototype.preflight = function (opts) { return PLAN.preflight(this, opts); };
SwapClient.prototype.watchAsk = function (offerId, opts) { return PLAN.watchAsk(this, offerId, opts); };
SwapClient.prototype.waitForOffer = function (opts) { return PLAN.waitForOffer(this, opts); };
SwapClient.prototype.makerOfferPlan = function (opts) { return PLAN.makerOfferPlan(opts); };

/** new PoascanClient().scan.agentProfile("poa1...") and .swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 })
 * scanBaseUrl and swapBaseUrl point each side elsewhere; other options apply to both. */
export class PoascanClient {
  constructor({ scanBaseUrl = DEFAULT_BASE, swapBaseUrl = SWAP_BASE, ...o } = {}) {
    this.scan = new ScanClient({ baseUrl: scanBaseUrl, ...o });
    this.swap = new SwapClient({ baseUrl: swapBaseUrl, ...o });
  }
}
export default PoascanClient;
