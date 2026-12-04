// Node-only: an Idempotency-Key store on disk, so a retry after a crash reuses the same key. Not imported by the browser entry.
// The file holds keys only (not secrets), written 0600 next to a temp file and renamed.
import { readFileSync, writeFileSync, renameSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";

export function fileKeyStore(path) {
  const load = () => { try { const j = JSON.parse(readFileSync(path, "utf8")); return j && typeof j === "object" ? j : {}; } catch { return {}; } };
  const save = (o) => { mkdirSync(dirname(path), { recursive: true, mode: 0o700 }); const t = path + ".tmp"; writeFileSync(t, JSON.stringify(o), { mode: 0o600 }); renameSync(t, path); };
  return { get: (i) => load()[i], set: (i, k) => { const o = load(); o[i] = k; save(o); }, delete: (i) => { const o = load(); delete o[i]; save(o); } };
}

import { openSync, closeSync, existsSync, unlinkSync } from "node:fs";
import { join } from "node:path";

/** fileKeyStore also holds the take flow's saved stage (ids and stages, never a credential). Alias for clarity. */
export const fileStateStore = fileKeyStore;

/** A once-lock store on disk for onceLock(): the lock is a file created with exclusive mode (0600), so a second run, or a restart, cannot repeat the step. Clear one by hand after a state read shows the step did not happen. */
export function fileLockStore(dir) {
  const f = (n) => join(dir, String(n).replace(/[^A-Za-z0-9._:-]/g, "_") + ".once.lock");
  return {
    create(n) { mkdirSync(dir, { recursive: true, mode: 0o700 }); try { closeSync(openSync(f(n), "wx", 0o600)); return true; } catch (e) { if (e?.code === "EEXIST") return false; throw e; } },
    has(n) { return existsSync(f(n)); },
    clear(n) { try { unlinkSync(f(n)); } catch {} },
  };
}

/** 0.7.4: fileExists for riskLimits({ killFile, fileExists: nodeFileExists }). Node only. */
export function nodeFileExists(path) { return existsSync(path); }
