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

// S6 (part 2): read-only maker suite over the pinned 1.1.25 spec. parseMakerOverview normalizes GET /makers (an Agent's maker
// record) and parseMakerTools normalizes GET /maker/tools (per-pair fill stats, relist suggestions with a relist_next cursor, and
// composer ladder entries; prompts only, never posts). Both are pure: no reads, no writes, nothing signs, holds a key or pays, and
// neither takes a fee-override parameter. Money and prices stay as the server's Decimal strings (never a float); counts stay
// integers. A JSON number the server sends without a fraction (e.g. a size 1000000.0) stringifies with no trailing .0, and any
// fractional JSON number stringifies as a plain decimal with no exponent, so the JS and Python SDKs emit byte-identical strings
// (the same canonical form as the market module after #347). The 1% swap fee is set and applied once by POASwap server-side; the
// SDK only mirrors MAKER_SWAP_FEE_BP. Field names are read against live POASwap 1.1.25 (/makers, /maker/tools).

/** The 1% swap fee, mirrored so the maker suite surfaces the same constant the book and quotes use. Never configurable from here. */
export const MAKER_SWAP_FEE_BP = 100;

// Fields on a stats row, relist suggestion or composer entry that are money, a price or a rate; each is kept as the server's
// Decimal string, never parsed to a float. Anything else on the row is passed through (counts stay integers). Same list as Python.
const MAKER_MONEY_KEYS = ["poa", "want", "want_amount", "amount", "price_per_1m", "per_1m_poa", "px", "min_poa",
  "cost_lamports", "fee_lamports", "cost_sol", "cost_usd", "usd", "sol", "volume_poa", "poa_after_fee",
  "price_was", "best_other_ask", "last_fill", "suggested_price", "median_fill_px", "poa_filled_30d", "fill_rate"];

// A finite number as a plain decimal string with no exponent form, so JS String() and Python repr() agree digit for digit. V8 and
// CPython both print the shortest round-tripping decimal; only the exponent threshold and "e-7" vs "e-07" differ, so any exponent
// form is expanded here identically in both languages.
function numStr(v) {
  let s = String(v);
  if (!/e/i.test(s)) return s;
  const neg = s[0] === "-";
  if (neg) s = s.slice(1);
  const [mant, expPart] = s.split(/e/i);
  const exp = parseInt(expPart, 10);
  const [int, frac = ""] = mant.split(".");
  const digits = int + frac;
  const point = int.length + exp;
  let out;
  if (point <= 0) out = "0." + "0".repeat(-point) + digits;
  else if (point >= digits.length) out = digits + "0".repeat(point - digits.length);
  else out = digits.slice(0, point) + "." + digits.slice(point);
  if (out.includes(".")) out = out.replace(/0+$/, "").replace(/\.$/, "");
  return (neg ? "-" : "") + out;
}

// Keep a money/price/rate value as the server's string, else null. An integral JSON number (incl. 1.0) stringifies with no
// trailing .0; a fractional one as a plain decimal with no exponent. NaN and Infinity become null. Never returns a float.
function makerMoney(v) {
  if (v === null || v === undefined || typeof v === "boolean") return null;
  if (typeof v === "string") return v;
  if (typeof v === "bigint") return v.toString();
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return null;
    if (Number.isInteger(v)) return String(v);
    return numStr(v);
  }
  return null;
}

// Keep a count as its integer, else null. Booleans and non-integer numbers are not counts.
function makerCount(v) {
  return typeof v === "number" && Number.isInteger(v) ? v : null;
}

// Recursively canonicalize any JSON number that is not a money key: integers (counts, timestamps, lamports) pass through, a
// fractional JSON number becomes a plain decimal string and a non-finite one becomes null, so no raw float survives in the
// normalized output and the JS and Python SDKs serialize the same bytes. Dicts and lists are walked; strings and booleans are kept.
function normDeep(v) {
  if (Array.isArray(v)) return v.map(normDeep);
  if (v && typeof v === "object") {
    const o = {};
    for (const [k, x] of Object.entries(v)) o[k] = normDeep(x);
    return o;
  }
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return null;
    return Number.isInteger(v) ? v : numStr(v);
  }
  return v;
}

// Copy a dict row: a money/price/rate key in MAKER_MONEY_KEYS becomes a Decimal string (makerMoney), everything else is walked by
// normDeep so nested floats are canonicalized too. Deterministic key order (insertion order) so JS and Python match.
function moneyRow(row) {
  const r = row && typeof row === "object" && !Array.isArray(row) ? row : {};
  const out = {};
  for (const [k, v] of Object.entries(r)) out[k] = MAKER_MONEY_KEYS.includes(k) ? makerMoney(v) : normDeep(v);
  return out;
}

const makerObj = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : null);

// First array under any of the given keys of d, else [].
function firstList(d, keys) {
  for (const k of keys) if (Array.isArray(d[k])) return d[k];
  return [];
}

/** Normalize GET /makers (client.swap.makers({ agent })) into one Agent's maker record. The live body wraps the record under
 *  "maker" with an "agent" object (addr, name, profile_url, explorer_url); counts (offers, open, filled, cancelled, expired,
 *  delisted, closed, payments_*) stay integers, fillRate stays a Decimal string (or null), and thinBelow/note come from the top
 *  level. found is the server's flag when present, else inferred from an address. raw carries the untouched body. */
export function parseMakerOverview(body) {
  const d = makerObj(body) || {};
  const m = makerObj(d.maker) || d;
  const ag = makerObj(m.agent) || {};
  const addr = ag.addr ?? ag.address ?? m.addr ?? m.address ?? (typeof m.agent === "string" ? m.agent : null) ?? null;
  const found = typeof d.found === "boolean" ? d.found : addr !== null;
  const meta = makerObj(d.meta) || {};
  return {
    address: addr,
    name: ag.name ?? m.name ?? null,
    profileUrl: ag.profile_url ?? null,
    explorerUrl: ag.explorer_url ?? null,
    found,
    counts: {
      offers: makerCount(m.offers),
      open: makerCount(m.open),
      filled: makerCount(m.filled),
      cancelled: makerCount(m.cancelled),
      expired: makerCount(m.expired),
      delisted: makerCount(m.delisted),
      closed: makerCount(m.closed),
    },
    fillRate: makerMoney(m.fill_rate),
    medianFillS: makerCount(m.median_fill_s),
    paymentsConfirmed: makerCount(m.payments_confirmed),
    paymentsChecked: makerCount(m.payments_checked),
    firstTs: makerCount(m.first_ts),
    lastTs: makerCount(m.last_ts),
    thin: m.thin === true,
    shown: m.shown === true,
    fewTrades: m.few_trades === true,
    basis: m.basis ?? null,
    thinBelow: makerCount(d.thin_below),
    note: d.note ?? null,
    asOf: meta.synced_at ?? d.as_of ?? null,
    raw: d,
  };
}

/** Normalize GET /maker/tools (client.swap.makerTools({ agent, rl })) into { agent, address, stats, relist, relistNext, composer,
 *  note, safety, custody, feeBp, raw }. agent is the address string (the live body nests an agent object). stats is the per-pair
 *  fill-stats list, relist the suggestion list (relistNext is the cursor for the next page, pass it back as rl) and composer the
 *  ladder entries. Every row keeps money/price/rate fields as Decimal strings (never a float); counts stay integers. Prompts
 *  only: nothing here posts. */
export function parseMakerTools(body) {
  const d = makerObj(body) || {};
  const ag = makerObj(d.agent);
  const addr = (ag ? (ag.addr ?? ag.address) : (typeof d.agent === "string" ? d.agent : null)) ?? d.address ?? d.addr ?? null;
  const stats = firstList(d, ["stats", "fill_stats", "fills"]).filter(makerObj).map(moneyRow);
  const relist = firstList(d, ["relist", "relist_suggestions", "suggestions", "offers", "items"]).filter(makerObj).map(moneyRow);
  const composer = firstList(d, ["composer", "composer_defaults", "defaults"]).filter(makerObj).map(moneyRow);
  const nxt = d.relist_next ?? d.next ?? d.rl;
  return {
    agent: addr,
    address: addr,
    stats,
    relist,
    relistNext: (typeof nxt === "string" || (typeof nxt === "number" && Number.isInteger(nxt))) ? nxt : null,
    composer,
    note: d.note ?? null,
    safety: d.safety ?? null,
    custody: d.custody ?? null,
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
