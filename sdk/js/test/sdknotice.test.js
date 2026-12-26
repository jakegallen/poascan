// WS31 (swap v2 Round 11) item 3b, JS SDK: the poascan-sdk/<version> User-Agent, the version check that reads
// sdk_latest / sdk_min_supported from /api/v1/swaps/status and surfaces one upgrade_available line plus client data, and
// the typed SdkUpgradeRequired error on HTTP 426. No keys, no money. Mirrors tests/test_sdk_notice.py.
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { ScanClient, VERSION, sdkUserAgent, checkForUpdate, upgradeAvailableNotice, SdkUpgradeRequired, PoascanError } from "../src/index.js";

// ---- test 12: User-Agent ----
test("12: default UA prepends poascan-sdk/<version> before poascan-js/<version>", () => {
  const ua = sdkUserAgent(undefined, VERSION);
  assert.ok(ua.startsWith(`poascan-sdk/${VERSION} poascan-js/${VERSION}`), ua);
  assert.equal(VERSION, "0.10.3");
});
test("12: a custom UA is kept and the token is appended once", () => {
  assert.equal(sdkUserAgent("myapp/1.0", "0.10.0"), "myapp/1.0 poascan-sdk/0.10.0");
});
test("12: an existing poascan-sdk token is not duplicated", () => {
  assert.equal(sdkUserAgent("x poascan-sdk/0.9.0", "0.10.0"), "x poascan-sdk/0.9.0");
});
test("12: the client's default UA carries the sdk token; a custom UA keeps it appended", () => {
  assert.ok(new ScanClient({ baseUrl: "https://poascan.io" }).userAgent.includes(`poascan-sdk/${VERSION}`));
  assert.equal(new ScanClient({ baseUrl: "https://poascan.io", userAgent: "myapp/1.0" }).userAgent, `myapp/1.0 poascan-sdk/${VERSION}`);
});
test("12: a lowercase user-agent override is sent once as the capitalized User-Agent (not twice)", async () => {
  let seen = null;
  const fetch = async (_url, opts) => { seen = opts.headers; return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => "{}" }; };
  const c = new ScanClient({ baseUrl: "https://poascan.io", fetch, updateCheck: false });
  await c.request("GET", "/api/v1/swaps", { headers: { "user-agent": "curl/8.0" } });
  assert.equal(seen["User-Agent"], `curl/8.0 poascan-sdk/${VERSION}`);
  assert.ok(!("user-agent" in seen), "the lowercase user-agent key is dropped, so it is not sent twice");
});
test("12: an explicit User-Agent wins over a lowercase user-agent when both are given", async () => {
  let seen = null;
  const fetch = async (_url, opts) => { seen = opts.headers; return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => "{}" }; };
  const c = new ScanClient({ baseUrl: "https://poascan.io", fetch, updateCheck: false });
  await c.request("GET", "/api/v1/swaps", { headers: { "User-Agent": "cap/1.0", "user-agent": "low/1.0" } });
  assert.equal(seen["User-Agent"], `cap/1.0 poascan-sdk/${VERSION}`);
  assert.ok(!("user-agent" in seen), "the lowercase key is dropped");
});
test("12: a mixed-case USER-AGENT override still collapses to one User-Agent with the token", async () => {
  let seen = null;
  const fetch = async (_url, opts) => { seen = opts.headers; return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => "{}" }; };
  const c = new ScanClient({ baseUrl: "https://poascan.io", fetch, updateCheck: false });
  await c.request("GET", "/api/v1/swaps", { headers: { "USER-AGENT": "curl/8.0" } });
  assert.equal(seen["User-Agent"], `curl/8.0 poascan-sdk/${VERSION}`);
  assert.ok(!("USER-AGENT" in seen), "the uppercase key is dropped, so it is not sent twice");
});

// ---- test 13: version check reads sdk_latest from /api/v1/swaps/status ----
function memCache() {
  let v = null;
  return { read: async () => v, write: async (e) => { v = e; } };
}
function statusFetch(body, counter) {
  return async (url) => {
    if (counter) counter.n++;
    if (String(url).endsWith("/api/v1/swaps/status")) {
      return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => JSON.stringify(body) };
    }
    return { ok: false, status: 404, type: "basic", headers: { get: () => null }, text: async () => "{}" };
  };
}
test("13: an outdated version yields one upgrade_available line with the exact command and client data", async () => {
  const lines = []; let captured = null;
  const r = await checkForUpdate({ base: "https://poascan.io", current: "0.9.4", kind: "js",
    fetch: statusFetch({ sdk_latest: "0.10.0", sdk_min_supported: "0.9.4" }),
    print: (l) => lines.push(l), onNotice: (n) => { captured = n; }, readCache: async () => null, writeCache: async () => {}, env: {} });
  assert.equal(r, "0.10.0");
  assert.equal(lines.length, 1);
  assert.equal(lines[0], "poascan sdk: 0.10.0 available (you have 0.9.4). Update: npm install @poascan/sdk@latest");
  assert.equal(lines[0], upgradeAvailableNotice("0.10.0", "0.9.4", "js"));
  assert.ok(captured && captured.latest === "0.10.0" && captured.minSupported === "0.9.4" && captured.notice === lines[0]);
});
test("13: a current version yields no line", async () => {
  const lines = [];
  const r = await checkForUpdate({ base: "https://poascan.io", current: "0.10.0", kind: "js",
    fetch: statusFetch({ sdk_latest: "0.10.0", sdk_min_supported: "0.9.4" }),
    print: (l) => lines.push(l), readCache: async () => null, writeCache: async () => {}, env: {} });
  assert.equal(r, null);
  assert.deepEqual(lines, []);
});
test("13: at most once per 24 h (second call reads the cache, no second fetch)", async () => {
  const cache = memCache(); const counter = { n: 0 }; const t0 = 1_000_000;
  const opts = { base: "https://poascan.io", current: "0.9.4", kind: "js",
    fetch: statusFetch({ sdk_latest: "0.10.0", sdk_min_supported: "0.9.4" }, counter),
    print: () => {}, readCache: cache.read, writeCache: cache.write, env: {} };
  await checkForUpdate({ ...opts, now: () => t0 });
  await checkForUpdate({ ...opts, now: () => t0 + 60_000 });
  assert.equal(counter.n, 1);
});
test("13: a network failure yields no line and does not throw", async () => {
  const lines = [];
  const r = await checkForUpdate({ base: "https://poascan.io", current: "0.9.4",
    fetch: async () => { throw new Error("offline"); }, print: (l) => lines.push(l), readCache: async () => null, writeCache: async () => {}, env: {} });
  assert.equal(r, null);
  assert.deepEqual(lines, []);
});
test("13: falls back to /api/v1 sdk.version when swaps/status lacks the fields", async () => {
  const lines = [];
  const fetchFb = async (url) => {
    if (String(url).endsWith("/api/v1/swaps/status")) return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => JSON.stringify({ state: "available" }) };
    if (String(url).endsWith("/api/v1")) return { ok: true, status: 200, type: "basic", headers: { get: () => null }, text: async () => JSON.stringify({ sdk: { version: "0.10.0" } }) };
    return { ok: false, status: 404, type: "basic", headers: { get: () => null }, text: async () => "{}" };
  };
  const r = await checkForUpdate({ base: "https://poascan.io", current: "0.9.4", fetch: fetchFb, print: (l) => lines.push(l), readCache: async () => null, writeCache: async () => {}, env: {} });
  assert.equal(r, "0.10.0");
  assert.equal(lines.length, 1);
});

// ---- test 14: HTTP 426 -> SdkUpgradeRequired, no retry ----
let srv, base, hits;
before(async () => {
  hits = { n: 0 };
  srv = http.createServer((req, res) => {
    hits.n++;
    res.writeHead(426, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({ error: "upgrade required", code: "sdk_upgrade_required", min_supported: "0.9.4", latest: "0.10.0",
      upgrade: { npm: "npm install @poascan/sdk@latest", pip: "pip install -U poascan" } }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${srv.address().port}`;
});
after(() => srv.close());

test("14: a 426 maps to SdkUpgradeRequired with latest, minSupported and upgrade, and is not retried", async () => {
  const c = new ScanClient({ baseUrl: base, maxRetries: 3, sleep: async () => {} });
  hits.n = 0;
  await assert.rejects(c.request("GET", "/api/v1/swaps"), (e) => {
    assert.ok(e instanceof SdkUpgradeRequired, "is SdkUpgradeRequired");
    assert.ok(e instanceof PoascanError, "extends PoascanError");
    assert.equal(e.status, 426);
    assert.equal(e.code, "sdk_upgrade_required");
    assert.equal(e.latest, "0.10.0");
    assert.equal(e.minSupported, "0.9.4");
    assert.equal(e.upgrade.npm, "npm install @poascan/sdk@latest");
    return true;
  });
  assert.equal(hits.n, 1);   // a 426 is never retried
});
