// POAScan SDK: read-only explorer API for Proof of Agent, plus webhook helpers. https://poascan.io/llms.txt
import { OPS, SPEC_VERSION, installOps } from "./generated.js";
import { BY_STATUS, PoascanError, BadRequest, Forbidden, NotFound, RateLimited, Unavailable } from "./errors.js";
export { verifyWebhookSignature, parseWebhookEvent, SignatureError, sign as signWebhook } from "./webhooks.js";
export { PoascanError, BadRequest, Forbidden, NotFound, RateLimited, Unavailable, OPS, SPEC_VERSION };

export const DEFAULT_BASE = "https://poascan.io";
export const VERSION = "0.1.0";
const LIST_KEYS = ["rows", "items", "txs", "results", "tokens", "collections", "events", "domains", "holders", "balances", "records"];
const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));

function retryAfter(header, bodyValue) {
  for (const v of [header, bodyValue]) {
    if (v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v))) return Math.max(0, Number(v));
  }
  return null;
}

export class PoascanClient {
  /** new PoascanClient({ baseUrl: "https://poascan.io", maxRetries: 3 }) */
  constructor({ baseUrl = DEFAULT_BASE, timeoutMs = 30000, maxRetries = 3, maxWaitS = 60, userAgent, fetch: f, sleep } = {}) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.timeoutMs = timeoutMs;
    this.maxRetries = maxRetries;
    this.maxWaitS = maxWaitS;
    this.userAgent = userAgent || `poascan-js/${VERSION}`;
    this._fetch = f || globalThis.fetch.bind(globalThis);
    this._sleep = sleep || ((s) => sleepMs(s * 1000));
  }

  async request(method, path, { query = {}, body, headers = {}, signal } = {}) {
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

  _op(opId, pathParams, options = {}, body) {
    let [method, path] = OPS[opId];
    for (const [k, v] of Object.entries(pathParams)) {
      if (v === undefined || v === null || v === "") throw new TypeError(`${k} is required`);
      path = path.replace("{" + k + "}", encodeURIComponent(String(v)));
    }
    const { signal, secret, ...query } = options || {};
    return this.request(method, path, { query, body, signal, headers: secret ? { "X-POAScan-Secret": secret } : {} });
  }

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

installOps(PoascanClient);
export default PoascanClient;
