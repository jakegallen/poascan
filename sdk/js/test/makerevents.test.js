import { test } from "node:test";
import assert from "node:assert/strict";
import {
  makerEventsRequest, parseMakerEvents, parseMakerEvent, nextCursor, isMakerEvent, isListingTerminal,
  MAKER_EVENT_TYPES, MAKER_EVENT_TERMINAL, MAKER_EVENTS_PATH, MAKER_EVENTS_STREAM_PATH,
} from "../src/index.js";
import * as browser from "../src/index.browser.js";

// A poll reply as POASwap WS6 (poaswap#207) serves it.
const POLL_BODY = {
  events: [
    { id: 7, event: "listing_partial", offer: "ofr_a", ts: 1700000000, at: "2023-11-14T22:13:20Z",
      listing: { poa: "100.000000", want: { chain: "solana", asset: "SOL", amount: "0.5", to: "5xTo" }, expires_ts: 1700086400 } },
    { id: 8, event: "listing_filled", offer: "ofr_a", ts: 1700000100, at: "2023-11-14T22:15:00Z",
      listing: { poa: "100.000000", want: { chain: "solana", asset: "SOL", amount: "0.5", to: "5xTo" }, expires_ts: 1700086400 } },
    { id: 9, event: "relist_ready", offer: "ofr_b", ts: 1700000200, at: "2023-11-14T22:16:40Z",
      listing: { poa: "50.000000", want: { chain: "solana", asset: "SOL", amount: "0.25", to: "5xTo" }, expires_ts: 1700000000 },
      relist: { poa: "50.000000", want: { chain: "solana", asset: "SOL", amount: "0.25", to: "5xTo" }, note: "A relist draft is available." } },
  ],
  cursor: 9,
  lead_s: 3600,
  event_types: [...MAKER_EVENT_TYPES],
};

test("poll request shape", () => {
  assert.deepEqual(makerEventsRequest({ since: 9 }), { method: "GET", path: MAKER_EVENTS_PATH, query: { since: 9 } });
});

test("stream request shape", () => {
  assert.deepEqual(makerEventsRequest({ stream: true }), { method: "GET", path: MAKER_EVENTS_STREAM_PATH, query: {} });
});

test("since defaults and coerces", () => {
  assert.equal(makerEventsRequest().query.since, 0);
  assert.equal(makerEventsRequest({ since: "12" }).query.since, 12);
  assert.equal(makerEventsRequest({ since: true }).query.since, 0);
});

test("request is pure, no secret", () => {
  const req = makerEventsRequest({ since: 3 });
  assert.deepEqual(Object.keys(req).sort(), ["method", "path", "query"]);
});

test("parse poll body", () => {
  const p = parseMakerEvents(POLL_BODY);
  assert.deepEqual(p.events.map((e) => e.event), ["listing_partial", "listing_filled", "relist_ready"]);
  assert.equal(p.cursor, 9);
  assert.equal(p.leadS, 3600);
  assert.deepEqual(p.eventTypes, [...MAKER_EVENT_TYPES]);
});

test("money stays string, ids numbers", () => {
  const e = parseMakerEvent(POLL_BODY.events[0]);
  assert.equal(e.listing.poa, "100.000000");
  assert.equal(typeof e.listing.poa, "string");
  assert.equal(e.listing.want.amount, "0.5");
  assert.equal(typeof e.listing.want.amount, "string");
  assert.equal(e.id, 7);
  assert.equal(typeof e.id, "number");
  assert.equal(e.listing.expiresTs, 1700086400);
});

test("relist only on relist_ready", () => {
  assert.equal(parseMakerEvent(POLL_BODY.events[0]).relist, undefined);
  assert.equal(parseMakerEvent(POLL_BODY.events[2]).relist.note, "A relist draft is available.");
});

test("integer poa is stringified, never floated", () => {
  const e = parseMakerEvent({ id: 1, event: "listing_filled", offer: "o", listing: { poa: 100, want: { amount: 5 } } });
  assert.equal(e.listing.poa, "100");
  assert.equal(e.listing.want.amount, "5");
});

test("defensive on garbage", () => {
  for (const bad of [null, 42, "nope", [], { events: "nope" }]) {
    const p = parseMakerEvents(bad);
    assert.deepEqual(p.events, []);
    assert.equal(p.cursor, 0);
  }
});

test("cursor derived when absent", () => {
  const p = parseMakerEvents({ events: [{ id: 3, event: "listing_expiring" }, { id: 5, event: "listing_expired" }] });
  assert.equal(p.cursor, 5);
});

test("ping frame carries no events", () => {
  assert.deepEqual(parseMakerEvents({ v: 9 }).events, []);
});

test("isMakerEvent and terminal", () => {
  assert.equal(isMakerEvent("listing_filled"), true);
  assert.equal(isMakerEvent("nope"), false);
  assert.equal(isMakerEvent(null), false);
  assert.equal(isListingTerminal("listing_filled"), true);
  assert.equal(isListingTerminal("listing_expired"), true);
  assert.equal(isListingTerminal("relist_ready"), false);
  assert.deepEqual([...MAKER_EVENT_TERMINAL].sort(), ["listing_expired", "listing_filled"]);
});

test("nextCursor", () => {
  assert.equal(nextCursor(parseMakerEvents(POLL_BODY), 0), 9);
  assert.equal(nextCursor(parseMakerEvents({ v: 1 }), 4), 0);
  assert.equal(nextCursor("garbage", 4), 4);
});

test("browser entry exports the same helpers", () => {
  assert.equal(typeof browser.parseMakerEvents, "function");
  assert.equal(typeof browser.makerEventsRequest, "function");
  assert.equal(browser.MAKER_EVENTS_PATH, MAKER_EVENTS_PATH);
});
