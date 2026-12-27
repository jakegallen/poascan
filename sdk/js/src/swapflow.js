// SDK S7 (POASwap items 1, 2): swap v2 readiness and the buy flow shape, feature-detected.
// Read only and pure: it reads a server-info object the caller already fetched (/check, /netfacts, /status, /limits or a
// features/capabilities block) and reports the buy flow shape. No route is called. Nothing here signs, holds a key or sends payment.
// Browser safe: no node: imports.
//
// Feature detection is the gate. This helper only reports the historical buy-flow SHAPE (how many wallet approvals, whether a
// claim/receipt step is present); it never performs a take. With nothing advertised it reports the legacy v1 shape, byte identical to
// before this module existed. A server opts a client into v2 by advertising a swap v2 / flow-shape flag; only then does it read v2.
//
// The live take path is Swap v2 (the intent path and the bundled Solana serializer in swapintent.js / swapwallet.js); v1 is off on
// mainnet (POASWAP_V1_OFF=1). v2 has its own buy-flow shape: one wallet signature (your own wallet signs the unsigned payment the SDK
// built; on Solana the bundled seller+fee transaction), then the node broadcasts it once and writes the fill, so there is no separate
// sign_receipt or taker broadcast. The legacy v1 steps below (approve, sign_receipt, broadcast) are retained only for the v1 fallback
// report, used when nothing advertises v2 or when prefer "v1" is passed.
import { TRADE_STEPS } from "./timing.js";

/** The flow shape versions this module reports. */
export const SWAP_FLOW_VERSIONS = Object.freeze(["v1", "v2"]);

/** The taker's (buyer's) steps in the legacy v1 flow, in order. signs: the step needs a wallet signature from YOU (the SDK never signs).
 *  read: a poll, no signature. mayCollapse: a step the v2 "fewer approvals" work may fold or remove (UNVERIFIED). */
export const BUY_FLOW_V1_STEPS = Object.freeze([
  Object.freeze({ name: "quote", signs: false, read: true }),
  Object.freeze({ name: "preflight", signs: false, read: true }),
  Object.freeze({ name: "approve", signs: true, read: false, mayCollapse: true }),
  Object.freeze({ name: "take", signs: false, read: false }),
  Object.freeze({ name: "sign_receipt", signs: true, read: false, mayCollapse: true }),
  Object.freeze({ name: "broadcast", signs: true, read: false }),
  Object.freeze({ name: "await_fill", signs: false, read: true }),
  Object.freeze({ name: "settled", signs: false, read: true }),
]);

/** Count of steps that need a wallet signature in a step list. */
const signCount = (steps) => steps.reduce((n, s) => n + (s.signs ? 1 : 0), 0);

/** The signing steps of the v1 buy flow (approve, sign_receipt, broadcast): 3. */
export const BUY_APPROVALS_V1 = signCount(BUY_FLOW_V1_STEPS);

/** The taker's (buyer's) steps in the live v2 (intent-path) flow, in order. One signature only: sign_payment, the single payment
 *  your own wallet signs (on Solana the bundled seller+fee transaction). The node broadcasts it and writes the fill, so there is no
 *  sign_receipt and no taker broadcast step. */
export const BUY_FLOW_V2_STEPS = Object.freeze([
  Object.freeze({ name: "quote", signs: false, read: true }),
  Object.freeze({ name: "preflight", signs: false, read: true }),
  Object.freeze({ name: "prepare_take", signs: false, read: true }),
  Object.freeze({ name: "sign_payment", signs: true, read: false }),
  Object.freeze({ name: "submit_intent", signs: false, read: false }),
  Object.freeze({ name: "await_fill", signs: false, read: true }),
  Object.freeze({ name: "settled", signs: false, read: true }),
]);

/** The signing steps of the live v2 buy flow: 1 (the single bundled / self-custody payment signature). */
export const BUY_APPROVALS_V2 = signCount(BUY_FLOW_V2_STEPS);

const UNVERIFIED_V2 = Object.freeze([
  "the swap v2 cancel rules (the offer, fill, payment and chains-update transaction shapes are now documented in the swapguard S9 contract)",
  "the exact server-stated buy-approval count for v2 (the SDK reports one signature, the single payment, until the server states otherwise)",
  "batching of cancel plus relist",
]);

const lc = (v) => String(v == null ? "" : v).toLowerCase();
const isObj = (v) => v != null && typeof v === "object" && !Array.isArray(v);

/** A boolean flag read true. Accepts true, "true", 1, "1", "on", "yes", "enabled", "ready". Anything else (including absent) is not true. */
function truthyFlag(v) {
  if (v === true) return true;
  if (typeof v === "number") return v === 1;
  const x = lc(v).trim();
  return x === "true" || x === "1" || x === "on" || x === "yes" || x === "enabled" || x === "ready";
}

/** A non negative integer, else null. Never a float (approvals is a count). */
function intOrNull(v) {
  if (typeof v === "boolean") return null;
  const n = Number(v);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

/** A positive unix timestamp (seconds) as an integer, else null. Never a boolean. */
function tsOrNull(v) {
  if (typeof v === "boolean") return null;
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.trunc(n) : null;
}

/** Parse "1.1.25" style into comparable parts; null when not three dotted numbers. */
function semverParts(v) {
  const m = /^(\d+)\.(\d+)\.(\d+)/.exec(String(v == null ? "" : v).trim());
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
}

/** true when a >= b, both from semverParts. */
function semverGte(a, b) {
  for (let i = 0; i < 3; i++) {
    const x = a[i] || 0, y = b[i] || 0;
    if (x !== y) return x > y;
  }
  return true;
}

const V2_READY_FROM = Object.freeze([1, 1, 25]);

// The nests a feature flag can sit under on a server-info object, checked in order. The first truthy key wins; its path is recorded.
const SCOPES = ["", "params", "features", "feature_flags", "featureFlags", "capabilities", "caps", "flags", "swap", "swap_v2", "swapV2"];
const SWAP_V2_KEYS = ["swap_v2", "swapV2", "v2", "swap_v2_ready", "swapV2Ready", "v2_ready", "v2Ready"];
const FLOW_SHAPE_KEYS = ["flow_shape", "flowShape", "fewer_buy_approvals", "fewerBuyApprovals", "buy_flow_v2", "buyFlowV2"];
const SPEC_VERSION_KEYS = ["spec_version", "specVersion", "swap_spec_version", "swapSpecVersion", "version"];
const BUY_APPROVALS_KEYS = ["buy_approvals", "buyApprovals", "approvals"];
const CLAIM_STEP_KEYS = ["claim_step", "claimStep", "receipt_step", "receiptStep"];
// /api/params activation timestamps (unix seconds): minepoa turns swap v2 and payer-bind on from these.
const V2_FROM_TS_KEYS = ["swap_v2_from_ts", "swapV2FromTs"];
const PAYER_BIND_TS_KEYS = ["swap_v2_payer_bind_from_ts", "swapV2PayerBindFromTs", "payer_bind_from_ts", "payerBindFromTs"];

/** Look up the first present key from `keys` across `info` and its known nested scopes. Returns {value, path} or null. */
function lookup(info, keys) {
  if (!isObj(info)) return null;
  for (const scope of SCOPES) {
    const obj = scope === "" ? info : info[scope];
    if (!isObj(obj)) continue;
    for (const k of keys) {
      if (Object.prototype.hasOwnProperty.call(obj, k) && obj[k] != null && obj[k] !== "") {
        return { value: obj[k], path: scope === "" ? k : `${scope}.${k}` };
      }
    }
  }
  return null;
}

/**
 * swapFlowShape(info, { prefer }): the buy flow shape, feature-detected from a server-info object the caller fetched. Pure, read only.
 *
 * info: any of /check, /netfacts, /status, /limits or a features/capabilities block (or null). Detection reads these flags, at the top
 *   level or under features/capabilities/flags/swap: swap_v2 (v2 readiness, item 1), flow_shape or fewer_buy_approvals (the buy flow
 *   change, item 2), a spec_version, and, when the server states them, buy_approvals (a count) and claim_step (a boolean).
 * prefer: "v1" forces the v1 shape even when v2 is advertised (to describe the fallback); "auto" (default) follows detection.
 * now: unix seconds used to judge the activation timestamps; defaults to the current time. Pass it to make detection deterministic.
 *
 * version is "v2" when a swap_v2 or flow_shape flag reads true, or when swap_v2_from_ts is set and at or before now; a spec_version at or past
 * 1.1.25 alone is readiness, not v2, and is reported under detected.specReady. payer-bind is reported on its own under detected.payerBind (active
 * when swap_v2_payer_bind_from_ts is at or before now), separate from the version decision. In v2, buy.steps are the live v2 intent-path steps
 * (one signature, sign_payment; no sign_receipt or taker broadcast), buy.approvals defaults to 1 and buy.claimStep to false, and a server-stated
 * buy_approvals / claim_step overrides them. In v1 (the fallback) buy.steps are the legacy v1 steps with mayCollapse markers. Returns a plain
 * object; never fetches.
 */
export function swapFlowShape(info, { prefer = "auto", now = null } = {}) {
  const nowTs = now == null ? Date.now() / 1000 : now;

  const v2Hit = lookup(info, SWAP_V2_KEYS);
  const flowHit = lookup(info, FLOW_SHAPE_KEYS);
  const specHit = lookup(info, SPEC_VERSION_KEYS);
  const approvalsHit = lookup(info, BUY_APPROVALS_KEYS);
  const claimHit = lookup(info, CLAIM_STEP_KEYS);
  const v2TsHit = lookup(info, V2_FROM_TS_KEYS);
  const pbTsHit = lookup(info, PAYER_BIND_TS_KEYS);

  const v2FromTs = v2TsHit ? tsOrNull(v2TsHit.value) : null;
  const v2TsActive = v2FromTs != null && v2FromTs <= nowTs;
  const payerBindFromTs = pbTsHit ? tsOrNull(pbTsHit.value) : null;
  const payerBind = payerBindFromTs != null && payerBindFromTs <= nowTs;

  const swapV2 = (v2Hit != null && truthyFlag(v2Hit.value)) || v2TsActive;
  const flowShape = flowHit != null && truthyFlag(flowHit.value);
  const specParts = specHit ? semverParts(specHit.value) : null;
  const specReady = specParts != null && semverGte(specParts, V2_READY_FROM);

  const sources = [];
  if (v2Hit) sources.push({ flag: "swap_v2", path: v2Hit.path, value: truthyFlag(v2Hit.value) });
  if (v2TsHit) sources.push({ flag: "swap_v2_from_ts", path: v2TsHit.path, value: v2FromTs, active: v2TsActive });
  if (flowHit) sources.push({ flag: "flow_shape", path: flowHit.path, value: flowShape });
  if (specHit) sources.push({ flag: "spec_version", path: specHit.path, value: specHit.value });
  if (pbTsHit) sources.push({ flag: "payer_bind_from_ts", path: pbTsHit.path, value: payerBindFromTs, active: payerBind });

  const wantV2 = (swapV2 || flowShape) && prefer !== "v1";
  const version = wantV2 ? "v2" : "v1";

  let steps, approvals, claimStep, note;
  if (version === "v1") {
    steps = BUY_FLOW_V1_STEPS.map((s) => ({ ...s }));
    approvals = BUY_APPROVALS_V1;
    claimStep = true;
    note = prefer === "v1" && (swapV2 || flowShape)
      ? "v1 shape forced (prefer v1); the server advertises v2. The legacy v1 buy flow: 3 signatures (approve, sign_receipt, broadcast), claim/receipt present."
      : "legacy v1 buy flow (no swap v2 or flow-shape flag advertised): 3 signatures (approve, sign_receipt, broadcast), claim/receipt present.";
  } else {
    // v2 is the live take path: the v2 intent-path step list, one signature only (sign_payment). The node broadcasts the
    // payment and writes the fill, so there is no sign_receipt and no taker broadcast. A server-stated buy_approvals or
    // claim_step still overrides the reported count / claim flag.
    steps = BUY_FLOW_V2_STEPS.map((s) => ({ ...s }));
    const statedApprovals = approvalsHit ? intOrNull(approvalsHit.value) : null;
    approvals = statedApprovals != null ? statedApprovals : BUY_APPROVALS_V2;
    claimStep = claimHit ? truthyFlag(claimHit.value) : false;
    note = "v2 (the live take path): take a v2 offer through the node's intent path. One signature: your own wallet signs the unsigned payment the SDK built (on Solana the bundled seller + 1% fee transaction), then the node broadcasts it once and writes the fill, so there is no sign_receipt and no taker broadcast. Confirm against minepoa.";
  }

  return {
    version,
    detected: {
      swapV2,
      flowShape,
      specVersion: specHit ? String(specHit.value) : null,
      specReady,
      swapV2FromTs: v2FromTs,
      payerBind,
      payerBindFromTs,
      sources,
    },
    buy: { approvals, claimStep, steps },
    take: { steps: [...TRADE_STEPS] },
    unverified: version === "v2" ? [...UNVERIFIED_V2] : [],
    readOnly: true,
    note,
  };
}
