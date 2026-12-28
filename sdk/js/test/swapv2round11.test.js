// WS30 (SDK Swap v2 Round 11, spec jakegallen/poascan#323): the 20 tests for the status gate, /start/agent.json discovery, the v2
// take routes, the 1% POASwap SOL fee flow and the recovery readers. Pure and read-only: no network (fakes are injected), no keys, no
// money. Test 15 (checkV2PaymentShape bundled fee) lives in swappayv2.test.js; test 20 is the suites and tools/sdk_parity_test.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  v2StatusGate, readV2StatusGate, parseStartAgent, readStartAgent, lotMinPoaOf,
  buildV2WalletCheck, readV2WalletCheck, buildV2Payment, readV2Payment, buildV2Take, readV2Take,
  buildV2SelfCustodyTake, readV2SelfCustodyTake, buildV2Fee, readV2Fee, verifyV2FeeMemo, buildV2FeeCheck, readV2FeeCheck,
  v2FeeUnlock, v2SwapRowFields, paymentLandedMark, resolveSwapTx, v2HungTakeRecovery, hostedV2Decision,
  quoteToTake, preflight, settlement,
} from "../src/index.js";

const OFFER = "a".repeat(64);

// ---- 1: live-shaped status, no v2 fields, health swaps.live true -> list and take ok, basis health_fallback ----
test("1: live-shaped paused + v1_off + available:false, health live -> ok via health_fallback", () => {
  const status = { status: "paused", code: "v1_off", available: false, swaps_live: true, take_paused: { paused: false }, stale: true };
  const g = v2StatusGate(status, { health: { swaps: { live: true } } });
  assert.equal(g.listOk, true);
  assert.equal(g.takeOk, true);
  assert.equal(g.basis, "health_fallback");
});

// ---- 2: real booleans decide ----
test("2: v2_write_ok/v2_take_ok booleans decide, basis fields; take_ok false refuses taking", () => {
  const ok = v2StatusGate({ v2_write_ok: true, v2_take_ok: true });
  assert.deepEqual([ok.listOk, ok.takeOk, ok.basis], [true, true, "fields"]);
  const noTake = v2StatusGate({ v2_write_ok: true, v2_take_ok: false });
  assert.deepEqual([noTake.listOk, noTake.takeOk, noTake.basis], [true, false, "fields"]);
});

// ---- 3: string "true" is not a boolean -> ignored, use fallback ----
test("3: string v2_write_ok:'true' is ignored, the health fallback is used", () => {
  const g = v2StatusGate({ v2_write_ok: "true", v2_take_ok: "true" }, { health: { available: true } });
  assert.equal(g.basis, "health_fallback");
  assert.equal(g.takeOk, true);
});

// ---- 4: take_paused.paused true -> take refused ----
test("4: take_paused.paused:true refuses taking under the fallback", () => {
  const g = v2StatusGate({ code: "v1_off", available: false, take_paused: { paused: true } }, { health: { swaps: { live: true } } });
  assert.equal(g.listOk, true);
  assert.equal(g.takeOk, false);
});

// ---- 5: status and health both unreadable -> closed ----
test("5: status and health both unreadable -> closed with a reason", () => {
  const g = v2StatusGate(null, { health: null });
  assert.deepEqual([g.listOk, g.takeOk, g.basis], [false, false, "closed"]);
  assert.ok(g.reasons.length > 0);
});

// ---- 6: quoteToTake and preflight on the live-shaped paused status with a v2 offer: not swaps_unavailable ----
test("6: quoteToTake and preflight do not report swaps_unavailable for a v2 offer when health says live", async () => {
  const client = {
    swapsStatus: async () => ({ status: "paused", code: "v1_off", available: false, swaps_live: true, take_paused: { paused: false } }),
    health: async () => ({ swaps: { live: true } }),
    book: async () => ({ book_confirmed: true, pairs: [] }),
    quote: async () => ({ kind: "route" }),
    statusByOfferId: async () => null,
    compose: async () => ({ ready: true, summary: {} }),
  };
  const q = await quoteToTake(client, OFFER, { v2: true });
  assert.ok(!q.reasons.some((r) => r.code === "swaps_unavailable"), JSON.stringify(q.reasons));
  const pf = await preflight(client, { offerId: OFFER, v2: true });
  const avail = pf.checks.find((c) => c.name === "swaps_available");
  assert.equal(avail.ok, true, avail && avail.detail);
});

// ---- 7: agent.json parses; foreign-host endpoint dropped; 404 -> supported:false ----
test("7: agent.json parses, a foreign-host endpoint is dropped, 404 gives supported:false", async () => {
  const live = {
    version: 1, base_url: "https://poaswap.io",
    status_gate: { endpoint: "/api/v1/swaps/status", fields: ["v2_write_ok", "v2_take_ok"], fallback_endpoint: "/api/health", fallback_fields: ["swaps.live", "available"] },
    endpoints: { book: "/api/v1/book", quote: "/api/v1/quote", hosted_take: "/api/v1/v2/take", self_custody_take: "/api/v1/v2/self-custody", fee: "/api/wallet/v2/fee", fee_check: "/api/wallet/v2/fee-check", link_auto: "https://minepoa.com/api/link-auto", evil: "https://evil.example/drain" },
    lot_min_poa: 1,
    fee: { rate_bps: 100, currency: "SOL", separate_tx: true, memo_prefix: "poaswap-fee:v2:" },
  };
  const a = parseStartAgent(live);
  assert.equal(a.supported, true);
  assert.equal(a.endpoints.fee, "/api/wallet/v2/fee");
  assert.equal(a.endpoints.linkAuto, "https://minepoa.com/api/link-auto");
  assert.equal(lotMinPoaOf(a), 1);
  assert.equal(a.fee.separateTx, true);
  assert.ok(!JSON.stringify(a.endpoints).includes("evil.example"));           // foreign host never kept
  const bad = parseStartAgent({ version: 2 });
  assert.equal(bad.supported, false);
  const gone = await readStartAgent(async () => ({ ok: false, status: 404 }));
  assert.equal(gone.supported, false);
});

// ---- 7b: the live OBJECT endpoint form { method, path } (and link_auto alt) ----
test("7b: agent.json object endpoints read path + method; foreign-host path rejected; alt kept", () => {
  const liveObj = {
    version: 1, base_url: "https://poaswap.io",
    endpoints: {
      book: { method: "GET", path: "/api/v1/book" },
      hosted_take: { method: "POST", path: "/api/v2/take" },                 // a changed advertised path, must be read not overridden
      self_custody_take: { method: "POST", path: "/api/v2/self-custody" },
      fee: { method: "POST", path: "/api/wallet/v2/fee" },
      fee_check: { method: "POST", path: "/api/wallet/v2/fee-check" },
      link_auto: { method: "POST", path: "https://minepoa.com/api/link-auto", alt: "https://minepoa.org/api/link-auto" },
      quote: { method: "GET", path: "https://evil.example/api/v1/quote" },   // foreign host: dropped to the default
    },
    lot_min_poa: 1, fee: { rate_bps: 100, currency: "SOL", separate_tx: true, memo_prefix: "poaswap-fee:v2:" },
  };
  const a = parseStartAgent(liveObj);
  assert.equal(a.supported, true);
  assert.equal(a.endpoints.hostedTake, "/api/v2/take");                       // advertised path read, not the built-in default
  assert.equal(a.endpointMethods.hostedTake, "POST");
  assert.equal(a.endpoints.linkAuto, "https://minepoa.com/api/link-auto");
  assert.equal(a.endpoints.linkAutoAlt, "https://minepoa.org/api/link-auto");
  assert.equal(a.endpoints.quote, "/api/v1/quote");                          // foreign-host path rejected -> default
  assert.ok(!JSON.stringify(a.endpoints).includes("evil.example"));
});

// ---- 7c: protocol-relative and backslash-escaped paths are rejected ----
test("7c: '//host' and '/\\\\host' paths are rejected (foreign host, not a local path)", () => {
  const a = parseStartAgent({ version: 1, lot_min_poa: 1, fee: { rate_bps: 100, currency: "SOL", separate_tx: true, memo_prefix: "poaswap-fee:v2:" },
    endpoints: { book: "//evil.example/book", quote: "/\\evil.example/q" } });
  assert.equal(a.endpoints.book, "/api/v1/book");                            // // -> rejected -> default
  assert.equal(a.endpoints.quote, "/api/v1/quote");                          // /\ -> rejected -> default
  assert.ok(!JSON.stringify(a.endpoints).includes("evil.example"));
});

// ---- 8: fee builder ?wallet=live default; option removes; 404 reads gated ----
test("8: buildV2Fee adds ?wallet=live by default, walletLive:false removes it, 404 reads gated", () => {
  assert.match(buildV2Fee({ offer: OFFER, payer: "p" }).path, /\?wallet=live$/);
  assert.ok(!buildV2Fee({ offer: OFFER, payer: "p", walletLive: false }).path.includes("wallet=live"));
  const gated = readV2Fee({ error: "not found", code: "not_found" }, { status: 404 });
  assert.equal(gated.gated, true);
  assert.notEqual(gated.feeDue, false);                                         // gated is not "no fee due"
});

// ---- 9: fee readers for solana/evm, 409s and 503 warming ----
test("9: fee 200 solana/evm readers, 409 fee_paid recovered, not_taken, bad_chain, 503 warming", () => {
  const sol = readV2Fee({ chain: "solana", offer: OFFER, fee: "0.0001", lamports: 10000, tx: "b64unsigned", send: "solana:signAndSendTransaction", never: "never send payment outside the network" });
  assert.deepEqual([sol.feeDue, sol.chain, sol.lamports, sol.tx, sol.send], [true, "solana", 10000, "b64unsigned", "solana:signAndSendTransaction"]);
  const evm = readV2Fee({ chain: "base", offer: OFFER, fee: "0.0001", tx: { to: "0xVault", value: "1000" }, send: "eth_sendTransaction" });
  assert.equal(evm.feeDue, true);
  assert.equal(evm.vault, "0xVault");                                           // vault read from the reply, not hardcoded
  const paid = readV2Fee({ code: "fee_paid", error: "The fee for this swap is already paid." }, { status: 409 });
  assert.deepEqual([paid.feeDue, paid.paid, paid.recovered], [false, true, true]);
  const notTaken = readV2Fee({ code: "not_taken" }, { status: 409 });
  assert.deepEqual([notTaken.feeDue, notTaken.notTaken], [false, true]);
  const badChain = readV2Fee({ code: "bad_chain" }, { status: 409 });
  assert.equal(badChain.badChain, true);
  const warming = readV2Fee({ warming: true, code: "busy", retry_after_seconds: 7 }, { status: 503 });
  assert.deepEqual([warming.warming, warming.retryAfterSeconds], [true, 7]);
});

// ---- 10: fee-check states and 409 tx_reused ----
test("10: fee-check paid/pending/short/missing and 409 tx_reused", () => {
  assert.equal(readV2FeeCheck({ state: "paid", offer: OFFER }).paid, true);
  assert.equal(readV2FeeCheck({ state: "pending" }).pending, true);
  assert.equal(readV2FeeCheck({ state: "short" }).unpaid, true);
  assert.equal(readV2FeeCheck({ state: "missing" }).unpaid, true);
  const reused = readV2FeeCheck({ code: "tx_reused" }, { status: 409 });
  assert.deepEqual([reused.reused, reused.stop], [true, true]);
});

// ---- 11: the #274 fee-unlock guardrail ----
test("11: v2FeeUnlock unlocks only on a real payment-sent signal", () => {
  const want = { to: "WANT_TO", amount: "1000000" };
  assert.equal(v2FeeUnlock({ offerState: "open" }).unlock, false);
  assert.equal(v2FeeUnlock({ intentState: "reserved" }).unlock, false);
  assert.equal(v2FeeUnlock({ intentState: "broadcast" }).unlock, true);
  assert.equal(v2FeeUnlock({ offerState: "filled" }).unlock, true);
  assert.equal(v2FeeUnlock({ paymentLanded: true }).unlock, true);
  assert.equal(v2FeeUnlock({ paymentLanded: 1 }).unlock, true);
  assert.equal(v2FeeUnlock({ paymentLanded: "false" }).unlock, false);
  assert.equal(v2FeeUnlock({ paymentLanded: "0" }).unlock, false);
  assert.equal(v2FeeUnlock({ takeRef: { readable: true, successful: true, paidTo: "WANT_TO", paidAmount: "1000000" }, want }).unlock, true);
  assert.equal(v2FeeUnlock({ takeRef: { readable: true, successful: true, paidTo: "OTHER", paidAmount: "1000000" }, want }).unlock, false);
  assert.equal(v2FeeUnlock({ takeRef: { readable: true, successful: true, paidTo: "WANT_TO", paidAmount: "999999" }, want }).unlock, false);
  assert.equal(v2FeeUnlock({ takeRef: { readable: true, successful: true, isFeeTx: true, paidTo: "WANT_TO", paidAmount: "1000000" }, want }).unlock, false);
  assert.equal(v2FeeUnlock({ takeRef: { readable: false }, want }).unlock, false);     // unreadable -> fail closed
  for (const s of ["expired", "cancelled", "refunded", "void"]) assert.equal(v2FeeUnlock({ offerState: s, paymentLanded: true }).unlock, false, s);
});

// ---- 12: settlement reads payment_landed strictly ----
test("12: paymentLandedMark: 'false' and 'no' are not landed; true/1/'1' are", () => {
  assert.equal(paymentLandedMark("false"), false);
  assert.equal(paymentLandedMark("no"), false);
  assert.equal(paymentLandedMark("0"), false);
  assert.equal(paymentLandedMark(true), true);
  assert.equal(paymentLandedMark(1), true);
  assert.equal(paymentLandedMark("1"), true);
  assert.equal(paymentLandedMark("2026-12-24T12:00:00Z"), true);                // an ISO landed marker
});

test("12b: settlement() does not read 'false' as landed", async () => {
  const swap = {
    scanClient: { request: async () => ({ offer_id: OFFER, payment_landed: "false", payment_attestations: 0 }) },
    statusByOfferId: async () => ({ payment_landed: "false" }),
    minepoa: { read: async () => { throw new Error("no"); } },
  };
  const s = await settlement(swap, OFFER, { epochs: [] });
  assert.notEqual(s.paymentLanded, true);
  assert.equal(s.moneyMoved, false);
});

// ---- 13: placeholder cancel body resolved via /api/explorer/tx reads cancelled ----
test("13: a placeholder cancel body resolves through /api/explorer/tx and reads cancelled, not expired", async () => {
  const placeholder = { epoch: null };
  const minepoa = { read: async (p) => { assert.match(p, /\/api\/explorer\/tx\//); return { kind: "swap-cancel", cancelled: true, offer: OFFER, final: true }; } };
  const cache = {};
  const r = await resolveSwapTx(minepoa, OFFER, placeholder, { cache });
  assert.equal(r.resolved, true);
  assert.equal(r.state, "cancelled");
  assert.notEqual(r.state, "expired");
  const again = await resolveSwapTx(minepoa, OFFER, placeholder, { cache });     // cached, no second read
  assert.equal(again.cached, true);
});

// ---- 14: hung take with an existing intent by this taker is adopted, no re-sign ----
test("14: v2HungTakeRecovery adopts an existing intent by this taker and never re-signs", () => {
  const intentList = { intents: [{ ref: "r1", taker: "ME", state: "broadcast" }] };
  const r = v2HungTakeRecovery({ intentList, stored: null, taker: "ME" });
  assert.deepEqual([r.adopt, r.resign, r.byYou], [true, false, true]);
  const free = v2HungTakeRecovery({ intentList: { intents: [] }, stored: null, taker: "ME" });
  assert.deepEqual([free.adopt, free.resign], [false, true]);                    // nothing paid -> safe to re-sign
  const other = v2HungTakeRecovery({ intentList: { intents: [{ ref: "r9", taker: "SOMEONE", state: "broadcast" }] }, taker: "ME" });
  assert.deepEqual([other.adopt, other.resign], [false, false]);                 // spoken for by another
});

// ---- 16: take builder sets Idempotency-Key; replay reader marks idempotent_replay ----
test("16: buildV2Take sets the Idempotency-Key header; readV2Take marks a replay", () => {
  const req = buildV2Take({ offer: OFFER, signedTx: "signed-bytes", idempotencyKey: "take-" + OFFER.slice(0, 16) });
  assert.equal(req.path, "/api/v1/v2/take");
  assert.equal(req.headers["Idempotency-Key"], "take-" + OFFER.slice(0, 16));
  assert.equal(req.body.signed_tx, "signed-bytes");
  assert.throws(() => buildV2Take({ offer: OFFER, signedTx: "x", idempotencyKey: "bad key!" }));
  const replay = readV2Take({ ok: true, ref: "r1", state: "reserved", idempotent_replay: true });
  assert.equal(replay.idempotentReplay, true);
  assert.equal(readV2Take({ ok: true, ref: "r1", state: "landed" }).paid, true);
});

// ---- 17: self-custody proxy 404 -> unsupported, fallback is minepoa /api/swap-v2-intent with the same fill ----
test("17: self-custody proxy 404 falls back to minepoa /api/swap-v2-intent with the same fill", () => {
  // WS39 Round 19: buildV2SelfCustodyTake validates the signed envelope, so this uses a fully signed fill.
  const fill = { type: "swap-fill", offer: OFFER, v: 2, proof: { chain: "solana", ref: "5".repeat(64), raw: "QQ==" },
    from: "poa1" + "1".repeat(30), nonce: 3, parents: [], ts: 1700000000, cid: "poa-mainnet-1", sig: "3".repeat(88) };
  const built = buildV2SelfCustodyTake({ fill, idempotencyKey: "sc-1" });
  assert.equal(built.path, "/api/v1/v2/self-custody");
  assert.equal(built.fallback.path, "/api/swap-v2-intent");
  const r = readV2SelfCustodyTake({ code: "unknown API route" }, { status: 404, fallback: built.fallback });
  assert.equal(r.supported, false);
  assert.equal(r.useFallback, true);
  assert.equal(r.fallback.path, "/api/swap-v2-intent");
  assert.deepEqual(r.fallback.body.fill, fill);                                  // same fill, never re-signed
});

// ---- 18: row types: Settling row without fee_bp_basis is unknown; Cancelled and Expired distinct ----
test("18: v2SwapRowFields: missing fee_bp_basis is unknown; Cancelled and Expired are distinct", () => {
  const settling = v2SwapRowFields({ state_label: "Settling", taker_credit: { pct: 99 } });
  assert.equal(settling.feeBpBasisKnown, false);                                 // unknown, not an error
  assert.equal(settling.feeBpBasis, null);
  assert.equal(settling.stateLabel, "Settling");
  const cancelled = v2SwapRowFields({ offer_state: "cancelled", fee_bp_basis: "offer" });
  const expired = v2SwapRowFields({ offer_state: "expired_locked" });
  assert.deepEqual([cancelled.cancelled, cancelled.expired], [true, false]);
  assert.deepEqual([expired.cancelled, expired.expired], [false, true]);
  assert.equal(cancelled.feeBpBasis, "offer");
});

// ---- 19: WS24: a vault take with no offer id gives pollPath null ----
test("19: hostedV2Decision for a vault take with no offer id returns pollPath null", () => {
  const d = hostedV2Decision({ offer: { v: 2, release: "attested", chain: "solana" }, account: { vault: true, auth: "bearer" } });
  assert.equal(d.ok, true);
  assert.equal(d.pollPath, null);
});

// readV2StatusGate client helper: reads status, then health only when the booleans are absent.
test("readV2StatusGate reads health only when the status has no v2 booleans", async () => {
  let healthReads = 0;
  const client = {
    swapsStatus: async () => ({ code: "v1_off", available: false }),
    health: async () => { healthReads++; return { swaps: { live: true } }; },
  };
  const g = await readV2StatusGate(client);
  assert.equal(g.basis, "health_fallback");
  assert.equal(healthReads, 1);
  const withFields = { swapsStatus: async () => ({ v2_write_ok: true, v2_take_ok: true }), health: async () => { throw new Error("should not read"); } };
  const g2 = await readV2StatusGate(withFields);
  assert.equal(g2.basis, "fields");
});

test("verifyV2FeeMemo: prefix and this offer only", () => {
  assert.equal(verifyV2FeeMemo(`poaswap-fee:v2:${OFFER}`, OFFER).ok, true);
  assert.equal(verifyV2FeeMemo(`poaswap-fee:v2:${"b".repeat(64)}`, OFFER).ok, false);   // names another offer
  assert.equal(verifyV2FeeMemo("wrong:prefix", OFFER).ok, false);
});

// builders refuse a key-shaped field and surface ?wallet=live on every wallet route.
test("wallet builders add ?wallet=live and refuse key-shaped fields", () => {
  assert.match(buildV2WalletCheck({ offer: OFFER, taker: "t" }).path, /\?wallet=live$/);
  assert.match(buildV2Payment({ offer: OFFER }).path, /\?wallet=live$/);
  assert.match(buildV2FeeCheck({ offer: OFFER, payer: "p", txid: "tx" }).path, /\?wallet=live$/);
  assert.throws(() => buildV2Fee({ offer: OFFER, payer: "p", seed: "x" }));
  assert.equal(readV2WalletCheck({ code: "not_found" }, { status: 404 }).gated, true);
  assert.equal(readV2Payment({ sent: true, chain: "solana", offer: OFFER }).sent, true);
});
