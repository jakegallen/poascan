// A receiver for POAScan or POASwap events. WEBHOOK_SECRET=... node examples/webhook-receiver.mjs   (serve it behind https)
import http from "node:http";
import { verifyAny } from "../src/index.js";

const seen = new Set();
http.createServer((req, res) => {
  const chunks = [];
  req.on("data", (d) => chunks.push(d));
  req.on("end", async () => {
    const body = Buffer.concat(chunks);
    try {
      const side = await verifyAny(process.env.WEBHOOK_SECRET, body, req.headers);   // "scan" or "swap"
      const ev = JSON.parse(body.toString());
      const id = req.headers["x-poascan-delivery"] || req.headers["x-poaswap-delivery"] || ev.id;
      if (!seen.has(id)) { seen.add(id); console.log(side, req.headers["x-poascan-event"] || req.headers["x-poaswap-event"], ev); }
      res.writeHead(204).end();
    } catch {
      res.writeHead(400).end();
    }
  });
}).listen(8787, "127.0.0.1");
