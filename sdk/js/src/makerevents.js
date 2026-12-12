// Maker fill and expiry events (SDK S6, part 2): read a maker's own listing events, as data. Pure and read-only: nothing here
// signs, holds a key, reads or pays. Browser safe: no node: imports. The parser normalizes a body the caller already fetched; the
// request helper only names the method, path and query so the caller runs it with their OWN authenticated orders session.
// POASwap serves these behind POASWAP_MAKER_EVENTS (off by default: the routes 404 and stay out of openapi.json), so a NotFound
// means the feature is off on that host. The maker signs in with the existing orders session (poaswap-orders-auth-v1) and then
// polls GET /api/v1/maker/events?since=<cursor> or opens the SSE stream GET /api/v1/maker/events/stream (frames snapshot, event,
// ping). This module never opens either; it shapes the request and reads the reply.
//   const req = makerEventsRequest({ since: 0 });        // { method, path, query } for the caller's authed transport
//   const parsed = parseMakerEvents(body);               // { events, cursor, leadS, eventTypes, raw }
//   parsed.events.map((e) => e.event);                   // listing_partial, listing_filled, listing_expiring, ...
//   const since = nextCursor(parsed, since);             // pass this back next time so each event is read once
// Each event carries only the public offer id and terms, never a key or token. Money (the listing poa and want amount) stays a
// string; ids, timestamps and the cursor are numbers. The server shape is verified against POASwap WS6 (poaswap#207); the parser
// is still defensive so a field rename never raises. The orders sign-in envelope (POASwap 12) and the maker management writes
// (POASwap 4) are the remaining S6 pieces, not in this file.

/** The maker event names POASwap emits, in the order a listing moves through them. */
export const MAKER_EVENT_TYPES = Object.freeze(["listing_partial", "listing_filled", "listing_expiring", "listing_expired", "relist_ready"]);
/** The events that mean the listing itself is done (no more fills possible). relist_ready is a draft hint, not a terminal state. */
export const MAKER_EVENT_TERMINAL = Object.freeze(["listing_filled", "listing_expired"]);
/** The poll path (after the /api/v1 base). Behind POASWAP_MAKER_EVENTS: a NotFound from the host means the feature is off. */
export const MAKER_EVENTS_PATH = "/maker/events";
/** The SSE stream path (frames snapshot, event, ping). Same flag and session as the poll path. */
export const MAKER_EVENTS_STREAM_PATH = "/maker/events/stream";

function asInt(v, dflt = null) {
  if (typeof v === "boolean" || v === null || v === undefined) return dflt;
  const n = Number(v);
  return Number.isInteger(n) ? n : (Number.isFinite(n) ? Math.trunc(n) : dflt);
}

// A string field kept as a string (money, addresses, ids), or null. A number the server sent passes through as its string form,
// never a float cast, so a poa or amount stays exact as text.
function asStr(v) {
  if (typeof v === "boolean" || v === null || v === undefined) return null;
  if (typeof v === "string") return v;
  if (typeof v === "number" && Number.isInteger(v)) return String(v);
  return null;
}

/** True when name is one of the POASwap maker event types. */
export function isMakerEvent(name) {
  return MAKER_EVENT_TYPES.includes(name);
}

/** True when the event means the listing is done (listing_filled or listing_expired). relist_ready is a draft hint, not terminal. */
export function isListingTerminal(name) {
  return MAKER_EVENT_TERMINAL.includes(name);
}

/** The request for a maker to read their own events: method, path (after the /api/v1 base) and query. Pure: it opens nothing. Run
 *  it with YOUR authenticated orders session (the SDK holds no key and no session). The route is behind POASWAP_MAKER_EVENTS, so a
 *  NotFound means the feature is off on that host. stream true names the SSE path instead (frames snapshot, event, ping). */
export function makerEventsRequest(opts = {}) {
  const { since = 0, stream = false } = opts;
  if (stream) return { method: "GET", path: MAKER_EVENTS_STREAM_PATH, query: {} };
  return { method: "GET", path: MAKER_EVENTS_PATH, query: { since: asInt(since, 0) || 0 } };
}

// The public want terms of a listing: chain, asset, amount (string), to. Defensive; no key or token is ever in here.
function parseWant(w) {
  const d = w && typeof w === "object" && !Array.isArray(w) ? w : {};
  return {
    chain: d.chain ?? null,
    asset: d.asset ?? null,
    amount: asStr(d.amount ?? d.want),
    to: d.to ?? d.pay_to ?? null,
  };
}

/** Normalize one event into { id, event, offer, ts, at, listing:{ poa, want:{chain,asset,amount,to}, expiresTs }, relist? }.
 *  Defensive: unknown fields are dropped and a missing field is null, so a field rename never throws. poa and want.amount stay
 *  strings; id, ts and expiresTs are numbers. relist is present only on relist_ready. */
export function parseMakerEvent(e) {
  const d = e && typeof e === "object" && !Array.isArray(e) ? e : {};
  const lst = d.listing && typeof d.listing === "object" && !Array.isArray(d.listing) ? d.listing : {};
  const out = {
    id: asInt(d.id),
    event: d.event ?? null,
    offer: d.offer ?? d.offer_id ?? null,
    ts: asInt(d.ts),
    at: d.at ?? null,
    listing: {
      poa: asStr(lst.poa),
      want: parseWant(lst.want),
      expiresTs: asInt(lst.expires_ts),
    },
  };
  if (d.event === "relist_ready" && d.relist && typeof d.relist === "object") {
    out.relist = { poa: asStr(d.relist.poa), want: parseWant(d.relist.want), note: d.relist.note ?? null };
  }
  return out;
}

/** Normalize a maker events body into { events, cursor, leadS, eventTypes, raw }. Reads the same shape from a poll reply and from
 *  an SSE snapshot or event frame's data (both carry events + cursor); a ping frame (no events) yields an empty list and keeps the
 *  cursor. Defensive: the event list is read from the first of events, items or data, each event is normalized, and a bad body
 *  gives an empty, safe result rather than throwing. */
export function parseMakerEvents(body) {
  const d = body && typeof body === "object" && !Array.isArray(body) ? body : {};
  let rows = null;
  if (Array.isArray(body)) rows = body;
  else for (const k of ["events", "items", "data"]) if (Array.isArray(d[k])) { rows = d[k]; break; }
  const events = (rows || []).filter((r) => r && typeof r === "object" && !Array.isArray(r)).map(parseMakerEvent);
  let cursor = asInt(d.cursor);
  if (cursor === null) {
    const ids = events.map((e) => e.id).filter((x) => x !== null);
    cursor = ids.length ? Math.max(...ids) : 0;
  }
  const types = Array.isArray(d.event_types) ? d.event_types.filter((t) => typeof t === "string") : [...MAKER_EVENT_TYPES];
  return { events, cursor, leadS: asInt(d.lead_s), eventTypes: types, raw: d };
}

/** The cursor to pass back as since on the next read, so each event is read exactly once. Falls back to the given value (the last
 *  since) when a body carried no cursor and no events. */
export function nextCursor(parsed, fallback = 0) {
  if (parsed && typeof parsed === "object") {
    const c = asInt(parsed.cursor);
    if (c !== null) return c;
  }
  return asInt(fallback, 0) || 0;
}
