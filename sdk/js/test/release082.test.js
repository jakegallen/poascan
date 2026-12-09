// 0.8.2: POA Tools F16. POASwap /quote and /compose route offer 21aeb74d, which /status marks Stuck, and quoteResult returns kind=route with no flag.
// Offline: recorded POASwap responses from 10:49 AM PT, 9 December 2026 (snapshots/2026-12-09_1049). Clean offer status e72ddce3 from 7:57 AM PT (f081).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, quoteChecked, composeChecked, routedOfferIds, routedOfferGuard } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/${n}.json`, import.meta.url), "utf8"));
const QUOTE = fx("f082_quote_sol_buy_0.003"), COMPOSE = fx("f082_compose_sol_buy"), BEST = fx("f082_quote_best_poa1000");
const STATUS = { "21aeb74d": fx("f082_status_21aeb74d"), a2ce090e: fx("f082_status_a2ce090e"), e72ddce3: fx("f081_status_e72ddce3") };
const STUCK = "21aeb74dc8c9b1f627ea37f9516deda200197e6b453a1737b5ba9a509c96ea66";
const CONTESTED = "a2ce090e658cf47d34bb2be578a86efc0e9b3d897ffca931d399d1c51da5f3eb";
const CLEAN = "e72ddce3bd07c8be3dbc80c3ee61ca2233f70f56094ced520eb2842268dc5e21";
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
const swapIds = (body, id) => JSON.parse(JSON.stringify(body).split(STUCK).join(id));

function net({ quote = QUOTE, compose = COMPOSE, statusFor = (id) => STATUS[id.slice(0, 8)] } = {}) {
  const log = [];
  const f = async (u) => {
    const p = new URL(String(u)).pathname;
    log.push(p);
    if (p.endsWith("/quote")) return json(quote);
    if (p.endsWith("/compose")) return json(compose);
    const m = /\/status\/([0-9a-f]{64})$/.exec(p);
    if (m) { const s = statusFor(m[1]); return s ? json(s) : json({ error: "not found" }, 404); }
    return json({ error: "nope" }, 404);
  };
  return { swap: new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false }), log };
}
const statusReads = (log) => log.filter((p) => /\/status\/[0-9a-f]{64}$/.test(p));
const codes = (list) => (list || []).map((r) => r.code);

test("F16: routedOfferIds finds the routed offers of quote and compose, each once", () => {
  assert.deepEqual(routedOfferIds(QUOTE), [STUCK]);
  assert.deepEqual(routedOfferIds(COMPOSE), [STUCK]); // compose.quote is only {id, status, why, expires_*}; summary.offers carries it
  assert.deepEqual(routedOfferIds(BEST), [BEST.route.offers[0].offer_id]); // listed in route.offers and route.legs, counted once
  assert.deepEqual(routedOfferIds({}), []);
});

test("F16: quoteChecked flags the Stuck routed offer 21aeb74d with ok false and its offer id", async () => {
  const { swap, log } = net();
  const r = await swap.quoteChecked({ pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(r.result.kind, "route");
  assert.equal(r.ok, false); assert.equal(r.blocked, true);
  assert.deepEqual(codes(r.blockers), ["stuck"]);
  assert.equal(r.blockers[0].offerId, STUCK);
  assert.deepEqual(r.guard.stuckOfferIds, [STUCK]);
  assert.match(r.blockers[0].msg, /Don't take it/);
  assert.equal(log.filter((p) => p.endsWith("/quote")).length, 1);
  assert.deepEqual(statusReads(log), [`/api/v1/status/${STUCK}`]);
  assert.equal(r.statusReads, 1);
});

test("F16: composeChecked flags the Stuck routed offer 21aeb74d; ready is reported separately", async () => {
  const { swap, log } = net();
  const r = await swap.composeChecked({ pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(r.ok, false);
  assert.equal(r.ready, true);
  assert.deepEqual(codes(r.blockers), ["stuck"]);
  assert.equal(r.blockers[0].offerId, STUCK);
  assert.equal(statusReads(log).length, 1);
});

test("0.8.2: a contested routed offer is flagged; a clean routed offer stays ok", async () => {
  const c = net({ quote: swapIds(QUOTE, CONTESTED), compose: swapIds(COMPOSE, CONTESTED) });
  const q = await quoteChecked(c.swap, { pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(q.ok, false); assert.deepEqual(codes(q.blockers), ["contested"]); assert.equal(q.blockers[0].offerId, CONTESTED);
  const k = await composeChecked(c.swap, { pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(k.ok, false); assert.deepEqual(k.guard.contestedOfferIds, [CONTESTED]);
  const ok = net({ quote: swapIds(QUOTE, CLEAN) });
  const g = await quoteChecked(ok.swap, { pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(g.ok, true); assert.deepEqual(g.blockers, []); assert.deepEqual(g.warnings, []);
  assert.equal(g.guard.legs[0].stuck, false);
});

test("0.8.2: an unreadable /status warns and does not block (warn only)", async () => {
  const { swap } = net({ statusFor: () => null });
  const q = await quoteChecked(swap, { pair: "SOL-solana", side: "buy", amount: 0.003 });
  assert.equal(q.ok, true); assert.deepEqual(q.blockers, []);
  assert.deepEqual(codes(q.warnings), ["status_unreadable"]);
  assert.equal(q.warnings[0].offerId, STUCK);
  assert.equal(q.guard.legs[0].stuck, null);
  assert.deepEqual(q.guard.unreadableOfferIds, [STUCK]);
});

test("0.8.2: one /status read per distinct routed offer, none for ranked alternatives; a given body skips the quote call", async () => {
  const two = JSON.parse(JSON.stringify(QUOTE));
  two.route.offers.push({ ...two.route.offers[0] }, { ...two.route.offers[0], offer_id: CLEAN });
  const { swap, log } = net();
  const r = await quoteChecked(swap, { quote: two });
  assert.equal(log.filter((p) => p.endsWith("/quote")).length, 0);
  assert.equal(statusReads(log).length, 2);
  assert.equal(r.statusReads, 2);
  assert.equal(r.ok, false);
  const best = routedOfferGuard(BEST, {});
  assert.equal(best.legs.length, 1);
  const skip = net();
  const s = await quoteChecked(skip.swap, { quote: QUOTE, checkStatus: false });
  assert.equal(statusReads(skip.log).length, 0); assert.equal(s.ok, true);
});
