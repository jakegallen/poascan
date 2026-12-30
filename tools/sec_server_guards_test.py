"""sec-abuse-hardening: the request-handler guards in poascan/server.py. Flag on: /static containment compares against
STATIC + os.sep (not a bare prefix), POST /ops/e requires a same-site Origin, and POST /api/v1/webhooks requires
Content-Type: application/json and sends no Access-Control-Allow-Origin (so a web page cannot register and read the secret).
Flag off: each guard is the original behavior. Runs the real server once per flag."""
import http.client, os, shutil, subprocess, sys, tempfile, time
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

PROBE = os.path.join(ROOT, "static_sec_probe")   # a sibling of static/, to exercise the prefix-match escape
PORT = 18791

def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse(); data = r.read(); h = {k.lower(): v for k, v in r.getheaders()}; c.close()
    return r.status, data, h

def run(flag_on, fn):
    tmp = tempfile.mkdtemp(prefix="secsrv-")
    env = dict(os.environ, PORT=str(PORT), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, "t.db"),
               POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
    env.pop("POASCAN_CF_ONLY", None)
    if flag_on: env["POASCAN_ABUSE_HARDENING"] = "on"
    else: env.pop("POASCAN_ABUSE_HARDENING", None)
    subprocess.run([sys.executable, "tools/fixture.py"], cwd=ROOT, env=env, check=True)
    p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env)
    try:
        for _ in range(120):
            try:
                if req(PORT, "GET", "/healthz")[0] == 200: break
            except Exception: pass
            time.sleep(0.2)
        fn()
    finally:
        p.terminate()
        try: p.wait(10)
        except Exception: p.kill()

os.makedirs(PROBE, exist_ok=True)
open(os.path.join(PROBE, "f.txt"), "w").write("secret-probe\n")
ESCAPE = "/static/../static_sec_probe/f.txt"
J = {"Content-Type": "application/json"}
try:
    def on_checks():
        st, _, _ = req(PORT, "GET", "/static/api.css")
        check("flag on: a legitimate /static file still serves", st == 200)
        st, _, _ = req(PORT, "GET", ESCAPE)
        check("flag on: a sibling-dir escape past STATIC is 404 (os.sep containment)", st == 404)
        st, _, _ = req(PORT, "POST", "/ops/e", body='{"e":"nope"}', headers=J)
        check("flag on: POST /ops/e with no Origin is refused (403)", st == 403)
        st, _, _ = req(PORT, "POST", "/ops/e", body='{"e":"nope"}', headers=dict(J, Origin="https://poascan.io"))
        check("flag on: POST /ops/e with a same-site Origin passes the gate (400 unknown event, not 403)", st == 400)
        st, _, _ = req(PORT, "POST", "/ops/e", body='{"e":"nope"}', headers=dict(J, Origin="https://evil.example"))
        check("flag on: POST /ops/e with a cross-site Origin is refused (403)", st == 403)
        st, _, _ = req(PORT, "POST", "/api/v1/webhooks", body='{"url":"https://127.0.0.1/h"}', headers={"Content-Type": "text/plain"})
        check("flag on: webhook register without application/json is 415", st == 415)
        # the secret rides the 201 success body: it must carry no Access-Control-Allow-Origin (an IP-literal host avoids DNS)
        st, body, h = req(PORT, "POST", "/api/v1/webhooks", body='{"url":"https://93.184.216.34/h","events":["close"]}', headers=J)
        check("flag on: a successful register is 201 and carries no Access-Control-Allow-Origin", st == 201 and "access-control-allow-origin" not in h)

    def off_checks():
        st, _, _ = req(PORT, "GET", "/static/api.css")
        check("flag off: a legitimate /static file serves", st == 200)
        st, _, _ = req(PORT, "POST", "/ops/e", body='{"e":"nope"}', headers=J)
        check("flag off: POST /ops/e with no Origin is accepted into the handler (400 unknown event, not 403)", st == 400)
        st, _, h = req(PORT, "POST", "/api/v1/webhooks", body='{"url":"https://93.184.216.34/h","events":["close"]}', headers={"Content-Type": "text/plain"})
        check("flag off: webhook register ignores content-type (201, not 415)", st == 201)
        check("flag off: the success response keeps Access-Control-Allow-Origin: *", h.get("access-control-allow-origin") == "*")

    run(True, on_checks)
    run(False, off_checks)
finally:
    shutil.rmtree(PROBE, ignore_errors=True)

print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
