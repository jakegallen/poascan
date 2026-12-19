// Read-only event streams (Server-Sent Events) and the fill watcher for POASwap. Browser safe: fetch and WebStreams only.
// Nothing here writes. It follows the client's 0.2.0 safety defaults: requests stay on the pinned host, redirects are refused,
// every message is size capped, a long Retry-After fails fast, and server text loses its links before it reaches an error.
import { alertEvents } from "./alerts.js";
import { fillConfirmed, stuckClock } from "./plan.js";
import { BY_STATUS, PoascanError, RedirectRefused, ResponseTooLarge, RetryAfterTooLong, NotFound, Unauthorized, cleanText } from "./errors.js";

export const DEFAULT_MAX_MESSAGE_BYTES = 1024 * 1024;
/** The public POASwap streams the SDK follows. Last-Event-ID is sent only on book (/stream) and agent (/agent/stream). */
export const STREAMS = { book: "/stream", fills: "/fills/stream", track: "/track/stream", agent: "/agent/stream" };
/** Streams that honor Last-Event-ID. /fills/stream and /track/stream have no id lines and send a fresh snapshot each connect. */
export const RESUME_STREAMS = new Set(["/stream", "/agent/stream", "/book/deltas/stream"]);

const rand = () => Math.random();
const abortError = (signal) => signal?.reason instanceof Error ? signal.reason : Object.assign(new Error("aborted"), { name: "AbortError" });

/** Sleep that ends early when the signal aborts. */
async function nap(client, seconds, signal) {
  if (signal?.aborted) throw abortError(signal);
  if (!signal) return client._sleep(seconds);
  let off;
  const aborted = new Promise((_, rej) => { const f = () => rej(abortError(signal)); signal.addEventListener("abort", f, { once: true }); off = () => signal.removeEventListener("abort", f); });
  try { await Promise.race([client._sleep(seconds), aborted]); } finally { off(); }
}

/** Parse "text/event-stream" bytes into { event, id, data, retry } objects. Throws ResponseTooLarge past maxMessageBytes for one message. */
export async function* parseSse(body, { maxMessageBytes = DEFAULT_MAX_MESSAGE_BYTES, idleMs = 0, onIdle, signal } = {}) {
  const reader = body.getReader(), dec = new TextDecoder();
  let buf = "", cur = { event: "", id: undefined, data: [], retry: undefined }, pending = 0;
  const tooLarge = () => new ResponseTooLarge(`one stream message is larger than maxMessageBytes (${maxMessageBytes})`);
  const flush = () => {
    const had = cur.data.length > 0 || !!cur.event;
    const ev = { event: cur.event || "message", id: cur.id, data: cur.data.join("\n"), retry: cur.retry };
    cur = { event: "", id: cur.id, data: [], retry: undefined }; pending = 0;
    return had ? ev : null;
  };
  const line = (l) => {
    if (l === "") return flush();
    pending += l.length + 1;
    if (pending > maxMessageBytes) throw tooLarge();
    if (l.startsWith(":")) {
      const c = l.slice(1).trim();
      if (/^hb\b/i.test(c) || /^heartbeat\b/i.test(c)) return { event: "hb", id: cur.id, data: c, retry: cur.retry, heartbeat: true };
      return null;
    }
    const i = l.indexOf(":");
    const f = i < 0 ? l : l.slice(0, i);
    let v = i < 0 ? "" : l.slice(i + 1);
    if (v.startsWith(" ")) v = v.slice(1);
    if (f === "event") cur.event = v;
    else if (f === "data") cur.data.push(v);
    else if (f === "id") { if (!v.includes("\0")) cur.id = v; }
    else if (f === "retry" && /^\d+$/.test(v)) cur.retry = Number(v);
    return null;
  };
  try {
    for (;;) {
      let timer, off, r;
      const racers = [reader.read()];
      if (idleMs > 0) racers.push(new Promise((res) => { timer = setTimeout(() => res({ idle: true }), idleMs); }));
      if (signal) racers.push(new Promise((_, rej) => { const f = () => rej(abortError(signal)); if (signal.aborted) f(); else { signal.addEventListener("abort", f, { once: true }); off = () => signal.removeEventListener("abort", f); } }));
      try { r = racers.length === 1 ? await racers[0] : await Promise.race(racers); } finally { clearTimeout(timer); off?.(); }
      if (r.idle) { onIdle?.(); return; }
      if (r.done) break;
      buf += dec.decode(r.value, { stream: true });
      let m;
      while ((m = /\r\n|\n|\r/.exec(buf))) {
        const l = buf.slice(0, m.index);
        buf = buf.slice(m.index + m[0].length);
        const ev = line(l);
        if (ev) yield ev;
      }
      if (pending + buf.length > maxMessageBytes) throw tooLarge();
    }
  } finally { try { await reader.cancel(); } catch {} }
}

function parseData(s) { try { return JSON.parse(s); } catch { return s; } }

/**
 * for await (const ev of client.swap.stream("fills", { pair: "SOL-solana" })) ...
 * Yields { event, id, data } (data parsed as JSON when it is). Reconnects on its own with exponential backoff and jitter, up to
 * maxBackoffMs, and sends Last-Event-ID on a reconnect for /stream and /agent/stream only. Stops when the signal aborts or the loop calls break.
 * Options: signal, query, headers, lastEventId, baseBackoffMs (1000), maxBackoffMs (30000), maxReconnects (Infinity, in a row without a message),
 *   idleTimeoutMs (60000: reconnect when nothing, not even a heartbeat, arrives), maxMessageBytes (1 MiB), includeHeartbeats (false),
 *   stopOnEnd (true: stop after an "end" event), random, onReconnect({ attempt, delayMs, reason }).
 */
export async function* sseStream(client, path, opts = {}) {
  const { signal, query = {}, headers: extraHeaders = {}, baseBackoffMs = 1000, maxBackoffMs = 30000, maxReconnects = Infinity, idleTimeoutMs = 60000,
    maxMessageBytes = DEFAULT_MAX_MESSAGE_BYTES, includeHeartbeats = false, stopOnEnd = true, random = rand, onReconnect, stopWhen } = opts;
  const resume = opts.resume !== undefined ? opts.resume : RESUME_STREAMS.has(path);
  let lastId = resume ? opts.lastEventId : undefined, serverRetry = null, fails = 0;
  const ctl = new AbortController();
  const onAbort = () => ctl.abort(signal.reason);
  if (signal) { if (signal.aborted) throw abortError(signal); signal.addEventListener("abort", onAbort, { once: true }); }
  const q = new URLSearchParams();
  const bad = Object.keys(query).filter((k) => /^(token|secret|key|api_key|apikey|password|private_key|privkey|mnemonic|seed|authorization)$/i.test(k));
  if (bad.length) throw new TypeError(`${bad.join(", ")} never goes in a URL`);
  for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null) q.append(k, String(v));
  const url = client.baseUrl + path + (q.toString() ? "?" + q : "");
  client._pin(url);
  try {
    for (;;) {
      if (ctl.signal.aborted) throw abortError(ctl.signal);
      let reason = "closed", waitS = null;
      // Only Accept, plus Authorization and Last-Event-ID where a stream needs them: POASwap's CORS preflight allows exactly those, so a browser can connect.
      const hd = { Accept: "text/event-stream", ...extraHeaders };
      if (typeof window === "undefined") hd["User-Agent"] = client.userAgent;
      if (resume && lastId !== undefined && lastId !== null && lastId !== "") hd["Last-Event-ID"] = lastId;
      let res;
      const conn = new AbortController();
      const stop = () => conn.abort(ctl.signal.reason);
      ctl.signal.addEventListener("abort", stop, { once: true });
      const connTimer = setTimeout(() => conn.abort(new Error("connect timeout")), client.timeoutMs);
      try {
        res = await client._fetch(url, { method: "GET", headers: hd, redirect: "error", signal: conn.signal });
      } catch (e) {
        clearTimeout(connTimer);
        if (ctl.signal.aborted) throw abortError(ctl.signal);
        const why = `${e?.message || ""} ${e?.cause?.message || ""}`;
        if (/redirect/i.test(why)) throw new RedirectRefused("the server answered with a redirect; redirects are refused");
        reason = "network error";
      }
      clearTimeout(connTimer);
      if (res) {
        if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400)) { try { await res.body?.cancel?.(); } catch {} throw new RedirectRefused("the server answered with a redirect; redirects are refused", { status: res.status }); }
        if (!res.ok) {
          let text = "";
          try { text = (await res.text()).slice(0, 2000); } catch {}
          let d; try { d = JSON.parse(text); } catch { d = { error: text.slice(0, 300) }; }
          if (!d || typeof d !== "object") d = { error: String(d) };
          const ra = Number(res.headers?.get?.("Retry-After") ?? d.retry_after_s);
          if (res.status === 429 || res.status === 503 || res.status >= 500) {
            if (Number.isFinite(ra) && ra > client.maxWaitS) throw new RetryAfterTooLong(`the server asked to wait ${ra}s, more than maxWaitS (${client.maxWaitS}s)`, { status: res.status, retryAfter: ra, body: d });
            reason = `HTTP ${res.status}`; waitS = Number.isFinite(ra) ? ra : null;
          } else {
            const Cls = BY_STATUS[res.status] || PoascanError;
            throw new Cls(typeof d.error === "string" && d.error ? d.error : `HTTP ${res.status}`, { status: res.status, code: d.code ?? null, body: d });
          }
        } else {
          const ct = String(res.headers?.get?.("Content-Type") || "");
          if (!/text\/event-stream/i.test(ct)) { try { await res.body?.cancel?.(); } catch {} throw new PoascanError(`expected an event stream, got ${cleanText(ct, 60) || "no content type"}`, { status: res.status }); }
          if (!res.body?.getReader) throw new PoascanError("this fetch cannot stream a response body");
          let sawEvent = false, ended = false;
          try {
            for await (const ev of parseSse(res.body, { maxMessageBytes, signal: ctl.signal, idleMs: idleTimeoutMs, onIdle: () => { reason = "idle"; } })) {
              if (resume && ev.id !== undefined) lastId = ev.id;
              if (ev.retry !== undefined) serverRetry = ev.retry;
              if (!sawEvent) { sawEvent = true; fails = 0; }
              const out = { event: ev.event, id: ev.id, data: parseData(ev.data) };
              if (ev.event === "hb" && !includeHeartbeats) continue;
              yield out;
              if (stopOnEnd && ev.event === "end") { ended = true; break; }
              if (stopWhen && stopWhen(out)) { ended = true; break; }
            }
          } catch (e) {
            if (ctl.signal.aborted) throw abortError(ctl.signal);
            if (e instanceof PoascanError) throw e;
            reason = "network error";
          }
          if (ended) return;
          if (ctl.signal.aborted) throw abortError(ctl.signal);
          if (reason === "closed") reason = "closed by the server";
        }
      }
      ctl.signal.removeEventListener("abort", stop);
      fails++;
      if (fails > maxReconnects) throw new PoascanError(`stream lost (${reason}) and maxReconnects (${maxReconnects}) was reached`);
      const base = serverRetry !== null ? Math.min(maxBackoffMs, serverRetry) : baseBackoffMs;
      const cap = Math.min(maxBackoffMs, base * 2 ** (fails - 1));
      const delayMs = Math.max(0, Math.round(cap / 2 + random() * cap / 2));   // half fixed, half jitter
      const wait = waitS !== null ? Math.max(delayMs, waitS * 1000) : delayMs;
      onReconnect?.({ attempt: fails, delayMs: wait, reason });
      await nap(client, wait / 1000, ctl.signal);
    }
  } finally {
    if (signal) signal.removeEventListener("abort", onAbort);
    ctl.abort(new Error("stream closed"));
  }
}

const FAILED = new Set(["cancelled", "canceled", "delisted", "failed", "rejected", "refunded"]);
const isExpired = (x) => /^expired/.test(x);   // expired, expired_locked, expired_unlisted
const isHex64 = (s) => /^[0-9a-f]{64}$/i.test(String(s));

/** Where a reply keeps payout: top-level (status or a track stage event), watch.payout, or take/payment.payout. */
function payoutOf(r) {
  if (!r || typeof r !== "object") return null;
  for (const c of [r.payout, r.watch?.payout, r.data?.payout, r.take?.payout, r.payment?.payout, r.watch?.payment?.payout]) if (c && typeof c === "object") return c;
  return null;
}

/** Classify one /watch (or /status) reply. Done only when the offer is filled and payout.state is exactly "verified".
 *  Unknown, missing or any other payout state is not done. An offer that ran out unfilled is its own outcome, "expired", not "failed":
 *  it can still be filled late (expired_locked), so the watcher keeps looking for a short window. */
export function judgeFill(reply) {
  const w = reply?.watch && typeof reply.watch === "object" ? reply.watch : reply || {};
  const stage = String(w.stage ?? w.state ?? "").toLowerCase(), status = String(w.status ?? "").toLowerCase();
  const payout = payoutOf(reply);
  const payoutState = typeof payout?.state === "string" ? payout.state : null;
  const claimed = w.filled === true || stage === "filled" || status === "released" || status === "filled" || stage === "fill_pending";
  const confirmed = fillConfirmed(reply) || fillConfirmed(w) || (claimed && payoutState === "verified");
  const filled = claimed || confirmed;
  const outStage = (claimed && !confirmed) ? "fill_pending" : (stage || status);
  const expired = !claimed && !confirmed && (isExpired(stage) || isExpired(status));
  if (expired) return { outcome: "expired", done: false, payoutState, filled, stage: outStage };
  const failed = !claimed && !confirmed && (FAILED.has(stage) || FAILED.has(status));
  if (failed) return { outcome: "failed", done: false, payoutState, filled, stage: outStage };
  if (filled && payoutState === "verified") return { outcome: "verified", done: true, payoutState, filled, stage: outStage || "filled" };
  return { outcome: "waiting", done: false, payoutState, filled, stage: outStage };
}

export class FillTimeout extends PoascanError {
  constructor(message, result) { super(message); this.result = result; }
}

/**
 * Follow one offer (64-hex id) until it is verified, failed or the timeout passes. Read only: GET /track/stream and GET /watch/{id}.
 * Returns { done, outcome: "verified" | "failed" | "expired" | "timeout", reason, id, stage, filled, payoutState, reply, elapsedMs }.
 * "expired" is an offer that ran out unfilled and stayed so for expiryGraceMs (120000); a fill inside that window still counts. "failed" is
 * cancelled, delisted, rejected or refunded. onStage({ stage, status, filled, payoutState, outcome, source, at, elapsedMs }) is called on each change.
 * done is true only for "verified" (filled and payout.state "verified"). A filled offer whose payout is "unknown" keeps waiting
 * until the timeout, then returns done false. Options: timeoutMs (600000), useStream (true; falls back to polling), minIntervalS (3),
 * waitS (20, the long-poll window), maxBackoffS (60), throwOnTimeout (false), signal, now, random.
 * Polling sends at most one request every minIntervalS seconds, longer after errors.
 */
export async function watchFill(client, id, opts = {}) {
  if (!isHex64(id)) throw new TypeError("id must be a 64-hex offer id");
  const { timeoutMs = 600000, useStream = true, minIntervalS = 3, waitS = 20, maxBackoffS = 60, throwOnTimeout = false, signal,
    now = Date.now, random = rand, expiryGraceMs = 120000, onStage, alerts, stuckAfterMs = 20 * 60 * 1000, onStuck, onAwaitingAttestation } = opts;
  const minS = Math.max(1, Number(minIntervalS) || 3);
  const t0 = now(), deadline = t0 + timeoutMs;
  const ctl = new AbortController();
  const onAbort = () => ctl.abort(signal.reason);
  if (signal) { if (signal.aborted) throw abortError(signal); signal.addEventListener("abort", onAbort, { once: true }); }
  let last = null, since, lastStart = -Infinity, errs = 0, expiredAt = null, lastNote = null;
  const fwd = (which) => (ev) => { try { which?.({ ...ev, offer: id }); } catch {} };
  const watch = stuckClock({ stuckAfterMs, onStuck: fwd(onStuck), onAwaitingAttestation: fwd(onAwaitingAttestation), now });
  const left = () => deadline - now();
  const result = (outcome, reason) => {
    const j = last ? judgeFill(last) : { stage: null, filled: false, payoutState: null };
    return { done: outcome === "verified", outcome, reason, id, stage: j.stage || null, filled: !!j.filled, payoutState: j.payoutState ?? null, reply: last, elapsedMs: now() - t0 };
  };
  // One callback per change, with a timestamp. A throwing callback never breaks the watch.
  const note = (j, source) => {
    if (j) watch.observe(j.stage, { offer: id });
    if (onStage && j) {
      const k = `${j.stage}|${j.payoutState}|${j.outcome}|${j.filled}`;
      if (k !== lastNote) {
        lastNote = k;
        try { onStage({ stage: j.stage || null, status: j.stage || null, filled: !!j.filled, payoutState: j.payoutState ?? null, outcome: j.outcome, source, at: new Date(now()).toISOString(), elapsedMs: now() - t0 }); } catch {}
      }
    }
    return j;
  };
  const timedOut = () => {
    if (expiredAt !== null) return result("expired", "the offer expired unfilled");
    const j = last ? judgeFill(last) : { filled: false, payoutState: null };
    const r = result("timeout", `not done: ${j.filled ? `filled, but payout.state is ${j.payoutState ?? "not reported"}, not verified` : "not filled yet"} when the ${timeoutMs} ms timeout passed`);
    if (throwOnTimeout) throw new FillTimeout(r.reason, r);
    return r;
  };
  // One gentle read. Spacing first, then GET /watch/{id}; long-poll with since when the state is known.
  const read = async (longPoll) => {
    const gap = lastStart + minS * 1000 - now();
    if (gap > 0) await nap(client, Math.min(gap, Math.max(0, left())) / 1000, ctl.signal);
    if (left() <= 0) return null;
    lastStart = now();
    const w = longPoll && since ? Math.max(0, Math.min(25, Math.floor(waitS), Math.floor(left() / 1000))) : 0;
    const rctl = new AbortController(), stop = () => rctl.abort(ctl.signal.reason);
    ctl.signal.addEventListener("abort", stop, { once: true });
    const timer = setTimeout(() => rctl.abort(new Error("request timeout")), Math.max(1000, Math.min(left(), (w + 10) * 1000)));
    try {
      const r = await client.watchByOfferId(id, { signal: rctl.signal, ...(since && w ? { since, wait: w } : {}) });
      errs = 0;
      last = r;
      const k = r?.watch?.state_key ?? r?.next?.since;
      if (k) since = k;
      return note(judgeFill(r), "watch");
    } catch (e) {
      if (ctl.signal.aborted) throw abortError(ctl.signal);
      if (e instanceof NotFound || e?.body?.found === false) { errs++; return { outcome: "waiting", done: false }; }   // not ingested yet
      if (e instanceof PoascanError && e.status && e.status !== 429 && e.status < 500 && !(e instanceof RetryAfterTooLong)) throw e;
      errs++;
      if (e instanceof RetryAfterTooLong && Number.isFinite(e.retryAfter)) lastStart = now() + e.retryAfter * 1000 - minS * 1000;
      return { outcome: "waiting", done: false };
    } finally { clearTimeout(timer); ctl.signal.removeEventListener("abort", stop); }
  };
  // If /watch has a fill but no payout, one gentle GET /status/{id} (same spacing).
  const readStatus = async () => {
    const gap = lastStart + minS * 1000 - now();
    if (gap > 0) await nap(client, Math.min(gap, Math.max(0, left())) / 1000, ctl.signal);
    if (left() <= 0) return null;
    lastStart = now();
    const rctl = new AbortController(), stop = () => rctl.abort(ctl.signal.reason);
    ctl.signal.addEventListener("abort", stop, { once: true });
    const timer = setTimeout(() => rctl.abort(new Error("request timeout")), Math.max(1000, Math.min(left(), 15000)));
    try {
      const r = await client.statusByOfferId(id, { signal: rctl.signal });
      if (r) last = r;
      return note(judgeFill(r), "status");
    } catch (e) {
      if (ctl.signal.aborted) throw abortError(ctl.signal);
      if (e instanceof PoascanError && e.status && e.status !== 429 && e.status < 500) return last ? judgeFill(last) : { outcome: "waiting", done: false };
      return last ? judgeFill(last) : { outcome: "waiting", done: false };
    } finally { clearTimeout(timer); ctl.signal.removeEventListener("abort", stop); }
  };
  const settle = (j) => {
    if (j.outcome === "verified") return result("verified", "filled and payout.state is verified");
    if (j.outcome === "failed") return result("failed", `the offer ended as ${j.stage}`);
    if (j.outcome === "expired") {
      if (expiredAt === null) expiredAt = now();
      if (now() - expiredAt >= expiryGraceMs) return result("expired", `the offer expired unfilled and stayed so for ${expiryGraceMs} ms`);
    }
    return null;
  };
  const backoff = async () => {
    if (!errs) return;
    const d = Math.min(maxBackoffS, minS * 2 ** Math.min(errs, 10));
    await nap(client, Math.min(Math.round((d / 2 + random() * d / 2) * 1000), Math.max(0, left())) / 1000, ctl.signal);
  };
  try {
    let j = await read(false); let s = j && settle(j); if (s) return s;
    if (j && j.filled && !j.payoutState) { j = await readStatus(); s = j && settle(j); if (s) return s; }
    if (useStream) {
      const sctl = new AbortController(), sstop = () => sctl.abort(ctl.signal.reason);
      ctl.signal.addEventListener("abort", sstop, { once: true });
      const timer = setTimeout(() => sctl.abort(new Error("watch timeout")), Math.max(0, left()));
      let lastRead = now();
      try {
        // The stream only wakes the watcher: every stage event, and a heartbeat after 15 s of quiet, triggers one gentle /watch read.
        // With alerts: { id, token } the wake-ups come from the swap alert stream (each alert for this offer, and network events) instead of /track/stream.
        const source = alerts?.id && alerts?.token
          ? (async function* () { for await (const a of alertEvents(client, alerts.id, { token: alerts.token, since: alerts.since, signal: sctl.signal, maxReconnects: 3, includeHeartbeats: true })) {
              if (a.heartbeat) yield { event: "hb", data: null }; else if (a.offerId === id || a.network) yield { event: "stage", data: null }; } })()
          : sseStream(client, STREAMS.track, { query: { offer: id }, signal: sctl.signal, includeHeartbeats: true, maxReconnects: 3 });
        for await (const ev of source) {
          const stage = typeof ev.data === "object" && ev.data ? ev.data : null;
          if (stage && (ev.event === "stage" || ev.event === "end")) {
            last = stage;
            s = settle(note(judgeFill(stage), "stream")); if (s) return s;
          }
          if (ev.event === "hb" && now() - lastRead < 15000) continue;
          if (ev.event === "hb" || ev.event === "stage" || ev.event === "end") {
            lastRead = now();
            j = await read(false); if (j) { s = settle(j); if (s) return s; }
            if (j && j.filled && !j.payoutState) { j = await readStatus(); if (j) { s = settle(j); if (s) return s; } }
            if (stage?.terminal === true || ev.event === "end") break;
          }
          if (left() <= 0) return timedOut();
        }
      } catch (e) {
        if (ctl.signal.aborted) throw abortError(ctl.signal);
        if (left() <= 0) return timedOut();
        if (!(e instanceof PoascanError) && !(e?.name === "AbortError")) throw e;
        // the stream is not available: poll instead
      } finally { clearTimeout(timer); ctl.signal.removeEventListener("abort", sstop); sctl.abort(new Error("done")); }
    }
    for (;;) {
      if (left() <= 0) return timedOut();
      await backoff();
      if (left() <= 0) return timedOut();
      j = await read(true);
      if (!j) return timedOut();
      s = settle(j); if (s) return s;
      if (j.filled && !j.payoutState) { j = await readStatus(); if (!j) return timedOut(); s = settle(j); if (s) return s; }
    }
  } finally { if (signal) signal.removeEventListener("abort", onAbort); ctl.abort(new Error("watch finished")); }
}
