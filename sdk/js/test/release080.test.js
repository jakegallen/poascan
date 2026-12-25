// 0.8.0: swap take history and maker records. Read only. Offline: a fake fetch drives the real client.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";

const ADDR = "poa1" + "A".repeat(32);
const BODY = { address: ADDR, release_rate_10c: 0.5, released: 3, lapsed_unsigned: 3, resolved: 6, other: 0, unreceipted_offers: 2, released_all_time: 9,
  window_epochs: [172, 181], by_origin: { hosted: { released: 3, lapsed_unsigned: 3, other: 0 }, sc: { released: 0, lapsed_unsigned: 0, other: 0 } },
  as_of: "2026-12-09T14:00:00Z", read_at: "2026-12-09T14:00:05Z", stale: false };

function fakeFetch(script) {
  const calls = [];
  const f = async (url, init) => {
    calls.push(String(url));
    const v = script.length > 1 ? script.shift() : script[0];
    const status = v.status ?? 200;
    return new Response(JSON.stringify(v.body ?? {}), { status, headers: { "content-type": "application/json", ...(v.headers || {}) } });
  };
  f.calls = calls;
  return f;
}
function scan(script, extra = {}) {
  const fetch = fakeFetch(script);
  const sleeps = [];
  const c = new SDK.ScanClient({ fetch, sleep: async (s) => { sleeps.push(s); }, updateCheck: false, ...extra });
  return { c, fetch, sleeps };
}
const clock = () => { const f = () => f.t; f.t = 1000; return f; };

test("exports, version and typings", () => {
  assert.equal(SDK.VERSION, "0.10.0");
  for (const m of [SDK, BROWSER]) for (const n of ["swapTakes", "parseMakerRecord", "rateLabel", "MakerRecords", "listSwaps"]) assert.ok(m[n], n);
  const c = new SDK.PoascanClient({ updateCheck: false });
  assert.equal(typeof c.scan.getMakerRecord, "function"); assert.equal(typeof c.scan.listSwaps, "function"); assert.equal(typeof c.getMakerRecord, "function");
  const dts = readFileSync(new URL("../src/index.d.ts", import.meta.url), "utf8");
  assert.match(dts, /getMakerRecord\(/); assert.match(dts, /export declare function swapTakes\b/);
});

test("swapTakes: missing is unknown, never 0", () => {
  const u = SDK.swapTakes({ offer_id: "x" });
  assert.equal(u.known, false); assert.equal(u.registered, null); assert.equal(u.takePath, null);
  const t = SDK.swapTakes({ takes: { registered: 2, released: 1, lapsed_unsigned: 0, other: 0, pending: 1, last_take_ts: 1796000000 }, take_path: "self_custody" });
  assert.deepEqual([t.known, t.registered, t.pending, t.lastTakeTs, t.takePath], [true, 2, 1, 1796000000, "self_custody"]);
  const z = SDK.swapTakes({ takes: { registered: 0, last_take_ts: null }, take_path: "bogus" });
  assert.deepEqual([z.registered, z.released, z.lastTakeTs, z.takePath], [0, null, null, null]);
});

test("rateLabel and parseMakerRecord", () => {
  assert.equal(SDK.rateLabel(null), "No resolved takes"); assert.equal(SDK.rateLabel(0), "0%"); assert.equal(SDK.rateLabel(0.835), "84%"); assert.equal(SDK.rateLabel(83), "83%");
  const r = SDK.parseMakerRecord(BODY);
  assert.deepEqual([r.rate, r.rateLabel, r.released, r.unreceiptedOffers, r.windowEpochs], [0.5, "50%", 3, 2, [172, 181]]);
  assert.equal(r.byOrigin.self_custody.released, 0);
  const n = SDK.parseMakerRecord({ release_rate_10c: null, released: 0, resolved: 0 });
  assert.equal(n.rate, null); assert.equal(n.rateLabel, "No resolved takes"); assert.equal(SDK.parseMakerRecord({}).released, null);
});

test("cache: one request, then fresh, then refreshed", async () => {
  const { c, fetch } = scan([{ body: BODY }]);
  const m = new SDK.MakerRecords({ clock: clock() });
  const clk = m.clock;
  const a = await m.get(c, ADDR), b = await m.get(c, ADDR);
  assert.equal(fetch.calls.length, 1); assert.equal(a.fromCache, false); assert.equal(b.fromCache, true);
  assert.ok(fetch.calls[0].endsWith(`/api/v1/swaps/maker/${ADDR}`));
  clk.t += 301; await m.get(c, ADDR); assert.equal(fetch.calls.length, 2);
  await m.get(c, ADDR, { force: true }); assert.equal(fetch.calls.length, 3);
});

test("client method: Retry-After is waited out, then the record comes back", async () => {
  const { c, fetch, sleeps } = scan([{ status: 503, headers: { "Retry-After": "30" }, body: { error: "busy" } }, { body: BODY }]);
  const r = await c.getMakerRecord(ADDR);
  assert.equal(r.released, 3); assert.equal(fetch.calls.length, 2); assert.deepEqual(sleeps, [30]);
});

test("a 503 that keeps failing serves the last good copy and waits", async () => {
  const { c, fetch } = scan([{ body: BODY }, { status: 503, headers: { "Retry-After": "45" }, body: { error: "busy" } }], { maxRetries: 0 });
  const clk = clock();
  const m = new SDK.MakerRecords({ clock: clk });
  await m.get(c, ADDR);
  clk.t += 400;
  const r = await m.get(c, ADDR);
  assert.equal(r.stale, true); assert.equal(r.retryAfterS, 45); assert.equal(r.released, 3); assert.equal(fetch.calls.length, 2);
  clk.t += 10;
  const r2 = await m.get(c, ADDR);   // inside the wait: no request
  assert.equal(r2.stale, true); assert.equal(fetch.calls.length, 2); assert.ok(r2.retryAfterS >= 30 && r2.retryAfterS <= 36);
});

test("a 503 with no copy throws, then waits, then reads", async () => {
  const { c, fetch } = scan([{ status: 503, headers: { "Retry-After": "30" }, body: { error: "busy" } }, { body: BODY }], { maxRetries: 0 });
  const clk = clock();
  const m = new SDK.MakerRecords({ clock: clk });
  await assert.rejects(() => m.get(c, ADDR), SDK.Unavailable);
  await assert.rejects(() => m.get(c, ADDR), SDK.Unavailable);
  assert.equal(fetch.calls.length, 1);
  clk.t += 31;
  assert.equal((await m.get(c, ADDR)).released, 3);
});

test("bad address and hard errors", async () => {
  const { c } = scan([{ status: 400, body: { error: "no" } }]);
  await assert.rejects(() => c.getMakerRecord("nope"), TypeError);
  await assert.rejects(() => c.getMakerRecord(ADDR), SDK.BadRequest);
});

test("concurrent reads of one address make one request", async () => {
  const { c, fetch } = scan([{ body: BODY }]);
  const [a, b] = await Promise.all([c.getMakerRecord(ADDR), c.getMakerRecord(ADDR)]);
  assert.equal(fetch.calls.length, 1); assert.equal(a.released, b.released);
});

test("listSwaps passes the filters and returns rows", async () => {
  const { c, fetch } = scan([{ body: [{ offer_id: "a", takes: { registered: 1 } }] }]);
  const rows = await c.listSwaps({ status: "open", offset: 20, limit: 20 });
  assert.equal(rows.length, 1);
  const u = new URL(fetch.calls[0]);
  assert.equal(u.pathname, "/api/v1/swaps"); assert.equal(u.searchParams.get("status"), "open"); assert.equal(u.searchParams.get("offset"), "20"); assert.equal(u.searchParams.get("limit"), "20");
  const { c: c2 } = scan([{ body: { rows: [1] } }]);
  assert.deepEqual(await c2.listSwaps(), [1]);
});
