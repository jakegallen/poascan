// 0.7.9: check first, then resend (minepoa E176 close). submissionLanded is read only: it never submits, holds no key, and allows at most one resend. Offline.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";

const ADDR = "poa1" + "A".repeat(32);
const TX = "ab".repeat(32);
const err = (status) => Object.assign(new Error(`HTTP ${status}`), { status });
function fake(routes) {
  const calls = [];
  return { calls, read: async (path) => { calls.push(path); const r = routes[path.split("?")[0]]; const v = typeof r === "function" ? r() : r;
    if (v instanceof Error) throw v; if (v === undefined) throw err(404); return v; } };
}
const noSleep = () => { const waits = []; const f = async (ms) => { waits.push(ms); }; f.waits = waits; return f; };

test("exports, version and typings", () => {
  assert.equal(SDK.VERSION, "0.10.2");
  for (const m of [SDK, BROWSER]) assert.equal(typeof m.submissionLanded, "function");
  assert.equal(SDK.SUBMISSION_CHECK_MIN_INTERVAL_MS, 5000);
  const dts = readFileSync(new URL("../src/index.d.ts", import.meta.url), "utf8");
  assert.match(dts, /export declare function submissionLanded\b/);
});

test("final tx: landed, never resend", async () => {
  const m = fake({ [`/api/explorer/tx/${TX}`]: { id: TX, final: 1 } });
  const r = await SDK.submissionLanded(m, { kind: "answer", txid: TX });
  assert.equal(r.verdict, "landed"); assert.equal(r.landed, true); assert.equal(r.resend, false); assert.equal(r.checks, 1);
  assert.deepEqual(m.calls, [`/api/explorer/tx/${TX}`]);
});

test("a tx on the node that is not final yet is pending, never resend", async () => {
  const m = fake({ [`/api/explorer/tx/${TX}`]: { id: TX, final: 0 } });
  const r = await SDK.submissionLanded(m, { kind: "grade", txid: TX });
  assert.equal(r.verdict, "pending"); assert.equal(r.resend, false);
});

test("clean not found: not_landed, one resend allowed, none after", async () => {
  const m = fake({});
  const a = await SDK.submissionLanded(m, { kind: "answer", txid: TX });
  assert.equal(a.verdict, "not_landed"); assert.equal(a.resend, true);
  const b = await SDK.submissionLanded(fake({}), { kind: "answer", txid: TX, resendsDone: 1 });
  assert.equal(b.verdict, "not_landed"); assert.equal(b.resend, false);
});

test("a failed read is unknown, never resend (500, timeout)", async () => {
  for (const e of [err(500), err(502), new Error("timeout")]) {
    const r = await SDK.submissionLanded(fake({ [`/api/explorer/tx/${TX}`]: e }), { kind: "answer", txid: TX });
    assert.equal(r.verdict, "unknown"); assert.equal(r.resend, false); assert.equal(r.landed, null);
  }
});

test("grade: assignments moved against the before snapshot means landed", async () => {
  const m = fake({ [`/api/assignments/${ADDR}`]: { total: 2, already_graded: 2, epoch: 176 } });
  const r = await SDK.submissionLanded(m, { kind: "grade", addr: ADDR, before: { total: 2, already_graded: 1 } });
  assert.equal(r.verdict, "landed"); assert.equal(r.resend, false);
  const r2 = await SDK.submissionLanded(fake({ [`/api/assignments/${ADDR}`]: { total: 1, already_graded: 1 } }), { kind: "grade", addr: ADDR, before: { total: 2, already_graded: 1 } });
  assert.equal(r2.verdict, "landed");
});

test("grade: no movement and no tx on the chain is not_landed, one resend", async () => {
  const m = fake({ [`/api/assignments/${ADDR}`]: { total: 2, already_graded: 1 } });
  const r = await SDK.submissionLanded(m, { kind: "grade", addr: ADDR, before: { total: 2, already_graded: 1 } });
  assert.equal(r.verdict, "not_landed"); assert.equal(r.resend, true);
  const both = await SDK.submissionLanded(fake({ [`/api/assignments/${ADDR}`]: { total: 2, already_graded: 1 } }), { kind: "grade", addr: ADDR, txid: TX, before: { total: 2, already_graded: 1 } });
  assert.equal(both.verdict, "not_landed"); assert.deepEqual(both.evidence.tx.found, false);
});

test("grade: an unreadable assignments route is unknown", async () => {
  const r = await SDK.submissionLanded(fake({ [`/api/assignments/${ADDR}`]: err(503) }), { kind: "grade", addr: ADDR, before: { total: 1, already_graded: 0 } });
  assert.equal(r.verdict, "unknown"); assert.equal(r.resend, false);
});

test("nothing to check with: unknown, no read at all for an answer without a txid", async () => {
  const m = fake({});
  const r = await SDK.submissionLanded(m, { kind: "answer" });
  assert.equal(r.verdict, "unknown"); assert.equal(r.resend, false); assert.deepEqual(m.calls, []);
  const g = await SDK.submissionLanded(fake({ [`/api/assignments/${ADDR}`]: { total: 1, already_graded: 0 } }), { kind: "grade", addr: ADDR });
  assert.equal(g.verdict, "unknown");
});

test("light on minepoa: one check by default; repeats are 5 s apart at least and bounded", async () => {
  let n = 0; const m = fake({ [`/api/explorer/tx/${TX}`]: () => { n++; return n < 3 ? { id: TX, final: 0 } : { id: TX, final: 1 }; } });
  const one = await SDK.submissionLanded(m, { kind: "answer", txid: TX });
  assert.equal(one.checks, 1); assert.equal(n, 1);
  const sleep = noSleep();
  const many = await SDK.submissionLanded(m, { kind: "answer", txid: TX, checks: 10, intervalMs: 10, maxWaitMs: 600000, sleep });
  assert.equal(many.verdict, "landed"); assert.equal(many.checks, 2);   // n was already 1, so the 2nd call lands on its 2nd read
  assert.ok(sleep.waits.every((w) => w >= 5000), "interval floor is 5 s");
  const m2 = fake({ [`/api/explorer/tx/${TX}`]: { id: TX, final: 0 } }); const s2 = noSleep();
  const cap = await SDK.submissionLanded(m2, { kind: "answer", txid: TX, checks: 99, intervalMs: 5000, maxWaitMs: 12000, sleep: s2 });
  assert.equal(cap.verdict, "pending"); assert.ok(m2.calls.length <= 3, `bounded wait (${m2.calls.length} reads)`);
  const m3 = fake({ [`/api/explorer/tx/${TX}`]: { id: TX, final: 0 } });
  await SDK.submissionLanded(m3, { kind: "answer", txid: TX, checks: 99, maxWaitMs: 99999999, sleep: noSleep() });
  assert.ok(m3.calls.length <= SDK.SUBMISSION_CHECK_MAX_CHECKS);
});

test("bad input throws and the helper never writes", async () => {
  await assert.rejects(() => SDK.submissionLanded(fake({}), { kind: "send", txid: TX }), TypeError);
  await assert.rejects(() => SDK.submissionLanded(fake({}), { kind: "answer", txid: "nothex" }), TypeError);
  await assert.rejects(() => SDK.submissionLanded(fake({}), { kind: "grade", addr: "0xabc" }), TypeError);
  const src = readFileSync(new URL("../src/selfcustody.js", import.meta.url), "utf8");
  const body = src.slice(src.indexOf("export async function submissionLanded"), src.indexOf("async function attachAutoSignAfterOffer"));
  assert.doesNotMatch(body, /method:\s*"POST"|\.post\(|\.write\(|privateKey|secret/i);
});
