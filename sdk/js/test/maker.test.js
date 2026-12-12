import { test } from "node:test";
import assert from "node:assert/strict";
import { ladderPlan, parseLadder, splitMicros, rungPrices, LADDER_CURVES, LADDER_MAX_STEPS, POA_MICROS } from "../src/index.js";
import * as browser from "../src/index.browser.js";

const ADDR = "5xMySolAddressWhichIsVerified1111111111111";

test("splitMicros sums exactly and stays even", () => {
  const parts = splitMicros(BigInt(POA_MICROS) * 7n + 3n, 4);
  assert.equal(parts.reduce((a, b) => a + b, 0n), BigInt(POA_MICROS) * 7n + 3n);
  const max = parts.reduce((a, b) => (b > a ? b : a)), min = parts.reduce((a, b) => (b < a ? b : a));
  assert.equal(max - min, 1n);
  assert.equal(parts.length, 4);
});

test("splitMicros rejects bad input", () => {
  assert.equal(splitMicros(3n, 4), null);
  assert.equal(splitMicros(BigInt(POA_MICROS), 0), null);
  assert.equal(splitMicros(BigInt(POA_MICROS), LADDER_MAX_STEPS + 1), null);
  assert.equal(splitMicros(5, 2), null);   // a plain number is not base units
});

test("rungPrices pins the ends and stays monotone", () => {
  const lin = rungPrices("1.80", "2.40", 4, "linear");
  assert.deepEqual([lin[0], lin[3]], [1.8, 2.4]);
  assert.ok(lin.every((v, i) => i === 0 || v >= lin[i - 1]));
  const geo = rungPrices("1", "8", 4, "geometric");
  assert.deepEqual([geo[0], geo[3]], [1, 8]);
  assert.ok(geo.every((v, i) => i === 0 || v > geo[i - 1]));
  assert.deepEqual(rungPrices("2", "2", 1, "linear"), [2]);
  assert.equal(rungPrices("3", "2", 4, "linear"), null);
  assert.equal(rungPrices("1", "2", 4, "spline"), null);
  assert.ok(LADDER_CURVES.includes("geometric"));
});

test("ladderPlan rungs sum to the total exactly and carry prices", () => {
  const p = ladderPlan({ pair: "SOL-solana", poa: "1000000", steps: 4, lowPricePer1M: "1.80", highPricePer1M: "2.40", verifiedAddress: ADDR });
  assert.ok(p.ok, JSON.stringify(p.reasons));
  assert.equal(p.rungs.length, 4);
  const total = p.rungs.reduce((a, r) => a + BigInt(r.poa.replace(".", "")), 0n);
  assert.equal(total, BigInt("1000000000000"));   // 1,000,000 POA in micros
  assert.equal(p.totalPoa, "1000000.000000");
  assert.deepEqual([p.priceLow, p.priceHigh], ["1.8", "2.4"]);
  assert.equal(p.rungs[0].pricePer1M, "1.8");
});

test("ladderPlan signs an exact want_amount that matches the rounded price", () => {
  // linear 1.8 to 2.4 over four 250000-POA rungs: want is 0.25 times the rounded price, exact, no float
  const p = ladderPlan({ pair: "SOL-solana", poa: "1000000", steps: 4, lowPricePer1M: "1.80", highPricePer1M: "2.40", verifiedAddress: ADDR });
  assert.deepEqual(p.rungs.map((r) => r.pricePer1M), ["1.8", "2", "2.2", "2.4"]);
  const wants = p.rungs.map((r) => r.params.want_amount);
  assert.deepEqual(wants, ["0.45", "0.5", "0.55", "0.6"]);
  assert.deepEqual(p.rungs.map((r) => r.params.amount), ["250000.000000", "250000.000000", "250000.000000", "250000.000000"]);
  // the signed wants sum back exactly: parse each to micros (six decimals) and add as BigInt, no float
  const toMicros6 = (s) => { const [w, f = ""] = s.split("."); return BigInt(w) * 1000000n + BigInt((f + "000000").slice(0, 6)); };
  const sum = wants.reduce((a, w) => a + toMicros6(w), 0n);
  assert.equal(sum, 2100000n);   // 2.1 want token
});

test("ladderPlan rounds a geometric middle rung to six decimals like Python", () => {
  const p = ladderPlan({ pair: "SOL-solana", poa: "1000000.000001", steps: 3, lowPricePer1M: "0.1", highPricePer1M: "0.3", curve: "geometric", verifiedAddress: ADDR });
  assert.ok(p.ok, JSON.stringify(p.reasons));
  assert.equal(p.rungs[1].pricePer1M, "0.173205");
});

test("ladderPlan suffixes idempotency keys per rung", () => {
  const p = ladderPlan({ pair: "SOL-solana", poa: "100", steps: 3, lowPricePer1M: "1", highPricePer1M: "2", verifiedAddress: ADDR, idempotencyKey: "abc" });
  assert.deepEqual(p.rungs.map((r) => r.idempotencyKey), ["abc-0", "abc-1", "abc-2"]);
});

test("ladderPlan fails closed", () => {
  const bad = ladderPlan({ pair: "SOL-solana", poa: "-5", steps: 4, lowPricePer1M: "1", highPricePer1M: "2" });
  assert.equal(bad.ok, false);
  assert.ok(bad.reasons.some((r) => r.code === "bad_size"));
  assert.deepEqual(bad.rungs, []);
  assert.ok(ladderPlan({ pair: "SOL-solana", poa: "1000", steps: 999, lowPricePer1M: "1", highPricePer1M: "2" }).reasons.some((r) => r.code === "bad_steps"));
  assert.ok(ladderPlan({ pair: "SOL-solana", poa: "1000", steps: 4, lowPricePer1M: "1", highPricePer1M: "2", curve: "zigzag" }).reasons.some((r) => r.code === "bad_curve"));
  assert.ok(ladderPlan({ pair: "SOL-solana", poa: "1.1234567", steps: 2, lowPricePer1M: "1", highPricePer1M: "2" }).reasons.some((r) => r.code === "bad_size"));
});

test("parseLadder reads a rung list and is defensive on junk", () => {
  const out = parseLadder({ total_poa: "1000000", rungs: [{ poa: "250000" }, { poa: "250000" }] });
  assert.equal(out.rungs.length, 2);
  assert.equal(out.totalPoa, "1000000");
  assert.equal(parseLadder(null).rungs.length, 0);
  assert.equal(parseLadder("nope").rungs.length, 0);
  assert.deepEqual(parseLadder([{ poa: "1" }, 7]).rungs, [{ poa: "1" }]);
});

test("the browser entry exports the ladder too", () => {
  assert.equal(typeof browser.ladderPlan, "function");
  assert.equal(typeof browser.parseLadder, "function");
});
