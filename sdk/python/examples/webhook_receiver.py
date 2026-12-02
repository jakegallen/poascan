"""A minimal webhook receiver. POAScan POSTs signed events; check them before you trust them.
POASCAN_WEBHOOK_SECRET=whsec_... python3 examples/webhook_receiver.py   (serve it behind https)"""
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from poascan import parse_event, SignatureError

SECRET = os.environ["POASCAN_WEBHOOK_SECRET"]
SEEN = set()


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            ev = parse_event(SECRET, body, self.headers)
        except SignatureError:
            self.send_response(400); self.end_headers(); return
        if ev["id"] not in SEEN:
            SEEN.add(ev["id"])
            print(ev["event"], ev["data"])
        self.send_response(204); self.end_headers()


HTTPServer(("127.0.0.1", 8787), Hook).serve_forever()
