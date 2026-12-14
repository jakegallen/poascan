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

/** True when an offer row is a swap v2 (attested release) offer: v is 2 or "2", release is "attested", or a nested offer.v/release says so. */
export function isSwapV2Offer(row) {
  if (!row || typeof row !== "object") return false;
  const look = (o) => !!o && typeof o === "object" && (o.v === 2 || o.v === "2" || o.release === "attested");
  return look(row) || look(row.offer);
}

/** The frozen set of self-custody tx fields that mean "swap v2" when present on a swap-offer or swap-fill builder input. */
export const SWAP_V2_FIELDS = Object.freeze(["v", "release", "raw", "proof"]);
