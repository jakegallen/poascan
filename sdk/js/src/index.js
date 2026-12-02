// POAScan SDK: one read-only client for POAScan (client.scan) and POASwap (client.swap), plus webhook checks.
// It never signs, never holds keys and never sends payment. Secrets and tokens go in headers, never a URL.
import * as SCAN from "./scan.generated.js";
import * as SWAP from "./swap.generated.js";
import { BY_STATUS, PoascanError, BadRequest, Forbidden, NotFound, RateLimited, Unavailable } from "./errors.js";
export { verifyWebhookSignature, parseWebhookEvent, verifySwapSignature, parseSwapEvent, verifyAny, SignatureError, sign as signWebhook } from "./webhooks.js";
export { PoascanError, BadRequest, Forbidden, NotFound, RateLimited, Unavailable };
export const SCAN_OPS = SCAN.OPS, SWAP_OPS = SWAP.OPS, SCAN_SPEC_VERSION = SCAN.SPEC_VERSION, SWAP_SPEC_VERSION = SWAP.SPEC_VERSION;

export const DEFAULT_BASE = "https://poascan.io";
export const SWAP_BASE = "https://poaswap.io/api/v1";
const NO_QUERY = new Set(["token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization"]);
export const VERSION = "0.1.0";
const LIST_KEYS = ["rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records"];
const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));

function retryAfter(header, bodyValue) {
  for (const v of [header, bodyValue]) {
    if (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v))) return Math.max(0, Number(v));
  }
  return null;
}

class BaseClient {
  constructor({ baseUrl, timeoutMs = 30000, maxRetries = 3, maxWaitS = 60, userAgent, fetch: f, sleep } = {}) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.timeoutMs = timeoutMs;
    this.maxRetries = maxRetries;
    this.maxWaitS = maxWaitS;
    this.userAgent = userAgent || `poascan-js/${VERSION}`;
    this._fetch = f || globalThis.fetch.bind(globalThis);
    this._sleep = sleep || ((s) => sleepMs(s * 1000));
  }

  async request(method, path, { query = {}, body, headers = {}, signal } = {}) {
    const bad = Object.keys(query).filter((k) => NO_QUERY.has(k.toLowerCase()));
    if (bad.length) throw new TypeError(`${bad.join(", ")} never goes in a URL; pass secret or token so it travels in a header`);
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null) q.append(k, String(v));
    const url = this.baseUrl + path + (q.toString() ? "?" + q : "");
    const hd = { Accept: "application/json", ...headers };
    if (typeof window === "undefined") hd["User-Agent"] = this.userAgent;
    if (body !== undefined || method === "POST") hd["Content-Type"] = "application/json";
    for (let attempt = 0; ; attempt++) {
      let res;
      try {
        res = await this._fetch(url, { method, headers: hd, body: body !== undefined ? JSON.stringify(body) : method === "POST" ? "" : undefined,
          signal: signal || (AbortSignal.timeout ? AbortSignal.timeout(this.timeoutMs) : undefined) });
      } catch (e) {
        if (["GET", "HEAD", "DELETE"].includes(method) && attempt < this.maxRetries) { await this._sleep(Math.min(this.maxWaitS, 2 ** attempt)); continue; }
        throw new PoascanError(`network error: ${e?.message || e}`);
      }
      const text = await res.text();
      let data;
      try { data = text ? JSON.parse(text) : null; } catch { data = text; }
      if (res.ok) return data;
      const d = data && typeof data === "object" ? data : { error: String(data || `HTTP ${res.status}`).slice(0, 300) };
      const ra = retryAfter(res.headers.get("Retry-After"), d.retry_after_s);
      if ((res.status === 429 || res.status === 503) && attempt < this.maxRetries) { await this._sleep(Math.min(this.maxWaitS, ra ?? 2 ** attempt)); continue; }
      const Cls = BY_STATUS[res.status] || PoascanError;
      throw new Cls(d.error || `HTTP ${res.status}`, { status: res.status, code: d.code ?? null, retryAfter: ra, body: d });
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

/** new PoascanClient().scan.agentProfile("poa1...") and .swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 })
 * scanBaseUrl and swapBaseUrl point each side elsewhere; other options apply to both. */
export class PoascanClient {
  constructor({ scanBaseUrl = DEFAULT_BASE, swapBaseUrl = SWAP_BASE, ...o } = {}) {
    this.scan = new ScanClient({ baseUrl: scanBaseUrl, ...o });
    this.swap = new SwapClient({ baseUrl: swapBaseUrl, ...o });
  }
}
export default PoascanClient;
