import { ScanOps, SwapOps, OpOptions } from "./generated.js";
export { OpOptions } from "./generated.js";
export declare const DEFAULT_BASE: string;
export declare const SWAP_BASE: string;
export declare const VERSION: string;
export declare const SCAN_OPS: Record<string, [string, string, string[]]>;
export declare const SWAP_OPS: Record<string, [string, string, string[]]>;
export declare const SCAN_SPEC_VERSION: string;
export declare const SWAP_SPEC_VERSION: string;
export declare class PoascanError extends Error { status: number | null; code: string | null; retryAfter: number | null; body: unknown; }
export declare class BadRequest extends PoascanError {}
export declare class Forbidden extends PoascanError {}
export declare class NotFound extends PoascanError {}
export declare class RateLimited extends PoascanError {}
export declare class Unavailable extends PoascanError {}
export declare class SignatureError extends Error {}
export interface ClientOptions { baseUrl?: string; timeoutMs?: number; maxRetries?: number; maxWaitS?: number; userAgent?: string; fetch?: typeof fetch; sleep?: (s: number) => Promise<void>; }
declare class BaseClient {
  baseUrl: string;
  request(method: string, path: string, init?: { query?: Record<string, unknown>; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal }): Promise<any>;
  paginate(method: string | ((...a: any[]) => Promise<any>), args?: unknown[], options?: OpOptions & { maxItems?: number }): AsyncGenerator<any>;
  stability(opId: string): "stable" | "beta" | "unstable";
}
export declare interface ScanClient extends ScanOps {}
export declare class ScanClient extends BaseClient { constructor(options?: ClientOptions); }
export declare interface SwapClient extends SwapOps {}
export declare class SwapClient extends BaseClient { constructor(options?: ClientOptions); }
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
