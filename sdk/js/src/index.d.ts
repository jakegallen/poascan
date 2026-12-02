import { GeneratedOps, OpOptions } from "./generated.js";
export { OPS, SPEC_VERSION, OpOptions } from "./generated.js";
export declare const DEFAULT_BASE: string;
export declare const VERSION: string;
export declare class PoascanError extends Error { status: number | null; code: string | null; retryAfter: number | null; body: unknown; }
export declare class BadRequest extends PoascanError {}
export declare class Forbidden extends PoascanError {}
export declare class NotFound extends PoascanError {}
export declare class RateLimited extends PoascanError {}
export declare class Unavailable extends PoascanError {}
export declare class SignatureError extends Error {}
export interface ClientOptions { baseUrl?: string; timeoutMs?: number; maxRetries?: number; maxWaitS?: number; userAgent?: string; fetch?: typeof fetch; sleep?: (s: number) => Promise<void>; }
export declare interface PoascanClient extends GeneratedOps {}
export declare class PoascanClient {
  constructor(options?: ClientOptions);
  request(method: string, path: string, init?: { query?: Record<string, unknown>; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal }): Promise<any>;
  paginate(method: string | ((...a: any[]) => Promise<any>), args?: unknown[], options?: OpOptions & { maxItems?: number }): AsyncGenerator<any>;
}
export declare function verifyWebhookSignature(secret: string, body: string | Uint8Array, signature: string, timestamp: string | number, opts?: { tolerance?: number; now?: number }): Promise<true>;
export declare function parseWebhookEvent(secret: string, body: string | Uint8Array, headers: Headers | Record<string, string>, opts?: { tolerance?: number; now?: number }): Promise<any>;
export declare function signWebhook(secret: string, timestamp: string | number, body: string | Uint8Array): Promise<string>;
export default PoascanClient;
