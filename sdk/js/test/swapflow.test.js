// SDK S7 (POASwap #196 items 1, 2): swap v2 readiness and the buy flow shape, feature-detected. Pure, offline: no network.
import { test } from "node:test";
import assert from "node:assert/strict";
import { swapFlowShape, SWAP_FLOW_VERSIONS, BUY_FLOW_V1_STEPS, BUY_APPROVALS_V1, BUY_FLOW_V2_STEPS, BUY_APPROVALS_V2, TRADE_STEPS } from "../src/index.js";

test("constants: v1 steps and approval count", () => {
  assert.deepEqual([...SWAP_FLOW_VERSIONS], ["v1", "v2"]);
  assert.equal(BUY_APPROVALS_V1, 3);
  assert.equal(BUY_FLOW_V1_STEPS.filter((s) => s.signs).length, 3);
  assert.deepEqual(BUY_FLOW_V1_STEPS.map((s) => s.name),
    ["quote", "preflight", "approve", "take", "sign_receipt", "broadcast", "await_fill", "settled"]);
});

test("constants: v2 steps carry one signature and no receipt/broadcast", () => {
  assert.equal(BUY_APPROVALS_V2, 1);
  assert.equal(BUY_FLOW_V2_STEPS.filter((s) => s.signs).length, 1);
  assert.deepEqual(BUY_FLOW_V2_STEPS.map((s) => s.name),
    ["quote", "preflight", "prepare_take", "sign_payment", "submit_intent", "await_fill", "settled"]);
  assert.equal(BUY_FLOW_V2_STEPS.find((s) => s.signs).name, "sign_payment");
  assert.ok(!BUY_FLOW_V2_STEPS.some((s) => s.name === "sign_receipt" || s.name === "broadcast"));
});

test("default (nothing advertised) is v1, byte-stable shape", () => {
  for (const info of [null, undefined, {}, { unrelated: true }, 42, "x"]) {
    const r = swapFlowShape(info);
    assert.equal(r.version, "v1");
    assert.equal(r.buy.approvals, 3);
    assert.equal(r.buy.claimStep, true);
    assert.equal(r.detected.swapV2, false);
    assert.equal(r.detected.flowShape, false);
    assert.deepEqual(r.unverified, []);
    assert.equal(r.readOnly, true);
    assert.deepEqual(r.take.steps, [...TRADE_STEPS]);
  }
});

test("swap_v2 flag flips to v2; v2 intent-path steps, one signature by default", () => {
  const r = swapFlowShape({ swap_v2: true });
  assert.equal(r.version, "v2");
  assert.equal(r.detected.swapV2, true);
  assert.equal(r.buy.approvals, 1);
  assert.equal(r.buy.claimStep, false);
  assert.equal(r.unverified.length, 3);
  // the live v2 step list, not the legacy v1 steps
  assert.deepEqual(r.buy.steps.map((s) => s.name), BUY_FLOW_V2_STEPS.map((s) => s.name));
  assert.ok(!r.buy.steps.some((s) => s.name === "sign_receipt" || s.name === "broadcast"));
  assert.equal(r.buy.steps.filter((s) => s.signs).length, 1);
});

test("flow_shape flag alone also flips to v2", () => {
  const r = swapFlowShape({ features: { flow_shape: "on" } });
  assert.equal(r.version, "v2");
  assert.equal(r.detected.flowShape, true);
  assert.equal(r.detected.sources.find((s) => s.flag === "flow_shape").path, "features.flow_shape");
});

test("nested scopes and camelCase keys detected", () => {
  assert.equal(swapFlowShape({ capabilities: { swapV2: 1 } }).version, "v2");
  assert.equal(swapFlowShape({ flags: { fewer_buy_approvals: "yes" } }).version, "v2");
  assert.equal(swapFlowShape({ swap: { v2_ready: "ready" } }).version, "v2");
});

test("server-stated v2 approvals and claim_step override the v2 defaults", () => {
  const r = swapFlowShape({ swap_v2: true, buy_approvals: 2, claim_step: true });
  assert.equal(r.version, "v2");
  assert.equal(r.buy.approvals, 2);
  assert.equal(r.buy.claimStep, true);
  // the step list stays the live v2 intent-path steps, with no v1 receipt/broadcast
  assert.deepEqual(r.buy.steps.map((s) => s.name), BUY_FLOW_V2_STEPS.map((s) => s.name));
});

test("buy_approvals rejects non-integer / negative (count falls back to the v2 default 1)", () => {
  assert.equal(swapFlowShape({ swap_v2: true, buy_approvals: 1.5 }).buy.approvals, 1);
  assert.equal(swapFlowShape({ swap_v2: true, buy_approvals: -1 }).buy.approvals, 1);
  assert.equal(swapFlowShape({ swap_v2: true, buy_approvals: "2" }).buy.approvals, 2);
});

test("spec_version at/after 1.1.25 is readiness only, not v2", () => {
  const r = swapFlowShape({ spec_version: "1.1.25" });
  assert.equal(r.version, "v1");
  assert.equal(r.detected.specReady, true);
  assert.equal(r.detected.specVersion, "1.1.25");
  const old = swapFlowShape({ spec_version: "1.1.13" });
  assert.equal(old.detected.specReady, false);
});

test("prefer v1 forces fallback shape even when v2 advertised", () => {
  const r = swapFlowShape({ swap_v2: true }, { prefer: "v1" });
  assert.equal(r.version, "v1");
  assert.equal(r.buy.approvals, 3);
  assert.deepEqual(r.unverified, []);
  assert.match(r.note, /forced/);
});

test("falsey flag values do not flip to v2", () => {
  for (const v of [false, "false", 0, "0", "off", "no", "", null]) {
    assert.equal(swapFlowShape({ swap_v2: v }).version, "v1");
  }
});

test("returned steps are copies: mutation does not leak into constants", () => {
  const r = swapFlowShape({ swap_v2: true });
  r.buy.steps[0].name = "mutated";
  assert.equal(BUY_FLOW_V2_STEPS[0].name, "quote");
  assert.equal(BUY_FLOW_V1_STEPS[0].name, "quote");
});

test("params swap_v2_from_ts at/before now activates v2; future stays v1", () => {
  const params = { swap_v2_from_ts: 1000, swap_v2_payer_bind_from_ts: 1200 };
  const past = swapFlowShape(params, { now: 5000 });
  assert.equal(past.version, "v2");
  assert.equal(past.detected.swapV2FromTs, 1000);
  assert.equal(past.detected.swapV2, true);
  const future = swapFlowShape({ swap_v2_from_ts: 9000 }, { now: 5000 });
  assert.equal(future.version, "v1");
  assert.equal(future.detected.swapV2FromTs, 9000);
  assert.equal(future.detected.swapV2, false);
});

test("payer-bind reported separately from the version decision", () => {
  const on = swapFlowShape({ swap_v2_payer_bind_from_ts: 1200 }, { now: 5000 });
  assert.equal(on.detected.payerBind, true);
  assert.equal(on.detected.payerBindFromTs, 1200);
  assert.equal(on.version, "v1");
  const off = swapFlowShape({ swap_v2_payer_bind_from_ts: 9000 }, { now: 5000 });
  assert.equal(off.detected.payerBind, false);
  assert.equal(off.detected.payerBindFromTs, 9000);
  const nested = swapFlowShape({ params: { swap_v2_from_ts: 1000, swap_v2_payer_bind_from_ts: 1200 } }, { now: 5000 });
  assert.equal(nested.version, "v2");
  assert.equal(nested.detected.payerBind, true);
});

test("params timestamp source is recorded with active flag", () => {
  const r = swapFlowShape({ swap_v2_from_ts: 1000 }, { now: 5000 });
  const src = r.detected.sources.find((s) => s.flag === "swap_v2_from_ts");
  assert.equal(src.value, 1000);
  assert.equal(src.active, true);
});
