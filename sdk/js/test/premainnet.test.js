// WS34 (SDK 0.10.2): item 4 v2 fill offer-row safety, item 7 canonical number parity and preflight rules, and the
// version bump. Offline and hermetic: no network, no keys, no money. The cross-language parity vectors
// (sdk/parity/vectors.json) assert JS and Python return identical reasons and canonical strings; this file pins the
// JavaScript-side behavior and the preflight side-gating.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { VERSION, PoascanClient, poaCanonical, v2FillOfferRowReason, buildSelfCustodyFill, sdkUserAgent, preflight } from "../src/index.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const OFFER = "ab".repeat(32);
const NOW_MS = 2_000_000_000_000;      // 2000000000 s
const NOW_S = 2_000_000_000;

// ---------- item 14: versions ----------
test("WS34 14: VERSION and package.json are 0.10.2, default UA carries poascan-sdk/0.10.2", () => {
  assert.equal(VERSION, "0.10.2");
  assert.equal(JSON.parse(readFileSync(join(HERE, "..", "package.json"), "utf8")).version, "0.10.2");
  assert.equal(sdkUserAgent("myapp/1.0"), "myapp/1.0 poascan-sdk/0.10.2");
});

// ---------- item 12: canonical number and undefined parity ----------
test("WS34 12: poaCanonical matches ECMAScript Number::toString and JSON.stringify", () => {
  assert.equal(poaCanonical(0.00001), "0.00001");
  assert.equal(poaCanonical(0.000001), "0.000001");
  assert.equal(poaCanonical(1e-7), "1e-7");
  assert.equal(poaCanonical(1.5e-7), "1.5e-7");
  assert.equal(poaCanonical(1e21), "1e+21");
  assert.equal(poaCanonical(-0), "0");
  assert.equal(poaCanonical(100), "100");
  assert.equal(poaCanonical(0.1 + 0.2), "0.30000000000000004");
  // undefined keys omitted, array holes and undefined items stay null (as JSON.stringify does)
  assert.equal(poaCanonical({ a: undefined, b: 1 }), '{"b":1}');
  assert.equal(poaCanonical([undefined, 1]), "[null,1]");
  assert.equal(poaCanonical({ b: 1, a: 2 }), '{"a":2,"b":1}');   // keys sorted
});

// ---------- item 11: v2 fill offer-row safety ----------
const v2row = (o = {}) => ({ status: "open", chain: "solana", expires_ts: NOW_S + 5000, v: 2, release: "attested", ...o });

test("WS34 11: v2FillOfferRowReason returns each typed reason, null when safe", () => {
  assert.equal(v2FillOfferRowReason(v2row({ status: "filled" }), { now: NOW_MS }), "offer_not_open");
  assert.equal(v2FillOfferRowReason(v2row({ takeable: false }), { now: NOW_MS }), "offer_not_takeable");
  assert.equal(v2FillOfferRowReason(v2row({ reservation_state: "reserved" }), { now: NOW_MS }), "offer_reserved");
  assert.equal(v2FillOfferRowReason(v2row({ reservation_state: "broadcast" }), { now: NOW_MS }), "offer_reserved");
  assert.equal(v2FillOfferRowReason(v2row({ reservation_stale: true }), { now: NOW_MS }), "offer_reserved");
  assert.equal(v2FillOfferRowReason(v2row({ chain: "solana", expires_ts: NOW_S + 600 }), { now: NOW_MS }), "offer_inside_cutoff");
  assert.equal(v2FillOfferRowReason(v2row({ chain: "ethereum", expires_ts: NOW_S + 3000 }), { now: NOW_MS }), "offer_inside_cutoff");
  assert.equal(v2FillOfferRowReason(v2row({ chain: "ethereum", expires_ts: NOW_S + 4000 }), { now: NOW_MS }), null);   // 4000 > 3600 cutoff
  assert.equal(v2FillOfferRowReason(v2row({ expires_ts: undefined }), { now: NOW_MS }), "offer_expiry_unknown");
  assert.equal(v2FillOfferRowReason(v2row({ chain: "solana" }), { proofChain: "base", now: NOW_MS }), "chain_mismatch");
  assert.equal(v2FillOfferRowReason(v2row({ chain: "base", expires_ts: NOW_S + 7200 }), { proofChain: "base", now: NOW_MS }), null);
});

test("WS34 11: buildSelfCustodyFill with a v2 offerRow fails closed before building", async () => {
  const proof = { chain: "solana", ref: "r".repeat(60), raw: "QUJDRA==" };
  const call = (row, p = proof) => buildSelfCustodyFill(null, { offer: OFFER, offerRow: row, v: 2, proof: p, nonce: 1, cid: "poa-mainnet-1", now: () => NOW_MS });
  for (const [row, reason, p] of [
    [v2row({ status: "filled" }), "offer_not_open"],
    [v2row({ takeable: false }), "offer_not_takeable"],
    [v2row({ reservation_state: "landed" }), "offer_reserved"],
    [v2row({ chain: "solana", expires_ts: NOW_S + 600 }), "offer_inside_cutoff"],
    [v2row({ expires_ts: undefined }), "offer_expiry_unknown"],
    [v2row({ chain: "solana" }), "chain_mismatch", { chain: "base", ref: "r".repeat(60), raw: "QUJDRA==" }],
  ]) {
    await assert.rejects(() => call(row, p), (e) => e && e.reason === reason, `expected ${reason}`);
  }
  // v other than 2 still refused with v2_unknown_version (WS33 guard kept)
  await assert.rejects(() => buildSelfCustodyFill(null, { offer: OFFER, offerRow: v2row(), v: 3, proof, nonce: 1, cid: "poa-mainnet-1" }),
    (e) => e && e.reason === "v2_unknown_version");
});

// ---------- item 13: preflight rules ----------
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
const ask = (o = {}) => ({ id: OFFER, px: 0.48, poa: 25000, want: 0.012, exp: NOW_S + 100000, chain: "solana", held: false, takes: 0, maker: { addr: "poa1M" }, payout: { state: "verified", address: "PAY" }, ...o });
const book = (asks) => ({ pairs: [{ key: "SOL|solana", asks }] });
const ADDR = "poa1" + "q".repeat(30);
const route = ({ asks = [ask()], compose = { ready: true, summary: { funding: {}, sol_needed: {} } }, status = { available: true }, addrRow = { spendable: 999999, stale: false } } = {}) =>
  (u) => u.includes("/swaps/status") ? json(status) : u.includes("/book") ? json(book(asks)) : u.includes("/compose") ? json(compose)
       : u.includes("/address/") ? json(addrRow) : json({}, 404);
const clientWith = (fn) => new PoascanClient({ fetch: async (u) => fn(String(u)), updateCheck: false });
const names = (r) => r.checks.map((c) => c.name);
const check = (r, name) => r.checks.find((c) => c.name === name);

test("WS34 13: a taker (side buy) with address+size never gets a poa_balance check", async () => {
  const r = await preflight(clientWith(route()), { offerId: OFFER, side: "buy", address: ADDR, size: 25000 });
  assert.ok(!names(r).includes("poa_balance"), "buy must not check poa_balance");
});

test("WS34 13: a maker (side sell) checks poa_balance; a stale non-zero balance fails closed unless opted in", async () => {
  const fresh = await preflight(clientWith(route()), { offerId: OFFER, side: "sell", amount: 0.012, address: ADDR, size: 25000 });
  assert.equal(check(fresh, "poa_balance")?.ok, true);
  const stale = await preflight(clientWith(route({ addrRow: { spendable: 999999, stale: true } })), { offerId: OFFER, side: "sell", amount: 0.012, address: ADDR, size: 25000 });
  assert.equal(check(stale, "poa_balance")?.ok, false);
  assert.ok(stale.warnings.some((w) => w.code === "poa_balance_stale"));
  const opted = await preflight(clientWith(route({ addrRow: { spendable: 999999, stale: true } })), { offerId: OFFER, side: "sell", amount: 0.012, address: ADDR, size: 25000, allowStaleBalance: true });
  assert.equal(check(opted, "poa_balance")?.ok, true);
});

test("WS34 13: missing expires_ts fails time_left closed; v2 uses the chain cutoff", async () => {
  // preflight reads the wall clock for time_left, so these expiries are relative to the real now, not a fixed stamp.
  const nowSec = Math.floor(Date.now() / 1000);
  const noExp = await preflight(clientWith(route({ asks: [ask({ exp: null, expires_ts: null })] })), { offerId: OFFER });
  assert.equal(check(noExp, "time_left")?.ok, false);
  // v2 solana cutoff 900 s: 600 s left fails, 1200 s left passes (v1's 300 s floor would pass the 600 s case)
  const inside = await preflight(clientWith(route({ asks: [ask({ exp: nowSec + 600 })] })), { offerId: OFFER, v2: true });
  assert.equal(check(inside, "time_left")?.ok, false);
  const v1ok = await preflight(clientWith(route({ asks: [ask({ exp: nowSec + 600 })] })), { offerId: OFFER });
  assert.equal(check(v1ok, "time_left")?.ok, true);   // v1 keeps the 300 s floor, so 600 s left passes
  const outside = await preflight(clientWith(route({ asks: [ask({ exp: nowSec + 1200 })], status: { available: true, v2_write_ok: true, v2_take_ok: true } })), { offerId: OFFER, v2: true });
  assert.equal(check(outside, "time_left")?.ok, true);
});
