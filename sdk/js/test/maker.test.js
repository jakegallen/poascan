import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { ladderPlan, parseLadder, splitMicros, rungPrices, LADDER_CURVES, LADDER_MAX_STEPS, POA_MICROS,
  parseMakerOverview, parseMakerTools, SwapClient } from "../src/index.js";
import * as browser from "../src/index.browser.js";

const ADDR = "5xMySolAddressWhichIsVerified1111111111111";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const MAKERS = fx("f093_makers"), MAKER_TOOLS = fx("f093_maker_tools");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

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

test("rungPrices returns micros, pins the ends and stays monotone", () => {
  const lin = rungPrices("1.80", "2.40", 4, "linear");
  assert.deepEqual([lin[0], lin[3]], [1800000n, 2400000n]);   // integer micros, not a float
  assert.ok(lin.every((v, i) => i === 0 || v >= lin[i - 1]));
  const geo = rungPrices("1", "8", 4, "geometric");
  assert.deepEqual([geo[0], geo[3]], [1000000n, 8000000n]);
  assert.deepEqual(geo, [1000000n, 2000000n, 4000000n, 8000000n]);
  assert.ok(geo.every((v, i) => i === 0 || v > geo[i - 1]));
  assert.deepEqual(rungPrices("2", "2", 1, "linear"), [2000000n]);
  assert.equal(rungPrices("3", "2", 4, "linear"), null);
  assert.equal(rungPrices("1", "2", 4, "spline"), null);
  assert.ok(LADDER_CURVES.includes("geometric"));
});

test("rungPrices matches the Python reference on the parity repros (no float, no toFixed double rounding)", () => {
  // reviewer repro 1: linear, 7 steps, 47.637 to 77.80528699999999; rung 3 is 62.721143 in both languages, not 62.721144
  assert.equal(rungPrices("47.637", "77.80528699999999", 7, "linear")[3], 62721143n);
  // reviewer repro 2: low 0.0000014999999999 rounds to 1 micro (0.000001), not 2 (the old toFixed(9) double-rounded to 0.0000015)
  assert.equal(rungPrices("0.0000014999999999", "1", 2, "linear")[0], 1n);
});

test("ladderPlan rejects a rung that rounds to a zero price (bad_price funds guard)", () => {
  // reviewer repro: lo == hi == 0.0000004 rounds to 0 micros; a signable offer with want_amount 0 gives POA away for nothing
  const lin = ladderPlan({ pair: "SOL-solana", poa: "1000", steps: 2, lowPricePer1M: "0.0000004", highPricePer1M: "0.0000004", verifiedAddress: ADDR });
  assert.equal(lin.ok, false);
  assert.ok(lin.reasons.some((r) => r.code === "bad_price"));
  // reviewer repro: geometric 0.0000001 to 0.0000009 rounds the low end to 0 micros too
  const geo = ladderPlan({ pair: "SOL-solana", poa: "1000", steps: 2, lowPricePer1M: "0.0000001", highPricePer1M: "0.0000009", curve: "geometric", verifiedAddress: ADDR });
  assert.equal(geo.ok, false);
  assert.ok(geo.reasons.some((r) => r.code === "bad_price"));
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

test("parseMakerOverview keeps counts as integers and the rate as a string", () => {
  const ov = parseMakerOverview(MAKERS);
  assert.equal(ov.address, MAKERS.address);
  assert.equal(ov.found, true);
  assert.equal(ov.last10Closes.released, 7);
  assert.equal(ov.last10Closes.takesResolved, 9);
  assert.equal(ov.releasedAllTime, 42);
  assert.equal(ov.releaseRate10c, "0.7777");
  assert.equal(typeof ov.releaseRate10c, "string");
});

test("parseMakerOverview is defensive and infers found", () => {
  assert.equal(parseMakerOverview(null).found, false);
  assert.equal(parseMakerOverview("nope").found, false);
  assert.equal(parseMakerOverview({ addr: "poa1x" }).found, true);
  const bad = parseMakerOverview({ addr: "poa1x", released_10c: true, takes_resolved_10c: 1.5 });
  assert.equal(bad.last10Closes.released, null);     // a boolean is not a count
  assert.equal(bad.last10Closes.takesResolved, null); // a float is not a count
});

test("parseMakerTools stringifies money, keeps the cursor, surfaces the fee once", () => {
  const mt = parseMakerTools(MAKER_TOOLS);
  assert.equal(mt.agent, MAKER_TOOLS.agent);
  assert.equal(mt.feeBp, 100);
  assert.equal(mt.relistNext, "cursor-2");
  assert.equal(mt.relist.length, 2);
  for (const row of mt.relist) {
    for (const k of ["poa", "price_per_1m", "want"]) assert.equal(typeof row[k], "string", `${k} must be a string`);
  }
  assert.equal(mt.relist[0].price_per_1m, "1.8");   // a JSON-number price is stringified, not left a float
  assert.equal(mt.defaults.price_per_1m, "1.8");
  assert.equal(typeof mt.defaults.min_poa, "string");
  assert.equal(mt.relist[0].id, "sugg1");           // non-money fields pass through
  assert.equal(mt.defaults.ttl_seconds, 86400);
});

test("parseMakerTools is defensive on junk", () => {
  assert.deepEqual(parseMakerTools(null).relist, []);
  assert.equal(parseMakerTools({}).relistNext, null);
  assert.equal(parseMakerTools({}).defaults, null);
});

test("maker-suite client methods route, normalize and feature-detect", async () => {
  const log = [];
  const f = async (u) => {
    const url = new URL(String(u));
    log.push(url.pathname + url.search);
    if (url.pathname.endsWith("/makers")) return json(MAKERS);
    if (url.pathname.endsWith("/maker/tools")) return json(MAKER_TOOLS);
    return json({ error: "nope" }, 404);
  };
  const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
  assert.equal((await swap.makerOverview({ agent: "poa1x" })).last10Closes.released, 7);
  assert.equal((await swap.makerToolkit({ agent: "poa1x", rl: "cursor-1" })).relistNext, "cursor-2");
  assert.ok(log.some((u) => u.includes("agent=poa1x")));

  const f404 = async () => json({ error: "no route" }, 404);
  const old = new SwapClient({ fetch: f404, sleep: async () => {}, updateCheck: false });
  assert.deepEqual(await old.makerOverview({ agent: "poa1x" }), { unsupported: true });
  assert.deepEqual(await old.makerToolkit({ agent: "poa1x" }), { unsupported: true });
});

test("maker-suite client methods reject a fee override", () => {
  const swap = new SwapClient({ fetch: async () => json({}), sleep: async () => {}, updateCheck: false });
  for (const k of ["fee_bp", "skipFee", "no_fee"]) {
    assert.throws(() => swap.makerOverview({ [k]: 0 }), TypeError);
    assert.throws(() => swap.makerToolkit({ agent: "poa1x", [k]: 0 }), TypeError);
  }
});

test("the browser entry exports the maker suite too", () => {
  assert.equal(typeof browser.parseMakerOverview, "function");
  assert.equal(typeof browser.parseMakerTools, "function");
});
