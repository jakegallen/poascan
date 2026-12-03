import { test } from "node:test";
import assert from "node:assert/strict";
import { signWebhook, parseSwapEvent, verifyAny, verifySwapSignature, SignatureError } from "../src/index.js";
import * as browser from "../src/index.browser.js";

const SECRET = "whsec_test", BODY = '{"event":"filled","offer":"x"}';
const T = 1_800_000_000, NOW = { now: T + 10 };
const hexOf = async (t) => (await signWebhook(SECRET, t, BODY));   // "sha256=<hex>"
const bad = (e) => e instanceof SignatureError;

for (const [name, mod] of [["node", { parseSwapEvent, verifyAny }], ["browser", browser]]) {
  test(`${name}: shared POASwap-Signature (t=,sha256=) verifies, headers matched case-insensitively`, async () => {
    const sig = `t=${T},${await hexOf(T)}`;
    assert.deepEqual(await mod.parseSwapEvent(SECRET, BODY, { "poaswap-signature": sig }, NOW), JSON.parse(BODY));
    assert.equal(await mod.verifyAny(SECRET, BODY, { "POASWAP-SIGNATURE": sig }, NOW), "swap");
    assert.equal(await mod.verifyAny(SECRET, BODY, new Headers({ "POASwap-Signature": sig }), NOW), "swap");
  });
  test(`${name}: legacy fill form (sha256= plus X-POASwap-Timestamp) still verifies`, async () => {
    const h = { "x-poaswap-signature": await hexOf(T), "X-POASwap-Timestamp": String(T) };
    assert.deepEqual(await mod.parseSwapEvent(SECRET, BODY, h, NOW), JSON.parse(BODY));
    assert.equal(await mod.verifyAny(SECRET, BODY, h, NOW), "swap");
  });
  test(`${name}: legacy alert form (X-POASwap-Signature: t=,sha256=) still verifies`, async () => {
    const h = { "X-POASwap-Signature": `t=${T},${await hexOf(T)}` };
    assert.deepEqual(await mod.parseSwapEvent(SECRET, BODY, h, NOW), JSON.parse(BODY));
    assert.equal(await mod.verifyAny(SECRET, BODY, h, NOW), "swap");
  });
  test(`${name}: stale timestamp, wrong secret and tampered body are rejected on every form`, async () => {
    const old = T - 301;
    const forms = [
      { "POASwap-Signature": `t=${old},${await hexOf(old)}` },
      { "X-POASwap-Signature": await hexOf(old), "X-POASwap-Timestamp": String(old) },
      { "X-POASwap-Signature": `t=${old},${await hexOf(old)}` },
    ];
    for (const h of forms) await assert.rejects(mod.parseSwapEvent(SECRET, BODY, h, NOW), bad);
    const ok = { "POASwap-Signature": `t=${T},${await hexOf(T)}` };
    await assert.rejects(mod.parseSwapEvent("other", BODY, ok, NOW), bad);
    await assert.rejects(mod.parseSwapEvent(SECRET, BODY + " ", ok, NOW), bad);
    await assert.rejects(mod.parseSwapEvent(SECRET, BODY, ok, { now: T + 301 }), bad);
    assert.ok(await mod.parseSwapEvent(SECRET, BODY, ok, { now: T + 300 }));
  });
  test(`${name}: a present but bad POASwap-Signature is not rescued by a good legacy header`, async () => {
    const h = { "POASwap-Signature": `t=${T},sha256=${"0".repeat(64)}`, "X-POASwap-Signature": await hexOf(T), "X-POASwap-Timestamp": String(T) };
    await assert.rejects(mod.parseSwapEvent(SECRET, BODY, h, NOW), bad);
    await assert.rejects(mod.verifyAny(SECRET, BODY, h, NOW), bad);
  });
  test(`${name}: no signature header at all is rejected`, async () => {
    await assert.rejects(mod.verifyAny(SECRET, BODY, {}, NOW), bad);
    await assert.rejects(mod.parseSwapEvent(SECRET, BODY, {}, NOW), bad);
  });
}
