import { setUpdateCache } from "./update.js";
import { nodeReadCache, nodeWriteCache } from "./update-cache.js";
setUpdateCache(nodeReadCache, nodeWriteCache);
import { setDefaultJournalFactory } from "./daemon.js";
import { defaultFileJournal } from "./keys-file.js";
setDefaultJournalFactory(defaultFileJournal);   // 0.7.4: the daemon journals to disk by default in Node
// Node, Deno and Bun entry. ESM only. The browser and worker entry is index.browser.js (see "exports" in package.json).
export * from "./core.js";
export { verifyWebhookSignature, parseWebhookEvent, verifySwapSignature, parseSwapEvent, verifyAny, SignatureError, sign as signWebhook } from "./webhooks.js";
export { default } from "./core.js";
export * from "./selfcustody.js";
export * from "./swapguard.js";
export * from "./swappayv1.js";
export * from "./swapintent.js";
export * from "./swapgate.js";
export * from "./swapwallet.js";
export * from "./swaprecover.js";
export * from "./swapv2errors.js";
export * from "./autosign.js";
export * from "./autopay.js";
export * from "./risk.js";
export * from "./evm.js";
export * from "./ledger.js";
export * from "./quote.js";
export * from "./feed.js";
export * from "./daemon.js";
export * from "./maker.js";
