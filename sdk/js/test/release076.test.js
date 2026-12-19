// 0.7.6: loose ends. scopePendingReceipts and fillBeatsBook wired into auto-sign, auto-pay and the daemon; maker ledger rows; release detection
// from minepoa /api/swaps/<id> only (never close records); the pre-activation quorum rule. Offline.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";
import { autoSignReceipts, resetAutoSignDedupe } from "../src/autosign.js";
import { autoPayReceipts, resetAutoPayDedupe } from "../src/autopay.js";
import { swapDaemon, memoryJournal } from "../src/daemon.js";
import { riskLimits } from "../src/risk.js";
import { releaseOf } from "../src/intents.js";
import { tradeTiming, releaseModeOf, SWAP_RELEASE_ON_QUORUM_AT as ACT } from "../src/timing.js";

const RV = JSON.parse(readFileSync(new URL("./fixtures/selfcustody_vectors.json", import.meta.url), "utf8")).receipt;
const ROFFER = RV.offerId;
const instant = () => Promise.resolve();
const tick = () => new Promise((r) => setTimeout(r, 5));
const until = async (fn, ms = 3000) => { const end = Date.now() + ms; while (Date.now() < end) { if (await fn()) return true; await tick(); } return false; };
const TX = "e".repeat(64);
const NOW = 1796500000_000;   // pinned clock, before the fixture offer expires_ts 1796600000 (Dec 6 2026 3:33 PM PT)
const CLOCK = { now: () => NOW };

function mock({ intents, offer, post }) {
  const seen = [];
  const pick = (v) => (typeof v === "function" ? v() : v);
  return {
    seen,
    async read(path) {
      seen.push(["GET", path]);
      const r = pick(path.startsWith("/api/swap-intents/") ? intents : path.startsWith("/api/swaps/") ? offer : undefined);
      if (r === undefined) { const e = new Error("HTTP 404"); e.status = 404; throw e; }
      return r;
    },
    async request(method, path, o = {}) { seen.push([method, path, o.body]); return pick(post) ?? { ok: true, offer: ROFFER, ref: RV.ref, receipt_ready: true }; },
  };
}

test("0.7.6 exports: the names declared in index.d.ts are exported at runtime (Node and browser), with types", () => {
  const names = ["scopePendingReceipts", "fillBeatsBook", "INTENT_SETTLE_MS", "INTENT_SETTLE_POLL_MS", "OFFER_OPEN_STATES", "ORPHAN_REFUND_PATH",
    "SCOPED_RECEIPT_ROUTE", "W18_OBSERVED_LAG_S", "multiIntentView", "otherTakerIntentCheck", "releaseOf", "RELEASE_SOURCE"];
  for (const n of names) { assert.ok(n in SDK, `node entry exports ${n}`); assert.ok(n in BROWSER, `browser entry exports ${n}`); }
  assert.equal(SDK.INTENT_SETTLE_MS, 30000); assert.equal(SDK.INTENT_SETTLE_POLL_MS, 5000); assert.equal(SDK.W18_OBSERVED_LAG_S, 25);
  const dts = readFileSync(new URL("../src/index.d.ts", import.meta.url), "utf8");
  for (const n of ["ACCOUNT_ADDR_RE", "DEFAULT_MAX_MESSAGE_BYTES", "DUPLICATE_REF", "EVM_ADDR", "FILL_SUBMIT_TIMEOUT_MS", "addressOfPoint", "coalesceTakeReplies",
    "noteTakeRef", "rereadSubmitOutcome", "secp256k1Recover", "setDefaultJournalFactory", "multiIntentView", "otherTakerIntentCheck", "releaseOf", "RELEASE_SOURCE"]) {
    assert.match(dts, new RegExp(`export declare (const|function) ${n}\\b`), `${n} is typed`);
  }
  // the event feed handle has no notify(); quote and scanner handles do
  assert.match(dts, /export interface LoopHandle \{[^}]*\}/);
  assert.doesNotMatch(dts.match(/export interface LoopHandle \{[^\n]*/)[0], /notify\(/);
  assert.equal("notify" in SDK.eventFeed({ feed: false }), false);
  // JS parity with Python multi_intent_view / other_taker_intent_check
  const mv = SDK.multiIntentView({ read: true, intents: [{ ref: "b", created: 20 }, { ref: "a", created: 10 }] });
  assert.equal(mv.multiIntent, true); assert.equal(mv.recommend.ref, "a");
  assert.equal(SDK.otherTakerIntentCheck([{ ref: "x", receipt_ready: true }, { ref: "mine" }], { ref: "mine" }).ok, false);
  assert.equal(SDK.otherTakerIntentCheck([{ ref: "mine" }], { ref: "mine" }).ok, true);
});

test("0.7.6 releaseOf: /api/swaps/<id> filled with fill txids is a release; held is not; a close record is never read as one", () => {
  const r = releaseOf({ offer_id: ROFFER, state: "filled", fill_txids: [TX] }, { offer: ROFFER });
  assert.equal(r.released, true); assert.equal(r.confirmed, true); assert.deepEqual(r.fillTxids, [TX]); assert.equal(r.source, "minepoa_swaps");
  const held = releaseOf({ offer_id: ROFFER, state: "held", payment_attestations: 5 }, { offer: ROFFER });
  assert.equal(held.released, false); assert.equal(held.attestations, 5);
  const close = releaseOf({ epoch: 812, rewards: [], escrow_refunds: [{ offer: ROFFER }] }, { offer: ROFFER });
  assert.equal(close.released, null); assert.equal(close.source, "close_record");
  assert.equal(SDK.RELEASE_SOURCE.path, "/api/swaps/<id>");
});

test("0.7.6 release rule: pre-activation quorum releases the old way even when read after activation; pre-activation attestations count", () => {
  const after = ACT + 600;
  const pre = tradeTiming({ fill: ACT - 3000, att5: ACT - 60 }, { now: after });
  assert.equal(pre.releaseMode, "next_walk"); assert.equal(pre.releaseRule.preActivationQuorum, true); assert.equal(pre.eta.done, false);
  const post = tradeTiming({ fill: ACT - 3000, att5: ACT + 30 }, { now: after });
  assert.equal(post.releaseMode, "fifth_attestation"); assert.equal(post.releaseRule.preActivationQuorum, false);
  assert.equal(post.eta.remainingSeconds, 0);
  // 3 attestations before activation plus 2 after reach 5: the 5th batch is post-activation, so it releases at once
  const mixed = tradeTiming({ fill: ACT - 2000, att1: ACT - 1500, att5: ACT + 5 }, { now: after, attestations: { n: 5 } });
  assert.equal(mixed.releaseMode, "fifth_attestation");
  // quorum known only from n >= k: before activation it is pre-activation; after, with a pre-activation fill, the stamp is unknown
  assert.equal(tradeTiming({ fill: ACT - 3000 }, { now: ACT - 10, attestations: { n: 5 } }).releaseRule.preActivationQuorum, true);
  assert.equal(tradeTiming({ fill: ACT - 3000 }, { now: after, attestations: { n: 5 } }).releaseRule.preActivationQuorum, null);
  assert.equal(tradeTiming({ fill: ACT + 10 }, { now: after, attestations: { n: 5 } }).releaseRule.preActivationQuorum, false);
  assert.equal(releaseModeOf("auto", after, ACT, { quorumAt: ACT - 1 }), "next_walk");
  assert.equal(releaseModeOf("auto", after, ACT), "fifth_attestation");
  assert.equal(releaseModeOf("fifth_attestation", after, ACT, { quorumAt: ACT - 1 }), "fifth_attestation");   // a pinned mode wins
});

const makerState = (st) => ({ intents: () => [{ ref: RV.ref, taker: RV.taker, receipt_ready: st.ready, broadcast: false, created: 1796404907 }],
  offer: { offer_id: ROFFER, state: "open", ...RV.offer }, post: () => { st.ready = true; return { ok: true, offer: ROFFER, ref: RV.ref, receipt_ready: true }; } });

test("0.7.6 auto-sign: a hosted pending-receipts reply is scoped to this offer; a ref it lists as signed is never signed again", async () => {
  resetAutoSignDedupe();
  const signs = [];
  const signer = { address: RV.signedBy, async sign(p) { signs.push(p); return RV.recvSig; } };
  const st = { ready: false };
  const h = autoSignReceipts(mock(makerState(st)), { offer: ROFFER, terms: RV.offer, signer, sleep: instant, pollMs: 1, maxPolls: 2, ...CLOCK,
    pendingReceipts: { receipts: [{ offer: ROFFER, ref: RV.ref, signed: true }] } });
  const s = await h.done;
  assert.equal(signs.length, 0); assert.equal(s.reason, "already_ready");
  assert.deepEqual(h.status().scope, { toSign: 0, alreadySigned: 1, otherOffers: 0 });
  // entries for other offers are out of scope: this offer's single intent still signs
  resetAutoSignDedupe();
  const st2 = { ready: false };
  const h2 = autoSignReceipts(mock(makerState(st2)), { offer: ROFFER, terms: RV.offer, signer, sleep: instant, pollMs: 1, maxPolls: 3, ...CLOCK,
    pendingReceipts: async () => ({ receipts: [{ offer: "f".repeat(64), ref: RV.ref, signed: true }] }) });
  await h2.done;
  assert.equal(signs.length, 1);
  assert.equal(h2.status().scope.otherOffers, 1);
});

const takerState = { intents: [{ ref: RV.ref, taker: RV.taker, receipt_ready: true, broadcast: false, created: 1796404907, recv_sig: RV.recvSig }],
  offer: { offer_id: ROFFER, state: "held", ...RV.offer } };

test("0.7.6 auto-pay: a 200 fill response from the payer beats a book that still lists the offer; a plain payment is not a fill", async () => {
  resetAutoPayDedupe();
  const book = { pairs: [{ asks: [{ id: ROFFER, state: "open" }] }] };
  const payer = { async pay() { return { txid: "SIG1", fillResponse: { httpStatus: 200, body: { ok: true } } }; } };
  const h = autoPayReceipts(mock(takerState), { offer: ROFFER, terms: RV.offer, ref: RV.ref, taker: RV.taker, receipt: RV.recvSig, payer,
    risk: riskLimits({ env: {} }), sleep: instant, pollMs: 1, maxPolls: 3, ...CLOCK, book });
  const s = await h.done;
  assert.equal(s.reason, "paid"); assert.equal(s.fill.filled, true); assert.equal(s.fill.bookStale, true);
  resetAutoPayDedupe();
  const h2 = autoPayReceipts(mock(takerState), { offer: ROFFER, terms: RV.offer, ref: RV.ref, taker: RV.taker, receipt: RV.recvSig,
    payer: { async pay() { return { ok: true, txid: "SIG2" }; } }, risk: riskLimits({ env: {} }), sleep: instant, pollMs: 1, maxPolls: 3, ...CLOCK, book });
  const s2 = await h2.done;
  assert.equal(s2.reason, "paid"); assert.equal(s2.fill, null);
});

test("0.7.6 daemon: maker rows in the P&L ledger; the taker fill response marks the offer filled", async () => {
  resetAutoSignDedupe();
  const j = memoryJournal();
  const signer = { address: RV.signedBy, async sign() { return RV.recvSig; } };
  const d = swapDaemon(mock(makerState({ ready: false })), { journal: j, feed: false, fillCheck: false, signer, autoSignOptions: { sleep: instant, pollMs: 1, maxPolls: 3, ...CLOCK } });
  const h = await d.watchMaker(ROFFER, { terms: RV.offer });
  await h.done;
  assert.ok(await until(async () => (await d.pnl())?.makerSwaps === 1));
  const rows = j.entries().filter((r) => r.kind === "pnl");
  assert.equal(rows.length, 1); assert.equal(rows[0].side, "maker"); assert.ok(rows[0].poaDelta < 0);
  await d.stop();

  resetAutoPayDedupe();
  const j2 = memoryJournal();
  const payer = { async pay() { return { txid: "SIG1", fillResponse: { httpStatus: 200 } }; } };
  const d2 = swapDaemon(mock(takerState), { journal: j2, feed: false, fillCheck: false, payer, risk: riskLimits({ env: {} }), autoPayOptions: { sleep: instant, pollMs: 1, maxPolls: 3, ...CLOCK } });
  const h2 = await d2.watchTaker(ROFFER, { ref: RV.ref, terms: RV.offer, taker: RV.taker, receipt: RV.recvSig });
  await h2.done;
  assert.ok(await until(() => j2.entries().some((r) => r.kind === "fill" && r.state === "fill_response")));
  const s = await d2.pnl();
  assert.equal(s.takerSwaps, 1);
  await d2.stop();
});

test("0.7.6 daemon: default fill watch reads /api/swaps/<id> once no watcher runs; a close record or held row is not a release", async () => {
  const j = memoryJournal();
  let row = { offer_id: ROFFER, state: "held", payment_attestations: 5 };
  const mp = mock({ intents: [], offer: () => row });
  let sleeps = 0;
  const d = swapDaemon(mp, { journal: j, feed: false, autoSign: false, autoPay: false, fillPollMs: 1,
    sleep: async () => { sleeps++; if (sleeps === 2) row = { epoch: 900, escrow_refunds: [] }; if (sleeps === 3) row = { offer_id: ROFFER, state: "filled", fill_txids: [TX] }; await tick(); } });
  await d.ready;
  await d.watchMaker(ROFFER);   // autoSign: false stops the maker watcher at once, so the daemon's own fill read takes over
  assert.ok(await until(() => j.entries().some((r) => r.kind === "fill")), "the release on /api/swaps/<id> is seen");
  const fills = j.entries().filter((r) => r.kind === "fill");
  assert.equal(fills.length, 1); assert.equal(fills[0].state, "released");
  assert.ok(sleeps >= 3, "the held row and the close record did not count as a release");
  assert.ok(mp.seen.every(([, p]) => !/close/.test(p)), "no close record route is read");
  await d.stop();
  // fillCheck: false opts out of fill watching (no /api/swaps reads by the daemon)
  const mp2 = mock({ intents: [], offer: row });
  const d2 = swapDaemon(mp2, { journal: memoryJournal(), feed: false, autoSign: false, fillCheck: false });
  await d2.watchMaker(ROFFER); await tick(); await tick();
  assert.equal(mp2.seen.filter(([, p]) => p.startsWith("/api/swaps/")).length, 0);
  await d2.stop();
  // a pushed fill response marks the offer filled
  const j3 = memoryJournal();
  const d3 = swapDaemon(mock({ intents: [], offer: { state: "open" } }), { journal: j3, feed: false, autoSign: false, fillCheck: false });
  await d3.watchMaker(ROFFER);
  d3.notify({ type: "fill_response", offer: ROFFER, fillResponse: { httpStatus: 200 }, book: [{ id: ROFFER, state: "open" }] });
  assert.ok(await until(() => j3.entries().some((r) => r.kind === "fill" && r.state === "fill_response")));
  await d3.stop();
});
