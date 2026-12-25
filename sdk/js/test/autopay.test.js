// 0.7.4 taker auto-pay, risk limits and kill switch, scoped pending receipts, fill beats book, fast poll and push. Offline: mock minepoa.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as P from "../src/autopay.js";
import * as A from "../src/autosign.js";
import { riskLimits, RISK_DEFAULTS, KILL_SWITCH_ENV } from "../src/risk.js";
import { scopePendingReceipts, fillBeatsBook } from "../src/intents.js";
import { memoryLockStore } from "../src/flow.js";
import { nodeFileExists } from "../src/keys-file.js";

const V = JSON.parse(readFileSync(new URL("./fixtures/selfcustody_vectors.json", import.meta.url), "utf8"));
const R = V.receipt;
const OFFER = R.offerId;
const NOW = 1796500000_000;
const offerRow = (extra = {}) => ({ offer_id: OFFER, state: "held", ...R.offer, ...extra });
const intent = (extra = {}) => ({ ref: R.ref, taker: R.taker, receipt_ready: true, broadcast: false, created: 1796404907, recv_sig: R.recvSig, ...extra });
function mockMinepoa(state) {
  const seen = [];
  const pick = (v) => (typeof v === "function" ? v() : v);
  return {
    seen,
    async read(path) {
      seen.push(["GET", path]);
      const r = pick(path.startsWith("/api/swap-intents/") ? state.intents : path.startsWith("/api/swaps/") ? state.offer : undefined);
      if (r instanceof Error) throw r;
      if (r === undefined) { const e = new Error("HTTP 404"); e.status = 404; throw e; }
      return r;
    },
  };
}
function payer() { const calls = []; return { calls, async pay(p) { calls.push(p); return { txid: "SIG1" }; } }; }
const instant = () => Promise.resolve();
const noKill = riskLimits({ env: {} });
const base = (extra = {}) => ({ offer: OFFER, terms: R.offer, ref: R.ref, taker: R.taker, receipt: R.recvSig, sleep: instant, now: () => NOW, maxPolls: 3, risk: riskLimits({ env: {} }), ...extra });

test("0.7.4 auto-pay is ON and live when a payer is supplied: pays once on a verifying receipt with exact terms", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const py = payer();
  const s = await P.autoPayReceipts(mp, base({ payer: py })).done;
  assert.equal(s.reason, "paid");
  assert.equal(s.dryRun, false);
  assert.equal(py.calls.length, 1);
  const p = py.calls[0];
  assert.equal(p.kind, "taker-auto-pay");
  assert.equal(p.payTo, R.offer.want.to);
  assert.equal(Number(p.amount), 0.01);
  assert.equal(p.ref, R.ref);
  assert.equal(p.receiptVerified, true);
});

test("0.7.4 auto-pay opt-out and no payer: no payment, no reads", async () => {
  P.resetAutoPayDedupe();
  for (const o of [{ autoPay: false, payer: payer() }, { enabled: false, payer: payer() }]) {
    const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
    const s = await P.autoPayReceipts(mp, base(o)).done;
    assert.equal(s.reason, "disabled");
    assert.equal(o.payer.calls.length, 0);
    assert.equal(mp.seen.length, 0);
  }
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const s = await P.autoPayReceipts(mp, base()).done;
  assert.equal(s.reason, "no_payer");
  assert.equal(mp.seen.length, 0);
});

test("0.7.4 auto-pay explicit dryRun: true wins: reports and pays nothing", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const py = payer(); const dry = [];
  await P.autoPayReceipts(mp, base({ payer: py, dryRun: true, onDryRun: (e) => dry.push(e) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(dry.length, 1);
});

test("0.7.4 auto-pay never pays without a verifying receipt", async () => {
  P.resetAutoPayDedupe();
  const bad = R.recvSig.slice(0, -2) + (R.recvSig.endsWith("1") ? "22" : "11");
  const mp = mockMinepoa({ intents: [intent({ recv_sig: bad })], offer: offerRow() });
  const py = payer(); const skips = [];
  await P.autoPayReceipts(mp, base({ payer: py, receipt: bad, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.ok(skips.includes("receipt_not_verified"), skips.join(","));
});

test("0.7.4 auto-pay: not ready, terms mismatch, ref not on offer all skip", async () => {
  P.resetAutoPayDedupe();
  const cases = [
    [{ intents: [intent({ receipt_ready: false })], offer: offerRow() }, "not_ready"],
    [{ intents: [intent()], offer: offerRow({ want: { ...R.offer.want, amount: "0.020000000" } }) }, "terms_mismatch"],
    [{ intents: [intent({ ref: "otherRef" })], offer: offerRow() }, "ref_not_on_offer"],
  ];
  for (const [st, why] of cases) {
    const py = payer(); const skips = [];
    await P.autoPayReceipts(mockMinepoa(st), base({ payer: py, maxPolls: 1, onSkip: (e) => skips.push(e.reason) })).done;
    assert.equal(py.calls.length, 0, why);
    assert.ok(skips.includes(why), `${why}: ${skips.join(",")}`);
  }
});

test("0.7.4 auto-pay: one payment per ref across watchers, lock store and journal", async () => {
  P.resetAutoPayDedupe();
  const lock = memoryLockStore();
  const rows = []; const journal = { append: (r) => rows.push(r), entries: () => rows };
  const py = payer();
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, lock, journal })).done;
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, lock, journal })).done;
  assert.equal(py.calls.length, 1);
  // a restart (process map cleared) still refuses: journal and lock hold
  P.resetAutoPayDedupe();
  const skips = [];
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, journal, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 1);
  assert.ok(skips.includes("duplicate_ref"));
  assert.ok(rows.some((r) => r.kind === "pay_done" || r.kind === "pay_attempt"));
});

test("0.7.4 auto-pay: a payer that throws is unknown and never re-paid", async () => {
  P.resetAutoPayDedupe();
  let n = 0;
  const py = { async pay() { n += 1; throw new Error("rpc timeout"); } };
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, maxPolls: 5 })).done;
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, maxPolls: 5 })).done;
  assert.equal(n, 1);
});

test("0.7.4 auto-pay refuses key-carrying payers", () => {
  assert.throws(() => P.checkPayerHook({ pay() {}, secretKey: "x" }), /key material/);
  assert.throws(() => P.autoPayReceipts(mockMinepoa({}), base({ payer: { pay() {}, privateKey: "x" } })), /key material/);
});

test("0.7.4 auto-pay respects the risk gate and kill switch", async () => {
  P.resetAutoPayDedupe();
  const py = payer(); const skips = [];
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, risk: riskLimits({ env: { [KILL_SWITCH_ENV]: "1" } }), maxPolls: 1, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.ok(skips.includes("kill_switch"));
  P.resetAutoPayDedupe();
  const skips2 = [];
  await P.autoPayReceipts(mockMinepoa({ intents: [intent()], offer: offerRow() }), base({ payer: py, risk: riskLimits({ env: {}, limits: { perTradeNative: { SOL: 0.001 } } }), maxPolls: 1, onSkip: (e) => skips2.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.ok(skips2.includes("risk_limit"));
});

test("0.7.4 risk limits are ON by default with conservative caps; native caps when USD is unknown", async () => {
  const g = riskLimits({ env: {} });
  assert.equal(RISK_DEFAULTS.perTradeUsd, 25);
  assert.equal(RISK_DEFAULTS.dailyUsd, 100);
  assert.equal((await g.check({ kind: "payment", usd: 10 })).ok, true);
  assert.equal((await g.check({ kind: "payment", usd: 30 })).reasons[0].code, "per_trade_cap");
  assert.equal((await g.check({ kind: "payment", asset: "SOL", amount: 0.00003 })).ok, true);
  assert.equal((await g.check({ kind: "payment", asset: "SOL", amount: 0.5 })).reasons[0].code, "per_trade_cap");
  assert.equal((await g.check({ kind: "payment" })).reasons[0].code, "usd_unknown");
  for (let i = 0; i < 4; i++) g.record({ kind: "payment", asset: "SOL", amount: 0.25 });
  assert.equal((await g.check({ kind: "payment", asset: "SOL", amount: 0.1 })).reasons[0].code, "daily_cap");
  assert.equal((await g.check({ kind: "offer", usd: 1, openOffers: 5 })).reasons[0].code, "max_open_offers");
  const bands = riskLimits({ env: {}, limits: { inventoryBands: { SOL: { min: 0.01 } } } });
  assert.equal((await bands.check({ kind: "payment", usd: 1, asset: "SOL", balanceAfter: 0.005 })).reasons[0].code, "inventory_below_min");
  assert.equal((await riskLimits({ env: {}, limits: false }).check({ kind: "payment", usd: 1e9 })).ok, true);
});

test("0.7.4 kill switch is armed: env, file and API halt; killSwitch: false disarms", async () => {
  assert.equal((await riskLimits({ env: { [KILL_SWITCH_ENV]: "1" } }).check({ kind: "take", usd: 1 })).killed, true);
  const dir = mkdtempSync(join(tmpdir(), "kill-"));
  const f = join(dir, "KILL");
  const g = riskLimits({ env: {}, killFile: f, fileExists: nodeFileExists });
  assert.equal((await g.check({ kind: "take", usd: 1 })).ok, true);
  writeFileSync(f, "");
  assert.equal((await g.check({ kind: "take", usd: 1 })).killed, true);
  const h = riskLimits({ env: {} });
  h.kill("test");
  assert.equal((await h.check({ kind: "offer", usd: 1 })).reasons[0].code, "kill_switch");
  h.resume();
  assert.equal((await h.check({ kind: "offer", usd: 1 })).ok, true);
  assert.equal((await riskLimits({ env: { [KILL_SWITCH_ENV]: "1" }, killSwitch: false }).check({ kind: "offer", usd: 1 })).ok, true);
});

test("0.7.4 scopePendingReceipts: one offer, skips already signed, ignores other offers", () => {
  const other = "a".repeat(64);
  const checkin = { pending: [{ offer: OFFER, ref: "r1" }, { offer: OFFER, ref: "r2" }, { offer: other, ref: "r3" }] };
  const s = scopePendingReceipts({ checkin, offer: OFFER, intents: [{ ref: "r1", receipt_ready: true }, { ref: "r2", receipt_ready: false }] });
  assert.equal(s.scoped, true);
  assert.equal(s.toSign.length, 1);
  assert.equal(s.toSign[0].ref, "r2");
  assert.equal(s.alreadySigned.length, 1);
  assert.equal(s.otherOffers.length, 1);
  assert.equal(s.sent, false);
  assert.equal(scopePendingReceipts({ checkin }).scoped, false);
});

test("0.7.4 fillBeatsBook: a 200 fill wins over a stale book listing", () => {
  const book = { pairs: [{ asks: [{ id: OFFER, state: "open" }] }] };
  const a = fillBeatsBook({ offer: OFFER, fillResponse: { httpStatus: 200, body: { ok: true } }, book });
  assert.equal(a.filled, true); assert.equal(a.state, "filled"); assert.equal(a.bookStale, true);
  const b = fillBeatsBook({ offer: OFFER, fillResponse: { httpStatus: 503 }, book });
  assert.equal(b.filled, false); assert.equal(b.state, "open");
  assert.equal(fillBeatsBook({ offer: OFFER, fillResponse: { status: "accepted" }, book: [] }).filled, true);
});

test("0.7.4 auto-sign fast poll after the first intent, and notify() wakes a sleeping watcher", async () => {
  A.resetAutoSignDedupe();
  const delays = [];
  let wakeCalls = 0;
  const mp = mockMinepoa({ intents: [intent({ receipt_ready: false }), intent({ ref: "r2", taker: "poa1Other", receipt_ready: false })], offer: offerRow({ state: "open" }) });
  const sleep = (ms) => { delays.push(ms); return Promise.resolve(); };
  await A.autoSignReceipts(mp, { offer: OFFER, terms: R.offer, sleep, now: () => NOW, maxPolls: 3, fastPollMs: 1500, stopWhenSigned: true, dryRun: true }).done;
  assert.ok(delays.length >= 1);
  assert.ok(delays.every((d) => d === 1500), delays.join(","));
  // notify during a long sleep
  A.resetAutoSignDedupe();
  const mp2 = mockMinepoa({ intents: [], offer: offerRow({ state: "open" }) });
  const never = (ms, signal) => new Promise((r) => { wakeCalls += 1; signal?.addEventListener?.("abort", r, { once: true }); });
  const h = A.autoSignReceipts(mp2, { offer: OFFER, terms: R.offer, sleep: never, now: () => NOW, maxPolls: 2, dryRun: true });
  await new Promise((r) => setTimeout(r, 20));
  h.notify({ type: "intent" });
  const s = await h.done;
  assert.equal(s.reason, "max_polls");
  assert.equal(wakeCalls, 1);
});

test("0.7.4 auto-pay notify() before the sleep is not lost", async () => {
  P.resetAutoPayDedupe();
  let reads = 0;
  const mp = mockMinepoa({ intents: () => { reads += 1; return [intent({ receipt_ready: false })]; }, offer: offerRow() });
  const never = (ms, signal) => new Promise((r) => signal?.addEventListener?.("abort", r, { once: true }));
  const h = P.autoPayReceipts(mp, base({ payer: payer(), sleep: never, maxPolls: 2, onPoll: () => h && h.notify({ type: "receipt_ready" }) }));
  const s = await h.done;
  assert.equal(s.reason, "max_polls");
  assert.equal(reads, 2);
});

// WS32 test 5 (item 1): a do_not_pay on the readReceipt result blocks the payer even when a receipt sig is already known on the receipt
// option and the intent row (the documented probe: receipt is the recv_sig string, the intent row carries recv_sig, readReceipt reports do_not_pay).
test("WS32 test 5: auto-pay reads do_not_pay from readReceipt even when a sig is already known (item 1)", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent({ recv_sig: R.recvSig })], offer: offerRow() });
  const py = payer();
  const skips = [];
  const s = await P.autoPayReceipts(mp, base({ payer: py, receipt: R.recvSig,
    readReceipt: async () => ({ recv_sig: R.recvSig, do_not_pay: true }), onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(s.paidRefs.length, 0);
  assert.ok(skips.includes("do_not_pay"));
});

// WS32 test 5 (item 2): a passed hold_until on the receipt source blocks the payer, offer far from expiry (hold_until can pass while more than 900 s remain).
test("WS32 test 5: auto-pay fails closed on a passed hold_until (item 2)", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const py = payer();
  const skips = [];
  const nowS = Math.floor(NOW / 1000);   // NOW is 1796500000 s, offer expires_ts 1796600000: ~100000 s to expiry, far from the 900 s cutoff
  const s = await P.autoPayReceipts(mp, base({ payer: py, receipt: { recv_sig: R.recvSig, hold_until: nowS - 100 }, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(s.paidRefs.length, 0);
  assert.ok(skips.includes("hold_passed"));
});

// WS32 test 5: inside the v1 900 s cutoff auto-pay skips offer_expiring and stops.
test("WS32 test 5: auto-pay skips offer_expiring inside the v1 900 s cutoff and stops", async () => {
  P.resetAutoPayDedupe();
  const lateNow = (1796600000 - 800) * 1000;   // 800 s left before the offer's expires_ts
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const py = payer();
  const skips = [];
  const s = await P.autoPayReceipts(mp, base({ payer: py, now: () => lateNow, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(s.reason, "offer_expiring");
  assert.ok(skips.includes("offer_expiring"));
});

// WS32 test 5: the re-read right before paying also fails closed when do_not_pay appears only on the second readReceipt.
test("WS32 test 5: the re-read right before paying fails closed on do_not_pay (item 1, re-read path)", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent({ recv_sig: R.recvSig })], offer: offerRow() });
  const py = payer();
  let n = 0;
  const readReceipt = async () => { n += 1; return n <= 1 ? { recv_sig: R.recvSig } : { recv_sig: R.recvSig, do_not_pay: true }; };
  const skips = [];
  const s = await P.autoPayReceipts(mp, base({ payer: py, receipt: null, readReceipt, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(s.paidRefs.length, 0);
  assert.ok(skips.includes("do_not_pay"));
});

// WS32 r2 (item 1, fail closed): a readReceipt hook that THROWS while a recv_sig is already present on both the receipt option and the intent
// row must never let the payer run. A thrown read hook means the receipt is unreadable, so auto-pay fails closed with receipt_unreadable.
test("WS32 r2: readReceipt throws with a known sig -> payer never called, skip receipt_unreadable not paid", async () => {
  P.resetAutoPayDedupe();
  const mp = mockMinepoa({ intents: [intent({ recv_sig: R.recvSig })], offer: offerRow() });
  const py = payer();
  const skips = [];
  const s = await P.autoPayReceipts(mp, base({ payer: py, receipt: R.recvSig,
    readReceipt: async () => { throw new Error("receipt store down"); }, onSkip: (e) => skips.push(e.reason) })).done;
  assert.equal(py.calls.length, 0);
  assert.equal(s.paidRefs.length, 0);
  assert.ok(skips.includes("receipt_unreadable"));
  assert.ok(!skips.includes("paid"));
  assert.notEqual(s.reason, "paid");
  assert.ok(P.AUTO_PAY_SKIP_REASONS.includes("receipt_unreadable"));
});
