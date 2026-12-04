// 0.7.1 maker opt-in auto-sign. Offline: fixture offer terms and receipt signature from the minepoa self-custody CLI vectors, a mock minepoa.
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

test("0.7.1 auto-sign is off by default: no reads, opt_in_required", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const skips = [];
  const h = A.autoSignReceipts(mp, { ...base, enabled: false, onSkip: (e) => skips.push(e.reason) });
  const s = await h.done;
  assert.equal(s.reason, "disabled");
  assert.deepEqual(skips, ["opt_in_required"]);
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

test("0.7.1 dry run (default when opted in) signs nothing and posts nothing", async () => {
  A.resetAutoSignDedupe();
  const mp = mockMinepoa({ intents: [intent()], offer: offerRow() });
  const sg = signer();
  const dry = [];
  const h = A.autoSignReceipts(mp, { ...base, maxPolls: 3, signer: sg, onDryRun: (e) => dry.push(e) });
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
