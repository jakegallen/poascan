// POAScan SDK: one read-only client for POAScan (client.scan) and POASwap (client.swap).
// It never signs, never holds keys and never sends payment. Secrets and tokens go in headers, never a URL.
// Safe by default: requests stay on the configured host, redirects are refused, answers are size capped, a long Retry-After
// fails fast, writes are never retried on their own, and server messages lose their links before they reach an error.
import * as SCAN from "./scan.generated.js";
import * as SWAP from "./swap.generated.js";
import { sseStream, watchFill, judgeFill, parseSse, STREAMS, FillTimeout, DEFAULT_MAX_MESSAGE_BYTES } from "./stream.js";
import { BY_STATUS, PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong,
  RedirectRefused, Conflict, SlotLatched, ReauthRequired, OutcomeUnknown, WaitTimeout, FlowStopped, SdkUpgradeRequired, isLatched, parseWarming, classifyError, normalizeFee,
  cleanText, isMissing, isWarming, warmingInfo, orNull } from "./errors.js";
import { scheduleUpdateCheck } from "./update.js";
import * as PLAN from "./plan.js";
import * as FLOW from "./flow.js";
import * as ALERTS from "./alerts.js";
import { account as accountRead } from "./account.js";
import { MakerRecords, listSwaps as listSwapsRead } from "./takes.js";
import { buildSwapsQuote } from "./swapwallet.js";
import { buildTakeStash, parseTakeStash, unsupportedStash, TAKE_STASH_PATH, ORDERS_PATH, parseOrdersRevoke, parseOrdersRevokeSubmit, unsupportedRevoke, unsupportedRevokeSubmit } from "./taker.js";
import { buildBuyPrepare, parseBuyPrepare, unsupportedBuyPrepare, BUY_PREPARE_PATH } from "./takeprep.js";
import { installMarket, SWAP_FEE_BP, noFeeOverride, fxRate, recentTrades, bestQuote, bookCost, bestOffer, bestOffers, bookDeltas, BOOK_DELTA_TYPES, BOOK_DELTAS_STREAM_PATH, deltaStreamEvent, pendingSwaps, cleanPendingTakes, MY_SWAPS_PENDING_PATH, MY_SWAPS_PENDING_MAX } from "./market.js";
import { installMakerSuite } from "./maker.js";
import { installScanSync, freshHealth, fastIndex, priceFields } from "./scan-sync.js";
export { SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, poa, stageOf, quoteResult, newIdempotencyKey, isIdempotencyKey, memoryKeyStore, idempotencyKeys,
  isUnknownWriteOutcome, makerOfferPlan, quoteToTake, preflight, offerStatusVerdict, quoteChecked, composeChecked, routedOfferIds, routedOfferGuard, watchAsk, waitForOffer, fillIdOf, fillConfirmed, attestationsOf, stuckClock, awaitingAttestationOf, awaitingAttestationReason, askPricePer1M, bestSameSideAskPx, offMarketCheck, makerAddr, swapOf, scanOf, spendablePoa, spendableFromRow, bookReadState, durableInfoOf, NONCE_REFRESH_LAMPORTS, V2_MIN_GIVE_POA } from "./plan.js";
export { OFFER_STAGES, END_STAGES, FLOW_STAGES, offerStageOf, paymentRefFrom, paymentLandedMark, broadcastOf, receiptSignedOf, window, waitUntilReady, waitFor, settlement, refundsByOffer, refundsFromRecord, refundsFromStatus, unwrapSwapRow, reclaim, createOfferSafe, onceLock, memoryLockStore,
  memoryStateStore, pollJob, redact, redactValue, redactingLogger, releaseOne, receiptGuard, takeFlow, noteTakeRef, coalesceTakeReplies, DUPLICATE_REF, fillTxidOf, takeConflictOf, takeErrorOf, redactTakeError, readMinepoaFill, MINEPOA_READ_TIMEOUT_MS, isLegacyTakingStore, migrateTakeStore,
  broadcastHeld, completeCall, signReceipt, readReceiptState, orphanPayment, orderIntents, normalizeIntent, reconcileReceiptSigned, readOfferState, offerOpenOf, checkinOutcome, pollCheckinOutcome, fillEvidence, fillOwnerOf, offerStateOfRow, consistentStage, epochWarmOf, testMarkOf, TAKE_TIMEOUT_MS, TAKER_BROADCAST_TIMEOUT_MS, DURABLE_BUILD_TTL_S,
  receiptAge, spokenForOf, dedupePendingReceipts, nextTakeReady, takePath, DURABLE_SLOT_TTL_S, DURABLE_SLOT_OBSERVED_MAX_S, SELF_CUSTODY_TAKE_UNSUPPORTED, HOSTED_V2_POLL_UNAVAILABLE, SWAP_V2_UNVERIFIED, tradeTiming, TRADE_STEPS, TRADE_STEP_MEDIANS_S, TRADE_RELEASE_MODES, SWAP_RELEASE_ON_QUORUM_AT, releaseModeOf, quorumViaOf, LOOSE_ATTESTATION_OFF_FROM_EPOCH,
  RECEIPT_READ_TIMEOUT_MS, SIGN_CALL_TIMEOUT_MS, SIGN_CALL_MIN_TIMEOUT_MS } from "./flow.js";
export { ALERT_TYPES, parseAlert, canonicalJson, alertSubscriptionBody, subscribeAlerts, alertsReplay, alertsPending, alertsGet, alertsTest, alertsRemove, verifyAlertSignature, alertEvents, onEvent } from "./alerts.js";
export { parseSemver, isNewerRelease, updateNotice, checkForUpdate, scheduleUpdateCheck, resetUpdateCheck, isUpdateCheckDisabled,
  upgradeAvailableNotice, fetchStatusVersions, swapsStatusUrl, UPGRADE_NPM, UPGRADE_PIP } from "./update.js";
export { PoascanError, BadRequest, Forbidden, Unauthorized, NotFound, RateLimited, Unavailable, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong, RedirectRefused,
  Conflict, SlotLatched, ReauthRequired, OutcomeUnknown, WaitTimeout, FlowStopped, SdkUpgradeRequired, isLatched, parseWarming, classifyError, normalizeFee,
  cleanText, isMissing, isWarming, warmingInfo, orNull };
export { parseSse, judgeFill, FillTimeout, STREAMS, DEFAULT_MAX_MESSAGE_BYTES };
export { swapTakes, rateLabel, parseMakerRecord, MakerRecords, MAKER_ADDR_RE, MAKER_PATH, SWAPS_PATH, MAKER_FRESH_S, MAKER_RETRY_S, MAKER_KEEP_S, NO_RESOLVED_TAKES, TAKE_PATHS } from "./takes.js";
export { listSwapsRead as listSwaps };
export { buildTakeStash, parseTakeStash, unsupportedStash, isStashTerminal, TAKE_STASH_PATH, TAKE_STASH_STATES, TAKE_STASH_TERMINAL, ORDERS_PATH, ORDERS_REVOKABLE_STATES, parseOrdersRevoke, parseOrdersRevokeSubmit, unsupportedRevoke, unsupportedRevokeSubmit } from "./taker.js";
export { buildBuyPrepare, parseBuyPrepare, unsupportedBuyPrepare, prepareRefused, BUY_PREPARE_PATH, PREPARE_TX_KINDS, PREPARE_REFUSAL_CODES } from "./takeprep.js";
export { checkV2PaymentShape, decodeSolanaPayment, expectedV2FeeLamports, SYSTEM_PROGRAM_ID, V2_PAYMENT_REASONS, checkV2BundledFeeShape, MEMO_PROGRAM_ID } from "./swappay.js";
export { account, parseAccount, ACCOUNT_PATH, ADDR_RE as ACCOUNT_ADDR_RE } from "./account.js";
// 0.7.6: exported at runtime (declared in index.d.ts since 0.7.4; Python already exported them), plus JS parity for multiIntentView and otherTakerIntentCheck.
export { scopePendingReceipts, fillBeatsBook, releaseOf, multiIntentView, otherTakerIntentCheck, OFFER_OPEN_STATES, W18_OBSERVED_LAG_S, SCOPED_RECEIPT_ROUTE, ORPHAN_REFUND_PATH } from "./intents.js";
export { INTENT_SETTLE_MS, INTENT_SETTLE_POLL_MS } from "./flow.js";
export { RELEASE_SOURCE } from "./timing.js";
export { swapFlowShape, SWAP_FLOW_VERSIONS, BUY_FLOW_V1_STEPS, BUY_APPROVALS_V1, BUY_FLOW_V2_STEPS, BUY_APPROVALS_V2 } from "./swapflow.js";
export const SCAN_OPS = SCAN.OPS, SWAP_OPS = SWAP.OPS, SCAN_SPEC_VERSION = SCAN.SPEC_VERSION, SWAP_SPEC_VERSION = SWAP.SPEC_VERSION;

export const DEFAULT_BASE = "https://poascan.io";
export const SWAP_BASE = "https://poaswap.io/api/v1";
const NO_QUERY = new Set(["token", "secret", "key", "api_key", "apikey", "password", "private_key", "privkey", "mnemonic", "seed", "authorization"]);
export const VERSION = "0.10.6";

/** WS31 item 3b: the SDK User-Agent. The default prepends poascan-sdk/<version> before the poascan-js/<version> token,
 * so server logs that key off either keep working. When a caller supplies a User-Agent, keep it and append
 * " poascan-sdk/<version>" only when it carries no poascan-sdk/ token already (so it is never duplicated). Pure. */
export function sdkUserAgent(userAgent, version = VERSION) {
  const tok = `poascan-sdk/${version}`;
  if (!userAgent) return `${tok} poascan-js/${version} (+https://github.com/jakegallen/poascan/tree/main/sdk)`;
  return /poascan-sdk\//.test(userAgent) ? userAgent : `${userAgent} ${tok}`;
}
export const MINEPOA_BASE = "https://minepoa.com";
export const MINEPOA_ALT_BASE = "https://minepoa.org";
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
    this.userAgent = sdkUserAgent(userAgent, VERSION);
    this._origin = u.origin;
    this._opts = { timeoutMs, maxRetries, maxWaitS, maxResponseBytes, pinHost, redirect, userAgent: this.userAgent, fetch: f, sleep, updateCheck: false };
    this._fetch = f || globalThis.fetch.bind(globalThis);
    this._sleep = sleep || ((s) => sleepMs(s * 1000));
    this._customSleep = !!sleep;
    this.upgradeNotice = null;   // WS31 item 3b: one-line upgrade_available notice (set by the quiet check), as data for agents
    scheduleUpdateCheck({ updateCheck, current: VERSION, kind: "js", userAgent: this.userAgent, base: this.baseUrl,
      onNotice: (n) => { this.upgradeNotice = n && n.notice ? n.notice : null; } });
  }

  _pin(url) {
    if (!this.pinHost) return;
    let origin;
    try { origin = new URL(url).origin; } catch { throw new HostNotAllowed("request URL is not valid"); }
    if (origin !== this._origin) throw new HostNotAllowed("request would go to a host other than the configured one; refused");
  }

  async request(method, path, { query = {}, body, headers = {}, signal, maxRetries, timeoutMs } = {}) {
    const maxR = Number.isInteger(maxRetries) && maxRetries >= 0 ? maxRetries : this.maxRetries;   // a write passes 0: it is never retried on its own
    const tMs = Number.isFinite(Number(timeoutMs)) && Number(timeoutMs) > 0 ? Number(timeoutMs) : this.timeoutMs;
    signal = withTimeoutSignal(signal, tMs);
    const bad = Object.keys(query).filter((k) => NO_QUERY.has(k.toLowerCase()));
    if (bad.length) throw new TypeError(`${bad.join(", ")} never goes in a URL; pass secret or token so it travels in a header`);
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null) q.append(k, String(v));
    const url = this.baseUrl + path + (q.toString() ? "?" + q : "");
    this._pin(url);
    const hd = { Accept: "application/json", ...headers };
    if (typeof window === "undefined") {   // a per-request User-Agent override (any capitalization) gets the same append rule; browsers cannot set it
      let perReq = headers["User-Agent"];   // an exact User-Agent wins over another casing
      for (const k of Object.keys(headers)) {   // collapse every case variant onto the canonical User-Agent so it is not sent twice beside the one we set
        if (k.toLowerCase() === "user-agent") {
          if (perReq == null && headers[k] != null) perReq = headers[k];
          delete hd[k];
        }
      }
      hd["User-Agent"] = perReq != null ? sdkUserAgent(perReq, VERSION) : this.userAgent;
    }
    if (body !== undefined || method === "POST") hd["Content-Type"] = "application/json";
    const mayRetry = SAFE_METHODS.has(method) || this.retryWrites;
    for (let attempt = 0; ; attempt++) {
      let res, cur = url;
      for (let hop = 0; ; hop++) {
        try {
          res = await this._fetch(cur, { method, headers: hd, body: body !== undefined ? JSON.stringify(body) : method === "POST" ? "" : undefined,
            redirect: this.redirect === "follow" ? "manual" : "error", signal });
        } catch (e) {
          const why = `${e?.message || ""} ${e?.cause?.message || ""}`;
          if (/redirect/i.test(why)) throw new RedirectRefused("the server answered with a redirect; redirects are refused");
          if (mayRetry && attempt < maxR) { res = null; break; }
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
      const retryable = (res.status === 429 || res.status === 503) && mayRetry && attempt < maxR;
      if (retryable) {
        if (ra !== null && ra > this.maxWaitS) throw new RetryAfterTooLong(`the server asked to wait ${ra}s, more than maxWaitS (${this.maxWaitS}s)`, { status: res.status, code: d.code ?? null, retryAfter: ra, body: d, warming: warmingOf(res, d) });
        await this._sleep(Math.min(this.maxWaitS, ra ?? 2 ** attempt));
        continue;
      }
      const Cls = isLatched(d) ? SlotLatched : BY_STATUS[res.status] || PoascanError;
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

/** Merge a caller AbortSignal with a per-request timeout. */
function withTimeoutSignal(signal, ms) {
  const t = (typeof AbortSignal !== "undefined" && AbortSignal.timeout && Number.isFinite(ms) && ms > 0) ? AbortSignal.timeout(ms) : undefined;
  if (!t) return signal;
  if (!signal) return t;
  if (typeof AbortSignal.any === "function") return AbortSignal.any([signal, t]);
  const c = new AbortController();
  const go = () => { try { c.abort(signal.aborted ? signal.reason : t.reason); } catch { try { c.abort(); } catch {} } };
  if (signal.aborted || t.aborted) { go(); return c.signal; }
  signal.addEventListener("abort", go, { once: true });
  t.addEventListener("abort", go, { once: true });
  return c.signal;
}

// S10 item 3 (spec #323): the orders routes (stash and its revoke) read a poaswap-orders-auth-v1 session. The caller passes it as
// { session }; it travels in Authorization: Bearer only, never in a URL, and is never logged. The SDK keeps no key and never signs.
function ordersAuth(opts = {}) {
  const { session, headers: hIn, ...rest } = opts;
  const headers = { ...(hIn || {}) };
  if (session !== undefined && session !== null) {
    const s = String(session).trim();
    if (!s) throw new TypeError("session must be a non-empty poaswap-orders-auth-v1 token");
    headers.Authorization = s.startsWith("Bearer ") ? s : "Bearer " + s;
  }
  return { headers, rest };
}
/** Turn a 401 from an orders route into an Unauthorized that names the sign-in (no token in the message or body). */
function ordersLoginError(e) {
  return new Unauthorized(
    "orders session required: sign in with poaswap-orders-auth-v1 (POST /api/v1/orders/session) and pass it as { session }",
    { status: e && e.status != null ? e.status : 401, code: (e && e.code) || "login_required", retryAfter: e ? e.retryAfter : null, body: e ? e.body : null });
}
/** The pinned 409 codes that mean the order was already revoked (idempotent: treat as success), not too_late. */
const ALREADY_REVOKED_CODES = Object.freeze(["already_revoked", "order_revoked", "already_done"]);
/** A 409 that means the order was already revoked (idempotent: treat as success), not too_late. Matches a pinned code exactly,
 *  then falls back to the shape regex for a host that spells the same meaning differently. The fallback covers, case insensitively:
 *  already_revoked / already-revoked / alreadyrevoked / already_revoke (the revok stem), order_revoked / order-revoked / orderrevoked,
 *  and already_done / already-done / alreadydone. too_late and any other 409 code are not matched and still raise Conflict. */
function isAlreadyRevoked(e) {
  const code = e && typeof e.code === "string" ? e.code : "";
  if (ALREADY_REVOKED_CODES.includes(code.toLowerCase())) return true;
  return /already[_-]?revok|order[_-]?revoked|already[_-]?done/i.test(code);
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
  constructor({ baseUrl = DEFAULT_BASE, ...o } = {}) { super({ baseUrl, ...o }); this._makers = new MakerRecords(); }
  /** 0.8.0: the swap offer rows from GET /api/v1/swaps, each with takes (and take_path on held and filled rows). Read only. */
  listSwaps(opts = {}) { return listSwapsRead(this, opts); }
  /** WS35 item 3 (SDK 0.10.3): one combined market-maker read, GET /api/v1/swaps/quote. Resolves to
   *  { as_of, commit, status, market, open_offers, maker_offers?, address_balance? } so a maker polling loop drops from
   *  six reads to two. Read only. maker/addr are poa1 addresses, limit is 1..50 (default 20 server-side), asset is SOL or
   *  ETH; a bad value throws before any request. See buildSwapsQuote for the pure request builder. */
  swapsQuote({ maker, addr, limit, asset, ...opts } = {}) {
    const req = buildSwapsQuote({ maker, addr, limit, asset });
    return this.request("GET", "/api/v1/swaps/quote", { ...opts, query: req.query });
  }
  /** 0.8.0: one maker's release record over the last 10 closes (GET /api/v1/swaps/maker/<poa1>), cached. Honors Retry-After and resolves
   *  to the last good copy with stale: true when the read keeps failing. See takes.js. */
  getMakerRecord(addr, opts = {}) { return this._makers.get(this, addr, opts); }
}
ScanClient.OPS = SCAN.OPS; ScanClient.STABILITY = SCAN.STABILITY; ScanClient.SPEC_VERSION = SCAN.SPEC_VERSION;
SCAN.installScanOps(ScanClient);
installScanSync(ScanClient);   // S2: read-only POAScan freshness wrappers (fresh health, fast index, price fields); keyless, no money
export { freshHealth, fastIndex, priceFields };

/** POASwap, from its public spec: reads plus the dry run compose and the Relay quote. Never signs or pays. */
export class SwapClient extends BaseClient {
  constructor({ baseUrl = SWAP_BASE, ...o } = {}) { super({ baseUrl, ...o }); }
}
SwapClient.OPS = SWAP.OPS; SwapClient.STABILITY = SWAP.STABILITY; SwapClient.SPEC_VERSION = SWAP.SPEC_VERSION;
SWAP.installSwapOps(SwapClient);
installMarket(SwapClient);   // S1: read-only market wrappers (fx, trades, best quote, book cost, usd price); fee stays server-anchored
installMakerSuite(SwapClient);   // S6 part 2: read-only maker suite (maker overview, maker toolkit); fee stays server-anchored
export { SWAP_FEE_BP, noFeeOverride, fxRate, recentTrades, bestQuote, bookCost, bestOffer, bestOffers, bookDeltas, BOOK_DELTA_TYPES, BOOK_DELTAS_STREAM_PATH, deltaStreamEvent, pendingSwaps, cleanPendingTakes, MY_SWAPS_PENDING_PATH, MY_SWAPS_PENDING_MAX };

/** minepoa.com, the network's own API: the reads the hosted flow needs and the writes your own signer authorizes (flow.js).
 *  Pinned to its host like every client here. A write is sent once: this client never retries one, whatever its method (minepoa's hosted writes are GETs). */
export class MinepoaClient extends BaseClient {
  constructor({ baseUrl = MINEPOA_BASE, ...o } = {}) { super({ baseUrl, ...o, retryWrites: false }); this._altBase = baseUrl === MINEPOA_BASE ? MINEPOA_ALT_BASE : null; }
  /** A read that may fail over to minepoa.org (same API) on a retryable failure. Writes never go through here. */
  async read(path, opts = {}) {
    try { return await this.request("GET", path, opts); }
    catch (e) {
      if (opts.failover === false || !this._altBase || classifyError(e).kind !== "retryable") throw e;
      this._alt ??= new MinepoaClient({ ...this._opts, baseUrl: this._altBase });
      this._alt._altBase = null;
      return this._alt.request("GET", path, opts);
    }
  }
  /** Keyless GET /api/account/<addr>. locked is vesting, never escrow (F53). Do not size a send from a stale copy. */
  account(addr, opts = {}) { return accountRead(this, addr, opts); }
}

Object.defineProperty(SwapClient.prototype, "minepoa", { get() { return (this._minepoa ??= new MinepoaClient({ ...this._opts })); }, configurable: true });
Object.defineProperty(SwapClient.prototype, "scanClient", { get() { return (this._scan ??= new ScanClient({ ...this._opts })); }, configurable: true });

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

/** S10 item 4 (POASwap #219): follow the live book and trade deltas over GET /book/deltas/stream (SSE), read only and keyless.
 *  An async generator of normalized frames: snapshot / resync carry the whole compact book under `snapshot`; offer_added /
 *  offer_removed / offer_changed / trade carry the S3 delta fields; hb is a heartbeat (hidden unless includeHeartbeats). The
 *  stream reader reconnects on its own with jittered backoff and resumes with Last-Event-ID (the "v" or "v.<seq>" frame id).
 *  A missing heartbeat for idleTimeoutMs (45 s) counts as dead and forces a reconnect. When the host does not serve the route
 *  (404, POASWAP_BOOK_DELTAS off) it yields one { event: "unsupported", unsupported: true } and ends. After maxReconnects (6)
 *  failed connects in a row it falls back to polling GET /book/deltas every pollIntervalMs (clamped to >= 1 s, default 2 s) from
 *  the last v seen, unless fallbackToPolling is false (then the stream error is thrown). The polling fallback is not permanent: it
 *  runs for pollsBeforeRetry reads (default about 60 s worth) and then retries the SSE stream from the last id, so a transient
 *  outage does not pin a caller to polling forever; a transient GET /book/deltas error backs off (capped) and keeps polling
 *  instead of throwing. onEvent(frame) fires for each delta, onResync(snapshot) for a snapshot or resync. Options: pair, last
 *  (resume id), signal, idleTimeoutMs, maxReconnects, fallbackToPolling, pollIntervalMs, pollsBeforeRetry, includeHeartbeats, plus
 *  the sseStream options. The 1% fee is anchored server-side; no fee-override parameter is accepted. */
SwapClient.prototype.bookDeltasStream = async function* (options = {}) {
  const { pair, last, onEvent, onResync, signal, includeHeartbeats = false, idleTimeoutMs = 45000, maxReconnects = 6,
    fallbackToPolling = true, pollIntervalMs = 2000, pollsBeforeRetry, ...rest } = noFeeOverride(options || {});
  const pn = Number(pollIntervalMs);
  const pollMs = Math.max(1000, Number.isFinite(pn) && pn > 0 ? pn : 2000);   // clamp the poll cadence to >= 1 s
  const rn = Number(pollsBeforeRetry);
  const maxPolls = Math.max(1, Number.isFinite(rn) && rn > 0 ? Math.floor(rn) : Math.round(60000 / pollMs));   // ~60 s of polling, then retry SSE
  const query = {};
  if (pair !== undefined && pair !== null) query.pair = pair;
  const emit = (out) => {
    if (out.event === "snapshot" || out.event === "resync") { try { onResync?.(out.snapshot); } catch {} }
    else if (out.event !== "hb") { try { onEvent?.(out); } catch {} }
  };
  let lastV = typeof last === "string" ? Number(String(last).split(".")[0]) : (typeof last === "number" ? last : null);
  if (!Number.isFinite(lastV)) lastV = null;
  let resumeId = last;   // the full "v.<seq>" frame id to resume from when the SSE stream is retried after a polling window
  for (;;) {             // SSE, then a bounded polling window, then retry the SSE stream (periodic retry, not permanent polling)
    if (signal?.aborted) return;
    try {
      for await (const frame of sseStream(this, BOOK_DELTAS_STREAM_PATH, { query, resume: true, lastEventId: resumeId, idleTimeoutMs, maxReconnects, includeHeartbeats: true, signal, ...rest })) {
        const out = deltaStreamEvent(frame);
        if (frame && frame.id) resumeId = frame.id;
        if (typeof out.v === "number") lastV = out.v;
        if (out.event === "hb" && !includeHeartbeats) continue;
        emit(out);
        yield out;
      }
      return;   // the stream ended cleanly
    } catch (e) {
      if (e instanceof NotFound || e?.status === 404) { yield { event: "unsupported", unsupported: true }; return; }
      if (!fallbackToPolling || !(e instanceof PoascanError)) throw e;   // abort and programmer errors propagate; only a lost stream falls back
    }
    // Polling fallback: the SSE stream was lost past maxReconnects. Keep the local book in step with GET /book/deltas for up to
    // maxPolls reads, then break out of the inner loop to retry the SSE stream from resumeId.
    let polls = 0;
    let backoffMs = pollMs;
    while (polls < maxPolls) {
      if (signal?.aborted) return;
      let reply;
      try { reply = await this.bookDeltas({ since: lastV === null ? undefined : lastV, pair, signal }); backoffMs = pollMs; polls++; }
      catch (e) {
        if (signal?.aborted) return;
        if (!(e instanceof PoascanError) || (e.status != null && e.status < 500)) throw e;   // only a transient server/network error backs off
        await this._sleep(backoffMs / 1000);
        backoffMs = Math.min(backoffMs * 2, 30000);
        continue;
      }
      if (reply && reply.unsupported) { yield { event: "unsupported", unsupported: true }; return; }
      if (reply && reply.resync && reply.snapshot) {
        const out = { event: "resync", v: reply.snapshot.v ?? reply.v ?? null, seq: null, snapshot: reply.snapshot };
        if (typeof reply.v === "number") lastV = reply.v;
        emit(out); yield out;
      } else if (reply) {
        for (const ev of reply.events) { const out = { event: ev.type, v: ev.v ?? reply.v ?? null, seq: null, ...ev }; emit(out); yield out; }
        if (typeof reply.v === "number") lastV = reply.v;
      }
      await this._sleep(pollMs / 1000);
    }
    // The polling window advanced lastV past the id of the last SSE frame. Resume the retried SSE stream from lastV, not the
    // stale frame id, or a real host replays every delta the poll already emitted (duplicate onEvent calls, double-applied book).
    if (lastV !== null) {
      const resumeV = typeof resumeId === "string" ? Number(String(resumeId).split(".")[0]) : (typeof resumeId === "number" ? resumeId : NaN);
      if (!Number.isFinite(resumeV) || lastV > resumeV) resumeId = String(lastV);
    }
  }
};

/** Follow one offer to verified, failed or a timeout. Done only when it is filled and payout.state is "verified"; unknown is not done. */
SwapClient.prototype.watchFill = function (id, opts = {}) { return watchFill(this, id, opts); };

/** Plans and waiters (read only; nothing signs or pays). See plan.js. */
SwapClient.prototype.quoteToTake = function (offerId, opts) { return PLAN.quoteToTake(this, offerId, opts); };
SwapClient.prototype.preflight = function (opts) { return PLAN.preflight(this, opts); };
/** 0.8.2: quote / compose plus one POASwap /status read per distinct routed offer (Stuck and contested guard). */
SwapClient.prototype.quoteChecked = function (opts) { return PLAN.quoteChecked(this, opts); };
SwapClient.prototype.composeChecked = function (opts) { return PLAN.composeChecked(this, opts); };
SwapClient.prototype.spendablePoa = function (address, opts) { return PLAN.spendablePoa(this, address, opts); };
SwapClient.prototype.watchAsk = function (offerId, opts) { return PLAN.watchAsk(this, offerId, opts); };
SwapClient.prototype.waitForOffer = function (opts) { return PLAN.waitForOffer(this, opts); };
SwapClient.prototype.makerOfferPlan = function (opts) { return PLAN.makerOfferPlan(opts); };

/** 0.6.0: timing, waiting, settlement and the hands-off flows (flow.js), and swap alerts (alerts.js). Writes need your signer and approve callbacks. */
SwapClient.prototype.window = function (opts) { return FLOW.window(this, opts); };
SwapClient.prototype.waitUntilReady = function (opts) { return FLOW.waitUntilReady(this, opts); };
SwapClient.prototype.waitFor = function (offerId, stage, opts) { return FLOW.waitFor(this, offerId, stage, opts); };
SwapClient.prototype.settlement = function (offerId, opts) { return FLOW.settlement(this, offerId, opts); };
SwapClient.prototype.refundsByOffer = function (offerId, opts) { return FLOW.refundsByOffer(this, offerId, opts); };
SwapClient.prototype.reclaim = function (offerId, opts) { return FLOW.reclaim(this, offerId, opts); };
SwapClient.prototype.createOfferSafe = function (opts) { return FLOW.createOfferSafe(this, opts); };
SwapClient.prototype.releaseOne = function (offerId, expectedRef, opts) { return FLOW.releaseOne(this, offerId, expectedRef, opts); };
SwapClient.prototype.receiptGuard = function (opts) { return FLOW.receiptGuard(this, opts); };
SwapClient.prototype.takeFlow = function (opts) { return FLOW.takeFlow(this, opts); };
SwapClient.prototype.broadcastHeld = function (offerId, opts) { return FLOW.broadcastHeld(this, offerId, opts); };
SwapClient.prototype.signReceipt = function (opts) { return FLOW.signReceipt(this, opts); };
SwapClient.prototype.orphanPayment = function (opts) { return FLOW.orphanPayment(this, opts); };

/** S5: stash a wallet take so you can finish the swap later from any device with the same wallet (item 19a). Unsigned only: pass the
 *  wallet's OWN already-signed payment in paymentB64; this never signs or holds a key. Resolves to the normalized stash reply
 *  { ref, status, holdUntil, expiresTs, terminal, raw } (status waiting_seller on success). NotFound when POASWAP_TAKE_FINISH is off
 *  on this POASwap; BadRequest (422) when the payment or ref does not match the prepared payment; Conflict (409) when the offer is
 *  gone or not open; Unavailable (503) when the orders store is off. When POASWAP_TAKE_FINISH is off the live spec has no stash route,
 *  so instead of a misleading NotFound this resolves to a reply with unsupported true (NotFound stays for an unknown ref on a host
 *  that has the route). */
SwapClient.prototype.stashTake = async function (args, opts = {}) {
  const { method, path, body } = buildTakeStash(args);
  const { headers, rest } = ordersAuth(opts);
  try {
    return parseTakeStash(await this.request(method, path, { ...rest, headers, body }));
  } catch (e) {
    if (e instanceof Unauthorized) throw ordersLoginError(e);
    if (e instanceof NotFound && (await this._hasStashRoute(opts)) === false) return unsupportedStash(args && typeof args.ref === "string" ? args.ref : null);
    throw e;
  }
};
/** S5: read the status of one stashed take (items 18 and 24, My Swaps and pending-take). Status only, never a payment, receipt or key.
 *  Resolves to the normalized stash reply, or a reply with unsupported true when POASWAP_TAKE_FINISH is off (no stash route in the
 *  live spec); NotFound stays for an unknown ref on a host that has the route. */
SwapClient.prototype.takeStashStatus = async function (ref, opts = {}) {
  const r = typeof ref === "string" && ref.trim() ? ref.trim() : null;
  if (!r) throw new TypeError("ref is required");
  const { headers, rest } = ordersAuth(opts);
  try {
    return parseTakeStash(await this.request("GET", `${TAKE_STASH_PATH}/${encodeURIComponent(r)}`, { ...rest, headers }));
  } catch (e) {
    if (e instanceof Unauthorized) throw ordersLoginError(e);
    if (e instanceof NotFound && (await this._hasStashRoute(opts)) === false) return unsupportedStash(r);
    throw e;
  }
};
/** S10 item 2 (spec #323): cancel a pending stashed take. A stash is an orders row, so its cancel is the orders revoke, NOT a DELETE:
 *  this sends POST /orders/{ref}/revoke with the caller's session and resolves to { ref, order, nonce_advance, raw }, where nonce_advance
 *  is the UNSIGNED transaction your wallet signs and then sends with submitTakeStashCancel. The SDK never signs and never retries this
 *  write. The method name is unchanged from S5 so callers do not break; the return shape changed (see CHANGELOG). Pass { session } (a
 *  poaswap-orders-auth-v1 token); without it POASwap answers 401 and this throws Unauthorized naming the sign-in. A revoke of an order
 *  already revoked is idempotent and resolves as success; 409 too_late (paying or later) throws Conflict and must not be retried. When
 *  POASWAP_ORDERS is off the live spec has no /orders/{ref}/revoke route, so this resolves to a reply with unsupported true. */
SwapClient.prototype.cancelTakeStash = async function (ref, opts = {}) {
  const r = typeof ref === "string" && ref.trim() ? ref.trim() : null;
  if (!r) throw new TypeError("ref is required");
  const { headers, rest } = ordersAuth(opts);
  try {
    return parseOrdersRevoke(await this.request("POST", `${ORDERS_PATH}/${encodeURIComponent(r)}/revoke`, { ...rest, headers, maxRetries: 0 }));
  } catch (e) {
    if (e instanceof Conflict && isAlreadyRevoked(e)) { const rev = parseOrdersRevoke(e.body); if (!rev.ref) rev.ref = r; return rev; }   // idempotent: already revoked is success
    if (e instanceof Unauthorized) throw ordersLoginError(e);
    if (e instanceof NotFound && (await this._hasOrdersRevokeRoute(opts)) === false) return unsupportedRevoke(r);
    throw e;   // 409 too_late and other refusals stay typed; the SDK never retries this write
  }
};
/** S10 item 2: finish a stash cancel by sending the wallet's already-signed nonce advance (from cancelTakeStash) to
 *  POST /orders/{ref}/revoke/submit. UNSIGNED-in only: pass signedTx the wallet produced; the SDK never signs and never retries. Resolves
 *  to { ref, order, raw }. Session, 401, idempotent-already-revoked and unsupported (POASWAP_ORDERS off) behave as in cancelTakeStash. */
SwapClient.prototype.submitTakeStashCancel = async function (ref, signedTx, opts = {}) {
  const r = typeof ref === "string" && ref.trim() ? ref.trim() : null;
  if (!r) throw new TypeError("ref is required");
  const tx = typeof signedTx === "string" && signedTx.trim() ? signedTx.trim() : (signedTx && typeof signedTx === "object" ? signedTx : null);
  if (!tx) throw new TypeError("signedTx is required: the wallet's already-signed nonce advance from cancelTakeStash");
  const { headers, rest } = ordersAuth(opts);
  try {
    const rep = parseOrdersRevokeSubmit(await this.request("POST", `${ORDERS_PATH}/${encodeURIComponent(r)}/revoke/submit`, { ...rest, headers, body: { signed_tx: tx }, maxRetries: 0 }));
    if (!rep.ref) rep.ref = r;
    return rep;
  } catch (e) {
    if (e instanceof Conflict && isAlreadyRevoked(e)) { const rep = parseOrdersRevokeSubmit(e.body); if (!rep.ref) rep.ref = r; return rep; }
    if (e instanceof Unauthorized) throw ordersLoginError(e);
    if (e instanceof NotFound && (await this._hasOrdersRevokeRoute(opts)) === false) return unsupportedRevokeSubmit(r);
    throw e;
  }
};
/** S5/S10: read the live POASwap openapi path list once (cached on the client). null when the spec could not be read (then a 404 stays a
 *  NotFound, never a fabricated unsupported). Read only; no key, token or payment. */
SwapClient.prototype._specPathList = async function (opts = {}) {
  if (this._specPaths === undefined) {
    try {
      const spec = await this.request("GET", "/openapi.json", { timeoutMs: opts.timeoutMs, signal: opts.signal });
      this._specPaths = spec && typeof spec === "object" && spec.paths && typeof spec.paths === "object" ? Object.keys(spec.paths) : [];
    } catch { this._specPaths = null; }
  }
  return this._specPaths;
};
/** S5: feature detect the wallet-take stash routes. True when the host declares a /take/stash path (POASWAP_TAKE_FINISH on), false when
 *  it does not, null when the spec could not be read. */
SwapClient.prototype._hasStashRoute = async function (opts = {}) {
  const paths = await this._specPathList(opts);
  return paths === null ? null : paths.some((p) => p === TAKE_STASH_PATH || p.startsWith(TAKE_STASH_PATH + "/"));
};
/** S10: feature detect the orders revoke routes. True when the host declares /orders/{ref}/revoke (POASWAP_ORDERS on), false when it does
 *  not, null when the spec could not be read. */
SwapClient.prototype._hasOrdersRevokeRoute = async function (opts = {}) {
  const paths = await this._specPathList(opts);
  return paths === null ? null : paths.some((p) => /^\/orders\/[^/]+\/revoke$/.test(p));
};
/** S5 (POASwap items 15 and 20): an idempotent Quick Buy prepare. UNSIGNED and keyless: pass only the offer id and the buyer's two
 *  public addresses (taker poa1 and payer pubkey); never an amount, key, seed, secret or signed payment. Resolves to the normalized
 *  prepare { prepare_id, offer, lamports, fee, total_lamports, txs:[{kind,tx}], nonce, expires_at, slot, slots, flow, never, raw }; the
 *  txs are the unsigned transactions your wallet signs, and the 1% fee is the server's leg, charged once. idempotencyKey (optional)
 *  travels in the Idempotency-Key header, so a retry returns the same transaction and takes no second nonce slot. slot (optional, item
 *  20) asks for a specific payment slot. A prepare is a write, so it is not retried on its own; resend with the SAME idempotencyKey.
 *  Refusals throw: Conflict (409) carries code slots_full with the earliest busy_until, or not_open / expiring / unsupported / paused;
 *  RateLimited (429) is rate_limited; read them with prepareRefused(err). When POASWAP_QUICK_BUY_PREP is off the live spec has no
 *  /buy/prepare route, so instead of a misleading NotFound this resolves to a reply with unsupported true. */
SwapClient.prototype.prepareBuy = async function (args, opts = {}) {
  const { method, path, headers, body } = buildBuyPrepare(args);
  try {
    return parseBuyPrepare(await this.request(method, path, { ...opts, headers: { ...(opts.headers || {}), ...headers }, body }));
  } catch (e) {
    if (e instanceof NotFound && (await this._hasBuyPrepareRoute(opts)) === false) return unsupportedBuyPrepare();
    throw e;
  }
};
/** S5: feature detect the Quick Buy prepare route by reading the live POASwap openapi once (cached on the client). Returns true when the
 *  host declares /buy/prepare (POASWAP_QUICK_BUY_PREP on), false when it does not, and null when the spec could not be read (then a 404
 *  stays a NotFound, never a fabricated unsupported). Read only; no key, token or payment. */
SwapClient.prototype._hasBuyPrepareRoute = async function (opts = {}) {
  if (this._buyPrepareRoute === undefined) {
    try {
      const spec = await this.request("GET", "/openapi.json", { timeoutMs: opts.timeoutMs, signal: opts.signal });
      const paths = spec && typeof spec === "object" && spec.paths && typeof spec.paths === "object" ? Object.keys(spec.paths) : [];
      this._buyPrepareRoute = paths.some((p) => p === BUY_PREPARE_PATH || p.startsWith(BUY_PREPARE_PATH + "/"));
    } catch { this._buyPrepareRoute = null; }
  }
  return this._buyPrepareRoute;
};
SwapClient.prototype.alerts = function () {
  const sw = this;
  return { subscribe: (o) => ALERTS.subscribeAlerts(sw, o), replay: (id, o) => ALERTS.alertsReplay(sw, id, o), pending: (id, o) => ALERTS.alertsPending(sw, id, o),
    get: (id, o) => ALERTS.alertsGet(sw, id, o), test: (id, o) => ALERTS.alertsTest(sw, id, o), remove: (id, o) => ALERTS.alertsRemove(sw, id, o),
    events: (id, o) => ALERTS.alertEvents(sw, id, o), onEvent: (id, handler, o) => ALERTS.onEvent(sw, id, handler, o), verifySignature: ALERTS.verifyAlertSignature, parse: ALERTS.parseAlert };
};

/** new PoascanClient().scan.agentProfile("poa1...") and .swap.quote({ pair: "SOL-solana", side: "buy", amount: 0.1 })
 * scanBaseUrl and swapBaseUrl point each side elsewhere; other options apply to both. */
export class PoascanClient {
  constructor({ scanBaseUrl = DEFAULT_BASE, swapBaseUrl = SWAP_BASE, minepoaBaseUrl = MINEPOA_BASE, ...o } = {}) {
    this.scan = new ScanClient({ baseUrl: scanBaseUrl, ...o });
    this.swap = new SwapClient({ baseUrl: swapBaseUrl, ...o });
    this.minepoa = new MinepoaClient({ baseUrl: minepoaBaseUrl, ...o });
    this.swap._scan = this.scan; this.swap._minepoa = this.minepoa;   // the helpers in flow.js find their siblings here
  }
  preflight(opts) { return PLAN.preflight(this, opts); }
  spendablePoa(address, opts) { return PLAN.spendablePoa(this, address, opts); }
  receiptGuard(opts) { return FLOW.receiptGuard(this.swap, opts); }
  /** 0.8.0: a maker's 10 close release record from POAScan, cached, last good copy on a 503. See ScanClient.getMakerRecord. */
  getMakerRecord(addr, opts) { return this.scan.getMakerRecord(addr, opts); }
  /** 0.8.0: swap offer rows with takes from POAScan. See ScanClient.listSwaps. */
  listSwaps(opts) { return this.scan.listSwaps(opts); }
}
export default PoascanClient;