import { ScanOps, SwapOps, OpOptions } from "./generated.js";
export * from "./generated.js";
export { OpOptions } from "./generated.js";
export declare const DEFAULT_BASE: string;
export declare const SWAP_BASE: string;
export declare const VERSION: string;
export type SwapStage = "offered" | "taken" | "intent" | "payment_held" | "receipt" | "broadcast" | "fill_pending" | "filled";
export declare const SWAP_STAGES: readonly SwapStage[];
export type OfferState = "live" | "held" | "expired_locked" | "expired_unlisted" | "filled" | "cancelled" | "refunded" | "delisted" | "unknown";
export declare const OFFER_STATES: readonly OfferState[];
export declare const POA_UNIT: { readonly name: "POA"; readonly symbol: "POA"; readonly note: string };
export declare const OFFER_TTL: { readonly default: 86400; readonly recommended: 86400; readonly shortBelow: 21600; readonly min: 61; readonly max: 2592000 };
/** S11.5 (poascan #323 R2): the node's default minimum give on a NEW swap v2 offer, in whole POA (1). Pass as makerOfferPlan minGive to pre-flight it. */
export declare const V2_MIN_GIVE_POA: 1;
/** { amount, unit: "POA" } in whole POA. Throws on a non-positive or non-finite number. */
export declare function poa(amount: number): { amount: number; unit: "POA" };
export declare function stageOf(x: unknown): SwapStage | null;
/** A fill id (or any equivalent field) from a take reply, status, or minepoa fills list. */
export declare function fillIdOf(x: unknown): string | null;
/** True once a fill has landed: a fill id is present, payment_landed is true, payment_attestations > 0, or payout.state is "verified". A "filled" claim with none of those is not confirmed. */
export declare function fillConfirmed(x: unknown): boolean;
/** Count (never null; 0 if missing) and list of attestations. Accepts a number, a JSON string, or an array. */
export declare function attestationsOf(x: unknown, keys?: string[]): { count: number; list: unknown[] };
export declare function awaitingAttestationReason(n: unknown, k: unknown): string;
export declare function awaitingAttestationOf(x: { credited?: boolean; paymentAttestations?: number; attestationsNeeded?: number | null; stage?: string | null }): { awaiting: boolean; n: number; k: number | null; reason: string | null };
export declare function askPricePer1M(ask: unknown): number | null;
export declare function bestSameSideAskPx(book: unknown, pairKey?: string, options?: { excludeId?: string }): number | null;
export declare function makerAddr(row: any): string | null;
export declare function offMarketCheck(px: number | null | undefined, bestPx: number | null | undefined, options?: { allowOffMarket?: boolean; warnAt?: number; blockAt?: number }): { multiple: number | null; bestPx: number | null | undefined; px: number | null | undefined; warn: boolean; block: boolean; reason: string | null };
export declare function stuckClock(options?: { stuckAfterMs?: number; onStuck?: (e: any) => void; onAwaitingAttestation?: (e: any) => void; now?: () => number }): { observe(stage: string, extra?: Record<string, unknown>): any };
export type QuoteResult =
  | { kind: "route"; belowMinimum: false; route: string; count: number; quote: any }
  | { kind: "below_minimum"; belowMinimum: true; smallest: number | null; unit: string | null; message: string; quote: any }
  | { kind: "none"; belowMinimum: false; message: string; quote: any };
/** Read /quote output as a result. below_minimum carries the smallest whole offer: from the structured quote.min_poa (unit "POA") when present, else from the below_min message, exponent notation such as "1e+06" included (0.8.1). kind is "none" when evidence.book_confirmed is false or the guard is stale. */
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
export interface V2OfferRequest { custody: "hosted" | "self_custody"; method?: "GET"; path?: string; query?: { amount: string; chain: string; asset: string; want_amount: string; to: string; ttl: number; v: 2 }; headers?: { "Idempotency-Key": string | null }; body?: { type: "swap-offer"; amount: string; chain: string; asset: string; want_amount: string; to: string; expires_ts: number; v: 2; release: "attested" } }
export interface MakerOfferPlan { ok: boolean; blocked: boolean; reasons: PlanReason[]; warnings: PlanReason[]; pair: string | null; unit: "POA"; ttlSeconds: number | null; expiresInHours: number | null;
  params: { amount: number; chain: string; asset: string; want_amount: number; to: string; ttl: number } | null; steps: PlanStep[]; idempotencyKey: string | null; custody: string;
  /** Present only when v2 is true. */ version?: 2; release?: "attested"; custodyMode?: "hosted" | "self_custody"; minWant?: { chain: string; asset: string | null; amount: string | null; source: string | null } | null; minGive?: { asset: "POA"; amount: string | null; source: string | null }; request?: V2OfferRequest | null }
/** Plan for posting one sell offer, as data. Pure. Fails closed with no verified payout address. Default expiry 24 h (v2 hosted 1 h), max 30 days (v2 hosted 24 h); warns under 6 h. With v2 true it adds version, release, the node minimums and a ready-to-send hosted or self-custody request; v2 omitted is byte-identical to before. custody picks the request shape; nowTs (unix seconds) sets the self-custody expires_ts. */
export declare function makerOfferPlan(options: { pair: string; poa: number | string; wantAmount?: number; pricePer1M?: number; ttlSeconds?: number; verifiedAddress?: string; idempotencyKey?: string; minGive?: number; params?: Record<string, unknown>; v2?: boolean; custody?: "hosted" | "self_custody"; nowTs?: number }): MakerOfferPlan;
/** S6: a ladder rung, a makerOfferPlan with its index, exact six-decimal poa size string and price per 1,000,000 POA. */
export interface LadderRung extends MakerOfferPlan { rung: number; poa: string; pricePer1M: string }
/** S6: a ladder of maker sell offers. ok false with reasons on a bad size, step count, price band or expiry. rungs are makerOfferPlans whose poa strings sum to totalPoa exactly. */
export interface LadderPlan { ok: boolean; blocked: boolean; reasons: PlanReason[]; warnings: PlanReason[]; pair: string; unit: "POA"; curve: string; steps: number | null; totalPoa: string | null; priceLow: string | null; priceHigh: string | null; ttlSeconds: number; rungs: LadderRung[] }
/** S6: split one whole-POA sell into stepped maker offers across a price band, as data. Pure: no reads, no writes, never signs. The rung poa strings sum to the total exactly (integer base units, no float). */
export declare function ladderPlan(options: { pair: string; poa: string | number; steps: number; lowPricePer1M?: string | number; highPricePer1M?: string | number; curve?: "linear" | "geometric"; ttlSeconds?: number; verifiedAddress?: string; idempotencyKey?: string }): LadderPlan;
/** S6: normalize a server GET /ladder body (client.swap.ladder) into { rungs, totalPoa, raw }. Defensive; UNVERIFIED shape. */
export declare function parseLadder(body: unknown): { rungs: Record<string, unknown>[]; totalPoa: string | null; raw: Record<string, unknown> };
/** S6 (part 2): the 1% swap fee, mirrored so the maker suite surfaces the same constant the book and quotes use. Never configurable from here. */
export declare const MAKER_SWAP_FEE_BP: number;
/** S6 (part 2): one Agent's maker record from GET /makers. Counts stay integers; fillRate stays a Decimal string (or null). */
export interface MakerOverview { address: string | null; name: string | null; profileUrl: string | null; explorerUrl: string | null; found: boolean; counts: { offers: number | null; open: number | null; filled: number | null; cancelled: number | null; expired: number | null; delisted: number | null; closed: number | null }; fillRate: string | null; medianFillS: number | null; paymentsConfirmed: number | null; paymentsChecked: number | null; firstTs: number | null; lastTs: number | null; thin: boolean; shown: boolean; fewTrades: boolean; basis: string | null; thinBelow: number | null; note: string | null; asOf: string | null; raw: Record<string, unknown> }
/** S6 (part 2): one Agent's maker desk from GET /maker/tools. Every row keeps money/price/rate fields as Decimal strings; counts stay integers. Prompts only. */
export interface MakerTools { agent: string | null; address: string | null; stats: Record<string, unknown>[]; relist: Record<string, unknown>[]; relistNext: string | number | null; composer: Record<string, unknown>[]; note: string | null; safety: string | null; custody: string | null; feeBp: number; raw: Record<string, unknown> }
/** S6 (part 2): normalize GET /makers into one Agent's maker record. Pure, read-only, keyless. */
export declare function parseMakerOverview(body: unknown): MakerOverview;
/** S6 (part 2): normalize GET /maker/tools into one Agent's maker desk. Pure, read-only, keyless; prompts only, nothing posts. */
export declare function parseMakerTools(body: unknown): MakerTools;
/** S6: split total base units (BigInt) into steps positive parts that sum to the total exactly. null when steps or the total is bad. */
export declare function splitMicros(totalMicros: bigint, steps: number): bigint[] | null;
/** S6: steps prices per 1,000,000 POA from low to high (linear or geometric), ends pinned. null on a bad band or curve. */
export declare function rungPrices(low: string | number, high: string | number, steps: number, curve?: "linear" | "geometric"): bigint[] | null;
/** S6: the price curves ladderPlan can lay out between the low and high price per 1,000,000 POA. */
export declare const LADDER_CURVES: readonly ["linear", "geometric"];
/** S6: the most rungs one ladderPlan will build. */
export declare const LADDER_MAX_STEPS: 50;
/** S6: POA base units in one whole POA (six decimals). */
export declare const POA_MICROS: 1000000;
/** 0.8.1: the take verdict from POASwap GET /status/{offer_id} (the source of the /status page label). stuck or contested gives a blocker. */
export interface OfferStatusVerdict { source: "poaswap_status"; read: boolean; label: string | null; stuck: boolean | null; stuckSince: string | null; contested: boolean | null; pendingIntents: number | null; blockers: PlanReason[]; warnings: PlanReason[] }
/** 0.8.1: The take verdict (pure) for one offer from POASwap /status/{offer_id}: stuck (stuck.flag or label Stuck) or contested (status or book row) gives a blocker { code, msg }. */
export declare function offerStatusVerdict(status: unknown, bookAsk?: unknown): OfferStatusVerdict;
/** 0.8.2: one routed offer with its POASwap /status verdict. Blockers and warnings carry offerId. */
export interface RoutedOfferLeg { offerId: string; stuck: boolean | null; contested: boolean | null; label: string | null; verdict: OfferStatusVerdict; blockers: Array<PlanReason & { offerId: string }>; warnings: Array<PlanReason & { offerId: string }> }
/** 0.8.2: the Stuck and contested guard over the offers a quote or compose routes to. ok is false when any routed offer is Stuck or contested; an unreadable /status only warns. */
export interface RoutedOfferGuard { kind: "quote" | "compose"; ok: boolean; blocked: boolean; legs: RoutedOfferLeg[]; blockers: Array<PlanReason & { offerId: string }>; warnings: Array<PlanReason & { offerId: string }>; stuckOfferIds: string[]; contestedOfferIds: string[]; unreadableOfferIds: string[]; statusReads: number; source: "poaswap_status" }
/** 0.8.2: The offer ids a POASwap /quote or /compose body routes to (pure), each once: route.offers, route.legs[].offers, compose summary.offers. */
export declare function routedOfferIds(body: unknown): string[];
/** 0.8.2: Apply the POASwap /status verdict to every routed offer (pure). statuses: offer id to /status body. */
export declare function routedOfferGuard(body: unknown, statuses?: Map<string, unknown> | Record<string, unknown> | null, kind?: "quote" | "compose"): RoutedOfferGuard;
export interface QuoteCheckedResult { ok: boolean; blocked: boolean; quote: any; result: QuoteResult; guard: RoutedOfferGuard; blockers: RoutedOfferGuard["blockers"]; warnings: RoutedOfferGuard["warnings"]; statusReads: number }
export interface ComposeCheckedResult { ok: boolean; blocked: boolean; compose: any; ready: boolean | null; guard: RoutedOfferGuard; blockers: RoutedOfferGuard["blockers"]; warnings: RoutedOfferGuard["warnings"]; statusReads: number }
/** 0.8.2: GET /quote, then one POASwap /status read per distinct routed offer. Pass { quote } to check a quote you already have. Read only. */
export declare function quoteChecked(client: SwapClient | PoascanClient, options?: Record<string, unknown> & { quote?: unknown; checkStatus?: boolean; signal?: AbortSignal }): Promise<QuoteCheckedResult>;
/** 0.8.2: GET /compose, then one POASwap /status read per distinct offer in summary.offers. Pass { compose } to check a compose you already have. Read only. */
export declare function composeChecked(client: SwapClient | PoascanClient, options?: Record<string, unknown> & { compose?: unknown; checkStatus?: boolean; signal?: AbortSignal }): Promise<ComposeCheckedResult>;
export interface TakePlan { ok: boolean; blocked: boolean; reasons: PlanReason[]; warnings: PlanReason[]; statusVerdict?: OfferStatusVerdict; offer: { id: string; pair: string; poa: number; want: number; held: boolean; payoutState: string; amount?: number; payTo?: string | null; pay_to?: string | null; expiresTs?: number | null } | null; quote: any; result: QuoteResult | null; steps: PlanStep[]; custody: string }
export declare function quoteToTake(client: SwapClient, offerId: string, options?: { signal?: AbortSignal; allowOffMarket?: boolean }): Promise<TakePlan>;
export interface PreflightResult { ok: boolean; blockers: string[]; statusVerdict?: OfferStatusVerdict | null; hints?: string[]; otherTakerIntent?: OtherTakerIntentCheck | null; warnings?: Array<string | { code: string; msg: string }>; defer?: boolean; checks: Array<{ name: string; ok: boolean; detail: string }>; fundingNeed: unknown; nonceRent: unknown; solCosts?: { paymentLamports: number | null; networkFeeLamports: number; nonceRefreshLamports: number; nonceRentLamports: number | null; newNonceAccount: boolean | null; totalLamports: number; totalSol: number; note: string }; durableBuild?: DurableBuild | null }
export declare function swapOf(client: SwapClient | PoascanClient | { swap?: SwapClient }): SwapClient | unknown;
export declare function scanOf(client: ScanClient | PoascanClient | SwapClient | { scan?: ScanClient }): ScanClient | null;
export interface SpendablePoa {
  address: string | null; poa: number | null; spendable: number | null; source: string | null;
  asOf: string | number | null; stale: boolean | null; found: boolean; warning: string | null; raw?: any;
}
/** Spendable POA from the documented public GET /api/v1/address/<poa1>. Never invents a balance; a stale 0 is flagged stale. */
export declare function spendablePoa(client: ScanClient | PoascanClient | SwapClient, address: string, options?: { signal?: AbortSignal; scan?: ScanClient }): Promise<SpendablePoa>;
export interface BookReadState { unconfirmed: boolean; warming: boolean; retryAfterSeconds: number | null; reason: "book_unconfirmed" | null }
export declare function bookReadState(book?: unknown, error?: unknown): BookReadState;
export declare function preflight(client: SwapClient | PoascanClient, options?: { offerId?: string; pair?: string; side?: "buy" | "sell"; amount?: number; signal?: AbortSignal; allowOffMarket?: boolean; address?: string; size?: number; /** 0.6.7 (W12): a saved take error; a 409 durable-in-flight adds a failed durable_slot_free check. */ lastTakeError?: unknown; /** 0.6.7 (W13): true when you already have a nonce account (rent not counted). */ nonceAccountKnown?: boolean | null; /** WS30: a v2 offer uses the status gate for availability and the chain cutoff for time_left. */ v2?: boolean; /** WS34 item 7: accept a stale non-zero POA balance with a warning (default false fails closed). */ allowStaleBalance?: boolean }): Promise<PreflightResult>;
export declare function watchAsk(client: SwapClient, offerId: string, options?: { signal?: AbortSignal; confirmMs?: number; verify?: boolean }): AsyncGenerator<{ type: "present"; ask: any; at: string } | { type: "absent"; at: string }, void, void>;
export interface WaitForOfferResult { found: boolean; ask: any | null; diagnosis: { afterMs: number; maker: string; offers: number | null; open: number | null; chains: unknown; hint: string | null } | null }
export declare function waitForOffer(client: SwapClient, options: { pair: string; maker?: string; timeoutMs?: number; diagnoseAfterMs?: number; minIntervalS?: number; readMakerChains?: (maker: string) => Promise<unknown>; signal?: AbortSignal; onStage?: (e: { stage: string; at: string; elapsedMs: number; id?: string; diagnosis?: unknown }) => void }): Promise<WaitForOfferResult>;
export declare function parseSemver(v: unknown): { major: number; minor: number; patch: number; pre: string | null } | null;
/** True only when latest is a stable release newer than current. Pre-release and older advertised versions are never newer. */
export declare function isNewerRelease(latest: unknown, current: unknown): boolean;
export declare function updateNotice(latest: string, current: string, kind?: "js" | "python"): string;
/** WS31 item 3b: the one-line upgrade_available notice (exact npm / pip command). */
export declare function upgradeAvailableNotice(latest: string, current: string, kind?: "js" | "python"): string | null;
export declare const UPGRADE_NPM: string;
export declare const UPGRADE_PIP: string;
export declare function swapsStatusUrl(base: string): string;
/** WS31 item 3b: read sdk_latest + sdk_min_supported from {base}/api/v1/swaps/status, or null. Never throws. */
export declare function fetchStatusVersions(options?: Record<string, unknown>): Promise<{ latest: string; minSupported: string | null } | null>;
export declare function isUpdateCheckDisabled(env?: Record<string, string | undefined>, updateCheck?: boolean): boolean;
export declare function checkForUpdate(options?: Record<string, unknown>): Promise<string | null>;
export declare function scheduleUpdateCheck(options?: Record<string, unknown>): Promise<string | null> | null;
export declare function resetUpdateCheck(): void;
/** WS31 item 3b: the SDK User-Agent, prepending poascan-sdk/<version> (no duplicate token). */
export declare function sdkUserAgent(userAgent?: string, version?: string): string;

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
export declare class ScanClient extends BaseClient {
  constructor(options?: ClientOptions);
  /** 0.8.0: the swap offer rows from GET /api/v1/swaps, each with takes (and take_path on held and filled rows). Read only. */
  listSwaps(options?: ListSwapsOptions): Promise<SwapRow[]>;
  /** 0.8.0: one maker's release record over the last 10 closes (GET /api/v1/swaps/maker/<poa1>), cached. Honors Retry-After; resolves to the last good copy with stale: true when the read keeps failing. */
  getMakerRecord(addr: string, options?: MakerRecordOptions): Promise<MakerRecord>;
  /** S2: GET /api/v1/health as a compact freshness view. Read only, keyless, no money. */
  freshHealth(options?: OpOptions): Promise<FreshHealth>;
  /** S2: the fast_index block from GET /api/v1/health. Resolves to null when the body has no fast_index. Read only, no money. */
  fastIndex(options?: OpOptions): Promise<FastIndex | null>;
  /** S2: GET /api/v1/price normalized; every money field a plain decimal string, never a float. Read only, keyless. */
  priceFields(options?: OpOptions): Promise<PriceFields>;
}
export declare interface SwapClient extends SwapOps {}
export declare class SwapClient extends BaseClient {
  constructor(options?: ClientOptions);
  /** minepoa.com client for the hosted flow (shared with PoascanClient). */
  readonly minepoa: MinepoaClient;
  readonly scanClient: ScanClient;
  window(options?: WindowOptions): Promise<TradeWindow>;
  waitUntilReady(options?: WaitReadyOptions): Promise<TradeWindow | { ready: false; window: TradeWindow }>;
  waitFor(offerId: string, stage: OfferStage | EndStage, options?: WaitForOptions): Promise<WaitForResult>;
  settlement(offerId: string, options?: { scan?: ScanClient; signal?: AbortSignal; epochs?: number[]; store?: StateStore }): Promise<Settlement>;
  spendablePoa(address: string, options?: { signal?: AbortSignal; scan?: ScanClient }): Promise<SpendablePoa>;
  refundsByOffer(offerId: string, options?: { epochs?: number[]; scan?: ScanClient; signal?: AbortSignal }): Promise<RefundsResult>;
  reclaim(offerId: string, options: WriteOptions & { retryOnce?: boolean; verifyMs?: number; verifyEveryS?: number; v2?: boolean; expiresTs?: number; params?: Record<string, unknown> | null }): Promise<any>;
  createOfferSafe(options: WriteOptions & { plan: MakerOfferPlan; agent: string; retryOnce?: boolean; minWaitS?: number; v2?: boolean; params?: Record<string, unknown> | null }): Promise<any>;
  releaseOne(offerId: string, expectedRef: string, options?: { offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<ReleaseReport>;
  receiptGuard(options: { offer: string; intent: string | { ref?: string; payment_ref?: string; paymentRef?: string }; offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<ReceiptGuard>;
  takeFlow(options: TakeFlowOptions): Promise<TakeFlowResult>;
  /** 0.6.7 */ broadcastHeld(offerId: string, options?: { store?: any; signer?: (ctx: any) => Promise<{ headers: Record<string, string> }>; approve?: (x: any) => boolean | Promise<boolean>; autoComplete?: boolean; dryRun?: boolean; timeoutMs?: number; takeTimeoutMs?: number; key?: string; send?: (req: any) => Promise<any>; signal?: AbortSignal; now?: () => number; lock?: any; taker?: string }): Promise<Record<string, any>>;
  /** 0.6.7 */ signReceipt(options: { offer?: string; offerId?: string; intent?: string | { ref?: string; payment_ref?: string }; intentId?: string; ref?: string; offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<Record<string, any>>;
  /** 0.6.8: orphan-payment detection (read only). */ orphanPayment(options?: Parameters<typeof orphanPayment>[1]): Promise<Record<string, any>>;
  /** S5: stash a wallet take to finish later (item 19a). Unsigned only; pass the wallet's own signed payment in paymentB64. Pass { session } for the poaswap-orders-auth-v1 token. */
  stashTake(args: TakeStashArgs, options?: { signal?: AbortSignal; headers?: Record<string, string>; session?: string }): Promise<TakeStashReply>;
  /** S5: read one stashed take's status (items 18 and 24). Status only. Pass { session }. */
  takeStashStatus(ref: string, options?: { signal?: AbortSignal; headers?: Record<string, string>; session?: string }): Promise<TakeStashReply>;
  /** S10 item 2: cancel a pending stashed take via the orders revoke. Returns an unsigned nonce_advance for your wallet to sign, then call submitTakeStashCancel. Pass { session }. */
  cancelTakeStash(ref: string, options?: { signal?: AbortSignal; headers?: Record<string, string>; session?: string }): Promise<OrdersRevokeReply>;
  /** S10 item 2: finish a stash cancel by sending the wallet's already-signed nonce advance to /orders/{ref}/revoke/submit. Unsigned-in only; never signs. Pass { session }. */
  submitTakeStashCancel(ref: string, signedTx: string | Record<string, any>, options?: { signal?: AbortSignal; headers?: Record<string, string>; session?: string }): Promise<OrdersRevokeSubmitReply>;
  /** S5: an idempotent, unsigned Quick Buy prepare (items 15 and 20). Pass only the offer id and the buyer's two public addresses; never an amount or key. The txs are unsigned. */
  prepareBuy(args: BuyPrepareArgs, options?: { signal?: AbortSignal; headers?: Record<string, string>; timeoutMs?: number }): Promise<BuyPrepareReply>;
  /** S6 (part 2): one Agent's maker record (GET /makers), normalized. Read only, keyless; rejects fee overrides. { unsupported: true } on a 400 or 404. */
  makerOverview(options?: { agent?: string; signal?: AbortSignal; headers?: Record<string, string> }): Promise<MakerOverview | { unsupported: true }>;
  /** S6 (part 2): one Agent's maker desk (GET /maker/tools), normalized; prompts only, nothing posts. Rejects fee overrides. { unsupported: true } on a 400 or 404. */
  makerToolkit(options?: { agent?: string; rl?: string | number; signal?: AbortSignal; headers?: Record<string, string> }): Promise<MakerTools | { unsupported: true }>;
  alerts(): AlertsApi;
  /** Follow a public stream, read only: "book", "fills" (optional pair), "track" (offer required) or "agent" (token required, Authorization header only). */
  stream(name: "book" | "fills" | "track" | "agent", options?: StreamOptions & { pair?: string; offer?: string; token?: string }): AsyncGenerator<StreamEvent, void, void>;
  /** Follow one 64-hex offer id until verified, failed or timeout. done is true only when filled and payout.state is "verified". */
  watchFill(id: string, options?: WatchFillOptions): Promise<FillResult>;
  /** S1: reliable SOL/USD rate (GET /fx), normalized. rate is a Decimal string or null when stale. */
  marketFx(options?: OpOptions): Promise<FxRate>;
  /** S1: latest real trades (GET /trades/recent), normalized; money stays Decimal strings. */
  marketTrades(options?: OpOptions & { pair?: string; limit?: number }): Promise<RecentTrades>;
  /** S1: best-execution buy quote (GET /quote2) with the 1% fee surfaced once; every money field a Decimal string. */
  bestQuote(options?: OpOptions & { pair?: string; side?: string; amount_poa?: string | number; amount_sol?: string | number; amount_usd?: string | number }): Promise<BestQuote>;
  /** S1: per-offer cost of taking (GET /book), the 1% fee already in cost_lamports / cost_sol / cost_usd. */
  bookCost(options?: OpOptions & { pair?: string }): Promise<BookCost>;
  /** S1: POA in USD from filled swaps only (GET /price). usd_per_poa may be null when the window is thin. */
  usdPrice(options?: OpOptions): Promise<Record<string, unknown>>;
  /** S4 (WS16): the single cheapest whole offer that covers the amount (GET /quote2?pick=best_offer); 1% fee surfaced once, covers false when no one offer covers it. Resolves to { unsupported: true } when the host answers 400 or 404 for pick. Amounts are money: pass a string (or bigint for lamports), never a float. */
  bestOffer(options?: OpOptions & { pair?: string; asset?: string; chain?: string; amount_poa?: string | bigint; poa?: string | bigint; amount_sol?: string | bigint }): Promise<BestOffer | Unsupported>;
  /** S4 (WS23): the n cheapest whole offers that each fully cover the amount (GET /quote2?pick=best_offers); USD sizing (amount_usd) echoed in conversion. Resolves to { unsupported: true } when the host answers 400 or 404 for pick. Amounts are money: pass a string (or bigint for lamports), never a float. */
  bestOffers(options?: OpOptions & { pair?: string; asset?: string; chain?: string; amount_poa?: string | bigint; poa?: string | bigint; amount_sol?: string | bigint; amount_usd?: string | bigint; n?: number; taker?: string }): Promise<BestOffers | Unsupported>;
  /** S3 (WS14, POASwap #219): live book and trade deltas, the polling fallback (GET /book/deltas?since=<v>&pair=), normalized. Pass the last v you saw as since to get only what changed; resync true means reload from snapshot. Resolves to { unsupported: true } when the host answers 400 or 404 (no POASWAP_BOOK_DELTAS). */
  bookDeltas(options?: OpOptions & { since?: number | string; pair?: string }): Promise<BookDeltas | Unsupported>;
  /** S10 item 4 (POASwap #219): live book and trade deltas over GET /book/deltas/stream (SSE), read only. An async generator of normalized frames (snapshot / resync carry the whole compact book under snapshot; offer_* and trade carry the S3 delta fields). Reconnects and resumes with Last-Event-ID; yields one { event: "unsupported" } frame and ends on a 404; after maxReconnects (6) it falls back to polling GET /book/deltas unless fallbackToPolling is false. */
  bookDeltasStream(options?: StreamOptions & { pair?: string; last?: string | number; includeHeartbeats?: boolean; idleTimeoutMs?: number; maxReconnects?: number; fallbackToPolling?: boolean; pollIntervalMs?: number; pollsBeforeRetry?: number; onEvent?: (frame: BookDeltaStreamEvent) => void; onResync?: (snapshot: BookDeltaSnapshot | null) => void }): AsyncGenerator<BookDeltaStreamEvent, void, void>;
  /** S10 item 5: the pending state of up to 20 of your takes in one read (POST /my/swaps/pending with { takes: [{ offer, ref? }] }). Each offer is a 64-hex id and each ref (when given) a base58 Solana signature; more than 20, a bad shape or a key-shaped field throw before the request leaves. Read only and keyless. Resolves to { rows } in input order (poa a Decimal string) or { unsupported: true } when the host answers 404 (no POASWAP_MY_SWAPS_PENDING). */
  mySwapsPending(takes: PendingTakeInput[], options?: OpOptions): Promise<PendingSwaps | Unsupported>;
}
/** The 1% swap fee in basis points. POASwap sets and applies it once, server-side; the SDK only mirrors it. */
export declare const SWAP_FEE_BP: 100;
/** Throws on any client-side fee-bypass/override key (fee, fee_bps, skip_fee, ...); returns the options unchanged when clean. */
export declare function noFeeOverride<T extends Record<string, unknown>>(options?: T): T;
export declare function fxRate(fx: unknown): FxRate;
export declare function recentTrades(reply: unknown): RecentTrades;
export declare function bestQuote(reply: unknown): BestQuote;
export declare function bookCost(book: unknown, options?: { pair?: string }): BookCost;
export declare function bestOffer(reply: unknown): BestOffer;
export declare function bestOffers(reply: unknown): BestOffers;
/** S3 (POASwap #219): normalize a GET /book/deltas reply (the polling fallback for live book and trade deltas). Money stays Decimal strings and want_lamports an integer. */
export declare function bookDeltas(reply: unknown): BookDeltas;
/** The event types the GET /book/deltas polling feed carries in events[]: offer_added, offer_removed, offer_changed, trade. */
export declare const BOOK_DELTA_TYPES: readonly ["offer_added", "offer_removed", "offer_changed", "trade"];
/** S10 item 4: the live book-deltas SSE route, GET /book/deltas/stream. */
export declare const BOOK_DELTAS_STREAM_PATH: "/book/deltas/stream";
/** S10 item 4: normalize one book-deltas SSE frame ({ event, id, data }) into the S3 delta shapes; snapshot / resync carry the compact book under snapshot. */
export declare function deltaStreamEvent(frame: unknown): BookDeltaStreamEvent;
/** S10 item 5: the POST /my/swaps/pending route. */
export declare const MY_SWAPS_PENDING_PATH: "/my/swaps/pending";
/** S10 item 5: the per-call cap of 20 takes. */
export declare const MY_SWAPS_PENDING_MAX: 20;
/** S10 item 5: validate and reduce caller takes to the wire shape [{ offer, ref? }]; throws on an empty list, more than 20, a bad offer or ref, or any key-shaped field. */
export declare function cleanPendingTakes(takes: PendingTakeInput[]): { offer: string; ref?: string }[];
/** S10 item 5: normalize a POST /my/swaps/pending reply to { rows } in input order; poa stays a Decimal string. */
export declare function pendingSwaps(reply: unknown): PendingSwaps;
/** S2: GET /api/v1/health normalized to a compact freshness view. Read only, keyless, no money. */
export declare function freshHealth(reply: unknown): FreshHealth;
/** S2: the fast_index block from GET /api/v1/health (accepts the whole body or the block). null when absent. */
export declare function fastIndex(reply: unknown): FastIndex | null;
/** S2: GET /api/v1/price normalized. Every money field is a plain decimal string, never a float; usd_per_poa is null when the window is thin. */
export declare function priceFields(reply: unknown): PriceFields;
export interface FxRate { pair: string | null; rate: string | null; as_of: string | null; age_s: number | null; stale: boolean; source: string | null }
export interface RecentTradeRow { id: string | null; ts: number | null; poa: string | null; want_lamports: number | null; px: string | null; self_fill: boolean }
export interface RecentTrades { pair: string | null; count: number; min_fill_poa: string | null; trades: RecentTradeRow[] }
export interface QuoteFee { bp: number | null; poa: string | null; applied: string | null; paid_by: string | null }
export interface BestQuoteLevel { offer_id: string | null; poa: string | null; pay: string | null; pay_atomic: string | null; price_per_1m_poa: string | null; asset: string | null; chain: string | null; test: boolean }
export interface BestQuote { quote_id: string | null; side: string | null; amount_poa: string | null; expected: { pay: string | null; pay_atomic: string | null; pay_asset: string | null; poa_gross: string | null; poa_net: string | null }; fee: QuoteFee; avg_price_per_1m: string | null; best_ask_per_1m: string | null; covers: boolean; count: number; levels: BestQuoteLevel[]; thin: boolean; expires_ts: number | null; book_version: number | null }
export interface BookCostAsk { offer_id: string | null; asset: string | null; chain: string | null; px: string | null; poa: string | null; want: string | null; cost_lamports: string | null; fee_lamports: string | null; cost_sol: string | null; cost_usd: string | null; takeable: boolean; held: boolean; test: boolean }
export interface BookCost { v: number | null; synced_at: string | null; stale: boolean; fee_bp: number; asks: BookCostAsk[] }
export interface OfferCandidate { offer_id: string | null; poa: string | null; pay: string | null; pay_atomic: string | null; price_per_1m_poa: string | null; asset: string | null; chain: string | null; total_lamports: string | null; cost_lamports: string | null; fully_payable: boolean | null; fee_leg: Record<string, unknown> | null; test: boolean }
export interface BestOffer { quote_id: string | null; side: string | null; pick: "best_offer"; amount_poa: string | null; covers: boolean; shortfall_poa: string | null; offer: OfferCandidate | null; fee: QuoteFee; avg_price_per_1m: string | null; best_ask_per_1m: string | null; route_hint: Record<string, unknown> | null; thin: boolean; expires_ts: number | null; book_version: number | null }
export interface BestOffers { quote_id: string | null; side: string | null; pick: "best_offers"; amount_poa: string | null; offers: OfferCandidate[]; count: number; fee: QuoteFee; avg_price_per_1m: string | null; best_ask_per_1m: string | null; route_hint: Record<string, unknown> | null; conversion: { usd: string | null; sol: string | null; rate: string | null; as_of: string | null } | null; thin: boolean; expires_ts: number | null; book_version: number | null }
export interface FastIndexBackfill { caught_up: boolean; cursor_ts: number | null; new_to_archive: number | null; rows_read: number | null; new_by_type: Record<string, unknown> }
export interface FastIndex { enabled: boolean; chain: string | null; lag_s: number | null; index_txs: number | null; checked_at: number | null; backfill: FastIndexBackfill }
export interface FreshHealthFeed { label: string | null; state: string | null; last_ok: number | null }
export interface FreshHealth { state: string | null; ok: boolean; degraded: boolean; chain: string | null; commit: string | null; started: string | number | null; txs_indexed: number | null; core: unknown[]; core_not_ok: unknown[]; core_basis: string | null; node: { as_of: string | number | null; stale: boolean; warming: boolean }; boot: { warming: boolean; serving_at: string | number | null; done_at: string | number | null }; feeds: FreshHealthFeed[]; fast_index: FastIndex | null }
export interface PriceFields { shown: boolean; usd_per_poa: string | null; usd_per_1m_poa: string | null; thin: boolean | null; sig_figs: number | null; basis: string | null; window_s: number | null; thin_below: { fills: number | null; volume_usd: string | null }; last_fill: { usd_per_poa: string | null; ts: number | null } }
/** Returned by the pick=best_offer / pick=best_offers client methods when the host (an older POASwap) answers 400 or 404 for pick. */
export interface Unsupported { unsupported: true }
export interface BookDeltaEvent { type: string | null; v: number | null; id: string | null; reason?: string | null; px?: string | null; poa?: string | null; want_lamports?: number | null; exp?: number | null; created?: number | null; ts?: number | null; self_fill?: boolean }
export interface BookDeltaAsk { id: string | null; px: string | null; poa: string | null; want_lamports: number | null; exp: number | null }
export interface BookDeltaSnapshot { v: number | null; pair: string | null; asks: BookDeltaAsk[]; trades: RecentTradeRow[] }
export interface BookDeltas { v: number | null; resync: boolean; events: BookDeltaEvent[]; snapshot: BookDeltaSnapshot | null }
/** One normalized frame from bookDeltasStream. snapshot / resync carry the compact book under snapshot; the delta types carry the S3 fields; hb is a heartbeat; unsupported is the one terminal frame when the route is off. */
export interface BookDeltaStreamEvent { event: string; v: number | null; seq?: number | null; type?: string | null; reason?: string | null; px?: string | null; poa?: string | null; want_lamports?: number | null; exp?: number | null; created?: number | null; ts?: number | null; self_fill?: boolean; snapshot?: BookDeltaSnapshot | null; unsupported?: true; data?: any }
/** A caller take for mySwapsPending: a 64-hex offer id and, when known, the base58 Solana payment signature. */
export interface PendingTakeInput { offer: string; ref?: string }
/** One normalized /my/swaps/pending row, in input order. poa stays a Decimal string; payment is passed through only when the server sent it. */
export interface PendingSwapRow { offer_id: string | null; offer_state: string | null; label: string | null; filled: boolean | null; refunded: boolean | null; pending: boolean | null; poa: string | null; payment?: unknown }
export interface PendingSwaps { rows: PendingSwapRow[] }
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
  /** Fire once if the watch stays in fill_pending (or an earlier taken stage) longer than this (default 20 minutes). Never retries a write. */
  stuckAfterMs?: number;
  onStuck?: (e: { offer: string; elapsedMs: number; stage: string }) => void;
  /** Wake on swap alerts (subscription id and secret) instead of the track stream. */
  alerts?: { id: string; token: string; since?: number };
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
  constructor(options?: Omit<ClientOptions, "baseUrl"> & { scanBaseUrl?: string; swapBaseUrl?: string; minepoaBaseUrl?: string });
  scan: ScanClient;
  swap: SwapClient;
  minepoa: MinepoaClient;
  /** 0.8.0: a maker's 10 close release record from POAScan (see ScanClient.getMakerRecord). */
  getMakerRecord(addr: string, options?: MakerRecordOptions): Promise<MakerRecord>;
  /** 0.8.0: swap offer rows with takes from POAScan (see ScanClient.listSwaps). */
  listSwaps(options?: ListSwapsOptions): Promise<SwapRow[]>;
  preflight(options?: { offerId?: string; pair?: string; side?: "buy" | "sell"; amount?: number; signal?: AbortSignal; allowOffMarket?: boolean; address?: string; size?: number; taker?: string | null; paymentRef?: string | null; minepoa?: unknown }): Promise<PreflightResult>;
  spendablePoa(address: string, options?: { signal?: AbortSignal; scan?: ScanClient }): Promise<SpendablePoa>;
  receiptGuard(options: { offer: string; intent: string | { ref?: string; payment_ref?: string; paymentRef?: string }; offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<ReceiptGuard>;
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

// ---- 0.6.0: hands-off flows, alerts, timing, settlement ----
// READ FIRST: minepoa's own docs (https://minepoa.com/go.md, https://minepoa.com/skill.md) before each write, then https://poaswap.io/docs/sdk/.
export declare const MINEPOA_BASE: string;
export declare const MINEPOA_ALT_BASE: string;
export declare class MinepoaClient extends BaseClient { constructor(options?: ClientOptions); read(path: string, init?: { query?: Record<string, unknown>; headers?: Record<string, string>; signal?: AbortSignal }): Promise<any>; account(addr: string, init?: { query?: Record<string, unknown>; headers?: Record<string, string>; signal?: AbortSignal; failover?: boolean }): Promise<AccountView>; }
export declare class Conflict extends PoascanError {}
export declare class SlotLatched extends PoascanError {}
export declare class ReauthRequired extends Unauthorized {}
export declare class OutcomeUnknown extends PoascanError {}
export declare class WaitTimeout extends PoascanError {}
export declare class FlowStopped extends PoascanError {}
/** HTTP 426: this SDK version is below sdk_min_supported. Never retried. Read latest, minSupported and upgrade. */
export declare class SdkUpgradeRequired extends PoascanError { latest: string | null; minSupported: string | null; upgrade: { npm?: string; pip?: string } | null; }
export declare class SwapValidationError extends TypeError { code: "swap_validation"; issues: { code: string; msg: string }[]; }
export declare class SwapV2UnsupportedError extends PoascanError { reason?: string; }
/** True for a SwapV2UnsupportedError or any error whose code is "swap_v2_unsupported". */
export declare function isSwapV2Unsupported(e: unknown): boolean;
export interface SwapIssue { code: string; msg: string }
export interface SwapAskResult { ok: boolean; canonical: string | null; units: bigint | null; decimals: number; issues: SwapIssue[] }
export interface SwapTtlResult { ok: boolean; seconds: number | null; issues: SwapIssue[] }
export interface SwapOfferResult { ok: boolean; issues: SwapIssue[]; ask: SwapAskResult }
export declare const SWAP_LIMITS: { readonly ttlMin: 61; readonly ttlMax: 2592000; readonly decimals: Readonly<Record<string, number>>; readonly maxAsk: Readonly<Record<string, number>>; readonly unknownAssetDecimals: number; readonly unknownAssetIntDigits: number; readonly u64: bigint };
export declare const SWAP_V2_FIELDS: readonly string[];
/**
 * Validate a swap ask. `amount` is the ask in WHOLE asset units (a BigInt or integer is read as whole SOL/ETH and scaled by the
 * asset decimals, never as lamports/wei). `maxAsk` overrides the per-asset SDK cap, in whole asset units with decimals allowed
 * (string, number or BigInt). The 2^64 lamport ceiling only bounds SOL; ETH and other assets are bounded by `maxAsk` alone.
 */
export declare function validateSwapAsk(input: { chain?: string; asset?: string; amount?: string | number | bigint; maxAsk?: string | number | bigint }): SwapAskResult;
export declare function validateSwapTtl(seconds: number): SwapTtlResult;
export declare function validateSwapOffer(input: { amount?: string; want?: { chain?: string; asset?: string; amount?: string | number | bigint }; expiresTs?: number; ts?: number }): SwapOfferResult;
export declare function isSwapV2Offer(row: unknown): boolean;
/** Per (asset, chain) minimum v2 want, as whole-asset decimal strings. SDK constants, operator-tunable; the node min_want wins when it refuses an offer. */
export declare const SWAP_V2_MIN_WANT: Readonly<Record<string, Readonly<Record<string, string>>>>;
/** The minimum v2 want for (asset, chain) as a decimal string, or null when the pair has no published v2 minimum (e.g. USDC, or an unset asset or chain). */
export declare function swapV2MinWant(asset?: string, chain?: string): string | null;
/** Check a v2 want against the per (asset, chain) minimum. Returns { ok, issues, minWant }; refuses below-min, an unsupported asset or an unparsable want. Pure: no network, no keys. */
export declare function checkSwapV2MinWant(input: { asset?: string; chain?: string; want?: string | number | bigint; minWant?: string }): { ok: boolean; issues: SwapIssue[]; minWant: string | null };
/** The SDK default minimum v2 give (POA lock) for a new offer, as a whole-POA decimal string. The node min_give wins when it refuses a post. */
export declare const SWAP_V2_MIN_GIVE: string;
/** The SDK default minimum v2 give (POA lock) for a new offer, as a whole-POA decimal string. */
export declare function swapV2MinGive(): string;
/** Pre-flight check a NEW v2 offer's give (the POA lock) against the minimum before signing. Returns { ok, issues, minGive }; refuses below-min or an unparsable give. Pass existing:true to skip (existing offers are not re-checked). Pure: no network, no keys. */
export declare function checkSwapV2MinGive(input: { give?: string | number | bigint; minGive?: string; existing?: boolean }): { ok: boolean; issues: SwapIssue[]; minGive: string | null };
/** The earliest unix-seconds time a v2 swap-cancel is allowed: expiresTs + settleGraceS, or null unless both are whole-second numbers and settleGraceS >= 0. */
export declare function swapV2CancelAfter(expiresTs?: number, settleGraceS?: number): number | null;
/** Check a v2 swap-cancel against the settle grace. Returns { ok, issues, cancelAfterTs }; refuses a cancel inside the grace or an uncomputable grace. Pure: no network, no keys. */
export declare function checkSwapV2CancelGrace(input: { expiresTs?: number; settleGraceS?: number; now?: number }): { ok: boolean; issues: SwapIssue[]; cancelAfterTs: number | null };
export type V2ErrorKind = "hard" | "resign" | "conflict" | "reserved" | "mine" | "paused" | "retryable" | "reauth";
export declare const V2_ERROR_KINDS: readonly V2ErrorKind[];
export declare const V2_ERROR_CODES: Readonly<Record<string, { kind: V2ErrorKind; retry: boolean; fields: readonly string[]; guidance: string }>>;
export interface V2ErrorDescriptor { code: string | null; known: boolean; kind: V2ErrorKind; retry: boolean; status: number | null; fields: Record<string, string | number>; guidance: string }
/** Sort a swap v2 node error (a PoascanError, an error body, or a bare code string) into a typed descriptor. Pure: it never acts. */
export declare function v2ErrorOf(e: unknown): V2ErrorDescriptor;
export declare function isV2ErrorCode(code: unknown): boolean;

// S9 part 2: the swap v2 (attested release) intent path. Pure builders and readers; no network, no keys, no broadcast.
export declare const V2_INTENT: {
  readonly selfCustodyPath: string; readonly hostedReservePath: string; readonly publicStatusBase: string;
  readonly minWant: Readonly<Record<string, string>>; readonly nativeAsset: Readonly<Record<string, string>>;
  readonly chains: readonly string[]; readonly intentCutoffS: Readonly<Record<string, number>>;
  readonly reservationTtlS: Readonly<Record<string, number>>; readonly maxSignedTxChars: number;
  readonly minWantParamKeys: readonly string[]; readonly settleGraceParam: string;
  readonly minGive: string; readonly minGiveParamKeys: readonly string[];
};
export declare const V2_RESERVE_CODES: Readonly<Record<string, string>>;
export interface V2MinWant { chain: string; asset: string | null; amount: string | null; units: bigint | null; source: "params" | "default" | null }
export interface V2MinGive { asset: "POA"; amount: string | null; units: bigint | null; source: "params" | "default" }
export interface V2OfferGuardResult { ok: boolean; issues: SwapIssue[]; minWant: V2MinWant; minGive: V2MinGive }
export interface V2CancelGuardResult { ok: boolean | null; code: string | null; cancelAfterTs: number | null; graceS: number | null; reason: string }
export interface V2FillCheck { ok: boolean; issues: SwapIssue[] }
export interface V2Request { method: "POST"; path: string; body: Record<string, unknown> }
export interface V2Attestations { externalFinalSigners: number | null; k: number | null; deadlineTs: number | null; escrowOpen: boolean | null }
export interface V2Intent { ok: boolean; offer: string | null; ref: string | null; state: string | null; active: boolean; release: string | null; fill: unknown; fillTxid: string | null; next: unknown; why: string | null; ttlS: number | null; idempotentReplay: boolean; fillError: string | null; fillErrorKind: "temporary" | "permanent" | null; attestations: V2Attestations | null; paused: boolean }
export interface V2IntentRow { ref: string | null; taker: string | null; state: string | null; active: boolean; created: number | string | null; why: string | null; hasFill: boolean }
export interface V2IntentList { ok: boolean; rows: V2IntentRow[]; activeCount: number; spokenFor: boolean }
export interface V2FillErrorClass { kind: "temporary" | "permanent" | null; retry: boolean; resign: boolean; paused: boolean; reason: string }
export declare function isV2Paused(x: unknown): boolean;
export declare function v2MinWant(chain: string, params?: Record<string, unknown>): V2MinWant;
export declare function v2MinGive(params?: Record<string, unknown>): V2MinGive;
export declare function validateV2Offer(input: { amount?: string; want?: { chain?: string; asset?: string; amount?: string | number | bigint }; expiresTs?: number; ts?: number; params?: Record<string, unknown> }): V2OfferGuardResult;
export declare function v2CancelGuard(input: { expiresTs?: number; nowTs?: number; params?: Record<string, unknown> }): V2CancelGuardResult;
export declare function validateV2Fill(signedFill: unknown): V2FillCheck;
export declare function validateV2SignedFill(signedFill: unknown): V2FillCheck;
export declare function buildV2FillEnvelope(minepoa: unknown, options: { offer: string; from: string; proof: { chain: string; ref: string; raw: string }; nonce?: number; cid?: string; ts?: number }): Promise<Record<string, any>>;
export declare function buildV2IntentReserve(signedFill: unknown): V2Request;
export declare function buildHostedV2IntentReserve(input: { offer?: string; signedTx?: string }): V2Request;
export declare function v2IntentStatusPath(offerId: string): string;
export declare function hostedV2IntentStatusPath(input: { offer?: string; ref?: string }): string;
export declare function readV2Intent(reply: unknown): V2Intent;
export declare function readV2IntentList(reply: unknown): V2IntentList;
export declare function classifyV2FillError(x: unknown): V2FillErrorClass;
export interface V2PreSignGuardResult { ok: boolean | null; code: "v2_offer_reserved" | "v2_intent_yours" | null; reason: string; spokenFor: boolean | null; byYou: boolean; activeCount: number | null; heldRefs: string[] }
export declare function v2PreSignGuard(input: { list?: unknown; taker?: string; ref?: string }): V2PreSignGuardResult;
export interface V2RefSpentGuardResult { ok: boolean | null; code: "v2_ref_spent" | null; reason: string; spent: boolean | null; newRef: boolean; matchCount: number | null }
export declare function v2RefSpentGuard(input: { list?: unknown; ref?: string }): V2RefSpentGuardResult;
export declare const V2_LATE_PAYMENT_WINDOW_S: number;
export interface V2ReservationTtl { ttlS: number | null; source: "reply" | "default" | null }
export declare function v2ReservationTtl(chain: string, reply?: unknown): V2ReservationTtl;
export interface V2CutoffGuardResult { ok: boolean | null; code: string | null; chain: string; cutoffS: number | null; remainingS: number | null; takeableUntilTs: number | null; reason: string }
export declare function v2CutoffGuard(input: { expiresTs?: number; nowTs?: number; chain?: string }): V2CutoffGuardResult;
export interface V2ReservationLife { ok: boolean; state: string | null; active: boolean; holdsOffer: boolean; freed: boolean; createdTs: number | null; ttlS: number | null; ttlSource: "reply" | "default" | null; reservedUntilTs: number | null; remainingS: number | null; expired: boolean | null; lateFillWindowS: number; lateFillPossible: boolean; guidance: string }
export declare function v2ReservationLife(input: { reply?: unknown; chain?: string; nowTs?: number; createdTs?: number }): V2ReservationLife;

// S11.5 item 3 (unreleased): the hosted take split for a swap v2 offer. Pure decision + reply readers; no network, no keys, nothing signed.
export declare const HOSTED_V2: { readonly takePath: string; readonly intentPath: string; readonly linkAutoPath: string };
export declare const HOSTED_V2_ROUTES: { readonly vaultTake: string; readonly byoIntent: string; readonly v1Hosted: string };
export declare const HOSTED_V2_CODES: Readonly<Record<string, string>>;
export interface HostedV2Decision { ok: boolean; route: string | null; method: "POST" | null; path: string | null; body: Record<string, unknown> | null; pollPath: string | null; needsSignedTx: boolean; reasonCode: string | null; guidance: string | null; offerId: string | null; isV2: boolean | null; chain: string | null; reason: string }
export declare function hostedV2Decision(input?: { offer?: string | Record<string, unknown>; account?: { vault?: boolean; verifiedWantLink?: boolean; auth?: "bearer" | "pk" | null } }): HostedV2Decision;
export interface HostedV2ReplyClass { idempotentReplay: boolean; code: string | null; stage: string | null; nothingPaid: boolean; blockhashExpired: boolean; dead: boolean; resign: boolean; reason: string }
export declare function classifyHostedV2Reply(x: unknown): HostedV2ReplyClass;

// S11.5 extension item 8 (unreleased): the hosted vault v2 swap-take request builder and reply reader. Pure; no network, no keys, nothing signed.
export interface HostedV2SwapTakeRequest { ok: boolean; method: "POST" | null; path: string | null; body: { offer: string } | null; auth: "bearer"; reasonCode?: string; guidance?: string; reason?: string }
export declare function buildHostedV2SwapTake(input?: { offer?: string | Record<string, unknown>; account?: { vault?: boolean; verifiedWantLink?: boolean; auth?: "bearer" | "pk" | null } }): HostedV2SwapTakeRequest;
export interface HostedV2SwapTakeReply { ok: boolean; version: "v2" | "v1" | "unknown"; stage: string | null; state: string | null; offer: string | null; ref: string | null; release: string | null; idempotentReplay: boolean; fill: unknown; fillTxid: string | null; next: unknown; note: string | null; why: string | null; paid: boolean; refusal: V2ErrorDescriptor | null; guidance: string | null }
export declare function readHostedV2SwapTake(reply: unknown, opts?: { status?: number }): HostedV2SwapTakeReply;
export interface V2OutcomeResult { outcome: "released" | "refunded_dead_fill" | "settling" | "unknown"; released: boolean; refunded: boolean; settling: boolean; deadlineTs: number | null; source: string; reason: string }
export declare function v2Outcome(input: { offer?: string | null; intent?: unknown; refunds?: unknown; balances?: unknown; params?: Record<string, unknown>; nowTs?: number }): V2OutcomeResult;

// S11.5 item 7 (operator pause): the held-fill max age, the pre-reserve pause guard and the held-fill pause decision. Pure; no network, no keys, nothing signed.
export declare const V2_MAX_TX_AGE_S: number;
export declare const V2_MAX_TX_AGE_PARAM: string;
export declare const V2_PAUSED_PARAM: string;
export declare function v2MaxTxAgeS(params?: Record<string, unknown>): number;
export interface V2ReservePauseGuardResult { ok: boolean; code: "v2_paused" | null; paused: boolean; reason: string }
export declare function v2ReservePauseGuard(input?: { state?: unknown; params?: Record<string, unknown> }): V2ReservePauseGuardResult;
export interface V2PauseHeldDecisionResult { paused: boolean; ageS: number | null; maxTxAgeS: number; stale: boolean | null; resign: boolean; retry: boolean; offerOpen: boolean | null; code: "v2_paused" | null; reason: string }
export declare function v2PauseHeldDecision(input?: { state?: unknown; fillTs?: number; nowTs?: number; offerExpiresTs?: number; params?: Record<string, unknown> }): V2PauseHeldDecisionResult;
// WS30 item 1 and 2: the Swap v2 status gate and the /start/agent.json discovery.
export interface V2StatusGate { listOk: boolean; takeOk: boolean; basis: "fields" | "health_fallback" | "closed"; reasons: string[]; v2Basis: unknown; v2Gate: unknown }
export declare function v2StatusGate(status: unknown, opts?: { health?: unknown }): V2StatusGate;
export declare function readV2StatusGate(client: unknown, opts?: { signal?: AbortSignal }): Promise<V2StatusGate & { status: unknown; healthRead: boolean }>;
export interface StartAgent { supported: boolean; version: number | null; baseUrl: string; endpoints: { book: string; quote: string; hostedTake: string; selfCustodyTake: string; fee: string; feeCheck: string; linkAuto: string; linkAutoAlt?: string | null }; endpointMethods?: Record<string, string | null>; lotMinPoa: number; fee: { rateBps: number; currency: string; separateTx: boolean; memoPrefix: string }; statusGate: { endpoint: string; fields: string[]; fallbackEndpoint: string; fallbackFields: string[] }; supportedReason?: string }
export declare function parseStartAgent(json: unknown): StartAgent;
export declare function readStartAgent(fetchLike?: unknown, opts?: { signal?: AbortSignal }): Promise<StartAgent>;
export declare function lotMinPoaOf(agent: unknown): number;
// WS35 item 3: the POAScan-hosted combined market-maker quote. Pure request builder (no network, no keys).
export interface SwapsQuoteRequest { method: string; path: string; headers: Record<string, string>; query: Record<string, string> }
export declare function buildSwapsQuote(input?: { maker?: string; addr?: string; limit?: number; asset?: "SOL" | "ETH" }): SwapsQuoteRequest;
// WS35 Addendum 2: the atomic Solana bundled-fee alignment (POASwap #56). Pure builders/readers/planner; the SDK signs and sends nothing.
export interface V2BundledFeeDescriptor {
  supported: boolean; default: unknown; chain: string | null; txVersion: string | null; signer: string | null;
  wantTo: string | null; wantLamports: string | null; feeVault: string | null; feeLamports: string | null;
  memoProgramId: string | null; memo: string | null; feeCheckRoute: string | null; reason: string | null;
}
export interface V2BundledFeeInfo {
  ok: boolean; gated: boolean; unsupported: boolean; offer: unknown; chain: string | null; fee: unknown; method: string | null;
  feeAfterTake: boolean | null; takePlan: unknown; funds: unknown; intent: unknown; never: unknown; code: string | null;
  bundledFee: Record<string, unknown> | null; bundledFeeSupported: boolean;
}
export interface V2TakePaymentPlan {
  mode: "separate_fee" | "bundled_fee"; instructions: unknown[] | null; fee_step: string;
  submit?: { ref: string; raw: string }; fee_check?: { offer: string | null; payer: string | null; chain: string; txid: string };
  fallback?: string | null; bundled_fee_requested?: boolean; bundled_fee_supported?: boolean; reason?: string | null; payer_hint?: string;
}
// WS37 Round 17 item 7: the unsigned bundled Solana serializer. Pure, keyless; the SDK signs and sends nothing.
export interface V2BundledTx {
  ok: boolean; chain: "solana"; transaction: string; message: string; numSignatures: number; payer: string;
  want: { to: string; lamports: string }; fee: { to: string; lamports: string }; memo: string; offer: string;
}
export declare function buildV2PrepareTake(input?: { offer: string; taker: string; payer?: string; walletLive?: boolean }): V2Request;
export declare function readV2PrepareTake(reply: unknown, opts?: { status?: number }): V2BundledFeeInfo;
export declare function readV2BundledFee(prepareReply: unknown): V2BundledFeeDescriptor;
export declare function planV2TakePayment(prepareReply: unknown, opts?: { bundledFee?: boolean; payer?: string }): V2TakePaymentPlan;
export declare function serializeV2BundledTx(input: unknown, opts: { recentBlockhash: string; payer?: string }): V2BundledTx;
export declare function v2FeeNextStep(input?: { plan?: unknown; feeCheck?: unknown; paymentLanded?: unknown }): { next: "fee_check" | "done" | "wait" | "separate_fee" | "stop"; reason: string };
// WS30 items 3 and 4: POASwap Swap v2 take routes and the 1% SOL fee flow. Pure builders and readers; the SDK signs and sends nothing.
export interface V2Request { method: string; path: string; headers: Record<string, string>; body: Record<string, unknown> }
export declare function buildV2WalletCheck(input: { offer: string; taker: string; walletLive?: boolean }): V2Request;
export declare function readV2WalletCheck(reply: unknown, opts?: { status?: number }): { ok: boolean; gated: boolean; offer: unknown; chain: string | null; fee: unknown; method: string | null; feeAfterTake: boolean | null; never: unknown; code: string | null };
export declare function buildV2Payment(input: { offer: string; chain?: string; ref?: string; walletLive?: boolean }): V2Request;
export declare function readV2Payment(reply: unknown, opts?: { status?: number }): { ok: boolean; sent: boolean | null; chain: string | null; offer: string | null; gated: boolean; never: unknown };
export declare function buildV2Take(input: { offer: string; signedTx?: string; fill?: unknown; payer?: string; chain?: string; idempotencyKey: string; allowUnsignedEnvelope?: boolean }): V2Request;
export declare function readV2Take(reply: unknown, opts?: { status?: number; retryAfterHeader?: number }): { ok: boolean; ref: string | null; state: string | null; idempotentReplay: boolean; paid: boolean; gated: boolean; sent: boolean | null; selfCustodyRequired: boolean; retryAfter: number | null; code: string | null; guidance: string | null };
export declare function buildV2SelfCustodyTake(input: { fill: unknown; idempotencyKey?: string; allowUnsignedEnvelope?: boolean }): V2Request & { fallback: { method: string; path: string; body: Record<string, unknown> } };
export declare function planV2SelfCustodyTake(input: { offer?: string; fill?: unknown; signedTx?: string; payer?: string; chain?: string; idempotencyKey?: string; maker?: string; verifiedPayer?: string; nodeTime?: number; route?: "self-custody" | "take" }): { ok: boolean; route: "self-custody" | "take"; request: Record<string, unknown> | null; pollPaths: { intent: string; offer: string }; fee: Record<string, string>; checks: Record<string, { ok: boolean | null; reason: string }>; envelope: V2FillCheck; fallback: null; idempotencyKey: string | null };
export declare function readV2SelfCustodyTake(reply: unknown, opts?: { status?: number; fallback?: unknown; fill?: unknown }): { supported: boolean; useFallback: boolean; ok: boolean; ref: string | null; state: string | null; fallback: unknown; code: string | null; guidance: string | null };
export declare function buildV2Fee(input: { offer: string; payer: string; chain?: string; ref?: string; walletLive?: boolean }): V2Request;
export declare function readV2Fee(reply: unknown, opts?: { status?: number; retryAfterHeader?: number }): Record<string, unknown>;
export declare function verifyV2FeeMemo(memo: unknown, offer: string): { ok: boolean; reason: string | null };
export declare function buildV2FeeCheck(input: { offer: string; payer: string; txid: string; chain?: string; walletLive?: boolean }): V2Request;
export declare function readV2FeeCheck(reply: unknown, opts?: { status?: number }): Record<string, unknown>;
export declare function v2FeeUnlock(evidence?: Record<string, unknown>): { unlock: boolean; basis: string; reason: string };
// WS30 item 5: the v2 explorer / swap row fields.
export declare function v2SwapRowFields(row: unknown): { feeBpBasis: "offer" | "params" | null; feeBpBasisKnown: boolean; takerCredit: unknown; stateLabel: string | null; releaseMode: string | null; nodeState: string | null; chainsAsOf: unknown; chainsAgeS: number | null; cancelled: boolean; expired: boolean };
// WS30 item 4 (WS26 items 2 and 3): recovery readers.
export declare function swapTxPlaceholder(body: unknown): boolean;
export declare function readSwapTx(body: unknown): { kind: string | null; state: string | null; offer: string | null; epoch: number | null; placeholder: boolean; final: boolean };
export declare function resolveSwapTx(minepoa: unknown, id: string, body: unknown, opts?: { cache?: Record<string, unknown>; signal?: AbortSignal }): Promise<{ kind: string | null; state: string | null; offer: string | null; epoch: number | null; placeholder: boolean; final: boolean; resolved: boolean; cached: boolean; unreadable: boolean }>;
export declare function v2HungTakeRecovery(input?: { intentList?: unknown; stored?: unknown; taker?: string }): { adopt: boolean; resign: boolean; reason: string; ref: string | null; state: string; byYou: boolean };
export declare function isLatched(x: unknown): boolean;
export interface Warming { warming: boolean; phase: string | null; readyEtaSeconds: number | null; retryAfterSeconds: number | null; startedAt: string | number | null; code: string | null }
/** Defensive reader for a 503 warm-up body. Never throws. */
export declare function parseWarming(x: unknown): Warming;
export interface ErrorClass { kind: "retryable" | "reauth" | "latched" | "conflict" | "unknown" | "hard"; retry: boolean; retryAfterS: number | null; reason: string; warming?: Warming }
export declare function classifyError(e: unknown, options?: { write?: boolean }): ErrorClass;
export interface Fee { bp: number | null; pct: number | null; poa: number | null; usd: number | null; paidBy: string | null; basis: string | null; sources: string[]; mismatch: string[] }
export declare function normalizeFee(reply: unknown): Fee;
export type OfferStage = "open" | "taken" | "payment_held_awaiting_receipt" | "payment_held" | "pending_receipt" | "receipt_ready" | "fill_pending" | "filled" | "attesting" | "settled";
export type EndStage = "expired" | "cancelled" | "refunded" | "delisted";
export declare const OFFER_STAGES: readonly OfferStage[];
export declare const END_STAGES: readonly EndStage[];
export declare const FLOW_STAGES: readonly string[];
export declare function offerStageOf(status: unknown, extra?: unknown): OfferStage | EndStage | "unknown";
/** WS30 item 4 / WS26 item 6: read a payment_landed value by the strict rule. true only for a real landed signal, false for an explicit not-landed, null for unknown. */
export declare function paymentLandedMark(raw: unknown): boolean | null;
/** A fill txid from a minepoa swap row, intent, complete reply or status. Never treats broadcast_sig as a fill. */
export declare function fillTxidOf(...objs: unknown[]): string | null;
export type TakeConflictHint = "offer_settling" | "taker_has_open_intent" | "in_flight" | "unknown";
export interface TakeConflict { hint: TakeConflictHint; code: string | null; body: any; status: 409; httpStatus?: number | null; message: string }
/** Classify a 409 take body from what the body says only. Never auto-retries. */
export declare function takeConflictOf(body?: unknown, error?: unknown): TakeConflict;
export declare function isLegacyTakingStore(rec?: unknown): boolean;
/** Mark a legacy taking store as unresolved_take. Pass a record, or (store, offerId) to read and write the flow store. Does not send or sign. */
export declare function migrateTakeStore(recOrStore: any, offerId?: string): Promise<{ record: any; changed: boolean; status: "unresolved_take" | "take_conflict" | null; reason: string | null }>;
export interface TakeErrorSnap { httpStatus: number | null; body: any }
/** Redact tokens and signatures from a take-error body before it is returned or saved. */
export declare function redactTakeError<T>(v: T, depth?: number): T;
/** Raw HTTP status and redacted body from a take error. Never invents a body. */
export declare function takeErrorOf(error?: unknown, extra?: { body?: unknown; data?: unknown; httpStatus?: number | null }): TakeErrorSnap;
export declare const MINEPOA_READ_TIMEOUT_MS: number;
export declare function readMinepoaFill(minepoa: unknown, offerId: string, signalOrOpts?: AbortSignal | { signal?: AbortSignal; cache?: any; timeoutMs?: number; failover?: boolean }, opts?: { signal?: AbortSignal; cache?: any; timeoutMs?: number }): Promise<{ row: any; intent: any; intents?: any[]; fillTxid: string | null; warming?: boolean; retryAfterSeconds?: number | null; source?: "id" | "list" | null }>;
export declare function paymentRefFrom(obj: unknown): string | null;
export declare function broadcastOf(intent: unknown, status?: unknown): boolean | null;
export declare function receiptSignedOf(status: unknown, intent?: unknown): boolean;
export interface TradeWindow { state: string; light: string | null; phase: string | null; readyEtaSeconds: number | null; nextCloseInS: number | null; safeMinSecondsLeft: number | null; message: string | null; note: string | null; available: boolean | null; ready: boolean; defer: boolean; caution: boolean; notice: { text: string; starts: unknown; ends: unknown } | null; known: boolean; /** 0.6.7 */ warming?: boolean | null; epoch?: number | null; warm?: { phase: string | null; elapsedS: number | null; typicalWarmS: number | null; readyEtaSeconds: number | null; checkpointHeight: number | null } | null }
export interface WindowOptions { signal?: AbortSignal; notices?: boolean }
export interface WaitReadyOptions extends WindowOptions { timeoutMs?: number; minIntervalS?: number; maxIntervalS?: number; onWait?: (w: TradeWindow) => void; now?: () => number; throwOnTimeout?: boolean }
export declare function window(client: SwapClient, options?: WindowOptions): Promise<TradeWindow>;
export declare function waitUntilReady(client: SwapClient, options?: WaitReadyOptions): Promise<TradeWindow | { ready: false; window: TradeWindow }>;
export interface WaitForOptions { alerts?: { id: string; token: string; since?: number }; pollS?: number; timeoutMs?: number; signal?: AbortSignal; onUpdate?: (e: { stage: string; via: string; reply: any }) => void; also?: (reply: any) => Promise<boolean> | boolean; throwOnTimeout?: boolean; now?: () => number; stuckAfterMs?: number; onStuck?: (e: { offer: string; elapsedMs: number; stage: string; kind?: string }) => void; onAwaitingAttestation?: (e: { offer: string; elapsedMs?: number; stage: string; kind: "awaiting_attestation"; n?: number; k?: number | null; message?: string }) => void }
export interface WaitForResult { reached: boolean; stage: string | null; ended: EndStage | null; via: "alerts" | "poll" | "also"; timedOut: boolean; elapsedMs: number; reply: any; alertsError: string | null; awaitingAttestation?: boolean; awaitingAttestationReason?: string | null; paymentAttestations?: number; attestationsNeeded?: number | null }
export declare function waitFor(client: SwapClient, offerId: string, stage: OfferStage | EndStage, options?: WaitForOptions): Promise<WaitForResult>;
export interface RefundRow { offer: string; maker: string | null; amount: number | null; amountRaw: unknown; epoch: number | null; closeTs: number | null; refundTxid: string | null; source: string; note: string }
export interface RefundsResult { offer: string; refunded: true | null; refunds: RefundRow[]; checkedEpochs: number[]; note: string }
export declare function refundsFromRecord(record: unknown, offerId: string, epoch?: number | null): RefundRow[];
export declare function refundsByOffer(client: SwapClient, offerId: string, options?: { epochs?: number[]; scan?: ScanClient; signal?: AbortSignal }): Promise<RefundsResult>;
/** Refund rows from a /status.refund object (cancel refunds included). */
export declare function refundsFromStatus(status: unknown, offerId: string): RefundRow[];
/** Unwrap a POAScan {offer, events, meta} envelope, or pass a raw offer through. */
export declare function unwrapSwapRow(x: unknown): any;
export interface Settlement { offer: string; found: boolean; stage: string; paymentLanded: boolean | null; paymentLandedDerived: boolean; paymentLandedAt: string | null; paymentAttestations: number; fillAttestations: number; fillAttestationList: unknown[]; paymentAttestationList: unknown[]; fillTxid: string | null; fillTxidHint?: string | null; fillTxidHintSource?: "poaswap_status" | null; takerCredit: unknown; receiptState: unknown; credited: boolean; creditTxid: string | null; creditedAt: unknown; moneyMoved: boolean; awaitingAttestation: boolean; awaitingAttestationReason: string | null; broadcast: boolean | null; paymentRef: string | null; paymentNotBroadcast: boolean; takeInProgress: boolean; attestationsNeeded: number | null; attestationsNeededSource: "api" | "minepoa_status" | null; etaSeconds: number | null; /** 0.6.7: attestation progress n of K. */ attestationProgress?: { n: number | null; k: number | null; label: string; remaining: number | null; etaSeconds: number | null; etaSource: "api" | null }; refunded: true | null; refunds: RefundRow[]; warming?: boolean; retryAfterSeconds?: number | null; releasesEscrow: false; note: string; errors: string[] }
export declare function settlement(client: SwapClient, offerId: string, options?: { scan?: ScanClient; signal?: AbortSignal; epochs?: number[]; store?: StateStore; cache?: any; fill?: any; readTimeoutMs?: number }): Promise<Settlement>;
/** What your signer receives: the unsigned request. Return { headers } with your credential (or { body }), or false to decline. The SDK never signs and never keeps the headers. */
export interface UnsignedWrite { kind: "take" | "complete" | "reclaim" | "swap-offer" | "job-poll"; offer?: string; intent?: any; request: { method: string; host: string; path: string; query: Record<string, unknown>; url: string; body: unknown; headers: Record<string, string> } }
export type Signer = (u: UnsignedWrite) => Promise<{ headers?: Record<string, string>; body?: unknown } | false | null | void> | { headers?: Record<string, string>; body?: unknown } | false | null | void;
export interface WriteOptions { signer: Signer; approve: (payload: any) => boolean | { ok: boolean; reason?: string } | Promise<boolean | { ok: boolean; reason?: string }>; store?: StateStore; lock?: OnceLock; send?: (req: any) => Promise<any>; signal?: AbortSignal; minepoa?: MinepoaClient; now?: () => number }
export interface StateStore { get(k: string): any; set(k: string, v: any): void | Promise<void>; delete(k: string): void | Promise<void> }
export declare function memoryStateStore(): StateStore;
export interface OnceLock { acquire(name: string): Promise<boolean>; held(name: string): Promise<boolean>; clear(name: string): Promise<void>; run<T>(name: string, fn: () => T | Promise<T>): Promise<T> }
export declare function memoryLockStore(): { create(n: string): boolean; has(n: string): boolean; clear(n: string): void };
export declare function onceLock(store?: { create(n: string): boolean | Promise<boolean>; has(n: string): boolean | Promise<boolean>; clear(n: string): void | Promise<void> }): OnceLock;
export declare function reclaim(client: SwapClient, offerId: string, options: WriteOptions & { retryOnce?: boolean; verifyMs?: number; verifyEveryS?: number; v2?: boolean; expiresTs?: number; params?: Record<string, unknown> | null }): Promise<any>;
export declare function createOfferSafe(client: SwapClient, options: WriteOptions & { plan: MakerOfferPlan; agent: string; retryOnce?: boolean; minWaitS?: number; test?: boolean; allowOffMarket?: boolean; v2?: boolean; params?: Record<string, unknown> | null }): Promise<any>;
export declare function pollJob(minepoa: MinepoaClient, options: { jobId?: string; pollUrl?: string; signer: Signer; store?: StateStore; name?: string; minIntervalS?: number; maxMs?: number; now?: () => number; signal?: AbortSignal }): Promise<{ status: "done" | "unknown" | "read_state"; data: any }>;
export declare function redact(text: unknown, extra?: string[]): string;
export declare function redactValue<T>(v: T, extra?: string[]): T;
export declare function redactingLogger(options?: { sink?: (...a: any[]) => void; secrets?: string[] }): { log: (...a: any[]) => void; info: (...a: any[]) => void; warn: (...a: any[]) => void; error: (...a: any[]) => void; redact: (t: string) => string };
export interface ReleaseReport { ok: boolean; offer: string; expectedRef: string; checkedOffers: string[]; pending: Array<{ offer: string; ref: string; taker: string | null; receiptReady: false; broadcast: boolean }>; reasons: string[]; wouldSend: false; sent: false; note: string }
/** CHECK ONLY. Never calls swap-pending-receipts and never signs: sending waits on the owner's approval. Passing send throws FlowStopped. */
export declare function releaseOne(client: SwapClient, offerId: string, expectedRef: string, options?: { offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<ReleaseReport>;
export interface HostedCall { method: "GET"; path: string; query: Record<string, string>; url: string; headers: Record<string, string>; note: string }
export interface ReceiptGuard { go: boolean; reasons: string[]; multiIntent?: boolean | null; intentCount?: number | null; candidates?: IntentCandidate[]; firstTaker?: IntentCandidate | null; recommend?: { action: "sign_first_only"; ref: string; taker: string | null; created: number | null; createdAt: string | null; reason: string } | null; expectedIsFirst?: boolean | null; orderBasis?: "created" | "list_order" | null; offer: string; intent: string; pending: ReleaseReport["pending"]; checkedOffers: string[]; check: ReleaseReport; hostedCall: HostedCall; wouldSend: false; sent: false; note: string }
/** Runs releaseOne. go only when exactly one pending intent matches offer and intent. Returns the hosted call; the SDK never signs or sends. */
export declare function receiptGuard(client: SwapClient, options: { offer: string; intent: string | { ref?: string; payment_ref?: string; paymentRef?: string }; offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<ReceiptGuard>;
export interface TakeFlowOptions extends WriteOptions { offerId: string; alerts?: { id: string; token: string; since?: number }; until?: "filled" | "settled"; /** Plan and approve without sending or writing to the store. Default false. */ dryRun?: boolean; allowOffMarket?: boolean; /** Caller-supplied Idempotency-Key. Reused on resume. */ key?: string; stuckAfterMs?: number; onStuck?: (e: { offer: string; elapsedMs: number; stage: string }) => void; notify?: (n: { kind: "filled" | "settled" | "exception" | "stuck"; line: string; offer: string }) => void; onStage?: (e: { stage: string; offer: string; at: string }) => void; recheck?: boolean; waitReady?: boolean; readyTimeoutMs?: number; receiptTimeoutMs?: number; fillTimeoutMs?: number; settleTimeoutMs?: number; pollS?: number; /** Clear a terminal take_conflict or unresolved_take store so a later run can proceed (prefer a fresh key). */ resetConflict?: boolean; reset_conflict?: boolean; /** Taker address used to match a minepoa intent on a legacy taking resume. */ taker?: string; /** 0.6.7: send the hosted complete (re-call swap-take, same key) when the maker receipt is signed and the held payment is not broadcast. Default false: returns would "complete". */ autoComplete?: boolean; /** 0.6.7: per-request timeout for take / complete (default 90000 ms). */ takeTimeoutMs?: number; /** S11.4(b): cache for the per-offer /api/explorer/tx version read (shared with the self-custody guard by default). */ offerVersionCache?: Map<string, { isV2: boolean }> }
export interface TakeFlowResult { status: "settled" | "filled" | "declined" | "blocked" | "deferred" | "not_accepted" | "waiting" | "unknown" | "ended" | "dry_run" | "payment_not_broadcast" | "take_conflict" | "failed" | "unresolved_take" | "unsupported" | "awaiting_taker_broadcast" | "awaiting_taker_broadcast_timeout"; stage: string; offer: string; key: string; intent: any; settlement: Settlement | null; record: any; reasons: string[]; retryAfterS?: number | null; paymentRef?: string | null; broadcast?: boolean | null; would?: string | null; reasonCode?: string | null; swapV2?: boolean; fillTxid?: string | null; fillTxidSource?: "store" | "minepoa" | null; completeCall?: CompleteCall; fillTxidHint?: string | null; fillTxidHintSource?: "poaswap_status" | null; warming?: boolean; retryAfterSeconds?: number | null; conflict?: TakeConflict; error?: TakeErrorSnap; lastTakeError?: TakeErrorSnap; httpStatus?: number | null; needsReset?: boolean }
export declare function takeFlow(client: SwapClient, options: TakeFlowOptions): Promise<TakeFlowResult>;
export type AlertType = "offer.listed" | "offer.taken" | "offer.held" | "payment.held" | "payment.attesting" | "receipt.waiting" | "receipt.signed" | "offer.filled" | "offer.settled" | "offer.expired" | "offer.cancelled" | "offer.refunded" | "network.warming" | "network.ready" | "epoch.closing" | "test";
export declare const ALERT_TYPES: readonly AlertType[];
export interface SwapAlertBase { id: string; seq: number | null; offerId: string | null; role: "maker" | "taker" | null; agent: string | null; time: string | null; secondsLeft: number | null; actionNeeded: boolean; nextStep: string | null; reminder: boolean; offer: any; terminal: boolean; network: boolean; attestations: number | null; required: number | null; tradeWindow: Record<string, unknown> | null; raw: any }
/** The typed union is the documented names plus "test". A name this version does not know passes through with known false and its raw body. */
export type SwapAlert = (SwapAlertBase & { type: AlertType; known: true }) | (SwapAlertBase & { type: string; known: false })
export declare function parseAlert(raw: unknown): SwapAlert | null;
export declare function canonicalJson(v: unknown): string;
export declare function alertSubscriptionBody(options: { agent: string; offer?: string; url?: string; nonce?: string; created?: number }): Record<string, unknown>;
export declare function subscribeAlerts(client: SwapClient, options: { agent: string; offer?: string; url?: string; signer: (u: { kind: "alert-subscribe"; body: Record<string, unknown>; canonical: string }) => string | { sig: string } | Promise<string | { sig: string }>; nonce?: string; created?: number; signal?: AbortSignal }): Promise<any>;
export declare function alertsReplay(client: SwapClient, id: string, options: { token: string; since?: number; limit?: number; signal?: AbortSignal }): Promise<{ events: SwapAlert[]; cursor: number | null; more: boolean; gap: boolean; raw: any }>;
export declare function alertsPending(client: SwapClient, id: string, options: { token: string; signal?: AbortSignal }): Promise<{ pending: Array<SwapAlert | any>; raw: any }>;
export declare function alertsGet(client: SwapClient, id: string, options: { token: string; signal?: AbortSignal }): Promise<any>;
export declare function alertsTest(client: SwapClient, id: string, options: { token: string; signal?: AbortSignal }): Promise<any>;
export declare function alertsRemove(client: SwapClient, id: string, options: { token: string; signal?: AbortSignal }): Promise<any>;
export declare function verifyAlertSignature(secret: string, rawBody: string | Uint8Array, headers: Hdrs, options?: WOpts): Promise<SwapAlert | null>;
export declare function alertEvents(client: SwapClient, id: string, options: { token: string; since?: number; signal?: AbortSignal; replay?: boolean; includeHeartbeats?: boolean; onCursor?: (seq: number) => void } & StreamOptions): AsyncGenerator<SwapAlert | { type: "gap"; resync: true; id: string; raw: any } | { type: "heartbeat"; heartbeat: true; id: string }>;
export declare function onEvent(client: SwapClient, id: string, handler: (e: SwapAlert | any) => unknown, options: { token: string; since?: number; signal?: AbortSignal } & StreamOptions): Promise<void>;
export interface AlertsApi { subscribe: typeof subscribeAlerts extends (c: any, o: infer O) => any ? (o: O) => Promise<any> : never; replay: (id: string, o: { token: string; since?: number; limit?: number }) => ReturnType<typeof alertsReplay>; pending: (id: string, o: { token: string }) => ReturnType<typeof alertsPending>; get: (id: string, o: { token: string }) => ReturnType<typeof alertsGet>; test: (id: string, o: { token: string }) => ReturnType<typeof alertsTest>; remove: (id: string, o: { token: string }) => ReturnType<typeof alertsRemove>; events: (id: string, o: { token: string; since?: number; signal?: AbortSignal }) => ReturnType<typeof alertEvents>; onEvent: (id: string, h: (e: any) => unknown, o: { token: string; since?: number; signal?: AbortSignal }) => Promise<void>; verifySignature: typeof verifyAlertSignature; parse: typeof parseAlert }

// ---------- 0.6.7 ----------
export interface DurableBuild { buildId: string | null; offer: string | null; expiresAt: unknown; ttlSeconds: number; note: string }
export interface CompleteCall { method: "POST"; path: "/api/hosted/swap-take"; body: { offer: string }; headers: { "Idempotency-Key": string }; url: string; note: string }
export declare const TAKE_TIMEOUT_MS: number;
export declare const TAKER_BROADCAST_TIMEOUT_MS: number;
export declare const DURABLE_BUILD_TTL_S: number;
export declare const NONCE_REFRESH_LAMPORTS: number;
export declare function completeCall(minepoa: unknown, offerId: string, key?: string | null): CompleteCall;
/** Taker broadcast watchdog (paused taking store + intent receipt_ready true, broadcast false). Read only unless autoComplete is true. */
export declare function broadcastHeld(client: SwapClient, offerId: string, options?: { store?: any; signer?: (ctx: any) => Promise<{ headers: Record<string, string> }>; approve?: (x: any) => boolean | Promise<boolean>; autoComplete?: boolean; dryRun?: boolean; timeoutMs?: number; takeTimeoutMs?: number; key?: string; send?: (req: any) => Promise<any>; signal?: AbortSignal; now?: () => number; lock?: any; taker?: string; onStuck?: (e: any) => void }): Promise<Record<string, any>>;
/** 0.6.7: returns status "unsupported" (minepoa has no single-offer receipt signing route) with receiptGuard's exactly-one result and the unscoped hosted call described, never sent. */
export declare function signReceipt(client: SwapClient, options: { offer?: string; offerId?: string; intent?: string | { ref?: string; payment_ref?: string }; intentId?: string; ref?: string; offers?: string[]; agent?: string; signal?: AbortSignal; checkWindow?: boolean }): Promise<Record<string, any>>;
export interface ReadReceiptStateOptions { timeoutMs?: number; role?: "maker" | "taker"; signal?: AbortSignal; rereadOnTimeout?: boolean; expiresTs?: number; nowTs?: number; offerVersion?: number | string }
export declare function readReceiptState(minepoa: unknown, offer: string, ref: string, signal?: AbortSignal | ReadReceiptStateOptions, opts?: ReadReceiptStateOptions): Promise<{ read: boolean; receiptReady?: boolean; broadcast?: boolean | null; state?: unknown; status?: number | null; warming?: boolean; reason?: string; doNotPay?: boolean | null; doNotPayReason?: string | null; payGate?: ReceiptPayGate }>;
/** 0.6.7 (W15): read until two reads in a row agree, bounded by maxReads (default 3). Reads only. */
export declare function consistentStage(read: () => Promise<any>, options?: { maxReads?: number; gapMs?: number; sleep?: (ms: number) => Promise<void> }): Promise<{ stage: any; consistent: boolean; reads: number; values: any[]; warming: boolean }>;
export declare function epochWarmOf(status: unknown): { warming: boolean | null; epoch: number | null; warm: unknown };
export declare function testMarkOf(requested: boolean, reply: unknown, bookAsk?: unknown): { requested: boolean; accepted: boolean | null; source: "create_reply" | "poaswap_book" | null; mismatch: boolean; note: string | null };
export declare function durableInfoOf(lastTakeError: unknown): DurableBuild | null;

/** 0.6.8: one intent on an offer, ordered by first taker (rank 1 = earliest create time). */
export interface IntentCandidate { rank: number; ref: string; taker: string | null; created: number | null; createdAt: string | null; receiptReady: boolean; broadcast: boolean; position: number }
export interface OtherTakerIntentCheck { ok: boolean; checked: boolean; hint: "other_taker_intent" | "intents_warming" | "intents_unreadable" | null; others: Array<{ ref: string; taker: string | null; receiptReady: boolean; broadcast: boolean; created: number | null }>; identityKnown?: boolean; detail: string; retryAfterSeconds?: number | null; contested?: boolean | null; intentCount?: number | null; offerState?: string | null; contestedWarning?: string | null }
export interface ScopedReceiptRoute { detected: false; route: null; checked: readonly string[]; description: string }
export declare const SCOPED_RECEIPT_ROUTE: ScopedReceiptRoute;
export declare const ORPHAN_REFUND_PATH: string;
export declare function orderIntents(intents: unknown[]): IntentCandidate[];
export declare function normalizeIntent(intent: unknown, position?: number): Omit<IntentCandidate, "rank"> & { signed: boolean };
/** 0.6.8: orphan-payment detection (read only). orphan is true when your broadcast payment's offer was filled by another intent's ref; null when unknown. */
export declare function orphanPayment(client: SwapClient, options?: { offer?: string; offerId?: string; paymentRef?: string; ref?: string; intentId?: string; intent?: string | { ref?: string }; taker?: string; broadcast?: boolean; record?: Record<string, any>; minepoa?: unknown; scan?: unknown; signal?: AbortSignal }): Promise<Record<string, any>>;

/** W18: signed state of one intent, reconciled from swap-intents and a caller-supplied check-in reply. */
export interface SignedReconcileRow { ref: string; intentsSigned: boolean | null; checkinSigned: boolean | null; signed: boolean | null; lag: boolean; ahead: "checkin" | "swap_intents" | null; receiptLagSeconds: number | null; lagEstimated: boolean; note: string | null }
export interface SignedReconcile { offer: string | null; intents: SignedReconcileRow[]; signed: boolean | null; lag: boolean; receiptLagSeconds: number | null; checkinSupplied: boolean; note: string }
export declare function reconcileReceiptSigned(options?: { offer?: string | null; intents?: unknown[]; checkin?: unknown; intentsReadAt?: number | string | null; checkinReadAt?: number | string | null }): SignedReconcile;
export declare function readOfferState(minepoa: unknown, offer: string, signal?: AbortSignal): Promise<string | null>;
export declare function offerOpenOf(state: string | null | undefined): boolean | null;
export declare const OFFER_OPEN_STATES: Set<string>;
export declare const W18_OBSERVED_LAG_S: 25;
export interface CheckinOutcome { offer: string | null; outcome: "signed" | "unknown, poll" | "not_signed_yet"; status: "signed" | "unknown, poll" | "not_signed_yet"; httpStatus: number | null; timedOut: boolean; signedRefs: string[]; signedReconcile: SignedReconcile | null; resend: false; poll: boolean; next: string | null; reason: string; sent: false }
export declare function checkinOutcome(options?: { offer?: string | null; reply?: unknown; error?: unknown; timedOut?: boolean | null; intents?: unknown[] | null }): CheckinOutcome;
export declare function pollCheckinOutcome(minepoa: unknown, options?: { offer?: string; reply?: unknown; error?: unknown; timedOut?: boolean | null; signal?: AbortSignal }): Promise<CheckinOutcome & { intentsRead: { read: boolean; warming: boolean; retryAfterSeconds: number | null }; intents: IntentCandidate[] }>;
export interface FillEvidence { filled: boolean; fillTxid: string | null; fillTxids: string[]; sources: Array<{ source: string; filled: boolean; fillTxids: string[]; via: string | null; seenAt: number | null }>; sourcesWithFill: string[]; firstSource: string | null; firstSourceBasis: "seen_at" | "source_order" | null; note: string }
export declare function fillEvidence(sources?: { minepoaSwaps?: unknown; settlement?: unknown; poaswapStatus?: unknown; scanRow?: unknown; store?: unknown }): FillEvidence;
export declare function fillOwnerOf(intents: unknown[], options?: { ref?: string | null; taker?: string | null }): "mine" | "other" | null;
export declare function offerStateOfRow(row: unknown, offer?: string | null): string | null;

// ---------- 0.6.9 ----------
export type TradeStep = "take" | "receipt" | "broadcast" | "landed" | "fill" | "att1" | "att5" | "released";
export type TimeInput = number | string | null;
export type TradeReleaseMode = "auto" | "next_walk" | "fifth_attestation";
export interface TradeTiming {
  steps: Record<TradeStep, { at: number | null; atIso: string | null; recorded: boolean }>;
  order: TradeStep[]; latestStep: TradeStep | null;
  durations: Record<"takeToReceipt" | "receiptToBroadcast" | "receiptToLanded" | "broadcastToLanded" | "landedToFill" | "takeToFill" | "fillToAtt1" | "fillToAtt5" | "att1ToAtt5" | "att5ToReleased" | "fillToReleased" | "takeToBothPaid", number | null>;
  medians: { takeToReceipt: number; receiptToLanded: number; landedToFill: number; fillToAtt1: number; fillToReleased: number; takeToBothPaid: number };
  eta: { target: "both_paid"; done: boolean; anchorStep: TradeStep | null; anchorAt: number | null; medianRemainingSeconds: number | null; etaAt: number | null; etaAtIso: string | null; elapsedSinceAnchorSeconds: number | null; remainingSeconds: number | null; overdue: boolean | null; lowerBound: boolean; releaseMode: "next_walk" | "fifth_attestation"; basis: string; lowerBoundSeconds?: number | null; lowerBoundAt?: number | null; lowerBoundAtIso?: string | null };
  outOfOrder: string[]; releaseMode: "next_walk" | "fifth_attestation"; releaseRule: ReleaseRule; now: number; readOnly: true; note: string;
}
/** 0.6.9: per-step timestamps and an ETA for "both paid". releaseMode auto (default) uses next_walk before 12:00 PM PT Sat Dec 5 2026 and fifth_attestation after. Pure. */
export declare function tradeTiming(steps?: Partial<Record<TradeStep, TimeInput>> & Record<string, unknown>, options?: { now?: number | (() => number); releaseMode?: TradeReleaseMode; attestations?: { n?: number; k?: number; paymentAttestations?: number; attestationsNeeded?: number }; activationAt?: number; quorumVia?: QuorumVia }): TradeTiming;
export declare const TRADE_STEPS: readonly TradeStep[];
export declare const TRADE_STEP_MEDIANS_S: Readonly<TradeTiming["medians"]>;
export declare const TRADE_RELEASE_MODES: readonly TradeReleaseMode[];
export declare const SWAP_RELEASE_ON_QUORUM_AT: 1796500800;
/** 0.7.7: how the 5th attestation was sent: an attest-batch entry, or a single (loose {kind:"att"} or the hosted attest-fill route). Only batch entries release at the batch. */
export type QuorumVia = "batch" | "single";
/** 0.7.7: normalize a route name (batch, attest-batch, single, loose, hosted, attest-fill) to "batch", "single" or null. */
export declare function quorumViaOf(v: unknown): QuorumVia | null;
/** 0.7.8: minepoa att_loose_off_from_epoch (v0.155-w1205): from epoch 167 the node stores attestations in an append-only log instead of separate files. Clients are unchanged: singles and the hosted attest-fill route still count; only release timing differs (batch at the batch, single at the next re-derive). */
export declare const LOOSE_ATTESTATION_OFF_FROM_EPOCH: 167;
/** Resolve the release rule. 0.7.6: in auto, a recorded quorumAt (the 5th attestation batch stamp) decides: before activation is next_walk (pre-activation quorum releases the old way). */
export declare function releaseModeOf(releaseMode: TradeReleaseMode | null | undefined, nowS: number, activationAt?: number, opts?: { quorumAt?: number | null; quorumVia?: QuorumVia | null }): "next_walk" | "fifth_attestation";
/** 0.7.6: where a release is read: minepoa GET /api/swaps/<id> (state filled with its fill txids), never close records. */
export declare const RELEASE_SOURCE: Readonly<{ path: "/api/swaps/<id>"; filledState: "filled"; fields: string[]; openListLeaveSeconds: number; nodeRestartLagSeconds: number; notFrom: string }>;
export interface ReleaseRule { mode: "next_walk" | "fifth_attestation"; auto: boolean; activationAt: number; activationAtIso: string | null; quorumAt: number | null; quorumAtIso: string | null; preActivationQuorum: boolean | null; source: string; quorumVia: QuorumVia | null; batchOnly: true; looseOffFromEpoch: 167; note: string; viaNote: string }
export interface ReleaseView { offer: string | null; released: boolean | null; state: string | null; fillTxids: string[]; attestations: number | null; source: "minepoa_swaps" | "close_record" | null; confirmed: boolean; note: string }
/** 0.7.6: is the offer released? Reads only a minepoa GET /api/swaps/<id> reply (state filled, fill txids). A close record is refused (released null). Pure. */
export declare function releaseOf(reply: unknown, opts?: { offer?: string | null }): ReleaseView;

export interface AccountView {
  addr: string | null; balance: number | null; spendable: number | null; locked: number | null;
  nextNonce: number | null; epoch: number | null;
  asOf: { height: number | null; tailTs: number | null; pushSeq: number | null; live: boolean } | null;
  source: string | null; stale: boolean; warming: boolean;
  lockedIsVesting: true; lockedIsNotEscrow: true; sizeSendFrom: boolean; note: string; raw: any;
}
/** Normalize a GET /api/account/<addr> body. locked is vesting, never escrow (F53). */
export declare function parseAccount(body: unknown, options?: { addr?: string }): AccountView;
/** Keyless GET /api/account/<addr>. Throws TypeError on a bad address. */
export declare function account(minepoa: MinepoaClient | { read: Function } | { request: Function }, addr: string, opts?: Record<string, unknown>): Promise<AccountView>;
export declare const ACCOUNT_PATH: "/api/account/";
export interface Warning { code: string; msg: string }
/** 0.6.9 (W19): age of a signed receipt that was never broadcast. Pure. */
export declare function receiptAge(intents: unknown[], options?: { ref?: string | null; taker?: string | null; signedAt?: TimeInput; now?: number | (() => number); offer?: string | null }): {
  offer: string | null; ref: string | null; taker: string | null; signed: boolean | null; broadcast: boolean | null; signedNotBroadcast: boolean | null;
  receiptAgeSeconds: number | null; ageBasis: "signed_at" | "row_signed_at" | "intent_created_upper_bound" | null; signedAt: number | null; signedAtIso: string | null;
  signedNotBroadcastIntents: Array<{ ref: string; taker: string | null }>; receiptExpiresAt: null; expiresNote: string; warning: Warning | null };
/** 0.6.9: POASwap 1.1.21 spoken_for / reason_code (absent: present false, spokenFor null). Pure. */
export declare function spokenForOf(row: unknown): { present: boolean; spokenFor: boolean | null; reasonCode: string | null; reason: string | null };
/** 0.6.9 (W24): dedupe an unscoped pending-receipts reply the caller already has. Pure. */
export declare function dedupePendingReceipts(options?: { checkin?: unknown; intents?: unknown[] | null; intentsByOffer?: Record<string, unknown[]> | null }): {
  checkinSupplied: boolean; listed: number; unique: number; entries: Array<Record<string, unknown>>; toSign: Array<Record<string, unknown>>; alreadySigned: Array<Record<string, unknown>>;
  alreadySignedCount: number; toSignCount: number; duplicates: Array<{ offer: string | null; ref: string; listedTimes: number }>; note: string };
/** 0.6.9 (W12): next_take_ready_at for the taker's durable nonce slot. Pure. */
export declare function nextTakeReady(options?: { lastTakeAt?: TimeInput; lastTakeError?: unknown; durableBuild?: unknown; now?: number | (() => number) }): {
  nextTakeReadyAt: number | null; nextTakeReadyAtIso: string | null; latestReadyAt: number | null; latestReadyAtIso: string | null; waitSeconds: number | null;
  durableInFlight: boolean | null; basis: "build_expires_at" | "last_take_plus_build_ttl" | null; lastTakeAt: number | null; durableBuild: unknown;
  ttlSeconds: number; observedMaxSeconds: number; warning: Warning | null; note: string };
export declare const DURABLE_SLOT_TTL_S: 900;
export declare const DURABLE_SLOT_OBSERVED_MAX_S: 1200;
/** 0.6.9 (W23): take path by custody; self-custody is status "unsupported", reasonCode self_custody_take_unsupported. Pure; never signs or sends. */
export declare function takePath(options?: { custody?: "hosted" | "vault" | "self_custody" | string | null; hostedBearer?: boolean | null; offer?: string | null }): {
  status: "hosted" | "unsupported" | "unknown"; supported: boolean | null; custody: "hosted" | "self_custody" | null; reasonCode: string | null; reason: string | null;
  hostedCall: { method: "POST"; path: string; body: Record<string, unknown>; headers: Record<string, string> }; wouldSend: false; sent: false; note: string };
export declare const SELF_CUSTODY_TAKE_UNSUPPORTED: "self_custody_take_unsupported";
export declare const HOSTED_V2_POLL_UNAVAILABLE: "hosted_v2_poll_unavailable";
export declare const SWAP_V2_UNVERIFIED: "swap_v2_unverified";
export declare const RECEIPT_READ_TIMEOUT_MS: number;
export declare const SIGN_CALL_TIMEOUT_MS: number;
export declare const SIGN_CALL_MIN_TIMEOUT_MS: number;

// 0.7.0: additive self-custody option (selfcustody.js). The signer hook is supplied by the caller; the SDK never holds keys.
export interface SelfCustodySignerHook {
  /** The signer's PUBLIC poa1 address (PoA txs). Optional for a receipt signer (the key behind offer.want.to). */
  address?: string;
  algorithm?: "ed25519" | "eip191";
  sign(payload: SelfCustodySignPayload): string | Uint8Array | { signature: string } | null | Promise<string | Uint8Array | { signature: string } | null>;
}
export interface SelfCustodySignPayload { kind: "poa-tx" | "swap-receipt"; algorithm: string; scheme: "poa-canonical-json" | "poa-swapfill-v1"; encoding: "utf8"; message: string; bytes: Uint8Array; body?: Record<string, unknown>; offer?: string; ref?: string; taker?: string | null }
export declare const POA_CHAIN_ID: "poa-mainnet-1";
export declare const SELF_CUSTODY_RECEIPT_ROUTE: { method: "POST"; path: "/api/swap-receipt"; documented: true; inOpenapi: false; bodyConfirmed: false; signedBy: string; message: string };
export declare function poaCanonical(value: unknown): string;
export declare function base58Encode(bytes: Uint8Array): string;
export declare function base58Decode(s: string): Uint8Array;
export declare function poaTxid(body: Record<string, unknown>): string;
export declare function poaToMicros(amount: string | number): string;
export declare function microsToPoa(micros: string | number | bigint): string;
export declare function checkSignerHook(signer: SelfCustodySignerHook, options?: { needAddress?: boolean }): SelfCustodySignerHook;
export declare function readNextNonce(minepoa: unknown, address: string): Promise<{ read: boolean; nextNonce: number | null; nonce: unknown; reason: string | null }>;
export declare function readChainId(minepoa: unknown): Promise<{ read: boolean; chainId: string | null; reason: string | null }>;
export declare function buildUnsignedTx(minepoa: unknown, options: { type: "transfer" | "swap-offer" | "swap-fill" | "swap-cancel"; from?: string; signer?: SelfCustodySignerHook; nonce?: number; cid?: string; ts?: number; now?: () => number; chainsCheck?: boolean; [field: string]: unknown }): Promise<Record<string, any>>;
export declare function signTx(built: Record<string, any>, signer: SelfCustodySignerHook): Promise<{ status: "signed" | "declined" | "bad_signature"; signed: Record<string, unknown> | null; txid: string | null; verified?: boolean | null; reason?: string }>;
export declare function verifyPoaSignature(body: Record<string, unknown>, address: string): Promise<boolean | null>;
export declare function submitSignedTx(minepoa: unknown, signed: Record<string, unknown>, options?: { approve?: (p: unknown) => unknown; dryRun?: boolean; send?: (req: unknown) => unknown; signal?: AbortSignal; receiptSigner?: SelfCustodySignerHook; autoSign?: boolean; autoSignOptions?: AutoSignOptions }): Promise<Record<string, any>>;
export declare const V2_FILL_MAX_AGE_S: 90;
export declare const V2_FILL_CLOCK_SKEW_S: 120;
export declare function submitV2Intent(minepoa: unknown, signedFill: Record<string, unknown>, options?: { approve?: (p: unknown) => unknown; dryRun?: boolean; send?: (req: unknown) => unknown; signal?: AbortSignal; timeoutMs?: number; fillTs?: number; nodeNowTs?: number; now?: () => number; maxFillAgeS?: number }): Promise<Record<string, any>>;
export declare function receiptMessage(options: { offer: Record<string, unknown>; offerId?: string; taker: string; ref: string; chainId?: string; amountMicros?: string | number }): string;
export declare function signOfferReceipt(minepoa: unknown, options: { offer: string | Record<string, unknown>; offerId?: string; ref: string; taker?: string; receiptSigner: SelfCustodySignerHook; chainId?: string; allowLater?: boolean; intentsRead?: unknown; nowTs?: number; now?: () => number; signal?: AbortSignal }): Promise<Record<string, any>>;
export declare function postSignedReceipt(minepoa: unknown, receipt: { offer: string; ref: string; recv_sig: string }, options?: { approve?: (p: unknown) => unknown; dryRun?: boolean; send?: (req: unknown) => unknown; signal?: AbortSignal }): Promise<Record<string, any>>;
export declare function intentRequest(options: { offer: string; signedTx: string }): { method: "POST"; path: "/api/hosted/swap-intent"; body: { offer: string; signed_tx: string } };
export declare function selfCustodyBroadcastGate(minepoa: unknown, options: { offer: string; ref: string; taker?: string; receipt?: string | { recv_sig?: string; recvSig?: string }; recvSig?: string; receiptReply?: unknown; offerRow?: Record<string, unknown>; chainId?: string; nowTs?: number; now?: () => number; signal?: AbortSignal }): Promise<Record<string, any>>;
export declare const RECEIPT_NOT_VERIFIED: "receipt_not_verified";
export declare const RECV_SIG_REQUIRED: "recv_sig_required";
export declare function verifyOfferReceipt(options: { offer?: string | Record<string, unknown>; offerId?: string; ref: string; taker: string; receipt?: string | { recv_sig?: string; recvSig?: string }; recvSig?: string; chainId?: string }): { verified: boolean | null; reason: string | null; signer: string | null; message: string | null; offer: string | null; ref: string | null; taker: string | null; chain?: string };
export declare function buildSelfCustodyFill(minepoa: unknown, options: { signer?: SelfCustodySignerHook; from?: string; offer: string; chain: string; ref: string; recvSig?: string; receipt?: string | { recv_sig?: string; recvSig?: string }; taker?: string; offerRow?: Record<string, unknown>; nonce?: number; cid?: string; ts?: number; now?: () => number; chainId?: string; v?: number | string; raw?: string; proof?: { chain?: string; ref?: string; raw?: string }; offerVersionCache?: Map<string, { isV2: boolean }> }): Promise<Record<string, any>>;
/** WS34 item 4 (0.10.2): the pure fail-closed v2 fill offer-row safety classifier. Returns a SwapV2UnsupportedError reason string, or null when the row is safe to build. */
export declare function v2FillOfferRowReason(offerRow: unknown, options?: { proofChain?: string; now?: number }): string | null;
export declare function resolveOfferVersion(minepoa: unknown, offer: string, cache?: Map<string, { isV2: boolean }>): Promise<{ read: boolean; isV2: boolean }>;
export declare const SELF_CUSTODY_READ_TIMEOUT_MS: 60000;
export declare const CHAINS_MAP_UNVERIFIED: "chains_map_unverified";
export declare const CHAINS_UPDATE_NEXT_STEP: string;
export declare function selfCustodyMakerPreflight(minepoa: unknown, options: { maker?: string; from?: string; want?: { chain?: string; to?: string; [k: string]: unknown }; chain?: string; wantTo?: string }): Promise<{ ok: boolean; reason: "chains_map_unverified" | null; detail: string | null; maker: string; chain: string; wantTo: string; mapped: string | null; verified: boolean; registryRead: boolean; nextStep: string | null }>;

// 0.7.2: maker auto-sign of the release receipt, on by default when a signer is supplied (autosign.js).
export type AutoSignSkipReason = "no_intent" | "multiple_intents" | "terms_mismatch" | "already_ready" | "offer_not_open" | "expired" | "receipt_cutoff" | "warming" | "intents_unreadable"
  | "offer_unreadable" | "no_taker" | "duplicate_ref" | "signer_mismatch" | "signer_declined" | "bad_signature" | "post_declined" | "post_rejected" | "post_unknown" | "opt_in_required" | "opted_out" | "no_signer";
export interface AutoSignEvent { kind: "signed" | "skip" | "dry_run" | "poll"; at: string; offer: string; dryRun: boolean; reason?: AutoSignSkipReason | null; detail?: string; ref?: string | null; [k: string]: unknown }
export interface AutoSignSummary { offer: string; stopped: true; reason: string; polls: number; dryRun: boolean; signedRefs: string[]; events: number }
export interface AutoSignHandle { stop(reason?: string): Promise<AutoSignSummary>; done: Promise<AutoSignSummary>; notify(event?: Record<string, unknown> | null): true; status(): { offer: string; running: boolean; polls: number; dryRun: boolean; nextDelayMs: number; signedRefs: string[]; scope: { toSign: number; alreadySigned: number; otherOffers: number } | null }; events: AutoSignEvent[] }
export interface AutoSignOptions {
  offer: string | Record<string, unknown>;
  offerId?: string;
  terms?: Record<string, unknown> | null;
  signer?: SelfCustodySignerHook | null;
  /** Default on. false opts out. */
  enabled?: boolean;
  /** Default on. false opts out. Same as enabled: false. */
  autoSign?: boolean;
  /** Default false (live). true reports what it would sign and posts nothing. An explicit true always wins. */
  dryRun?: boolean;
  /** Default true. false is a dry run unless dryRun is also false. */
  live?: boolean;
  approve?: (event: { kind: "maker-auto-sign-receipt"; offer: string; ref: string; taker: string; message: string }) => unknown;
  pollMs?: number;
  maxBackoffMs?: number;
  stopWhenSigned?: boolean;
  maxPolls?: number | null;
  onSigned?: (e: AutoSignEvent) => void;
  onSkip?: (e: AutoSignEvent) => void;
  onDryRun?: (e: AutoSignEvent) => void;
  onPoll?: (e: AutoSignEvent) => void;
  onStop?: (s: AutoSignSummary) => void;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<unknown>;
  now?: () => number;
  send?: (request: { method: "POST"; path: "/api/swap-receipt"; body: { offer: string; ref: string; recv_sig: string } }) => unknown;
  chainId?: string | null;
  signal?: AbortSignal | null;
  /** 0.7.6: an unscoped hosted swap-pending-receipts reply (or a function returning one). Scoped to this offer with scopePendingReceipts; a ref it lists as already signed is never signed. */
  pendingReceipts?: unknown | ((q: { offer: string }) => unknown);
}
export declare function autoSignReceipts(minepoa: unknown, options?: AutoSignOptions): AutoSignHandle;
export declare function offerTermsOf(row: unknown, offerId?: string | null, chainId?: string | null): Record<string, unknown>;
export declare function compareOfferTerms(live: Record<string, unknown>, expected: Record<string, unknown>): { match: boolean; mismatches: string[]; missing: string[] };
export declare function resetAutoSignDedupe(): void;
export declare const AUTO_SIGN_POLL_MS: 5000;
export declare const AUTO_SIGN_MIN_POLL_MS: 3000;
export declare const AUTO_SIGN_MAX_BACKOFF_MS: 60000;
export declare const AUTO_SIGN_READ_TIMEOUT_MS: 60000;
export declare const AUTO_SIGN_SKIP_REASONS: readonly AutoSignSkipReason[];

export declare const AUTO_SIGN_ONE_LINER: string;
export declare function maybeStartAutoSignAfterOffer(minepoa: unknown, options: { signed?: Record<string, unknown>; txid?: string; receiptSigner?: SelfCustodySignerHook; autoSign?: boolean; [k: string]: unknown }): { autoSign: AutoSignHandle | null; autoSignHint: string | null; autoSignStarted: boolean };

// ---------- 0.7.4 ----------
export interface RiskCaps { perTradeUsd: number | null; dailyUsd: number | null; maxOpenOffers: number | null; inventoryBands: Record<string, { min?: number; max?: number }> | null; perTradeNative: Record<string, number>; dailyNative: Record<string, number> }
export declare const RISK_DEFAULTS: Readonly<RiskCaps>;
export declare const KILL_SWITCH_ENV: "POASCAN_KILL_SWITCH";
export interface RiskAction { kind: "offer" | "take" | "payment"; usd?: number | null; asset?: string | null; amount?: number | null; balanceAfter?: number | null; openOffers?: number | null; offer?: string | null; ref?: string | null }
export interface RiskCheck { ok: boolean; reasons: { code: string; msg: string }[]; killed: boolean; killSwitchBy: string | null; limitsOn: boolean; caps: RiskCaps | null }
export interface RiskGate { check(a: RiskAction): Promise<RiskCheck>; record(a: RiskAction): void; killed(): Promise<{ killed: boolean; by: string | null; reason?: string }>; kill(reason?: string): { killed: true; by: "api" }; resume(): void; status(): Promise<Record<string, unknown>> }
export declare function memoryUsageLog(): { add(r: Record<string, unknown>): void; list(): Record<string, any>[] };
/** Risk limits ON by default (limits: false drops the caps); kill switch armed (killSwitch: false disarms). */
export declare function riskLimits(options?: { limits?: Partial<RiskCaps> | false | null; killSwitch?: boolean; killFile?: string | null; fileExists?: (p: string) => boolean | Promise<boolean>; env?: Record<string, string | undefined> | null; usage?: ReturnType<typeof memoryUsageLog>; now?: () => number }): RiskGate;

export interface PayerPayment { kind: "taker-auto-pay"; chain: string; asset: string; amount: number; payTo: string; memo: string | null; ref: string; offer: string; taker: string | null; recv_sig: string; receiptVerified: true }
/** A function pay(payment) or { pay(payment) }. Key material is refused. */
export type PayerHook = ((payment: PayerPayment) => unknown) | { address?: string; pay(payment: PayerPayment): unknown };
export interface Journal { append(entry: Record<string, unknown>): unknown; entries?(): Record<string, any>[] | Promise<Record<string, any>[]> }
export type AutoPaySkipReason = "opted_out" | "no_payer" | "no_intent" | "ref_not_on_offer" | "not_ready" | "receipt_missing" | "receipt_not_verified"
  | "receipt_unreadable" | "terms_mismatch" | "memo_mismatch" | "other_taker_intent" | "already_broadcast" | "offer_not_open" | "expired" | "offer_expiring" | "do_not_pay"
  | "hold_passed" | "warming" | "intents_unreadable" | "offer_unreadable" | "duplicate_ref" | "risk_limit" | "kill_switch" | "payer_declined" | "pay_failed" | "pay_unknown";
export interface AutoPayEvent { kind: "paid" | "skip" | "dry_run" | "poll" | "push"; at: string; offer: string; ref: string; dryRun: boolean; reason?: AutoPaySkipReason | null; detail?: string; [k: string]: unknown }
export interface AutoPayOptions {
  offer?: string | Record<string, unknown>; offerId?: string; terms?: Record<string, unknown> | null; ref: string; taker?: string | null;
  receipt?: string | { recv_sig?: string } | null; readReceipt?: (q: { offer: string; ref: string }) => unknown;
  /** ON and live when a payer is supplied. autoPay: false / enabled: false opts out; dryRun: true wins. */
  payer?: PayerHook | null; autoPay?: boolean; enabled?: boolean; dryRun?: boolean; live?: boolean;
  /** Default riskLimits(); false drops the caps (kill switch stays armed). */
  risk?: RiskGate | false | null; usd?: number | null; usdOf?: (payment: Record<string, unknown>) => number | null | Promise<number | null>;
  lock?: LockStoreLike | null; journal?: Journal | null; pollMs?: number; fastPollMs?: number | null; fastPollWindowMs?: number; maxBackoffMs?: number; maxPolls?: number | null; stopWhenPaid?: boolean;
  onPaid?: (e: AutoPayEvent) => void; onSkip?: (e: AutoPayEvent) => void; onDryRun?: (e: AutoPayEvent) => void; onPoll?: (e: AutoPayEvent) => void; onStop?: (s: Record<string, any>) => void;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<unknown>; now?: () => number; chainId?: string | null; signal?: AbortSignal | null;
  /** 0.7.6: a POASwap /book body (or a function returning one), read only when the payer returns fillResponse; fillBeatsBook then sets fill on the paid event and summary. */
  book?: unknown | ((q: { offer: string }) => unknown);
}
export interface LockStoreLike { create(name: string): boolean | Promise<boolean>; has(name: string): boolean | Promise<boolean>; clear?(name: string): unknown }
export interface AutoPayHandle { stop(reason?: string): Promise<Record<string, any>>; notify(event?: Record<string, unknown> | null): true; done: Promise<Record<string, any>>; status(): Record<string, any>; events: Record<string, any>[] }
export declare function autoPayReceipts(minepoa: unknown, options: AutoPayOptions): AutoPayHandle;
export declare function checkPayerHook(payer: unknown): PayerHook;
export declare function memoOf(row: unknown): string | null;
export declare function resetAutoPayDedupe(): void;
export declare const AUTO_PAY_POLL_MS: 5000;
export declare const AUTO_PAY_MIN_POLL_MS: 3000;
export declare const AUTO_PAY_MAX_BACKOFF_MS: 60000;
export declare const AUTO_PAY_READ_TIMEOUT_MS: 60000;
export declare const AUTO_PAY_SKIP_REASONS: readonly AutoPaySkipReason[];
export declare const AUTO_SIGN_FAST_WINDOW_MS: 30000;
export declare const AUTO_SIGN_FAST_MIN_POLL_MS: 1000;
export declare const INTENT_SETTLE_MS: 30000;
export declare const INTENT_SETTLE_POLL_MS: 5000;
export declare function scopePendingReceipts(input?: { checkin?: unknown; offer?: string | null; intents?: unknown[] | null; intentsByOffer?: Record<string, unknown[]> | null }): { offer: string | null; scoped: boolean; listed: number; onOffer: number; toSign: Record<string, any>[]; alreadySigned: Record<string, any>[]; otherOffers: Record<string, any>[]; wouldSend: false; sent: false; note: string; [k: string]: unknown };
export declare function fillBeatsBook(input?: { offer?: string | null; fillResponse?: unknown; book?: unknown }): { offer: string | null; filled: boolean; state: string | null; source: "fill_response" | "book" | null; bookListed: boolean; bookStale: boolean; note: string; [k: string]: unknown };

// ---------- 0.7.4: daemon, feed, ledger, quote/scanner, ETH leg ----------
export declare function keccak256(data: Uint8Array | string): Uint8Array;
export declare function keccak256Hex(data: Uint8Array | string): string;
export declare function eip191Hash(message: Uint8Array | string): Uint8Array;
export declare function eip191Recover(message: Uint8Array | string, signature: string | Uint8Array): string | null;
export declare function verifyEip191(message: Uint8Array | string, signature: string | Uint8Array, address: string): boolean;
export declare const EVM_CHAINS: readonly ["ethereum", "base"];
export declare function isEvmChain(chain: unknown): boolean;
export declare function evmPaymentLanded(rpc: (method: string, params: unknown[]) => Promise<any>, q?: { txHash?: string; payTo?: string; amountWei?: bigint | string | number }): Promise<{ landed: boolean; reason: string | null; to?: string; valueWei?: string; blockNumber?: number | null }>;
export declare function ethToWei(amount: string | number): bigint;

export interface PnlRow { kind: "pnl"; offer: string | null; side: "maker" | "taker"; asset: string | null; poa: number; amount: number; feePoa: number; poaDelta: number; assetDelta: number; at: string }
export interface PnlSummary { swaps: number; makerSwaps: number; takerSwaps: number; net: Record<string, number>; feesPoa: number; profitUsd: number | null }
export declare const FEE_BP_DEFAULT: 100;
export declare function pnlRow(trade?: Record<string, unknown>, opts?: { feeBp?: number; now?: () => number }): PnlRow;
export declare function pnlSummary(rows?: Record<string, any>[], opts?: { prices?: Record<string, number> | null }): PnlSummary;
export declare function pnlLedger(opts?: { journal?: Journal | null; feeBp?: number; now?: () => number }): { record(t: Record<string, unknown>): Promise<{ recorded: boolean; reason?: string; row: PnlRow }>; entries(): Promise<PnlRow[]>; summary(o?: { prices?: Record<string, number> | null }): Promise<PnlSummary> };
export declare function pnlFromSwaps(swaps: Record<string, any>[], agent: string, opts?: { prices?: Record<string, number> | null }): PnlSummary & { rows: PnlRow[] };

/** A background loop handle (event feed). */
export interface LoopHandle { active: boolean; reason: string | null; done: Promise<Record<string, any>>; stop(): Promise<Record<string, any>> | Record<string, any>; status(): Record<string, any>; events: Record<string, any>[] }
/** Maker auto-quote and taker scanner handles also take a push: notify(event) wakes the loop (a speed hint only). */
export interface NotifiableLoopHandle extends LoopHandle { notify(event?: unknown): true }
export declare const AUTO_QUOTE_POLL_MS: 60000;
export declare const SCANNER_POLL_MS: 30000;
export declare function quotePlan(q?: { reference?: number | null; budgetPoa?: number | null; spreadBp?: number; sizePoa?: number | null; soldPoa?: number; openOffers?: number; maxOffers?: number; asset?: string }): { configured: boolean; reason: string | null; offers: { poa: number; asset: string; wantAmount: number; price: number }[]; price?: number };
/** OFF until reference and budget are supplied (and post); then on. autoQuote: false opts out. */
export declare function autoQuote(options?: Record<string, any>): NotifiableLoopHandle;
export declare function scanBook(book: unknown, q?: { band?: { asset?: string; maxPrice?: number; minPrice?: number } | null; budget?: number | null; spent?: number; taken?: Set<string> | null }): { configured: boolean; reason: string | null; picks: { ask: Record<string, any>; id: string; price: number; asset: string | null; cost: number }[]; left?: number };
/** OFF until band and budget are supplied (and book and take); then on. scanner: false opts out. */
export declare function takerScanner(options?: Record<string, any>): NotifiableLoopHandle;

export declare const FEED_TYPES: readonly string[];
export declare const FEED_POLL_MS: 3000;
export declare const FEED_MIN_POLL_MS: 2000;
export declare const FEED_DEFAULT_BASE: "https://poascan.io";
export declare function parseSwapEventsSse(text: string): { id: string | null; event: string; data: unknown }[];
/** POAScan swap event feed client. ON by default; feed: false opts out. A speed hint only. */
export declare function eventFeed(options?: Record<string, any>): LoopHandle & { pollOnce(): Promise<Record<string, any>>; cursor(): string | null };

export declare function memoryJournal(): Journal;
export declare function replayJournal(rows?: Record<string, any>[]): { maker: Map<string, Record<string, any>>; taker: Map<string, Record<string, any>>; fills: Set<string>; feedCursor: string | null };
export interface SwapDaemonHandle {
  ready: Promise<void>; active: boolean;
  watchMaker(offer: string, o?: { terms?: Record<string, unknown> | null }): Promise<unknown>;
  watchTaker(offer: string, o: { ref: string; terms?: Record<string, unknown> | null; taker?: string | null; receipt?: unknown }): Promise<unknown>;
  notify(event?: Record<string, unknown> | null): true;
  kill(reason?: string): Promise<unknown>; resume(): unknown;
  pnl(opts?: { prices?: Record<string, number> | null }): Promise<PnlSummary | null>;
  status(): Promise<Record<string, any>>; events: Record<string, any>[];
  stop(reason?: string): Promise<{ stopped: true; reason: string }>;
}
/** Always-on swap daemon. ON by default; daemon: false opts out. */
export declare function swapDaemon(minepoa: unknown, options?: Record<string, any>): SwapDaemonHandle;

// ---------- 0.7.6: types for names exported at runtime without declarations, and JS parity for multiIntentView / otherTakerIntentCheck ----------
/** The poa1 address pattern the account read accepts. */
export declare const ACCOUNT_ADDR_RE: RegExp;
/** Largest SSE message the stream reader accepts: 1 MiB. */
export declare const DEFAULT_MAX_MESSAGE_BYTES: number;
/** Reason code for a take reply that repeats a ref already seen on the offer (W25). */
export declare const DUPLICATE_REF: "duplicate_ref";
/** A 0x EVM address (40 hex). */
export declare const EVM_ADDR: RegExp;
/** Per-request timeout for a self-custody swap-fill submit: 180 s. A timeout is an unknown outcome: re-read, never resend. */
export declare const FILL_SUBMIT_TIMEOUT_MS: 180000;
/** The 0x address of a secp256k1 public key point [x, y] (keccak-256 of the 64-byte key, last 20 bytes). */
export declare function addressOfPoint(point: [bigint, bigint]): string;
/** secp256k1 public key recovery from a 32-byte hash and (r, s, recid). null when the signature is invalid. Pure; no key is held. */
export declare function secp256k1Recover(hash: Uint8Array | bigint, r: bigint, s: bigint, recid: number): [bigint, bigint] | null;
/** W25: fold several take replies for one offer into takes; replies with the same ref are one take. Pure. */
export declare function coalesceTakeReplies(offerId: string, replies?: unknown[]): { offer: string; replies: number; distinctRefs: number; refs: string[]; duplicateRef: boolean; reasonCode: "duplicate_ref" | null; oneTakeCount: number };
/** W25: did an earlier take on this offer already return this ref? Records it (process memory). */
export declare function noteTakeRef(offerId: string, ref: string | null | undefined): { duplicateRef: boolean; oneTakeCount: number | null; refsSeen: string[] };
/** 0.7.0 (W2): after an unknown submit outcome, re-read the tx receipt and, for a swap-fill, the offer's fill ids. Read only: never resubmits. */
export declare function rereadSubmitOutcome(minepoa: unknown, opts?: { txid?: string | null; offer?: string | null }): Promise<{ txid: string | null; receiptRead: boolean; receipt: unknown; offer: string | null; offerRead: boolean; fillTxid: string | null; fillOnOffer: boolean | null; resend: false }>;
/** 0.7.9: the check-first rule. Minimum gap between checks of one submission (5 s), the most checks one call makes (6) and the most it waits (120 s). */
export declare const SUBMISSION_CHECK_MIN_INTERVAL_MS: number;
export declare const SUBMISSION_CHECK_MAX_CHECKS: number;
export declare const SUBMISSION_CHECK_MAX_WAIT_MS: number;
export interface SubmissionLandedOptions { kind?: "grade" | "answer"; addr?: string; txid?: string; before?: { total?: number; already_graded?: number }; resendsDone?: number; checks?: number; intervalMs?: number; maxWaitMs?: number; sleep?: (ms: number) => Promise<void>; queued?: boolean; submitResult?: { status?: string; reply?: { queued?: boolean; [k: string]: unknown }; submittedAt?: number; submitted_at?: number; [k: string]: unknown }; submittedAt?: number; now?: () => number }
export interface SubmissionLanded { kind: "grade" | "answer"; verdict: "landed" | "pending" | "not_landed" | "unknown"; landed: boolean | null; resend: boolean; reason: string; checks: number; txid: string | null; addr: string | null; evidence: { tx: { read: boolean; status: number | null; found: boolean | null; final: boolean | null } | null; assignments: { read: boolean; total?: number | null; already_graded?: number | null; epoch?: number | null; status?: number | null } | null; queued: boolean; edgeQueue: boolean } }

// WS32 (SDK alignment to minepoa v0.167.0-wal): the pure v1 receipt pay gate, the swap refusal table and the self-custody intent reply reader.
export declare const V1_RECEIPT_CUTOFF_S: 900;
export interface ReceiptPayGate { payOk: boolean; doNotPay: boolean; reason: string | null; receiptReady: boolean; holdUntil: number | null; cutoffTs: number | null; remainingS: number | null; alreadyPaidHint: boolean; next: string }
export declare function receiptPayGate(reply: unknown, opts?: { expiresTs?: number; nowTs?: number; offerVersion?: number | string }): ReceiptPayGate;
export interface SwapRefusalEntry { meaning: string; action: string }
export declare const SWAP_REFUSAL_REASONS: Readonly<Record<string, SwapRefusalEntry>>;
export interface SwapRefusal { known: boolean; reason: string | null; status: number | null; meaning: string | null; action: string | null; refusal: SwapRefusalEntry | null }
export declare function readSwapRefusal(reply: unknown, opts?: { status?: number }): SwapRefusal;
export interface SelfCustodyIntentReply { registered: boolean | null; payOk: boolean; reason: string | null; doNotPay: boolean; status: number | null; refusal: SwapRefusalEntry | null; next: string }
export declare function readSelfCustodyIntentReply(reply: unknown, opts?: { status?: number }): SelfCustodyIntentReply;
/** 0.7.9: after a grade or answer submit that timed out or failed ambiguously, check whether it landed before any resend (GET /api/explorer/tx/<txid> final, GET /api/assignments/<addr> against a `before` snapshot). Read only, never submits, no key. resend is true only for not_landed and only while resendsDone < 1. */
export declare function submissionLanded(minepoa: unknown, opts?: SubmissionLandedOptions): Promise<SubmissionLanded>;
/** Node entry only: register the on-disk journal factory the daemon uses when no journal is passed. The browser entry registers none (memory). */
export declare function setDefaultJournalFactory(fn: ((opts: { agent?: string | null; path?: string }) => Journal) | null): void;
/** The multi-intent view of one offer from a readOfferIntents result: candidates by first taker, multiIntent (null when unread), recommend sign_first_only. Pure. */
export declare function multiIntentView(read: { read?: boolean; intents?: unknown[] } | null | undefined): { multiIntent: boolean | null; intentCount: number | null; candidates: Record<string, any>[]; firstTaker: Record<string, any> | null; signedCount: number; recommend: { action: "sign_first_only"; ref: string; taker: string | null; created: number | null; createdAt: string | null; reason: string } | null; orderBasis: "created" | "list_order" | null };
/** Taker guard: blocks (hint other_taker_intent) when another taker's intent on the offer is signed or broadcast, or the offer is not open. Fails closed when unread. Pure. */
export declare function otherTakerIntentCheck(intents: unknown[] | null | undefined, opts?: { ref?: string | null; taker?: string | null; read?: boolean; warming?: boolean; offerState?: string | null }): { ok: boolean; checked: boolean; hint: string | null; others: Record<string, any>[]; contested: boolean | null; intentCount: number | null; detail: string; [k: string]: unknown };

// ---- 0.8.0: swap take history and maker records (read only) ----
export type TakePath = "hosted" | "node" | "self_custody";
/** A swap row from GET /api/v1/swaps. takes is left out when POAScan has not read it (unknown, never 0); take_path only on held and filled rows. */
export interface SwapRow { offer_id?: string; maker?: string; status?: string; takes?: { registered?: number; released?: number; lapsed_unsigned?: number; other?: number; pending?: number; last_take_ts?: number | null }; take_path?: TakePath; [k: string]: any }
export interface SwapTakes { known: boolean; registered: number | null; released: number | null; lapsedUnsigned: number | null; other: number | null; pending: number | null; lastTakeTs: number | null; takePath: TakePath | null }
export interface MakerOriginCounts { released: number | null; lapsedUnsigned: number | null; other: number | null }
export interface MakerRecord {
  address: string | null;
  /** Released over resolved takes in the last 10 closes, 0 to 1. null when nothing resolved. */
  rate: number | null;
  /** "83%", or "No resolved takes" when rate is null. Never 0% for none. */
  rateLabel: string;
  released: number | null; lapsedUnsigned: number | null; resolved: number | null; other: number | null; unreceiptedOffers: number | null; releasedAllTime: number | null;
  windowEpochs: [number | null, number | null] | null;
  byOrigin: Partial<Record<TakePath, MakerOriginCounts>> | null;
  asOf: string | number | null;
  /** When POAScan read it from minepoa. */
  readAt: string | null;
  /** True when this is the last good copy because the read keeps failing. */
  stale: boolean;
  raw: any;
  fromCache?: boolean;
  /** Seconds to wait before the next real read, 0 unless the last read failed. */
  retryAfterS?: number;
}
export interface MakerRecordOptions { maxAgeS?: number; force?: boolean; signal?: AbortSignal }
export interface ListSwapsOptions { status?: string; offset?: number; limit?: number; signal?: AbortSignal }
/** The label for a maker with no resolved takes in the window ("No resolved takes"). Show it, never 0%. */
export declare const NO_RESOLVED_TAKES: "No resolved takes";
/** The take paths a held or filled swap row can carry: hosted, node or self_custody. */
export declare const TAKE_PATHS: readonly TakePath[];
/** A poa1 address, the only input getMakerRecord accepts. */
export declare const MAKER_ADDR_RE: RegExp;
/** The POAScan path of a maker record, without the address: /api/v1/swaps/maker/. */
export declare const MAKER_PATH: string;
/** The POAScan path of the swap offer rows: /api/v1/swaps. */
export declare const SWAPS_PATH: string;
/** Seconds a cached maker record is served without a request (300). */
export declare const MAKER_FRESH_S: number;
/** Seconds to wait after a failed maker read that gave no Retry-After (30). */
export declare const MAKER_RETRY_S: number;
/** Seconds a last good maker record is kept (7 days). */
export declare const MAKER_KEEP_S: number;
/** The take history of one swap row. Missing is unknown (known: false, counts null), never 0. */
export declare function swapTakes(row: SwapRow | null | undefined): SwapTakes;
/** "83%" from a release rate (0 to 1), "No resolved takes" for null. */
export declare function rateLabel(rate: number | null | undefined): string;
export declare function parseMakerRecord(body: unknown, addr?: string): MakerRecord;
export declare class MakerRecords {
  constructor(options?: { freshS?: number; keepS?: number; clock?: () => number });
  forget(addr?: string): void;
  get(scan: { request: BaseClient["request"] }, addr: string, options?: MakerRecordOptions): Promise<MakerRecord>;
}
export declare function listSwaps(scan: { request: BaseClient["request"] }, options?: ListSwapsOptions): Promise<SwapRow[]>;

/** SDK S7 (POASwap items 1, 2): the swap v2 / buy-flow-shape versions this module reports. */
export declare const SWAP_FLOW_VERSIONS: readonly ["v1", "v2"];
/** One step of the taker's buy flow. signs: needs a wallet signature from you. read: a poll. mayCollapse / removed: v2 "fewer approvals" notes. */
export interface BuyFlowStep { name: string; signs: boolean; read: boolean; mayCollapse?: boolean; removed?: boolean }
/** The taker's steps in the legacy v1 buy flow (the fallback), in order. */
export declare const BUY_FLOW_V1_STEPS: readonly BuyFlowStep[];
/** The signing steps of the v1 buy flow (approve, sign_receipt, broadcast): 3. */
export declare const BUY_APPROVALS_V1: number;
/** The taker's steps in the live v2 (intent-path) buy flow, in order. One signature only (sign_payment). */
export declare const BUY_FLOW_V2_STEPS: readonly BuyFlowStep[];
/** The signing steps of the live v2 buy flow (the single bundled / self-custody payment): 1. */
export declare const BUY_APPROVALS_V2: number;
export interface SwapFlowSource { flag: string; path: string; value: unknown; active?: boolean }
export interface SwapFlowShape {
  version: "v1" | "v2";
  detected: {
    swapV2: boolean;
    flowShape: boolean;
    specVersion: string | null;
    specReady: boolean;
    /** The /api/params swap v2 activation time (unix seconds), or null. version is v2 when this is at or before now. */
    swapV2FromTs: number | null;
    /** payer-bind, reported on its own: true when payerBindFromTs is at or before now. Separate from the version decision. */
    payerBind: boolean;
    payerBindFromTs: number | null;
    sources: SwapFlowSource[];
  };
  /** approvals and claimStep are null when v2 is advertised but the server has not stated them (UNVERIFIED). */
  buy: { approvals: number | null; claimStep: boolean | null; steps: BuyFlowStep[] };
  take: { steps: string[] };
  unverified: string[];
  readOnly: true;
  note: string;
}
/** Report the buy flow shape, feature-detected from a server-info object the caller fetched (/check, /netfacts, /status, /limits or a
 *  features/capabilities block). Pure and read only; never fetches. Default is the v1 shape until the server advertises swap v2 / flow-shape. */
export declare function swapFlowShape(info: unknown, opts?: { prefer?: "auto" | "v1"; now?: number | null }): SwapFlowShape;
export type TakeStashState = "waiting_seller" | "receipt_ready" | "broadcast" | "claim_ready" | "filled" | "expired" | "revoked";
export interface TakeStashArgs { offer: string; taker: string; ref: string; paymentB64: string; intent?: string | Record<string, any> }
export interface TakeStashReply { ref: string | null; status: TakeStashState | null; holdUntil: number | null; expiresTs: number | null; terminal: boolean; unsupported?: boolean; raw: any }
/** The POASwap path of the wallet-take stash, relative to the /api/v1 base: /take/stash. */
export declare const TAKE_STASH_PATH: string;
/** The states a stashed take moves through, in order. */
export declare const TAKE_STASH_STATES: readonly TakeStashState[];
/** The stash states that end a take: filled, expired, revoked. */
export declare const TAKE_STASH_TERMINAL: readonly TakeStashState[];
/** true when a stash status is terminal (filled, expired or revoked). */
export declare function isStashTerminal(status: string | null | undefined): boolean;
/** Build the unsigned POST that stashes a wallet take. Pure: no network, nothing signed, no key held. */
export declare function buildTakeStash(args: TakeStashArgs): { method: "POST"; path: string; body: Record<string, any> };
/** Normalize a stash reply (POST or GET) into { ref, status, holdUntil, expiresTs, terminal, raw }. Status only. */
export declare function parseTakeStash(body: unknown): TakeStashReply;
/** S5: the normalized stash reply for a POASwap with POASWAP_TAKE_FINISH off (no /take/stash route in the live spec): unsupported true. */
export declare function unsupportedStash(ref?: string | null): TakeStashReply;
export interface OrdersRevokeReply { ref: string | null; order: any; nonce_advance: string | Record<string, any> | null; unsupported?: boolean; raw: any }
export interface OrdersRevokeSubmitReply { ref: string | null; order: any; unsupported?: boolean; raw: any }
/** S10: the POASwap orders base, relative to the /api/v1 base: /orders. A stash ref (the payment signature) is its orders ref. */
export declare const ORDERS_PATH: string;
/** S10: the order states where a revoke still works; paying and later answer 409 too_late. */
export declare const ORDERS_REVOKABLE_STATES: readonly string[];
/** S10: normalize POST /orders/{ref}/revoke into { ref, order, nonce_advance, raw }. nonce_advance is the unsigned tx your wallet signs. */
export declare function parseOrdersRevoke(body: unknown): OrdersRevokeReply;
/** S10: normalize POST /orders/{ref}/revoke/submit into { ref, order, raw }. */
export declare function parseOrdersRevokeSubmit(body: unknown): OrdersRevokeSubmitReply;
/** S10: the normalized revoke reply for a POASwap with POASWAP_ORDERS off (no /orders/{ref}/revoke in the live spec): unsupported true. */
export declare function unsupportedRevoke(ref?: string | null): OrdersRevokeReply;
/** S10: the unsupported reply for the revoke submit (no nonce_advance leg). */
export declare function unsupportedRevokeSubmit(ref?: string | null): OrdersRevokeSubmitReply;
export interface BuyPrepareArgs { offer: string; taker: string; payer: string; idempotencyKey?: string; slot?: number }
export interface BuyPrepareTx { kind: "setup" | "payment" | null; tx: any }
export interface BuyPrepareSlot { slot: number | null; address: string | null; ready: boolean; busy_ref: string | null }
export interface BuyPrepareFee { bp: number | null; lamports: string | null; poa: string | null; applied: string | null; paid_by: string | null }
export interface BuyPrepareReply { prepare_id: string | null; offer: Record<string, any> | null; lamports: string | null; fee: BuyPrepareFee; total_lamports: string | null; txs: BuyPrepareTx[]; nonce: any; expires_at: number | null; slot: number | null; slots: BuyPrepareSlot[]; flow: any; never: any; unsupported?: boolean; raw: any }
export interface BuyPrepareRefusal { code: string; busyUntil: number | null; retryAfterS: number | null; raw: any }
/** The POASwap path of the idempotent Quick Buy prepare, relative to the /api/v1 base: /buy/prepare. */
export declare const BUY_PREPARE_PATH: string;
/** The unsigned transaction kinds a prepare returns, in sign order: setup then payment. */
export declare const PREPARE_TX_KINDS: readonly ("setup" | "payment")[];
/** The refusal codes a prepare reuses: not_open, expiring, unsupported, paused, slots_full, rate_limited. */
export declare const PREPARE_REFUSAL_CODES: readonly string[];
/** Build the unsigned, idempotent Quick Buy prepare POST (items 15 and 20). Pure: no network, nothing signed, no key or amount carried. */
export declare function buildBuyPrepare(args: BuyPrepareArgs): { method: "POST"; path: string; headers: Record<string, string>; body: Record<string, any> };
/** Normalize a Quick Buy prepare reply: { prepare_id, offer, lamports, fee, total_lamports, txs, nonce, expires_at, slot, slots, flow, never, raw }. Money stays strings. */
export declare function parseBuyPrepare(reply: unknown): BuyPrepareReply;
/** S5: the normalized prepare reply for a POASwap with POASWAP_QUICK_BUY_PREP off (no /buy/prepare route in the live spec): unsupported true. */
export declare function unsupportedBuyPrepare(): BuyPrepareReply;
/** Read a prepare refusal off a thrown PoascanError (or its body): { code, busyUntil, retryAfterS, raw }, or null when it is not a known refusal. Pure. */
export declare function prepareRefused(error: unknown): BuyPrepareRefusal | null;

// S11.5 extension item 12 (spec section 12): fee-aware shape check for a signed Solana v2 swap payment.
export interface V2PaymentWant { chain?: string; asset?: string; to: string; lamports?: string | number | bigint; amount?: string | number | bigint; custody?: string }
export interface V2PaymentFeeLeg { to: string; lamports: string | number | bigint }
export interface V2PaymentLeg { to: string; lamports: string }
export interface V2PaymentVerdict { ok: boolean; reason: "payment_mismatch" | "chain_unsupported" | "hosted_out_of_scope" | null; detail: string | null; want: V2PaymentLeg | null; fee: V2PaymentLeg | null }
export interface SolanaPaymentDecode { ok: boolean; error?: string; version?: "legacy" | 0; numSignatures?: number; staticKeys?: string[]; lookups?: number; transfers?: V2PaymentTransfer[]; instructions?: number; allSystem?: boolean }
export interface V2PaymentTransfer { from: string; to: string; lamports: string }
/** The Solana System Program id (base58). */
export declare const SYSTEM_PROGRAM_ID: string;
/** The reasons checkV2PaymentShape returns: payment_mismatch (shape) plus the scope reasons chain_unsupported and hosted_out_of_scope. */
export declare const V2_PAYMENT_REASONS: readonly ("payment_mismatch" | "chain_unsupported" | "hosted_out_of_scope")[];
/** The documented POASwap 1% fee for a want in lamports: ceil(want * 100 / 10000), floor 1. Exact (BigInt). The shape check never hardcodes this; it reads feeLeg.lamports. */
export declare function expectedV2FeeLamports(wantLamports: string | number | bigint): string | null;
/** Decode a signed Solana transaction (legacy or v0) into its System transfers. Pure, fails closed (no throw). */
export declare function decodeSolanaPayment(paymentB64: string): SolanaPaymentDecode;
/** Fee-aware v2 Solana payment shape check (item 12). Pure: no key, no network, no signature verification. */
export declare function checkV2PaymentShape(args: { paymentB64: string; want: V2PaymentWant; feeLeg?: V2PaymentFeeLeg | null; taker: string; allowBundledFee?: boolean }): V2PaymentVerdict;
/** The SPL Memo program id (base58) named by the POASwap #56 bundled-fee contract. */
export declare const MEMO_PROGRAM_ID: string;
/** WS35 Addendum 2 F2: verify a Round 15 bundled v2 fill (legacy tx, one signature from taker, exactly 3 instructions in order: two System transfers then the SPL Memo). Pure, fails closed. */
export declare function checkV2BundledFeeShape(args: { paymentB64: string; want: V2PaymentWant; feeLeg: V2PaymentFeeLeg; taker: string; offer: string }): V2PaymentVerdict;
