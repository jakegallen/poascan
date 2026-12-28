// Bundled Solana buy (v2), end to end. Keyless: the SDK builds the unsigned bytes, YOUR wallet signs them, and the node
// broadcasts the payment once through the v2 intent path. The SDK never holds a key and never sends payment.
//
// READ FIRST, and reread the section for a call before each write (do not skim):
//   1. minepoa's own docs: https://minepoa.com/go.md and https://minepoa.com/skill.md   (the source of truth for every write)
//   2. POASwap's public SDK pages: https://poaswap.io/docs/sdk/
//
// Inject your own transport, wallet and RPC so this is testable and never hardcodes a key:
//   post(req)   run an SDK-built { method, path, headers, body } and return the parsed JSON answer
//   wallet      your own Solana signer: signMessage(bytes) -> { signature (base58), signedTx (base64 wire bytes) }
//   signer      your own poa1 signer hook: { address (your poa1), sign(payload) -> base58 ed25519 signature }; signs the fill envelope
//   rpc         your own Solana web3.js Connection
//   taker       YOUR poa1 identity (the buyer), the same address as signer.address; the contract wants taker to be a poa1 address
//   payer       the Solana address that pays and is the only signing wallet; never the SDK
//
// Emblem Wallet is the recommended noncustodial signer (both the Solana payment and the poa1 fill), run pinned, never
// installed globally:
//   npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai
//
// **Never send payment outside the network. Do not retry a take or payment automatically.**
import { PoascanClient, buildV2PrepareTake, readV2PrepareTake, planV2TakePayment, serializeV2BundledTx,
         buildV2FillEnvelope, signTx, validateV2SignedFill, buildV2SelfCustodyTake, buildV2FeeCheck, readV2FeeCheck } from "../src/index.js";

export async function bundledBuy({ post, wallet, signer, rpc, taker, payer, client } = {}) {
  const c = client || new PoascanClient();

  // 1. Pick an open v2 Solana offer. POAScan list rows carry `want` as a number, so read the row's top-level chain.
  const open = await c.scan.listSwaps({ status: "open", limit: 50 });
  const row = open.find((o) => (o.v ?? o.version) === 2 && o.chain === "solana");
  if (!row) throw new Error("no open v2 Solana offer right now");
  const offer = row.offer_id;

  // 2. Read the bundled-fee terms. taker is your poa1 identity; payer is the Solana paying + only signing wallet.
  const prepReply = await post(buildV2PrepareTake({ offer, taker, payer }));
  if (!readV2PrepareTake(prepReply).bundledFeeSupported) throw new Error("bundled fee not supported for this offer; use the separate v2/fee flow");

  // 3. Plan the bundled payment and serialize the unsigned legacy transaction with your own fresh blockhash.
  //    web3.js Connection.getLatestBlockhash() resolves to { blockhash, lastValidBlockHeight }.
  const plan = planV2TakePayment(prepReply, { bundledFee: true, payer });
  const { blockhash } = await rpc.getLatestBlockhash();
  const built = serializeV2BundledTx(plan, { recentBlockhash: blockhash, payer });

  // 4. built.message is BASE64: decode it to bytes, then sign those bytes with your own wallet.
  const messageBytes = Uint8Array.from(atob(built.message), (ch) => ch.charCodeAt(0));
  const { signature, signedTx } = await wallet.signMessage(messageBytes);   // base58 signature + base64 signed wire bytes

  // 5. Build the swap-fill v2 ENVELOPE the node verifies (from, nonce, parents, ts, cid, sig), sign it with YOUR poa1
  //    signer hook, validate it, then submit it once through the self-custody route (the node broadcasts the payment; you
  //    never broadcast it). The bare { type, offer, v, proof } shape is NOT accepted by the node, so buildV2SelfCustodyTake
  //    throws on it; buildV2FillEnvelope + signTx produce the signed envelope it wants.
  const envelope = await buildV2FillEnvelope(c.minepoa, { offer, from: taker, proof: { chain: "solana", ref: signature, raw: signedTx } });
  if (!envelope.ok) throw new Error("could not build the fill envelope: " + envelope.reason);
  const { status: signStatus, signed: fill } = await signTx(envelope, signer);   // signer is YOUR poa1 key hook; the SDK never holds it
  if (signStatus !== "signed") throw new Error("fill signing was declined or failed: " + signStatus);
  const checked = validateV2SignedFill(fill);
  if (!checked.ok) throw new Error("fill envelope invalid: " + JSON.stringify(checked.issues.map((i) => i.code)));
  const submit = buildV2SelfCustodyTake({ fill, idempotencyKey: offer });
  await post(submit);                                      // submit ONCE on this route: never retry the same offer on /take or the minepoa fallback

  // 6. The bundled signature IS the payment and carries the fee memo, so it settles the 1% fee: skip /api/wallet/v2/fee
  //    and verify with fee-check (chain "solana", the bundled signature as txid), polling gently while pending. Then read
  //    the filled offer. GET /swaps/{offer_id} returns { offer, events }. A filled offer carries status "filled"
  //    (offer_state "filled", fill_final true) and NO state_label (state_label is a POAScan list-row field).
  const fc = readV2FeeCheck(await post(buildV2FeeCheck({ offer, payer, chain: "solana", txid: signature })));
  const filled = await c.swap.swapsByOfferId(offer);
  const status = filled && filled.offer ? filled.offer.status : null;
  return { offer, signature, paid: fc.paid, status, done: fc.paid && status === "filled" };
}
