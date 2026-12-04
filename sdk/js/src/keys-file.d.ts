export interface KeyStore { get(intent: string): string | undefined | Promise<string | undefined>; set(intent: string, key: string): void | Promise<void>; delete(intent: string): void | Promise<void> }
/** An Idempotency-Key store on disk (Node only), so a retry after a crash reuses the same key. Holds keys, not secrets. */
export declare function fileKeyStore(path: string): KeyStore;
/** Same file store, for the take flow's saved stage. Ids and stages only, never a credential. */
export declare const fileStateStore: typeof fileKeyStore;
export interface LockStore { create(name: string): boolean | Promise<boolean>; has(name: string): boolean | Promise<boolean>; clear(name: string): void | Promise<void> }
/** A once-lock store on disk (Node only) for onceLock(): exclusive file create, survives a restart. */
export declare function fileLockStore(dir: string): LockStore;
/** 0.7.4: fs.existsSync for riskLimits({ killFile, fileExists: nodeFileExists }). */
export declare function nodeFileExists(path: string): boolean;
/** 0.7.4: append-only JSON-lines journal on disk for swapDaemon. */
export declare function fileJournal(path: string): { append(entry: Record<string, unknown>): void; entries(): Record<string, any>[] };
/** 0.7.4: POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl. */
export declare function defaultJournalPath(opts?: { agent?: string | null; path?: string | null; env?: Record<string, string | undefined> | null }): string;
/** 0.7.4: the daemon's default on-disk journal in Node. */
export declare function defaultFileJournal(opts?: { agent?: string | null; path?: string | null }): { append(entry: Record<string, unknown>): void; entries(): Record<string, any>[]; path: string; kind: "file" };
