// S1: read-only POASwap market wrappers (fx, recent trades, best quote, book cost, usd price) over the pinned 1.1.25 spec.
// Offline: recorded POASwap 1.1.25 responses (/fx, /price, /trades/recent, /quote2, /book). Money stays a string; the 1% fee is surfaced once.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, SWAP_FEE_BP, noFeeOverride, fxRate, recentTrades, bestQuote, bookCost, SWAP_SPEC_VERSION } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const FX = fx("f090_fx"), PRICE = fx("f090_price"), TRADES = fx("f090_trades_recent"), QUOTE2 = fx("f090_quote2_sol_buy"), BOOK = fx("f090_book");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

function net() {
  const log = [];
  const f = async (u) => {
    const url = new URL(String(u));
    log.push(url.pathname + url.search);
    const p = url.pathname;
    if (p.endsWith("/fx")) return json(FX);
    if (p.endsWith("/price")) return json(PRICE);
    if (p.endsWith("/trades/recent")) return json(TRADES);
    if (p.endsWith("/quote2")) return json(QUOTE2);
    if (p.endsWith("/book")) return json(BOOK);
    return json({ error: "nope" }, 404);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}

test("S1: pinned at POASwap spec 1.1.25", () => {
  assert.equal(SWAP_SPEC_VERSION, "1.1.25");
});

test("S1: fee constant is 100 bp (1%) and is not configurable from the SDK", () => {
  assert.equal(SWAP_FEE_BP, 100);
  for (const k of ["fee", "fee_bps", "fee_bp", "feeBps", "skip_fee", "skipFee", "no_fee", "noFee"]) {
    assert.throws(() => noFeeOverride({ [k]: 0 }), /anchored server-side/);
  }
  assert.deepEqual(noFeeOverride({ pair: "SOL-solana" }), { pair: "SOL-solana" });
});

test("fxRate: rate stays a Decimal string; a stale rate reads null, never a guess", () => {
  const r = fxRate(FX);
  assert.equal(r.rate, "57.73");
  assert.equal(typeof r.rate, "string");
  assert.equal(r.stale, false);
  assert.equal(fxRate({ ...FX, stale: true }).rate, null);
});

test("recentTrades: poa and px stay strings, want_lamports an integer, newest first", () => {
  const r = recentTrades(TRADES);
  assert.equal(r.trades.length, TRADES.trades.length);
  const t = r.trades[0];
  assert.equal(typeof t.poa, "string");
  assert.equal(typeof t.px, "string");
  assert.equal(Number.isInteger(t.want_lamports), true);
  assert.equal(t.self_fill, false);
});

test("bestQuote: the 1% fee is surfaced once and every money field is a string", () => {
  const q = bestQuote(QUOTE2);
  assert.equal(q.fee.bp, 100);
  assert.equal(q.fee.applied, "once");
  assert.equal(typeof q.fee.poa, "string");
  assert.equal(typeof q.amount_poa, "string");
  assert.equal(typeof q.expected.pay, "string");
  assert.equal(typeof q.expected.pay_atomic, "string");
  assert.ok(q.levels.length >= 1);
  assert.equal(typeof q.levels[0].pay, "string");
});

// S10 item 1: the net POA the buyer receives was read only from expected.poa_net, which the live 1.1.25 /quote2 body does not
// send (it uses receive_poa / poa_out), so bestQuote returned poa_net null. Read the first present of poa_net, receive_poa, poa_out.
test("bestQuote (S10 item 1): expected.poa_net falls back to receive_poa / poa_out, never recomputed, never a float", () => {
  // The live fixture carries receive_poa and poa_out but no poa_net.
  assert.equal("poa_net" in QUOTE2.expected, false);
  assert.equal(bestQuote(QUOTE2).expected.poa_net, "1980000.000000");
  // receive_poa only.
  assert.equal(bestQuote({ expected: { receive_poa: "1980000.000000" } }).expected.poa_net, "1980000.000000");
  // poa_out only.
  assert.equal(bestQuote({ expected: { poa_out: "1980000.000000" } }).expected.poa_net, "1980000.000000");
  // poa_net present wins over the others when they disagree; no throw.
  assert.equal(bestQuote({ expected: { poa_net: "999", receive_poa: "111", poa_out: "222" } }).expected.poa_net, "999");
  // receive_poa null with poa_out present: the null key is skipped, poa_out is used.
  assert.equal(bestQuote({ expected: { poa_net: null, receive_poa: null, poa_out: "222" } }).expected.poa_net, "222");
  // a numeric receive_poa (older bodies) is stringified by money, never a float.
  const n = bestQuote({ expected: { receive_poa: 1980000 } }).expected.poa_net;
  assert.equal(n, "1980000");
  assert.equal(typeof n, "string");
  // none present: null.
  assert.equal(bestQuote({ expected: { pay: "0.006" } }).expected.poa_net, null);
  // expected missing or not an object: null, no throw.
  assert.equal(bestQuote({}).expected.poa_net, null);
  assert.equal(bestQuote({ expected: "nope" }).expected.poa_net, null);
});

test("bookCost: per-ask cost/fee fields pass through as strings (nonzero fee included)", () => {
  const b = bookCost(BOOK);
  assert.equal(b.fee_bp, 100);
  assert.ok(b.asks.length >= 1);
  const a = b.asks[0];
  assert.equal(a.fee_lamports, "448000");
  assert.equal(a.cost_lamports, "44800000");
  assert.equal(typeof a.cost_sol, "string");
  assert.equal(typeof a.cost_usd, "string");
});

test("bookCost: px, poa and want stay Decimal strings, never floats (spec rule 4)", () => {
  const a = bookCost(BOOK).asks[0];
  for (const k of ["px", "poa", "want"]) {
    assert.equal(typeof a[k], "string", `${k} must be a string`);
  }
  // a null/absent display value stays null, never NaN or a float
  const withNull = { pairs: [{ key: "SOL-solana", asset: "SOL", chain: "solana", asks: [{ id: "x", cost_lamports: "1", fee_lamports: "0", cost_sol: "0", cost_usd: "0" }] }] };
  const n = bookCost(withNull).asks[0];
  assert.equal(n.px, null);
  assert.equal(n.poa, null);
  assert.equal(n.want, null);
});

test("bookCost: pair filter keeps only the matching pair, both key and asset-chain forms", () => {
  const key = BOOK.pairs[0].key, alt = `${BOOK.pairs[0].asset}-${BOOK.pairs[0].chain}`;
  assert.ok(bookCost(BOOK, { pair: key }).asks.length >= 1);
  assert.ok(bookCost(BOOK, { pair: alt }).asks.length >= 1);
  assert.equal(bookCost(BOOK, { pair: "NOPE-chain" }).asks.length, 0);
});

test("client methods route through the hosted endpoints and normalize", async () => {
  const { swap, log } = net();
  const f = await swap.marketFx();
  assert.equal(f.rate, "57.73");
  const tr = await swap.marketTrades({ pair: "SOL-solana", limit: 3 });
  assert.ok(tr.trades.length >= 1);
  const q = await swap.bestQuote({ pair: "SOL-solana", side: "buy", amount_poa: 1000000 });
  assert.equal(q.fee.bp, 100);
  const bc = await swap.bookCost();
  assert.equal(bc.fee_bp, 100);
  const pr = await swap.usdPrice();
  assert.ok("usd_per_poa" in pr);
  assert.ok(log.some((p) => p.includes("/fx")) && log.some((p) => p.includes("/quote2")) && log.some((p) => p.includes("/book")));
});

test("client methods refuse a fee-override parameter before any request", () => {
  const { swap, log } = net();
  assert.throws(() => swap.bestQuote({ pair: "SOL-solana", skipFee: true }), /anchored server-side/);   // validated synchronously, like _op arg checks
  assert.throws(() => swap.bookCost({ feeBps: 0 }), /anchored server-side/);
  assert.equal(log.length, 0);   // refused client-side: nothing left for the server
});
