// Quiet update notice. On first client construction it may GET https://poascan.io/api/v1 and, if sdk.version is a
// newer stable release, print one line with the install command. It never installs or auto-updates.
// Host-pinned, no redirects, short timeout, size capped; errors are swallowed. At most one check per process start.
// In Node, a 24 h cache is kept under $XDG_CACHE_HOME/poascan (or ~/.cache/poascan). The browser has no cache:
// one check per page load. This file is part of the browser build: no node: imports and no process.* or Buffer.

export const UPDATE_CHECK_URL = "https://poascan.io/api/v1";
export const UPDATE_CHECK_TIMEOUT_MS = 2500;
export const UPDATE_CHECK_MAX_BYTES = 256 * 1024;
export const UPDATE_CHECK_TTL_MS = 24 * 60 * 60 * 1000;

const TRUTHY = new Set(["1", "true", "yes", "on"]);

/** Semver X.Y.Z with an optional pre-release and build. Returns null when the string is not a version. */
export function parseSemver(v) {
  const m = String(v ?? "").trim().match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
  if (!m) return null;
  return { major: +m[1], minor: +m[2], patch: +m[3], pre: m[4] || null };
}

/** True only when latest is a stable release newer than current. Pre-release and older advertised versions are never newer. */
export function isNewerRelease(latest, current) {
  const a = parseSemver(latest), b = parseSemver(current);
  if (!a || !b || a.pre) return false;
  for (const k of ["major", "minor", "patch"]) {
    if (a[k] !== b[k]) return a[k] > b[k];
  }
  return !!b.pre;
}

export function updateNotice(latest, current, kind = "js") {
  const how = kind === "python" ? "pip install -U poascan" : "npm i @poascan/sdk@latest";
  return `poascan sdk: new version ${latest} available (you have ${current}). Update: ${how}`;
}

function proc() {
  return typeof globalThis !== "undefined" ? globalThis["process"] : undefined;
}

export function envOf(env) {
  if (env) return env;
  const p = proc();
  return (p && p.env) || {};
}

/** Opt-out, CI, or a test runner: do not check. */
export function isUpdateCheckDisabled(env, updateCheck) {
  if (updateCheck === false) return true;
  const e = envOf(env);
  const flag = (k) => String(e[k] ?? "").trim().toLowerCase();
  if (TRUTHY.has(flag("POASCAN_NO_UPDATE_CHECK"))) return true;
  if (TRUTHY.has(flag("CI"))) return true;
  if (flag("NODE_ENV") === "test") return true;
  if (e.NODE_TEST_CONTEXT) return true;
  if (e.PYTEST_CURRENT_TEST) return true;
  return false;
}

const isBrowser = typeof window !== "undefined";

// Node entry (index.js) replaces these with a 24 h file cache. The browser keeps the no-op defaults.
let _readCache = async () => null;
let _writeCache = async () => {};

export function setUpdateCache(read, write) {
  _readCache = read;
  _writeCache = write;
}

export async function defaultReadCache(env) { return _readCache(env); }
export async function defaultWriteCache(entry, env) { return _writeCache(entry, env); }

async function readCapped(res, maxBytes) {
  const len = Number(res.headers?.get?.("Content-Length"));
  if (Number.isFinite(len) && len > maxBytes) throw new Error("too large");
  if (!res.body || typeof res.body.getReader !== "function") {
    const t = await res.text();
    if (new TextEncoder().encode(t).length > maxBytes) throw new Error("too large");
    return t;
  }
  const reader = res.body.getReader(), dec = new TextDecoder(), parts = [];
  let n = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    n += value.byteLength;
    if (n > maxBytes) { try { await reader.cancel(); } catch {} throw new Error("too large"); }
    parts.push(dec.decode(value, { stream: true }));
  }
  parts.push(dec.decode());
  return parts.join("");
}

/** One GET of /api/v1. Throws on anything unexpected; the caller swallows. */
export async function fetchLatestVersion({ fetch: f, timeoutMs = UPDATE_CHECK_TIMEOUT_MS, maxBytes = UPDATE_CHECK_MAX_BYTES, userAgent } = {}) {
  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const t = setTimeout(() => { try { ctrl?.abort(); } catch {} }, timeoutMs);
  try {
    const hd = { Accept: "application/json" };
    if (!isBrowser && userAgent) hd["User-Agent"] = userAgent;
    const res = await (f || globalThis.fetch)(UPDATE_CHECK_URL, { method: "GET", headers: hd, redirect: "error", signal: ctrl?.signal });
    const status = res.status;
    if (res.type === "opaqueredirect" || (status >= 300 && status < 400)) throw new Error("redirect");
    if (!res.ok) throw new Error("http");
    const text = await readCapped(res, maxBytes);
    const data = JSON.parse(text);
    const v = data?.sdk?.version;
    if (typeof v !== "string" || !parseSemver(v)) throw new Error("no version");
    return v;
  } finally {
    clearTimeout(t);
  }
}

function defaultPrint(line) {
  try {
    if (typeof console !== "undefined" && console.warn) console.warn(line);
    else if (typeof console !== "undefined") console.log(line);
  } catch {}
}

/**
 * Look up the advertised version (cache first, then the network) and print one line if it is newer.
 * Returns the advertised version when a notice was printed, otherwise null. Never throws.
 */
export async function checkForUpdate({
  fetch: f,
  env,
  now = Date.now,
  current,
  kind = "js",
  print = defaultPrint,
  readCache,
  writeCache,
  timeoutMs = UPDATE_CHECK_TIMEOUT_MS,
  userAgent,
} = {}) {
  try {
    const t = typeof now === "function" ? now() : now;
    const read = readCache || defaultReadCache;
    const write = writeCache || defaultWriteCache;
    let latest = null, fromCache = false;
    try {
      const cached = await read(env);
      if (cached && Number.isFinite(cached.checkedAt) && (t - cached.checkedAt) < UPDATE_CHECK_TTL_MS) {
        latest = cached.latest;
        fromCache = true;
      }
    } catch {}
    if (!fromCache) {
      latest = await fetchLatestVersion({ fetch: f, timeoutMs, userAgent });
      try { await write({ checkedAt: t, latest }, env); } catch {}
    }
    if (latest && isNewerRelease(latest, current)) {
      print(updateNotice(latest, current, kind));
      return latest;
    }
    return null;
  } catch {
    return null;
  }
}

let scheduled = false;

/** Fire and forget. No-ops when opted out, in CI or a test runner, or if a check already ran in this process start. */
export function scheduleUpdateCheck(opts = {}) {
  if (isUpdateCheckDisabled(opts.env, opts.updateCheck)) return null;
  if (scheduled) return null;
  scheduled = true;
  const p = checkForUpdate(opts).catch(() => null);
  return p;
}

export function resetUpdateCheck() { scheduled = false; }
