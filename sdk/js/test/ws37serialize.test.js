// WS37 Round 17 item 7 (spec jakegallen/poascan#323): serializeV2BundledTx, the unsigned bundled Solana serializer, and the
// explicit payer option on planV2TakePayment. Pure and offline: no network, no keys, no money. The bytes are byte-identical to
// the Python SDK (sdk/parity covers the cross-language check); the goldens here match tools/ws37_sdk_serialize_test.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";
import { serializeV2BundledTx, planV2TakePayment, checkV2BundledFeeShape } from "../src/index.js";

const WANT = "2M59vuWgsiuHAqQVB6KvuXuaBCJR8138gMAm4uCuR6EF";
const FEE = "327EPrmXp5rRFkcEG8zProMrmHx8BW4CX2Fe6rJrd8qs";
const PAYER = "gCr8XkSUeFUxTpZE8HrZMGC98XdGGVyakeocBNTDibJ";
const OTHER = "6QXY9cM9sX3LioL5m38AvdHbEFFiQiZNhKJjgnWPX3An";
const BH = "EWo1KkENqJgXTfLz6tGRqfu8XJVsELwmkHHUgPtHB1sc";
const OFFER = "a".repeat(64);

const GOLD_012_TX = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAIFCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkUAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFB4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAeAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFSlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjcjJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebnAwMCAAEMAgAAAAAbtwAAAAAAAwIAAgwCAAAAwNQBAAAAAAAEAE9wb2Fzd2FwLWZlZTp2MjphYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh";
const GOLD_SMALL_TX = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAIFCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkUAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFB4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAeAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFSlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjcjJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebnAwMCAAEMAgAAAIFPEgAAAAAAAwIAAgwCAAAA4S4AAAAAAAAEAE9wb2Fzd2FwLWZlZTp2MjphYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh";

function reply(amount, wl, fl, { withPayer = true, chain = "solana" } = {}) {
  const r = { chain, offer: { offer_id: OFFER, want: { to: WANT, amount, chain: "solana", asset: "SOL" } },
    fee: { to: FEE, lamports: fl },
    bundled_fee: { supported: true, chain: "solana", tx_version: "legacy", signer: "payer", fee_check: { route: "POST /api/wallet/v2/fee-check" },
      instructions: [{ program: "system", type: "transfer", to: WANT, lamports: wl },
        { program: "system", type: "transfer", to: FEE, lamports: fl },
        { program: "spl-memo", program_id: "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr", memo: "poaswap-fee:v2:" + OFFER }] } };
  if (withPayer) r.funds = { payer: PAYER };
  return r;
}

test("exported in Node and browser; serializer is keyless and pure", () => {
  for (const m of [SDK, BROWSER]) assert.equal(typeof m.serializeV2BundledTx, "function");
});

test("0.012 and 0.001200001 SOL serialize to the pinned golden bytes", () => {
  const a = serializeV2BundledTx(reply("0.012", 12000000, 120000), { recentBlockhash: BH });
  assert.equal(a.transaction, GOLD_012_TX);
  assert.equal(a.chain, "solana");
  assert.equal(a.numSignatures, 1);
  assert.equal(a.memo, "poaswap-fee:v2:" + OFFER);
  assert.equal(a.want.lamports, "12000000");
  assert.equal(a.fee.lamports, "120000");
  const b = serializeV2BundledTx(reply("0.001200001", 1200001, 12001), { recentBlockhash: BH });
  assert.equal(b.transaction, GOLD_SMALL_TX);
  assert.equal(b.want.lamports, "1200001");
});

test("serialized bytes pass the independent shape check", () => {
  const a = serializeV2BundledTx(reply("0.012", 12000000, 120000), { recentBlockhash: BH });
  const v = checkV2BundledFeeShape({ paymentB64: a.transaction, want: { to: WANT, lamports: "12000000" }, feeLeg: { to: FEE, lamports: "120000" }, taker: PAYER, offer: OFFER });
  assert.equal(v.ok, true, v.detail);
});

test("the plan input path equals the reply input path", () => {
  const plan = planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: false }), { bundledFee: true, payer: PAYER });
  const op = serializeV2BundledTx(plan, { recentBlockhash: BH, payer: PAYER });
  assert.equal(op.transaction, GOLD_012_TX);
});

test("payer present, explicit, conflicting and missing", () => {
  assert.equal(serializeV2BundledTx(reply("0.012", 12000000, 120000), { recentBlockhash: BH }).payer, PAYER);
  const oe = serializeV2BundledTx(reply("0.012", 12000000, 120000, { withPayer: false }), { recentBlockhash: BH, payer: PAYER });
  assert.equal(oe.transaction, GOLD_012_TX);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000, { withPayer: true }), { recentBlockhash: BH, payer: OTHER }), TypeError);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000, { withPayer: false }), { recentBlockhash: BH }), TypeError);
});

test("invalid inputs are rejected", () => {
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000), { recentBlockhash: "nope", payer: PAYER }), TypeError);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000), { payer: PAYER }), TypeError);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000, { chain: "ethereum" }), { recentBlockhash: BH, payer: PAYER }), TypeError);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 99999999, 120000), { recentBlockhash: BH, payer: PAYER }), TypeError);
  assert.throws(() => serializeV2BundledTx({ offer: { offer_id: OFFER } }, { recentBlockhash: BH, payer: PAYER }), TypeError);
});

test("planV2TakePayment payer option", () => {
  const expl = planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: false }), { bundledFee: true, payer: PAYER });
  assert.equal(expl.fee_check.payer, PAYER);
  assert.equal(expl.payer_hint, undefined);
  const fromReply = planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: true }), { bundledFee: true });
  assert.equal(fromReply.fee_check.payer, PAYER);
  const missing = planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: false }), { bundledFee: true });
  assert.equal(missing.fee_check.payer, null);
  assert.equal(typeof missing.payer_hint, "string");
  assert.throws(() => planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: true }), { bundledFee: true, payer: OTHER }), TypeError);
  const sepA = planV2TakePayment(reply("0.012", 12000000, 120000), { bundledFee: false });
  const sepB = planV2TakePayment(reply("0.012", 12000000, 120000), { bundledFee: false, payer: PAYER });
  assert.deepEqual(sepA, sepB);
});

test("WS37 R17 round 2: an altered bundled PLAN is validated and rejected before serialize", () => {
  // The plan input path used to only check the memo and hardcode the chain to Solana, so a tampered plan still serialized.
  const basePlan = () => planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: false }), { bundledFee: true, payer: PAYER });
  // the untampered plan still serializes to the golden
  assert.equal(serializeV2BundledTx(basePlan(), { recentBlockhash: BH, payer: PAYER }).transaction, GOLD_012_TX);

  let p = basePlan(); p.fee_check.chain = "ethereum";
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /Solana only/);
  p = basePlan(); p.tx_version = "v0";
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /tx_version must be legacy/);
  p = basePlan(); p.signer = "node";
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /signer must be payer/);
  p = basePlan(); p.instructions[1].lamports = 999999999;
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /exact 1% fee/);
  p = basePlan(); p.instructions[0].lamports = 0;
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /positive u64/);
  p = basePlan(); p.instructions[1].lamports = 0;
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /exact 1% fee/);
  p = basePlan(); const tmp = p.instructions[0]; p.instructions[0] = p.instructions[1]; p.instructions[1] = tmp;
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /exact 1% fee/);
  p = basePlan(); p.instructions[2].program_id = "11111111111111111111111111111111";
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /SPL Memo program/);
  p = basePlan(); p.instructions[0].program = "token";
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /system transfer/);
  p = basePlan(); p.instructions[2].memo = "poaswap-fee:v2:" + "b".repeat(64);
  assert.throws(() => serializeV2BundledTx(p, { recentBlockhash: BH, payer: PAYER }), /memo does not name this offer/);
});

test("WS37 R17 round 2: a supplied but invalid explicit payer is rejected", () => {
  assert.throws(() => planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: true }), { bundledFee: true, payer: "" }), /non-empty string/);
  assert.throws(() => planV2TakePayment(reply("0.012", 12000000, 120000, { withPayer: true }), { bundledFee: true, payer: 123 }), /non-empty string/);
  assert.throws(() => serializeV2BundledTx(reply("0.012", 12000000, 120000, { withPayer: true }), { recentBlockhash: BH, payer: "   " }), /non-empty string/);
});
