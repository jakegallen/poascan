// S5 (spec jakegallen/poascan#323, POASwap items 15 and 20): idempotent Quick Buy prepare and concurrent-buy slots, on the pinned
// 1.1.25 spec. Offline: a constructed POASwap prepare reply and synthetic refusals. Unsigned and keyless: the builder carries no
// amount and no key, and the reply's money stays a string; the 1% fee is surfaced once, never added again.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, Conflict, RateLimited, NotFound, buildBuyPrepare, parseBuyPrepare, prepareRefused, unsupportedBuyPrepare, BUY_PREPARE_PATH, PREPARE_REFUSAL_CODES } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const PREP = fx("f092_buy_prepare");
const OFFER = "a2ce090e1f4b6d8c3e5a7b9d0f2c4e6a8b0d1f3a5c7e9b1d3f5a7c9e0b2d4f6a";
const TAKER = "poa1" + "q".repeat(38);
const PAYER = "Payer" + "2".repeat(33);
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net({ prep = PREP, openapi = { paths: { "/buy/prepare": {} } } } = {}) {
  const log = [];
  const f = async (u, init = {}) => {
    const url = new URL(String(u));
    log.push({ path: url.pathname, method: init.method || "GET", idem: (init.headers || {})["Idempotency-Key"] || null, body: init.body ? JSON.parse(init.body) : null });
    if (url.pathname.endsWith("/openapi.json")) return json(openapi);
    if (url.pathname.endsWith("/buy/prepare")) {
      if (typeof prep === "function") return prep(init);
      return json(prep);
    }
    return json({ error: "nope", code: "not_found" }, 404);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("buildBuyPrepare: pure, offer+taker+payer only, idempotencyKey in header, no amount or key fields", () => {
  const req = buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, idempotencyKey: "qb.2026-12-13:abc-1" });
  assert.equal(req.method, "POST");
  assert.equal(req.path, BUY_PREPARE_PATH);
  assert.equal(req.path, "/buy/prepare");
  assert.deepEqual(req.body, { offer: OFFER, taker: TAKER, payer: PAYER });
  assert.equal(req.headers["Idempotency-Key"], "qb.2026-12-13:abc-1");
});

test("buildBuyPrepare: slot goes in the body (item 20); bad slot refused", () => {
  assert.equal(buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, slot: 1 }).body.slot, 1);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, slot: -1 }), /slot must be/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, slot: 1.5 }), /slot must be/);
});

test("buildBuyPrepare: refuses an amount and any key-like or signed-payment field (keyless, unsigned)", () => {
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, amount_poa: "1000000" }), /never takes an amount/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, lamports: 3000000 }), /never takes an amount/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, secret: "x" }), /never pass a key/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, private_key: "x" }), /never pass a key/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, payment_b64: "x" }), /never pass a key/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, foo: 1 }), /not a prepare field/);
});

test("buildBuyPrepare: validates offer, taker and payer; bad idempotencyKey refused", () => {
  assert.throws(() => buildBuyPrepare({ offer: "short", taker: TAKER, payer: PAYER }), /64 hex/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: "nope", payer: PAYER }), /poa1 account/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: "0OIl" }), /base58 Solana pubkey/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, idempotencyKey: "has space" }), /1 to 128/);
  assert.throws(() => buildBuyPrepare({ offer: OFFER, taker: TAKER, payer: PAYER, idempotencyKey: "x".repeat(129) }), /1 to 128/);
});

test("parseBuyPrepare: money stays strings, txs in sign order, slots normalized, fee once", () => {
  const r = parseBuyPrepare(PREP);
  assert.equal(r.prepare_id, "bp_7f3a2c1904e8");
  assert.equal(typeof r.lamports, "string");
  assert.equal(r.lamports, "3000000");
  assert.equal(typeof r.total_lamports, "string");
  assert.equal(r.total_lamports, "3030000");
  assert.equal(r.fee.bp, 100);
  assert.equal(r.fee.applied, "once");
  assert.equal(typeof r.fee.lamports, "string");
  assert.equal(r.fee.lamports, "30000");
  assert.equal(r.offer.poa, "1000000.000000");
  assert.equal(typeof r.offer.poa, "string");
  assert.deepEqual(r.txs.map((t) => t.kind), ["setup", "payment"]);
  assert.equal(r.slot, 0);
  assert.equal(r.slots.length, 2);
  assert.deepEqual(r.slots[1], { slot: 1, address: "NonceAcct2222222222222222222222222222222222", ready: true, busy_ref: "tk_prev0001" });
  assert.equal(r.slots[0].busy_ref, null);
});

test("parseBuyPrepare: an unknown tx kind reads null, never a guessed kind", () => {
  const r = parseBuyPrepare({ ...PREP, txs: [{ kind: "teleport", tx: "x" }] });
  assert.equal(r.txs[0].kind, null);
  assert.equal(r.txs[0].tx, "x");
});

test("prepareBuy: posts the unsigned prepare and normalizes it; idempotencyKey travels in the header, not the url or body", async () => {
  const { swap, log } = net();
  const r = await swap.prepareBuy({ offer: OFFER, taker: TAKER, payer: PAYER, idempotencyKey: "qb-1" });
  assert.equal(r.prepare_id, "bp_7f3a2c1904e8");
  assert.equal(r.lamports, "3000000");
  const call = log.find((c) => c.path.endsWith("/buy/prepare"));
  assert.equal(call.method, "POST");
  assert.equal(call.idem, "qb-1");
  assert.equal(call.path.includes("Idempotency"), false);
  assert.equal("amount" in call.body, false);
  assert.ok(!("idempotencyKey" in call.body) && !("idempotency_key" in call.body));
});

test("prepareBuy: slots_full is a Conflict (409) with code and busy_until, read by prepareRefused", async () => {
  const { swap } = net({ prep: () => json({ error: "both slots busy", code: "slots_full", busy_until: 1797024999 }, 409) });
  await assert.rejects(
    swap.prepareBuy({ offer: OFFER, taker: TAKER, payer: PAYER }),
    (e) => {
      assert.ok(e instanceof Conflict);
      const ref = prepareRefused(e);
      assert.equal(ref.code, "slots_full");
      assert.equal(ref.busyUntil, 1797024999);
      return true;
    }
  );
});

test("prepareBuy: rate_limited is a RateLimited (429) with retryAfterS, read by prepareRefused", async () => {
  const { swap } = net({ prep: () => new Response(JSON.stringify({ error: "slow down", code: "rate_limited" }), { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "12" } }) });
  await assert.rejects(
    swap.prepareBuy({ offer: OFFER, taker: TAKER, payer: PAYER }),
    (e) => {
      assert.ok(e instanceof RateLimited);
      const ref = prepareRefused(e);
      assert.equal(ref.code, "rate_limited");
      assert.equal(ref.retryAfterS, 12);
      return true;
    }
  );
});

test("prepareRefused: null for a non-refusal error or an unknown code", () => {
  assert.equal(prepareRefused(new NotFound("gone", { status: 404, code: "not_found" })), null);
  assert.equal(prepareRefused(new Conflict("dup", { status: 409, code: "something_else" })), null);
  assert.equal(prepareRefused({}), null);
  assert.ok(PREPARE_REFUSAL_CODES.includes("slots_full"));
});

test("prepareBuy: feature detected -> unsupported when POASWAP_QUICK_BUY_PREP is off (no /buy/prepare in openapi)", async () => {
  // The host answers 404 for /buy/prepare and its openapi does not declare the route: a clean unsupported, not a thrown NotFound.
  const { swap } = net({ prep: () => json({ error: "no such route" }, 404), openapi: { paths: { "/book": {}, "/quote2": {} } } });
  const r = await swap.prepareBuy({ offer: OFFER, taker: TAKER, payer: PAYER });
  assert.equal(r.unsupported, true);
  assert.deepEqual(r.txs, []);
  assert.deepEqual(r.slots, []);
  assert.equal(r.fee.bp, 100);
  assert.deepEqual(r, unsupportedBuyPrepare());
});

test("prepareBuy: a 404 on a host that DOES declare /buy/prepare stays a NotFound (an unknown offer, not an off flag)", async () => {
  const { swap } = net({ prep: () => json({ error: "offer gone", code: "not_open" }, 404), openapi: { paths: { "/buy/prepare": {} } } });
  await assert.rejects(swap.prepareBuy({ offer: OFFER, taker: TAKER, payer: PAYER }), (e) => e instanceof NotFound);
});
