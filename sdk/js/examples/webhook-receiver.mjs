// POASCAN_WEBHOOK_SECRET=whsec_... node examples/webhook-receiver.mjs   (serve it behind https)
import http from "node:http";
import { parseWebhookEvent } from "../src/index.js";

const seen = new Set();
http.createServer((req, res) => {
  const chunks = [];
  req.on("data", (d) => chunks.push(d));
  req.on("end", async () => {
    const body = Buffer.concat(chunks);
    try {
      const ev = await parseWebhookEvent(process.env.POASCAN_WEBHOOK_SECRET, body, req.headers);
      if (!seen.has(ev.id)) { seen.add(ev.id); console.log(ev.event, ev.data); }
      res.writeHead(204).end();
    } catch {
      res.writeHead(400).end();
    }
  });
}).listen(8787, "127.0.0.1");
