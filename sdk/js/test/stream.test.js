import { test } from "node:test";
import assert from "node:assert/strict";
import { SwapClient, ScanClient, PoascanClient, HostNotAllowed, ResponseTooLarge, RedirectRefused, RetryAfterTooLong, NotFound, Unauthorized, PoascanError,
  FillTimeout, judgeFill, parseSse, STREAMS, SWAP_OPS } from "../src/index.js";
import * as browser from "../src/index.browser.js";

const ID = "ab".repeat(32);
const enc = new TextEncoder();
const sse = (chunks, { status = 200, headers = {}, hang = false, signal } = {}) => {
  let i = 0;
  const body = new ReadableStream({
    pull(c) {
      if (i < chunks.length) { c.enqueue(enc.encode(chunks[i++])); return; }
      if (hang) return new Promise((res) => { signal?.addEventListener("abort", () => { try { c.close(); } catch {} res(); }); });
      c.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": "text/event-stream", ...headers } });
};
const json = (obj, status = 200, headers = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...headers } });
const fakeFetch = (fn) => { const calls = []; const f = async (url, init) => { calls.push({ url, init }); return fn(calls.length, url, init); }; f.calls = calls; return f; };
const sleeper = () => { const waits = []; const s = async (x) => { waits.push(x); }; s.waits = waits; return s; };
const swap = (fn, o = {}) => new SwapClient({ fetch: fn, sleep: sleeper(), ...o });
const collect = async (it, n = Infinity) => { const out = []; for await (const e of it) { out.push(e); if (out.length >= n) break; } return out; };

test("parseSse handles ids, multi-line data, comments, CRLF and split chunks", async () => {
  const body = new ReadableStream({ start(c) { for (const p of [": hi\r\nid: 7\r\nev", "ent: fill\r\ndata: {\"a\":", "1}\r\ndata: x\r\n\r\n", "data: y\n\n"]) c.enqueue(enc.encode(p)); c.close(); } });
  const out = await collect(parseSse(body));
  assert.deepEqual(out.map((e) => [e.event, e.id, e.data]), [["fill", "7", '{"a":1}\nx'], ["message", "7", "y"]]);
});

test("stream: names, query, headers and parsed JSON; heartbeats hidden by default", async () => {
  const f = fakeFetch(() => sse(["retry: 5000\n\nid: 3\nevent: snapshot\ndata: {\"v\":3}\n\n", "event: hb\ndata: {}\n\n", "event: fill\ndata: {\"x\":1}\n\n"]));
  const c = swap(f, { baseUrl: "https://poaswap.io/api/v1" });
  const evs = await collect(c.stream("fills", { pair: "SOL-solana", maxReconnects: 0 }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["snapshot", "fill"]);
  assert.deepEqual(evs[0].data, { v: 3 });
  assert.equal(evs[0].id, "3");
  assert.equal(f.calls[0].url, "https://poaswap.io/api/v1/fills/stream?pair=SOL-solana");
  assert.equal(f.calls[0].init.method, "GET");
  assert.equal(f.calls[0].init.redirect, "error");
  assert.equal(f.calls[0].init.headers.Accept, "text/event-stream");
});

test("stream: unknown name, track without offer and secrets in the query are refused; there is no write path", async () => {
  const c = swap(fakeFetch(() => sse([])));
  assert.throws(() => c.stream("nope"), TypeError);
  assert.throws(() => c.stream("track"), TypeError);
  assert.throws(() => c.stream("agent"), TypeError);
  assert.throws(() => c.stream("agent", { page: "tok" }), TypeError);
  await assert.rejects(collect(c.stream("book", { query: { token: "x" } })), TypeError);
  assert.deepEqual(Object.keys(STREAMS).sort(), ["agent", "book", "fills", "track"]);
});

test("stream: reconnects with exponential backoff, jitter and a cap, and resumes with Last-Event-ID", async () => {
  const sl = sleeper(), delays = [];
  const f = fakeFetch((n) => n <= 4 ? sse(n === 1 ? ["id: 9\nevent: a\ndata: 1\n\n"] : []) : sse(["event: z\ndata: 2\n\n"]));
  const c = swap(f, { sleep: sl });
  const evs = await collect(c.stream("book", { baseBackoffMs: 1000, maxBackoffMs: 3000, random: () => 1, onReconnect: (i) => delays.push(i.delayMs) }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["a", "z"]);
  // first reconnect after a message resets to attempt 1; then 2 empty connections double, then the cap
  assert.deepEqual(delays, [1000, 2000, 3000, 3000]);
  assert.deepEqual(sl.waits, [1, 2, 3, 3]);
  assert.equal(f.calls[1].init.headers["Last-Event-ID"], "9");
  assert.equal(f.calls[0].init.headers["Last-Event-ID"], undefined);
});

test("stream: jitter keeps the delay between half and all of the step", async () => {
  const d = [];
  const f = fakeFetch((n) => n < 3 ? sse([]) : sse(["event: a\ndata: 1\n\n"]));
  await collect(swap(f).stream("book", { random: () => 0, onReconnect: (i) => d.push(i.delayMs) }), 1);
  assert.deepEqual(d, [500, 1000]);
});

test("stream: maxReconnects gives up with an error", async () => {
  const c = swap(fakeFetch(() => sse([])));
  await assert.rejects(collect(c.stream("book", { maxReconnects: 2 })), /maxReconnects/);
});

test("stream: a message over maxMessageBytes throws ResponseTooLarge and does not reconnect", async () => {
  const f = fakeFetch(() => sse(["event: big\ndata: " + "x".repeat(5000) + "\n\n"]));
  await assert.rejects(collect(swap(f).stream("book", { maxMessageBytes: 1000 })), ResponseTooLarge);
  assert.equal(f.calls.length, 1);
  const f2 = fakeFetch(() => sse(["data: " + "x".repeat(5000)]));   // no newline yet, still too big
  await assert.rejects(collect(swap(f2).stream("book", { maxMessageBytes: 1000 })), ResponseTooLarge);
});

test("stream: a redirect is refused, off-host is refused, HTTP 4xx throws, 429 with a long Retry-After fails fast", async () => {
  await assert.rejects(collect(swap(fakeFetch(() => new Response(null, { status: 302, headers: { Location: "https://evil.example/" } }))).stream("book")), RedirectRefused);
  await assert.rejects(collect(swap(async () => { throw new TypeError("fetch failed", { cause: new Error("unexpected redirect") }); }).stream("book")), RedirectRefused);
  await assert.rejects(collect(swap(fakeFetch(() => json({ error: "no" }, 400))).stream("book")), (e) => e.status === 400);
  await assert.rejects(collect(swap(fakeFetch(() => json({ error: "slow" }, 429, { "Retry-After": "900" }))).stream("book")), RetryAfterTooLong);
  // a client pinned to one host never reaches another: the stream path is built from the base URL only
  const f = fakeFetch(() => sse(["event: a\ndata: 1\n\n"]));
  await collect(new SwapClient({ baseUrl: "https://poaswap.io/api/v1", fetch: f }).stream("book"), 1);
  assert.ok(f.calls.every((x) => x.url.startsWith("https://poaswap.io/api/v1/")));
});

test("stream: a 429 with a short Retry-After waits at least that long, then reconnects", async () => {
  const sl = sleeper(), d = [];
  const f = fakeFetch((n) => n === 1 ? json({ error: "slow" }, 429, { "Retry-After": "7" }) : sse(["event: a\ndata: 1\n\n"]));
  const evs = await collect(swap(f, { sleep: sl }).stream("book", { random: () => 0, onReconnect: (i) => d.push(i.delayMs) }), 1);
  assert.equal(evs.length, 1);
  assert.deepEqual(d, [7000]);
});

test("stream: a body that is not an event stream is refused", async () => {
  await assert.rejects(collect(swap(fakeFetch(() => json({ ok: 1 }))).stream("book")), /event stream/);
});

test("stream: abort stops it, and break closes the connection", async () => {
  const ac = new AbortController();
  const f = fakeFetch((n, u, init) => sse(["event: a\ndata: 1\n\n"], { hang: true, signal: init.signal }));
  const it = swap(f).stream("book", { signal: ac.signal })[Symbol.asyncIterator]();
  assert.equal((await it.next()).value.event, "a");
  const pending = it.next();
  ac.abort();
  await assert.rejects(pending, (e) => e.name === "AbortError");
  // a pre-aborted signal never connects
  const f2 = fakeFetch(() => sse([]));
  const ac2 = new AbortController(); ac2.abort();
  await assert.rejects(collect(swap(f2).stream("book", { signal: ac2.signal })), (e) => e.name === "AbortError");
  assert.equal(f2.calls.length, 0);
  // break from for-await aborts the fetch signal
  let sig;
  const f3 = fakeFetch((n, u, init) => { sig = init.signal; return sse(["event: a\ndata: 1\n\n", "event: b\ndata: 2\n\n"], { hang: true, signal: init.signal }); });
  await collect(swap(f3).stream("book"), 1);
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(sig.aborted, true);
});

test("stream: idle connection is dropped and reopened", async () => {
  const f = fakeFetch((n, u, init) => n === 1 ? sse([], { hang: true, signal: init.signal }) : sse(["event: a\ndata: 1\n\n"]));
  const evs = await collect(swap(f).stream("book", { idleTimeoutMs: 20 }), 1);
  assert.equal(evs[0].event, "a");
  assert.equal(f.calls.length, 2);
});

test("stream: track stops at a terminal stage or an end event", async () => {
  const f = fakeFetch(() => sse(["event: stage\ndata: {\"stage\":\"open\",\"terminal\":false}\n\n", "event: stage\ndata: {\"stage\":\"filled\",\"terminal\":true}\n\n", "event: stage\ndata: {\"never\":1}\n\n"]));
  const evs = await collect(swap(f).stream("track", { offer: ID }));
  assert.equal(evs.length, 2);
  assert.match(f.calls[0].url, /\/track\/stream\?offer=ab/);
  const f2 = fakeFetch(() => sse(["event: end\ndata: {}\n\n"]));
  assert.equal((await collect(swap(f2).stream("fills"))).length, 1);
  assert.equal(f2.calls.length, 1);
});

test("browser entry exposes the same stream and watchFill", () => {
  assert.equal(typeof browser.SwapClient.prototype.stream, "function");
  assert.equal(typeof browser.SwapClient.prototype.watchFill, "function");
  assert.equal(typeof browser.judgeFill, "function");
});

// ---- fill watcher
const W = (o) => ({ watch: { offer_id: ID, state_key: "k1", ...o } });
const pay = (state) => ({ payout: { state } });

test("judgeFill: only filled plus payout verified is done", () => {
  assert.equal(judgeFill({ ...W({ stage: "filled", filled: true }), ...pay("verified") }).done, true);
  assert.equal(judgeFill({ ...W({ stage: "filled", filled: true }), ...pay("unknown") }).done, false);
  assert.equal(judgeFill({ ...W({ stage: "filled", filled: true }), ...pay("unverified") }).outcome, "waiting");
  assert.equal(judgeFill(W({ stage: "filled", filled: true })).done, false);                  // no payout reported
  assert.equal(judgeFill({ ...W({ stage: "offered", filled: false }), ...pay("verified") }).done, false);   // address verified on an open offer is not a fill
  assert.equal(judgeFill(W({ stage: "expired", filled: false })).outcome, "expired");
  assert.equal(judgeFill(W({ stage: "cancelled" })).outcome, "failed");
  assert.equal(judgeFill({ watch: { stage: "filled", filled: true, payout: { state: "verified" } } }).done, true);
  assert.equal(judgeFill(null).outcome, "waiting");
});

const clock = () => { let t = 0; const now = () => t; const sleep = async (s) => { t += s * 1000; }; return { now, sleep }; };
const watchClient = (fn, clk, o = {}) => new SwapClient({ fetch: fakeFetch(fn), sleep: clk.sleep, ...o });

test("watchFill: polls until verified, long-polls with since, spaced at least minIntervalS", async () => {
  const clk = clock(), starts = [];
  const c = watchClient((n, url) => {
    starts.push(clk.now());
    const u = new URL(url);
    assert.equal(u.pathname, "/api/v1/watch/" + ID);
    if (n === 1) return json({ ...W({ stage: "offered", filled: false }) });
    if (n === 2) { assert.equal(u.searchParams.get("since"), "k1"); assert.equal(u.searchParams.get("wait"), "20"); return json({ ...W({ stage: "filled", filled: true, state_key: "k2" }), ...pay("unknown") }); }
    return json({ ...W({ stage: "filled", filled: true, state_key: "k3" }), ...pay("verified") });
  }, clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now, random: () => 0 });
  assert.equal(r.done, true); assert.equal(r.outcome, "verified");
  for (let i = 1; i < starts.length; i++) assert.ok(starts[i] - starts[i - 1] >= 3000, `gap ${starts[i] - starts[i - 1]}`);
});

test("watchFill: payout unknown after the fill never counts, and the timeout says not done", async () => {
  const clk = clock();
  const c = watchClient(() => json({ ...W({ stage: "filled", filled: true }), ...pay("unknown") }), clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now, timeoutMs: 60000, random: () => 0 });
  assert.equal(r.done, false); assert.equal(r.outcome, "timeout"); assert.equal(r.filled, true); assert.equal(r.payoutState, "unknown");
  assert.match(r.reason, /not done/); assert.match(r.reason, /unknown/);
  await assert.rejects(c.watchFill(ID, { useStream: false, now: clk.now, timeoutMs: 20000, throwOnTimeout: true }), (e) => e instanceof FillTimeout && e.result.done === false);
});

test("watchFill: polling stays gentle: at most one request per 3 s over the whole wait", async () => {
  const clk = clock(); let n = 0;
  const c = watchClient(() => { n++; return json(W({ stage: "offered", filled: false })); }, clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now, timeoutMs: 60000, random: () => 0 });
  assert.equal(r.outcome, "timeout");
  assert.ok(n <= 21, `requests ${n}`);
});

test("watchFill: failed states end it at once; 404 not yet seen keeps waiting; errors back off", async () => {
  const clk = clock();
  const c = watchClient(() => json(W({ stage: "cancelled", filled: false })), clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now });
  assert.equal(r.outcome, "failed"); assert.equal(r.done, false);
  const clk2 = clock(), starts = [];
  const c2 = watchClient((n) => { starts.push(clk2.now()); return n === 1 ? json({ found: false, error: "nope" }, 404) : n <= 3 ? json({ error: "busy" }, 503, { "Retry-After": "1" }) : json({ ...W({ stage: "filled", filled: true }), ...pay("verified") }); }, clk2, { maxRetries: 0 });
  const r2 = await c2.watchFill(ID, { useStream: false, now: clk2.now, random: () => 1 });
  assert.equal(r2.done, true);
  const gaps = starts.slice(1).map((t, i) => t - starts[i]);
  assert.ok(gaps[2] > gaps[1] && gaps[1] >= 3000, JSON.stringify(gaps));
});

test("watchFill: a 400 is a real error, and a bad id is refused before any request", async () => {
  const clk = clock(); const f = fakeFetch(() => json({ error: "bad" }, 400));
  const c = new SwapClient({ fetch: f, sleep: clk.sleep });
  await assert.rejects(c.watchFill(ID, { useStream: false, now: clk.now }), (e) => e.status === 400);
  await assert.rejects(c.watchFill("../x", { now: clk.now }), TypeError);
  assert.equal(f.calls.length, 1);
});

test("watchFill: stream first, one watch read per stage event, ends verified", async () => {
  const clk = clock(); const urls = [];
  const c = new SwapClient({ sleep: clk.sleep, fetch: fakeFetch((n, url) => {
    urls.push(new URL(url).pathname);
    if (url.includes("/track/stream")) return sse(["event: stage\ndata: {\"stage\":\"open\",\"terminal\":false}\n\n", "event: stage\ndata: {\"stage\":\"filled\",\"terminal\":true}\n\n"]);
    return json(urls.filter((u) => u.includes("/watch/")).length < 3 ? W({ stage: "offered", filled: false }) : { ...W({ stage: "filled", filled: true }), ...pay("verified") });
  }) });
  const r = await c.watchFill(ID, { now: clk.now, random: () => 0 });
  assert.equal(r.done, true);
  assert.ok(urls.some((u) => u.endsWith("/track/stream")));
});

test("watchFill: falls back to polling when the stream is unavailable", async () => {
  const clk = clock();
  const c = new SwapClient({ sleep: clk.sleep, fetch: fakeFetch((n, url) => {
    if (url.includes("/track/stream")) return json({ error: "too many streams" }, 429, { "Retry-After": "600" });
    return json({ ...W({ stage: "filled", filled: true }), ...pay("verified") }, 200);
  }) });
  // first read already verifies, so make the first read not done
  let reads = 0;
  const c2 = new SwapClient({ sleep: clk.sleep, fetch: fakeFetch((n, url) => url.includes("/track/stream") ? json({ error: "x" }, 429, { "Retry-After": "600" })
    : json(++reads < 2 ? W({ stage: "offered", filled: false }) : { ...W({ stage: "filled", filled: true }), ...pay("verified") })) });
  assert.equal((await c2.watchFill(ID, { now: clk.now, random: () => 0 })).done, true);
  assert.equal((await c.watchFill(ID, { now: clk.now })).done, true);
});

test("watchFill: abort rejects", async () => {
  const ac = new AbortController(); ac.abort();
  await assert.rejects(swap(fakeFetch(() => json({}))).watchFill(ID, { signal: ac.signal }), (e) => e.name === "AbortError");
});

test("SDK stays read only: no stream or watcher request uses a body or a method other than GET", async () => {
  const clk = clock(); const f = fakeFetch((n, url) => /\/stream/.test(url) ? sse(["event: end\ndata: {}\n\n"]) : json(W({ stage: "offered", filled: false })));
  const c = new SwapClient({ fetch: f, sleep: clk.sleep });
  await c.watchFill(ID, { now: clk.now, timeoutMs: 8000, random: () => 0 });
  await collect(c.stream("book"), 0);
  for (const { init } of f.calls) { assert.equal(init.method, "GET"); assert.equal(init.body, undefined); }
});

// ---- typed models and the pinned spec
test("quote and book are in the pinned spec with their query params", async () => {
  const { SWAP_SPEC_VERSION } = await import("../src/index.js");
  assert.equal(SWAP_SPEC_VERSION, "1.1.25");
  assert.ok(SWAP_OPS.quote && SWAP_OPS.book);
  const f = fakeFetch(() => json({ quote_id: "q" }));
  await new SwapClient({ fetch: f }).quote({ route: "best", usd: 5 });
  assert.equal(new URL(f.calls[0].url).search, "?route=best&usd=5");
});

test("stream: Last-Event-ID is sent only on book and agent, never on fills or track", async () => {
  const f = fakeFetch((n) => n === 1 ? sse(["id: 12\nevent: fills\ndata: {\"fills\":[]}\n\n"]) : sse(["event: fill\ndata: {\"x\":1}\n\n"]));
  await collect(swap(f).stream("fills"), 2);
  assert.equal(f.calls[0].init.headers["Last-Event-ID"], undefined);
  assert.equal(f.calls[1].init.headers["Last-Event-ID"], undefined);
  const f2 = fakeFetch((n) => n === 1 ? sse(["id: should-not-resume\nevent: stage\ndata: {\"terminal\":false}\n\n"]) : sse(["event: stage\ndata: {\"terminal\":true}\n\n"]));
  await collect(swap(f2).stream("track", { offer: ID }));
  for (const c of f2.calls) assert.equal(c.init.headers["Last-Event-ID"], undefined);
  const f3 = fakeFetch((n) => n === 1 ? sse(["id: 7\nevent: snapshot\ndata: {\"v\":7}\n\n"]) : sse(["id: 8\nevent: book\ndata: {\"v\":8}\n\n"]));
  await collect(swap(f3).stream("book"), 2);
  assert.equal(f3.calls[1].init.headers["Last-Event-ID"], "7");
});

test("stream: agent sends Authorization Bearer, never page or token in the URL, and a 401 is Unauthorized with no retry", async () => {
  const f = fakeFetch(() => sse(["event: state\ndata: {\"stage\":\"setup\"}\n\n"]));
  const evs = await collect(swap(f, { baseUrl: "https://poaswap.io/api/v1" }).stream("agent", { token: "page-tok" }), 1);
  assert.equal(evs[0].event, "state");
  assert.equal(f.calls[0].url, "https://poaswap.io/api/v1/agent/stream");
  assert.equal(f.calls[0].init.headers.Authorization, "Bearer page-tok");
  assert.ok(!f.calls[0].url.includes("page="));
  const already = fakeFetch(() => sse(["event: state\ndata: {}\n\n"]));
  await collect(swap(already).stream("agent", { token: "Bearer abc" }), 1);
  assert.equal(already.calls[0].init.headers.Authorization, "Bearer abc");
  const f401 = fakeFetch(() => json({ error: "bad token" }, 401));
  await assert.rejects(collect(swap(f401).stream("agent", { token: "nope" })), (e) => e instanceof Unauthorized && e.status === 401);
  assert.equal(f401.calls.length, 1);
  const fResume = fakeFetch((n) => n === 1 ? sse(["id: m1\nevent: message\ndata: {\"t\":1}\n\n"]) : sse(["id: m2\nevent: message\ndata: {\"t\":2}\n\n"]));
  await collect(swap(fResume).stream("agent", { token: "t" }), 2);
  assert.equal(fResume.calls[1].init.headers["Last-Event-ID"], "m1");
  assert.equal(fResume.calls[1].init.headers.Authorization, "Bearer t");
});

test("judgeFill reads payout from status, watch and track events; unverified and null are not done", () => {
  assert.equal(judgeFill({ state: "filled", payout: { state: "verified" } }).done, true);
  assert.equal(judgeFill({ state: "filled", payout: { state: "unverified" } }).done, false);
  assert.equal(judgeFill({ state: "filled", payout: null }).done, false);
  assert.equal(judgeFill({ watch: { stage: "filled", filled: true, payout: { state: "verified" } } }).done, true);
  assert.equal(judgeFill({ stage: "filled", filled: true, payout: { state: "verified" } }).done, true); // track stage
  assert.equal(judgeFill({ stage: "filled", filled: true, payout: { state: "unknown" } }).outcome, "waiting");
});

test("watchFill settles from a track stage payout and from a status fallback", async () => {
  const clk = clock();
  const c = new SwapClient({ sleep: clk.sleep, fetch: fakeFetch((n, url) => {
    if (url.includes("/track/stream")) return sse(["event: stage\ndata: {\"stage\":\"filled\",\"filled\":true,\"terminal\":true,\"payout\":{\"state\":\"verified\"}}\n\n"]);
    return json(W({ stage: "offered", filled: false }));
  }) });
  const r = await c.watchFill(ID, { now: clk.now, random: () => 0 });
  assert.equal(r.done, true);
  assert.equal(r.payoutState, "verified");
  // watch has a fill but no payout; status does
  const clk2 = clock();
  const c2 = new SwapClient({ sleep: clk2.sleep, fetch: fakeFetch((n, url) => {
    if (url.includes("/track/stream")) return json({ error: "no" }, 429, { "Retry-After": "600" });
    if (url.includes("/status/")) return json({ state: "filled", payout: { state: "verified" } });
    return json(W({ stage: "filled", filled: true }));
  }) });
  const r2 = await c2.watchFill(ID, { now: clk2.now, random: () => 0 });
  assert.equal(r2.done, true);
  assert.equal(r2.payoutState, "verified");
});

test("payoutStateOf never reads missing or unknown as verified; both entries export it", async () => {
  const { payoutStateOf, PAYOUT_STATES } = await import("../src/index.js");
  assert.deepEqual([...PAYOUT_STATES], ["verified", "unverified", "unknown"]);
  for (const [x, want] of [[{ state: "verified" }, "verified"], [{ state: "unverified" }, "unverified"], [{ state: "unknown" }, "unknown"],
    [{ state: "VERIFIED" }, "unknown"], [{ state: "new-state" }, "unknown"], [{}, "unknown"], [null, "unknown"], [undefined, "unknown"], ["verified", "unknown"]]) assert.equal(payoutStateOf(x), want);
  assert.equal(browser.payoutStateOf({ state: "verified" }), "verified");
});

test("a stream asks with Accept (plus Last-Event-ID) only: no header a browser preflight would refuse", async () => {
  const f = fakeFetch(() => sse(["id: 3\nevent: snapshot\ndata: {}\n\n"]));
  await collect(swap(f).stream("book", { stopOnEnd: true, maxReconnects: 0, lastEventId: "3" }), 1);
  const h = f.calls[0].init.headers;
  const names = Object.keys(h).map((k) => k.toLowerCase()).filter((k) => k !== "user-agent");
  assert.deepEqual(names.sort(), ["accept", "last-event-id"]);
  assert.match(new SwapClient().userAgent, /^poascan-sdk\/\d+\.\d+\.\d+ poascan-js\/\d+\.\d+\.\d+ \(\+https:\/\/github\.com\/jakegallen\/poascan/);
});
