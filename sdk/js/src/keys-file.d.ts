export interface KeyStore { get(intent: string): string | undefined | Promise<string | undefined>; set(intent: string, key: string): void | Promise<void>; delete(intent: string): void | Promise<void> }
/** An Idempotency-Key store on disk (Node only), so a retry after a crash reuses the same key. Holds keys, not secrets. */
export declare function fileKeyStore(path: string): KeyStore;
