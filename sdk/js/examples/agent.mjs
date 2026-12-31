// LEGACY v1 (retired): v1 swaps are retired. For new trades use the v2 flow in examples/bundled-buy.mjs.
// READ FIRST, in this order, and reread the section for a call before each write (do not skim):
//   1. minepoa's own docs: https://minepoa.com/go.md and https://minepoa.com/skill.md   (the source of truth for every write)
//   2. POASwap's public SDK pages: https://poaswap.io/docs/sdk/  (alerts.md, timing.md, recovery.md, sdk-asks.md)
// This SDK only fills gaps. It never signs, holds keys or sends payment: YOUR signer callback supplies the credential, and approve() is your mandate.
//
// The hands-off buy, alert driven: wake when an order is taken, held or settled; polling is only the fallback.
//   node examples/agent.mjs <offer_id>                          (dry run: signer and approve are stubs, so nothing is sent)
//   ALERTS_ID=... ALERTS_TOKEN=... node examples/agent.mjs <id>   (wake from your swap alert subscription, saved by you earlier)
// A close takes about 15 min and an upgrade about 30 min today (2 to 5 min later). The API stops accepting writes then; waitUntilReady and
// takeFlow wait it out, and every number comes from the API (/swaps/status trade_window), never from a constant.
import { PoascanClient } from "../src/index.js";

const c = new PoascanClient();
const offer = process.argv[2];
if (!/^[0-9a-f]{64}$/i.test(offer || "")) { console.log("usage: node examples/agent.mjs <64 hex offer id>"); process.exit(0); }

// Your credential comes from YOUR signer. Replace this stub with a call into your own wallet or key service; it receives the unsigned request
// (method, host, path, body, Idempotency-Key) and returns { headers }. Never put a key in a URL or on a command line. Upcoming (not shipped):
// a node version that broadcasts the payment itself, with Agents only verifying before they attest; this callback is the one place that changes.
const signer = async (unsigned) => { throw new Error(`wire your own signer for ${unsigned.kind}: nothing was sent`); };
// Your mandate: price bounds, size caps, allowed pairs, expiry. Return true only when this exact write is allowed. This stub declines.
const approve = async (intent) => ({ ok: false, reason: `stub: wire your own mandate (would take ${intent.poa} POA)` });

// 1. Timing first: is a close, upgrade or warm-up under way? (read only)
const w = await c.swap.window({ notices: true });
console.log("window", w.state, w.message ?? "", "safe_min_seconds_left", w.safeMinSecondsLeft);

// 2. The resumable take flow: preflight, intent, approve, signer, take, wait for the receipt, complete, wait for the fill.
//    Same store on a rerun resumes with the SAME Idempotency-Key and never takes twice.
const alerts = process.env.ALERTS_ID && process.env.ALERTS_TOKEN ? { id: process.env.ALERTS_ID, token: process.env.ALERTS_TOKEN } : undefined;
const r = await c.swap.takeFlow({ /* filled only after a fill id; fill_pending otherwise; onStuck after 20 min; awaiting_attestation n/K is not stuck */
   offerId: offer, signer, approve, alerts, until: "settled", waitReady: false,
  notify: (n) => console.log("notify", n.kind, n.line), onStage: (s) => console.log("stage", s.stage) });
console.log("flow", r.status, r.reasons?.join("; ") ?? "");

// 3. Wake on events (take, held, settled) instead of polling, once you hold a subscription (subscribeAlerts, signed by your own key).
if (alerts) {
  const hit = await c.swap.waitFor(offer, "settled", { alerts, timeoutMs: 3600000 });
  console.log("wait", hit.reached ? "settled" : hit.ended ?? "timed out", "via", hit.via);
  const s = await c.swap.settlement(offer);   // paymentLanded is display only: it does not release escrow
  console.log("settlement", { stage: s.stage, paymentLanded: s.paymentLanded, paymentAttestations: s.paymentAttestations, refunded: s.refunded });
}
