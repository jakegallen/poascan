"""Maintenance hold (Dec 9 2026, for the database compaction runbook). When the marker file exists at boot, the server
opens no database: it answers /healthz 200 (so Fly does not restart it in a loop) and every other path 503 with
Retry-After, until the marker is removed. Then it re-executes itself in place and boots normally. This lets an operator
swap /data/poascan.db with nothing holding it open, without changing the machine config.
Marker: POASCAN_HOLD_FILE, default <dir of POASCAN_DB>/MAINT_HOLD."""
import os, sys, time, threading, logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def marker():
    db = os.environ.get("POASCAN_DB", os.path.join(os.path.dirname(__file__), "..", "data", "poascan.db"))
    return os.environ.get("POASCAN_HOLD_FILE") or os.path.join(os.path.dirname(os.path.abspath(db)), "MAINT_HOLD")

PAGE = (b"<!doctype html><meta charset=utf-8><title>POAScan maintenance</title><body style='font-family:sans-serif;max-width:36em;margin:4em auto'>"
        b"<h1>POAScan is under short maintenance</h1><p>The database is being compacted. Back in a few minutes.</p></body>")

class _H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        if code == 503: self.send_header("Retry-After", "120")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    def do_GET(self):
        p = self.path.split("?", 1)[0]
        if p in ("/healthz", "/api/health", "/api/v1/health"):
            return self._send(200, b'{"ok":true,"maintenance":true}', "application/json")
        if p.startswith("/api/"):
            return self._send(503, b'{"error":"maintenance","retry_after_s":120}', "application/json")
        return self._send(503, PAGE, "text/html; charset=utf-8")
    do_HEAD = do_GET
    def do_POST(self): return self._send(503, b'{"error":"maintenance","retry_after_s":120}', "application/json")
    def log_message(self, *a): pass

def hold_if_marked(poll_s=2.0, execv=os.execv):
    """Block while the marker exists, serving the hold page. Returns False at once when there is no marker.
    When the marker goes away: stops the hold server and re-executes the process (execv; tests pass their own)."""
    m = marker()
    if not os.path.exists(m): return False
    log = logging.getLogger("poascan.hold")
    host = os.environ.get("HOST", "0.0.0.0"); port = int(os.environ.get("PORT", "8080"))
    srv = ThreadingHTTPServer((host, port), _H); srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="hold"); t.start()
    log.warning("maintenance hold: %s exists; no database opened, serving the hold page on %s", m, port)
    while os.path.exists(m): time.sleep(poll_s)
    log.warning("maintenance hold released; restarting in place")
    srv.shutdown(); srv.server_close()
    execv(sys.executable, [sys.executable, "-m", "poascan.server"])
    return True
