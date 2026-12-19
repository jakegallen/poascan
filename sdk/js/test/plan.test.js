import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SwapClient, SWAP_STAGES, OFFER_STATES, POA_UNIT, OFFER_TTL, V2_MIN_GIVE_POA, poa, stageOf, quoteResult, newIdempotencyKey, isIdempotencyKey, idempotencyKeys,
  isUnknownWriteOutcome, makerOfferPlan, quoteToTake, preflight, bookReadState, watchAsk, waitForOffer, judgeFill, PoascanError, fillIdOf, fillConfirmed, attestationsOf } from "../src/index.js";
import * as browser from "../src/index.browser.js";
import { fileKeyStore } from "../src/keys-file.js";

const ID = "ab".repeat(32);
const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
const enc = new TextEncoder();
const sse = (parts) => new Response(new ReadableStream({ start(c) { for (const p of parts) c.enqueue(enc.encode(p)); c.close(); } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
const ev = (event, data, id) => `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const clock = () => { let t = 1_700_000_000_000; const waits = []; return { now: () => t, sleep: async (s) => { waits.push(s); t += s * 1000; }, waits }; };
const EXP = 2_000_000_000;
const ask = (o = {}) => ({ id: ID, px: 0.48, poa: 25000, want: 0.012, exp: EXP, held: false, takes: 0, maker: { addr: "poa1M" }, payout: { state: "verified", address: "PAY" }, ...o });
const book = (asks) => ({ pairs: [{ key: "SOL|solana", asks }] });
const swapWith = (fn, clk = clock()) => new SwapClient({ fetch: async (u, i) => fn(String(u), i), sleep: clk.sleep, updateCheck: false });

test("typed names: stages, offer states, the named POA unit", () => {
  assert.deepEqual([...SWAP_STAGES], ["offered", "taken", "intent", "payment_held", "receipt", "broadcast", "fill_pending", "filled"]);
  assert.ok(OFFER_STATES.includes("expired_locked") && OFFER_STATES.includes("unknown"));
  assert.equal(stageOf({ stage: "payment_held" }), "payment_held"); assert.equal(stageOf("nope"), null);
  assert.deepEqual(poa(25000), { amount: 25000, unit: "POA" }); assert.equal(POA_UNIT.name, "POA");
  for (const bad of [0, -1, NaN, "x"]) assert.throws(() => poa(bad), TypeError);
});

test("quoteResult: a route, a below-minimum result with the smallest whole offer, and no route", () => {
  const below = quoteResult({ route: { type: "none", count: 0 }, pair: { asset: "SOL" }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 1 SOL; offers fill whole" }] } });
  assert.equal(below.kind, "below_minimum"); assert.equal(below.belowMinimum, true); assert.equal(below.smallest, 1); assert.equal(below.unit, "SOL");
  assert.equal(quoteResult({ route: { type: "single", count: 1 }, guard: { flags: [] } }).kind, "route");
  assert.equal(quoteResult({ route: { type: "none", count: 0 }, guard: { flags: [] } }).kind, "none");
  const unconfirmed = quoteResult({ route: { type: "single", count: 1 }, evidence: { book_confirmed: false }, guard: { flags: [] } });
  assert.equal(unconfirmed.kind, "none");
  assert.match(unconfirmed.message || unconfirmed.reason || JSON.stringify(unconfirmed), /book is not confirmed/);
  assert.equal(quoteResult({ route: { type: "single", count: 1 }, guard: { flags: [{ code: "stale" }] } }).kind, "none");
  assert.equal(quoteResult({ route: { type: "single", count: 1 }, guard: { stale: true, flags: [] } }).kind, "none");
  assert.equal(quoteResult({ route: { type: "single", count: 1 }, evidence: { book_confirmed: true }, guard: { flags: [] } }).kind, "route");
});

test("makerOfferPlan: defaults to 24 h, warns when short, refuses over 30 days, fails closed with no verified address", () => {
  const ok = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm" });
  assert.equal(ok.ok, true); assert.equal(ok.ttlSeconds, OFFER_TTL.default); assert.equal(ok.params.ttl, 86400); assert.deepEqual(ok.warnings, []);
  assert.equal(ok.params.to, "HwZm"); assert.equal(ok.steps[0].done, true); assert.match(ok.custody, /never signs/);
  const short = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm", ttlSeconds: 3600 });
  assert.equal(short.ok, true); assert.equal(short.warnings[0].code, "short_expiry");
  const px = makerOfferPlan({ pair: "SOL-solana", poa: 25000, pricePer1M: 0.48, verifiedAddress: "HwZm" });
  assert.ok(Math.abs(px.params.want_amount - 0.012) < 1e-12);
  const none = makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012 });
  assert.equal(none.ok, false); assert.equal(none.params, null); assert.ok(none.reasons.some((r) => r.code === "no_verified_payout_address")); assert.equal(none.steps[0].done, false);
  for (const o of [{ ttlSeconds: 31 * 86400 }, { ttlSeconds: 5 }, { ttlSeconds: 1.5 }]) assert.ok(makerOfferPlan({ pair: "SOL-solana", poa: 1, wantAmount: 1, verifiedAddress: "x", ...o }).reasons.some((r) => r.code === "bad_ttl"));
  assert.ok(makerOfferPlan({ pair: "bad", poa: 0, verifiedAddress: "x" }).reasons.length >= 3);
  assert.ok(makerOfferPlan({ pair: "SOL-solana", poa: 1, wantAmount: 1, verifiedAddress: "x", idempotencyKey: "bad key!" }).reasons.some((r) => r.code === "bad_idempotency_key"));
  assert.equal(browser.makerOfferPlan({ pair: "SOL-solana", poa: 1, wantAmount: 1, verifiedAddress: "x" }).ok, true);
});

test("makerOfferPlan: v2 minimum give pre-flight is opt-in (poascan #323 R2)", () => {
  assert.equal(V2_MIN_GIVE_POA, 1);
  // off by default: a sub-1-POA give is not blocked (the ladder splits into sub-1-POA rungs; v1 offers may lock less)
  const off = makerOfferPlan({ pair: "SOL-solana", poa: 0.5, wantAmount: 1, verifiedAddress: "x" });
  assert.equal(off.ok, true); assert.ok(!off.reasons.some((r) => r.code === "v2_give_below_min"));
  // opt in with minGive: a give under the floor is refused before signing, and min_give is reported
  const below = makerOfferPlan({ pair: "SOL-solana", poa: 0.5, wantAmount: 1, verifiedAddress: "x", minGive: V2_MIN_GIVE_POA });
  assert.equal(below.ok, false);
  const r = below.reasons.find((x) => x.code === "v2_give_below_min");
  assert.ok(r && r.min_give === 1);
  // exactly the floor and above pass
  assert.ok(!makerOfferPlan({ pair: "SOL-solana", poa: 1, wantAmount: 1, verifiedAddress: "x", minGive: 1 }).reasons.some((x) => x.code === "v2_give_below_min"));
  assert.equal(makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 1, verifiedAddress: "x", minGive: 1 }).ok, true);
  // a bad size (0 or negative) stays bad_size only, never v2_give_below_min, even with minGive set
  const zero = makerOfferPlan({ pair: "SOL-solana", poa: 0, wantAmount: 1, verifiedAddress: "x", minGive: 1 });
  assert.ok(zero.reasons.some((x) => x.code === "bad_size") && !zero.reasons.some((x) => x.code === "v2_give_below_min"));
});

test("Idempotency-Key helper: valid keys, the same key until done, survives a restart on disk", async () => {
  const k = newIdempotencyKey("offer SOL"); assert.ok(isIdempotencyKey(k) && k.length <= 128); assert.notEqual(k, newIdempotencyKey("offer SOL"));
  assert.equal(isIdempotencyKey("a b"), false); assert.equal(isIdempotencyKey(""), false); assert.equal(isIdempotencyKey("x".repeat(129)), false);
  const keys = idempotencyKeys();
  const a = await keys.keyFor("offer:1"); assert.equal(await keys.keyFor("offer:1"), a); assert.notEqual(await keys.keyFor("offer:2"), a);
  await keys.done("offer:1"); assert.notEqual(await keys.keyFor("offer:1"), a);
  const dir = await mkdtemp(join(tmpdir(), "poascan-keys-")); const path = join(dir, "sub", "keys.json");
  const first = await idempotencyKeys(fileKeyStore(path)).keyFor("take:abc");
  assert.equal(await idempotencyKeys(fileKeyStore(path)).keyFor("take:abc"), first);
  await rm(dir, { recursive: true, force: true });
  await assert.rejects(keys.keyFor(""), TypeError);
  assert.equal(isUnknownWriteOutcome(new PoascanError("network error: x")), true);
  assert.equal(isUnknownWriteOutcome(Object.assign(new PoascanError("x"), { status: 524 })), true);
  assert.equal(isUnknownWriteOutcome(Object.assign(new PoascanError("x"), { status: 409 })), false);
  assert.equal(isUnknownWriteOutcome(Object.assign(new Error("t"), { name: "TimeoutError" })), true);
});

test("watchFill: expiry is its own outcome after a short grace; a late fill in the grace window still counts", async () => {
  assert.equal(judgeFill({ watch: { stage: "expired_locked", filled: false } }).outcome, "expired");
  assert.equal(judgeFill({ watch: { status: "Expired", filled: false } }).outcome, "expired");
  assert.equal(judgeFill({ watch: { stage: "cancelled", filled: false } }).outcome, "failed");
  const clk = clock(); const stages = [];
  const c = swapWith((u) => json({ watch: { stage: "expired", filled: false, state_key: "k" } }), clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now, expiryGraceMs: 30000, timeoutMs: 600000, onStage: (e) => stages.push(e) });
  assert.equal(r.outcome, "expired"); assert.equal(r.done, false); assert.ok(r.elapsedMs >= 30000 && r.elapsedMs < 120000);
  assert.equal(stages.length, 1); assert.equal(stages[0].stage, "expired"); assert.match(stages[0].at, /^\d{4}-\d\d-\d\dT/);
  const clk2 = clock(); let n = 0;
  const c2 = swapWith(() => { n++; return json(n < 3 ? { watch: { stage: "expired", filled: false, state_key: "k" } } : { watch: { stage: "filled", filled: true, payout: { state: "verified" }, state_key: "k2" } }); }, clk2);
  const r2 = await c2.watchFill(ID, { useStream: false, now: clk2.now, expiryGraceMs: 120000 });
  assert.equal(r2.outcome, "verified"); assert.equal(r2.done, true);
  const clk3 = clock(); const c3 = swapWith(() => json({ watch: { stage: "expired", filled: false } }), clk3);
  const r3 = await c3.watchFill(ID, { useStream: false, now: clk3.now, expiryGraceMs: 600000, timeoutMs: 20000 });
  assert.equal(r3.outcome, "expired");
});

test("watchFill onStage: one timestamped call per change, and a throwing callback does not break it", async () => {
  const clk = clock(); let n = 0; const seen = [];
  const c = swapWith(() => { n++; const stage = n === 1 ? "offered" : n === 2 ? "offered" : "filled"; return json({ watch: { stage, filled: stage === "filled", payout: { state: "verified" }, state_key: "k" + n } }); }, clk);
  const r = await c.watchFill(ID, { useStream: false, now: clk.now, onStage: (e) => { seen.push(e); throw new Error("boom"); } });
  assert.equal(r.done, true);
  assert.deepEqual(seen.map((e) => e.stage), ["offered", "filled"]);
  assert.ok(seen.every((e) => typeof e.at === "string" && typeof e.elapsedMs === "number" && e.source === "watch"));
});

test("quoteToTake fails closed: not listed, held, payout not verified; ok with a route and steps as data", async () => {
  const routes = (b, q = { quote_id: "q1", route: { type: "single", count: 1 }, guard: { flags: [] } }) => (u) => u.endsWith("/swaps/status") ? json({ available: true }) : u.includes("/book") ? json(b) : u.includes("/quote") ? json(q) : json({}, 404);
  const good = await swapWith(routes(book([ask()]))).quoteToTake(ID);
  assert.equal(good.ok, true); assert.equal(good.offer.pair, "SOL-solana"); assert.ok(good.steps.some((s) => s.step === "take and pay" && s.kind === "wallet")); assert.match(good.steps[1].url, /compose\?quote_id=q1$/);
  const gone = await swapWith(routes(book([]))).quoteToTake(ID); assert.equal(gone.ok, false); assert.equal(gone.reasons[0].code, "not_on_book"); assert.deepEqual(gone.steps, []);
  const held = await swapWith(routes(book([ask({ held: true })]))).quoteToTake(ID); assert.ok(held.reasons.some((r) => r.code === "held"));
  const unk = await swapWith(routes(book([ask({ payout: { state: "unknown" } })]))).quoteToTake(ID); assert.ok(unk.reasons.some((r) => r.code === "payout_not_verified"));
  const nop = await swapWith(routes(book([ask({ payout: null })]))).quoteToTake(ID); assert.equal(nop.ok, false);
  const below = await swapWith(routes(book([ask()]), { quote_id: "q", route: { type: "none", count: 0 }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 1 SOL; offers fill whole" }] } })).quoteToTake(ID);
  assert.equal(below.ok, false); assert.equal(below.result.kind, "below_minimum"); assert.equal(below.result.smallest, 1);
  const off = await swapWith((u) => u.endsWith("/swaps/status") ? json({ available: false }) : routes(book([ask()]))(u)).quoteToTake(ID); assert.ok(off.reasons.some((r) => r.code === "swaps_unavailable"));
  await assert.rejects(swapWith(routes(book([]))).quoteToTake("zz"), TypeError);
});

test("preflight: ok only when swaps are up, the pinned offer is still listed, unheld and verified, and compose is ready; unreadable means not ok", async () => {
  const mk = (b, compose = { ready: true, summary: { funding: { need: 0.012 }, sol_needed: { nonce_rent: 0.00106 } } }, st = { available: true }) => (u) =>
    u.endsWith("/swaps/status") ? json(st) : u.includes("/book") ? json(b) : u.includes("/compose") ? json(compose) : json({}, 404);
  const ok = await preflight(swapWith(mk(book([ask()]))), { offerId: ID });
  assert.equal(ok.ok, true); assert.equal(ok.fundingNeed.need, 0.012); assert.equal(ok.nonceRent, 0.00106); assert.deepEqual(ok.blockers, []);
  const held = await preflight(swapWith(mk(book([ask({ held: true })]))), { offerId: ID }); assert.equal(held.ok, false); assert.match(held.blockers.join(" "), /not_held/);
  const unk = await preflight(swapWith(mk(book([ask({ payout: { state: "unknown" } })]))), { offerId: ID }); assert.match(unk.blockers.join(" "), /payout_verified/);
  const gone = await preflight(swapWith(mk(book([]))), { offerId: ID }); assert.match(gone.blockers.join(" "), /offer_listed/);
  const down = await preflight(swapWith(mk(book([ask()]), undefined, { available: false })), { offerId: ID }); assert.match(down.blockers.join(" "), /swaps_available/);
  const err = await preflight(swapWith(() => json({ error: "x" }, 400)), { offerId: ID }); assert.equal(err.ok, false);
  const soon = await preflight(swapWith(mk(book([ask({ exp: Math.floor(Date.now() / 1000) + 60 })]))), { offerId: ID }); assert.match(soon.blockers.join(" "), /time_left/);
  assert.equal((await preflight(swapWith(() => json({}, 500)), {})).ok, false);
});

test("watchAsk: sync events and partial book events never drop the ask; absence needs two full book events and /status not open", async () => {
  const full = (asks, id) => ev("book", { v: 1, ...book(asks) }, id);
  const stream = [ev("snapshot", { v: 1, ...book([ask()]) }, 1), ev("sync", { book_state: "live" }), ev("book", { v: 2 }, 2), full([], 3), full([ask()], 4), full([], 5), full([], 6), ev("end", {})];
  const run = async (statusState) => {
    const clk = clock(); let t = 0;
    const c = swapWith((u) => u.includes("/stream") ? sse(stream) : u.includes("/status/") ? json({ state: statusState }) : json({}, 404), clk);
    const out = [];
    for await (const e of c.watchAsk(ID, { confirmMs: 0, now: () => (t += 10000), signal: AbortSignal.timeout(5000) })) out.push(e.type);
    return out;
  };
  assert.deepEqual(await run("filled"), ["present", "absent"]);
  assert.deepEqual(await run("open"), ["present"]);
});

test("waitForOffer finds a new ask; with none it diagnoses the maker (offers, and chains when you can read them)", async () => {
  const clk = clock(); let n = 0;
  const c = swapWith((u) => u.includes("/book") ? json(book(n++ >= 3 ? [ask({ id: "cd".repeat(32), maker: { addr: "poa1M" } })] : [])) : json({}, 404), clk);
  const hit = await waitForOffer(c, { pair: "SOL-solana", maker: "poa1M", now: clk.now, minIntervalS: 30 });
  assert.equal(hit.found, true); assert.equal(hit.ask.id, "cd".repeat(32));
  const clk2 = clock(); const stages = [];
  const c2 = swapWith((u) => u.includes("/book") ? json(book([])) : u.includes("/agents/") ? json({ maker: { offers: 0, open: 0 } }) : json({}, 404), clk2);
  const miss = await waitForOffer(c2, { pair: "SOL-solana", maker: "poa1M", now: clk2.now, minIntervalS: 60, diagnoseAfterMs: 120000, timeoutMs: 300000, readMakerChains: async () => ({ solana: { verified: false } }), onStage: (e) => stages.push(e.stage) });
  assert.equal(miss.found, false); assert.equal(miss.diagnosis.offers, 0); assert.deepEqual(miss.diagnosis.chains, { solana: { verified: false } });
  assert.match(miss.diagnosis.hint, /no verified address/); assert.ok(stages.includes("diagnosis"));
});

test("waitForOffer uses verified_chains when present and keeps readMakerChains as the fallback (empty means not cached)", async () => {
  const run = async (vc, reader) => {
    const clk2 = clock();
    const c2 = swapWith((u) => u.includes("/book") ? json(book([])) : u.includes("/agents/") ? json({ maker: { offers: 0, open: 0 }, verified_chains: vc }) : json({}, 404), clk2);
    return waitForOffer(c2, { pair: "SOL-solana", maker: "poa1M", now: clk2.now, minIntervalS: 60, diagnoseAfterMs: 120000, timeoutMs: 300000, readMakerChains: reader });
  };
  let called = 0;
  const cached = await run({ solana: { address: "S", verified: true }, ethereum: null, source: "poascan_addresses", note: "x" }, async () => { called++; return {}; });
  assert.equal(called, 0); assert.equal(cached.diagnosis.chainsSource, "verified_chains"); assert.equal(cached.diagnosis.chains.solana.verified, true);
  const empty = await run({ solana: null, ethereum: null, source: "poascan_addresses", note: "not cached" }, async () => { called++; return { solana: { verified: false } }; });
  assert.equal(called, 1); assert.deepEqual(empty.diagnosis.chains, { solana: { verified: false } });
});

test("the browser entry exports the same plan helpers", () => {
  for (const k of ["makerOfferPlan", "quoteToTake", "preflight", "watchAsk", "waitForOffer", "idempotencyKeys", "quoteResult", "SWAP_STAGES", "POA_UNIT", "poa"]) assert.equal(typeof browser[k], "undefined" === typeof browser[k] ? "x" : typeof browser[k]);
  assert.equal(browser.makerOfferPlan, makerOfferPlan);
});

test("0.6.5 F27: quoteToTake and preflight fail closed with book_unconfirmed when the book is warming or unconfirmed", async () => {
  const routes = (b, st = { available: true }) => (u) => u.endsWith("/swaps/status") ? json(st) : u.includes("/book") ? json(b) : u.includes("/compose") ? json({ ready: true, summary: { funding: { need: 0.012 }, sol_needed: { nonce_rent: 0.001 } } }) : json({}, 404);
  const warm = { warming: true, retry_after_seconds: 15, pairs: [{ key: "SOL|solana", asks: [ask({ payout: { state: "unknown" }, pay_to: "OTHER" })] }] };
  const q = await swapWith(routes(warm)).quoteToTake(ID);
  assert.equal(q.ok, false);
  assert.ok(q.reasons.some((r) => r.code === "book_unconfirmed"));
  assert.ok(!q.reasons.some((r) => r.code === "payout_not_verified" || r.code === "not_on_book"));
  const unconf = { book_confirmed: false, pairs: [{ key: "SOL|solana", asks: [ask()] }] };
  const q2 = await swapWith(routes(unconf)).quoteToTake(ID);
  assert.equal(q2.ok, false);
  assert.ok(q2.reasons.some((r) => r.code === "book_unconfirmed"));
  const pf = await swapWith(routes(warm)).preflight({ offerId: ID });
  assert.equal(pf.ok, false);
  assert.ok(pf.blockers.some((b) => /book_unconfirmed/.test(b)));
  assert.ok(!pf.blockers.some((b) => /payout/.test(b) && !/book_unconfirmed/.test(b)));
  assert.equal(bookReadState(warm).reason, "book_unconfirmed");
  assert.equal(bookReadState({ pairs: [] }).unconfirmed, false);
});
