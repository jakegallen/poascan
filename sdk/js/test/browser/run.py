"""Run the browser build (src/index.browser.js) in headless Chromium. Needs: pip install playwright; playwright install chromium.

    python3 test/browser/run.py          # hermetic: poaswap.io is answered by the test, nothing leaves the machine
    python3 test/browser/run.py --live   # read only against the live poaswap.io (book, quote, one stream connect, 404 payout null)

Checks: a read, a quote, a stream connect, the fill watcher, a webhook signature through WebCrypto, and the update notice, all in a real page."""
import functools
import hashlib
import hmac
import http.server
import json
import os
import socketserver
import sys
import threading
import time

from playwright.sync_api import sync_playwright

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LIVE = "--live" in sys.argv
OFFER = "ab" * 32


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def serve():
    handler = functools.partial(Quiet, directory=ROOT)
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# The same allow list the live server sends on its preflight, so a request header outside it fails here as it would in a real browser.
CORS = {"access-control-allow-origin": "*",
        "access-control-allow-headers": "Content-Type, Accept, Authorization, X-POASwap-Token, X-POASwap-Secret, X-POASwap-Confirm, X-POASwap-Live, Mcp-Session-Id, Mcp-Protocol-Version, Last-Event-ID"}


def mock(route, request):
    url = request.url
    if request.method == "OPTIONS":
        return route.fulfill(status=204, headers={**CORS, "access-control-allow-methods": "GET"})
    path = url.split("?")[0].rstrip("/")
    if "poascan.io" in url and path.endswith("/api/v1"):
        return route.fulfill(status=200, headers={**CORS, "content-type": "application/json"},
                             body=json.dumps({"sdk": {"version": "0.0.1"}}))
    if url.endswith("/book"):
        return route.fulfill(status=200, headers={**CORS, "content-type": "application/json"}, body=json.dumps({"pairs": [{"key": "SOL|solana", "asks": [], "bids": []}]}))
    if "/quote" in url:
        return route.fulfill(status=200, headers={**CORS, "content-type": "application/json"}, body=json.dumps({"quote_id": "q1"}))
    if "/stream" in url:
        body = "retry: 5000\n\nid: 7\nevent: snapshot\ndata: {\"v\":7}\n\nevent: end\ndata: {}\n\n"
        return route.fulfill(status=200, headers={**CORS, "content-type": "text/event-stream"}, body=body)
    if "/watch/" in url:
        return route.fulfill(status=200, headers={**CORS, "content-type": "application/json"},
                             body=json.dumps({"watch": {"offer_id": OFFER, "stage": "filled", "filled": True, "state_key": "k", "payout": {"state": "verified"}}}))
    return route.fulfill(status=404, headers={**CORS, "content-type": "application/json"}, body=json.dumps({"error": "unmocked"}))


JS = """
async () => {
  const m = await import("/src/index.browser.js");
  const out = {};
  const c = new m.SwapClient({ updateCheck: false });
  out.version = m.VERSION;
  const book = await c.book();
  out.pairs = book.pairs.length;
  out.bidsEmpty = book.pairs.every((p) => !p.bids || p.bids.length === 0);
  const q = await c.quote({ route: "best", poa: 1000 });
  out.quote = !!q.quote_id;
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 15000);
  let first = null;
  for await (const ev of c.stream("book", { signal: ac.signal, maxReconnects: 1 })) { first = ev.event; break; }
  out.streamFirst = first;
  const t = Math.floor(Date.now() / 1000), body = '{"event":"filled"}';
  const sig = await m.signWebhook("s3cret", t, body);
  const good = await m.parseSwapEvent("s3cret", body, { "POASwap-Signature": `t=${t},${sig}` });
  out.webhookOk = good.event === "filled";
  try { await m.parseSwapEvent("wrong", body, { "POASwap-Signature": `t=${t},${sig}` }); out.webhookBadRejected = false; } catch (e) { out.webhookBadRejected = e.name === "SignatureError"; }
  try { await m.parseSwapEvent("s3cret", body, { "POASwap-Signature": `t=${t - 400},${await m.signWebhook("s3cret", t - 400, body)}` }); out.staleRejected = false; } catch (e) { out.staleRejected = e.name === "SignatureError"; }
  out.crypto = !!globalThis.crypto?.subtle;
  return out;
}
"""

JS_FILL = """
async (id) => {
  const m = await import("/src/index.browser.js");
  const c = new m.SwapClient({ updateCheck: false });
  const r = await c.watchFill(id, { timeoutMs: 15000, useStream: false });
  return { done: r.done, outcome: r.outcome, payoutState: r.payoutState };
}
"""

JS_404 = """
async () => {
  const m = await import("/src/index.browser.js");
  const c = new m.SwapClient({ updateCheck: false });
  try { const r = await c.statusByOfferId("00".repeat(32)); return { threw: false, found: r.found, payout: r.payout ?? null }; }
  catch (e) { return { threw: true, status: e.status, found: e.body?.found, payout: e.body?.payout ?? null }; }
}
"""

JS_NOTICE = """
async () => {
  const m = await import("/src/index.browser.js");
  const lines = [];
  const fetchOf = (v) => async (url, init) => {
    if (url !== "https://poascan.io/api/v1") throw new Error("host");
    if (init.redirect !== "error") throw new Error("redirect");
    return new Response(JSON.stringify({ sdk: { version: v } }), { status: 200, headers: { "content-type": "application/json" } });
  };
  const blank = { readCache: async () => null, writeCache: async () => {}, env: {} };
  const newer = await m.checkForUpdate({ current: m.VERSION, kind: "js", fetch: fetchOf("9.9.9"), print: (l) => lines.push(l), ...blank });
  const same = await m.checkForUpdate({ current: m.VERSION, kind: "js", fetch: fetchOf(m.VERSION), print: (l) => lines.push("SAME"), ...blank });
  const older = await m.checkForUpdate({ current: m.VERSION, kind: "js", fetch: fetchOf("0.0.1"), print: (l) => lines.push("OLD"), ...blank });
  return { newer, same, older, lines, want: m.updateNotice("9.9.9", m.VERSION), noNodeImport: typeof m.checkForUpdate === "function" };
}
"""

JS_PLAN = """
async () => {
  const m = await import("/src/index.browser.js");
  const keys = m.idempotencyKeys();
  const k = await keys.keyFor("offer:1");
  const ok = m.makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012, verifiedAddress: "HwZm" });
  const closed = m.makerOfferPlan({ pair: "SOL-solana", poa: 25000, wantAmount: 0.012 });
  const below = m.quoteResult({ route: { type: "none", count: 0 }, guard: { flags: [{ code: "below_min", msg: "Smallest offer is 1 SOL; offers fill whole" }] } });
  return { keyOk: m.isIdempotencyKey(k) && k === await keys.keyFor("offer:1"), ttl: ok.params.ttl, closed: closed.ok === false && closed.params === null,
    below: below.kind === "below_minimum" && below.smallest === 1, stages: m.SWAP_STAGES.length, unit: m.poa(5).unit, expired: m.judgeFill({ watch: { stage: "expired", filled: false } }).outcome };
}
"""


def main():
    srv = serve()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    fails = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        if not LIVE:
            pg.route("https://poaswap.io/**", mock)
            pg.route("https://poascan.io/**", mock)
        pg.goto(base + "/test/browser/page.html")
        res = pg.evaluate(JS)
        print(json.dumps(res))
        for k in ("bidsEmpty", "quote", "webhookOk", "webhookBadRejected", "staleRejected", "crypto"):
            if res.get(k) is not True:
                fails.append(k)
        if not res.get("pairs"):
            fails.append("pairs")
        if res.get("streamFirst") != "snapshot":
            fails.append("streamFirst")
        if LIVE:
            fid = pg.evaluate("async () => { const m = await import('/src/index.browser.js'); return (await new m.SwapClient({ updateCheck: false }).fills()).fills[0].offer_id; }")
            r = pg.evaluate(JS_FILL, fid)
            print("fill", json.dumps(r))
            if not r["done"]:
                fails.append("fill")
            r404 = pg.evaluate(JS_404)
            print("404", json.dumps(r404))
            if r404.get("payout") is not None:
                fails.append("404payout")
        else:
            r = pg.evaluate(JS_FILL, OFFER)
            print("fill", json.dumps(r))
            if not (r["done"] and r["payoutState"] == "verified"):
                fails.append("fill")
        notice = pg.evaluate(JS_NOTICE)
        print("notice", json.dumps(notice))
        if notice.get("newer") != "9.9.9" or notice.get("same") is not None or notice.get("older") is not None:
            fails.append("notice")
        if notice.get("lines") != [notice.get("want")]:
            fails.append("noticeLine")
        plan = pg.evaluate(JS_PLAN)
        print("plan", json.dumps(plan))
        if not (plan["keyOk"] and plan["ttl"] == 86400 and plan["closed"] and plan["below"] and plan["stages"] == 7 and plan["unit"] == "POA" and plan["expired"] == "expired"):
            fails.append("plan")
        if errs:
            print("page errors", errs)
            fails.append("pageerror")
        b.close()
    srv.shutdown()
    if fails:
        print("FAILED", fails)
        sys.exit(1)
    print("browser build ok" + (" (live)" if LIVE else ""))


if __name__ == "__main__":
    main()
