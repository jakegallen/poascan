import { test } from "node:test";
import assert from "node:assert/strict";
import { parseSemver, isNewerRelease, updateNotice, isUpdateCheckDisabled, checkForUpdate, scheduleUpdateCheck, resetUpdateCheck, VERSION } from "../src/index.js";
import * as browser from "../src/index.browser.js";

const json = (obj, status = 200, headers = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...headers } });
const mem = () => { const s = { file: null }; return {
  read: async () => s.file, write: async (e) => { s.file = { ...e }; }, s,
}; };

test("isNewerRelease is semver and never treats a pre-release or older tag as newer", () => {
  assert.equal(isNewerRelease("0.4.2", "0.4.1"), true);
  assert.equal(isNewerRelease("0.5.0", "0.4.9"), true);
  assert.equal(isNewerRelease("1.0.0", "0.9.9"), true);
  assert.equal(isNewerRelease("0.4.1", "0.4.1"), false);
  assert.equal(isNewerRelease("0.4.0", "0.4.1"), false);
  assert.equal(isNewerRelease("0.4.2-beta", "0.4.1"), false);
  assert.equal(isNewerRelease("0.4.2-rc.1", "0.4.1"), false);
  assert.equal(isNewerRelease("0.4.1-beta.2", "0.4.1-beta.1"), false);
  assert.equal(isNewerRelease("0.4.1", "0.4.1-beta.1"), true);
  assert.equal(isNewerRelease("latest", "0.4.1"), false);
  assert.equal(isNewerRelease("", "0.4.1"), false);
  assert.equal(isNewerRelease("1", "0.4.1"), false);
  assert.equal(parseSemver("0.4.1+build").patch, 1);
  assert.equal(browser.isNewerRelease("0.9.0", "0.4.1"), true);
});

test("updateNotice names the package install line", () => {
  assert.equal(updateNotice("0.5.0", "0.4.1"), "poascan sdk: new version 0.5.0 available (you have 0.4.1). Update: npm i @poascan/sdk@latest");
  assert.equal(updateNotice("0.5.0", "0.4.1", "python"), "poascan sdk: new version 0.5.0 available (you have 0.4.1). Update: pip install -U poascan");
});

test("opt-out, CI and test runners disable the check", () => {
  assert.equal(isUpdateCheckDisabled({}, false), true);
  assert.equal(isUpdateCheckDisabled({ POASCAN_NO_UPDATE_CHECK: "1" }, true), true);
  assert.equal(isUpdateCheckDisabled({ POASCAN_NO_UPDATE_CHECK: "yes" }, true), true);
  assert.equal(isUpdateCheckDisabled({ CI: "true" }, true), true);
  assert.equal(isUpdateCheckDisabled({ NODE_ENV: "test" }, true), true);
  assert.equal(isUpdateCheckDisabled({ NODE_TEST_CONTEXT: "1" }, true), true);
  assert.equal(isUpdateCheckDisabled({ PYTEST_CURRENT_TEST: "t" }, true), true);
  assert.equal(isUpdateCheckDisabled({ CI: "0", NODE_ENV: "production" }, true), false);
});

test("checkForUpdate prints once for a newer stable version and stays quiet when current, older or pre-release", async () => {
  const lines = [];
  const printed = [];
  const fetchOf = (body, status = 200) => async (url, init) => {
    printed.push({ url, init });
    assert.equal(url, "https://poascan.io/api/v1");
    assert.equal(init.redirect, "error");
    return json(body, status);
  };
  const c = mem();
  const r = await checkForUpdate({ current: "0.4.1", kind: "js", fetch: fetchOf({ sdk: { version: "0.5.0" } }), print: (l) => lines.push(l), readCache: c.read, writeCache: c.write, env: {} });
  assert.equal(r, "0.5.0");
  assert.equal(lines[0], updateNotice("0.5.0", "0.4.1"));
  assert.equal(printed.length, 1);

  const quiet = async (current, version) => {
    const out = [];
    const calls = [];
    const cache = mem();
    const got = await checkForUpdate({ current, fetch: async (u, i) => { calls.push(1); return json({ sdk: { version } }); }, print: (l) => out.push(l), readCache: cache.read, writeCache: cache.write, env: {} });
    assert.equal(got, null);
    assert.deepEqual(out, []);
  };
  await quiet("0.4.1", "0.4.1");
  await quiet("0.4.1", "0.4.0");
  await quiet("0.4.1", "0.4.2-beta");
  await quiet("0.4.1", "not-a-version");
});

test("a fresh cache is used and skips the network; a stale cache refetches", async () => {
  let n = 0;
  const fetch = async () => { n++; return json({ sdk: { version: "0.9.0" } }); };
  const c = mem();
  const t0 = 1_700_000_000_000;
  const lines = [];
  await checkForUpdate({ current: "0.4.1", fetch, now: t0, print: (l) => lines.push(l), readCache: c.read, writeCache: c.write, env: {} });
  assert.equal(n, 1);
  await checkForUpdate({ current: "0.4.1", fetch, now: t0 + 60_000, print: (l) => lines.push(l), readCache: c.read, writeCache: c.write, env: {} });
  assert.equal(n, 1);
  assert.equal(lines.length, 2);
  await checkForUpdate({ current: "0.4.1", fetch, now: t0 + 25 * 60 * 60 * 1000, print: (l) => lines.push(l), readCache: c.read, writeCache: c.write, env: {} });
  assert.equal(n, 2);
});

test("failures (redirect, 503, oversize, network) stay silent and do not throw", async () => {
  const cases = [
    async () => json({ sdk: { version: "0.9.0" } }, 302, { Location: "https://evil.example/" }),
    async () => json({ error: "busy" }, 503, { "Retry-After": "3600" }),
    async () => new Response("x".repeat(300_000), { status: 200, headers: { "Content-Type": "application/json", "Content-Length": "300000" } }),
    async () => { throw new Error("network"); },
  ];
  for (const fn of cases) {
    const out = [];
    const cache = mem();
    const got = await checkForUpdate({ current: "0.4.1", fetch: fn, print: (l) => out.push(l), readCache: cache.read, writeCache: cache.write, env: {} });
    assert.equal(got, null);
    assert.deepEqual(out, []);
  }
});

test("scheduleUpdateCheck runs at most once per process and respects opt-out", async () => {
  resetUpdateCheck();
  const calls = [];
  const fetch = async () => { calls.push(1); return json({ sdk: { version: "0.4.1" } }); };
  const cache = mem();
  const a = scheduleUpdateCheck({ current: VERSION, updateCheck: false, fetch, readCache: cache.read, writeCache: cache.write, env: {} });
  assert.equal(a, null);
  const b = scheduleUpdateCheck({ current: VERSION, fetch, readCache: cache.read, writeCache: cache.write, env: { CI: "true" } });
  assert.equal(b, null);
  const p = scheduleUpdateCheck({ current: VERSION, fetch, readCache: cache.read, writeCache: cache.write, env: { NODE_ENV: "production", CI: "" } });
  assert.ok(p);
  await p;
  const p2 = scheduleUpdateCheck({ current: VERSION, fetch, readCache: cache.read, writeCache: cache.write, env: { NODE_ENV: "production", CI: "" } });
  assert.equal(p2, null);
  assert.equal(calls.length, 1);
  resetUpdateCheck();
});

test("Node file cache under XDG_CACHE_HOME is used for 24 hours", async () => {
  const { mkdtemp, readFile, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { nodeReadCache, nodeWriteCache, updateCachePath } = await import("../src/update-cache.js");
  const dir = await mkdtemp(join(tmpdir(), "poascan-uc-"));
  const env = { XDG_CACHE_HOME: dir };
  let n = 0;
  const fetch = async () => { n++; return json({ sdk: { version: "0.9.0" } }); };
  const lines = [];
  const t0 = 1_700_000_000_000;
  await checkForUpdate({ current: "0.4.1", fetch, now: t0, print: (l) => lines.push(l), readCache: nodeReadCache, writeCache: nodeWriteCache, env });
  const raw = JSON.parse(await readFile(updateCachePath(env), "utf8"));
  assert.equal(raw.latest, "0.9.0");
  await checkForUpdate({ current: "0.4.1", fetch, now: t0 + 60_000, print: (l) => lines.push(l), readCache: nodeReadCache, writeCache: nodeWriteCache, env });
  assert.equal(n, 1);
  assert.equal(lines.length, 2);
  await rm(dir, { recursive: true, force: true });
});
