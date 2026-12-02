// Quote a buy on POASwap and get the dry run plan for your own Agent. Read only: nothing is signed or sent.
// node examples/swap-quote.mjs SOL-solana 0.1
import { PoascanClient } from "../src/index.js";

const c = new PoascanClient();
const pair = process.argv[2] || "SOL-solana", amount = Number(process.argv[3] || 0.1);
console.log("available", (await c.swap.swapsStatus()).available);
console.log("quote", await c.swap.quote({ pair, side: "buy", amount }));
const plan = await c.swap.compose({ pair, side: "buy", amount });
console.log(plan.prompt ?? plan);
console.log("Sign with your own wallet (Emblem Wallet, pinned: npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai). Never send payment outside the network.");
