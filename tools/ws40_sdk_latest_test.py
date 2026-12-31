"""WS40 (Round 20), behind the already live WS38 flag POASCAN_WS38_R18_FIXES: the server advertises SDK 0.10.7 as
sdk_latest once that flag is on. SDK 0.10.5 shipped without an advertisement bump and SDK 0.10.6 shipped in PR 434; this
PR moves the advertised latest (status sdk_latest, the embedded quote status, X-POA-SDK-Latest on the swap/status routes
and on /api/swaps and /api/swaps/<id>, and the 426 body plus its header) to 0.10.7 ONLY with WS38 on. With WS38 off every
older flag combination keeps its current value, byte-identical to the base.

Three parts:
  pure: sdk_latest_for / sdk_version_fields with the new r38 argument, the passthrough rule (raise only, never lower),
        and every older combination unchanged. No server, no DB, no network.
  guard (item 4): the advertised sdk_latest under the live flag set equals sdk/js/package.json, poascan.agentapi.SDK
        and sdk/python/pyproject.toml, so a future SDK release that forgets to move the advertisement fails CI.
  server: a live server subprocess with the full live flag set (WS38 on) advertises 0.10.7 on the status routes, the
        header and the 426; the same server with WS38 off (other flags on) advertises 0.10.4, matching the base.

Run: python3 tools/ws40_sdk_latest_test.py"""
import json, os, re, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# ============================================================ pure part =============================================
from poascan import swapv2 as V   # noqa: E402

check("SDK_LATEST_R40 is 0.10.7", V.SDK_LATEST_R40 == "0.10.7")

# ---- sdk_latest_for: r38 wins ahead of the r16 check, older combinations unchanged ----
check("r38 on with r16 on -> 0.10.7", V.sdk_latest_for(round12=True, hardening=True, r15=True, r16=True, r38=True) == "0.10.7")
check("r38 on with every older flag off -> 0.10.7", V.sdk_latest_for(r38=True) == "0.10.7")
check("r38 off, r16 on -> 0.10.4 (unchanged)", V.sdk_latest_for(r16=True, r38=False) == "0.10.4")
check("r38 off, r15 on -> 0.10.3 (unchanged)", V.sdk_latest_for(r15=True) == "0.10.3")
check("r38 off, hardening on -> 0.10.2 (unchanged)", V.sdk_latest_for(hardening=True) == "0.10.2")
check("r38 off, round12 on -> 0.10.1 (unchanged)", V.sdk_latest_for(round12=True) == "0.10.1")
check("r38 off, all off -> SDK_LATEST 0.10.0 (unchanged)", V.sdk_latest_for() == V.SDK_LATEST == "0.10.0")

# ---- sdk_version_fields: r38 gives 0.10.7 and keeps the minimum ----
on = V.sdk_version_fields(round12=True, hardening=True, r15=True, r16=True, r38=True)
check("fields r38 on -> sdk_latest 0.10.7", on["sdk_latest"] == "0.10.7")
check("fields r38 on -> sdk_min_supported 0.9.4", on["sdk_min_supported"] == V.SDK_MIN_SUPPORTED == "0.9.4")

# ---- passthrough with r38 on: raise only, never lower ----
for pv in ("0.10.4", "0.10.5", "0.10.7-rc.1", "0.10.7", "bad"):
    f = V.sdk_version_fields({"sdk_latest": pv}, r38=True)
    check(f"r38 on, stale/equal/invalid passthrough {pv!r} keeps 0.10.7", f["sdk_latest"] == "0.10.7")
f = V.sdk_version_fields({"sdk_latest": "0.10.8"}, r38=True)
check("r38 on, a strictly newer passthrough 0.10.8 is allowed", f["sdk_latest"] == "0.10.8")
f = V.sdk_version_fields({"sdk_latest": "0.11.0"}, r38=True)
check("r38 on, a strictly newer passthrough 0.11.0 is allowed", f["sdk_latest"] == "0.11.0")
f = V.sdk_version_fields({"sdk_min_supported": "0.9.5"}, r38=True)
check("r38 on, a passthrough sdk_min_supported is ignored -> stays 0.9.4", f["sdk_min_supported"] == "0.9.4")

# ---- passthrough with r38 off: unchanged from before (a valid value replaces, up or down) ----
f = V.sdk_version_fields({"sdk_latest": "0.11.0"}, r16=True, r38=False)
check("r38 off, a valid passthrough still passes through (0.11.0)", f["sdk_latest"] == "0.11.0")
f = V.sdk_version_fields({"sdk_latest": "0.10.4"}, r16=True, r38=False)
check("r38 off, a valid passthrough replaces even when not newer (base behaviour)", f["sdk_latest"] == "0.10.4")
f = V.sdk_version_fields({"sdk_min_supported": "0.9.5"}, r38=False)
check("r38 off, a valid passthrough sdk_min_supported replaces (base behaviour)", f["sdk_min_supported"] == "0.9.5")
check("default fields unchanged by the new r38 arg",
      V.sdk_version_fields() == dict(sdk_latest=V.SDK_LATEST, sdk_min_supported=V.SDK_MIN_SUPPORTED,
                                     cli_latest=V.SDK_LATEST, cli_min_supported=V.SDK_MIN_SUPPORTED))

# ---- cli_latest / cli_min_supported unchanged by r38 with Round 12 on ----
c_on = V.sdk_version_fields(round12=True, r38=True)
c_off = V.sdk_version_fields(round12=True, r38=False)
check("cli_latest unchanged by r38 with Round 12 on", c_on["cli_latest"] == c_off["cli_latest"])
check("cli_min_supported unchanged by r38 with Round 12 on", c_on["cli_min_supported"] == c_off["cli_min_supported"])

# ============================================================ guard (item 4) ========================================
def _pkg_js_version():
    with open(os.path.join(ROOT, "sdk/js/package.json"), encoding="utf-8") as fh:
        return json.load(fh).get("version")

def _pyproject_version():
    with open(os.path.join(ROOT, "sdk/python/pyproject.toml"), encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r'\s*version\s*=\s*["\']([^"\']+)["\']', line)
            if m:
                return m.group(1)
    return None

from poascan import agentapi as AG   # noqa: E402
adv = V.sdk_version_fields(round12=True, hardening=True, r15=True, r16=True, r38=True)["sdk_latest"]
check("guard: advertised sdk_latest equals sdk/js/package.json version", adv == _pkg_js_version())
check("guard: advertised sdk_latest equals poascan.agentapi.SDK version", adv == AG.SDK["version"])
check("guard: advertised sdk_latest equals sdk/python/pyproject.toml version", adv == _pyproject_version())

# ============================================================ server part ===========================================
# The full live flag set. WS38 toggles; everything else stays on. POA_BASE is a dead local port and the indexer is off,
# the same no-network shape tools/swap_v2_round11_sdk_notice_test.py uses.
LIVE = dict(POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND8_FIXES="1", POASCAN_SWAP_V2_ROUND9_FIXES="1",
            POASCAN_SWAP_V2_ROUND10_FIXES="1", POASCAN_SWAP_V2_ROUND11_FIXES="1", POASCAN_SWAP_V2_ROUND12_FIXES="1",
            POASCAN_PRE_MAINNET_HARDENING="1", POASCAN_R15_MM_AND_INDEXING="1", POASCAN_WS36_R16_FIXES="1",
            POASCAN_WS36_R16_ITEM2_FILLS="1", POASCAN_WS37_R17_FIXES="1")

def _probe(ws38_on):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    tdir = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
    env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"), POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
    env.update(LIVE)
    env["POASCAN_WS38_R18_FIXES"] = "1" if ws38_on else "0"
    proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = "http://127.0.0.1:%d" % port
    def req(path, ua="ws40-test"):
        r = urllib.request.Request(B + path, method="GET", headers={"User-Agent": ua} if ua is not None else {})
        try:
            with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read().decode()
        except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
    try:
        for _ in range(100):
            try:
                if req("/healthz")[0] == 200: break
            except Exception: pass
            time.sleep(0.2)
        time.sleep(0.5)   # let the status pin build once (render adds the fields)
        return dict(s1=req("/api/v1/swaps/status"), s2=req("/api/swaps/status"),
                    s3=req("/api/v1/trading/status"), s4=req("/api/trading/status"),
                    lst=req("/api/swaps"), det=req("/api/swaps/" + "a" * 64),
                    old=req("/api/v1/swaps/status", ua="poascan-sdk/0.9.0"))
    finally:
        proc.terminate()
        try: proc.wait(10)
        except Exception: proc.kill()

def _j(x):
    try: return json.loads(x[2])
    except Exception: return None

on = _probe(True)
# ---- item 2: WS38 on advertises 0.10.7 everywhere, minimum stays 0.9.4 ----
for key, label in (("s1", "/api/v1/swaps/status"), ("s2", "/api/swaps/status"),
                   ("s3", "/api/v1/trading/status"), ("s4", "/api/trading/status")):
    body = _j(on[key]); hdrs = on[key][1]
    check("on: %s status sdk_latest is 0.10.7" % label, body is not None and body.get("sdk_latest") == "0.10.7")
    check("on: %s sdk_min_supported unchanged (0.9.4)" % label, body is not None and body.get("sdk_min_supported") == "0.9.4")
    check("on: %s X-POA-SDK-Latest is 0.10.7" % label, hdrs.get("X-POA-SDK-Latest") == "0.10.7")
check("on: /api/swaps header is 0.10.7", on["lst"][1].get("X-POA-SDK-Latest") == "0.10.7")
check("on: /api/swaps/<id> header is 0.10.7", on["det"][1].get("X-POA-SDK-Latest") == "0.10.7")
check("on: a below-min poascan-sdk UA gets 426", on["old"][0] == 426)
ob = _j(on["old"])
check("on: the 426 body latest is 0.10.7 and min_supported 0.9.4",
      ob and ob.get("latest") == "0.10.7" and ob.get("min_supported") == "0.9.4")
check("on: the 426 header is 0.10.7", on["old"][1].get("X-POA-SDK-Latest") == "0.10.7")
# the guard again, end to end: the status route value equals the three version sources
s1 = _j(on["s1"])
check("guard (route): status sdk_latest equals the SDK version sources",
      s1 is not None and s1.get("sdk_latest") == _pkg_js_version() == AG.SDK["version"] == _pyproject_version())

off = _probe(False)
# ---- item 3: WS38 off (other flags on) keeps the base value 0.10.4 everywhere ----
for key, label in (("s1", "/api/v1/swaps/status"), ("s2", "/api/swaps/status"),
                   ("s3", "/api/v1/trading/status"), ("s4", "/api/trading/status")):
    body = _j(off[key]); hdrs = off[key][1]
    check("off: %s status sdk_latest stays 0.10.4" % label, body is not None and body.get("sdk_latest") == "0.10.4")
    check("off: %s X-POA-SDK-Latest stays 0.10.4" % label, hdrs.get("X-POA-SDK-Latest") == "0.10.4")
check("off: /api/swaps header stays 0.10.4", off["lst"][1].get("X-POA-SDK-Latest") == "0.10.4")
check("off: /api/swaps/<id> header stays 0.10.4", off["det"][1].get("X-POA-SDK-Latest") == "0.10.4")
oob = _j(off["old"])
check("off: the 426 body latest stays 0.10.4", off["old"][0] == 426 and oob and oob.get("latest") == "0.10.4")
check("off: the 426 header stays 0.10.4", off["old"][1].get("X-POA-SDK-Latest") == "0.10.4")
# min_supported and cli fields are the same with WS38 on and off (WS40 touches neither)
for key in ("s1", "s2", "s3", "s4"):
    bon, boff = _j(on[key]), _j(off[key])
    check("min/cli unchanged by WS38 on %s" % key,
          bon is not None and boff is not None
          and bon.get("sdk_min_supported") == boff.get("sdk_min_supported")
          and bon.get("cli_latest") == boff.get("cli_latest")
          and bon.get("cli_min_supported") == boff.get("cli_min_supported"))

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ws40 sdk_latest checks passed")
sys.exit(1 if fails else 0)
