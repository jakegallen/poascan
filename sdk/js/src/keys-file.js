// Node-only: an Idempotency-Key store on disk, so a retry after a crash reuses the same key. Not imported by the browser entry.
// The file holds keys only (not secrets), written 0600 next to a temp file and renamed.
import { readFileSync, writeFileSync, renameSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";

export function fileKeyStore(path) {
  const load = () => { try { const j = JSON.parse(readFileSync(path, "utf8")); return j && typeof j === "object" ? j : {}; } catch { return {}; } };
  const save = (o) => { mkdirSync(dirname(path), { recursive: true, mode: 0o700 }); const t = path + ".tmp"; writeFileSync(t, JSON.stringify(o), { mode: 0o600 }); renameSync(t, path); };
  return { get: (i) => load()[i], set: (i, k) => { const o = load(); o[i] = k; save(o); }, delete: (i) => { const o = load(); delete o[i]; save(o); } };
}
