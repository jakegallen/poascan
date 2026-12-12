// Maker ladder (SDK S6, part 1): split one sell into stepped offers, as data. Pure: no reads, no writes, nothing here signs,
// holds a key or pays. Your own Agent runs the wallet steps per rung. Browser safe: no node: imports.
// POASwap serves a server ladder at GET /ladder (client.swap.ladder(...)). ladderPlan is its client-side twin: it turns one total
// into N makerOfferPlan rungs across a price band, so you can preview, edit or post rungs one at a time without a read.
//   const plan = ladderPlan({ pair: "SOL-solana", poa: "1000000", steps: 4, lowPricePer1M: "1.80", highPricePer1M: "2.40",
//                             verifiedAddress: "5xMy...SolAddr" });
//   plan.ok;                               // false with reasons when a size, price band or step count is bad
//   plan.rungs.map((r) => r.poa);          // six-decimal POA strings that sum to the total exactly
//   parseLadder(await client.swap.ladder({ pair: "SOL-solana", poa: 1000000, steps: 4 }));  // normalize a server /ladder body
// POA sizes are split on integer base units (BigInt), never a float, so the rungs always add back to the total. Prices are per
// 1,000,000 POA. UNVERIFIED: the server /ladder body shape is read defensively; confirm its field names against a live POASwap
// 1.1.25 response. The maker management, fill and expiry events and the orders sign-in envelope (POASwap 4, 6 and 12) are the
// remaining S6 parts, not in this file.
import { makerOfferPlan, OFFER_TTL } from "./plan.js";

/** The price curves ladderPlan can lay out between the low and high price per 1,000,000 POA. */
export const LADDER_CURVES = Object.freeze(["linear", "geometric"]);
/** The most rungs one ladderPlan will build. More than this fails closed. */
export const LADDER_MAX_STEPS = 50;
/** POA base units in one whole POA (six decimals). */
export const POA_MICROS = 1000000;

const DEC6 = /^\d+(\.\d{1,6})?$/;

// Whole-POA string or number to integer base units (six decimals) as a BigInt. null on anything that is not a positive amount with
// at most six decimals.
function toMicros(amount) {
  if (typeof amount === "boolean" || amount === null || amount === undefined) return null;
  const s = String(amount).trim();
  if (!DEC6.test(s)) return null;
  const [w, f = ""] = s.split(".");
  const micros = BigInt(w) * BigInt(POA_MICROS) + BigInt((f + "000000").slice(0, 6));
  return micros > 0n ? micros : null;
}

function fromMicros(micros) {
  const whole = micros / BigInt(POA_MICROS);
  const frac = (micros % BigInt(POA_MICROS)).toString().padStart(6, "0");
  return `${whole}.${frac}`;
}

function toDec(v) {
  if (typeof v === "boolean" || v === null || v === undefined) return null;
  const n = Number(String(v).trim());
  return Number.isFinite(n) ? n : null;
}

/** Split total base units (BigInt) into steps positive parts that sum to the total exactly, as even as possible with the remainder
 *  on the last rungs. Returns a BigInt array, or null when steps is bad or a rung would be zero. */
export function splitMicros(totalMicros, steps) {
  if (!Number.isInteger(steps) || steps < 1 || steps > LADDER_MAX_STEPS) return null;
  const total = typeof totalMicros === "bigint" ? totalMicros : null;
  if (total === null || total < BigInt(steps)) return null;
  const base = total / BigInt(steps);
  const rem = Number(total % BigInt(steps));
  // rem extra units go on the last rem rungs, so sizes never jump by more than one base unit
  return Array.from({ length: steps }, (_, i) => base + (i >= steps - rem ? 1n : 0n));
}

/** steps prices per 1,000,000 POA from low to high as numbers. linear steps evenly; geometric steps by a constant ratio (both ends
 *  positive). One step is [low]. Returns null on a bad band or curve. */
export function rungPrices(low, high, steps, curve = "linear") {
  const lo = toDec(low), hi = toDec(high);
  if (lo === null || hi === null || lo <= 0 || hi <= 0 || hi < lo) return null;
  if (!LADDER_CURVES.includes(curve)) return null;
  if (steps === 1) return [lo];
  const n = steps - 1;
  let out;
  if (curve === "linear") {
    const gap = (hi - lo) / n;
    out = Array.from({ length: steps }, (_, i) => lo + gap * i);
  } else {
    const ratio = Math.pow(hi / lo, 1 / n);
    out = Array.from({ length: steps }, (_, i) => lo * Math.pow(ratio, i));
  }
  out[0] = lo; out[out.length - 1] = hi;   // pin the ends exactly
  return out;
}

// The one rounding rule for a rung price, shared with the Python SDK: round the price per 1,000,000 POA to six decimals,
// round half to even. Returns the price as integer micros (BigInt), so nothing downstream touches a float.
function priceMicros(n) {
  const s = Number(n).toFixed(9);                 // nine decimals kills double noise below the sixth before we round
  const neg = s.startsWith("-");
  const [w, f = ""] = (neg ? s.slice(1) : s).split(".");
  const d9 = BigInt(w) * 1000000000n + BigInt((f + "000000000").slice(0, 9));   // value times 1e9
  const q = d9 / 1000n, rem = d9 % 1000n;         // drop the last three digits to land on micros
  let r = q;
  if (rem > 500n) r = q + 1n;
  else if (rem === 500n) r = q % 2n === 0n ? q : q + 1n;   // half to even
  return neg ? -r : r;
}

// A non-negative fixed-point integer over 10**decimals as a decimal string, trailing zeros trimmed. No float.
function fixedStr(num, decimals) {
  const neg = num < 0n;
  let n = neg ? -num : num;
  const base = 10n ** BigInt(decimals);
  const whole = n / base;
  let frac = (n % base).toString().padStart(decimals, "0").replace(/0+$/, "");
  return (neg ? "-" : "") + whole.toString() + (frac ? "." + frac : "");
}

// a rung price as a clean six-decimal string, rounded half to even, no trailing zeros
function priceStr(n) {
  return fixedStr(priceMicros(n), 6);
}

/** Plan a ladder of maker sell offers for one pair, as data. Pure: no reads, no writes. Each rung is a makerOfferPlan.
 *  poa is the whole-POA total (string or number, up to six decimals); it is split across steps rungs on integer base units so the
 *  rungs sum to the total exactly. lowPricePer1M and highPricePer1M are the price band per 1,000,000 POA. curve is "linear" or
 *  "geometric". idempotencyKey, when given, is suffixed per rung. Fails closed: ok false with reasons on a bad size, step count,
 *  price band or expiry. */
export function ladderPlan(opts = {}) {
  const { pair, poa, steps, lowPricePer1M, highPricePer1M, curve = "linear", ttlSeconds, verifiedAddress, idempotencyKey } = opts;
  const reasons = [], warnings = [];
  const total = toMicros(poa);
  if (total === null) reasons.push({ code: "bad_size", msg: "poa must be a positive whole-POA amount with at most six decimals" });
  const stepsOk = Number.isInteger(steps) && steps >= 1 && steps <= LADDER_MAX_STEPS;
  if (!stepsOk) reasons.push({ code: "bad_steps", msg: `steps must be a whole number from 1 to ${LADDER_MAX_STEPS}` });
  const parts = total !== null && stepsOk ? splitMicros(total, steps) : null;
  if (total !== null && stepsOk && parts === null) reasons.push({ code: "size_below_steps", msg: "poa is too small to give every rung at least one base unit" });
  const prices = stepsOk ? rungPrices(lowPricePer1M, highPricePer1M, steps, curve) : null;
  if (stepsOk && prices === null) {
    if (!LADDER_CURVES.includes(curve)) reasons.push({ code: "bad_curve", msg: "curve must be one of " + LADDER_CURVES.join(", ") });
    else reasons.push({ code: "bad_price_band", msg: "give a positive lowPricePer1M and highPricePer1M with high at or above low" });
  }

  const rungs = [];
  if (parts && prices && reasons.length === 0) {
    for (let i = 0; i < parts.length; i++) {
      const key = idempotencyKey ? `${idempotencyKey}-${i}` : undefined;
      const rung = makerOfferPlan({ pair, poa: Number(fromMicros(parts[i])), pricePer1M: prices[i], ttlSeconds, verifiedAddress, idempotencyKey: key });
      rung.rung = i;
      rung.poa = fromMicros(parts[i]);        // the exact six-decimal size string, so rungs add back to the total without a float
      const pm = priceMicros(prices[i]);      // the rung price rounded to micros, the same rule as Python
      rung.pricePer1M = fixedStr(pm, 6);
      // the payload the wallet signs is exact: amount is the six-decimal size string, want_amount is size times the
      // rounded price in fixed-point (part micros times price micros over 1e18), as a decimal string, never a float
      if (rung.params) {
        rung.params.amount = rung.poa;
        rung.params.want_amount = fixedStr(parts[i] * pm, 18);
      }
      rungs.push(rung);
      for (const r of rung.reasons || []) reasons.push({ ...r, rung: i });
      for (const w of rung.warnings || []) warnings.push(typeof w === "object" ? { ...w, rung: i } : { msg: String(w), rung: i });
    }
  }

  const ok = reasons.length === 0 && rungs.length > 0;
  return {
    ok, blocked: !ok, reasons, warnings, pair, unit: "POA", curve,
    steps: rungs.length || (stepsOk ? steps : null),
    totalPoa: total !== null ? fromMicros(total) : null,
    priceLow: prices ? priceStr(prices[0]) : null,
    priceHigh: prices ? priceStr(prices[prices.length - 1]) : null,
    ttlSeconds: ttlSeconds !== undefined ? ttlSeconds : OFFER_TTL.default,
    rungs,
  };
}

/** Normalize a server GET /ladder body (client.swap.ladder(...)) into { rungs, totalPoa, raw }. Defensive: a rung list is read from
 *  the first of rungs, ladder, offers, steps or items; each rung keeps its own fields. UNVERIFIED shape. */
export function parseLadder(body) {
  const d = body && typeof body === "object" && !Array.isArray(body) ? body : {};
  let rows = null;
  if (Array.isArray(body)) rows = body;
  else for (const k of ["rungs", "ladder", "offers", "steps", "items"]) if (Array.isArray(d[k])) { rows = d[k]; break; }
  const rungs = (rows || []).filter((r) => r && typeof r === "object" && !Array.isArray(r));
  const total = d.total_poa ?? d.poa ?? d.total;
  return { rungs, totalPoa: (typeof total === "string" || typeof total === "number") ? String(total) : null, raw: d };
}
