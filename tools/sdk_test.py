"""SDKs (sdk/python, sdk/js): one client, client.scan and client.swap. Regenerate from the pinned specs, check the POAScan pin
against this repo's spec (no breaking change) and that client.swap only exposes reads plus compose, the Relay quote and the public balance read from
POASwap's public spec, run both test suites, check every operation has a method,
then drive a local POAScan with the Python SDK (typed errors, limits, warming, webhook dry_run and register) and check that
the server's webhook signer and both SDK verifiers agree. The SDK package is also named poascan, so it runs in a
subprocess with only sdk/python on its path."""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SDKPY = os.path.join(ROOT, "sdk", "python"); SDKJS = os.path.join(ROOT, "sdk", "js")
sys.path.insert(0, ROOT)
FAILS = []
def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond: FAILS.append(name)

env0 = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
envs = dict(env0, PYTHONPATH=SDKPY)
def sdk(code, *args):
    r = subprocess.run([sys.executable, "-c", code, *args], cwd=SDKPY, env=envs, capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout.strip(), r.stderr.strip()[-400:]

r = subprocess.run([sys.executable, os.path.join(ROOT, "sdk", "gen.py")], cwd=ROOT, env=env0, capture_output=True, text=True)
check("gen.py builds both op layers from the pinned specs", r.returncode == 0 and "scan:" in r.stdout and "swap:" in r.stdout)
r = subprocess.run([sys.executable, os.path.join(ROOT, "sdk", "spec_diff.py"), "--side", "scan", "--live", "repo"], cwd=ROOT, env=env0, capture_output=True, text=True)
check("POAScan pin vs this repo's spec: nothing breaking", r.returncode == 0 and "0 breaking" in r.stdout)
pin = json.load(open(os.path.join(ROOT, "sdk", "specs", "poaswap.openapi.json")))
check("POASwap pin is POASwap's public spec (servers poaswap.io)", [x.get("url") for x in pin.get("servers", [])] == ["https://poaswap.io/api/v1"])
c, out, err = sdk("import json; from poascan._swap import OPS; print(json.dumps({k: list(v) for k, v in OPS.items()}))")
sw = json.loads(out) if c == 0 else {}
check("client.swap: every route is in the public spec, GET only plus POST /compose, /relay/quote and /balance",
      sw and all(p in pin["paths"] and m.lower() in pin["paths"][p] for m, p in sw.values())
      and {(m, p) for m, p in sw.values() if m != "GET"} == {("POST", "/balance"), ("POST", "/compose"), ("POST", "/relay/quote")})
r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=SDKPY, env=envs, capture_output=True, text=True)
check("python SDK tests pass", r.returncode == 0)
if shutil.which("node"):
    r = subprocess.run(["node", "--test", "test/client.test.js", "test/hardening.test.js", "test/sdknotice.test.js", "test/premainnet.test.js"], cwd=SDKJS, env=env0, capture_output=True, text=True)
    check("js SDK tests pass", r.returncode == 0)
else: print("skip   js: no node on this runner")

from poascan import agentapi as AG
spec = json.load(open(os.path.join(ROOT, "sdk", "specs", "poascan.openapi.json")))   # the pin; the diff above guards it against this repo
want = {o["operationId"]: [m.upper(), p] for p, v in spec["paths"].items() if p not in ("/mcp", "/healthz") for m, o in v.items()}
c, out, err = sdk("import json; from poascan._scan import OPS; print(json.dumps({k: list(v) for k, v in OPS.items()}))")
check("every spec operation has an SDK method, same method and path", c == 0 and json.loads(out) == want)
gjs = open(os.path.join(SDKJS, "src", "scan.generated.js")).read()
sys.path.insert(0, os.path.join(ROOT, "sdk")); import gen as _gen
check("the js layer has every operation too", all(f'"{_gen.camel(k)}": ["{m}", "{p}"' in gjs for k, (m, p) in want.items()))

# the server's signer and both SDK verifiers agree
os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "s.db"); os.environ["POASCAN_WEBHOOK_KEY"] = "k" * 64
from poascan import webhooks as WH
sec = WH.secret_of("wh_" + "a" * 20); ts = int(time.time()); body = b'{"id":"dl_1","event":"ping","data":{}}'
sig = WH.sign(sec, ts, body)
c, out, err = sdk("import sys; from poascan import verify_signature; print(verify_signature(sys.argv[1], sys.argv[2].encode(), sys.argv[3], sys.argv[4]))", sec, body.decode(), sig, str(ts))
check("python SDK verifies a server signed delivery", c == 0 and out == "True")
c, out, err = sdk("import sys; from poascan import verify_any; print(verify_any(sys.argv[1], sys.argv[2].encode(), {'X-POAScan-Signature': sys.argv[3], 'X-POAScan-Timestamp': sys.argv[4]}))", sec, body.decode(), sig, str(ts))
check("verify_any routes a POAScan delivery", c == 0 and out == "scan")
if shutil.which("node"):
    js = ("import { verifyWebhookSignature } from './src/index.js'; const [s, b, g, t] = process.argv.slice(1);"
          "verifyWebhookSignature(s, b, g, t).then(v => console.log(v)).catch(e => { console.log('no'); process.exit(1); });")
    r = subprocess.run(["node", "--input-type=module", "-e", js, sec, body.decode(), sig, str(ts)], cwd=SDKJS, env=env0, capture_output=True, text=True)
    check("js SDK verifies a server signed delivery", r.returncode == 0 and r.stdout.strip() == "true")

# drive a local server with the Python SDK
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
env = dict(env0, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tempfile.mkdtemp(), "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_WEBHOOKS_DRY="1")
proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(150):
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5).status == 200: break
        except Exception: pass
        time.sleep(0.2)
    code = r'''
import json, sys
from poascan import Client, NotFound, BadRequest
c = Client(sys.argv[1], max_retries=1).scan
out = {}
try: c.agent_profile("nobody-here")
except NotFound as e: out["nf"] = e.code
try: c.addresses_batch(ids="x")
except BadRequest as e: out["bad"] = e.code
out["limits"] = c.limits()["mode"]
out["warming"] = sorted(c.network_warming())
out["dry"] = c.webhook_create({"url": "https://93.184.216.34/h", "events": ["close"]}, dry_run=1)["dry_run"]
h = c.webhook_create({"url": "https://93.184.216.34/h", "events": ["close"]})
out["created"] = h["secret"].startswith("whsec_")
out["status"] = c.webhook_status(h["id"], secret=h["secret"])["active"]
out["deleted"] = c.webhook_delete(h["id"], secret=h["secret"])["deleted"] == h["id"]
print(json.dumps(out))
'''
    c, out, err = sdk(code, f"http://127.0.0.1:{port}")
    d = json.loads(out) if c == 0 and out else {}
    check("python SDK against a local server: typed errors, limits, warming, webhook create, status, delete",
          d.get("nf") == "not_found" and d.get("bad") == "bad_request" and d.get("limits") == "log_only" and "join" in d.get("warming", [])
          and d.get("dry") is True and d.get("created") and d.get("status") and d.get("deleted"))
    if not d: print(err)
    # the showcase: the Spec tab block, the /api/v1 index, llms.txt and the OpenAPI info
    def get(path):
        return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=30).read().decode("utf-8", "replace")
    spec_html = get("/live?tab=spec"); idx = json.loads(get("/api/v1")); oa = json.loads(get("/openapi.json")); ll = get("/llms.txt")
    check("the Spec tab shows the SDK: install lines, npm, PyPI and source links, a JS and a Python example",
          all(x in spec_html for x in ("npm i @poascan/sdk", "pip install poascan", "https://www.npmjs.com/package/@poascan/sdk", "https://pypi.org/project/poascan/",
                                       "https://github.com/jakegallen/poascan/tree/main/sdk", "new PoascanClient()", "Client()")))
    check("the SDK block never shows a global install and uses no em or en dash", "npm install -g" not in spec_html and "\u2014" not in spec_html.split("SDK", 1)[1][:3000] and "\u2013" not in spec_html.split("SDK", 1)[1][:3000])
    check("/api/v1 index carries an additive sdk field", idx["sdk"]["install"] == {"npm": "npm i @poascan/sdk", "pip": "pip install poascan"} and idx["sdk"]["source"].endswith("/tree/main/sdk"))
    check("sdk.version is the SDK version in package.json and pyproject.toml, with a changelog link",
          idx["sdk"]["version"] == json.load(open(os.path.join(SDKJS, "package.json")))["version"]
          and 'version = "%s"' % idx["sdk"]["version"] in open(os.path.join(SDKPY, "pyproject.toml")).read() and idx["sdk"]["changelog"].endswith("/CHANGELOG.md"))
    check("/api/v1 sdk.usage is present and additive", set(idx["sdk"]["usage"]) >= {"npm_week", "pypi_week", "api_requests_7d"} and isinstance(idx["sdk"]["usage"]["api_requests_7d"], int))
    check("OpenAPI info names the SDK (x-sdk and a description line) and externalDocs is unchanged",
          all(oa["info"]["x-sdk"][k] == idx["sdk"][k] for k in ("npm", "pypi", "source", "install", "version", "changelog"))
          and "usage" not in oa["info"]["x-sdk"] and "pip install poascan" in oa["info"]["description"] and oa["externalDocs"]["url"].endswith("/llms.txt"))
    check("the Spec tab usage block shows Hits and no em dash", ">Hits<" in spec_html and 'sdkst' in spec_html)
    check("llms.txt has an SDK section with both install lines", "## SDK" in ll and "`npm i @poascan/sdk`" in ll and "`pip install poascan`" in ll)
finally:
    proc.terminate()
    try: proc.wait(10)
    except Exception: proc.kill()
print(f"{len(FAILS)} failed" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
