// 0.7.7: only attest-batch entries release at the batch. quorumVia "single" (a loose attestation or the hosted attest-fill route) stays next_walk in auto;
// from epoch 167 minepoa stores attestations in an append-only log (storage only; clients unchanged). Offline.
import { test } from "node:test";
import assert from "node:assert/strict";
import * as SDK from "../src/index.js";
import * as BROWSER from "../src/index.browser.js";
import { tradeTiming, releaseModeOf, quorumViaOf, LOOSE_ATTESTATION_OFF_FROM_EPOCH, SWAP_RELEASE_ON_QUORUM_AT as ACT } from "../src/timing.js";

test("quorumViaOf normalizes the route name", () => {
  for (const v of ["batch", "attest-batch", "attest_batch", "Batched"]) assert.equal(quorumViaOf(v), "batch");
  for (const v of ["single", "loose", "hosted", "attest-fill", "hosted_attest_fill"]) assert.equal(quorumViaOf(v), "single");
  for (const v of [undefined, null, "", "other", 5]) assert.equal(quorumViaOf(v), null);
});

test("epoch 167 constant is exported from index and browser entry", () => {
  assert.equal(LOOSE_ATTESTATION_OFF_FROM_EPOCH, 167);
  assert.equal(SDK.LOOSE_ATTESTATION_OFF_FROM_EPOCH, 167);
  assert.equal(BROWSER.LOOSE_ATTESTATION_OFF_FROM_EPOCH, 167);
  assert.equal(SDK.quorumViaOf("loose"), "single");
  assert.equal(SDK.VERSION, "0.10.1");
});

test("releaseModeOf: single is next_walk in auto at any time; a pinned mode is never overridden", () => {
  assert.equal(releaseModeOf("auto", ACT + 3600, ACT, { quorumAt: ACT + 60, quorumVia: "single" }), "next_walk");
  assert.equal(releaseModeOf(undefined, ACT + 3600, ACT, { quorumVia: "single" }), "next_walk");
  assert.equal(releaseModeOf("auto", ACT + 3600, ACT, { quorumAt: ACT + 60, quorumVia: "batch" }), "fifth_attestation");
  assert.equal(releaseModeOf("auto", ACT + 3600, ACT, { quorumAt: ACT + 60 }), "fifth_attestation");
  assert.equal(releaseModeOf("fifth_attestation", ACT + 3600, ACT, { quorumVia: "single" }), "fifth_attestation");
  assert.equal(releaseModeOf("next_walk", ACT + 3600, ACT, { quorumVia: "batch" }), "next_walk");
});

const steps = { fill: ACT + 600, att1: ACT + 700, att5: ACT + 900 };

test("tradeTiming: a post-activation 5th attestation that was single is next_walk and not done", () => {
  const t = tradeTiming(steps, { now: ACT + 1000, quorumVia: "single" });
  assert.equal(t.releaseMode, "next_walk");
  assert.equal(t.releaseRule.quorumVia, "single");
  assert.equal(t.releaseRule.batchOnly, true);
  assert.equal(t.releaseRule.looseOffFromEpoch, 167);
  assert.match(t.releaseRule.note, /single/);
  assert.match(t.releaseRule.note, /next re-derive/);
  assert.equal(t.eta.releaseMode, "next_walk");
  assert.equal(t.eta.remainingSeconds, null);
  assert.equal(t.eta.done, false);
});

test("tradeTiming: batch keeps fifth_attestation, and an unknown route says so", () => {
  const b = tradeTiming(steps, { now: ACT + 1000, quorumVia: "batch" });
  assert.equal(b.releaseMode, "fifth_attestation");
  assert.equal(b.eta.remainingSeconds, 0);
  assert.equal(b.releaseRule.quorumVia, "batch");
  assert.match(b.releaseRule.viaNote, /attest-batch entry/);
  const u = tradeTiming(steps, { now: ACT + 1000 });
  assert.equal(u.releaseMode, "fifth_attestation");
  assert.equal(u.releaseRule.quorumVia, null);
  assert.match(u.releaseRule.viaNote, /still waits/);
  assert.equal(u.releaseRule.note, b.releaseRule.note);
});

test("tradeTiming: quorumVia may ride in the steps object, and aliases work", () => {
  assert.equal(tradeTiming({ ...steps, quorumVia: "hosted" }, { now: ACT + 1000 }).releaseMode, "next_walk");
  assert.equal(tradeTiming({ ...steps, att5Via: "loose" }, { now: ACT + 1000 }).releaseMode, "next_walk");
  assert.equal(tradeTiming({ ...steps, quorum_via: "attest-batch" }, { now: ACT + 1000 }).releaseMode, "fifth_attestation");
});

test("tradeTiming: a pinned fifth_attestation is kept even when single, and the note stays about the pinned mode", () => {
  const t = tradeTiming(steps, { now: ACT + 1000, releaseMode: "fifth_attestation", quorumVia: "single" });
  assert.equal(t.releaseMode, "fifth_attestation");
  assert.equal(t.releaseRule.auto, false);
  assert.doesNotMatch(t.releaseRule.note, /waits for the next re-derive or checkpoint bake; re-read/);
});

test("tradeTiming: pre-activation quorum stays next_walk whatever the route", () => {
  const t = tradeTiming({ fill: ACT - 900, att5: ACT - 300 }, { now: ACT + 1000, quorumVia: "batch" });
  assert.equal(t.releaseMode, "next_walk");
  assert.equal(t.releaseRule.preActivationQuorum, true);
});
