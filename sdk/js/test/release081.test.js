// 0.8.1: POA Tools F13 (below_min "1e+06"), F14 (Stuck offer), F15 (contested offer). Offline: recorded POASwap responses from
// 7:57 AM PT, 9 December 2026 (book expiry moved 10 years out so the time checks do not depend on the date).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { SwapClient, MinepoaClient, quoteResult, quoteToTake, preflight, offerStatusVerdict } from "../src/index.js";

const fx = (n) => JSON.parse(readFileSync(new URL(`./fixtures/f081_${n}.json`, import.meta.url), "utf8"));
const BOOK = fx("book"), SWAPS_STATUS = fx("swaps_status"), QUOTE_BELOW = fx("quote_below_min_ca24dccb");
const STATUS = { "21aeb74d": fx("status_21aeb74d"), a2ce090e: fx("status_a2ce090e"), e72ddce3: fx("status_e72ddce3") };
const full = (p) => { for (const pair of BOOK.pairs) for (const a of pair.asks || []) if (a.id.startsWith(p)) return a.id; throw new Error(p); };
const STUCK = full("21aeb74d"), CONTESTED = full("a2ce090e"), CLEAN = full("e72ddce3");
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
const ROUTE_QUOTE = { quote_id: "q_pinned", route: { type: "single", count: 1 }, guard: { flags: [] } };

function net({ statusFor = (id) => STATUS[id.slice(0, 8)], intents = [] } = {}) {
  const log = [];
  const f = async (u) => {
    const url = new URL(String(u)), p = url.pathname;
    log.push(p);
    if (p.endsWith("/swaps/status")) return json(SWAPS_STATUS);
    if (p.endsWith("/book")) return json(BOOK);
    if (p.endsWith("/quote")) return json(ROUTE_QUOTE);
    if (p.endsWith("/compose")) return json({ ready: true, summary: { funding: { need: 0.003 }, sol_needed: { nonce_rent: 0.00106 } } });
    const m = /\/status\/([0-9a-f]{64})$/.exec(p);
    if (m) { const s = statusFor(m[1]); return s ? json(s) : json({ error: "not found" }, 404); }
    if (p.startsWith("/api/swap-intents/")) return json(intents);
    if (p.startsWith("/api/swaps/")) return json({ state: "open" });
    return json({ error: "nope" }, 404);
  };
  const swap = new SwapClient({ fetch: f, sleep: async () => {}, updateCheck: false });
  const mp = new MinepoaClient({ fetch: f });
  return { swap, mp, log };
}
const codes = (list) => (list || []).map((r) => (typeof r === "string" ? r.split(":")[0] : r.code));

test("F13: quoteResult uses quote.min_poa and reads exponent notation", () => {
  const r = quoteResult(QUOTE_BELOW);
  assert.equal(r.kind, "below_minimum");
  assert.equal(r.smallest, 1000000);
  assert.equal(r.unit, "POA");
  assert.match(r.message, /1e\+06 POA/);
  // no structured min_poa: exponent notation in the message
  const msgOnly = quoteResult({ route: { type: "none", count: 0 }, pair: { asset: "SOL" }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 1e+06 POA listed; offers fill whole" }] } });
  assert.equal(msgOnly.smallest, 1000000); assert.equal(msgOnly.unit, "POA");
  const dec = quoteResult({ route: { type: "none", count: 0 }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 2.5E6 POA" }] } });
  assert.equal(dec.smallest, 2500000);
  // unchanged: plain "1 SOL"
  const plain = quoteResult({ route: { type: "none", count: 0 }, pair: { asset: "SOL" }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 1 SOL; offers fill whole" }] } });
  assert.equal(plain.smallest, 1); assert.equal(plain.unit, "SOL");
});

test("F14/F15: offerStatusVerdict reads the POASwap /status verdict", () => {
  const s = offerStatusVerdict(STATUS["21aeb74d"]);
  assert.equal(s.stuck, true); assert.equal(s.label, "Stuck"); assert.deepEqual(codes(s.blockers), ["stuck"]); assert.match(s.blockers[0].msg, /Don't take it/);
  const c = offerStatusVerdict(STATUS.a2ce090e);
  assert.equal(c.contested, true); assert.equal(c.pendingIntents, 2); assert.deepEqual(codes(c.blockers), ["contested"]); assert.match(c.blockers[0].msg, /Don't pay/);
  const ok = offerStatusVerdict(STATUS.e72ddce3);
  assert.equal(ok.stuck, false); assert.equal(ok.contested, false); assert.deepEqual(ok.blockers, []);
  const unread = offerStatusVerdict(null);
  assert.equal(unread.read, false); assert.equal(unread.stuck, null); assert.deepEqual(codes(unread.warnings), ["status_unreadable"]);
});

test("F14: the Stuck offer 21aeb74d is ok false with a stuck blocker in quoteToTake and preflight", async () => {
  const n = net();
  const q = await quoteToTake(n.swap, STUCK);
  assert.equal(q.ok, false); assert.equal(q.blocked, true); assert.ok(codes(q.reasons).includes("stuck")); assert.deepEqual(q.steps, []);
  assert.equal(q.statusVerdict.stuck, true);
  const pf = await preflight(n.swap, { offerId: STUCK, minepoa: n.mp });
  assert.equal(pf.ok, false); assert.ok(pf.blockers.some((b) => b.startsWith("not_stuck:"))); assert.ok(pf.hints.includes("stuck"));
});

test("F15: the contested offer a2ce090e is ok false with a contested blocker in quoteToTake and preflight", async () => {
  const n = net();
  const q = await quoteToTake(n.swap, CONTESTED);
  assert.equal(q.ok, false); assert.ok(codes(q.reasons).includes("contested"));
  const pf = await preflight(n.swap, { offerId: CONTESTED, minepoa: n.mp });
  assert.equal(pf.ok, false); assert.ok(pf.blockers.some((b) => b.startsWith("not_contested:")));
});

test("a clean offer e72ddce3 stays ok; an unreadable /status warns and does not block", async () => {
  const n = net();
  const q = await quoteToTake(n.swap, CLEAN);
  assert.equal(q.ok, true, JSON.stringify(q.reasons)); assert.equal(q.statusVerdict.stuck, false);
  const pf = await preflight(n.swap, { offerId: CLEAN, minepoa: n.mp });
  assert.equal(pf.ok, true, JSON.stringify(pf.blockers));
  const u = net({ statusFor: () => null });
  const q2 = await quoteToTake(u.swap, CLEAN);
  assert.equal(q2.ok, true, JSON.stringify(q2.reasons)); assert.ok(codes(q2.warnings).includes("status_unreadable"));
  // contested is also on the book row: blocked even when /status is unreadable
  const q3 = await quoteToTake(u.swap, CONTESTED);
  assert.equal(q3.ok, false); assert.ok(codes(q3.reasons).includes("contested"));
});
