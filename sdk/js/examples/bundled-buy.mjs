// Bundled Solana buy (v2), end to end. Keyless: the SDK builds the unsigned bytes, YOUR wallet signs them, and the node
// broadcasts the payment once through the v2 intent path. The SDK never holds a key and never sends payment.
//
// READ FIRST, and reread the section for a call before each write (do not skim):
//   1. minepoa's own docs: https://minepoa.com/go.md and https://minepoa.com/skill.md   (the source of truth for every write)
//   2. POASwap's public SDK pages: https://poaswap.io/docs/sdk/
//
// Inject your own transport, wallet and RPC so this is testable and never hardcodes a key:
//   post(req)   run an SDK-built { method, path, headers, body } and return the parsed JSON answer
//   wallet      your own signer: signMessage(bytes) -> { signature (base58), signedTx (base64 wire bytes) }
//   rpc         your own Solana web3.js Connection
//   taker       YOUR poa1 identity (the buyer); the contract wants taker to be a poa1 address
//   payer       the Solana address that pays and is the only signing wallet; never the SDK
//
// Emblem Wallet is the recommended noncustodial signer, run pinned, never installed globally:
//   npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai
//
// **Never send payment outside the network. Do not retry a payment automatically.**
import { PoascanClient, buildV2PrepareTake, readV2PrepareTake, planV2TakePayment, serializeV2BundledTx,
         validateV2Fill, buildV2SelfCustodyTake, buildV2FeeCheck, readV2FeeCheck } from "../src/index.js";

export async function bundledBuy({ post, wallet, rpc, taker, payer, client } = {}) {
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

  // 5. Build and VALIDATE the signed swap-fill v2 envelope, then submit it through the node's intent path (the node
  //    broadcasts the payment once; you never broadcast it). buildV2SelfCustodyTake does not validate, so check it first.
  const fill = { type: "swap-fill", offer, v: 2, proof: { chain: "solana", ref: signature, raw: signedTx } };
  const checked = validateV2Fill(fill);
  if (!checked.ok) throw new Error("fill envelope invalid: " + JSON.stringify(checked.issues));
  const submit = buildV2SelfCustodyTake({ fill, idempotencyKey: offer });
  await post(submit);                                      // or post(submit.fallback) when the POASwap proxy is unsupported

  // 6. The bundled signature IS the payment and carries the fee memo: verify it with fee-check, then read the filled
  //    offer. GET /swaps/{offer_id} returns { offer, events }. A filled offer carries status "filled" (offer_state
  //    "filled", fill_final true) and NO state_label (state_label is a POAScan list-row field), so read offer.status.
  const fc = readV2FeeCheck(await post(buildV2FeeCheck({ offer, payer, txid: signature })));
  const filled = await c.swap.swapsByOfferId(offer);
  const status = filled && filled.offer ? filled.offer.status : null;
  return { offer, signature, paid: fc.paid, status, done: fc.paid && status === "filled" };
}
