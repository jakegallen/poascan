"""WS31 (swap v2 Round 11) item 3a: the server version notice (poascan/swap/hoststatus.py and poascan/server.py), behind
POASCAN_SWAP_V2_ROUND11_FIXES (gated under POASCAN_SWAP_V2), proven INDEPENDENTLY of Rounds 8/9/10. The four SDK/CLI
version fields on the three status routes, the X-POA-SDK-Latest header (exposed to CORS) on those and on /api/swaps and
/api/swaps/<id>, and the HTTP 426 for a poascan-sdk below sdk_min_supported. No network; a temp database and a live
server subprocess. Models tools/swap_v2_round10_headers_test.py.

Tests (spec jakegallen/poascan#323):
  8. Flag on: the status routes carry sdk_latest/sdk_min_supported/cli_latest/cli_min_supported and X-POA-SDK-Latest.
  9. Flag on: poascan-sdk/0.9.3 gets 426 with the structured body; poascan-sdk/0.9.4, poascan-sdk/0.10.0, poascan-js/0.9.4,
     no UA, and /api/health do not. Plus the pure semver / UA edge cases (pre-release, several tokens).
 11 (part): flag off has none of it and never 426s.
Usage: python3 tools/swap_v2_round11_sdk_notice_test.py"""
import json, os, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# ===================================================== pure helpers (semver, UA, fields) =============================
from poascan import swapv2 as V   # noqa: E402

check("const: SDK_LATEST 0.10.0, SDK_MIN_SUPPORTED 0.9.4", V.SDK_LATEST == "0.10.0" and V.SDK_MIN_SUPPORTED == "0.9.4")
check("semver: 0.9.3 < 0.9.4", V.semver_cmp("0.9.3", "0.9.4") == -1)
check("semver: 0.9.4 == 0.9.4", V.semver_cmp("0.9.4", "0.9.4") == 0)
check("semver: 0.10.0 > 0.9.4", V.semver_cmp("0.10.0", "0.9.4") == 1)
check("semver: a pre-release of the minimum is below it (0.9.4-rc.1 < 0.9.4)", V.semver_cmp("0.9.4-rc.1", "0.9.4") == -1)
check("semver: garbage is not comparable", V.semver_cmp("not-a-version", "0.9.4") is None)
check("below_min: poascan-sdk/0.9.3 is below the minimum", V.sdk_below_min("poascan-sdk/0.9.3 poascan-python/0.9.3") is True)
check("below_min: equal to the minimum is allowed", V.sdk_below_min("poascan-sdk/0.9.4") is False)
check("below_min: a pre-release of the minimum is below it", V.sdk_below_min("poascan-sdk/0.9.4-rc.1") is True)
check("below_min: no poascan-sdk token (poascan-python only) is never below", V.sdk_below_min("poascan-python/0.9.3") is False)
check("below_min: a browser UA is never below", V.sdk_below_min("Mozilla/5.0") is False)
check("below_min: no UA is never below", V.sdk_below_min(None) is False)
check("below_min: several tokens -> the first valid one wins (0.9.3 below)", V.sdk_below_min("poascan-sdk/bogus poascan-sdk/0.9.3") is True)
check("below_min: an unparsable sdk version is never below", V.sdk_below_min("poascan-sdk/0.9") is False)
f = V.sdk_version_fields()
check("fields: cli equals sdk, defaults to the constants",
      f == {"sdk_latest": "0.10.0", "sdk_min_supported": "0.9.4", "cli_latest": "0.10.0", "cli_min_supported": "0.9.4"})
fp = V.sdk_version_fields({"sdk_latest": "0.11.0", "sdk_min_supported": "bad"})
check("fields: a valid POASwap sdk_latest passes through, an invalid sdk_min_supported does not",
      fp["sdk_latest"] == "0.11.0" and fp["cli_latest"] == "0.11.0" and fp["sdk_min_supported"] == "0.9.4")
b = V.sdk_426_body()
check("426 body: code sdk_upgrade_required, min_supported, latest, upgrade npm/pip, no UA echo",
      b["code"] == "sdk_upgrade_required" and b["min_supported"] == "0.9.4" and b["latest"] == "0.10.0"
      and b["upgrade"]["npm"] == "npm install @poascan/sdk@latest" and b["upgrade"]["pip"] == "pip install -U poascan")

# ===================================================== live server (flag on vs off) ==================================
def _probe(flag_on):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    tdir = tempfile.mkdtemp()
    env = {k: v for k, v in os.environ.items() if not k.startswith("POASCAN_") and k != "POA_BASE"}
    env.update(PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tdir, "t.db"), POASCAN_INDEXER="0",
               POA_BASE="http://127.0.0.1:9", POASCAN_SEGMENTS="1")
    if flag_on:
        env.update(POASCAN_SWAP_V2="1", POASCAN_SWAP_V2_ROUND11_FIXES="1")   # Round 11 independent of Round 8/9/10
    proc = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = "http://127.0.0.1:%d" % port
    def req(path, ua="r11-test"):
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
        return dict(req=req,
                    s1=req("/api/v1/swaps/status"), s2=req("/api/swaps/status"), s3=req("/api/v1/trading/status"),
                    lst=req("/api/swaps"), det=req("/api/swaps/" + "a" * 64),
                    health=req("/api/health"),
                    old=req("/api/v1/swaps/status", ua="poascan-sdk/0.9.3 poascan-python/0.9.3"),
                    eq=req("/api/v1/swaps/status", ua="poascan-sdk/0.9.4"),
                    new=req("/api/v1/swaps/status", ua="poascan-sdk/0.10.0"),
                    js=req("/api/v1/swaps/status", ua="poascan-js/0.9.4"),
                    noua=req("/api/v1/swaps/status", ua=None),
                    browser=req("/api/v1/swaps/status", ua="Mozilla/5.0"),
                    oldhealth=req("/api/health", ua="poascan-sdk/0.9.3"),
                    oldlist=req("/api/swaps", ua="poascan-sdk/0.9.3"))
    finally:
        proc.terminate()
        try: proc.wait(10)
        except Exception: proc.kill()

on = _probe(True); off = _probe(False)
def _j(x):
    try: return json.loads(x[2])
    except Exception: return None

# ---- test 8: status fields + header (flag on) ----
for key, label in (("s1", "/api/v1/swaps/status"), ("s2", "/api/swaps/status"), ("s3", "/api/v1/trading/status")):
    body = _j(on[key]); hdrs = on[key][1]
    check("8: %s carries the four SDK/CLI version fields" % label,
          body is not None and body.get("sdk_latest") == "0.10.0" and body.get("sdk_min_supported") == "0.9.4"
          and body.get("cli_latest") == "0.10.0" and body.get("cli_min_supported") == "0.9.4")
    check("8: %s carries X-POA-SDK-Latest 0.10.0" % label, hdrs.get("X-POA-SDK-Latest") == "0.10.0")
    check("8: %s exposes X-POA-SDK-Latest to CORS" % label, "X-POA-SDK-Latest" in (hdrs.get("Access-Control-Expose-Headers") or ""))
check("8: /api/swaps carries the X-POA-SDK-Latest header", on["lst"][1].get("X-POA-SDK-Latest") == "0.10.0")
check("8: /api/swaps/<id> carries the X-POA-SDK-Latest header", on["det"][1].get("X-POA-SDK-Latest") == "0.10.0")
check("8: /api/health does NOT carry the SDK header (not a swap/status route)", on["health"][1].get("X-POA-SDK-Latest") is None)

# ---- test 9: 426 only for poascan-sdk below the minimum ----
check("9: poascan-sdk/0.9.3 gets 426", on["old"][0] == 426)
ob = _j(on["old"])
check("9: the 426 body is the structured upgrade payload", ob and ob.get("code") == "sdk_upgrade_required" and ob.get("min_supported") == "0.9.4" and ob.get("latest") == "0.10.0" and ob.get("upgrade", {}).get("pip") == "pip install -U poascan")
check("9: the 426 is Cache-Control no-store and carries X-POA-SDK-Latest", on["old"][1].get("Cache-Control") == "no-store" and on["old"][1].get("X-POA-SDK-Latest") == "0.10.0")
check("9: the 426 body does not echo the User-Agent", "0.9.3" not in on["old"][2] and "poascan-sdk/" not in on["old"][2])
check("9: poascan-sdk/0.9.4 (equal to min) is NOT 426", on["eq"][0] == 200)
check("9: poascan-sdk/0.10.0 is NOT 426", on["new"][0] == 200)
check("9: poascan-js/0.9.4 is NOT 426 (no poascan-sdk token)", on["js"][0] == 200)
check("9: no User-Agent is NOT 426", on["noua"][0] == 200)
check("9: a browser UA is NOT 426", on["browser"][0] == 200)
check("9: /api/health with a below-min UA is NOT 426", on["oldhealth"][0] != 426)
check("9: a below-min UA on /api/swaps is 426 (before routing)", on["oldlist"][0] == 426)

# ---- test 11 (part): flag off has none of it, never 426s ----
soff = _j(off["s1"])
check("11: flag off, no sdk_latest/sdk_min_supported/cli_* fields", soff is not None and not any(k in soff for k in ("sdk_latest", "sdk_min_supported", "cli_latest", "cli_min_supported")))
check("11: flag off, no X-POA-SDK-Latest header on status", off["s1"][1].get("X-POA-SDK-Latest") is None)
check("11: flag off, no X-POA-SDK-Latest header on /api/swaps", off["lst"][1].get("X-POA-SDK-Latest") is None)
check("11: flag off, a below-min UA is NOT 426 (byte-identical)", off["old"][0] == 200 and off["oldlist"][0] == 200)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall ok")
sys.exit(1 if fails else 0)
