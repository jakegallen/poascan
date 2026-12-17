// S11.5 item 1: the swap v2 node error map. Pure and offline: it reads an error, it never touches the network, a key or
// money. One case per known code, plus field extraction, the unknown-code pass-through, and the three input shapes
// (PoascanError, a parsed body object, a bare code string).
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  v2ErrorOf, isV2ErrorCode, V2_ERROR_CODES, V2_ERROR_KINDS, BadRequest,
} from "../src/index.js";

test("V2_ERROR_CODES is a frozen table and every entry has a known kind", () => {
  assert.ok(Object.isFrozen(V2_ERROR_CODES));
  for (const [code, spec] of Object.entries(V2_ERROR_CODES)) {
    assert.ok(V2_ERROR_KINDS.includes(spec.kind), `${code} kind ${spec.kind} is known`);
    assert.equal(typeof spec.retry, "boolean");
    assert.ok(Array.isArray(spec.fields));
    assert.ok(typeof spec.guidance === "string" && spec.guidance.length > 0);
    assert.doesNotMatch(spec.guidance, /https?:\/\/|\]\(|www\./, `${code} guidance has no link`);
  }
});

test("retry is true only for vault_sign_failed", () => {
  for (const [code, spec] of Object.entries(V2_ERROR_CODES)) {
    assert.equal(spec.retry, code === "vault_sign_failed", code);
  }
});

test("every known code resolves to its kind and retry; code round-trips", () => {
  for (const [code, spec] of Object.entries(V2_ERROR_CODES)) {
    const r = v2ErrorOf(code);
    assert.equal(r.known, true, code);
    assert.equal(r.code, code);
    assert.equal(r.kind, spec.kind, code);
    assert.equal(r.retry, spec.retry, code);
    assert.equal(r.guidance, spec.guidance, code);
    assert.ok(isV2ErrorCode(code));
  }
});

test("v2_want_below_min surfaces min_want (string) and chain only", () => {
  const r = v2ErrorOf({ code: "v2_want_below_min", min_want: "0.001", chain: "solana", status: 400, extra: "ignored" });
  assert.equal(r.known, true);
  assert.equal(r.kind, "hard");
  assert.deepEqual(r.fields, { min_want: "0.001", chain: "solana" });
  assert.equal("extra" in r.fields, false);
});

test("money numbers: an integer is plain digits, fractional and non-finite are dropped (money must be a string)", () => {
  const r = v2ErrorOf({ code: "v2_want_below_min", min_want: 1000, chain: "base" });
  assert.equal(r.fields.min_want, "1000");
  assert.equal(typeof r.fields.min_want, "string");
  // a large but safe-range integer is plain digits, never exponential (parity with Python int())
  assert.equal(v2ErrorOf({ code: "v2_give_below_min", min_give: 9007199254740991 }).fields.min_give, "9007199254740991");
  // above the safe integer range a numeric amount is dropped, never lossy (see the safe-range test below)
  assert.deepEqual(v2ErrorOf({ code: "v2_give_below_min", min_give: 1e16 }).fields, {});
  // money must arrive as a string: a fractional or non-finite number is dropped, never lossy
  assert.deepEqual(v2ErrorOf({ code: "v2_want_below_min", min_want: 0.001 }).fields, {});
  assert.deepEqual(v2ErrorOf({ code: "v2_give_below_min", min_give: NaN }).fields, {});
  assert.deepEqual(v2ErrorOf({ code: "v2_give_below_min", min_give: Infinity }).fields, {});
});

test("v2_cancel_in_grace surfaces cancel_after_ts as an integer", () => {
  const r = v2ErrorOf({ code: "v2_cancel_in_grace", cancel_after_ts: 1796000000 });
  assert.equal(r.kind, "conflict");
  assert.equal(r.fields.cancel_after_ts, 1796000000);
  const s = v2ErrorOf({ code: "v2_cancel_in_grace", cancel_after_ts: "1796000000" });
  assert.equal(s.fields.cancel_after_ts, 1796000000);
});

test("bad_nonce surfaces next_nonce; stale_ts and bad_sig are resign with no fields", () => {
  const n = v2ErrorOf({ code: "bad_nonce", next_nonce: 42 });
  assert.equal(n.kind, "resign");
  assert.equal(n.fields.next_nonce, 42);
  for (const c of ["stale_ts", "bad_sig"]) {
    const r = v2ErrorOf(c);
    assert.equal(r.kind, "resign");
    assert.deepEqual(r.fields, {});
  }
});

test("a missing or malformed carried field is simply absent, never null or NaN", () => {
  const r = v2ErrorOf({ code: "v2_want_below_min", min_want: {}, chain: 5 });
  assert.deepEqual(r.fields, {});
  const g = v2ErrorOf({ code: "bad_nonce", next_nonce: 1.5 });
  assert.deepEqual(g.fields, {});
});

test("a PoascanError instance is read by its code, status and body", () => {
  const e = new BadRequest("want too low", { code: "v2_want_below_min", status: 400, body: { code: "v2_want_below_min", min_want: "0.0001", chain: "ethereum" } });
  const r = v2ErrorOf(e);
  assert.equal(r.known, true);
  assert.equal(r.status, 400);
  assert.deepEqual(r.fields, { min_want: "0.0001", chain: "ethereum" });
});

test("a code-shaped error field (body.error) is used when there is no code", () => {
  const r = v2ErrorOf({ error: "v2_paused" });
  assert.equal(r.known, true);
  assert.equal(r.code, "v2_paused");
  assert.equal(r.kind, "paused");
});

test("a free-text error message is never read as a code", () => {
  const r = v2ErrorOf({ error: "the offer want is below the minimum" });
  assert.equal(r.known, false);
  assert.equal(r.code, null);
});

test("an unknown code passes through with a kind from the status and no fields", () => {
  assert.equal(v2ErrorOf({ code: "something_new", status: 409 }).kind, "conflict");
  assert.equal(v2ErrorOf({ code: "something_new", status: 503 }).kind, "retryable");
  assert.equal(v2ErrorOf({ code: "something_new", status: 503 }).retry, true);
  assert.equal(v2ErrorOf({ code: "something_new", status: 401 }).kind, "reauth");
  assert.equal(v2ErrorOf({ code: "something_new", status: 500 }).kind, "retryable");
  const r = v2ErrorOf({ code: "something_new", status: 400 });
  assert.equal(r.known, false);
  assert.equal(r.kind, "hard");
  assert.equal(r.retry, false);
  assert.deepEqual(r.fields, {});
  assert.ok(!isV2ErrorCode("something_new"));
});

test("a 409 second-taker code is reserved or mine, never a silent retry", () => {
  assert.equal(v2ErrorOf("v2_offer_reserved").kind, "reserved");
  assert.equal(v2ErrorOf("v2_offer_reserved").retry, false);
  assert.equal(v2ErrorOf("v2_intent_yours").kind, "mine");
});

test("v2_ref_spent is hard, not retryable, and carries no field (sign a new payment)", () => {
  const r = v2ErrorOf({ code: "v2_ref_spent", status: 409 });
  assert.equal(r.known, true);
  assert.equal(r.kind, "hard");
  assert.equal(r.retry, false);
  assert.deepEqual(r.fields, {});
  assert.match(r.guidance, /new payment/);
});

test("v2_give_below_min surfaces min_give as an exact string, never a float", () => {
  const r = v2ErrorOf({ code: "v2_give_below_min", min_give: "1.000000", status: 400, extra: "ignored" });
  assert.equal(r.kind, "hard");
  assert.equal(r.retry, false);
  assert.deepEqual(r.fields, { min_give: "1.000000" });
  const n = v2ErrorOf({ code: "v2_give_below_min", min_give: 1 });
  assert.equal(n.fields.min_give, "1");
  assert.equal(typeof n.fields.min_give, "string");
  const bad = v2ErrorOf({ code: "v2_give_below_min", min_give: {} });
  assert.deepEqual(bad.fields, {});
});

test("a nested body carries code and fields the same way JS reads a flat body (parity)", () => {
  const r = v2ErrorOf({ status: 409, body: { code: "v2_offer_reserved" } });
  assert.equal(r.known, true);
  assert.equal(r.code, "v2_offer_reserved");
  assert.equal(r.kind, "reserved");
  assert.equal(r.status, 409);
  const r2 = v2ErrorOf({ status: 400, body: { code: "v2_want_below_min", min_want: "0.5", chain: "solana" } });
  assert.deepEqual(r2.fields, { min_want: "0.5", chain: "solana" });
});

test("next_nonce beyond the safe integer range is dropped, not silently rounded", () => {
  assert.deepEqual(v2ErrorOf({ code: "bad_nonce", next_nonce: "9007199254740993" }).fields, {});
  assert.deepEqual(v2ErrorOf({ code: "bad_nonce", next_nonce: 9007199254740993 }).fields, {});
  assert.equal(v2ErrorOf({ code: "bad_nonce", next_nonce: "9007199254740991" }).fields.next_nonce, 9007199254740991);
});

test("a resign int parses on ASCII digits with a fixed ASCII trim set, matching Python", () => {
  // Unicode digits, the BOM and C0 whitespace are all rejected (dropped) on both SDKs, so a resign field never differs
  assert.deepEqual(v2ErrorOf({ code: "bad_nonce", next_nonce: "٣" }).fields, {});       // Arabic-Indic 3
  assert.deepEqual(v2ErrorOf({ code: "bad_nonce", next_nonce: "﻿5" }).fields, {});       // leading BOM
  assert.deepEqual(v2ErrorOf({ code: "bad_nonce", next_nonce: "5\u001c" }).fields, {});       // trailing FS
  assert.deepEqual(v2ErrorOf({ code: "v2_cancel_in_grace", cancel_after_ts: "٣" }).fields, {});
  assert.deepEqual(v2ErrorOf({ code: "v2_cancel_in_grace", cancel_after_ts: "5\u001c" }).fields, {});
  // an ASCII-space-padded value is still accepted (the shared trim set keeps the common case working)
  assert.equal(v2ErrorOf({ code: "bad_nonce", next_nonce: " 5\t" }).fields.next_nonce, 5);
  assert.equal(v2ErrorOf({ code: "bad_nonce", next_nonce: "\r\n42\n" }).fields.next_nonce, 42);
});

test("a money amount above the safe integer range is dropped; only a string carries a large amount", () => {
  // a JSON number this large is already rounded at parse, so dropping it keeps JS and Python in parity (must-fix S11.5 item 1)
  assert.deepEqual(v2ErrorOf({ code: "v2_give_below_min", min_give: 1152921504606847000 }).fields, {});
  assert.deepEqual(v2ErrorOf({ code: "v2_give_below_min", min_give: 1e19 }).fields, {});
  // the largest exactly-representable integer is still kept as digits
  assert.equal(v2ErrorOf({ code: "v2_give_below_min", min_give: 9007199254740991 }).fields.min_give, "9007199254740991");
  // a large amount survives only as a string
  assert.equal(v2ErrorOf({ code: "v2_give_below_min", min_give: "1152921504606847000" }).fields.min_give, "1152921504606847000");
});

test("a code with a trailing newline is not a code; it routes by status (Python fullmatch parity)", () => {
  const r = v2ErrorOf({ code: "v2_offer_reserved\n", status: 409 });
  assert.equal(r.known, false);
  assert.equal(r.code, null);
  assert.equal(r.kind, "conflict");
  assert.equal(v2ErrorOf("v2_offer_reserved\n").code, null);
  assert.equal(v2ErrorOf({ error: "v2_fill_node_only\n", status: 400 }).code, null);
});

test("an unbounded or mis-shaped code is never echoed; it routes by status", () => {
  const r = v2ErrorOf({ code: "x".repeat(500), status: 409 });
  assert.equal(r.known, false);
  assert.equal(r.code, null);
  assert.equal(r.kind, "conflict");
});

// S11.5 item 11: the go.md "SWAPS v2" door codes that 0.9.1 passed through as unknown. Each must now be a known v2 error
// code (the regression guard) with the kind and no field the spec pins, and none of them retries.
const GO_MD_V2_DOOR_CODES = {
  not_v2_offer: "hard", taker_no_verified_link: "hard", payment_mismatch: "hard", chain_unsupported: "hard",
  v2_offer_has_fill: "conflict", v2_ref_known: "hard", v2_cutoff: "conflict", v2_no_intent: "hard",
  v2_unknown_version: "hard", v2_inactive: "hard",
  v2_unregistered_ref: "hard", v2_ref_other_taker: "hard", v2_not_landed: "hard",
};

test("every go.md SWAPS v2 door code is known, with its kind, no field and no retry", () => {
  for (const [code, kind] of Object.entries(GO_MD_V2_DOOR_CODES)) {
    assert.ok(isV2ErrorCode(code), `${code} is a known v2 error code`);
    const r = v2ErrorOf({ code, status: 400 });
    assert.equal(r.known, true, code);
    assert.equal(r.kind, kind, code);
    assert.equal(r.retry, false, code);
    assert.deepEqual(r.fields, {}, code);
  }
});

test("junk input is a safe, unknown hard descriptor", () => {
  for (const x of [null, undefined, 123, "", "x", {}]) {
    const r = v2ErrorOf(x);
    assert.equal(r.known, false);
    assert.equal(r.kind, "hard");
    assert.deepEqual(r.fields, {});
  }
});
