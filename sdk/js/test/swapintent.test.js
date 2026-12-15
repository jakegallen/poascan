// S9 part 2 (unreleased): the v2 intent-path helpers are pure, offline and sign/broadcast nothing. Hermetic: no fixture, no network;
// the builders only shape a request from inputs the caller already signed, and the readers normalize a reply object. Regression
// matrix for the S9 part 2 tester report. Mirrors sdk/python/tests/test_swapintent.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  V2_INTENT, V2_RESERVE_CODES, isV2Paused, v2MinWant, validateV2Offer, v2CancelGuard, validateV2Fill,
  buildV2IntentReserve, buildHostedV2IntentReserve, v2IntentStatusPath, hostedV2IntentStatusPath,
  readV2Intent, readV2IntentList, classifyV2FillError, SwapValidationError,
  HOSTED_V2, HOSTED_V2_ROUTES, HOSTED_V2_CODES, hostedV2Decision, classifyHostedV2Reply,
} from "../src/index.js";

const goodFill = () => ({ type: "swap-fill", offer: "OFFER1", v: 2, proof: { chain: "solana", ref: "SIG1", raw: "YmFzZTY0" } });
const codes = (r) => r.issues.map((i) => i.code);

test("V2_INTENT constants are frozen with the documented paths and minimums", () => {
  assert.equal(V2_INTENT.selfCustodyPath, "/api/swap-v2-intent");
  assert.equal(V2_INTENT.hostedReservePath, "/api/hosted/swap-v2-intent");
  assert.equal(V2_INTENT.publicStatusBase, "/api/swap-v2-intents");
  assert.equal(V2_INTENT.minWant.solana, "0.001");
  assert.equal(V2_INTENT.minWant.ethereum, "0.0001");
  assert.equal(V2_INTENT.minWant.base, "0.00001");
  assert.equal(V2_INTENT.maxSignedTxChars, 12000);
  assert.throws(() => { V2_INTENT.maxSignedTxChars = 1; });
  assert.ok(typeof V2_RESERVE_CODES.v2_offer_reserved === "string");
});

test("isV2Paused reads the code from a reply, an error-like object and a bare string", () => {
  assert.equal(isV2Paused({ code: "v2_paused" }), true);
  assert.equal(isV2Paused({ body: { code: "v2_paused" } }), true);
  assert.equal(isV2Paused("v2_paused"), true);
  assert.equal(isV2Paused({ code: "v2_cutoff" }), false);
  assert.equal(isV2Paused(null), false);
});

test("v2MinWant falls back to the documented default and prefers a params value", () => {
  const def = v2MinWant("solana");
  assert.equal(def.amount, "0.001");
  assert.equal(def.asset, "SOL");
  assert.equal(def.source, "default");
  assert.equal(def.units, 1000000n); // 0.001 SOL in lamports
  const fromParams = v2MinWant("solana", { swap_v2_min_want: { solana: "0.002" } });
  assert.equal(fromParams.amount, "0.002");
  assert.equal(fromParams.source, "params");
  assert.equal(fromParams.units, 2000000n);
  assert.equal(v2MinWant("dogecoin").asset, null); // unsupported chain
  assert.equal(v2MinWant("ethereum").asset, "ETH");
});

test("validateV2Offer enforces the v2 minimum want, native asset and supported chain", () => {
  const ok = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "SOL", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.equal(ok.ok, true);
  const below = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "SOL", amount: "0.0005" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(below).includes("v2_want_below_min"));
  const wrongAsset = validateV2Offer({ amount: "10.000000", want: { chain: "solana", asset: "USDC", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(wrongAsset).includes("v2_non_native_want"));
  const badChain = validateV2Offer({ amount: "10.000000", want: { chain: "bitcoin", asset: "BTC", amount: "0.5" }, expiresTs: 2000, ts: 1000 });
  assert.ok(codes(badChain).includes("chain_unsupported"));
});

test("v2CancelGuard reports unknown when the grace is not in params, and in/after the grace otherwise", () => {
  const unknown = v2CancelGuard({ expiresTs: 1000, nowTs: 5000, params: {} });
  assert.equal(unknown.ok, null);
  assert.match(unknown.reason, /grace_unknown/);
  const inGrace = v2CancelGuard({ expiresTs: 1000, nowTs: 1100, params: { swap_v2_settle_grace_s: 600 } });
  assert.equal(inGrace.ok, false);
  assert.equal(inGrace.code, "v2_cancel_in_grace");
  assert.equal(inGrace.cancelAfterTs, 1600);
  const past = v2CancelGuard({ expiresTs: 1000, nowTs: 2000, params: { swap_v2_settle_grace_s: 600 } });
  assert.equal(past.ok, true);
  assert.equal(past.cancelAfterTs, 1600);
});

test("validateV2Fill checks the envelope and buildV2IntentReserve throws on a misshaped fill", () => {
  assert.equal(validateV2Fill(goodFill()).ok, true);
  assert.ok(codes(validateV2Fill({ ...goodFill(), v: 1 })).includes("v2_unknown_version"));
  assert.ok(codes(validateV2Fill({ ...goodFill(), type: "swap-offer" })).includes("v2_bad_request"));
  assert.ok(codes(validateV2Fill({ ...goodFill(), proof: { chain: "solana", ref: "x" } })).includes("v2_bad_request")); // raw missing
  assert.ok(codes(validateV2Fill({ ...goodFill(), proof: { chain: "bitcoin", ref: "x", raw: "y" } })).includes("chain_unsupported"));
  const req = buildV2IntentReserve(goodFill());
  assert.deepEqual(req, { method: "POST", path: "/api/swap-v2-intent", body: { fill: goodFill() } });
  assert.throws(() => buildV2IntentReserve({ type: "swap-fill", v: 1 }), SwapValidationError);
});

test("buildHostedV2IntentReserve validates offer and signed_tx size", () => {
  const req = buildHostedV2IntentReserve({ offer: "OFFER1", signedTx: "AQID" });
  assert.deepEqual(req, { method: "POST", path: "/api/hosted/swap-v2-intent", body: { offer: "OFFER1", signed_tx: "AQID" } });
  assert.throws(() => buildHostedV2IntentReserve({ offer: "", signedTx: "AQID" }), SwapValidationError);
  assert.throws(() => buildHostedV2IntentReserve({ offer: "O", signedTx: "" }), SwapValidationError);
  assert.throws(() => buildHostedV2IntentReserve({ offer: "O", signedTx: "A".repeat(12001) }), SwapValidationError);
});

test("status path builders encode the segment and the query", () => {
  assert.equal(v2IntentStatusPath("OFFER 1"), "/api/swap-v2-intents/OFFER%201");
  assert.equal(hostedV2IntentStatusPath({ offer: "O1", ref: "R1" }), "/api/hosted/swap-v2-intent?offer=O1&ref=R1");
  assert.equal(hostedV2IntentStatusPath({}), "/api/hosted/swap-v2-intent");
});

test("readV2Intent normalizes states, passes the fill through and reads attestations", () => {
  const r = readV2Intent({ ok: true, offer: "O1", ref: "R1", state: "landed", release: "attested", fill: { secret: 1 },
    fill_txid: "TX1", ttl_s: 900, idempotent_replay: true,
    attestations: { external_final_signers: 3, k: 5, deadline_ts: 2000, escrow_open: true } });
  assert.equal(r.state, "landed");
  assert.equal(r.active, true);
  assert.equal(r.idempotentReplay, true);
  assert.equal(r.ttlS, 900);
  assert.deepEqual(r.fill, { secret: 1 }); // untouched
  assert.equal(r.attestations.externalFinalSigners, 3);
  assert.equal(r.attestations.k, 5);
  assert.equal(readV2Intent({ state: "dead", why: "no landing" }).active, false);
  assert.equal(readV2Intent({ state: "reserved" }).active, true);
});

test("readV2IntentList marks the offer spoken for while any row holds it", () => {
  const list = readV2IntentList([{ ref: "R1", taker: "poa1a", state: "broadcast", created: 1000 }, { ref: "R2", taker: "poa1b", state: "dead" }]);
  assert.equal(list.ok, true);
  assert.equal(list.rows.length, 2);
  assert.equal(list.activeCount, 1);
  assert.equal(list.spokenFor, true);
  assert.equal(list.rows[0].hasFill, false);
  const empty = readV2IntentList([{ state: "dead" }]);
  assert.equal(empty.spokenFor, false);
  assert.equal(readV2IntentList(null).ok, false);
});

test("classifyV2FillError tells keep-polling from re-sign, and treats a bare pause as temporary", () => {
  const temp = classifyV2FillError({ fill_error_kind: "temporary" });
  assert.equal(temp.retry, true);
  assert.equal(temp.resign, false);
  const perm = classifyV2FillError({ fill_error_kind: "permanent" });
  assert.equal(perm.retry, false);
  assert.equal(perm.resign, true);
  const paused = classifyV2FillError({ code: "v2_paused" });
  assert.equal(paused.kind, "temporary");
  assert.equal(paused.paused, true);
  assert.equal(paused.resign, false);
  // a pause longer than max_tx_age_s surfaces as fill_error_kind permanent and wins over the pause
  const pausedPerm = classifyV2FillError({ code: "v2_paused", fill_error_kind: "permanent" });
  assert.equal(pausedPerm.resign, true);
  assert.equal(classifyV2FillError({}).kind, null);
});

// S11.5 item 3: the hosted take split. Pure decision and reply classifier; no network, no keys, nothing signed or broadcast.
test("HOSTED_V2 paths are the documented hosted routes and frozen", () => {
  assert.equal(HOSTED_V2.takePath, "/api/hosted/swap-take");
  assert.equal(HOSTED_V2.intentPath, "/api/hosted/swap-v2-intent");
  assert.equal(HOSTED_V2.intentPath, V2_INTENT.hostedReservePath); // same route, kept here so the split reads whole
  assert.equal(HOSTED_V2.linkAutoPath, "/api/link-auto");
  assert.throws(() => { HOSTED_V2.takePath = "x"; });
  assert.equal(HOSTED_V2_ROUTES.vaultTake, "hosted_vault_take");
  assert.ok(typeof HOSTED_V2_CODES.hosted_vault_required === "string");
});

test("hostedV2Decision routes a vault (bearer) account to swap-take with the node paying", () => {
  const d = hostedV2Decision({ offer: { id: "OF1", v: 2, chain: "solana" }, account: { vault: true, auth: "bearer" } });
  assert.equal(d.ok, true);
  assert.equal(d.route, HOSTED_V2_ROUTES.vaultTake);
  assert.equal(d.method, "POST");
  assert.equal(d.path, "/api/hosted/swap-take");
  assert.deepEqual(d.body, { offer: "OF1" });
  assert.equal(d.needsSignedTx, false);
  assert.equal(d.pollPath, "/api/swap-v2-intents/OF1");
  assert.equal(d.reasonCode, null);
});

test("hostedV2Decision routes an own-verified-address account to the bring-your-own hosted intent", () => {
  const d = hostedV2Decision({ offer: { id: "OF2", release: "on_quorum", chain: "base" }, account: { verifiedWantLink: true, auth: "pk" } });
  assert.equal(d.ok, true);
  assert.equal(d.route, HOSTED_V2_ROUTES.byoIntent);
  assert.equal(d.path, "/api/hosted/swap-v2-intent");
  assert.equal(d.needsSignedTx, true);
  assert.equal(d.body, null); // the caller builds the body with buildHostedV2IntentReserve (it signs nothing here)
  assert.equal(d.pollPath, "/api/hosted/swap-v2-intent?offer=OF2");
});

test("hostedV2Decision refuses a pk_-only account with hosted_vault_required and never names a key", () => {
  const d = hostedV2Decision({ offer: { id: "OF3", v: 2 }, account: { auth: "pk" } });
  assert.equal(d.ok, false);
  assert.equal(d.route, null);
  assert.equal(d.reasonCode, "hosted_vault_required");
  assert.equal(d.guidance, "/api/link-auto");
  assert.ok(/vault/i.test(d.reason) && /link-auto/.test(d.reason));
  assert.ok(!/\bpk_[A-Za-z0-9]/.test(d.reason)); // guidance names no key material
});

test("hostedV2Decision will not treat a pk_ auth as a vault even if vault:true is passed", () => {
  const d = hostedV2Decision({ offer: { id: "OF3b", v: 2 }, account: { vault: true, auth: "pk" } });
  assert.equal(d.reasonCode, "hosted_vault_required"); // a pk_ key alone 401s on swap-take
});

test("hostedV2Decision fails closed on an unknown version and flags a non-v2 offer", () => {
  const unknown = hostedV2Decision({ offer: "BAREID", account: { vault: true, auth: "bearer" } });
  assert.equal(unknown.ok, false);
  assert.equal(unknown.reasonCode, "swap_v2_unverified");
  assert.equal(unknown.isV2, null);
  const v1 = hostedV2Decision({ offer: { id: "OF4", v: 1 }, account: { vault: true, auth: "bearer" } });
  assert.equal(v1.ok, false);
  assert.equal(v1.route, HOSTED_V2_ROUTES.v1Hosted);
  assert.equal(v1.reasonCode, "not_v2_offer");
});

test("hostedV2Decision rejects an unsupported want chain before choosing a route", () => {
  const d = hostedV2Decision({ offer: { id: "OF5", v: 2, want: { chain: "bitcoin" } }, account: { vault: true, auth: "bearer" } });
  assert.equal(d.reasonCode, "chain_unsupported");
  assert.equal(d.ok, false);
});

test("classifyHostedV2Reply flags an idempotent replay as not a second payment", () => {
  const c = classifyHostedV2Reply({ ok: true, idempotent_replay: true, state: "reserved" });
  assert.equal(c.idempotentReplay, true);
  assert.equal(c.blockhashExpired, false);
  assert.ok(/not a second payment/.test(c.reason));
});

test("classifyHostedV2Reply marks a reserve-stage refusal as nothing paid", () => {
  const byCode = classifyHostedV2Reply({ code: "v2_offer_reserved" });
  assert.equal(byCode.nothingPaid, true);
  assert.equal(byCode.dead, false);
  const byStage = classifyHostedV2Reply({ ok: false, stage: "reserve" });
  assert.equal(byStage.nothingPaid, true);
});

test("classifyHostedV2Reply treats a Solana blockhash expiry as dead, nothing paid, re-sign", () => {
  const c = classifyHostedV2Reply({ code: "blockhash_expired" });
  assert.equal(c.blockhashExpired, true);
  assert.equal(c.dead, true);
  assert.equal(c.nothingPaid, true);
  assert.equal(c.resign, true);
  const none = classifyHostedV2Reply({ ok: true, state: "broadcast" });
  assert.equal(none.nothingPaid, false);
  assert.equal(none.resign, false);
});
