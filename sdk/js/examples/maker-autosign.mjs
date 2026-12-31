// LEGACY v1 (retired): v1 swaps are retired. For new trades use the v2 flow in examples/bundled-buy.mjs.
// Maker auto-sign (SDK 0.7.1) for self-custody makers: watch ONE offer and sign and post the release receipt when exactly one intent is on it.
// Live by default: signs and posts the receipt when exactly one matching intent is on the offer. Add --dry-run to report only, nothing posted.
// node examples/maker-autosign.mjs <offer_id> [--dry-run]
// The signer hook below is a stub that declines. Replace it with your wallet's hook for the key behind offer.want.to.
// Never put a private key in this file or pass one to the SDK.
import { MinepoaClient, autoSignReceipts } from "../src/index.js";

const offer = process.argv[2];
const dryRun = process.argv.includes("--dry-run");
if (!/^[0-9a-f]{64}$/i.test(offer || "")) { console.error("usage: node examples/maker-autosign.mjs <offer_id> [--dry-run]"); process.exit(2); }

const signer = {
  // address: "<your want.to address>",
  async sign(payload) {
    console.log("signer stub: declining to sign", payload.kind, payload.ref);
    return null;   // return a base58 signature from your wallet here
  },
};

const mp = new MinepoaClient({ baseUrl: "https://minepoa.com" });
const log = (e) => console.log(JSON.stringify({ kind: e.kind, reason: e.reason ?? null, ref: e.ref ?? null, detail: e.detail ?? null }));
const w = autoSignReceipts(mp, {
  offer, signer, dryRun,
  onDryRun: log, onSkip: log, onSigned: log,
  onStop: (s) => console.log(JSON.stringify({ stopped: s.reason, polls: s.polls, signedRefs: s.signedRefs })),
});
process.on("SIGINT", () => w.stop("sigint"));
await w.done;
