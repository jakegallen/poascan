// Node-only 24 h cache for the update notice. Not imported by the browser entry.
import { mkdir, readFile, writeFile, rename } from "node:fs/promises";
import { join, dirname } from "node:path";
import { tmpdir } from "node:os";
import { envOf } from "./update.js";

export function updateCachePath(env) {
  const e = envOf(env);
  const xdg = e.XDG_CACHE_HOME;
  const home = e.HOME || e.USERPROFILE;
  const base = xdg || (home ? join(home, ".cache") : tmpdir());
  return join(base, "poascan", "update-check.json");
}

export async function nodeReadCache(env) {
  try {
    const raw = await readFile(updateCachePath(env), "utf8");
    const j = JSON.parse(raw);
    const checkedAt = Number(j.checked_at);
    if (!Number.isFinite(checkedAt)) return null;
    return { checkedAt: checkedAt * 1000, latest: typeof j.latest === "string" ? j.latest : null,
      minSupported: typeof j.min_supported === "string" ? j.min_supported : null };   // WS31 item 3b
  } catch {
    return null;
  }
}

export async function nodeWriteCache(entry, env) {
  const file = updateCachePath(env);
  await mkdir(dirname(file), { recursive: true, mode: 0o700 });
  const body = JSON.stringify({ checked_at: Math.floor(entry.checkedAt / 1000), latest: entry.latest ?? null, min_supported: entry.minSupported ?? null });
  const tmp = file + ".tmp";
  await writeFile(tmp, body, { encoding: "utf8", mode: 0o600 });
  await rename(tmp, file);
}
