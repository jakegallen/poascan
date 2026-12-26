// WS35 (poascan #323) Addendum 2: the SDK side of the atomic Solana bundled-fee alignment, plus the item 3 quote
// builder and the item 4 upgrade-notice fix. Pure and keyless: the SDK signs nothing, sends nothing, opens no socket.
// Mirrors sdk/python/tests/test_r15_bundled_fee.py. Builds its own signed-shape bytes (no solana dependency).
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildV2PrepareTake, readV2PrepareTake, readV2BundledFee, planV2TakePayment, v2FeeNextStep,
  checkV2BundledFeeShape, checkV2PaymentShape, MEMO_PROGRAM_ID, expectedV2FeeLamports, readV2Fee, v2FeeUnlock,
  buildSwapsQuote, upgradeAvailableNotice,
} from "../src/index.js";
import { base58Encode, base58Decode } from "../src/selfcustody.js";

const SYSTEM = "11111111111111111111111111111111";
const OID = "a".repeat(64);
const key = (seed) => { const b = new Uint8Array(32); b[0] = seed; b[31] = seed; return base58Encode(b); };
const TAKER = key(10), WANT_TO = key(20), FEE_TO = key(30);
const WANT_LAMPORTS = 1000000;
const FEE_LAMPORTS = Number(expectedV2FeeLamports(WANT_LAMPORTS));

function shortvec(n) { const out = []; let v = n; for (;;) { let b = v & 0x7f; v >>= 7; if (v) b |= 0x80; out.push(b); if (!v) break; } return out; }
function transferData(l) { const out = [2, 0, 0, 0]; let v = BigInt(l); for (let i = 0; i < 8; i++) { out.push(Number(v & 0xffn)); v >>= 8n; } return out; }
function memoIx(text) { return { prog: MEMO_PROGRAM_ID, accts: [], data: [...Buffer.from(text, "utf8")] }; }

function buildBundled(ixs, { keys = [TAKER, WANT_TO, FEE_TO, SYSTEM, MEMO_PROGRAM_ID], numSignatures = 1, versioned = false, lookups = 0, trailing = false } = {}) {
  const idx = (k) => keys.indexOf(k);
  let out = [];
  out = out.concat(shortvec(numSignatures));
  out = out.concat(new Array(numSignatures * 64).fill(0));
  if (versioned) out.push(0x80);
  out = out.concat([1, 0, 1]);
  out = out.concat(shortvec(keys.length));
  for (const k of keys) out = out.concat([...base58Decode(k)]);
  out = out.concat(new Array(32).fill(7));
  out = out.concat(shortvec(ixs.length));
  for (const ix of ixs) out = out.concat([idx(ix.prog)], shortvec(ix.accts.length), ix.accts.map(idx), shortvec(ix.data.length), ix.data);
  if (versioned) out = out.concat(shortvec(lookups));
  if (trailing) out = out.concat([0, 0]);
  return Buffer.from(out).toString("base64");
}

function goodIxs(memo) {
  return [
    { prog: SYSTEM, accts: [TAKER, WANT_TO], data: transferData(WANT_LAMPORTS) },
    { prog: SYSTEM, accts: [TAKER, FEE_TO], data: transferData(FEE_LAMPORTS) },
    memoIx(memo !== undefined ? memo : "poaswap-fee:v2:" + OID),
  ];
}

function reply(over = {}) {
  const r = {
    offer: { offer_id: OID, want: { to: WANT_TO, lamports: WANT_LAMPORTS } }, chain: "solana",
    fee: { to: FEE_TO, lamports: FEE_LAMPORTS }, method: "bundled", fee_after_take: true, take_plan: { x: 1 },
    funds: { payer: "Payer1" }, intent: null, never: null,
    bundled_fee: {
      supported: true, default: false, chain: "solana", tx_version: "legacy", signer: "payer",
      instructions: [
        { program: "system", type: "transfer", from: "payer", to: WANT_TO, lamports: WANT_LAMPORTS },
        { program: "system", type: "transfer", from: "payer", to: FEE_TO, lamports: FEE_LAMPORTS },
        { program: "spl-memo", program_id: MEMO_PROGRAM_ID, memo: "poaswap-fee:v2:" + OID },
      ],
      fee_check: { route: "POST /api/wallet/v2/fee-check", txid: "bundled payment signature" },
    },
  };
  return { ...r, ...over };
}

test("prepare-take: build never sends bundled_fee, ?wallet=live default, payer optional", () => {
  const b = buildV2PrepareTake({ offer: OID, taker: "poa1" + "t".repeat(38) });
  assert.deepEqual(b.body, { offer: OID, taker: "poa1" + "t".repeat(38) });
  assert.ok(!("bundled_fee" in b.body));
  assert.ok(b.path.endsWith("?wallet=live"));
  assert.equal(buildV2PrepareTake({ offer: OID, taker: "poa1" + "t".repeat(38), payer: "Payer1" }).body.payer, "Payer1");
  assert.throws(() => buildV2PrepareTake({ offer: "nope", taker: "poa1x" }), TypeError);
  assert.throws(() => buildV2PrepareTake({ offer: OID, taker: "" }), TypeError);
});

test("prepare-take: read contract descriptor, no key, ETH, 404/409/503", () => {
  const r = readV2PrepareTake(reply());
  assert.ok(r.ok && r.bundledFeeSupported && r.method === "bundled");
  assert.equal(readV2PrepareTake(reply({ bundled_fee: undefined })).bundledFeeSupported, false);
  assert.equal(readV2PrepareTake(reply({ chain: "base", bundled_fee: undefined })).bundledFeeSupported, false);
  assert.equal(readV2PrepareTake({ code: "not_found" }).gated, true);
  assert.equal(readV2PrepareTake({ code: "offer_cancelled" }).ok, false);
  assert.equal(readV2PrepareTake({ code: "offer_filled" }).code, "offer_filled");
  assert.equal(readV2PrepareTake({}, { status: 503 }).ok, false);
});

test("descriptor: supported and fail-closed mismatches", () => {
  const d = readV2BundledFee(reply());
  assert.ok(d.supported && d.reason === null && d.wantTo === WANT_TO && d.feeVault === FEE_TO);
  const wrongFee = reply(); wrongFee.bundled_fee.instructions[1].lamports = 999999;
  assert.equal(readV2BundledFee(wrongFee).supported, false);
  const wrongVault = reply(); wrongVault.bundled_fee.instructions[1].to = key(99);
  assert.equal(readV2BundledFee(wrongVault).supported, false);
  const wrongOrder = reply(); wrongOrder.bundled_fee.instructions.reverse();
  assert.equal(readV2BundledFee(wrongOrder).supported, false);
  const wrongMemo = reply(); wrongMemo.bundled_fee.instructions[2].memo = "poaswap-fee:v2:" + "b".repeat(64);
  assert.equal(readV2BundledFee(wrongMemo).supported, false);
  const wrongProg = reply(); wrongProg.bundled_fee.instructions[2].program_id = "WrongMemoProgram1111111111111111111111111111";
  assert.equal(readV2BundledFee(wrongProg).supported, false);
  const def = reply(); def.bundled_fee.default = true;
  assert.equal(readV2BundledFee(def).default, true);
});

// WS36 Round 16 item 1: offer.want.amount is a SOL amount. Build a reply whose want.amount is `amount` (SOL) and whose
// instruction/fee lamports match `wantLamports` so a correct conversion keeps the descriptor supported.
function replyAmount(amount, wantLamports, feeLamports) {
  const fee = feeLamports !== undefined ? feeLamports : Number(expectedV2FeeLamports(wantLamports));
  return {
    offer: { offer_id: OID, want: { to: WANT_TO, amount } }, chain: "solana",
    fee: { to: FEE_TO, lamports: fee }, method: "bundled", fee_after_take: true,
    bundled_fee: {
      supported: true, default: false, chain: "solana", tx_version: "legacy", signer: "payer",
      instructions: [
        { program: "system", type: "transfer", from: "payer", to: WANT_TO, lamports: wantLamports },
        { program: "system", type: "transfer", from: "payer", to: FEE_TO, lamports: fee },
        { program: "spl-memo", program_id: MEMO_PROGRAM_ID, memo: "poaswap-fee:v2:" + OID },
      ],
      fee_check: { route: "POST /api/wallet/v2/fee-check", txid: "bundled payment signature" },
    },
  };
}

test("WS36 R16: want.amount is SOL, converted exactly to integer lamports", () => {
  const cases = [
    ["0.012", 12000000], ["0.001", 1000000], ["1.23456789", 1234567890],
    ["1.234567891", 1234567891], ["0.000000001", 1], ["1", 1000000000], ["0.0120000000", 12000000],
  ];
  for (const [amount, lam] of cases) {
    const d = readV2BundledFee(replyAmount(amount, lam));
    assert.ok(d.supported, `${amount}: ${d.reason}`);
    assert.equal(d.wantLamports, String(lam));
    assert.equal(planV2TakePayment(replyAmount(amount, lam), { bundledFee: true }).mode, "bundled_fee");
  }
  // numeric (JSON number) amounts, including an exponent-form small number
  assert.equal(readV2BundledFee(replyAmount(1, 1000000000)).wantLamports, "1000000000");
  assert.equal(readV2BundledFee(replyAmount(0.012, 12000000)).wantLamports, "12000000");
  assert.equal(readV2BundledFee(replyAmount(0.0000001, 100)).wantLamports, "100");
});

test("WS36 R16: explicit want.lamports, conflicts, and fail-closed rejects (never throws)", () => {
  // explicit want.lamports (amount absent) works
  const wl = replyAmount("0.001", 1000000); wl.offer.want = { to: WANT_TO, lamports: 1000000 };
  assert.ok(readV2BundledFee(wl).supported);
  // both present and equal is fine
  const both = replyAmount("0.001", 1000000); both.offer.want.lamports = 1000000;
  assert.ok(readV2BundledFee(both).supported);
  // conflicting amount and lamports fail
  const conflict = replyAmount("0.001", 1000000); conflict.offer.want.lamports = 2000000;
  assert.equal(readV2BundledFee(conflict).supported, false);
  // a lamport-valued amount ("12000000" means 12000000 SOL) against a SOL-sized instruction fails
  assert.equal(readV2BundledFee(replyAmount("12000000", 12000000)).supported, false);
  // sub-lamport precision, zero, malformed strings, booleans, non-finite, overflow -> false, no throw
  for (const bad of ["1.2345678915", "0", ".5", "1.", "", " 12", "1e3", "0x10", "12,0", true, null, {}, [], NaN, Infinity, -1, "99999999999999999999"]) {
    const r = replyAmount("0.001", 1000000); r.offer.want = { to: WANT_TO, amount: bad };
    assert.equal(readV2BundledFee(r).supported, false, `bad amount ${String(bad)} should fail`);
  }
  // non-Solana want.chain / want.asset fail even when the lamports match
  const badChain = replyAmount("0.001", 1000000); badChain.offer.want.chain = "ethereum";
  assert.equal(readV2BundledFee(badChain).supported, false);
  const badAsset = replyAmount("0.001", 1000000); badAsset.offer.want.asset = "USDC";
  assert.equal(readV2BundledFee(badAsset).supported, false);
  // the default planner without opt-in stays separate_fee
  assert.equal(planV2TakePayment(replyAmount("0.012", 12000000)).mode, "separate_fee");
});

test("planner: default separate, opt-in bundled, opt-in unsupported falls back", () => {
  const p0 = planV2TakePayment(reply());
  assert.equal(p0.mode, "separate_fee");
  assert.equal(p0.instructions, null);
  const p = planV2TakePayment(reply(), { bundledFee: true });
  assert.equal(p.mode, "bundled_fee");
  assert.equal(p.fee_step, "none: do not call v2/fee");
  assert.equal(p.fee_check.chain, "solana");
  assert.equal(p.instructions.length, 3);
  const pu = planV2TakePayment(reply({ bundled_fee: undefined }), { bundledFee: true });
  assert.equal(pu.mode, "separate_fee");
  assert.ok(pu.bundled_fee_requested && pu.bundled_fee_supported === false && pu.reason);
});

const WANT = { chain: "solana", asset: "SOL", to: WANT_TO, lamports: String(WANT_LAMPORTS) };
const FEE = { to: FEE_TO, lamports: String(FEE_LAMPORTS) };
const chk = (b64) => checkV2BundledFeeShape({ paymentB64: b64, want: WANT, feeLeg: FEE, taker: TAKER, offer: OID });

test("shape check: accepts the exact 3-instruction tx", () => {
  const v = chk(buildBundled(goodIxs()));
  assert.ok(v.ok, v.detail);
  assert.equal(v.want.lamports, String(WANT_LAMPORTS));
  assert.equal(v.fee.lamports, String(FEE_LAMPORTS));
});

test("shape check: rejects fee-only, wrong order, extra ix, trailing, v0 lookups, wrong fee, wrong memo", () => {
  assert.equal(chk(buildBundled([{ prog: SYSTEM, accts: [TAKER, FEE_TO], data: transferData(FEE_LAMPORTS) }, memoIx("poaswap-fee:v2:" + OID)])).ok, false);
  const swapped = goodIxs(); [swapped[0], swapped[1]] = [swapped[1], swapped[0]];
  assert.equal(chk(buildBundled(swapped)).ok, false);
  assert.equal(chk(buildBundled(goodIxs().concat([{ prog: SYSTEM, accts: [TAKER, WANT_TO], data: transferData(1) }]))).ok, false);
  assert.equal(chk(buildBundled(goodIxs(), { trailing: true })).ok, false);
  assert.equal(chk(buildBundled(goodIxs(), { versioned: true, lookups: 1 })).ok, false);
  const badFee = goodIxs(); badFee[1].data = transferData(FEE_LAMPORTS + 1);
  assert.equal(chk(buildBundled(badFee)).ok, false);
  assert.equal(chk(buildBundled(goodIxs("poaswap-fee:v2:" + "b".repeat(64)))).ok, false);
});

test("the existing checkV2PaymentShape default still refuses a bundled fee", () => {
  const b64 = buildBundled([
    { prog: SYSTEM, accts: [TAKER, WANT_TO], data: transferData(WANT_LAMPORTS) },
    { prog: SYSTEM, accts: [TAKER, FEE_TO], data: transferData(FEE_LAMPORTS) }]);
  assert.equal(checkV2PaymentShape({ paymentB64: b64, want: WANT, feeLeg: FEE, taker: TAKER }).ok, false);
});

test("fee next step cases and 409 fee_paid idempotent", () => {
  const pl = planV2TakePayment(reply(), { bundledFee: true });
  assert.equal(v2FeeNextStep({ plan: pl, paymentLanded: null }).next, "wait");
  assert.equal(v2FeeNextStep({ plan: pl, paymentLanded: true }).next, "fee_check");
  assert.equal(v2FeeNextStep({ plan: pl, feeCheck: { paid: true }, paymentLanded: true }).next, "done");
  assert.equal(v2FeeNextStep({ plan: pl, feeCheck: { pending: true }, paymentLanded: true }).next, "wait");
  assert.equal(v2FeeNextStep({ plan: pl, feeCheck: { unpaid: true }, paymentLanded: true }).next, "stop");
  assert.equal(v2FeeNextStep({ plan: pl, feeCheck: { stop: true, reused: true }, paymentLanded: true }).next, "stop");
  assert.equal(v2FeeNextStep({ plan: planV2TakePayment(reply()) }).next, "separate_fee");
  const r = readV2Fee({ code: "fee_paid" }, { status: 409 });
  assert.ok(r.paid && r.recovered && r.feeDue === false);
});

test("v2FeeUnlock bundled evidence unlocks; fee-only stays refused", () => {
  const ok = v2FeeUnlock({ takeRef: { readable: true, successful: true, isFeeTx: true, bundledFee: true, paidTo: "MakerX", paidAmount: "1000000" }, want: { to: "MakerX", amount: "1000000" } });
  assert.ok(ok.unlock && ok.basis === "take_ref");
  const feeOnly = v2FeeUnlock({ takeRef: { readable: true, successful: true, isFeeTx: true, bundledFee: true, paidTo: "Vault", paidAmount: "10000" }, want: { to: "MakerX", amount: "1000000" } });
  assert.equal(feeOnly.unlock, false);
});

test("item 3 swaps quote builder and item 4 upgrade notice", () => {
  assert.equal(buildSwapsQuote().path, "/api/v1/swaps/quote");
  const b = buildSwapsQuote({ maker: "poa1" + "m".repeat(38), limit: 5, asset: "sol" });
  assert.ok(b.path.includes("maker=poa1") && b.path.includes("asset=SOL"));
  assert.throws(() => buildSwapsQuote({ limit: 0 }), TypeError);
  assert.throws(() => buildSwapsQuote({ asset: "DOGE" }), TypeError);
  assert.equal(upgradeAvailableNotice("0.10.2", "0.10.2"), null);
  assert.equal(upgradeAvailableNotice("0.10.1", "0.10.2"), null);
  assert.equal(upgradeAvailableNotice("nope", "0.10.2"), null);
  assert.ok(upgradeAvailableNotice("0.10.3", "0.10.2"));
});
