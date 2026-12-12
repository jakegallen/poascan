// SDK S7 (POASwap #196 items 1, 2): swap v2 readiness and the buy flow shape, feature-detected. Pure, offline: no network.
import { test } from "node:test";
import assert from "node:assert/strict";
import { swapFlowShape, SWAP_FLOW_VERSIONS, BUY_FLOW_V1_STEPS, BUY_APPROVALS_V1, TRADE_STEPS } from "../src/index.js";

test("constants: v1 steps and approval count", () => {
  assert.deepEqual([...SWAP_FLOW_VERSIONS], ["v1", "v2"]);
  assert.equal(BUY_APPROVALS_V1, 3);
  assert.equal(BUY_FLOW_V1_STEPS.filter((s) => s.signs).length, 3);
  assert.deepEqual(BUY_FLOW_V1_STEPS.map((s) => s.name),
    ["quote", "preflight", "approve", "take", "sign_receipt", "broadcast", "await_fill", "settled"]);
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

test("swap_v2 flag flips to v2; approvals/claimStep UNVERIFIED without server values", () => {
  const r = swapFlowShape({ swap_v2: true });
  assert.equal(r.version, "v2");
  assert.equal(r.detected.swapV2, true);
  assert.equal(r.buy.approvals, null);
  assert.equal(r.buy.claimStep, null);
  assert.equal(r.unverified.length, 3);
  // v1 step order kept, mayCollapse markers present
  assert.deepEqual(r.buy.steps.map((s) => s.name), BUY_FLOW_V1_STEPS.map((s) => s.name));
  assert.ok(r.buy.steps.find((s) => s.name === "approve").mayCollapse);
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

test("server-stated v2 approvals and claim_step removal", () => {
  const r = swapFlowShape({ swap_v2: true, buy_approvals: 1, claim_step: false });
  assert.equal(r.version, "v2");
  assert.equal(r.buy.approvals, 1);
  assert.equal(r.buy.claimStep, false);
  assert.ok(r.buy.steps.find((s) => s.name === "sign_receipt").removed);
});

test("buy_approvals rejects non-integer / negative (count stays null)", () => {
  assert.equal(swapFlowShape({ swap_v2: true, buy_approvals: 1.5 }).buy.approvals, null);
  assert.equal(swapFlowShape({ swap_v2: true, buy_approvals: -1 }).buy.approvals, null);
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
