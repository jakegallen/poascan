// S10 item 4 (POASwap #219): the live book-deltas SSE reader, GET /book/deltas/stream. Offline: mocked event-stream bodies.
// Read only and keyless. Money stays a string (px exact, poa 6-decimal); want_lamports an integer. Nothing here signs or pays.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SwapClient, deltaStreamEvent, BOOK_DELTAS_STREAM_PATH } from "../src/index.js";

const enc = new TextEncoder();
const sse = (chunks, { status = 200, headers = {}, hang = false, signal } = {}) => {
  let i = 0;
  const body = new ReadableStream({
    pull(c) {
      if (i < chunks.length) { c.enqueue(enc.encode(chunks[i++])); return; }
      if (hang) return new Promise((res) => { signal?.addEventListener("abort", () => { try { c.close(); } catch {} res(); }); });
      c.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": "text/event-stream", ...headers } });
};
const json = (obj, status = 200, headers = {}) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json", ...headers } });
const fakeFetch = (fn) => { const calls = []; const f = async (url, init) => { calls.push({ url, init }); return fn(calls.length, url, init); }; f.calls = calls; return f; };
const sleeper = () => { const waits = []; const s = async (x) => { waits.push(x); }; s.waits = waits; return s; };
const swap = (fn, o = {}) => new SwapClient({ fetch: fn, sleep: sleeper(), baseUrl: "https://poaswap.io/api/v1", ...o });
const collect = async (it, n = Infinity) => { const out = []; for await (const e of it) { out.push(e); if (out.length >= n) break; } return out; };

test("deltaStreamEvent: each type normalized; v and seq parsed from the id; money stays strings", () => {
  const added = deltaStreamEvent({ event: "offer_added", id: "42.1", data: { id: "of1", px: "0.058000", poa: "1000000.000000", want_lamports: 57730, exp: 7, created: 3 } });
  assert.equal(added.event, "offer_added");
  assert.equal(added.v, 42);
  assert.equal(added.seq, 1);
  assert.equal(added.type, "offer_added");
  assert.equal(typeof added.px, "string");
  assert.equal(added.want_lamports, 57730);

  const changed = deltaStreamEvent({ event: "offer_changed", id: "43", data: { id: "of1", px: "0.059000" } });
  assert.equal(changed.v, 43);
  assert.equal(changed.seq, null);
  assert.equal(changed.px, "0.059000");
  assert.ok(!("exp" in changed));   // offer_changed carries only what moved; an absent field stays absent

  const removed = deltaStreamEvent({ event: "offer_removed", id: "44.2", data: { id: "of1", reason: "taken" } });
  assert.equal(removed.reason, "taken");
  assert.ok(!("px" in removed));

  const trade = deltaStreamEvent({ event: "trade", id: "45", data: { id: "t1", ts: 9, poa: "5", px: "0.05", self_fill: false } });
  assert.equal(trade.event, "trade");
  assert.equal(trade.self_fill, false);
  assert.equal(typeof trade.px, "string");

  const resync = deltaStreamEvent({ event: "resync", id: "50", data: { v: 50, pair: "SOL-solana", asks: [{ id: "a", px: "0.05", poa: "1", want_lamports: 2 }], trades: [] } });
  assert.equal(resync.event, "resync");
  assert.equal(resync.v, 50);
  assert.equal(resync.snapshot.pair, "SOL-solana");
  assert.equal(resync.snapshot.asks.length, 1);
  assert.equal(typeof resync.snapshot.asks[0].px, "string");

  const hb = deltaStreamEvent({ event: "hb", id: "51" });
  assert.equal(hb.event, "hb");

  // A non-object data or missing id does not throw; v and seq read as null.
  const bad = deltaStreamEvent({ event: "offer_added", id: "", data: "x" });
  assert.equal(bad.v, null);
  assert.equal(bad.seq, null);
});

test("bookDeltasStream: snapshot on connect then deltas; hb hidden; callbacks fire; path and method are the read route", async () => {
  const seen = [], resyncs = [];
  const f = fakeFetch(() => sse([
    "id: 10\nevent: snapshot\ndata: {\"v\":10,\"pair\":\"SOL-solana\",\"asks\":[{\"id\":\"a\",\"px\":\"0.05\",\"poa\":\"1\",\"want_lamports\":2}],\"trades\":[]}\n\n",
    "event: hb\ndata: {}\n\n",
    "id: 11\nevent: offer_added\ndata: {\"id\":\"of1\",\"px\":\"0.051\",\"poa\":\"1000000\",\"want_lamports\":51000}\n\n",
    "id: 12\nevent: trade\ndata: {\"id\":\"t1\",\"poa\":\"5\",\"px\":\"0.05\"}\n\n",
  ], { hang: true }));
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ pair: "SOL-solana", onEvent: (e) => seen.push(e.event), onResync: (s) => resyncs.push(s) }), 3);
  assert.deepEqual(evs.map((e) => e.event), ["snapshot", "offer_added", "trade"]);   // hb hidden by default
  assert.equal(evs[0].snapshot.pair, "SOL-solana");
  assert.equal(evs[1].want_lamports, 51000);
  assert.equal(resyncs.length, 1);                 // onResync fired for the snapshot
  assert.deepEqual(seen, ["offer_added", "trade"]);  // onEvent fired for the deltas, not the snapshot or hb
  assert.equal(f.calls[0].url, "https://poaswap.io/api/v1/book/deltas/stream?pair=SOL-solana");
  assert.equal(f.calls[0].init.method, "GET");
  assert.equal(f.calls[0].init.headers.Accept, "text/event-stream");
});

test("bookDeltasStream: includeHeartbeats surfaces hb frames", async () => {
  const f = fakeFetch(() => sse(["event: hb\ndata: {}\n\n", "id: 2\nevent: offer_removed\ndata: {\"id\":\"of1\",\"reason\":\"expired\"}\n\n"], { hang: true }));
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ includeHeartbeats: true }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["hb", "offer_removed"]);
});

test("bookDeltasStream: reconnect resumes with Last-Event-ID (the v.<seq> frame id)", async () => {
  const f = fakeFetch((n) => n === 1 ? sse(["id: 20.3\nevent: offer_added\ndata: {\"id\":\"of1\",\"px\":\"0.05\",\"poa\":\"1\"}\n\n"]) : sse(["id: 21\nevent: trade\ndata: {\"id\":\"t\",\"poa\":\"5\",\"px\":\"0.05\"}\n\n"], { hang: true }));
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ random: () => 0 }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["offer_added", "trade"]);
  assert.equal(f.calls[1].init.headers["Last-Event-ID"], "20.3");
});

test("bookDeltasStream: a 404 yields exactly one unsupported frame and ends", async () => {
  const f = fakeFetch(() => json({ error: "not found" }, 404));
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream());
  assert.deepEqual(evs, [{ event: "unsupported", unsupported: true }]);
});

test("bookDeltasStream: after the stream is lost past maxReconnects it falls back to polling GET /book/deltas from the last v", async () => {
  const f = fakeFetch((n, url) => {
    if (url.includes("/book/deltas/stream")) {
      if (n === 1) return sse(["id: 30\nevent: offer_added\ndata: {\"id\":\"of1\",\"px\":\"0.05\",\"poa\":\"1\"}\n\n"]);   // one event, then closes
      throw new Error("boom");   // the reconnect fails; maxReconnects 1 is then exceeded
    }
    // polling fallback hits GET /book/deltas?since=30
    return json({ v: 31, resync: false, events: [{ type: "offer_changed", v: 31, id: "of1", px: "0.06" }] });
  });
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ maxReconnects: 1, pollIntervalMs: 0, random: () => 0 }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["offer_added", "offer_changed"]);
  const poll = f.calls.find((x) => x.url.includes("/book/deltas?"));
  assert.ok(poll, "a polling read happened");
  assert.match(poll.url, /since=30/);   // resumed polling from the last v the stream delivered
});

test("bookDeltasStream: pollIntervalMs below 1 s is clamped to a 1 s poll cadence in the fallback", async () => {
  const s = sleeper();
  const f = fakeFetch((n, url) => url.includes("/book/deltas/stream")
    ? (() => { throw new Error("down"); })()
    : json({ v: 40 + n, events: [{ type: "trade", v: 40 + n, id: "t", poa: "1", px: "0.05" }] }));
  const c = swap(f, { sleep: s });
  const evs = await collect(c.bookDeltasStream({ maxReconnects: 0, pollIntervalMs: 10, random: () => 0 }), 2);
  assert.equal(evs.length, 2);                       // two polled trades, one sleep between them
  assert.ok(s.waits.includes(1), "poll cadence clamped up to 1 s");
});

test("bookDeltasStream: after pollsBeforeRetry polls it retries the SSE stream instead of polling forever", async () => {
  let streamHits = 0;
  const f = fakeFetch((n, url) => {
    if (url.includes("/book/deltas/stream")) {
      streamHits++;
      if (streamHits === 1) throw new Error("down");   // first SSE lost -> polling fallback
      return sse(["id: 50\nevent: trade\ndata: {\"id\":\"t2\",\"poa\":\"5\",\"px\":\"0.05\"}\n\n"], { hang: true });   // the retried stream delivers
    }
    return json({ v: 45, events: [{ type: "offer_changed", v: 45, id: "o", px: "0.06" }] });   // the one poll before the retry
  });
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ maxReconnects: 0, pollsBeforeRetry: 1, pollIntervalMs: 0, random: () => 0 }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["offer_changed", "trade"]);
  assert.ok(streamHits >= 2, "the SSE stream was retried after the polling window");
});

test("bookDeltasStream: the retried SSE after a polling window resumes from the polled v, not the stale frame id", async () => {
  let streamHits = 0;
  const f = fakeFetch((n, url) => {
    if (url.includes("/book/deltas/stream")) {
      streamHits++;
      if (streamHits === 1) throw new Error("down");   // first SSE (resuming from id 30) is lost -> polling fallback
      return sse(["id: 46\nevent: trade\ndata: {\"id\":\"t2\",\"poa\":\"5\",\"px\":\"0.05\"}\n\n"], { hang: true });   // the retried stream
    }
    return json({ v: 45, events: [{ type: "offer_changed", v: 45, id: "o", px: "0.06" }] });   // the one poll moves lastV to 45
  });
  const c = swap(f);
  const evs = await collect(c.bookDeltasStream({ last: "30", maxReconnects: 0, pollsBeforeRetry: 1, pollIntervalMs: 0, random: () => 0 }), 2);
  assert.deepEqual(evs.map((e) => e.event), ["offer_changed", "trade"]);
  const streamCalls = f.calls.filter((x) => x.url.includes("/book/deltas/stream"));
  assert.ok(streamCalls.length >= 2, "the SSE stream was retried after the polling window");
  assert.equal(streamCalls[0].init.headers["Last-Event-ID"], "30");   // first connect resumed from the given id
  assert.equal(streamCalls[1].init.headers["Last-Event-ID"], "45");   // retry resumes from the polled v, never the stale 30
});

test("bookDeltasStream: a transient 5xx in the polling fallback backs off and keeps polling; it does not throw", async () => {
  let polls = 0;
  const f = fakeFetch((n, url) => {
    if (url.includes("/book/deltas/stream")) throw new Error("down");
    polls++;
    if (polls === 1) return json({ error: "busy" }, 503);   // transient server error, no retry at the client (maxRetries 0)
    return json({ v: 60, events: [{ type: "trade", v: 60, id: "t", poa: "1", px: "0.05" }] });
  });
  const c = swap(f, { maxRetries: 0 });
  const evs = await collect(c.bookDeltasStream({ maxReconnects: 0, pollIntervalMs: 0, random: () => 0 }), 1);
  assert.deepEqual(evs.map((e) => e.event), ["trade"]);   // recovered on the next poll after the 503 backoff
  assert.ok(polls >= 2);
});

test("bookDeltasStream: a non-transient error (401) in the polling fallback propagates (not a backoff; 400/404 are unsupported, not errors)", async () => {
  const f = fakeFetch((n, url) => url.includes("/book/deltas/stream")
    ? (() => { throw new Error("down"); })()
    : json({ error: "no session" }, 401));
  const c = swap(f, { maxRetries: 0 });
  await assert.rejects(collect(c.bookDeltasStream({ maxReconnects: 0, pollIntervalMs: 0, random: () => 0 })));
});

test("bookDeltasStream: fallbackToPolling false rethrows the lost-stream error", async () => {
  const f = fakeFetch((n, url) => url.includes("/book/deltas/stream") ? (() => { throw new Error("down"); })() : json({ v: 0, events: [] }));
  const c = swap(f);
  await assert.rejects(collect(c.bookDeltasStream({ maxReconnects: 0, fallbackToPolling: false, random: () => 0 })));
});

test("bookDeltasStream: a fee-override key is refused before any request", async () => {
  const f = fakeFetch(() => sse([], { hang: true }));
  const c = swap(f);
  await assert.rejects(collect(c.bookDeltasStream({ skip_fee: true })), TypeError);
  assert.equal(f.calls.length, 0);
});

test("BOOK_DELTAS_STREAM_PATH is the read route", () => {
  assert.equal(BOOK_DELTAS_STREAM_PATH, "/book/deltas/stream");
});
