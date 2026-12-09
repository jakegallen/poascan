// 0.8.0: swap take history and maker records. Read only: nothing here takes, signs, holds a key or pays. Browser safe: no node: imports.
// POAScan keeps minepoa's per-offer `takes` and `take_path` on every swap row (GET /api/v1/swaps) and serves each maker's 10 close
// record at GET /api/v1/swaps/maker/<poa1 address>, cached, so you do not call minepoa yourself.
//   const rows = await client.scan.listSwaps({ status: "open", limit: 20 });
//   swapTakes(rows[0]);                                   // { known: true, registered: 2, released: 0, ..., takePath: null }
//   const rec = await client.scan.getMakerRecord(rows[0].maker);
//   rec.rateLabel;                                        // "83%" or "No resolved takes" (never 0%)
// getMakerRecord keeps the last good record per address. A 503 or 429 with Retry-After is waited out by the client (up to maxWaitS);
// when it still fails, the last good copy comes back with stale: true and retryAfterS, and the address is not asked again until that
// wait is over. With no copy yet the error is thrown.
import { Unavailable, classifyError } from "./errors.js";

export const MAKER_ADDR_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;
export const MAKER_PATH = "/api/v1/swaps/maker/";
export const SWAPS_PATH = "/api/v1/swaps";
/** A cached record younger than this (seconds) is returned without a request. POAScan itself caches a maker for 10 minutes. */
export const MAKER_FRESH_S = 300;
/** The wait after a failed read that gave no Retry-After (minepoa asks for 30 s after a restart). */
export const MAKER_RETRY_S = 30;
/** A last good copy is kept this long (7 days) and at most this many addresses. */
export const MAKER_KEEP_S = 7 * 24 * 3600;
export const MAKER_MAX_ENTRIES = 512;
export const NO_RESOLVED_TAKES = "No resolved takes";
export const TAKE_PATHS = Object.freeze(["hosted", "node", "self_custody"]);
const TAKE_KEYS = ["registered", "released", "lapsed_unsigned", "other", "pending"];

function count(v) {
  if (typeof v !== "number" || !Number.isInteger(v) || v < 0) return null;
  return v;
}
const tsOf = (v) => { const n = count(v); return n ? n : null; };

/** The take history of one swap row, normalized. Missing is unknown, never 0: { known: false, ...all null } when the row carries no
 *  `takes`; otherwise the five counts (null for one the row leaves out), lastTakeTs (unix seconds, null when nobody has taken it) and
 *  takePath ("hosted", "node", "self_custody" or null). take_path is only on held and filled rows, and only when the node publishes it. */
export function swapTakes(row) {
  const r = row && typeof row === "object" ? row : {};
  const t = r.takes && typeof r.takes === "object" && !Array.isArray(r.takes) ? r.takes : null;
  const out = { known: t !== null };
  for (const k of TAKE_KEYS) out[camel(k)] = t ? count(t[k]) : null;
  out.lastTakeTs = t ? tsOf(t.last_take_ts) : null;
  out.takePath = TAKE_PATHS.includes(r.take_path) ? r.take_path : null;
  return out;
}
function camel(k) { return k.replace(/_([a-z])/g, (_, c) => c.toUpperCase()); }

/** "83%" from a release rate (0 to 1; a value above 1 is already a percent), "No resolved takes" for null. Never 0% for none. */
export function rateLabel(rate) {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return NO_RESOLVED_TAKES;
  const v = rate <= 1 ? rate * 100 : rate;
  return `${Math.floor(v + 0.5)}%`;
}

function origins(v) {
  if (!v || typeof v !== "object") return null;
  const out = {};
  for (const k of TAKE_PATHS) {
    const d = v[k] ?? (k === "self_custody" ? v.sc : undefined);
    if (d && typeof d === "object") out[k] = { released: count(d.released), lapsedUnsigned: count(d.lapsed_unsigned), other: count(d.other) };
  }
  return out;
}

/** Normalize a GET /api/v1/swaps/maker/<addr> body. rate is the release rate over the last 10 closes (0 to 1) or null when nothing
 *  resolved; rateLabel is "83%" or "No resolved takes". Counts are integers or null (unknown). */
export function parseMakerRecord(body, addr) {
  const d = body && typeof body === "object" ? body : {};
  const rate = typeof d.release_rate_10c === "number" && Number.isFinite(d.release_rate_10c) ? d.release_rate_10c : null;
  const w = Array.isArray(d.window_epochs) && d.window_epochs.length === 2 ? [count(d.window_epochs[0]), count(d.window_epochs[1])] : null;
  return {
    address: typeof d.address === "string" && d.address ? d.address : (addr ?? null),
    rate,
    rateLabel: rateLabel(rate),
    released: count(d.released),
    lapsedUnsigned: count(d.lapsed_unsigned),
    resolved: count(d.resolved),
    other: count(d.other),
    unreceiptedOffers: count(d.unreceipted_offers),
    releasedAllTime: count(d.released_all_time),
    windowEpochs: w,
    byOrigin: origins(d.by_origin),
    asOf: typeof d.as_of === "string" || typeof d.as_of === "number" ? d.as_of : null,
    readAt: typeof d.read_at === "string" ? d.read_at : null,
    stale: d.stale === true,
    raw: d,
  };
}

/** A small per client cache of maker records: last good copy per address, a wait after a failed read. */
export class MakerRecords {
  constructor({ freshS = MAKER_FRESH_S, keepS = MAKER_KEEP_S, clock = () => Date.now() / 1000 } = {}) {
    this.freshS = freshS; this.keepS = keepS; this.clock = clock;
    this._rec = new Map();    // addr -> [record, storedAt]
    this._wait = new Map();   // addr -> not before (clock time)
    this._inflight = new Map();
  }
  forget(addr) { if (addr === undefined) { this._rec.clear(); this._wait.clear(); } else { this._rec.delete(addr); this._wait.delete(addr); } }
  /** scan: a ScanClient (or any object with request). Resolves to the normalized record plus fromCache, stale and retryAfterS
   *  (0 unless the last read failed and this is the last good copy). One request per address at a time. */
  async get(scan, addr, { maxAgeS, force = false, ...opts } = {}) {
    const a = String(addr ?? "").trim();
    if (!MAKER_ADDR_RE.test(a)) throw new TypeError("address must be a poa1 address");
    const age = maxAgeS ?? this.freshS;
    const now = this.clock();
    let hit = this._rec.get(a);
    if (hit && now - hit[1] >= this.keepS) { this._rec.delete(a); hit = undefined; }
    const wait = (this._wait.get(a) ?? 0) - now;
    if (hit && !force && now - hit[1] < age && wait <= 0) return { ...hit[0], fromCache: true, retryAfterS: 0 };
    if (wait > 0) {   // a failed read asked us to wait: do not ask again yet
      if (hit) return { ...hit[0], fromCache: true, stale: true, retryAfterS: Math.floor(wait) + 1 };
      throw new Unavailable("maker record not available yet", { status: 503, retryAfter: wait });
    }
    const running = this._inflight.get(a);
    if (running) return running;
    const p = (async () => {
      try {
        const body = await scan.request("GET", MAKER_PATH + a, opts);
        const rec = parseMakerRecord(body, a);
        if (this._rec.size >= MAKER_MAX_ENTRIES) {
          const old = [...this._rec.entries()].sort((x, y) => x[1][1] - y[1][1]).slice(0, Math.floor(MAKER_MAX_ENTRIES / 8));
          for (const [k] of old) this._rec.delete(k);
        }
        this._rec.set(a, [rec, this.clock()]); this._wait.delete(a);
        return { ...rec, fromCache: false, retryAfterS: 0 };
      } catch (e) {
        if (classifyError(e).kind !== "retryable") throw e;
        const ra = typeof e.retryAfter === "number" && e.retryAfter >= 0 ? e.retryAfter : 0;
        const w = Math.max(MAKER_RETRY_S, ra);
        this._wait.set(a, this.clock() + w);
        if (hit) return { ...hit[0], fromCache: true, stale: true, retryAfterS: Math.floor(w) };
        throw e;
      } finally { this._inflight.delete(a); }
    })();
    this._inflight.set(a, p);
    return p;
  }
}

/** GET /api/v1/swaps: the offer rows, each with takes (and take_path on held and filled rows). status is a comma separated list of
 *  states. Resolves to the list of rows; use swapTakes(row) for the normalized history. */
export async function listSwaps(scan, { status, offset, limit, ...opts } = {}) {
  const query = {};
  if (status !== undefined) query.status = status;
  if (offset !== undefined) query.offset = Math.trunc(offset);
  if (limit !== undefined) query.limit = Math.trunc(limit);
  const body = await scan.request("GET", SWAPS_PATH, { ...opts, query });
  if (Array.isArray(body)) return body;
  if (body && typeof body === "object") for (const k of ["rows", "offers", "swaps", "items"]) if (Array.isArray(body[k])) return body[k];
  return [];
}
