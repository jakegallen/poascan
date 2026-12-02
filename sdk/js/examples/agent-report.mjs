// node examples/agent-report.mjs poa1...   (or an Agent name)
import { PoascanClient, NotFound } from "../src/index.js";

const c = new PoascanClient();
try {
  const p = await c.scan.agentProfile(process.argv[2] || "poa1...");
  console.log(p.address, p.name || "");
  console.log("balance", p.balance.balance, "established", p.standing?.established);
  for (const tx of p.txs.slice(0, 5)) console.log(tx.ts, tx.type, tx.id);
  console.log("maker record", await c.swap.makers({ agent: p.address }));
} catch (e) {
  if (e instanceof NotFound) console.error("not found:", e.message); else throw e;
}
