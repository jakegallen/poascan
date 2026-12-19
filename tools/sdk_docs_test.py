"""SDK documentation drift test. Fails when a public export, an operation or an option has no doc entry.

Checks:
  1. Every JavaScript export (index.d.ts and the runtime) and every Python public name has a row in the reference pages, with a description.
  2. Every client.scan and client.swap operation is in operations.md under its JavaScript and Python names.
  3. Every documented option of the feature functions (Python signatures, TypeScript option interfaces) appears in a hand-written guide page.
  4. The generated pages and the served agent doc (poascan/sdk_docs.md) match a fresh build.
  5. Style rules: no em dashes, "Agents" not "Accounts", no referral codes, the payment rule and the pinned Emblem Wallet command are present (never a global install).
  6. Every relative link in docs/sdk resolves; the three READMEs link to the guide.
  7. The server serves /docs/sdk.md (200 text) and /api/v1 links it as docs.sdk_guide; the SDK versions agree everywhere.
Usage: python3 tools/sdk_docs_test.py"""
import inspect, json, os, re, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python"))
import gen_sdk_docs as G  # noqa: E402

FAILS = []
def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ((" :: " + str(detail)[:600]) if (detail and not ok) else ""))
    ok or FAILS.append(name)

def read(p):
    return open(os.path.join(ROOT, p), encoding="utf-8").read()

DOCS = os.path.join(ROOT, "docs", "sdk")
pages = sorted(f for f in os.listdir(DOCS) if f.endswith(".md"))
hand = [f for f in pages if f[:-3] not in G.GENERATED]
hand_text = "\n".join(read(f"docs/sdk/{f}") for f in hand)
all_text = "\n".join(read(f"docs/sdk/{f}") for f in pages)
HAS_NODE = bool(shutil.which("node"))

def table_rows(md):
    rows = {}
    for l in md.split("\n"):
        m = re.match(r"\| `([^`]+)` \|", l)
        if m:
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", l)[1:-1]]
            rows.setdefault(m.group(1), cells)
    return rows

# 1. exports ---------------------------------------------------------------
ref_js = read("docs/sdk/reference-js.md")
ref_py = read("docs/sdk/reference-python.md")
js_rows, py_rows = table_rows(ref_js), table_rows(ref_py)
dts = G.dts_entries(os.path.join(ROOT, "sdk/js/src/index.d.ts")) + G.dts_entries(os.path.join(ROOT, "sdk/js/src/keys-file.d.ts"))
declared = [n for n, k, s in dts]
rt = G.js_runtime() if HAS_NODE else None
names_js = set(declared) | (set(rt[0]) | set(rt[1]) if rt else set())
names_js.discard("default")
missing = sorted(n for n in names_js if n not in js_rows and f"`{n}`" not in ref_js)
check("every JavaScript export has an entry in reference-js.md", not missing, missing)
nodesc = sorted(n for n, c in js_rows.items() if len(c) >= 4 and (not c[-1] or c[-1].startswith("(types")))
check("every JavaScript function, class and constant has a description", not nodesc, nodesc)
import poascan  # noqa: E402
miss_py = sorted(n for n in poascan.__all__ if f"`{n}`" not in ref_py)
check("every Python public name has an entry in reference-python.md", not miss_py, miss_py)
nodesc_py = sorted(n for n, c in py_rows.items() if len(c) >= 4 and not c[-1])
check("every Python name has a description", not nodesc_py, nodesc_py)

# 2. operations ------------------------------------------------------------
ops_md = read("docs/sdk/operations.md")
ops_rows = table_rows(ops_md)
from poascan import _scan, _swap  # noqa: E402
js_ops = re.findall(r'^\s+"(\w+)": \["(?:GET|POST|PUT|PATCH|DELETE)"', read("sdk/js/src/scan.generated.js") + read("sdk/js/src/swap.generated.js"), re.M)
miss_ops = sorted(o for o in js_ops if not any(k.startswith(f"{o}(") for k in ops_rows))
check(f"all {len(js_ops)} operations are in operations.md", not miss_ops and len(js_ops) == len(_scan.OPS) + len(_swap.OPS), miss_ops)

# 3. options ---------------------------------------------------------------
def token_in(name, text):
    return re.search(r"`[^`\n]*(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])[^`\n]*`", text) is not None

# Parameters that are plumbing or covered by a rule on the page, not options a reader sets.
SKIP_PY = {"self", "kw", "kwargs", "args", "extra"}
PY_FUNCS = ["auto_sign_receipts", "auto_pay_receipts", "swap_daemon", "risk_limits", "auto_quote", "taker_scanner", "event_feed", "pnl_ledger", "take_flow",
            "scope_pending_receipts", "fill_beats_book", "trade_timing", "verify_offer_receipt", "evm_payment_landed", "quote_plan", "scan_book"]
bad = {}
for fn in PY_FUNCS:
    f = getattr(poascan, fn, None)
    if f is None:
        bad[fn] = ["not exported"]; continue
    miss = [p for p in inspect.signature(f).parameters if p not in SKIP_PY and not token_in(p, hand_text)]
    if miss:
        bad[fn] = miss
check("every option of the Python feature functions is documented", not bad, bad)
for cls in (poascan.Client, poascan.MinepoaClient):
    miss = [p for p in inspect.signature(cls.__init__).parameters if p not in SKIP_PY | {"self"} and not token_in(p, hand_text)]
    check(f"every {cls.__name__} option is documented", not miss, miss)

dts_text = read("sdk/js/src/index.d.ts")
js_bad = {}
for iface in ("ClientOptions", "AutoSignOptions", "AutoPayOptions", "WatchFillOptions", "StreamOptions", "TakeFlowOptions", "WindowOptions", "WaitForOptions"):
    m = re.search(r"export interface " + iface + r"[^{]*\{", dts_text)
    if not m:
        js_bad[iface] = ["interface missing"]; continue
    depth, i, body = 1, m.end(), ""
    while depth and i < len(dts_text):
        c = dts_text[i]; depth += (c == "{") - (c == "}"); body += c; i += 1
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    keys, d = [], 0
    for part in re.split(r"([{}])", body):
        if part == "{": d += 1
        elif part == "}": d -= 1
        elif d == 0:
            keys += re.findall(r"(?:^|[;\n,])\s*(\w+)\??\s*[:(]", part)
    miss = sorted({k for k in keys if k not in SKIP_PY and not token_in(k, hand_text)})
    if miss:
        js_bad[iface] = miss
check("every option in the TypeScript option interfaces is documented", not js_bad, js_bad)

# 4. generated pages and the served copy ----------------------------------
files = G.build() if HAS_NODE else None
if files:
    stale = [os.path.relpath(p, ROOT) for p, t in files.items() if not os.path.exists(p) or open(p, encoding="utf-8").read() != t]
    check("generated docs and poascan/sdk_docs.md are current (python3 tools/gen_sdk_docs.py)", not stale, stale)
else:
    print("skip   regeneration compare: no node on this runner")
agent = read("poascan/sdk_docs.md")
check("agent doc carries every guide page", all(re.match(r"# (.+)", read(f"docs/sdk/{n}.md")).group(1) in agent for n in G.PAGES + G.GENERATED))

# 5. style -----------------------------------------------------------------
check("no em dashes in the SDK docs", "\u2014" not in all_text and "\u2014" not in agent)
check("no 'Accounts' wording", not re.search(r"\bAccounts?\b", re.sub(r"`[^`]*`|\[[^\]]*\]\([^)]*\)", "", hand_text)), re.findall(r".{20}\bAccounts?\b.{10}", hand_text)[:3])
check("no referral codes", not re.search(r"referral|[?&]ref=|invite code", all_text, re.I))
check("the payment rule is stated", "Never send payment outside the network" in hand_text)
check("Emblem Wallet is recommended with the pinned run command, never a global install (tools/walletsafe_test.py)",
      "npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai" in hand_text and not re.search(r"npm\s+(install|i)\s+-g\s+@emblemvault", all_text + read("sdk/js/README.md") + read("sdk/python/README.md"), re.I))
check("no key-like strings", not re.search(r"\b[1-9A-HJ-NP-Za-km-z]{87,88}\b|-----BEGIN|\bsk-[A-Za-z0-9]{20,}", all_text))

# 6. links -----------------------------------------------------------------
broken = []
for f in pages:
    for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)\s]*)?\)", read(f"docs/sdk/{f}")):
        if re.match(r"[a-z]+:", target):
            continue
        if not os.path.exists(os.path.normpath(os.path.join(DOCS, target))):
            broken.append(f"{f} -> {target}")
check("every relative link in docs/sdk resolves", not broken, broken)
for rd in ("sdk/js/README.md", "sdk/python/README.md", "README.md"):
    if os.path.exists(os.path.join(ROOT, rd)) and rd != "README.md":
        check(f"{rd} links the full guide and the agent doc", "docs/sdk" in read(rd) and "poascan.io/docs/sdk.md" in read(rd))

# 7. versions and the served doc ------------------------------------------
ver = json.loads(read("sdk/js/package.json"))["version"]
py_ver = re.search(r'^version\s*=\s*"([^"]+)"', read("sdk/python/pyproject.toml"), re.M).group(1)
js_const = re.search(r'VERSION = "([^"]+)"', read("sdk/js/src/core.js")).group(1)
py_const = re.search(r'^VERSION = "([^"]+)"', read("sdk/python/poascan/client.py"), re.M).group(1)
api_ver = re.search(r'SDK = dict\(version="([^"]+)"', read("poascan/agentapi.py")).group(1)
check("SDK versions agree (npm, PyPI, constants, /api/v1)", len({ver, py_ver, js_const, py_const, api_ver}) == 1, [ver, py_ver, js_const, py_const, api_ver])
check("CHANGELOG has an entry for this SDK version", re.search(rf"^#+ SDK {re.escape(ver)}\b", read("CHANGELOG.md"), re.M) is not None)

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def get(url):
    r = urllib.request.urlopen(url, timeout=20)
    return r.status, r.read().decode("utf-8", "replace"), r.headers

port = free_port(); base = f"http://127.0.0.1:{port}"; tmp = tempfile.mkdtemp()
env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: get(base + "/api/health"); break
        except Exception: time.sleep(0.25)
    st, body, h = get(base + "/docs/sdk.md")
    check("/docs/sdk.md answers 200 as text and matches poascan/sdk_docs.md", st == 200 and body == agent and "text/" in (h.get("Content-Type") or ""), (st, h.get("Content-Type")))
    check("/docs/sdk.md is open to agents (CORS) and cacheable", h.get("Access-Control-Allow-Origin") == "*" and "max-age" in (h.get("Cache-Control") or ""))
    st, body, _ = get(base + "/api/v1")
    d = json.loads(body)
    check("/api/v1 links docs.sdk_guide to /docs/sdk.md", (d.get("docs") or {}).get("sdk_guide", "").endswith("/docs/sdk.md"), d.get("docs"))
    check("/api/v1 sdk.version matches the packages", (d.get("sdk") or {}).get("version") == ver, (d.get("sdk") or {}).get("version"))
    st, body, _ = get(base + "/llms.txt")
    check("llms.txt links the SDK guide and no longer says the SDK is read only", "/docs/sdk.md" in body and "Read only: it never signs" not in body)
    st, body, _ = get(base + "/api?tab=spec")
    check("the API page Spec tab links the SDK guide", "/docs/sdk.md" in body and "docs/sdk" in body)
finally:
    p.terminate()
    try: p.wait(10)
    except Exception: p.kill()

print("\n%d failure(s)" % len(FAILS) if FAILS else "\nall ok")
sys.exit(1 if FAILS else 0)
