// S11.5 extension item 9 (poascan #323): makerOfferPlan({ v2: true }) builds a swap v2 (attested release) maker offer. v2 omitted is
// byte-identical to before; a v2 plan adds the version, the attested marker, the node minimums it checked and a ready-to-send hosted
// or self-custody request. Pure: nothing here signs, holds a key or pays.
import { test } from "node:test";
import assert from "node:assert/strict";
import { makerOfferPlan, OFFER_TTL } from "../src/index.js";

const ADDR = "5xMySolAddr";

test("v2 omitted is byte-identical to the v1 plan (no v2 keys)", () => {
  const a = makerOfferPlan({ pair: "SOL-solana", poa: 1000, wantAmount: 0.5, verifiedAddress: ADDR });
  assert.equal(a.ok, true);
  for (const k of ["version", "release", "request", "minWant", "minGive", "custodyMode"]) assert.equal(k in a, false, `v1 plan leaked ${k}`);
  assert.equal(a.ttlSeconds, OFFER_TTL.default);
  // the v1 numeric minGive opt-in is unchanged
  const below = makerOfferPlan({ pair: "SOL-solana", poa: 0.5, wantAmount: 0.5, verifiedAddress: ADDR, minGive: 1 });
  assert.equal(below.ok, false);
  assert.ok(below.reasons.some((r) => r.code === "v2_give_below_min"));
});

test("v2 hosted plan: version, attested, explicit asset, Idempotency-Key slot, 1 h default ttl", () => {
  const p = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true });
  assert.equal(p.ok, true);
  assert.equal(p.version, 2);
  assert.equal(p.release, "attested");
  assert.equal(p.custodyMode, "hosted");
  assert.equal(p.ttlSeconds, 3600);
  assert.deepEqual(p.request, {
    custody: "hosted", method: "GET", path: "/api/hosted/swap-offer",
    query: { amount: "1000", chain: "solana", asset: "SOL", want_amount: "0.5", to: ADDR, ttl: 3600, v: 2 },
    headers: { "Idempotency-Key": null },
  });
  // money is a string, never a float
  assert.equal(typeof p.request.query.amount, "string");
  assert.equal(typeof p.request.query.want_amount, "string");
  assert.deepEqual(p.minGive, { asset: "POA", amount: "1", source: "default" });
  assert.equal(p.minWant.amount, "0.001");
  // step 3 confirms via the explorer tx body, not the v1 /status
  assert.match(p.steps[3].note, /api\/explorer\/tx/);
  assert.match(p.steps[3].note, /v: 2 and release: attested/);
});

test("v2 hosted carries the caller's Idempotency-Key into the header slot", () => {
  const p = makerOfferPlan({ pair: "ETH-base", poa: "5", wantAmount: "0.001", verifiedAddress: "0xabc", v2: true, idempotencyKey: "offer-1" });
  assert.equal(p.ok, true);
  assert.equal(p.request.headers["Idempotency-Key"], "offer-1");
  assert.equal(p.request.query.chain, "base");
  assert.equal(p.request.query.asset, "ETH");
});

test("v2 self-custody needs nowTs and builds the unsigned swap-offer body with expires_ts", () => {
  const miss = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, custody: "self_custody" });
  assert.equal(miss.ok, false);
  assert.ok(miss.reasons.some((r) => r.code === "no_offer_ts"));
  assert.equal(miss.request, null);
  const p = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, custody: "self_custody", nowTs: 1000, ttlSeconds: 3600 });
  assert.equal(p.ok, true);
  assert.deepEqual(p.request, {
    custody: "self_custody",
    body: { type: "swap-offer", amount: "1000", chain: "solana", asset: "SOL", want_amount: "0.5", to: ADDR, expires_ts: 4600, v: 2, release: "attested" },
  });
});

test("v2 refuses a give below the minimum, a non-native want and a want below the minimum", () => {
  const give = makerOfferPlan({ pair: "SOL-solana", poa: "0.5", wantAmount: "0.5", verifiedAddress: ADDR, v2: true });
  assert.equal(give.ok, false);
  assert.ok(give.reasons.some((r) => r.code === "v2_give_below_min"));
  assert.equal(give.request, null);
  const nonNative = makerOfferPlan({ pair: "USDC-solana", poa: "1000", wantAmount: "5", verifiedAddress: ADDR, v2: true });
  assert.equal(nonNative.ok, false);
  assert.ok(nonNative.reasons.some((r) => r.code === "v2_non_native_want"));
  const wantMin = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.0005", verifiedAddress: ADDR, v2: true });
  assert.equal(wantMin.ok, false);
  assert.ok(wantMin.reasons.some((r) => r.code === "v2_want_below_min"));
});

test("v2 give must be a decimal string: a fractional number is refused, a whole-POA integer is accepted", () => {
  const frac = makerOfferPlan({ pair: "SOL-solana", poa: 1000.5, wantAmount: "0.5", verifiedAddress: ADDR, v2: true });
  assert.equal(frac.ok, false);
  assert.ok(frac.reasons.some((r) => r.code === "v2_give_must_be_string"));
  const whole = makerOfferPlan({ pair: "SOL-solana", poa: 1000, wantAmount: "0.5", verifiedAddress: ADDR, v2: true });
  assert.equal(whole.ok, true);
  assert.equal(whole.request.query.amount, "1000");
});

test("v2 warns when the lifetime is inside the intent cutoff and caps the hosted ttl at 24 h", () => {
  const cutoff = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, ttlSeconds: 800 });
  assert.equal(cutoff.ok, true);
  assert.ok(cutoff.warnings.some((w) => w.code === "v2_cutoff_unreachable"));
  // no v1 short_expiry / under_24h noise on a v2 plan
  assert.equal(cutoff.warnings.some((w) => w.code === "short_expiry" || w.code === "under_24h"), false);
  const over = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, ttlSeconds: 90000 });
  assert.equal(over.ok, false);
  assert.ok(over.reasons.some((r) => r.code === "bad_ttl"));
  // self-custody keeps the 30-day engine max
  const longSelf = makerOfferPlan({ pair: "SOL-solana", poa: "1000", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, custody: "self_custody", nowTs: 1000, ttlSeconds: 90000 });
  assert.equal(longSelf.ok, true);
});

test("v2 reads the node minimums from params when present", () => {
  const p = makerOfferPlan({ pair: "SOL-solana", poa: "1", wantAmount: "0.5", verifiedAddress: ADDR, v2: true, params: { swap_v2_min_give: "2" } });
  assert.equal(p.ok, false);
  assert.ok(p.reasons.some((r) => r.code === "v2_give_below_min"));
  assert.equal(p.minGive.amount, "2");
  assert.equal(p.minGive.source, "params");
});
