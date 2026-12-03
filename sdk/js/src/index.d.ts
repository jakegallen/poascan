import { ScanOps, SwapOps, OpOptions } from "./generated.js";
export * from "./generated.js";
export { OpOptions } from "./generated.js";
export declare const DEFAULT_BASE: string;
export declare const SWAP_BASE: string;
export declare const VERSION: string;
export type SwapStage = "offered" | "taken" | "intent" | "payment_held" | "receipt" | "broadcast" | "filled";
export declare const SWAP_STAGES: readonly SwapStage[];
export type OfferState = "live" | "held" | "expired_locked" | "expired_unlisted" | "filled" | "cancelled" | "refunded" | "delisted" | "unknown";
export declare const OFFER_STATES: readonly OfferState[];
export declare const POA_UNIT: { readonly name: "POA"; readonly symbol: "POA"; readonly note: string };
export declare const OFFER_TTL: { readonly default: 86400; readonly recommended: 86400; readonly shortBelow: 21600; readonly min: 60; readonly max: 2592000 };
/** { amount, unit: "POA" } in whole POA. Throws on a non-positive or non-finite number. */
export declare function poa(amount: number): { amount: number; unit: "POA" };
export declare function stageOf(x: unknown): SwapStage | null;
export type QuoteResult =
  | { kind: "route"; belowMinimum: false; route: string; count: number; quote: any }
  | { kind: "below_minimum"; belowMinimum: true; smallest: number | null; unit: string | null; message: string; quote: any }
  | { kind: "none"; belowMinimum: false; message: string; quote: any };
/** Read /quote output as a result. below_minimum carries the smallest whole offer. */
export declare function quoteResult(q: any): QuoteResult;
export declare function newIdempotencyKey(label?: string): string;
export declare function isIdempotencyKey(k: unknown): boolean;
export interface KeyStore { get(intent: string): string | undefined | Promise<string | undefined>; set(intent: string, key: string): void | Promise<void>; delete(intent: string): void | Promise<void> }
export declare function memoryKeyStore(): KeyStore;
/** keyFor(intent) returns the same Idempotency-Key until done(intent): reuse it for every retry of one write. */
export declare function idempotencyKeys(store?: KeyStore, options?: { label?: string }): { keyFor(intent: string): Promise<string>; done(intent: string): Promise<void> };
/** True for an error after which a write may or may not have landed. Retry once with the SAME key. */
export declare function isUnknownWriteOutcome(e: unknown): boolean;
export interface PlanReason { code: string; msg: string }
export interface PlanStep { n: number; kind: "wallet" | "read"; step: string; note?: string; url?: string; done?: boolean; params?: Record<string, unknown> | null }
export interface MakerOfferPlan { ok: boolean; blocked: boolean; reasons: PlanReason[]; warnings: PlanReason[]; pair: string | null; unit: "POA"; ttlSeconds: number | null; expiresInHours: number | null;
  params: { amount: number; chain: string; asset: string; want_amount: number; to: string; ttl: number } | null; steps: PlanStep[]; idempotencyKey: string | null; custody: string }
/** Plan for posting one sell offer, as data. Pure. Fails closed with no verified payout address. Default expiry 24 h, max 30 days; warns under 6 h. */
export declare function makerOfferPlan(options: { pair: string; poa: number; wantAmount?: number; pricePer1M?: number; ttlSeconds?: number; verifiedAddress?: string; idempotencyKey?: string }): MakerOfferPlan;
export interface TakePlan { ok: boolean; blocked: boolean; reasons: PlanReason[]; warnings: PlanReason[]; offer: { id: string; pair: string; poa: number; want: number; held: boolean; payoutState: string } | null; quote: any; result: QuoteResult | null; steps: PlanStep[]; custody: string }
export declare function quoteToTake(client: SwapClient, offerId: string, options?: { signal?: AbortSignal }): Promise<TakePlan>;
export interface PreflightResult { ok: boolean; blockers: string[]; checks: Array<{ name: string; ok: boolean; detail: string }>; fundingNeed: unknown; nonceRent: unknown }
export declare function preflight(client: SwapClient, options?: { offerId?: string; pair?: string; side?: "buy" | "sell"; amount?: number; signal?: AbortSignal }): Promise<PreflightResult>;
export declare function watchAsk(client: SwapClient, offerId: string, options?: { signal?: AbortSignal; confirmMs?: number; verify?: boolean }): AsyncGenerator<{ type: "present"; ask: any; at: string } | { type: "absent"; at: string }, void, void>;
export interface WaitForOfferResult { found: boolean; ask: any | null; diagnosis: { afterMs: number; maker: string; offers: number | null; open: number | null; chains: unknown; hint: string | null } | null }
export declare function waitForOffer(client: SwapClient, options: { pair: string; maker?: string; timeoutMs?: number; diagnoseAfterMs?: number; minIntervalS?: number; readMakerChains?: (maker: string) => Promise<unknown>; signal?: AbortSignal; onStage?: (e: { stage: string; at: string; elapsedMs: number; id?: string; diagnosis?: unknown }) => void }): Promise<WaitForOfferResult>;
export declare function parseSemver(v: unknown): { major: number; minor: number; patch: number; pre: string | null } | null;
/** True only when latest is a stable release newer than current. Pre-release and older advertised versions are never newer. */
export declare function isNewerRelease(latest: unknown, current: unknown): boolean;
export declare function updateNotice(latest: string, current: string, kind?: "js" | "python"): string;
export declare function isUpdateCheckDisabled(env?: Record<string, string | undefined>, updateCheck?: boolean): boolean;
export declare function checkForUpdate(options?: Record<string, unknown>): Promise<string | null>;
export declare function scheduleUpdateCheck(options?: Record<string, unknown>): Promise<string | null> | null;
export declare function resetUpdateCheck(): void;

export type BookPayoutState = "verified" | "unverified" | "unknown";
export declare const PAYOUT_STATES: readonly BookPayoutState[];
/** payout.state as a BookPayoutState. Missing or unrecognised reads as "unknown", never "verified". */
export declare function payoutStateOf(payout: { state?: string | null } | null | undefined): BookPayoutState;
export declare const SCAN_OPS: Record<string, [string, string, string[]]>;
export declare const SWAP_OPS: Record<string, [string, string, string[]]>;
export declare const SCAN_SPEC_VERSION: string;
export declare const SWAP_SPEC_VERSION: string;
/** message has its links removed. body is the raw answer: untrusted, never render it as HTML. */
export declare class PoascanError extends Error { status: number | null; code: string | null; retryAfter: number | null; body: unknown; warming: boolean; }
export declare class BadRequest extends PoascanError {}
export declare class Forbidden extends PoascanError {}
export declare class Unauthorized extends PoascanError {}
export declare class NotFound extends PoascanError {}
export declare class RateLimited extends PoascanError {}
export declare class Unavailable extends PoascanError {}
export declare class HostNotAllowed extends PoascanError {}
export declare class ResponseTooLarge extends PoascanError {}
export declare class RetryAfterTooLong extends PoascanError {}
export declare class RedirectRefused extends PoascanError {}
export declare const DEFAULT_MAX_RESPONSE_BYTES: number;
/** Strip links, URLs and control characters from untrusted text. Error messages already pass through this. */
export declare function cleanText(s: unknown, max?: number): string;
/** True for an answer with found:false, a 404, or an error whose body says found:false. */
export declare function isMissing(x: unknown): boolean;
/** True while minepoa.com is warming up: a 503 warming error, or an answer with meta.node_warming set. */
export declare function isWarming(x: unknown): boolean;
export declare function warmingInfo(x: unknown): { phase: string | null; readyEtaSeconds: number | null; readyAt: number | null } | null;
/** Resolve to null when the thing is missing (isMissing); rethrow other errors. */
export declare function orNull<T = any>(p: Promise<T>): Promise<T | null>;
export declare class SignatureError extends Error {}
export interface ClientOptions {
  baseUrl?: string; timeoutMs?: number; maxRetries?: number;
  /** Longest Retry-After to wait for, in seconds (60). A longer ask throws RetryAfterTooLong. */
  maxWaitS?: number;
  /** Largest answer to read, in bytes (8 MiB). Infinity turns the cap off. */
  maxResponseBytes?: number;
  /** Refuse requests to any host but the configured base URL (true). */
  pinHost?: boolean;
  /** "error" (default) refuses redirects. "follow" follows up to 3 on GET and HEAD, on the same host only. */
  redirect?: "error" | "follow";
  /** Retry POST and other writes on 429 and 503, and on network errors (false). Off: only GET and HEAD are retried. */
  retryWrites?: boolean;
  userAgent?: string; fetch?: typeof fetch; sleep?: (s: number) => Promise<void>;
  /** On first construction, print one line if a newer SDK is out (true). Never installs. False, or POASCAN_NO_UPDATE_CHECK=1, skips. */
  updateCheck?: boolean;
}
declare class BaseClient {
  baseUrl: string;
  request(method: string, path: string, init?: { query?: Record<string, unknown>; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal }): Promise<any>;
  paginate(method: string | ((...a: any[]) => Promise<any>), args?: unknown[], options?: OpOptions & { maxItems?: number }): AsyncGenerator<any>;
  stability(opId: string): "stable" | "beta" | "unstable";
}
export declare interface ScanClient extends ScanOps {}
export declare class ScanClient extends BaseClient { constructor(options?: ClientOptions); }
export declare interface SwapClient extends SwapOps {}
export declare class SwapClient extends BaseClient {
  constructor(options?: ClientOptions);
  /** Follow a public stream, read only: "book", "fills" (optional pair), "track" (offer required) or "agent" (token required, Authorization header only). */
  stream(name: "book" | "fills" | "track" | "agent", options?: StreamOptions & { pair?: string; offer?: string; token?: string }): AsyncGenerator<StreamEvent, void, void>;
  /** Follow one 64-hex offer id until verified, failed or timeout. done is true only when filled and payout.state is "verified". */
  watchFill(id: string, options?: WatchFillOptions): Promise<FillResult>;
}
export interface StreamEvent { event: string; id?: string; data: any }
export interface StreamOptions {
  signal?: AbortSignal; lastEventId?: string;
  /** First reconnect delay (1000) and the cap (30000), in ms. Delays double, with jitter. */
  baseBackoffMs?: number; maxBackoffMs?: number;
  /** Give up after this many failed connects in a row (Infinity). */
  maxReconnects?: number;
  /** Reconnect when nothing, not even a heartbeat, arrives for this long (60000). */
  idleTimeoutMs?: number;
  /** Largest single message (1 MiB). A bigger one throws ResponseTooLarge. */
  maxMessageBytes?: number;
  includeHeartbeats?: boolean; stopOnEnd?: boolean;
  onReconnect?: (info: { attempt: number; delayMs: number; reason: string }) => void;
  random?: () => number;
}
export interface WatchFillOptions {
  /** Give up after this long (600000 ms). */
  timeoutMs?: number; useStream?: boolean;
  /** Fewest seconds between requests (3, minimum 1) and the long-poll window (20, at most 25). */
  minIntervalS?: number; waitS?: number; maxBackoffS?: number;
  throwOnTimeout?: boolean; signal?: AbortSignal; now?: () => number; random?: () => number;
  /** How long an expired, unfilled offer is watched for a late fill before the result is "expired" (120000 ms). */
  expiryGraceMs?: number;
  /** Called on each change of stage, payout state or outcome, with a timestamp. A throwing callback never breaks the watch. */
  onStage?: (e: StageEvent) => void;
}
export interface StageEvent { stage: string | null; status: string | null; filled: boolean; payoutState: string | null; outcome: "verified" | "failed" | "expired" | "waiting"; source: "stream" | "watch" | "status"; at: string; elapsedMs: number }
export interface FillResult {
  done: boolean; outcome: "verified" | "failed" | "expired" | "timeout"; reason: string; id: string;
  stage: string | null; filled: boolean; payoutState: string | null; reply: any; elapsedMs: number;
}
export declare class FillTimeout extends PoascanError { result: FillResult }
export declare const STREAMS: { book: string; fills: string; track: string; agent: string };
export declare function judgeFill(reply: any): { outcome: "verified" | "failed" | "expired" | "waiting"; done: boolean; payoutState: string | null; filled: boolean; stage: string };
export declare function parseSse(body: ReadableStream<Uint8Array>, options?: { maxMessageBytes?: number; idleMs?: number }): AsyncGenerator<{ event: string; id?: string; data: string; retry?: number }>;
export declare class PoascanClient {
  constructor(options?: Omit<ClientOptions, "baseUrl"> & { scanBaseUrl?: string; swapBaseUrl?: string });
  scan: ScanClient;
  swap: SwapClient;
}
type WOpts = { tolerance?: number; now?: number };
type Hdrs = Headers | Record<string, string>;
export declare function verifyWebhookSignature(secret: string, body: string | Uint8Array, signature: string, timestamp: string | number, opts?: WOpts): Promise<true>;
export declare function parseWebhookEvent(secret: string, body: string | Uint8Array, headers: Hdrs, opts?: WOpts): Promise<any>;
export declare function verifySwapSignature(secret: string, body: string | Uint8Array, signature: string, timestamp?: string | number | null, opts?: WOpts): Promise<true>;
export declare function parseSwapEvent(secret: string, body: string | Uint8Array, headers: Hdrs, opts?: WOpts): Promise<any>;
export declare function verifyAny(secret: string, body: string | Uint8Array, headers: Hdrs, opts?: WOpts): Promise<"scan" | "swap">;
export declare function signWebhook(secret: string, timestamp: string | number, body: string | Uint8Array): Promise<string>;
export default PoascanClient;
