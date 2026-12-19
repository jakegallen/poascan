// 0.7.4 POAScan swap event feed client. ON by default inside swapDaemon (opt out with feed: false).
// Polls GET https://poascan.io/api/v1/swaps/events (POAScan's own index: no minepoa load) and hands each event to onEvent.
// A speed hint only: the daemon uses it to wake its watchers early; every sign and pay still re-reads minepoa and verifies.

export const FEED_TYPES = Object.freeze(["offer", "intent", "payment_landed", "fill", "release", "cancel", "expire"]);
export const FEED_POLL_MS = 3000;
export const FEED_MIN_POLL_MS = 2000;
export const FEED_DEFAULT_BASE = "https://poascan.io";
const sleepDefault = (ms, signal) => new Promise((r) => { const t = setTimeout(r, ms); signal?.addEventListener?.("abort", () => { clearTimeout(t); r(); }, { once: true }); });

/** Parse an SSE body (the emit-and-close /api/v1/swaps/events/stream reply) into [{ id, event, data }]. */
export function parseSwapEventsSse(text) {
  const out = [];
  for (const block of String(text || "").split(/\r?\n\r?\n/)) {
    let id = null, event = "message"; const data = [];
    for (const line of block.split(/\r?\n/)) {
      if (!line || line.startsWith(":")) continue;
      const i = line.indexOf(":"); const k = i < 0 ? line : line.slice(0, i); const v = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (k === "id") id = v; else if (k === "event") event = v; else if (k === "data") data.push(v);
    }
    if (!data.length) continue;
    let d = data.join("\n"); try { d = JSON.parse(d); } catch { /* keep text */ }
    out.push({ id, event, data: d });
  }
  return out;
}

/**
 * Start the feed. Options: baseUrl (https://poascan.io), fetch (globalThis.fetch), offers (ids to follow; a function returning ids is
 * re-read each poll), agent (poa1, maker or taker), since (event id to resume from), onEvent(event), onError(err), pollMs 3000 (min 2000),
 * feed / enabled (false opts out), sleep, signal. Returns { stop(), done, status(), cursor() }.
 */
export function eventFeed(options = {}) {
  const { baseUrl = FEED_DEFAULT_BASE, fetch: fetchFn = globalThis.fetch, offers = null, agent = null, since = null, onEvent = null, onError = null,
    pollMs = FEED_POLL_MS, feed, enabled, sleep = sleepDefault, signal = null, timeoutMs = 10000 } = options;
  const off = feed === false || enabled === false ? "opted_out" : typeof fetchFn !== "function" ? "no_fetch" : null;
  let cursor = since, stopped = !!off, polls = 0, errors = 0, delivered = 0, wake = null;
  const abort = new AbortController();
  const interval = Math.max(FEED_MIN_POLL_MS, Number(pollMs) || FEED_POLL_MS);

  function url() {
    const ids = typeof offers === "function" ? offers() : offers;
    const q = new URLSearchParams();
    if (cursor) q.set("since", cursor);
    if (Array.isArray(ids) && ids.length) q.set("offer", ids.slice(0, 50).join(","));
    if (agent) q.set("agent", agent);
    return `${String(baseUrl).replace(/\/+$/, "")}/api/v1/swaps/events${q.toString() ? `?${q}` : ""}`;
  }
  async function pollOnce() {
    polls += 1;
    const ids = typeof offers === "function" ? offers() : offers;
    if (Array.isArray(ids) && !ids.length && !agent) return { skipped: "nothing_to_follow" };
    const ctl = new AbortController(); const t = setTimeout(() => ctl.abort(), timeoutMs);
    const onAbort = () => ctl.abort(); abort.signal.addEventListener("abort", onAbort, { once: true });
    try {
      const r = await fetchFn(url(), { headers: { Accept: "application/json" }, signal: ctl.signal });
      if (!r || !r.ok) throw new Error(`feed HTTP ${r?.status ?? "error"}`);
      const body = await r.json();
      let more = false;
      for (const e of Array.isArray(body?.events) ? body.events : []) {
        if (!e || !FEED_TYPES.includes(e.type)) continue;
        delivered += 1;
        try { await onEvent?.(e); } catch { /* a handler error must not stop the feed */ }
      }
      if (body?.next) cursor = body.next;
      more = !!body?.more;
      errors = 0;
      return { ok: true, more };
    } catch (err) {
      errors += 1;
      try { onError?.(err); } catch { /* ignore */ }
      return { ok: false };
    } finally { clearTimeout(t); abort.signal.removeEventListener("abort", onAbort); }
  }
  async function loop() {
    if (off) return { stopped: true, reason: off };
    while (!stopped) {
      const r = await pollOnce();
      if (stopped) break;
      if (r.more) continue;
      const d = errors ? Math.min(60000, interval * 2 ** Math.min(errors, 5)) : interval;
      await new Promise((res) => { wake = res; sleep(d, abort.signal).then(res, res); });
      wake = null;
    }
    return { stopped: true, reason: "stopped", polls, delivered, cursor };
  }
  const done = Promise.resolve().then(loop);
  const handle = {
    active: !off, reason: off, done, pollOnce,
    stop() { stopped = true; try { abort.abort(); } catch { /* ignore */ } if (wake) wake(); return done; },
    cursor: () => cursor,
    status: () => ({ active: !off && !stopped, reason: off, polls, errors, delivered, cursor }),
  };
  if (signal) signal.addEventListener?.("abort", () => handle.stop(), { once: true });
  return handle;
}
