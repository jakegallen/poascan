// WS32 (SDK alignment to minepoa v0.167.0-wal): the pure v1 receipt pay gate, the swap refusal table, the self-custody intent reply
// reader, and the submissionLanded edge-queue and already_graded-drop guards. Pure and offline: no network, no keys, no money.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";

const err = (status) => Object.assign(new Error(`HTTP ${status}`), { status });
function fake(routes) {
  const calls = [];
  return { calls, read: async (path) => { calls.push(path); const r = routes[path.split("?")[0]]; const v = typeof r === "function" ? r() : r;
    if (v instanceof Error) throw v; if (v === undefined) throw err(404); return v; } };
}

test("exports in Node and browser, version stays 0.10.0", () => {
  assert.equal(SDK.VERSION, "0.10.2");
  assert.equal(SDK.V1_RECEIPT_CUTOFF_S, 900);
  for (const m of [SDK, BROWSER]) {
    for (const n of ["receiptPayGate", "readSwapRefusal", "readSelfCustodyIntentReply"]) assert.equal(typeof m[n], "function", n);
    assert.equal(m.V1_RECEIPT_CUTOFF_S, 900);
    assert.ok(m.SWAP_REFUSAL_REASONS.offer_expired);
  }
  const dts = readFileSync(new URL("../src/index.d.ts", import.meta.url), "utf8");
  assert.match(dts, /export declare function receiptPayGate\b/);
  assert.match(dts, /export declare const V1_RECEIPT_CUTOFF_S: 900;/);
});

// 1. do_not_pay only as the JSON boolean true; reasons; missing reason
test("receiptPayGate: do_not_pay boolean, reason map, string ignored, missing reason", () => {
  const g = SDK.receiptPayGate;
  assert.equal(g({ do_not_pay: true }).payOk, false);
  assert.equal(g({ do_not_pay: true }).reason, "do_not_pay");
  assert.equal(g({ do_not_pay: true, reason: "offer_closed" }).reason, "offer_closed");
  assert.equal(g({ do_not_pay: true, reason: "offer_expired" }).reason, "offer_expired");
  assert.equal(g({ do_not_pay: true, reason: "weird_other" }).reason, "do_not_pay");
  // string "true" or number 1 is not do_not_pay; the cutoff still applies when expiresTs is known
  assert.equal(g({ do_not_pay: "true" }, { expiresTs: 5000, nowTs: 100 }).doNotPay, false);
  assert.equal(g({ do_not_pay: 1 }, { expiresTs: 5000, nowTs: 100 }).payOk, true);
  assert.equal(g({ do_not_pay: true, broadcast: true }).alreadyPaidHint, true);
});

// 2. cutoff boundary: 900 refused, 901 allowed, expired refused; v2 not refused by the v1 rule
test("receiptPayGate: 900 refused, 901 allowed, v2 exempt", () => {
  const g = SDK.receiptPayGate;
  assert.equal(g({}, { expiresTs: 1000, nowTs: 100 }).payOk, false);
  assert.equal(g({}, { expiresTs: 1000, nowTs: 100 }).reason, "offer_expired");
  assert.equal(g({}, { expiresTs: 1001, nowTs: 100 }).payOk, true);
  assert.equal(g({}, { expiresTs: 100, nowTs: 1000 }).payOk, false);
  assert.equal(g({ v: 2 }, { expiresTs: 1000, nowTs: 100 }).payOk, true);
  assert.equal(g({}, { expiresTs: 1000, nowTs: 100, offerVersion: 2 }).payOk, true);
  assert.equal(g({}, {}).cutoffTs, null);
});

// 3. hold_until passed; hold_until later than the cutoff clamps; the clamp note is kept even when do_not_pay is true (WS32 nice-to-have)
test("receiptPayGate: hold_until passed and clamped, clamp note kept under do_not_pay", () => {
  const g = SDK.receiptPayGate;
  assert.equal(g({ hold_until: 50 }, { nowTs: 100 }).reason, "hold_passed");
  const r = g({ hold_until: 9999, receipt_ready: true }, { expiresTs: 1000, nowTs: 50 });
  assert.equal(r.payOk, true);
  assert.match(r.next, /effective deadline/);
  // do_not_pay must not drop the clamp note from next
  const dnp = g({ do_not_pay: true, hold_until: 9999 }, { expiresTs: 1000, nowTs: 50 });
  assert.equal(dnp.payOk, false);
  assert.equal(dnp.doNotPay, true);
  assert.match(dnp.next, /effective deadline/);
});

// 8. refusal table
test("readSwapRefusal: known, warming 503, unknown pass-through", () => {
  assert.equal(SDK.readSwapRefusal({ reason: "take_in_progress" }).known, true);
  assert.equal(SDK.readSwapRefusal({}, { status: 503 }).reason, "offer_index_warming");
  assert.equal(SDK.readSwapRefusal({ reason: "brand_new" }).known, false);
  assert.match(SDK.SWAP_REFUSAL_REASONS.offer_expired.meaning, /did not broadcast/);
});

// 7. self-custody intent reply reader
test("readSelfCustodyIntentReply: 409 expired, 200 do_not_pay, other refusals, clean", () => {
  const a = SDK.readSelfCustodyIntentReply({ reason: "offer_expired" }, { status: 409 });
  assert.equal(a.registered, false); assert.equal(a.payOk, false);
  const b = SDK.readSelfCustodyIntentReply({ do_not_pay: true }, { status: 200 });
  assert.equal(b.registered, true); assert.equal(b.payOk, false); assert.equal(b.doNotPay, true);
  const c = SDK.readSelfCustodyIntentReply({ reason: "take_in_progress" }, { status: 409 });
  assert.equal(c.registered, false); assert.equal(c.payOk, false);
  const d = SDK.readSelfCustodyIntentReply({ receipt_ready: true }, { status: 200 });
  assert.equal(d.registered, true); assert.equal(d.payOk, true);
  // item 3: fail closed on an error status that is not a clean recognized reply
  const e = SDK.readSelfCustodyIntentReply({ reason: "weird_other" }, { status: 409 });
  assert.equal(e.registered, false); assert.equal(e.payOk, false);
  const f = SDK.readSelfCustodyIntentReply({}, { status: 409 });
  assert.equal(f.registered, false); assert.equal(f.payOk, false);
  const g5 = SDK.readSelfCustodyIntentReply({}, { status: 500 });
  assert.equal(g5.registered, null); assert.equal(g5.payOk, false);
});

// 4. readReceiptState surfaces doNotPay, doNotPayReason and payGate; the swap-intents fallback reads doNotPay null (WS32 test 4)
test("readReceiptState: doNotPay and payGate from swap-receipt; maker fallback is doNotPay null", async () => {
  const taker = await SDK.readReceiptState(fake({ "/api/hosted/swap-receipt": { do_not_pay: true, receipt_ready: true } }), OFFER, "r1");
  assert.equal(taker.doNotPay, true);
  assert.equal(taker.payGate.doNotPay, true);
  assert.equal(taker.doNotPayReason, taker.payGate.reason);
  const clean = await SDK.readReceiptState(fake({ "/api/hosted/swap-receipt": { receipt_ready: true } }), OFFER, "r1");
  assert.equal(clean.doNotPay, false);
  assert.ok(clean.payGate);
  const maker = await SDK.readReceiptState(fake({ [`/api/swap-intents/${OFFER}`]: { intents: [] } }), OFFER, "r1", { role: "maker" });
  assert.equal(maker.doNotPay, null);
  assert.ok(maker.payGate);
});

const TX = "ab".repeat(32);
const ADDR = "poa1" + "A".repeat(32);

// 11. submissionLanded edge-queue
test("submissionLanded: queued 404 pending, after window unknown, not-queued unchanged, queued final landed", async () => {
  const miss = () => fake({ [`/api/explorer/tx/${TX}`]: err(404) });
  const p = await SDK.submissionLanded(miss(), { kind: "answer", txid: TX, queued: true });
  assert.equal(p.verdict, "pending"); assert.equal(p.resend, false); assert.equal(p.evidence.queued, true); assert.equal(p.evidence.edgeQueue, true);
  const q = await SDK.submissionLanded(miss(), { kind: "answer", txid: TX, submitResult: { status: "queued", submittedAt: 1000 }, now: () => (1000 + 200) * 1000 });
  assert.equal(q.verdict, "unknown"); assert.equal(q.resend, false); assert.equal(q.evidence.edgeQueue, false);
  const n = await SDK.submissionLanded(miss(), { kind: "answer", txid: TX });
  assert.equal(n.verdict, "not_landed"); assert.equal(n.resend, true);
  const f = await SDK.submissionLanded(fake({ [`/api/explorer/tx/${TX}`]: { id: TX, final: 1 } }), { kind: "answer", txid: TX, queued: true });
  assert.equal(f.verdict, "landed");
  const viaReply = await SDK.submissionLanded(miss(), { kind: "answer", txid: TX, submitResult: { reply: { queued: true } } });
  assert.equal(viaReply.verdict, "pending");
  // item 4: no submittedAt, a continued 404 after this call's own bounded checks turns pending into unknown, resend still false
  const sixNoSubmit = await SDK.submissionLanded(miss(), { kind: "answer", txid: TX, queued: true, checks: 6, sleep: async () => {} });
  assert.equal(sixNoSubmit.verdict, "unknown"); assert.equal(sixNoSubmit.resend, false);
  assert.equal(sixNoSubmit.checks, 6); assert.equal(sixNoSubmit.evidence.edgeQueue, false);
});

// 12. already_graded drop
test("submissionLanded: already_graded drop is unknown, never a resend", async () => {
  const m = fake({ [`/api/explorer/tx/${TX}`]: err(404), [`/api/assignments/${ADDR}`]: { total: 5, already_graded: 1 } });
  const r = await SDK.submissionLanded(m, { kind: "grade", addr: ADDR, txid: TX, before: { total: 5, already_graded: 3 } });
  assert.equal(r.verdict, "unknown"); assert.equal(r.resend, false);
  // a true increase is still landed
  const up = fake({ [`/api/assignments/${ADDR}`]: { total: 5, already_graded: 4 } });
  const l = await SDK.submissionLanded(up, { kind: "grade", addr: ADDR, before: { total: 5, already_graded: 3 } });
  assert.equal(l.verdict, "landed");
});

const OFFER = "cd".repeat(32);
const MAKER = "poa1" + "m".repeat(32);
const TAKER = "poa1" + "t".repeat(32);

// 10. signOfferReceipt maker cutoff: inside the window it is blocked and the signer hook is not called
test("signOfferReceipt: v1 receipt_cutoff blocks before the hook; outside the window it signs", async () => {
  const offerRow = { offer_id: OFFER, maker: MAKER, amount: "1.0", want: { chain: "solana", asset: "SOL", amount: "0.01", to: "SoWantToAddr" }, expires_ts: 2000 };
  const single = { read: true, intents: [{ ref: "r1", taker: TAKER, created: 1, receipt_ready: false, broadcast: false }] };
  let calls = 0;
  const signer = { sign: () => { calls += 1; return "11111111111111111111111111111111"; } };
  const blocked = await SDK.signOfferReceipt(null, { offer: offerRow, offerId: OFFER, ref: "r1", receiptSigner: signer, intentsRead: single, nowTs: 1500 });
  assert.equal(blocked.status, "blocked");
  assert.match(blocked.reasons.join(" "), /receipt_cutoff/);
  assert.equal(calls, 0);
  const ok = await SDK.signOfferReceipt(null, { offer: offerRow, offerId: OFFER, ref: "r1", receiptSigner: signer, intentsRead: single, nowTs: 100 });
  assert.equal(ok.status, "signed");
  assert.equal(calls, 1);
});

// 6. selfCustodyBroadcastGate fails closed on do_not_pay and on the v1 cutoff
test("selfCustodyBroadcastGate: do_not_pay or cutoff makes go false", async () => {
  const mp = fake({ [`/api/swap-intents/${OFFER}`]: { intents: [] }, [`/api/swaps/${OFFER}`]: { offer_id: OFFER, state: "open" } });
  const offerRow = { offer_id: OFFER, want: { chain: "solana", asset: "SOL", amount: "0.01", to: "SoWantToAddr" }, expires_ts: 2000 };
  const dnp = await SDK.selfCustodyBroadcastGate(mp, { offer: OFFER, ref: "r1", receiptReply: { do_not_pay: true }, offerRow, nowTs: 100 });
  assert.equal(dnp.go, false);
  assert.equal(dnp.payGate.doNotPay, true);
  assert.ok(dnp.reasons.some((x) => x.includes("pay_gate")));
  const cut = await SDK.selfCustodyBroadcastGate(mp, { offer: OFFER, ref: "r1", offerRow, nowTs: 1500 });
  assert.equal(cut.go, false);
  assert.ok(cut.reasons.some((x) => x.includes("pay_gate offer_expired")));
});

// 8. postSignedReceipt maps a 409 offer_expired to refused; a timeout stays unknown-poll
test("postSignedReceipt: 409 offer_expired is refused, resend false; timeout stays unknown-poll", async () => {
  const refuse = () => { throw Object.assign(new Error("x"), { status: 409, body: { reason: "offer_expired" } }); };
  const r = await SDK.postSignedReceipt(null, { offer: OFFER, ref: "r1", recv_sig: "sig" }, { approve: () => true, dryRun: false, send: refuse });
  assert.equal(r.status, "refused"); assert.equal(r.resend, false); assert.equal(r.refusal.reason, "offer_expired");
  const timeout = () => { throw new Error("socket timed out"); };
  const t = await SDK.postSignedReceipt(null, { offer: OFFER, ref: "r1", recv_sig: "sig" }, { approve: () => true, dryRun: false, send: timeout });
  assert.notEqual(t.status, "refused"); assert.equal(t.resend, false);
});
