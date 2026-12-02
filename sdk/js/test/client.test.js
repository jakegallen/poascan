import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { PoascanClient, NotFound, RateLimited, Forbidden, OPS, verifyWebhookSignature, parseWebhookEvent, signWebhook, SignatureError } from "../src/index.js";

const A = "poa1DPzVdsRU9dpYxa9589n8dMJajSkeekvrrPCAh8F6bReR";
const S = { busy: 0, seen: [] };
let srv, c;
const send = (res, code, obj, hd = {}) => { res.writeHead(code, { "Content-Type": "application/json", ...hd }); res.end(JSON.stringify(obj)); };

before(async () => {
  srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (d) => (raw += d));
    req.on("end", () => {
      S.seen.push({ url: req.url, method: req.method, headers: req.headers, body: raw });
      const p = req.url;
      if (req.method === "POST") return send(res, 201, { id: "wh_x", secret: "whsec_x", echo: JSON.parse(raw || "null") });
      if (p.startsWith("/api/v1/summary")) {
        if (S.busy > 0) { S.busy--; return send(res, 503, { error: "busy", code: "busy", retry_after_s: 0 }, { "Retry-After": "0" }); }
        return send(res, 200, { ok: true });
      }
      if (p.startsWith(`/api/v1/agents/${A}`)) {
        const cur = p.includes("cursor=");
        return send(res, 200, { address: A, txs: [{ id: cur ? "b" : "a" }], next_cursor: cur ? null : "c1" });
      }
      if (p.startsWith("/api/v1/limits")) return send(res, 429, { error: "rate limited", code: "rate_limited", retry_after_s: 7 }, { "Retry-After": "7" });
      if (p.startsWith("/api/v1/webhooks/")) {
        if (req.headers["x-poascan-secret"] !== "whsec_x") return send(res, 403, { error: "send the secret", code: "forbidden" });
        return send(res, 200, { id: "wh_x", active: true });
      }
      return send(res, 404, { error: "unknown agent", code: "not_found" });
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  c = new PoascanClient({ baseUrl: `http://127.0.0.1:${srv.address().port}`, sleep: async () => {} });
});
after(() => srv.close());

test("generated ops cover the spec", () => {
  assert.ok(OPS.agentProfile && Object.keys(OPS).length > 100);
  assert.equal(typeof c.agentProfile, "function");
  assert.equal(typeof c.webhookCreate, "function");
});
test("retries 503 honoring Retry-After", async () => { S.busy = 2; assert.deepEqual(await c.summary({ lite: 1 }), { ok: true }); });
test("typed errors", async () => {
  await assert.rejects(c.agentProfile("nobody"), (e) => e instanceof NotFound && e.code === "not_found");
  const c0 = new PoascanClient({ baseUrl: c.baseUrl, maxRetries: 0 });
  await assert.rejects(c0.limits(), (e) => e instanceof RateLimited && e.retryAfter === 7);
});
test("paginate follows next_cursor", async () => {
  const ids = [];
  for await (const t of c.paginate("agentProfile", [A])) ids.push(t.id);
  assert.deepEqual(ids, ["a", "b"]);
});
test("body, dry_run and the secret header", async () => {
  const r = await c.webhookCreate({ url: "https://example.com/h" }, { dry_run: 1 });
  assert.deepEqual(r.echo, { url: "https://example.com/h" });
  assert.ok(S.seen.at(-1).url.includes("dry_run=1"));
  assert.equal((await c.webhookStatus("wh_x", { secret: "whsec_x" })).active, true);
  await assert.rejects(c.webhookStatus("wh_x", { secret: "no" }), (e) => e instanceof Forbidden);
  assert.ok(!S.seen.at(-1).url.includes("secret"));
});
test("path params are encoded", async () => {
  await assert.rejects(c.agentProfile("a name/x"));
  assert.ok(S.seen.at(-1).url.includes("a%20name%2Fx"));
});
test("webhook signature", async () => {
  const body = '{"id":"dl_1","event":"ping"}';
  const sig = await signWebhook("whsec_s", 1700000000, body);
  assert.equal(await verifyWebhookSignature("whsec_s", body, sig, "1700000000", { now: 1700000100 }), true);
  const ev = await parseWebhookEvent("whsec_s", body, { "X-POAScan-Signature": sig, "X-POAScan-Timestamp": "1700000000" }, { now: 1700000000 });
  assert.equal(ev.event, "ping");
  await assert.rejects(verifyWebhookSignature("whsec_t", body, sig, 1700000000, { now: 1700000000 }), SignatureError);
  await assert.rejects(verifyWebhookSignature("whsec_s", body + " ", sig, 1700000000, { now: 1700000000 }), SignatureError);
  await assert.rejects(verifyWebhookSignature("whsec_s", body, sig, 1699990000, { now: 1700000000 }), SignatureError);
});
test("matches the server and Python signer", async () => {
  assert.equal(await signWebhook("k", 1, "{}"), "sha256=3dd49b2593d0f9a349e9e71c4bde3e2b862c2be4003fe9b4ba81332029310158");
});
