// Node entry for webhook checks: the same code as webhooks-core.js, plus node:crypto as the WebCrypto source on Node 18.
import { webcrypto } from "node:crypto";
import { useSubtle } from "./webhooks-core.js";
useSubtle(() => webcrypto.subtle);
export * from "./webhooks-core.js";
