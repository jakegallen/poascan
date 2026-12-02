"""A minimal webhook receiver for POAScan or POASwap events; check the signature before you trust them.
WEBHOOK_SECRET=... python3 examples/webhook_receiver.py   (serve it behind https)"""
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from poascan import verify_any, SignatureError

SECRET = os.environ["WEBHOOK_SECRET"]
SEEN = set()


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            side = verify_any(SECRET, body, self.headers)   # "scan" or "swap"
            ev = json.loads(body)
        except SignatureError:
            self.send_response(400); self.end_headers(); return
        did = self.headers.get("X-POAScan-Delivery") or self.headers.get("X-POASwap-Delivery") or ev.get("id")
        if did not in SEEN:
            SEEN.add(did)
            print(side, self.headers.get("X-POAScan-Event") or self.headers.get("X-POASwap-Event"), ev)
        self.send_response(204); self.end_headers()


HTTPServer(("127.0.0.1", 8787), Hook).serve_forever()
