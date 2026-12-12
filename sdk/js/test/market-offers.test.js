// S4 (WS16, WS23): best-offer and best-offers reads over the hosted /quote2, plus USD-sized quoting, on the pinned 1.1.25 spec.
// Offline: constructed POASwap 1.1.25 pick=best_offer / pick=best_offers responses. Money stays a string; the 1% fee is surfaced once.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, bestOffer, bestOffers } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const BO = fx("f091_quote2_best_offer"), BOS = fx("f091_quote2_best_offers");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net() {
  const log = [];
  const f = async (u) => {
    const url = new URL(String(u));
    log.push(url.pathname + url.search);
    if (url.pathname.endsWith("/quote2")) {
      return json(url.searchParams.get("pick") === "best_offers" ? BOS : BO);
    }
    return json({ error: "nope" }, 404);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("bestOffer: single whole offer that covers, 1% fee surfaced once, money stays strings", () => {
  const r = bestOffer(BO);
  assert.equal(r.pick, "best_offer");
  assert.equal(r.covers, true);
  assert.equal(r.shortfall_poa, null);
  assert.equal(r.fee.bp, 100);
  assert.equal(r.fee.applied, "once");
  assert.equal(typeof r.fee.poa, "string");
  assert.equal(typeof r.amount_poa, "string");
  assert.ok(r.offer);
  assert.equal(typeof r.offer.pay, "string");
  assert.equal(typeof r.offer.pay_atomic, "string");
  assert.equal(typeof r.offer.total_lamports, "string");
  assert.equal(r.offer.fully_payable, null);   // best_offer has no fully_payable; stays null, never a guessed boolean
});

test("bestOffer: no single offer covers -> covers false, offer null, route_hint carried", () => {
  const r = bestOffer({ ...BO, covers: false, offer: null, shortfall_poa: "250000.000000", route_hint: { type: "take", count: 3 } });
  assert.equal(r.covers, false);
  assert.equal(r.offer, null);
  assert.equal(r.shortfall_poa, "250000.000000");
  assert.deepEqual(r.route_hint, { type: "take", count: 3 });
});

test("bestOffers: cheapest-first whole offers, each with cost_lamports + fully_payable; fee once", () => {
  const r = bestOffers(BOS);
  assert.equal(r.pick, "best_offers");
  assert.equal(r.offers.length, BOS.offers.length);
  assert.equal(r.count, 2);
  assert.equal(r.fee.bp, 100);
  assert.equal(r.fee.applied, "once");
  const o = r.offers[0];
  assert.equal(typeof o.cost_lamports, "string");
  assert.equal(o.cost_lamports, "3030000");   // 3000000 want + 1% fee leg, as the server sent it
  assert.equal(o.fully_payable, true);
  assert.equal(typeof o.price_per_1m_poa, "string");
});

test("bestOffers: amount_usd echoes the one WS21 conversion in conversion{usd,sol,rate,as_of} as strings", () => {
  const r = bestOffers(BOS);
  assert.ok(r.conversion);
  assert.equal(r.conversion.usd, "0.18");
  assert.equal(r.conversion.sol, "0.003117");
  assert.equal(r.conversion.rate, "57.73");
  assert.equal(typeof r.conversion.rate, "string");
  assert.equal(bestOffers({ ...BOS, quote: undefined }).conversion, null);   // no USD sizing -> null, not {}
});

test("client methods set pick server-side and route through the hosted /quote2", async () => {
  const { swap, log } = net();
  const one = await swap.bestOffer({ pair: "SOL-solana", amount_poa: 1000000 });
  assert.equal(one.offer.offer_id, BO.offer.offer_id);
  const many = await swap.bestOffers({ pair: "SOL-solana", amount_usd: "0.18", n: 3 });
  assert.ok(many.offers.length >= 1);
  assert.ok(log.some((p) => p.includes("pick=best_offer")));
  assert.ok(log.some((p) => p.includes("pick=best_offers")));
});

test("client methods refuse a fee-override parameter before any request", () => {
  const { swap, log } = net();
  assert.throws(() => swap.bestOffer({ pair: "SOL-solana", skipFee: true }), /anchored server-side/);
  assert.throws(() => swap.bestOffers({ pair: "SOL-solana", fee_bps: 0 }), /anchored server-side/);
  assert.equal(log.length, 0);   // refused client-side: nothing left for the server
});

test("client methods return { unsupported: true } when the host answers 400 or 404 for pick", async () => {
  for (const status of [400, 404]) {
    const f = async () => json({ error: "pick not supported" }, status);
    const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
    assert.deepEqual(await swap.bestOffer({ pair: "SOL-solana", amount_poa: "1000000" }), { unsupported: true });
    assert.deepEqual(await swap.bestOffers({ pair: "SOL-solana", amount_poa: "1000000" }), { unsupported: true });
  }
});

test("client methods rethrow on other error statuses (not swallowed as unsupported)", async () => {
  const f = async () => json({ error: "boom" }, 500);
  const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
  await assert.rejects(() => swap.bestOffer({ pair: "SOL-solana", amount_poa: "1000000" }));
  await assert.rejects(() => swap.bestOffers({ pair: "SOL-solana", amount_poa: "1000000" }));
});
