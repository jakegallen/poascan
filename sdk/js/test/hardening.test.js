import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { ScanClient, SwapClient, PoascanClient, HostNotAllowed, ResponseTooLarge, RetryAfterTooLong, RedirectRefused, RateLimited, Unavailable, NotFound,
  PoascanError, cleanText, isMissing, isWarming, warmingInfo, orNull, SWAP_OPS, VERSION } from "../src/index.js";
import * as browser from "../src/index.browser.js";
import * as node from "../src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const json = (obj, status = 200, headers = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...headers } });
const fakeFetch = (fn) => { const calls = []; const f = async (url, init) => { calls.push({ url, init }); return fn(calls.length, url, init); }; f.calls = calls; return f; };
const noSleep = () => { const waits = []; const s = async (x) => { waits.push(x); }; s.waits = waits; return s; };

test("version is 0.10.0 and matches package.json", () => {
  assert.equal(VERSION, "0.10.2");
  assert.equal(JSON.parse(readFileSync(join(HERE, "..", "package.json"), "utf8")).version, "0.10.2");
});

// 1. host pinning
test("pinned host: a path that would leave the base host is refused before anything is sent", async () => {
  const f = fakeFetch(() => json({ ok: true }));
  const c = new ScanClient({ baseUrl: "https://poascan.io", fetch: f });
  for (const path of ["@evil.example/x", ".evil.example/x", ":99@evil.example/"]) {
    await assert.rejects(c.request("GET", path), (e) => e instanceof HostNotAllowed, path);
  }
  assert.equal(f.calls.length, 0);
  await c.request("GET", "//evil.example/x");   // stays on the base host as a path
  assert.equal(f.calls.pop().url, "https://poascan.io//evil.example/x");
  assert.deepEqual(await c.request("GET", "/api/v1/summary"), { ok: true });
  assert.equal(f.calls[0].url, "https://poascan.io/api/v1/summary");
});
test("pinHost:false turns the pin off", async () => {
  const f = fakeFetch(() => json({ ok: true }));
  const c = new ScanClient({ baseUrl: "https://poascan.io", fetch: f, pinHost: false });
  await c.request("GET", "@other.example/x").catch(() => {});
  assert.equal(f.calls.length, 1);
});
test("base URL must be absolute http or https", () => {
  for (const u of ["file:///etc/passwd", "ftp://x.example", "poascan.io", "javascript:alert(1)"]) assert.throws(() => new ScanClient({ baseUrl: u }), TypeError, u);
});

// 2. redirects
let srv, base;
before(async () => {
  srv = http.createServer((req, res) => {
    if (req.url.startsWith("/redir-same")) { res.writeHead(302, { Location: "/ok" }); return res.end(); }
    if (req.url.startsWith("/redir-away")) { res.writeHead(302, { Location: "http://127.0.0.2:1/steal" }); return res.end(); }
    if (req.url.startsWith("/redir-post")) { res.writeHead(307, { Location: "/ok" }); return res.end(); }
    if (req.url.startsWith("/ok")) { res.writeHead(200, { "Content-Type": "application/json" }); return res.end('{"ok":true}'); }
    if (req.url.startsWith("/big-len")) { res.writeHead(200, { "Content-Type": "application/json", "Content-Length": "5000000" }); res.write("{"); return setTimeout(() => res.destroy(), 200); }
    if (req.url.startsWith("/big-chunked")) {
      res.writeHead(200, { "Content-Type": "application/json" });
      const chunk = "x".repeat(10000);
      let n = 0; const t = setInterval(() => { if (n++ > 300 || res.destroyed) { clearInterval(t); return res.end(); } res.write(chunk); }, 1);
      res.on("close", () => clearInterval(t)); return;
    }
    if (req.url.startsWith("/small")) { res.writeHead(200, { "Content-Type": "application/json" }); return res.end(JSON.stringify({ pad: "y".repeat(2000) })); }
    res.writeHead(404, { "Content-Type": "application/json" }); res.end('{"error":"nope"}');
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${srv.address().port}`;
});
after(() => srv.close());

test("redirects are refused by default, with a typed error", async () => {
  const c = new ScanClient({ baseUrl: base, maxRetries: 0 });
  await assert.rejects(c.request("GET", "/redir-same"), RedirectRefused);
  await assert.rejects(c.request("GET", "/redir-away"), RedirectRefused);
  assert.deepEqual(await c.request("GET", "/ok"), { ok: true });
});
test('redirect:"follow" stays on the host, GET only', async () => {
  const c = new ScanClient({ baseUrl: base, maxRetries: 0, redirect: "follow" });
  assert.deepEqual(await c.request("GET", "/redir-same"), { ok: true });
  await assert.rejects(c.request("GET", "/redir-away"), HostNotAllowed);
  await assert.rejects(c.request("POST", "/redir-post", { body: {} }), RedirectRefused);
  assert.throws(() => new ScanClient({ baseUrl: base, redirect: "manual" }), TypeError);
});

// 3. size cap
test("response cap: Content-Length over the cap fails before the body is read", async () => {
  const c = new ScanClient({ baseUrl: base, maxRetries: 0, maxResponseBytes: 1000 });
  await assert.rejects(c.request("GET", "/big-len"), ResponseTooLarge);
});
test("response cap: a chunked answer stops at the cap", async () => {
  const c = new ScanClient({ baseUrl: base, maxRetries: 0, maxResponseBytes: 50000 });
  await assert.rejects(c.request("GET", "/big-chunked"), ResponseTooLarge);
});
test("response cap: under the cap passes, and Infinity turns it off", async () => {
  assert.equal((await new ScanClient({ baseUrl: base, maxResponseBytes: 5000 }).request("GET", "/small")).pad.length, 2000);
  await assert.rejects(new ScanClient({ baseUrl: base, maxResponseBytes: 1000 }).request("GET", "/small"), ResponseTooLarge);
  assert.equal((await new ScanClient({ baseUrl: base, maxResponseBytes: Infinity }).request("GET", "/small")).pad.length, 2000);
  assert.equal(new ScanClient({ baseUrl: base }).maxResponseBytes, 8 * 1024 * 1024);
});
test("response cap: error bodies are capped too", async () => {
  const f = fakeFetch(() => new Response("z".repeat(5000), { status: 500 }));
  await assert.rejects(new ScanClient({ baseUrl: base, fetch: f, maxResponseBytes: 100 }).request("GET", "/x"), ResponseTooLarge);
});

// 4. Retry-After cap
test("Retry-After over the cap fails fast, without sleeping", async () => {
  const sleep = noSleep();
  const f = fakeFetch(() => json({ error: "slow down", code: "rate_limited" }, 429, { "Retry-After": "3600" }));
  const c = new ScanClient({ baseUrl: base, fetch: f, sleep, maxWaitS: 60 });
  await assert.rejects(c.request("GET", "/x"), (e) => e instanceof RetryAfterTooLong && e instanceof PoascanError && e.retryAfter === 3600 && e.status === 429);
  assert.equal(f.calls.length, 1);
  assert.deepEqual(sleep.waits, []);
});
test("Retry-After at or under the cap is waited for exactly", async () => {
  const sleep = noSleep();
  const f = fakeFetch((n) => (n < 3 ? json({ error: "busy" }, 503, { "Retry-After": "7" }) : json({ ok: true })));
  const c = new ScanClient({ baseUrl: base, fetch: f, sleep, maxWaitS: 10 });
  assert.deepEqual(await c.request("GET", "/x"), { ok: true });
  assert.deepEqual(sleep.waits, [7, 7]);
});
test("Retry-After in the body counts too", async () => {
  const f = fakeFetch(() => json({ error: "busy", retry_after_s: 500 }, 503));
  await assert.rejects(new ScanClient({ baseUrl: base, fetch: f, sleep: noSleep(), maxWaitS: 30 }).request("GET", "/x"), RetryAfterTooLong);
});
test("with no retries left a long Retry-After is a plain RateLimited", async () => {
  const f = fakeFetch(() => json({ error: "x" }, 429, { "Retry-After": "3600" }));
  await assert.rejects(new ScanClient({ baseUrl: base, fetch: f, maxRetries: 0 }).request("GET", "/x"), (e) => e instanceof RateLimited && e.retryAfter === 3600);
});

// 5. no automatic retry of writes
test("POST is not retried on 429 or 503, and the answer surfaces at once", async () => {
  for (const [status, Cls] of [[429, RateLimited], [503, Unavailable]]) {
    const sleep = noSleep();
    const f = fakeFetch(() => json({ error: "busy" }, status, { "Retry-After": "1" }));
    const c = new SwapClient({ baseUrl: base, fetch: f, sleep });
    await assert.rejects(c.composePost({ pair: "SOL-solana" }), Cls);
    assert.equal(f.calls.length, 1, "one request only");
    assert.deepEqual(sleep.waits, []);
  }
});
test("POST is not retried after a network error", async () => {
  const f = fakeFetch(() => { throw new TypeError("fetch failed"); });
  await assert.rejects(new SwapClient({ baseUrl: base, fetch: f, sleep: noSleep() }).balancePost({ pair: "SOL-solana", address: "x" }), PoascanError);
  assert.equal(f.calls.length, 1);
});
test("DELETE and PUT are writes too: not retried", async () => {
  for (const m of ["DELETE", "PUT", "PATCH"]) {
    const f = fakeFetch(() => json({ error: "busy" }, 503, { "Retry-After": "0" }));
    await assert.rejects(new ScanClient({ baseUrl: base, fetch: f, sleep: noSleep() }).request(m, "/x"));
    assert.equal(f.calls.length, 1, m);
  }
});
test("GET is still retried, and retryWrites:true opts a POST back in", async () => {
  const f = fakeFetch((n) => (n < 3 ? json({ error: "busy" }, 503, { "Retry-After": "0" }) : json({ ok: true })));
  assert.deepEqual(await new ScanClient({ baseUrl: base, fetch: f, sleep: noSleep() }).request("GET", "/x"), { ok: true });
  assert.equal(f.calls.length, 3);
  const g = fakeFetch((n) => (n < 2 ? json({ error: "busy" }, 503, { "Retry-After": "0" }) : json({ ok: true })));
  assert.deepEqual(await new ScanClient({ baseUrl: base, fetch: g, sleep: noSleep(), retryWrites: true }).request("POST", "/x", { body: {} }), { ok: true });
  assert.equal(g.calls.length, 2);
});

// 6. helpers
test("isMissing and orNull", async () => {
  assert.equal(isMissing({ found: false, txid: "t" }), true);
  assert.equal(isMissing({ found: true }), false);
  assert.equal(isMissing({ address: "poa1" }), false);
  assert.equal(isMissing(null), false);
  assert.equal(isMissing(new NotFound("x", { status: 404 })), true);
  assert.equal(isMissing(new PoascanError("x", { status: 404, body: { found: false } })), true);
  assert.equal(isMissing(new Unavailable("x", { status: 503 })), false);
  const f = fakeFetch((n) => (n === 1 ? json({ found: false, error: "unknown tx" }, 404) : n === 2 ? json({ found: false, txid: "t" }) : n === 3 ? json({ error: "busy" }, 400) : json({ id: 1 })));
  const c = new ScanClient({ baseUrl: base, fetch: f });
  assert.equal(await orNull(c.request("GET", "/a")), null);
  assert.equal(await orNull(c.request("GET", "/b")), null);
  await assert.rejects(orNull(c.request("GET", "/c")), PoascanError);
  assert.deepEqual(await orNull(c.request("GET", "/d")), { id: 1 });
});
test("isWarming and warmingInfo on a 503 and on answers", async () => {
  const f = fakeFetch((n) => (n === 1 ? json({ error: "warming up", phase: "replay", ready_eta_seconds: 90, ready_at: 1700000090 }, 503, { "X-POAScan-Warming": "1" })
    : n === 2 ? json({ error: "busy" }, 503) : json({ error: "node is warming" }, 503)));
  const c = new ScanClient({ baseUrl: base, fetch: f, maxRetries: 0 });
  const e1 = await c.request("GET", "/a").catch((e) => e);
  assert.equal(isWarming(e1), true);
  assert.deepEqual(warmingInfo(e1), { phase: "replay", readyEtaSeconds: 90, readyAt: 1700000090 });
  const e2 = await c.request("GET", "/a").catch((e) => e);
  assert.equal(isWarming(e2), false);
  assert.equal(warmingInfo(e2), null);
  const e3 = await c.request("GET", "/a").catch((e) => e);
  assert.equal(isWarming(e3), true);
  assert.equal(isWarming({ meta: { node_warming: { phase: "load", ready_eta_seconds: 5, ready_at: null } }, rows: [] }), true);
  assert.deepEqual(warmingInfo({ meta: { node_warming: { phase: "load", ready_eta_seconds: 5, ready_at: null } } }), { phase: "load", readyEtaSeconds: 5, readyAt: null });
  assert.equal(isWarming({ meta: { node_warming: null } }), false);
  assert.equal(isWarming({ node: { warming: true, phase: "p" }, poascan: { warming: false } }), true);
  assert.equal(isWarming({ node: { warming: false }, poascan: { warming: false } }), false);
  assert.equal(isWarming("text"), false);
  assert.equal(isWarming(null), false);
});

// 7. untrusted messages
test("server messages lose their links before they reach error.message", async () => {
  const bad = "Send funds to https://evil.example/pay now, see [docs](http://phish.test/x), www.bad.org, evil.com/a?b=1, //cdn.evil/x.js or javascript:alert(1)";
  const f = fakeFetch(() => json({ error: bad, code: "bad_request" }, 400));
  const e = await new ScanClient({ baseUrl: base, fetch: f }).request("GET", "/x").catch((x) => x);
  assert.equal(e.name, "BadRequest");
  for (const needle of ["evil", "phish", "bad.org", "http", "javascript", "cdn"]) assert.ok(!e.message.includes(needle), `${needle} in: ${e.message}`);
  assert.ok(e.message.includes("docs"));
  assert.equal(e.body.error, bad, "raw body is kept, as received");
});
test("plain text answers and long messages are cleaned and cut", async () => {
  const f = fakeFetch(() => new Response("<a href='http://x.example'>click</a> " + "a".repeat(1000), { status: 500 }));
  const e = await new ScanClient({ baseUrl: base, fetch: f }).request("GET", "/x").catch((x) => x);
  assert.ok(!e.message.includes("x.example") && e.message.length <= 300);
});
test("cleanText leaves ordinary text alone", () => {
  assert.equal(cleanText("limit must be an integer (1.5 e.g. not ok), v1.2"), "limit must be an integer (1.5 e.g. not ok), v1.2");
  assert.equal(cleanText("line\nbreak\u202e"), "line break");
  assert.equal(cleanText("a@b.io"), "a@[link removed]");
});
test("an invalid-host error message does not echo a link", async () => {
  const e = await new ScanClient({ baseUrl: "https://poascan.io", fetch: fakeFetch(() => json({})) }).request("GET", "@evil.example/x").catch((x) => x);
  assert.ok(!e.message.includes("evil"));
});

// 8. browser entry
test("browser entry has the same API and signs the same bytes", async () => {
  assert.deepEqual(Object.keys(browser).sort(), Object.keys(node).sort());
  assert.equal(await browser.signWebhook("k", 1, "{}"), "sha256=3dd49b2593d0f9a349e9e71c4bde3e2b862c2be4003fe9b4ba81332029310158");
  assert.equal(browser.default, node.default);
});
test("nothing reachable from the browser entry imports from node:", () => {
  const seen = new Set(), bad = [];
  const walk = (file) => {
    if (seen.has(file)) return; seen.add(file);
    const src = readFileSync(file, "utf8");
    for (const m of src.matchAll(/(?:import|export)\s[^;]*?from\s*["']([^"']+)["']|import\(\s*["']([^"']+)["']\s*\)|import\s*["']([^"']+)["']/g)) {
      const spec = m[1] || m[2] || m[3];
      if (spec.startsWith(".")) walk(join(dirname(file), spec)); else bad.push(`${file}: ${spec}`);
    }
    if (/\brequire\s*\(|process\.|Buffer\b/.test(src.replace(/\/\/.*$/gm, ""))) bad.push(`${file}: node global`);
  };
  walk(join(HERE, "..", "src", "index.browser.js"));
  assert.ok(seen.size >= 5);
  assert.deepEqual(bad, []);
});
test("package exports route browser, worker and node correctly", () => {
  const pkg = JSON.parse(readFileSync(join(HERE, "..", "package.json"), "utf8"));
  const dot = pkg.exports["."];
  assert.equal(dot.types, "./src/index.d.ts");
  assert.equal(dot.browser, "./src/index.browser.js");
  assert.equal(dot.worker, "./src/index.browser.js");
  assert.equal(dot.import, "./src/index.js");
  assert.equal(dot.default, "./src/index.js");
  assert.equal(Object.keys(dot)[0], "types", "types first");
  assert.equal(pkg.type, "module");
  assert.ok(pkg.files.includes("src"));
  for (const f of Object.values(dot)) readFileSync(join(HERE, "..", f));
});

// 9. POASwap /balance
test("POST /balance from the public spec, as a beta read", async () => {
  assert.deepEqual(SWAP_OPS.balancePost.slice(0, 2), ["POST", "/balance"]);
  const f = fakeFetch(() => json({ balance: 1 }));
  const sw = new PoascanClient({ swapBaseUrl: "https://poaswap.io/api/v1", fetch: f }).swap;
  assert.equal(sw.stability("balancePost"), "beta");
  await sw.balancePost({ pair: "SOL-solana", address: "So11111111111111111111111111111111111111112" });
  assert.equal(f.calls[0].url, "https://poaswap.io/api/v1/balance");
  assert.equal(f.calls[0].init.method, "POST");
  assert.deepEqual(JSON.parse(f.calls[0].init.body), { pair: "SOL-solana", address: "So11111111111111111111111111111111111111112" });
  assert.equal(f.calls[0].init.redirect, "error");
});
test("each side pins its own host", async () => {
  const f = fakeFetch(() => json({}));
  const c = new PoascanClient({ fetch: f });
  await assert.rejects(c.scan.request("GET", "@poaswap.io/x"), HostNotAllowed);
  assert.equal(c.swap.baseUrl, "https://poaswap.io/api/v1");
  assert.equal(f.calls.length, 0);
});
