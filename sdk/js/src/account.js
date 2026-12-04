// Keyless live account view: GET /api/account/<addr> (minepoa go.md, Dec 4 2026).
// Read only. Nothing here signs, holds a key or sends payment. Browser safe: no node: imports.

export const ACCOUNT_PATH = "/api/account/";
export const ADDR_RE = /^poa1[1-9A-HJ-NP-Za-km-z]{20,60}$/;

const LOCKED_NOTE = "locked is still-vesting emission rewards, not swap escrow. Open-offer escrow is already excluded from balance. A locked value of 0 does not mean no escrow (F53).";

function numText(v) {
  if (v == null || v === "") return null;
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim()) {
    const n = Number(v.replace(/,/g, ""));
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

function intOrNull(v) {
  if (v == null || v === "") return null;
  if (typeof v === "boolean") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

/**
 * Normalize a GET /api/account/<addr> body. locked is vesting, never escrow (F53: locked can read 0 while POA is in swap escrow).
 * stale is true for source "edge-stale" or a stale flag; do not size a send from a stale copy, and nextNonce may be null.
 * Unknown addresses return zeros and nextNonce 1.
 */
export function parseAccount(body, { addr } = {}) {
  const d = body && typeof body === "object" ? body : {};
  const address = typeof d.addr === "string" && d.addr ? d.addr : (addr || null);
  const source = typeof d.source === "string" && d.source ? d.source : (d.as_of === "live" ? "live" : null);
  const stale = d.stale === true || source === "edge-stale";
  const warming = d.warming === true;
  const asOf = d.as_of && typeof d.as_of === "object" ? {
    height: intOrNull(d.as_of.height),
    tailTs: intOrNull(d.as_of.tail_ts ?? d.as_of.tailTs),
    pushSeq: intOrNull(d.as_of.push_seq ?? d.as_of.pushSeq),
    live: false,
  } : (d.as_of === "live" ? { height: null, tailTs: null, pushSeq: null, live: true } : null);
  const nextNonce = stale && (d.next_nonce == null || d.nextNonce == null) ? null : intOrNull(d.next_nonce ?? d.nextNonce);
  return {
    addr: address,
    balance: numText(d.balance),
    spendable: numText(d.spendable),
    locked: numText(d.locked),
    nextNonce,
    epoch: intOrNull(d.epoch),
    asOf,
    source,
    stale,
    warming,
    lockedIsVesting: true,
    lockedIsNotEscrow: true,
    sizeSendFrom: !stale && !warming && nextNonce != null,
    note: LOCKED_NOTE,
    raw: d,
  };
}

/**
 * account(minepoa, addr): GET /api/account/<addr> (keyless) and return parseAccount.
 * Throws TypeError on a bad address. HTTP errors propagate. Failover follows minepoa.read.
 */
export async function account(minepoa, addr, opts = {}) {
  const a = String(addr || "").trim();
  if (!ADDR_RE.test(a)) throw new TypeError("address must be a poa1 address");
  const read = minepoa && typeof minepoa.read === "function" ? minepoa.read.bind(minepoa)
    : minepoa && typeof minepoa.request === "function" ? (path, o) => minepoa.request("GET", path, o) : null;
  if (!read) throw new TypeError("minepoa client is required");
  const body = await read(ACCOUNT_PATH + encodeURIComponent(a), opts);
  return parseAccount(body, { addr: a });
}
