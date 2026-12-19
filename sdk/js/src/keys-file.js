// Node-only: an Idempotency-Key store on disk, so a retry after a crash reuses the same key. Not imported by the browser entry.
// The file holds keys only (not secrets), written 0600 next to a temp file and renamed.
import { readFileSync, writeFileSync, renameSync, mkdirSync, openSync, closeSync, existsSync, unlinkSync, appendFileSync, fsyncSync, chmodSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { homedir } from "node:os";

export function fileKeyStore(path) {
  const load = () => { try { const j = JSON.parse(readFileSync(path, "utf8")); return j && typeof j === "object" ? j : {}; } catch { return {}; } };
  const save = (o) => { mkdirSync(dirname(path), { recursive: true, mode: 0o700 }); const t = path + ".tmp"; writeFileSync(t, JSON.stringify(o), { mode: 0o600 }); renameSync(t, path); };
  return { get: (i) => load()[i], set: (i, k) => { const o = load(); o[i] = k; save(o); }, delete: (i) => { const o = load(); delete o[i]; save(o); } };
}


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

/** 0.7.4: append-only JSON-lines journal on disk for swapDaemon (ids and stages, never a credential). Node only. A torn last line is ignored. */
export function fileJournal(path) {
  return {
    append(entry) {
      mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
      const fd = openSync(path, "a", 0o600);
      try { appendFileSync(fd, JSON.stringify(entry) + "\n"); fsyncSync(fd); } finally { closeSync(fd); }
    },
    entries() {
      let text;
      try { text = readFileSync(path, "utf8"); } catch { return []; }
      const out = [];
      for (const ln of text.split("\n")) { if (!ln.trim()) continue; try { out.push(JSON.parse(ln)); } catch { /* torn line */ } }
      return out;
    },
  };
}



const safeName = (n) => String(n || "default").replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 80) || "default";

/** 0.7.4: the default daemon journal path: POASCAN_JOURNAL, else ~/.poascan/journal-<agent>.jsonl ("default" when no agent). Node only. */
export function defaultJournalPath({ agent = null, path = null, env = null } = {}) {
  if (path) return path;
  const e = env ?? globalThis["process"]?.env ?? {};
  if (e.POASCAN_JOURNAL) return e.POASCAN_JOURNAL;
  return join(homedir(), ".poascan", `journal-${safeName(agent)}.jsonl`);
}

/** 0.7.4: the daemon's default journal in Node: fileJournal at defaultJournalPath, dir 0700 (tightened if it exists looser). */
export function defaultFileJournal(opts = {}) {
  const path = defaultJournalPath(opts);
  const dir = dirname(path);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  try { if ((statSync(dir).mode & 0o077) !== 0) chmodSync(dir, 0o700); } catch { /* ignore */ }
  const j = fileJournal(path);
  return { ...j, path, kind: "file" };
}
