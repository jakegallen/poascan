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
// mainnet (POASWAP_V1_OFF=1). What stays UNVERIFIED for this SHAPE report (POASwap #196, items 1 and 2) is only the concrete v2
// buy-approval count and step list: until the server states them, v2 reports approvals null and keeps the v1 step names as the
// baseline, each flagged where it may collapse. The legacy v1 steps below are retained only for that fallback report.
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

const UNVERIFIED_V2 = Object.freeze([
  "the swap v2 cancel rules (the offer, fill, payment and chains-update transaction shapes are now documented in the swapguard S9 contract)",
  "whether the buy claim/receipt step disappears",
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
 * when swap_v2_payer_bind_from_ts is at or before now), separate from the version decision. In v2, buy.approvals and buy.claimStep are the
 * server-stated values when present, else null (UNVERIFIED), and buy.steps stay the v1 steps with mayCollapse marking the ones the "fewer
 * approvals" work may fold. Returns a plain object; never fetches.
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

  const steps = BUY_FLOW_V1_STEPS.map((s) => ({ ...s }));
  let approvals, claimStep, note;
  if (version === "v1") {
    approvals = BUY_APPROVALS_V1;
    claimStep = true;
    note = prefer === "v1" && (swapV2 || flowShape)
      ? "v1 shape forced (prefer v1); the server advertises v2. The current buy flow: 3 signatures (approve, sign_receipt, broadcast), claim/receipt present."
      : "v1 buy flow (no swap v2 or flow-shape flag advertised): 3 signatures (approve, sign_receipt, broadcast), claim/receipt present.";
  } else {
    // v2 advertised (the live take path): use server-stated specifics when present, else leave the approval count UNVERIFIED (null)
    // and keep the legacy v1 step names as the baseline, each annotated where the v2 work may fold it.
    approvals = approvalsHit ? intOrNull(approvalsHit.value) : null;
    claimStep = claimHit ? truthyFlag(claimHit.value) : null;
    if (claimStep === false) {
      for (const s of steps) if (s.name === "sign_receipt") s.removed = true;
    }
    note = "v2 advertised: fewer buy approvals (POASwap #196 item 2). Approvals and claim-step are the server-stated values when present, else UNVERIFIED (null); steps keep the v1 order with mayCollapse marking the ones that may fold. Confirm against minepoa.";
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
