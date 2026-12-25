// 0.7.0 self-custody option. Offline: fixtures generated with the minepoa self-custody CLI, a mock minepoa, a test-only dummy signer.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as SC from "../src/selfcustody.js";

const V = JSON.parse(readFileSync(new URL("./fixtures/selfcustody_vectors.json", import.meta.url), "utf8"));
const OFFER = V.receipt.offerId;

// Test-only dummy signer: replays signatures from the fixtures (it holds no key).
function dummySigner(address, pairs) {
  const map = new Map(pairs);
  const calls = [];
  return { address, calls, async sign(p) { calls.push(p); return map.get(p.message) ?? null; } };
}
const txPairs = ["offer", "fill", "fillWithReceipt", "transfer"].map((k) => [V[k].signingText, V[k].body.sig]);

function mockMinepoa(routes) {
  const seen = [];
  return {
    baseUrl: "https://minepoa.com", seen,
    async read(path) { seen.push(["GET", path]); const r = routes[path]; if (r instanceof Error) throw r; if (r === undefined) { const e = new Error("HTTP 404"); e.status = 404; throw e; } return r; },
    async request(method, path, o = {}) { seen.push([method, path, o.body]); const r = routes[`${method} ${path}`]; if (r instanceof Error) throw r; return r ?? { ok: true }; },
  };
}

test("canonical, txid and receipt message match the minepoa CLI vectors", async () => {
  for (const k of ["offer", "fill", "fillWithReceipt", "transfer"]) {
    const { sig, ...rest } = V[k].body;
    assert.equal(SC.poaCanonical(rest), V[k].signingText, k);
    assert.equal(await SC.poaTxid(V[k].body), V[k].txid, k);
    assert.ok([true, null].includes(await SC.verifyPoaSignature(V[k].body, V[k].body.from)), k);   // null: no WebCrypto (Node 18)
  }
  const r = V.receipt;
  assert.equal(SC.receiptMessage({ offer: r.offer, offerId: r.offerId, taker: r.taker, ref: r.ref }), r.message);
  assert.ok([false, null].includes(await SC.verifyPoaSignature({ ...V.transfer.body, memo: "tampered" }, V.maker)));
});

test("buildUnsignedTx builds the CLI body from nonce and chain id reads; signTx attaches the hook signature", async () => {
  const o = V.offer.body;
  const mp = mockMinepoa({ [`/api/nonce/${V.maker}`]: { addr: V.maker, nonce: 0, next_nonce: 1 }, "/api/params": { chain_id: "poa-mainnet-1" },
    "/api/chains": { [V.maker]: { [o.want.chain]: { addr: o.want.to, verified: true } } } });
  const signer = dummySigner(V.maker, txPairs);
  const built = await SC.buildUnsignedTx(mp, { type: "swap-offer", signer, amount: o.amount, want: o.want, expiresTs: o.expires_ts, memo: "", ts: o.ts });
  assert.equal(built.ok, true);
  const { sig, ...unsigned } = o;
  assert.deepEqual(built.unsigned, unsigned);
  const s = await SC.signTx(built, signer);
  assert.equal(s.status, "signed");
  assert.equal(s.txid, V.offer.txid);
  assert.ok([true, null].includes(s.verified));
  assert.deepEqual(s.signed, o);
  assert.equal(signer.calls[0].kind, "poa-tx");
  assert.ok(signer.calls[0].bytes instanceof Uint8Array);
});

test("signer hook: key material refused, wrong address refused, bad signature refused, decline", async () => {
  const signer = dummySigner(V.maker, txPairs);
  assert.throws(() => SC.checkSignerHook({ ...signer, privkey: "x" }), /key material/);
  const built = await SC.buildUnsignedTx(null, { type: "transfer", from: V.maker, to: V.taker, amount: "1.000000", memo: "unicode memo \u00e9", nonce: 2, cid: "poa-mainnet-1", ts: V.transfer.body.ts });
  assert.equal(built.signingText, V.transfer.signingText);
  await assert.rejects(() => SC.signTx(built, dummySigner(V.taker, txPairs)), /differs/);
  const bad = { address: V.maker, async sign() { return V.offer.body.sig; } };
  assert.ok(["bad_signature", "signed"].includes((await SC.signTx(built, bad)).status));   // "signed" only where verification is unavailable (Node 18)
  const decline = { address: V.maker, async sign() { return null; } };
  assert.equal((await SC.signTx(built, decline)).status, "declined");
});

test("submitSignedTx: dry run by default, approve required, sent once, timeout is unknown-poll", async () => {
  const signed = V.transfer.body;
  const mp = mockMinepoa({ "POST /api/submit": { ok: true, id: V.transfer.txid, queued: true } });
  const dry = await SC.submitSignedTx(mp, signed, {});
  assert.equal(dry.status, "dry_run"); assert.equal(mp.seen.length, 0);
  await assert.rejects(() => SC.submitSignedTx(mp, signed, { dryRun: false }), /approve/);
  const declined = await SC.submitSignedTx(mp, signed, { dryRun: false, approve: () => false });
  assert.equal(declined.status, "declined"); assert.equal(mp.seen.length, 0);
  const ok = await SC.submitSignedTx(mp, signed, { dryRun: false, approve: () => true });
  assert.equal(ok.status, "queued"); assert.equal(mp.seen.length, 1);
  assert.deepEqual(mp.seen[0][2], { kind: "tx", body: signed });
  assert.equal(ok.poll, `/api/receipt/${V.transfer.txid}`);
  const t = new Error("The operation was aborted due to timeout"); t.name = "TimeoutError";
  const slow = mockMinepoa({ "POST /api/submit": t });
  const unk = await SC.submitSignedTx(slow, signed, { dryRun: false, approve: () => true });
  assert.equal(unk.status, "unknown, poll"); assert.equal(unk.resend, false);
});

test("signOfferReceipt: single-offer receipt via hook; multi-intent later taker blocked before the hook", async () => {
  const r = V.receipt;
  const rs = dummySigner(null, [[r.message, r.recvSig]]);
  const single = { read: true, intents: [{ ref: r.ref, taker: r.taker, created: 100, receipt_ready: false, broadcast: false }] };
  const out = await SC.signOfferReceipt(null, { offer: r.offer, offerId: r.offerId, ref: r.ref, receiptSigner: rs, intentsRead: single, nowTs: V.offer.body.ts });
  assert.equal(out.status, "signed");
  assert.equal(out.receipt.recv_sig, r.recvSig);
  assert.equal(out.message, r.message);
  assert.deepEqual(out.request.body, { offer: r.offerId, ref: r.ref, recv_sig: r.recvSig });
  assert.equal(out.request.path, "/api/swap-receipt");
  const later = "laterTakerRef22222222222222222222222222222222222222222";
  const multi = { read: true, intents: [{ ref: r.ref, taker: r.taker, created: 100 }, { ref: later, taker: V.maker, created: 200 }] };
  const rs2 = dummySigner(null, [[r.message, r.recvSig]]);
  const blocked = await SC.signOfferReceipt(null, { offer: r.offer, offerId: r.offerId, ref: later, receiptSigner: rs2, intentsRead: multi });
  assert.equal(blocked.status, "blocked");
  assert.equal(blocked.multiIntent, true);
  assert.equal(rs2.calls.length, 0);
  assert.match(blocked.reasons.join(" "), /multi_intent/);
  const warming = await SC.signOfferReceipt(null, { offer: r.offer, offerId: r.offerId, ref: r.ref, receiptSigner: rs2, intentsRead: { read: false, warming: true, intents: [] } });
  assert.equal(warming.status, "blocked"); assert.equal(rs2.calls.length, 0);
  const unknown = await SC.signOfferReceipt(null, { offer: r.offer, offerId: r.offerId, ref: "nope", receiptSigner: rs2, intentsRead: single });
  assert.equal(unknown.status, "blocked"); assert.match(unknown.reasons.join(" "), /intent_not_on_offer/);
});

test("postSignedReceipt: dry run default; timeout reply classified unknown-poll, resend false", async () => {
  const receipt = { offer: OFFER, ref: V.receipt.ref, recv_sig: V.receipt.recvSig };
  const mp = mockMinepoa({});
  assert.equal((await SC.postSignedReceipt(mp, receipt)).status, "dry_run");
  const t = new Error("timed out");
  const slow = mockMinepoa({ "POST /api/swap-receipt": t });
  const out = await SC.postSignedReceipt(slow, receipt, { dryRun: false, approve: () => true });
  assert.equal(out.status, "unknown, poll"); assert.equal(out.resend, false);
});

test("selfCustodyBroadcastGate: other taker's signed intent blocks; own ready intent passes", async () => {
  const r = V.receipt;
  const other = "otherTakerRef33333333333333333333333333333333333333333";
  const blockedMp = mockMinepoa({ [`/api/swap-intents/${OFFER}`]: { intents: [
    { ref: other, taker: V.maker, created: 100, receipt_ready: true, broadcast: false },
    { ref: r.ref, taker: r.taker, created: 200, receipt_ready: true, broadcast: false }] },
    [`/api/swaps/${OFFER}`]: { offer_id: OFFER, state: "open" } });
  const b = await SC.selfCustodyBroadcastGate(blockedMp, { offer: OFFER, ref: r.ref, taker: r.taker });
  assert.equal(b.go, false);
  assert.equal(b.otherTakerIntent.hint, "other_taker_intent");
  const okMp = mockMinepoa({ [`/api/swap-intents/${OFFER}`]: { intents: [{ ref: r.ref, taker: r.taker, created: 100, receipt_ready: true, broadcast: false }] },
    [`/api/swaps/${OFFER}`]: { offer_id: OFFER, state: "open" } });
  // #120: the taker must HOLD a receipt that verifies against the want.to key; without it, blocked.
  assert.equal((await SC.selfCustodyBroadcastGate(okMp, { offer: OFFER, ref: r.ref, taker: r.taker, offerRow: r.offer })).go, false);
  const g = await SC.selfCustodyBroadcastGate(okMp, { offer: OFFER, ref: r.ref, taker: r.taker, offerRow: r.offer, recvSig: r.recvSig, nowTs: V.offer.body.ts });
  assert.equal(g.go, true, JSON.stringify(g.reasons));
  assert.equal(g.receiptVerified, true);
  const notReady = mockMinepoa({ [`/api/swap-intents/${OFFER}`]: { intents: [{ ref: r.ref, taker: r.taker, created: 100, receipt_ready: false, broadcast: false }] } });
  assert.equal((await SC.selfCustodyBroadcastGate(notReady, { offer: OFFER, ref: r.ref })).go, false);
  assert.deepEqual(SC.intentRequest({ offer: OFFER, signedTx: "AAAA" }).body, { offer: OFFER, signed_tx: "AAAA" });
});

const SOLTO = V.offer.body.want.to;
const chainsReg = (entry) => ({ [V.maker]: entry === undefined ? {} : { solana: entry } });

test("F50 selfCustodyMakerPreflight: verified chains-map address passes; missing, unverified, other or unread blocks", async () => {
  const want = V.offer.body.want;
  const ok = await SC.selfCustodyMakerPreflight(mockMinepoa({ "/api/chains": chainsReg({ addr: SOLTO, verified: true }) }), { maker: V.maker, want });
  assert.equal(ok.ok, true); assert.equal(ok.reason, null); assert.equal(ok.nextStep, null);
  for (const routes of [
    { "/api/chains": chainsReg(undefined) },
    { "/api/chains": chainsReg({ addr: SOLTO, verified: false }) },
    { "/api/chains": chainsReg({ addr: "11111111111111111111111111111111", verified: true }) },
    { "/api/chains": {} },
    { "/api/chains": new Error("The operation was aborted due to timeout") },
  ]) {
    const r = await SC.selfCustodyMakerPreflight(mockMinepoa(routes), { maker: V.maker, want });
    assert.equal(r.ok, false); assert.equal(r.reason, "chains_map_unverified"); assert.match(r.nextStep, /chains-update/); assert.match(r.nextStep, /LINK/);
  }
  const evm = await SC.selfCustodyMakerPreflight(mockMinepoa({ "/api/chains": { [V.maker]: { ethereum: { addr: "0xABCDEF0000000000000000000000000000000001", verified: true } } } }),
    { maker: V.maker, chain: "ethereum", wantTo: "0xabcdef0000000000000000000000000000000001" });
  assert.equal(evm.ok, true);
});

test("F50 buildUnsignedTx swap-offer runs the chains-map preflight; chainsCheck false skips it", async () => {
  const o = V.offer.body;
  const base = { [`/api/nonce/${V.maker}`]: { next_nonce: 1 }, "/api/params": { chain_id: "poa-mainnet-1" } };
  const signer = dummySigner(V.maker, txPairs);
  const args = { type: "swap-offer", signer, amount: o.amount, want: o.want, expiresTs: o.expires_ts, memo: "", ts: o.ts };
  const blocked = await SC.buildUnsignedTx(mockMinepoa(base), args);
  assert.equal(blocked.ok, false); assert.equal(blocked.reason, "chains_map_unverified"); assert.equal(blocked.unsigned, null);
  const mp = mockMinepoa({ ...base, "/api/chains": chainsReg({ addr: SOLTO, verified: true }) });
  const built = await SC.buildUnsignedTx(mp, args);
  assert.equal(built.ok, true);
  const { sig, ...unsigned } = o;
  assert.deepEqual(built.unsigned, unsigned);
  assert.ok(mp.seen.some((x) => x[1] === "/api/chains"));
  const skip = mockMinepoa(base);
  assert.equal((await SC.buildUnsignedTx(skip, { ...args, chainsCheck: false })).ok, true);
  assert.ok(!skip.seen.some((x) => x[1] === "/api/chains"));
});

test("F51 self-custody reads pass a 60 s timeout", async () => {
  const seen = [];
  const mp = { async read(path, opts) { seen.push([path, opts]); if (path === "/api/chains") return {}; if (path.startsWith("/api/nonce/")) return { next_nonce: 1 }; return { chain_id: "poa-mainnet-1" }; } };
  await SC.readNextNonce(mp, V.maker);
  await SC.selfCustodyMakerPreflight(mp, { maker: V.maker, chain: "solana", wantTo: SOLTO });
  assert.equal(SC.SELF_CUSTODY_READ_TIMEOUT_MS, 60000);
  for (const [, opts] of seen) assert.equal(opts.timeoutMs, 60000);
});

test("#120 verifyOfferReceipt: verifies against want.to for the exact offer, ref and terms; tampering blocks", () => {
  const r = V.receipt;
  const ok = SC.verifyOfferReceipt({ offer: r.offer, offerId: r.offerId, ref: r.ref, taker: r.taker, recvSig: r.recvSig });
  assert.equal(ok.verified, true); assert.equal(ok.message, r.message); assert.equal(ok.signer, r.signedBy);
  assert.equal(SC.verifyOfferReceipt({ offer: r.offer, offerId: r.offerId, ref: r.ref + "x", taker: r.taker, recvSig: r.recvSig }).verified, false);
  assert.equal(SC.verifyOfferReceipt({ offer: { ...r.offer, want: { ...r.offer.want, amount: "0.020000000" } }, offerId: r.offerId, ref: r.ref, taker: r.taker, recvSig: r.recvSig }).verified, false);
  assert.equal(SC.verifyOfferReceipt({ offer: r.offer, offerId: r.offerId, ref: r.ref, taker: V.maker, recvSig: r.recvSig }).verified, false);
  const none = SC.verifyOfferReceipt({ offer: r.offer, offerId: r.offerId, ref: r.ref, taker: r.taker });
  assert.equal(none.verified, false); assert.match(none.reason, /no receipt/);
  const evm = SC.verifyOfferReceipt({ offer: { ...r.offer, want: { ...r.offer.want, chain: "ethereum" } }, offerId: r.offerId, ref: r.ref, taker: r.taker, recvSig: r.recvSig });
  // 0.7.4 ETH leg: ethereum receipts are verified (EIP-191); a Solana ed25519 signature is not a valid EIP-191 signature
  assert.equal(evm.verified, false);
});

test("#120 gate: no held receipt, bad receipt or other taker blocks; no intent needed for a self-custody taker", async () => {
  const r = V.receipt;
  const mp = mockMinepoa({ [`/api/swap-intents/${OFFER}`]: { intents: [] }, [`/api/swaps/${OFFER}`]: { offer_id: OFFER, state: "open" } });
  const g = await SC.selfCustodyBroadcastGate(mp, { offer: OFFER, ref: r.ref, taker: r.taker, offerRow: r.offer, receipt: { recv_sig: r.recvSig }, nowTs: V.offer.body.ts });
  assert.equal(g.go, true, JSON.stringify(g.reasons));
  const bad = await SC.selfCustodyBroadcastGate(mp, { offer: OFFER, ref: "anotherRef", taker: r.taker, offerRow: r.offer, recvSig: r.recvSig });
  assert.equal(bad.go, false); assert.ok(bad.reasons.some((x) => x.startsWith("receipt_not_verified")));
  const other = "otherTakerRef33333333333333333333333333333333333333333";
  const contested = mockMinepoa({ [`/api/swap-intents/${OFFER}`]: { intents: [{ ref: other, taker: V.maker, created: 100, receipt_ready: true }] },
    [`/api/swaps/${OFFER}`]: { offer_id: OFFER, state: "open" } });
  assert.equal((await SC.selfCustodyBroadcastGate(contested, { offer: OFFER, ref: r.ref, taker: r.taker, offerRow: r.offer, recvSig: r.recvSig })).go, false);
});

test("#120 buildSelfCustodyFill: requires recv_sig; verifies it when offer terms are passed; matches the CLI vector", async () => {
  const r = V.receipt;
  const f = V.fillWithReceipt;
  const base = { signer: { address: f.body.from }, offer: f.body.offer, chain: f.body.proof.chain, ref: f.body.proof.ref, nonce: f.body.nonce, cid: f.body.cid, ts: f.body.ts };
  const none = await SC.buildSelfCustodyFill(null, base);
  assert.equal(none.ok, false); assert.equal(none.reason, "recv_sig_required");
  const built = await SC.buildSelfCustodyFill(null, { ...base, recvSig: f.body.proof.recv_sig });
  assert.equal(built.ok, true);
  const { sig, ...unsigned } = f.body;
  assert.deepEqual(built.unsigned, unsigned);
  const ver = await SC.buildSelfCustodyFill(null, { ...base, recvSig: r.recvSig, offerRow: r.offer, taker: r.taker });
  assert.equal(ver.ok, true); assert.equal(ver.receiptCheck.verified, true);
  const wrong = await SC.buildSelfCustodyFill(null, { ...base, ref: r.ref + "x", recvSig: r.recvSig, offerRow: r.offer, taker: r.taker });
  assert.equal(wrong.ok, false); assert.equal(wrong.reason, "receipt_not_verified");
});

test("S11.4a buildSelfCustodyFill resolves the offer version from /api/explorer/tx when the row lacks v/release", async () => {
  const f = V.fillWithReceipt;
  const offer = f.body.offer;
  const base = { signer: { address: f.body.from }, offer, chain: f.body.proof.chain, ref: f.body.proof.ref,
    nonce: f.body.nonce, cid: f.body.cid, ts: f.body.ts, recvSig: f.body.proof.recv_sig };
  const txPath = `/api/explorer/tx/${offer}`;
  // A v2 offer (markers nested under .body, the live explorer shape) blocks, even with no offerRow (the /api/swaps row carries no v/release).
  const v2 = await SC.buildSelfCustodyFill(mockMinepoa({ [txPath]: { id: offer, type: "swap-offer", body: { type: "swap-offer", v: 2, release: "attested" } } }), { ...base, offerVersionCache: new Map() });
  assert.equal(v2.ok, false); assert.equal(v2.reason, "swap_v2_unsupported");
  // An unreadable /api/explorer/tx blocks with swap_v2_unverified, never a v1 build.
  const unread = await SC.buildSelfCustodyFill(mockMinepoa({}), { ...base, offerVersionCache: new Map() });
  assert.equal(unread.ok, false); assert.equal(unread.reason, "swap_v2_unverified");
  // A 200 body that is not this swap offer (id mismatch, wrong type, or a paused/error body) is not trusted as v1: unverified, never built.
  for (const bad of [{ id: "0".repeat(64), type: "swap-offer", body: { type: "swap-offer" } }, { id: offer, type: "transfer" }, { error: "endpoint is temporarily paused" }]) {
    const r = await SC.buildSelfCustodyFill(mockMinepoa({ [txPath]: bad }), { ...base, offerVersionCache: new Map() });
    assert.equal(r.ok, false); assert.equal(r.reason, "swap_v2_unverified");
  }
  // A confirmed v1 explorer body (id matches, type swap-offer, no v2 markers) still builds, and the read is cached (one read per offer).
  const cache = new Map();
  const mp = mockMinepoa({ [txPath]: { id: offer, type: "swap-offer", body: { type: "swap-offer", state: "open" } } });
  const built = await SC.buildSelfCustodyFill(mp, { ...base, offerVersionCache: cache });
  assert.equal(built.ok, true);
  const { sig, ...unsigned } = f.body;
  assert.deepEqual(built.unsigned, unsigned);
  assert.equal(mp.seen.filter(([, p]) => p === txPath).length, 1);
  await SC.buildSelfCustodyFill(mp, { ...base, offerVersionCache: cache });
  assert.equal(mp.seen.filter(([, p]) => p === txPath).length, 1, "second build reuses the cached version, no extra /api/explorer/tx read");
});

test("S11.4a resolveOfferVersion reads /api/explorer/tx once per offer and confirms identity before reporting v1/v2", async () => {
  const cache = new Map();
  const aa = "a".repeat(64), bb = "b".repeat(64), cc = "c".repeat(64), dd = "d".repeat(64), ee = "e".repeat(64), f0 = "f".repeat(64);
  // v2 markers nested under .body (the live explorer shape); cached after the first read.
  const v2 = mockMinepoa({ [`/api/explorer/tx/${aa}`]: { id: aa, type: "swap-offer", body: { type: "swap-offer", v: 2 } } });
  assert.deepEqual(await SC.resolveOfferVersion(v2, aa, cache), { read: true, isV2: true });
  assert.deepEqual(await SC.resolveOfferVersion(v2, aa, cache), { read: true, isV2: true });
  assert.equal(v2.seen.filter(([, p]) => p === `/api/explorer/tx/${aa}`).length, 1);
  // confirmed v1 body: id matches, type swap-offer, no v2 markers.
  const v1 = mockMinepoa({ [`/api/explorer/tx/${bb}`]: { id: bb, type: "swap-offer", body: { type: "swap-offer", state: "open" } } });
  assert.deepEqual(await SC.resolveOfferVersion(v1, bb, cache), { read: true, isV2: false });
  // unreadable.
  assert.deepEqual(await SC.resolveOfferVersion(mockMinepoa({}), cc, cache), { read: false, isV2: false });
  // id mismatch -> unverified, not cached (a later read of the real body can still confirm it).
  const mism = mockMinepoa({ [`/api/explorer/tx/${dd}`]: { id: "0".repeat(64), type: "swap-offer", body: { type: "swap-offer" } } });
  assert.deepEqual(await SC.resolveOfferVersion(mism, dd, cache), { read: false, isV2: false });
  assert.equal(cache.has(dd), false);
  // wrong type and a 200 error/paused body -> unverified.
  const wrongType = mockMinepoa({ [`/api/explorer/tx/${ee}`]: { id: ee, type: "transfer" } });
  assert.deepEqual(await SC.resolveOfferVersion(wrongType, ee, cache), { read: false, isV2: false });
  const errBody = mockMinepoa({ [`/api/explorer/tx/${f0}`]: { error: "endpoint is temporarily paused" } });
  assert.deepEqual(await SC.resolveOfferVersion(errBody, f0, cache), { read: false, isV2: false });
  // a malformed offer id never hits the network.
  const malformed = mockMinepoa({});
  assert.deepEqual(await SC.resolveOfferVersion(malformed, "not-hex", cache), { read: false, isV2: false });
  assert.equal(malformed.seen.length, 0);
});

test("0.7.0 W25: coalesceTakeReplies and noteTakeRef count a same-ref double take as one", async () => {
  const F = await import("../src/flow.js");
  const c = F.coalesceTakeReplies("offerA", [{ ref: "sameRef" }, { data: { ref: "sameRef" } }]);
  assert.equal(c.duplicateRef, true); assert.equal(c.oneTakeCount, 1); assert.equal(c.reasonCode, "duplicate_ref");
  const d = F.coalesceTakeReplies("offerB", [{ ref: "r1" }, { ref: "r2" }]);
  assert.equal(d.duplicateRef, false); assert.equal(d.oneTakeCount, 2);
  assert.equal(F.noteTakeRef("offerC", "x").duplicateRef, false);
  const n2 = F.noteTakeRef("offerC", "x");
  assert.equal(n2.duplicateRef, true); assert.equal(n2.oneTakeCount, 1);
});

test("0.7.0 W14: default take timeout is at least 180 s", async () => {
  const F = await import("../src/flow.js");
  assert.ok(F.TAKE_TIMEOUT_MS >= 180000);
  assert.ok(SC.FILL_SUBMIT_TIMEOUT_MS >= 180000);
});

test("0.7.0 W2: submitSignedTx timeout re-reads the tx receipt and the offer for the fill id; never resends", async () => {
  const f = V.fillWithReceipt.body;
  const t = new Error("The operation was aborted due to timeout"); t.name = "TimeoutError";
  const txid = await SC.poaTxid(f);
  const mp = mockMinepoa({ "POST /api/submit": t, [`/api/receipt/${txid}`]: { status: "included" },
    [`/api/swaps/${f.offer}`]: { offer_id: f.offer, state: "held", fills: [{ fill_txid: txid }] } });
  const seenOpts = [];
  const orig = mp.request;
  mp.request = async (m, p, o) => { seenOpts.push(o?.timeoutMs); return orig(m, p, o); };
  const r = await SC.submitSignedTx(mp, f, { dryRun: false, approve: () => true });
  assert.equal(r.status, "unknown, poll"); assert.equal(r.resend, false);
  assert.equal(seenOpts[0], 180000);
  assert.equal(r.reread.fillOnOffer, true); assert.equal(r.reread.fillTxid, txid);
  assert.equal(mp.seen.filter((x) => x[0] === "POST").length, 1);
});

test("S11.5 submitV2Intent: dry-run default, stale/skew refusal, accepted once to the intent path (never /api/submit), reserve code and timeout", async () => {
  const PATH = "/api/swap-v2-intent";
  const vfill = { type: "swap-fill", v: 2, offer: OFFER, proof: { chain: "solana", ref: "sigABC", raw: "cmF3" } };
  // a misshaped fill never sends
  let mp = mockMinepoa({});
  await assert.rejects(() => SC.submitV2Intent(mp, { type: "swap-fill", v: 1, offer: OFFER }), /misshaped/);
  assert.equal(mp.seen.length, 0);
  // dry run: no send, targets the intent path, poll is the public status
  const d = await SC.submitV2Intent(mp, vfill);
  assert.equal(d.status, "dry_run"); assert.equal(d.sent, false);
  assert.equal(d.request.path, PATH); assert.equal(d.poll, `/api/swap-v2-intents/${OFFER}`);
  assert.equal(mp.seen.length, 0);
  // stale and clock-skew refusals, both before any send
  const s = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true, fillTs: 100, nodeNowTs: 300 });
  assert.equal(s.status, "stale"); assert.equal(s.sent, false); assert.equal(s.resign, true);
  const sk = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true, fillTs: 1000, nodeNowTs: 500 });
  assert.equal(sk.status, "clock_skew"); assert.equal(sk.sent, false);
  assert.equal(mp.seen.length, 0);
  // a float fillTs (e.g. Date.now()/1000) is floored, not silently ignored: a stale float still refuses before sending
  const sf = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true, fillTs: 100.9, nodeNowTs: 300.4 });
  assert.equal(sf.status, "stale"); assert.equal(sf.sent, false);
  // a fresh float fillTs passes the staleness guard and reaches the send path (floored on both sides)
  const fresh = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => false, fillTs: 1000.9, nodeNowTs: 1000.1 });
  assert.equal(fresh.status, "declined"); assert.equal(fresh.sent, false);
  // a non-number fillTs must throw, never quietly skip the guard
  for (const bad of ["100", true, NaN, Infinity]) {
    await assert.rejects(() => SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true, fillTs: bad, nodeNowTs: 300 }), /fillTs/);
  }
  assert.equal(mp.seen.length, 0);
  // declined when approve says no
  assert.equal((await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => false })).status, "declined");
  assert.equal(mp.seen.length, 0);
  // accepted: POST once to the intent path (never /api/submit), reply normalized
  mp = mockMinepoa({ [`POST ${PATH}`]: { ok: true, state: "reserved", ref: "r1" } });
  const r = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true, fillTs: 1000, nodeNowTs: 1000 });
  assert.equal(r.status, "reserved"); assert.equal(r.sent, true); assert.equal(r.intent.ref, "r1");
  assert.deepEqual(mp.seen.filter((x) => x[0] === "POST"), [["POST", PATH, { fill: vfill }]]);
  assert.equal(mp.seen.some((x) => String(x).includes("/api/submit")), false);
  // idempotent re-POST reports duplicate
  mp = mockMinepoa({ [`POST ${PATH}`]: { state: "reserved", idempotent_replay: true } });
  assert.equal((await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true })).status, "duplicate");
  // single-use ref refusal: code reported, resend false
  mp = mockMinepoa({ [`POST ${PATH}`]: { ok: false, code: "v2_ref_known" } });
  const rk = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true });
  assert.equal(rk.status, "v2_ref_known"); assert.equal(rk.resend, false);
  // R1 v2_ref_spent (single-use ref across ALL offers): a refused take leaves no reservation; steer to a NEW payment, not a poll/resend
  const spent409 = Object.assign(new Error("ref spent"), { status: 409, body: { code: "v2_ref_spent" } });
  mp = mockMinepoa({ [`POST ${PATH}`]: spent409 });
  const rs = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true });
  assert.equal(rs.status, "v2_ref_spent"); assert.equal(rs.resend, false); assert.equal(rs.newRef, true);
  assert.equal(rs.httpStatus, 409); assert.equal(rs.sent, true);
  assert.ok(!rs.intent || rs.intent.active !== true, "no reservation is held on a ref-spent refusal");
  assert.match(rs.next, /new payment/i);
  assert.doesNotMatch(rs.next, /do not resend\b/i);
  // same via a 200 body code: also newRef, no reservation
  mp = mockMinepoa({ [`POST ${PATH}`]: { ok: false, code: "v2_ref_spent" } });
  const rs2 = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true });
  assert.equal(rs2.status, "v2_ref_spent"); assert.equal(rs2.resend, false); assert.equal(rs2.newRef, true);
  assert.ok(rs2.intent.active !== true, "no reservation is held on a ref-spent refusal (200 body)");
  // timeout is unknown-poll: re-read the public status, never resubmit
  const t = new Error("timed out");
  mp = mockMinepoa({ [`POST ${PATH}`]: t, [`/api/swap-v2-intents/${OFFER}`]: { state: "reserved", ref: "r9" } });
  const u = await SC.submitV2Intent(mp, vfill, { dryRun: false, approve: () => true });
  assert.equal(u.status, "unknown, poll"); assert.equal(u.resend, false); assert.equal(u.reread.ref, "r9");
  assert.equal(mp.seen.filter((x) => x[0] === "POST").length, 1);
});
