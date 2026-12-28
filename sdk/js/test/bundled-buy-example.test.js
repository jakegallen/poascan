// WS37 Round 17 item 7 (spec jakegallen/poascan PR 323): run the documented bundled-buy example end to end against mocked
// HTTP responses with the real response shapes. Hermetic, offline: no network, no keys, no money.
//
// Proves the example in sdk/js/examples/bundled-buy.mjs (mirrored in sdk/js/README.md and poascan/sdk_docs.md) runs start to
// finish with: a list row whose `want` is a NUMBER filtered on the row's top-level chain; taker a poa1 identity and payer the
// Solana paying wallet, passed separately to prepare-take; an RPC whose getLatestBlockhash() resolves to { blockhash, ... };
// a fee-check reply read as paid; and a GET /swaps/{offer_id} body shaped { offer, events } whose filled offer carries status "filled" (no state_label).
import { test } from "node:test";
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";   // Node 18 has no global crypto.subtle; the SDK uses webcrypto too
import { bundledBuy } from "../examples/bundled-buy.mjs";
import { base58Encode } from "../src/index.js";

// Real Solana base58 values (shared with tools/ws37_sdk_serialize_test.py). OFFER is a 64-hex id; TAKER is derived below from a
// real Ed25519 key so the poa1 fill signature actually verifies (JS signTx verifies the signature it attaches).
const WANT = "2M59vuWgsiuHAqQVB6KvuXuaBCJR8138gMAm4uCuR6EF";
const FEE = "327EPrmXp5rRFkcEG8zProMrmHx8BW4CX2Fe6rJrd8qs";
const PAYER = "gCr8XkSUeFUxTpZE8HrZMGC98XdGGVyakeocBNTDibJ";
const BH = "EWo1KkENqJgXTfLz6tGRqfu8XJVsELwmkHHUgPtHB1sc";
const OFFER = "a".repeat(64);

// A real poa1 signer hook from a generated Ed25519 key: address is poa1 + base58(pubkey), and sign() returns the base58
// ed25519 signature over the canonical signing bytes. The SDK never holds the key; the hook does the signing.
async function makeSigner() {
  const { subtle } = webcrypto;
  const kp = await subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const pub = new Uint8Array(await subtle.exportKey("raw", kp.publicKey));
  const address = "poa1" + base58Encode(pub);
  const signer = { address, async sign(p) { return base58Encode(new Uint8Array(await subtle.sign({ name: "Ed25519" }, kp.privateKey, p.bytes))); } };
  return { taker: address, signer };
}

// A read-only minepoa stub: answers the two reads buildV2FillEnvelope needs (next nonce, chain id). No network.
const minepoa = { async read(path) {
  if (path.startsWith("/api/nonce/")) return { next_nonce: 7 };
  if (path === "/api/params") return { chain_id: "poa-mainnet-1" };
  throw new Error("unexpected minepoa read: " + path);
} };

const prepareReply = () => ({
  chain: "solana",
  offer: { offer_id: OFFER, want: { to: WANT, amount: "0.012", chain: "solana", asset: "SOL" } },
  fee: { to: FEE, lamports: 120000 },
  funds: { payer: PAYER },
  bundled_fee: { supported: true, chain: "solana", tx_version: "legacy", signer: "payer",
    fee_check: { route: "POST /api/wallet/v2/fee-check" },
    instructions: [
      { program: "system", type: "transfer", to: WANT, lamports: 12000000 },
      { program: "system", type: "transfer", to: FEE, lamports: 120000 },
      { program: "spl-memo", program_id: "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr", memo: "poaswap-fee:v2:" + OFFER }] },
});

function makeHarness(taker) {
  const posts = [];
  const post = async (req) => {
    posts.push(req);
    const path = req.path || "";
    if (path.includes("prepare-take")) {
      assert.equal(req.body.taker, taker, "prepare-take taker must be the poa1 identity");
      assert.equal(req.body.payer, PAYER, "prepare-take must carry the Solana payer separately");
      return prepareReply();
    }
    if (path.includes("fee-check")) {
      assert.equal(req.body.chain, "solana", "the bundled path confirms with fee-check chain solana");
      return { state: "paid" };
    }
    assert.ok(!path.endsWith("/api/wallet/v2/fee"), "a bundled payment never calls the separate /api/wallet/v2/fee route");
    return { ok: true, state: "reserved" };   // self-custody take
  };
  let signCalls = 0;
  const wallet = {
    async signMessage(bytes) {
      signCalls++;
      assert.ok(bytes instanceof Uint8Array && bytes.length > 0, "wallet.signMessage must get the decoded message bytes");
      const raw = Buffer.concat([Buffer.alloc(64), Buffer.from(bytes)]).toString("base64");
      return { signature: "5" + "1".repeat(86), signedTx: raw };
    },
  };
  const rpc = { async getLatestBlockhash() { return { blockhash: BH, lastValidBlockHeight: 1 }; } };
  return { posts, post, wallet, signCalls: () => signCalls, rpc };
}

const client = (rows, filled) => ({
  scan: { async listSwaps() { return rows; } },
  swap: { async swapsByOfferId() { return filled; } },
  minepoa,
});

test("bundled-buy example runs end to end against mocked responses", async () => {
  const { taker, signer } = await makeSigner();
  const h = makeHarness(taker);
  // a real POASCAN open row: `want` is a NUMBER and the chain is top-level (want.chain would be undefined).
  const rows = [{ offer_id: OFFER, v: 2, chain: "solana", want: 5000, maker: "poa1maker" }];
  // A LIVE filled offer carries status "filled" (offer_state "filled", fill_final true) and NO state_label
  // (state_label is a POAScan list-row field). The example reads offer.status, so a state_label read would fail here.
  const filled = { offer: { offer_id: OFFER, status: "filled", offer_state: "filled", fill_final: true }, events: [{ type: "fill" }] };
  const out = await bundledBuy({ post: h.post, wallet: h.wallet, signer, rpc: h.rpc, taker, payer: PAYER,
    client: client(rows, filled) });

  assert.equal(out.offer, OFFER);
  assert.equal(h.signCalls(), 1, "exactly one bundled payment signature");
  assert.equal(out.paid, true);
  assert.equal(out.status, "filled");   // read off filled.offer.status, not state_label
  assert.equal(out.done, true);
  assert.ok(!("state_label" in filled.offer), "the live filled offer carries no state_label");
  assert.equal(h.posts.length, 3, "prepare-take, self-custody take, fee-check");
  const feeChecks = h.posts.filter((p) => (p.path || "").includes("fee-check"));
  assert.equal(feeChecks.length, 1, "exactly one fee-check and no separate fee call");
  assert.equal(feeChecks[0].body.chain, "solana", "the only fee call is fee-check with chain solana");
  assert.ok(typeof rows[0].want === "number", "the list row stores want as a number");
});

test("no open v2 Solana offer throws a clear error, not a want.chain crash", async () => {
  const { taker, signer } = await makeSigner();
  const h = makeHarness(taker);
  const rows = [{ offer_id: "b".repeat(64), v: 1, chain: "solana", want: 5000 }];
  await assert.rejects(
    () => bundledBuy({ post: h.post, wallet: h.wallet, signer, rpc: h.rpc, taker, payer: PAYER,
      client: client(rows, {}) }),
    /no open v2 Solana offer/);
});
