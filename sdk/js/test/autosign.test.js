// 0.7.2 maker auto-sign (on by default when a signer is supplied). Offline: fixture offer terms and receipt signature from the minepoa self-custody CLI vectors, a mock minepoa.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as A from "../src/autosign.js";

const V = JSON.parse(readFileSync(new URL("./fixtures/selfcustody_vectors.json", import.meta.url), "utf8"));
const R = V.receipt;
const OFFER = R.offerId;
const NOW = 1796500000_000;   // before expires_ts 1796600000
const offerRow = (extra = {}) => ({ offer_id: OFFER, state: "open", ...R.offer, ...extra });
const intent = (extra = {}) => ({ ref: R.ref, taker: R.taker, receipt_ready: false, broadcast: false, created: 1796404907, ...extra });

function mockMinepoa(state) {
  const seen = [];
  const pick = (v) => (typeof v === "function" ? v() : v);
  return {
    baseUrl: "https://minepoa.com", seen,
    async read(path) {
      seen.push(["GET", path]);
      const r = pick(path.startsWith("/api/swap-intents/") ? state.intents : path.startsWith("/api/swaps/") ? state.offer : undefined);
      if (r instanceof Error) throw r;
      if (r === undefined) { const e = new Error("HTTP 404"); e.status = 404; throw e; }
      return r;
    },
    async request(method, path, o = {}) {
      seen.push([method, path, o.body]);
      const r = pick(state.post);
      if (r instanceof Error) throw r;
      return r ?? { ok: true, offer: OFFER, ref: R.ref, receipt_ready: true };
    },
  };
}
const posts = (mp) => mp.seen.filter((x) => x[0] === "POST");
function signer(sig = R.recvSig) { const calls = []; return { address: R.signedBy, calls, async sign(p) { calls.push(p); return sig; } }; }
const instantSleep = () => Promise.resolve();
const base = { offer: OFFER, terms: R.offer, enabled: true, sleep: instantSleep, now: () => NOW, maxPolls: 1 };

test("0.7.2 auto-sign is on by default when a signer is supplied: signs and posts live", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sg = signer();
  const signed = [];
  const h = A.autoSignReceipts(mp, { offer: OFFER, terms: R.offer, signer: sg, sleep: instantSleep, now: () => NOW, maxPolls: 5, onSigned: (e) => signed.push(e) });
  const s = await h.done;
  assert.equal(s.reason, "signed");
  assert.equal(s.dryRun, false);
  assert.equal(sg.calls.length, 1);
  assert.equal(posts(mp).length, 1);
  assert.equal(signed.length, 1);
});

test("0.7.2 opt-out: autoSign: false and enabled: false do no reads", async () => {
  A.resetAutoSignDedupe();
  const skips = [];
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const h = A.autoSignReceipts(mp, { ...base, autoSign: false, onSkip: (e) => skips.push(e.reason) });
  const s = await h.done;
  assert.equal(s.reason, "disabled");
  assert.deepEqual(skips, ["opted_out"]);
  assert.equal(mp.seen.length, 0);
  const mp2 = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const skips2 = [];
  await A.autoSignReceipts(mp2, { ...base, enabled: false, onSkip: (e) => skips2.push(e.reason) }).done;
  assert.deepEqual(skips2, ["opted_out"]);
  assert.equal(mp2.seen.length, 0);
});

test("0.7.2 no signer: skip no_signer and do no reads when live", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const skips = [];
  const h = A.autoSignReceipts(mp, { offer: OFFER, terms: R.offer, sleep: instantSleep, now: () => NOW, maxPolls: 1, onSkip: (e) => skips.push(e.reason) });
  const s = await h.done;
  assert.equal(s.reason, "no_signer");
  assert.deepEqual(skips, ["no_signer"]);
  assert.equal(mp.seen.length, 0);
});

test("0.7.1 exactly one intent: signs once and posts once (live)", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sg = signer();
  const signed = [];
  const h = A.autoSignReceipts(mp, { ...base, maxPolls: 5, signer: sg, live: true, onSigned: (e) => signed.push(e) });
  const s = await h.done;
  assert.equal(s.reason, "signed");
  assert.equal(sg.calls.length, 1);
  assert.equal(sg.calls[0].message, R.message);
  assert.equal(posts(mp).length, 1);
  assert.deepEqual(posts(mp)[0][2], { offer: OFFER, ref: R.ref, recv_sig: R.recvSig });
  assert.equal(signed.length, 1);
  assert.equal(signed[0].verified, true);
  // a second watcher in the same process never signs the same ref again
  const mp2 = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sg2 = signer();
  const skips = [];
  await A.autoSignReceipts(mp2, { ...base, signer: sg2, live: true, onSkip: (e) => skips.push(e.reason) }).done;
  assert.equal(sg2.calls.length, 0);
  assert.equal(posts(mp2).length, 0);
  assert.deepEqual(skips, ["duplicate_ref"]);
});

test("0.7.2 dryRun: true still signs nothing and posts nothing", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sg = signer();
  const dry = [];
  const h = A.autoSignReceipts(mp, { ...base, maxPolls: 3, signer: sg, dryRun: true, onDryRun: (e) => dry.push(e) });
  const s = await h.done;
  assert.equal(s.dryRun, true);
  assert.equal(sg.calls.length, 0);
  assert.equal(posts(mp).length, 0);
  assert.equal(dry.length, 1);
  assert.equal(dry[0].message, R.message);
});

test("0.7.1 two intents: skip multiple_intents, no signing", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent(), intent({ ref: "otherRef", taker: R.maker })], offer: offerRow() });
  const sg = signer();
  const skips = [];
  await A.autoSignReceipts(mp, { ...base, signer: sg, live: true, onSkip: (e) => skips.push(e.reason) }).done;
  assert.deepEqual(skips, ["multiple_intents"]);
  assert.equal(sg.calls.length, 0);
  assert.equal(posts(mp).length, 0);
});

test("0.7.1 terms mismatch (want amount changed on the live offer): skip terms_mismatch", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow({ want: { ...R.offer.want, amount: "0.020000000" } }) });
  const sg = signer();
  const skips = [];
  await A.autoSignReceipts(mp, { ...base, signer: sg, live: true, onSkip: (e) => skips.push(e) }).done;
  assert.equal(skips[0].reason, "terms_mismatch");
  assert.deepEqual(skips[0].mismatches, ["wantAmount"]);
  assert.equal(sg.calls.length, 0);
  assert.equal(posts(mp).length, 0);
});

test("0.7.1 already receipt_ready: skip already_ready and stop", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent({ receipt_ready: true })], offer: offerRow() });
  const sg = signer();
  const skips = [];
  const s = await A.autoSignReceipts(mp, { ...base, maxPolls: 4, signer: sg, live: true, onSkip: (e) => skips.push(e.reason) }).done;
  assert.deepEqual(skips, ["already_ready"]);
  assert.equal(s.reason, "already_ready");
  assert.equal(sg.calls.length, 0);
});

test("0.7.1 zero intents: skip no_intent; expired and not open offers skip", async () => {
  A.resetAutoSignDedupe();
  const skips = [];
  await A.autoSignReceipts(mockMinepoa({ intents: [], offer: offerRow() }), { ...base, signer: signer(), live: true, onSkip: (e) => skips.push(e.reason) }).done;
  await A.autoSignReceipts(mockMinepoa({ intents: [intent()], offer: offerRow({ expires_ts: 1796400000 }) }), { ...base, signer: signer(), live: true, onSkip: (e) => skips.push(e.reason) }).done;
  await A.autoSignReceipts(mockMinepoa({ intents: [intent()], offer: offerRow({ state: "cancelled" }) }), { ...base, signer: signer(), live: true, onSkip: (e) => skips.push(e.reason) }).done;
  assert.deepEqual(skips, ["no_intent", "expired", "offer_not_open"]);
});

test("0.7.1 warming: skip warming and back off using retry_after, capped", async () => {
  A.resetAutoSignDedupe();
  const warm = new Error("HTTP 503"); warm.status = 503; warm.body = { error: "warming up", code: "warming", retry_after_s: 20 };
  const mp = mockMinepoa({ intents: warm, offer: offerRow() });
  const delays = [];
  const skips = [];
  await A.autoSignReceipts(mp, { ...base, maxPolls: 3, signer: signer(), live: true, sleep: async (ms) => { delays.push(ms); }, onSkip: (e) => skips.push(e.reason) }).done;
  assert.deepEqual(skips, ["warming"]);   // repeated identical skips are reported once
  assert.equal(delays.length, 2);
  for (const d of delays) assert.ok(d >= 20000 && d <= A.AUTO_SIGN_MAX_BACKOFF_MS, String(d));
});

test("0.7.1 unknown post outcome: re-reads swap-intents and never re-posts", async () => {
  A.resetAutoSignDedupe();
  const timeout = new Error("request timed out");
  let reads = 0;
  const mp = mockMinepoa({ intents: () => { reads += 1; return [intent()]; }, offer: offerRow(), post: timeout });
  const sg = signer();
  const skips = [];
  await A.autoSignReceipts(mp, { ...base, maxPolls: 4, signer: sg, live: true, onSkip: (e) => skips.push(e) }).done;
  assert.equal(posts(mp).length, 1);
  assert.equal(sg.calls.length, 1);
  assert.equal(skips[0].reason, "post_unknown");
  assert.equal(skips[0].reread.read, true);
  assert.ok(reads >= 3, `intents reads ${reads}`);
});

test("0.7.1 signer carrying key material is refused; stop() ends the loop", async () => {
  A.resetAutoSignDedupe();
  assert.throws(() => A.autoSignReceipts(mockMinepoa({}), { ...base, signer: { ...signer(), seed: "x" } }), /key material/);
  let n = 0;
  const mp = mockMinepoa({ intents: [], offer: offerRow() });
  const h = A.autoSignReceipts(mp, { ...base, maxPolls: null, signer: signer(), sleep: async () => { n += 1; if (n === 2) h.stop(); } });
  const s = await h.done;
  assert.equal(s.reason, "stopped");
  assert.ok(s.polls <= 3);
});

test("0.7.2 submitSignedTx auto-starts the watcher after an accepted swap-offer when receiptSigner is supplied", async () => {
  A.resetAutoSignDedupe();
  const { submitSignedTx } = await import("../src/selfcustody.js");
  const offer = V.offer.body;
  const mp = mockMinepoa({
    "POST /api/submit": { ok: true, id: V.offer.txid },
    intents: [intent()],
    offer: { offer_id: V.offer.txid, state: "open", maker: offer.from, amount: offer.amount, want: offer.want, expires_ts: offer.expires_ts, cid: offer.cid },
  });
  const sg = signer();
  const r = await submitSignedTx(mp, offer, { dryRun: false, approve: () => true, receiptSigner: sg, autoSignOptions: { sleep: instantSleep, now: () => NOW, maxPolls: 1, dryRun: true } });
  assert.equal(r.status, "accepted");
  assert.equal(r.autoSignStarted, true);
  assert.ok(r.autoSign && typeof r.autoSign.stop === "function");
  const summary = await r.autoSign.done;
  assert.equal(summary.dryRun, true);
  assert.ok(summary.polls >= 1);
  assert.equal(posts(mp).filter((x) => x[1] === "/api/swap-receipt").length, 0);
  r.autoSign.stop();
  const skipped = await submitSignedTx(mp, offer, { dryRun: false, approve: () => true, receiptSigner: sg, autoSign: false });
  assert.equal(skipped.autoSignStarted, false);
  assert.equal(skipped.autoSign, null);
  const noSigner = await submitSignedTx(mp, offer, { dryRun: false, approve: () => true });
  assert.equal(noSigner.autoSignStarted, false);
  assert.match(noSigner.autoSignHint, /autoSignReceipts/);
});

// WS32 test 9: the v1 900 s receipt cutoff on auto-sign. Inside the window the watcher skips receipt_cutoff and never signs; outside it signs
// and posts as before. The receipt signature is independent of the clock, so only now() moves between the two cases (item 5 cutoff logic).
test("WS32 test 9: auto-sign skips receipt_cutoff inside the window and never signs; outside it signs", async () => {
  A.resetAutoSignDedupe();
  const EXP = R.offer.expires_ts;
  const inside = (EXP - 800) * 1000, outside = (EXP - 901) * 1000;
  const mpIn = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sgIn = signer();
  const skips = [];
  const sIn = await A.autoSignReceipts(mpIn, { offer: OFFER, terms: R.offer, signer: sgIn, sleep: instantSleep, now: () => inside, maxPolls: 1, onSkip: (e) => skips.push(e.reason) }).done;
  assert.equal(sgIn.calls.length, 0);
  assert.equal(sIn.reason, "receipt_cutoff");
  assert.ok(skips.includes("receipt_cutoff"));
  const mpOut = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sgOut = signer();
  const sOut = await A.autoSignReceipts(mpOut, { offer: OFFER, terms: R.offer, signer: sgOut, sleep: instantSleep, now: () => outside, maxPolls: 5 }).done;
  assert.equal(sOut.reason, "signed");
  assert.equal(sgOut.calls.length, 1);
  assert.equal(posts(mpOut).length, 1);
});

// WS32 test 9: a post rejected with 409 offer_expired is a terminal refusal: the watcher stops and never re-posts.
test("WS32 test 9: a post 409 offer_expired is a terminal refusal, never re-posted", async () => {
  A.resetAutoSignDedupe();
  const err = Object.assign(new Error("gone"), { status: 409, body: { reason: "offer_expired" } });
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow(), post: err });
  const sg = signer();
  const skips = [];
  const s = await A.autoSignReceipts(mp, { offer: OFFER, terms: R.offer, signer: sg, sleep: instantSleep, now: () => NOW, maxPolls: 5, onSkip: (e) => skips.push(e) }).done;
  assert.equal(sg.calls.length, 1);
  assert.equal(posts(mp).length, 1);
  assert.equal(s.reason, "post_rejected");
  const pr = skips.find((e) => e.reason === "post_rejected");
  assert.ok(pr && pr.refusal && pr.refusal.reason === "offer_expired");
});
