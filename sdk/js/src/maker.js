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

// A non-negative decimal literal (no sign, no exponent). Prices are read from the exact string, never through Number, so the
// JS and Python SDKs round the same rung to the same micros.
const POS_DEC = /^\d+(\.\d+)?$/;

function fracLen(s) { const i = s.indexOf("."); return i < 0 ? 0 : s.length - i - 1; }

// Exact value of a POS_DEC string as an integer over 10**scale (scale >= its own decimals, so no precision is lost). BigInt.
function scaledExact(s, scale) {
  const [w, f = ""] = s.split(".");
  return BigInt(w) * 10n ** BigInt(scale) + BigInt((f + "0".repeat(scale)).slice(0, scale) || "0");
}

// num / den to the nearest integer, ties to even. num >= 0, den > 0, both BigInt. The one rounding rule shared with Python.
function roundDivHE(num, den) {
  const q = num / den, twice = (num % den) * 2n;
  if (twice > den) return q + 1n;
  if (twice < den) return q;
  return q % 2n === 0n ? q : q + 1n;
}

// Floor of the integer n-th root of x (x >= 0, n >= 1), by Newton with an integer-bound fix-up. Identical to the Python version,
// so geometric rungs land on the same micros in both languages.
function irootFloor(x, n) {
  if (n <= 1) return x;
  if (x < 2n) return x;
  const N = BigInt(n);
  let g = 1n << BigInt(Math.ceil(x.toString(2).length / n));
  if (g < 1n) g = 1n;
  for (;;) {
    const t = ((N - 1n) * g + x / g ** (N - 1n)) / N;
    if (t >= g) break;
    g = t;
  }
  while (g ** N > x) g -= 1n;
  while ((g + 1n) ** N <= x) g += 1n;
  return g;
}

// A value held as integer micros-per-1,000,000-POA (six decimals), rounded half to even from one shared integer algorithm, so the
// JS and Python SDKs agree micro for micro. xW is lo or hi as an integer over 10**W.
function priceMicrosFromScaled(xW, W) { return roundDivHE(xW, 10n ** BigInt(W - 6)); }

// Rung i price in micros for the band [loW, hiW] (integers over 10**W), with interval count n (= steps - 1). linear interpolates
// the band and rounds once; geometric is price_i = (lo**(n-i) * hi**i)**(1/n), taken as an integer n-th root with four guard digits
// then rounded once. Pure integer math, no float, so both languages match.
function rungMicros(loW, hiW, W, i, n, curve) {
  if (curve === "linear") {
    const num = (loW * BigInt(n) + (hiW - loW) * BigInt(i)) * 1000000n;
    return roundDivHE(num, BigInt(n) * 10n ** BigInt(W));
  }
  const G = 4n;
  const P = loW ** BigInt(n - i) * hiW ** BigInt(i);
  const A = irootFloor(P * 10n ** (BigInt(n) * G), n);   // floor(price_i * 10**(W+G))
  return roundDivHE(A, 10n ** (G + BigInt(W) - 6n));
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

/** steps prices per 1,000,000 POA from low to high, each as integer micros (six decimals, BigInt). linear steps evenly; geometric
 *  steps by a constant ratio (both ends positive). One step is [low]. Every price comes from one shared integer algorithm (no
 *  float, prices parsed from their exact strings), so the Python SDK returns the same micros. Returns null on a bad band or curve. */
export function rungPrices(low, high, steps, curve = "linear") {
  if (!LADDER_CURVES.includes(curve)) return null;
  if (!Number.isInteger(steps) || steps < 1 || steps > LADDER_MAX_STEPS) return null;
  const lo = low == null || typeof low === "boolean" ? null : String(low).trim();
  const hi = high == null || typeof high === "boolean" ? null : String(high).trim();
  if (lo === null || hi === null || !POS_DEC.test(lo) || !POS_DEC.test(hi)) return null;
  const W = Math.max(6, fracLen(lo), fracLen(hi));
  const loW = scaledExact(lo, W), hiW = scaledExact(hi, W);
  if (loW <= 0n || hiW <= 0n || hiW < loW) return null;
  if (steps === 1) return [priceMicrosFromScaled(loW, W)];
  const n = steps - 1;
  return Array.from({ length: steps }, (_, i) => rungMicros(loW, hiW, W, i, n, curve));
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
      const pm = prices[i];                   // the rung price in micros, half to even, the same rule as Python
      if (pm < 1n) {
        // after rounding, the rung price is below one micro per 1,000,000 POA: a signable offer whose want_amount is 0, giving POA
        // away for nothing. Fail closed; do not emit the rung.
        reasons.push({ code: "bad_price", msg: "rung price rounds below 0.000001 per 1,000,000 POA (want_amount would be 0); widen the band or use fewer steps", rung: i });
        continue;
      }
      const key = idempotencyKey ? `${idempotencyKey}-${i}` : undefined;
      const pStr = fixedStr(pm, 6);
      const rung = makerOfferPlan({ pair, poa: Number(fromMicros(parts[i])), pricePer1M: pStr, ttlSeconds, verifiedAddress, idempotencyKey: key });
      rung.rung = i;
      rung.poa = fromMicros(parts[i]);        // the exact six-decimal size string, so rungs add back to the total without a float
      rung.pricePer1M = pStr;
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
    priceLow: prices ? fixedStr(prices[0], 6) : null,
    priceHigh: prices ? fixedStr(prices[prices.length - 1], 6) : null,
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

// S6 (part 2): read-only maker suite over the pinned 1.1.25 spec. parseMakerOverview normalizes GET /makers (an Agent's record as
// a maker); parseMakerTools normalizes GET /maker/tools (fill stats, relist suggestions 20 a page with a relist_next cursor, and
// composer defaults; prompts only, never posts). Both are pure: no reads, no writes, nothing signs, holds a key or pays, and
// neither takes a fee-override parameter. Money stays the server's Decimal strings (no float); counts stay integers. The 1% swap
// fee is set and applied once by POASwap server-side; the SDK only mirrors SWAP_FEE_BP. UNVERIFIED: the two bodies are read
// defensively; confirm their field names against a live POASwap 1.1.25 response.

/** The 1% swap fee, mirrored so the maker suite surfaces the same constant the book and quotes use. Never configurable from here. */
export const MAKER_SWAP_FEE_BP = 100;

// Fields on a relist suggestion or composer default that are money or a price; each is kept as the server's Decimal/integer string,
// never parsed to a float. Anything else on the row is passed through unchanged. Same list as the Python SDK.
const MAKER_MONEY_KEYS = ["poa", "want", "want_amount", "amount", "price_per_1m", "per_1m_poa", "px", "min_poa",
  "cost_lamports", "fee_lamports", "cost_sol", "cost_usd", "usd", "sol", "volume_poa", "poa_after_fee"];

// Keep a money value as the server's string (or stringify a plain integer/bigint), else null. Never returns a float.
function makerMoney(v) {
  if (v === null || v === undefined || typeof v === "boolean") return null;
  if (typeof v === "string") return v;
  if (typeof v === "bigint") return v.toString();
  if (typeof v === "number" && Number.isInteger(v)) return String(v);
  return v === v ? String(v) : null;
}

// Keep a count as its integer, else null. Booleans and non-integer numbers are not counts.
function makerCount(v) {
  return typeof v === "number" && Number.isInteger(v) ? v : null;
}

// Copy a dict row, stringifying every money/price field in MAKER_MONEY_KEYS and passing everything else through unchanged.
// Deterministic key order (insertion order) so the JS and Python SDKs produce the same object.
function moneyRow(row) {
  const r = row && typeof row === "object" && !Array.isArray(row) ? row : {};
  const out = {};
  for (const [k, v] of Object.entries(r)) out[k] = MAKER_MONEY_KEYS.includes(k) ? makerMoney(v) : v;
  return out;
}

/** Normalize GET /makers (client.swap.makers({ agent })) into one Agent's maker record. The last-10-closes counts stay integers;
 *  releaseRate10c stays the server's Decimal string (or null). found is the server's flag, else inferred from an address. raw
 *  carries the untouched body. UNVERIFIED shape; read defensively. */
export function parseMakerOverview(body) {
  const d = body && typeof body === "object" && !Array.isArray(body) ? body : {};
  const addr = d.address ?? d.addr ?? d.agent ?? null;
  const found = typeof d.found === "boolean" ? d.found : addr !== null;
  return {
    address: addr,
    name: d.name ?? null,
    profile: d.profile ?? null,
    found,
    last10Closes: {
      released: makerCount(d.released_10c),
      takesResolved: makerCount(d.takes_resolved_10c),
      lapsedUnsigned: makerCount(d.lapsed_unsigned_10c),
      offersUnreceipted: makerCount(d.offers_unreceipted_10c),
      other: makerCount(d.other_10c),
    },
    releaseRate10c: makerMoney(d.release_rate_10c),
    releasedAllTime: makerCount(d.released_all_time),
    asOf: d.as_of ?? null,
    raw: d,
  };
}

/** Normalize GET /maker/tools (client.swap.makerTools({ agent, rl })) into { agent, fillStats, relist, relistNext, defaults, feeBp,
 *  raw }. relist is the suggestion list (20 a page); relistNext is the cursor for the next page (pass it back as rl). Each relist
 *  row and the composer defaults keep money/price fields as Decimal/integer strings (never a float); fillStats is passed through.
 *  Prompts only: nothing here posts. UNVERIFIED shape; read defensively. */
export function parseMakerTools(body) {
  const d = body && typeof body === "object" && !Array.isArray(body) ? body : {};
  let relist = null;
  for (const k of ["relist", "relist_suggestions", "suggestions", "offers", "items"]) if (Array.isArray(d[k])) { relist = d[k]; break; }
  const rows = (relist || []).filter((r) => r && typeof r === "object" && !Array.isArray(r)).map(moneyRow);
  const nxt = d.relist_next ?? d.next ?? d.rl;
  let defaults = null;
  for (const k of ["defaults", "composer_defaults", "composer"]) if (d[k] && typeof d[k] === "object" && !Array.isArray(d[k])) { defaults = d[k]; break; }
  let fillStats = null;
  for (const k of ["fill_stats", "stats", "fills"]) if (d[k] && typeof d[k] === "object" && !Array.isArray(d[k])) { fillStats = d[k]; break; }
  return {
    agent: d.agent ?? d.address ?? d.addr ?? null,
    fillStats,
    relist: rows,
    relistNext: (typeof nxt === "string" || (typeof nxt === "number" && Number.isInteger(nxt))) ? nxt : null,
    defaults: defaults ? moneyRow(defaults) : null,
    feeBp: MAKER_SWAP_FEE_BP,
    raw: d,
  };
}

/** Install the read-only maker-suite methods on a SwapClient. Each routes through the hosted op, rejects fee overrides, and
 *  degrades to { unsupported: true } on a 400 or 404 (an older POASwap without the route). */
export function installMakerSuite(Cls) {
  Cls.prototype.makerOverview = function (options = {}) {
    const { agent, ...rest } = noFeeMaker(options);
    return this.makers({ agent, ...rest }).then(parseMakerOverview, makerUnsupported);
  };
  Cls.prototype.makerToolkit = function (options = {}) {
    const { agent, rl, ...rest } = noFeeMaker(options);
    return this.makerTools({ agent, rl, ...rest }).then(parseMakerTools, makerUnsupported);
  };
}

// Reject the same client-side fee-bypass keys the market module rejects, so a maker cannot strip the server-anchored fee.
const MAKER_FEE_OVERRIDE_KEYS = ["fee", "fee_bp", "fee_bps", "feeBps", "feeBp", "skip_fee", "skipFee", "no_fee", "noFee"];
function noFeeMaker(options = {}) {
  const o = options || {};
  for (const k of MAKER_FEE_OVERRIDE_KEYS) {
    if (Object.prototype.hasOwnProperty.call(o, k)) {
      throw new TypeError(`${k} is not allowed: the 1% swap fee is anchored server-side and cannot be overridden from the SDK`);
    }
  }
  return o;
}

function makerUnsupported(err) {
  if (err && (err.status === 400 || err.status === 404)) return { unsupported: true };
  throw err;
}
