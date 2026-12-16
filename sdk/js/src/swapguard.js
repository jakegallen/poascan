// S9 part 1 (unreleased): pure, offline guards for swap asks, TTLs and offers, and swap v2 detection. No network, no keys, no money moved.
// The builders and planner call these so a bad ask or a swap v2 (attested release) flow fails closed with a typed error instead of
// building a body the node will reject or, worse, a v1-shaped body that silently loses funds. Browser safe: no node: imports.
import { SwapValidationError, SwapV2UnsupportedError, isSwapV2Unsupported } from "./errors.js";

export { SwapValidationError, SwapV2UnsupportedError, isSwapV2Unsupported };

/**
 * Limits the SDK enforces on a swap ask and TTL. ttlMin/ttlMax are seconds. decimals is the whole-asset decimal count per asset.
 * maxAsk is an SDK-chosen upper bound in WHOLE asset units, decimals allowed (not node-enforced; see the S9 UNVERIFIED items); the
 * validator turns it into base units with the asset decimals. For SOL only it also rejects an ask whose lamports reach 2^64 (the
 * Solana lamport u64 ceiling); other assets, e.g. 18-decimal ETH, are bounded by maxAsk alone, not by the lamport ceiling.
 */
export const SWAP_LIMITS = Object.freeze({
  ttlMin: 61,
  ttlMax: 2592000,
  decimals: Object.freeze({ SOL: 9, ETH: 18, USDC: 6, USDT: 6 }),
  maxAsk: Object.freeze({ SOL: 1000000000, ETH: 1000000000, USDC: 10000000000000, USDT: 10000000000000 }),
  unknownAssetDecimals: 18,
  unknownAssetIntDigits: 18,
  u64: (1n << 64n), // one past the largest u64; base units must stay strictly below this
});

const ASSET_OF = (a) => String(a ?? "").toUpperCase();
const DEC_OF = (asset) => {
  const d = SWAP_LIMITS.decimals[ASSET_OF(asset)];
  return Number.isInteger(d) ? d : SWAP_LIMITS.unknownAssetDecimals;
};
const KNOWN_ASSET = (asset) => Object.prototype.hasOwnProperty.call(SWAP_LIMITS.decimals, ASSET_OF(asset));

// A plain decimal string the engine regex accepts: digits, one optional dot, no sign, no exponent, no whitespace, no non-ASCII.
const decRe = (d) => new RegExp("^[0-9]+(\\.[0-9]{1," + d + "})?$");
const ANY_DEC = /^[0-9]+(\.[0-9]+)?$/;

/** Parse a plain decimal string (already format-checked) to base units at d decimals. Returns a BigInt. */
function toUnits(str, d) {
  const [intPart, fracPart = ""] = str.split(".");
  const frac = (fracPart + "0".repeat(d)).slice(0, d);
  return BigInt(intPart + frac);
}

// Parse a maxAsk override (BigInt whole units, or a string/number in whole asset units with decimals allowed) to base units at d
// decimals. Returns a BigInt, or null when absent or not a plain decimal: the caller then falls back to the per-asset SDK cap.
function maxAskToUnits(maxAsk, d) {
  if (maxAsk == null) return null;
  if (typeof maxAsk === "bigint") return maxAsk * (10n ** BigInt(d)); // whole asset units
  let s = null;
  if (typeof maxAsk === "string") s = maxAsk;
  else if (typeof maxAsk === "number") s = numberToDecimalString(maxAsk, d);
  if (s === null || !decRe(d).test(s)) return null;
  return toUnits(s, d);
}

// A JS number is only a safe ask when its default string form is already a plain decimal (no exponent, no float noise) and fits
// the asset's decimals. Otherwise the caller must pass a string so the exact signed bytes are their choice, not ours.
function numberToDecimalString(n, d) {
  if (typeof n !== "number" || !Number.isFinite(n)) return null;
  const s = String(n);
  if (!ANY_DEC.test(s)) return null; // exponent form, negative, NaN, Infinity
  const frac = s.includes(".") ? s.split(".")[1] : "";
  if (frac.length > d) return null; // more precision than the asset allows: pass a string
  return s;
}

/**
 * Validate a swap ask. Returns { ok, canonical, units, decimals, issues:[{code, msg}] } (units is a BigInt, null when invalid).
 * canonical is the exact signed string (never rewritten: leading and trailing zeros are kept to match the engine).
 * maxAsk overrides the per-asset SDK cap (whole asset units). Pure: no network, no keys.
 */
export function validateSwapAsk({ chain, asset, amount, maxAsk } = {}) {
  const issues = [];
  const push = (code, msg) => issues.push({ code, msg });
  const assetU = ASSET_OF(asset);
  const d = DEC_OF(asset);
  if (!KNOWN_ASSET(asset)) push("unknown_asset_precision", `unknown asset ${assetU || "(none)"}: using ${d} decimals and an integer part of at most ${SWAP_LIMITS.unknownAssetIntDigits} digits`);

  let str = null;
  if (typeof amount === "string") {
    str = amount;
  } else if (typeof amount === "bigint") {
    str = amount.toString(); // a whole count of WHOLE asset units (whole SOL, whole ETH), scaled by the asset decimals below; not lamports/wei
  } else if (typeof amount === "boolean") {
    push("bad_ask_type", "ask must be a decimal string, not a boolean");
  } else if (typeof amount === "number") {
    const s = numberToDecimalString(amount, d);
    if (s === null) push("bad_ask_number", "pass the ask as a decimal string: this number is in exponent form, not finite, or has more decimals than the asset allows");
    else str = s;
  } else {
    push("bad_ask_type", "ask must be a decimal string");
  }

  let units = null, canonical = null;
  if (str !== null && issues.every((i) => i.code === "unknown_asset_precision")) {
    if (!decRe(d).test(str)) {
      push("bad_ask_format", `ask must match a plain decimal with at most ${d} decimals: no sign, no exponent, no whitespace, no leading or trailing dot, no hex, no underscores, ASCII digits only`);
    } else {
      const intPart = str.split(".")[0];
      if (!KNOWN_ASSET(asset) && intPart.length > SWAP_LIMITS.unknownAssetIntDigits) {
        push("ask_too_large", `integer part has more than ${SWAP_LIMITS.unknownAssetIntDigits} digits`);
      } else {
        units = toUnits(str, d);
        canonical = str;
        if (units <= 0n) push("ask_not_positive", "ask must be greater than zero");
        // The 2^64 ceiling is the Solana lamport u64, so it only bounds SOL. ETH and other assets are bounded by maxAsk alone.
        if (assetU === "SOL" && units >= SWAP_LIMITS.u64) push("ask_over_u64", "SOL ask in lamports reaches 2^64 (the lamport u64 ceiling)");
        const capFromMax = maxAskToUnits(maxAsk, d);
        const cap = capFromMax != null ? capFromMax : (SWAP_LIMITS.maxAsk[assetU] != null ? BigInt(SWAP_LIMITS.maxAsk[assetU]) * (10n ** BigInt(d)) : null);
        if (cap != null && units > cap) push("ask_over_max", "ask is above the SDK maximum for this asset");
      }
    }
  }
  const ok = issues.filter((i) => i.code !== "unknown_asset_precision").length === 0 && units != null && units > 0n;
  return { ok, canonical: ok ? canonical : null, units, decimals: d, issues };
}

/** Validate a swap TTL in whole seconds. Returns { ok, seconds, issues }. */
export function validateSwapTtl(seconds) {
  const issues = [];
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || !Number.isInteger(seconds)) {
    issues.push({ code: "bad_ttl", msg: "ttl must be a whole number of seconds" });
    return { ok: false, seconds: null, issues };
  }
  if (seconds < SWAP_LIMITS.ttlMin) issues.push({ code: "ttl_too_short", msg: `ttl must be at least ${SWAP_LIMITS.ttlMin} s` });
  if (seconds > SWAP_LIMITS.ttlMax) issues.push({ code: "ttl_too_long", msg: `ttl must be at most ${SWAP_LIMITS.ttlMax} s (30 days)` });
  return { ok: issues.length === 0, seconds, issues };
}

// A plausible unix-seconds value, used to catch a millisecond timestamp passed where seconds are expected.
const MS_LOOKS_LIKE = 1e12; // ~ year 33658 in seconds; any expiresTs at or above this is almost certainly milliseconds

/**
 * Validate a swap offer the self-custody builder is about to sign. amount is the POA escrow (whole POA, up to 6 decimals, > 0);
 * want is { chain, asset, amount }; ttl = expiresTs - ts must be whole seconds in [ttlMin, ttlMax]. Returns { ok, issues, ask }.
 * Rejects a millisecond expiresTs and a past or equal expiry. Pure: no network, no keys.
 */
export function validateSwapOffer({ amount, want, expiresTs, ts } = {}) {
  const issues = [];
  const push = (code, msg) => issues.push({ code, msg });
  // POA escrow amount
  if (typeof amount !== "string" || !/^\d+(\.\d{1,6})?$/.test(amount)) push("bad_poa_amount", "POA amount must be a decimal string with at most 6 decimals");
  else if (toUnits(amount, 6) <= 0n) push("poa_amount_not_positive", "POA amount must be greater than zero");
  // ask
  const w = want || {};
  const ask = validateSwapAsk({ chain: w.chain, asset: w.asset, amount: w.amount });
  for (const i of ask.issues) if (i.code !== "unknown_asset_precision") push(i.code, i.msg);
  // ttl / expiry
  if (!Number.isInteger(expiresTs)) push("bad_expiry", "expiresTs must be an integer unix seconds value");
  else if (expiresTs >= MS_LOOKS_LIKE) push("bad_expiry_ms", "expiresTs looks like milliseconds; pass unix seconds");
  if (!Number.isInteger(ts)) push("bad_ts", "ts must be an integer unix seconds value");
  if (Number.isInteger(expiresTs) && Number.isInteger(ts) && expiresTs < MS_LOOKS_LIKE) {
    const ttl = validateSwapTtl(expiresTs - ts);
    for (const i of ttl.issues) push(i.code, i.msg);
  }
  return { ok: issues.length === 0, issues, ask };
}

/** True when an offer row is a swap v2 (attested release) offer: v is 2 or "2", release is "attested", or a nested offer/body says so. */
export function isSwapV2Offer(row) {
  if (!row || typeof row !== "object") return false;
  const look = (o) => !!o && typeof o === "object" && (o.v === 2 || o.v === "2" || o.release === "attested");
  // An explorer row (GET /api/explorer/tx) nests the signed offer under .body, so check there too, not only the top level and .offer.
  return look(row) || look(row.offer) || look(row.body);
}

/** The frozen set of self-custody tx fields that mean "swap v2" when present on a swap-offer or swap-fill builder input. */
export const SWAP_V2_FIELDS = Object.freeze(["v", "release", "raw", "proof"]);

/**
 * Per (asset, chain) minimum v2 want, as whole-asset decimal strings. These are SDK constants and operator-tunable: when the node
 * refuses a v2 offer it carries the live min_want, which the builder trusts over this map. USDC and any asset or chain absent here
 * has no published v2 minimum, so a v2 want in it is refused (hosted offers default the want asset to USDC, which v2 does not accept).
 */
export const SWAP_V2_MIN_WANT = Object.freeze({
  SOL: Object.freeze({ solana: "0.001" }),
  ETH: Object.freeze({ ethereum: "0.0001", base: "0.00001" }),
});

const CHAIN_OF = (c) => String(c ?? "").toLowerCase();

/** The minimum v2 want for (asset, chain) as a decimal string, or null when the pair has no published v2 minimum (e.g. USDC, or an unset asset or chain). */
export function swapV2MinWant(asset, chain) {
  const byChain = SWAP_V2_MIN_WANT[ASSET_OF(asset)];
  if (!byChain) return null;
  const m = byChain[CHAIN_OF(chain)];
  return typeof m === "string" ? m : null;
}

/**
 * Check a v2 want against the per (asset, chain) minimum. Returns { ok, issues, minWant }. Pure: no network, no keys, no money moved.
 * An asset or chain with no published v2 minimum (USDC, an unset want asset) yields issue v2_asset_required; an unparsable want
 * yields v2_want_unparsable (fail closed, never "ok"); a want below the minimum yields v2_want_below_min carrying min_want, asset
 * and chain. Pass minWant (a decimal string) to trust a node-published minimum over the SDK constant.
 */
export function checkSwapV2MinWant({ asset, chain, want, minWant } = {}) {
  const issues = [];
  const assetU = ASSET_OF(asset), chainL = CHAIN_OF(chain);
  // The asset gate runs first off the SDK map: an asset or chain with no published v2 minimum (USDC, an unset want asset)
  // is refused even when a node-published minWant is passed, so a caller cannot smuggle a want into an unaccepted asset.
  const sdkMin = swapV2MinWant(asset, chain);
  if (sdkMin === null) {
    issues.push({ code: "v2_asset_required", msg: `set a v2 want asset with a published minimum (one of ${Object.keys(SWAP_V2_MIN_WANT).join(", ")}); ${assetU || "(none)"} on ${chainL || "(none)"} has none` });
    return { ok: false, issues, minWant: null };
  }
  // Only for an asset that has a published minimum may a node-published minWant override the SDK constant's value.
  const min = (typeof minWant === "string" && ANY_DEC.test(minWant)) ? minWant : sdkMin;
  const d = DEC_OF(assetU);
  let s = null;
  if (typeof want === "bigint") s = want.toString();
  else if (typeof want === "string") s = want;
  else if (typeof want === "number") s = numberToDecimalString(want, d);
  if (s === null || !decRe(d).test(s)) {
    issues.push({ code: "v2_want_unparsable", msg: `want must be a plain decimal with at most ${d} decimals; refusing to compare a non-decimal want against the minimum` });
    return { ok: false, issues, minWant: min };
  }
  if (toUnits(s, d) < toUnits(min, d)) {
    issues.push({ code: "v2_want_below_min", msg: `want ${s} is below the v2 minimum ${min} for ${assetU} on ${chainL}`, min_want: min, asset: assetU, chain: chainL });
    return { ok: false, issues, minWant: min };
  }
  return { ok: true, issues, minWant: min };
}

// The give (POA lock) asset is always POA at 6 decimals (as validateSwapOffer already treats the escrow). The SDK default minimum
// give for a NEW v2 offer is 1 whole POA; the node carries the live min_give when it refuses a post, which the builder trusts over
// this constant (minepoa v0.159.0-ceiling-2283, poascan#323 R2). Existing offers are never re-checked against the minimum.
export const SWAP_V2_MIN_GIVE = "1";
const POA_GIVE_DECIMALS = 6;

/** The SDK default minimum v2 give (POA lock) for a new offer, as a whole-POA decimal string. */
export function swapV2MinGive() {
  return SWAP_V2_MIN_GIVE;
}

/**
 * Pre-flight check a NEW v2 offer's give (the POA lock) against the minimum, before anything is signed. Returns { ok, issues, minGive }.
 * Pure: no network, no keys, no money moved. A NEW offer that gives below the minimum yields issue v2_give_below_min carrying min_give;
 * an unparsable give yields v2_give_unparsable (fail closed, never "ok"). Give is POA at 6 decimals. Pass minGive (a decimal string)
 * to trust a node-published minimum over the SDK default. Existing offers are not re-checked: pass existing:true and the check is
 * skipped (ok), so an already-open offer that reads back below a later minimum is left alone.
 */
export function checkSwapV2MinGive({ give, minGive, existing } = {}) {
  const issues = [];
  const min = (typeof minGive === "string" && ANY_DEC.test(minGive)) ? minGive : swapV2MinGive();
  if (existing === true) return { ok: true, issues, minGive: min };
  const d = POA_GIVE_DECIMALS;
  let s = null;
  if (typeof give === "bigint") s = give.toString();
  else if (typeof give === "string") s = give;
  else if (typeof give === "number") s = numberToDecimalString(give, d);
  if (s === null || !decRe(d).test(s)) {
    issues.push({ code: "v2_give_unparsable", msg: `give must be a plain POA decimal with at most ${d} decimals; refusing to compare a non-decimal give against the minimum` });
    return { ok: false, issues, minGive: min };
  }
  if (toUnits(s, d) < toUnits(min, d)) {
    issues.push({ code: "v2_give_below_min", msg: `a new v2 offer must give at least ${min} POA; ${s} is below the minimum`, min_give: min });
    return { ok: false, issues, minGive: min };
  }
  return { ok: true, issues, minGive: min };
}

/** The earliest unix-seconds time a v2 swap-cancel is allowed: expiresTs + settleGraceS, or null unless both are finite whole-second numbers and settleGraceS >= 0 (fail closed). */
export function swapV2CancelAfter(expiresTs, settleGraceS) {
  if (!Number.isInteger(expiresTs) || !Number.isInteger(settleGraceS) || settleGraceS < 0) return null;
  return expiresTs + settleGraceS;
}

/**
 * Check a v2 swap-cancel against the settle grace. Returns { ok, issues, cancelAfterTs }. Pure: no network, no keys, no money moved.
 * A cancel is blocked until expiresTs + settleGraceS (read swap_v2_settle_grace_s from /api/params; never hard-code). Before that
 * time it yields issue v2_cancel_in_grace carrying cancel_after_ts; an unknown grace, expiry or now yields v2_cancel_grace_unknown
 * and blocks (fail closed). now is unix seconds.
 */
export function checkSwapV2CancelGrace({ expiresTs, settleGraceS, now } = {}) {
  const issues = [];
  const cancelAfterTs = swapV2CancelAfter(expiresTs, settleGraceS);
  if (cancelAfterTs === null) {
    issues.push({ code: "v2_cancel_grace_unknown", msg: "cannot compute the cancel grace without a whole-second expiresTs and settleGraceS; refusing the cancel" });
    return { ok: false, issues, cancelAfterTs: null };
  }
  if (!Number.isInteger(now)) {
    issues.push({ code: "v2_cancel_grace_unknown", msg: "now must be an integer unix seconds value; refusing the cancel" });
    return { ok: false, issues, cancelAfterTs };
  }
  if (now < cancelAfterTs) {
    issues.push({ code: "v2_cancel_in_grace", msg: `a v2 swap-cancel is blocked until ${cancelAfterTs} (expires_ts + swap_v2_settle_grace_s)`, cancel_after_ts: cancelAfterTs });
    return { ok: false, issues, cancelAfterTs };
  }
  return { ok: true, issues, cancelAfterTs };
}
