#!/usr/bin/env python3
"""Generate the reference half of docs/sdk and the agent-readable guide.

  python3 tools/gen_sdk_docs.py          write docs/sdk/operations.md, reference-js.md, reference-python.md and poascan/sdk_docs.md
  python3 tools/gen_sdk_docs.py --check  exit 1 when a committed file is out of date

Sources: sdk/js/src/generated.d.ts (operations), sdk/js/src/index.d.ts and keys-file.d.ts (types), the JSDoc in sdk/js/src/*.js,
the Python package docstrings and signatures, and tools/sdk_ref_desc.py for names that carry no doc comment. The hand-written
pages in docs/sdk/*.md are concatenated into poascan/sdk_docs.md, which the server serves at /docs/sdk.md (the Docker image carries
poascan/ and static/ only, so the served copy lives in poascan/)."""
import inspect, json, os, re, shutil, subprocess, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SDKJS = os.path.join(ROOT, "sdk", "js")
SDKPY = os.path.join(ROOT, "sdk", "python")
DOCS = os.path.join(ROOT, "docs", "sdk")
AGENT_DOC = os.path.join(ROOT, "poascan", "sdk_docs.md")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sdk_ref_desc import DESC  # noqa: E402

GH = "https://github.com/jakegallen/poascan"
# Reading order of the hand-written pages; the generated pages follow.
PAGES = ["README", "getting-started", "swaps", "self-custody", "clients", "hands-off-flows", "risk", "feed", "pnl", "evm", "quote-scanner", "errors", "safety", "troubleshooting", "defaults", "auto-sign", "auto-pay", "daemon", "walkthrough"]

GENERATED = ["operations", "reference-js", "reference-python"]

# source module (JS file or Python module) -> guide page
JS_PAGE = {"autosign.js": "auto-sign", "autopay.js": "auto-pay", "risk.js": "risk", "daemon.js": "daemon", "feed.js": "feed", "ledger.js": "pnl",
           "quote.js": "quote-scanner", "evm.js": "evm", "selfcustody.js": "self-custody", "flow.js": "swaps", "intents.js": "swaps", "plan.js": "swaps",
           "alerts.js": "swaps", "timing.js": "swaps", "taker.js": "swaps", "maker.js": "swaps", "errors.js": "errors", "core.js": "clients", "stream.js": "clients", "webhooks.js": "clients",
           "webhooks-core.js": "clients", "account.js": "clients", "update.js": "clients", "update-cache.js": "clients", "keys-file.js": "daemon", "swapguard.js": "self-custody",
           "index.js": "clients", "index.browser.js": "clients"}
PY_PAGE = {"autosign": "auto-sign", "autopay": "auto-pay", "risk": "risk", "daemon": "daemon", "feed": "feed", "ledger": "pnl", "quote": "quote-scanner",
           "evm": "evm", "selfcustody": "self-custody", "flow": "swaps", "intents": "swaps", "plan": "swaps", "alerts": "swaps", "timing": "swaps", "taker": "swaps", "maker": "swaps",
           "errors": "errors", "client": "clients", "stream": "clients", "webhooks": "clients", "account": "clients", "update": "clients", "swapguard": "self-custody"}
PAGE_TITLE = {"auto-sign": "Maker auto-sign (legacy v1, retired)", "auto-pay": "Taker auto-pay (legacy v1, retired)", "risk": "Risk limits", "daemon": "Swap daemon (legacy v1 receipt watchers retired)", "feed": "Event feed",
              "pnl": "P&L ledger", "quote-scanner": "Auto-quote and scanner", "evm": "ETH and EVM", "self-custody": "Self-custody", "swaps": "Swaps",
              "errors": "Errors", "clients": "Clients"}


def clean(s, n=220):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    s = s.replace("\u2014", ":").replace("\u2013", "-").replace("|", "/")
    s = re.sub(r"`", "'", s)
    if len(s) > n:
        cut = s[:n]
        dot = cut.rfind(". ")
        s = cut[: dot + 1] if dot > 60 else cut.rstrip() + "..."
    return s


def first_sentence(s):
    s = re.sub(r"\s+", " ", s or "").strip()
    s = re.sub(r"^(?:0\.\d+\.\d+[:,]?\s*)", "", s)
    m = re.match(r"(.+?[.!?])(\s|$)", s)
    return clean(m.group(1) if m else s)


def link(page, label=None):
    return f"[{label or PAGE_TITLE.get(page, page)}]({page}.md)"


# ---------------------------------------------------------------- operations
def snake(s):
    """Same rule as sdk/gen.py."""
    import keyword
    s = re.sub(r"[^A-Za-z0-9]+", "_", s)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower().strip("_")
    return s + "_" if keyword.iskeyword(s) or s in ("self",) else s


def operations_md():
    L = open(os.path.join(SDKJS, "src", "generated.d.ts"), encoding="utf-8").read().split("\n")
    ops = {"ScanOps": [], "SwapOps": []}
    sec, doc = None, None
    for l in L:
        m = re.match(r"export interface (\w+)", l)
        if m:
            sec = m.group(1)
        s = l.strip()
        if s.startswith("/**"):
            doc = s
        elif doc and s.startswith("*"):
            doc += " " + s
        mm = re.match(r"(\w+)\((.*)\): Promise", s)
        if sec in ops and mm and doc:
            text = re.sub(r"\s*@param\s+\S+\s.*", "", doc.replace("/**", "").replace("*/", "")).strip()
            ops[sec].append((mm.group(1), mm.group(2), text))
            doc = None
    import importlib
    sys.path.insert(0, SDKPY)
    scan, swap = importlib.import_module("poascan._scan"), importlib.import_module("poascan._swap")
    out = ["# Operations: every `client.scan` and `client.swap` method", "",
           "Generated by `tools/gen_sdk_docs.py` from the pinned OpenAPI specs. Do not edit. Every operation is a method that returns the parsed JSON answer and throws a typed [error](errors.md). "
           "Path parameters are positional arguments; everything else goes in the options object (Python: keyword arguments). Every method also takes `signal` (JavaScript) and, where the spec declares it, `secret` or `token`.", "",
           "JavaScript uses camelCase (`agentProfile`), Python uses snake_case (`agent_profile`). `Cost` is the request weight against the rate limit. Stability is `stable` unless marked. In Options, a trailing `*` means required; unlisted query options are passed through as given.", ""]
    for sec, mod, title, base in (("ScanOps", scan, "client.scan: POAScan API", "https://poascan.io"), ("SwapOps", swap, "client.swap: POASwap public API", "https://poaswap.io")):
        stab = getattr(mod, "STABILITY", {}) or {}
        out += [f"## {title}", "", f"Spec version `{mod.SPEC_VERSION}`, {len(ops[sec])} operations. Base URL `{base}`.", "", "| JavaScript | Python | Request | Cost | Stability | Options | What it does |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for name, args, text in sorted(ops[sec]):
            py = snake(name)
            inst = importlib.import_module("poascan").Client()
            inst = inst.scan if sec == "ScanOps" else inst.swap
            key = name if name in mod.OPS else py
            if key not in mod.OPS or not hasattr(inst, py):
                raise SystemExit(f"python op missing for {name} ({py})")
            m = re.search(r"\b(GET|POST|PUT|PATCH|DELETE) (/\S*?)\.(?: Cost (\d+)\.)?(?: (.*))?$", text)
            if m:
                req, cost, rest = f"{m.group(1)} {m.group(2)}", m.group(3) or "", m.group(4) or ""
                what = clean(text[: m.start()].strip(), 500)
            else:
                req, cost, rest, what = f"{mod.OPS[key][0]} {mod.OPS[key][1]}", "", "", clean(text)
            st = stab.get(key, stab.get(name, stab.get(py, "stable")))
            first = args.split(":")[0].strip()
            sig = f"`{name}({'' if first.startswith('options') else first})`"
            om = re.search(r"OpOptions & \{(.*)\}", args)
            opts = []
            if om:
                for part in om.group(1).split(";"):
                    pm = re.match(r"\s*(\w+)(\??):", part)
                    if pm:
                        opts.append(f"`{pm.group(1)}`" + ("" if pm.group(2) else "*"))
            out.append(f"| {sig} | `{py}` | `{req}` | {cost} | {st} | {', '.join(opts)} | {what} |")
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- JS reference
def js_defs():
    src = os.path.join(SDKJS, "src")
    defs = {}
    for f in sorted(os.listdir(src)):
        if not f.endswith(".js") or "generated" in f:
            continue
        L = open(os.path.join(src, f), encoding="utf-8").read().split("\n")
        for i, l in enumerate(L):
            m = re.match(r"export (?:async )?(?:function\*? |const |class |let )(\w+)", l)
            if not m:
                continue
            j, buf = i - 1, []
            while j >= 0 and re.match(r"\s*(//|\*|/\*\*|.*\*/\s*$)", L[j]):
                buf.insert(0, L[j].strip())
                j -= 1
                if buf[0].startswith("/**"):
                    break
            txt = " ".join(re.sub(r"^(/\*\*|\*/|\*|//)\s?", "", b) for b in buf).replace("*/", "").strip()
            defs.setdefault(m.group(1), (f, txt))
    return defs


def dts_entries(path):
    L = open(path, encoding="utf-8").read().split("\n")
    out = []
    for l in L:
        m = re.match(r"export (?:declare )?(function|const|class|interface|type) (\w+)", l)
        if m:
            sig = re.sub(r"^export (declare )?", "", l).strip()
            out.append((m.group(2), m.group(1), sig))
    return out


def js_runtime():
    node = shutil.which("node")
    if not node:
        return None
    js = ("Promise.all([import('./src/index.js'),import('./src/keys-file.js')]).then(([a,b])=>console.log(JSON.stringify([Object.keys(a),Object.keys(b)])))")
    r = subprocess.run([node, "-e", js], cwd=SDKJS, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise SystemExit("node import failed: " + r.stderr[:300])
    return json.loads(r.stdout)


def short_sig(sig, n=150):
    sig = re.sub(r"\s+", " ", sig).replace("|", "\\|")
    return sig if len(sig) <= n else sig[: n - 3].rstrip() + "..."


def reference_js_md():
    defs = js_defs()
    dts = dts_entries(os.path.join(SDKJS, "src", "index.d.ts"))
    kfd = dts_entries(os.path.join(SDKJS, "src", "keys-file.d.ts"))
    rt = js_runtime()
    root, kf = rt if rt else (None, None)
    typed = {n for n, k, s in dts if k in ("function", "const", "class")}
    names = {}
    for n, k, s in dts:
        names.setdefault(n, (k, s))
    # runtime names with no declaration
    if root:
        for n in root:
            if n not in names and n != "default":
                names[n] = ("const", "(not in the type declarations)")
    out = ["# JavaScript reference: every public export of `@poascan/sdk`", "",
           "Generated by `tools/gen_sdk_docs.py`. Do not edit. v1 swaps are retired. For new trades see [Bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2). Import from `@poascan/sdk`; Node disk helpers come from `@poascan/sdk/keys-file`. "
           "`client.scan` and `client.swap` methods are in [Operations](operations.md). The Guide column says where the feature is explained. "
           "Python has the same features under snake_case names: see the [Python reference](reference-python.md).", ""]
    gaps = []
    if root:
        rts = set(root)
        gaps = sorted(n for n in typed if n not in rts and n != "default")
        extra = sorted(n for n in root if n not in typed and n not in ("default",))
        if gaps or extra:
            out += ["## Known gaps in this release", ""]
        if gaps:
            out += ["These names are declared in `index.d.ts` but are **not exported at runtime** from the package root. Importing them gives `undefined`. "
                    "Python exports the equivalents. Do not rely on them in JavaScript until a release exports them: "
                    + ", ".join(f"`{n}`" for n in gaps) + ".", ""]
        if extra:
            out += ["These names are exported at runtime but have no type declaration: " + ", ".join(f"`{n}`" for n in extra) + ".", ""]
    groups = {}
    for n, (k, s) in names.items():
        if k in ("interface", "type"):
            continue
        mod, doc = defs.get(n, (None, ""))
        page = JS_PAGE.get(mod or "", None)
        text = first_sentence(doc) if doc else ""
        if not text:
            text = DESC.get(n, "")
        groups.setdefault(page or "clients", []).append((n, k, s, text, n in gaps))
    for page in ["clients", "swaps", "self-custody", "auto-sign", "auto-pay", "risk", "daemon", "feed", "pnl", "evm", "quote-scanner", "errors"]:
        rows = groups.get(page)
        if not rows:
            continue
        out += [f"## {PAGE_TITLE.get(page, page)}", "", "| Name | Kind | Signature | What it does |", "| --- | --- | --- | --- |"]
        for n, k, s, text, gap in sorted(rows, key=lambda r: r[0].lower()):
            sig = re.sub(rf"^(function|const|class) {n}\b", "", s).lstrip(": ").strip() if k != "class" else "class" + s.split(n, 1)[1][:80]
            if k == "const" and sig.startswith(":"):
                sig = sig[1:].strip()
            sig = short_sig(sig.rstrip(";") or "")
            flag = " (types only, see Known gaps)" if gap else ""
            out.append(f"| `{n}` | {k} | `{sig}` | {text}{flag} |".replace("`` ", "").replace("``", "-"))
        out.append("")
    types = sorted({n for n, (k, s) in names.items() if k in ("interface", "type")} | {n for n, k, s in kfd if k in ("interface", "type")})
    out += ["## TypeScript types", "", "Declared in `index.d.ts`. They have no runtime value.", "", ", ".join(f"`{n}`" for n in types), ""]
    out += ["## `@poascan/sdk/keys-file` (Node only)", "", "| Name | Kind | What it does |", "| --- | --- | --- |"]
    kd = {"fileKeyStore": "An Idempotency-Key store on disk, so a retry after a crash reuses the same key. Holds keys of requests, never secrets.",
          "fileStateStore": "The same file store, for the take flow's saved stage.", "fileLockStore": "A once-lock store on disk for `onceLock()`: exclusive file create, survives a restart.",
          "nodeFileExists": "`fs.existsSync`, for `riskLimits({ killFile, fileExists: nodeFileExists })`.", "fileJournal": "An append-only JSON-lines journal on disk for `swapDaemon`.",
          "defaultJournalPath": "`POASCAN_JOURNAL`, else `~/.poascan/journal-<agent>.jsonl`.", "defaultFileJournal": "The daemon's default on-disk journal in Node: owner-only permissions, fsync per line."}
    for n, k, s in kfd:
        if k in ("function", "const"):
            out.append(f"| `{n}` | {k} | {kd.get(n) or DESC.get(n, '')} |")
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- Python reference
def reference_python_md():
    sys.path.insert(0, SDKPY)
    import importlib
    P = importlib.import_module("poascan")
    out = ["# Python reference: every public name of `poascan`", "",
           "Generated by `tools/gen_sdk_docs.py`. Do not edit. v1 swaps are retired. For new trades see [Bundled Solana buy (v2)](swaps.md#bundled-solana-buy-v2). Import from `poascan`. `client.scan` and `client.swap` methods are in [Operations](operations.md). "
           "JavaScript has the same features under camelCase names: see the [JavaScript reference](reference-js.md). Python is synchronous; watchers run in a background thread unless you pass `background=False`.", ""]
    groups = {}
    for n in P.__all__:
        o = getattr(P, n)
        mod = (getattr(o, "__module__", "") or "").split(".")[-1]
        page = PY_PAGE.get(mod, "clients")
        if inspect.isclass(o):
            kind = "class"
            try:
                sig = str(inspect.signature(o))
            except (TypeError, ValueError):
                sig = "(...)"
        elif callable(o):
            kind = "function"
            try:
                sig = str(inspect.signature(o))
            except (TypeError, ValueError):
                sig = "(...)"
        elif inspect.ismodule(o):
            kind, sig = "module", ""
        else:
            kind = "constant"
            r = repr(o)
            sig = r if len(r) <= 60 and "\n" not in r else type(o).__name__
        doc = inspect.getdoc(o) if (inspect.isclass(o) or inspect.isfunction(o)) else None
        text = first_sentence(doc) if doc else ""
        if not text:
            text = DESC.get(n, "")
        groups.setdefault(page, []).append((n, kind, sig, text))
    for page in ["clients", "swaps", "self-custody", "auto-sign", "auto-pay", "risk", "daemon", "feed", "pnl", "evm", "quote-scanner", "errors"]:
        rows = groups.get(page)
        if not rows:
            continue
        out += [f"## {PAGE_TITLE.get(page, page)}", "", "| Name | Kind | Signature or value | What it does |", "| --- | --- | --- | --- |"]
        for n, k, s, text in sorted(rows, key=lambda r: r[0].lower()):
            out.append(f"| `{n}` | {k} | " + (f"`{short_sig(s)}`" if s else "") + f" | {text} |")
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- agent doc
def slug(title):
    return re.sub(r"[^a-z0-9 -]", "", title.lower()).strip().replace(" ", "-")


def page_text(name):
    return open(os.path.join(DOCS, name + ".md"), encoding="utf-8").read()


def agent_doc(gen):
    texts = {n: (gen[n] if n in gen else page_text(n)) for n in PAGES + GENERATED}
    anchors = {n: slug(re.match(r"# (.+)", t).group(1)) for n, t in texts.items()}

    def fix(t):
        t = re.sub(r"\]\(([a-z-]+)\.md(?:#[\w-]*)?\)", lambda m: f"](#{anchors[m.group(1)]})" if m.group(1) in anchors else m.group(0), t)
        t = re.sub(r"\]\(\.\./\.\./CHANGELOG\.md\)", f"]({GH}/blob/main/CHANGELOG.md)", t)
        t = re.sub(r"\]\(\.\./\.\./([\w./-]+)\)", lambda m: f"]({GH}/tree/main/{m.group(1)})", t)
        return t
    head = ("<!-- Generated by tools/gen_sdk_docs.py from docs/sdk/*.md. Do not edit. -->\n"
            "# POAScan SDK: complete reference for agents\n\n"
            "One plain-text file with the whole SDK guide: `@poascan/sdk` (npm) and `poascan` (PyPI). Source: https://github.com/jakegallen/poascan/tree/main/docs/sdk . "
            "Contents: " + ", ".join(re.match(r"# (.+)", texts[n]).group(1) for n in PAGES + GENERATED) + ".\n")
    body = "\n\n---\n\n".join(fix(texts[n]).strip() for n in PAGES + GENERATED)
    return head + "\n---\n\n" + body + "\n"


def build():
    gen = {"operations": operations_md(), "reference-js": reference_js_md(), "reference-python": reference_python_md()}
    files = {os.path.join(DOCS, n + ".md"): t.rstrip("\n") + "\n" for n, t in gen.items()}
    files[AGENT_DOC] = agent_doc(gen)
    return files


def main():
    files = build()
    if "--check" in sys.argv:
        bad = [os.path.relpath(p, ROOT) for p, t in files.items() if not os.path.exists(p) or open(p, encoding="utf-8").read() != t]
        if bad:
            print("out of date, run python3 tools/gen_sdk_docs.py:", ", ".join(bad))
            return 1
        print("ok   sdk docs are up to date")
        return 0
    for p, t in files.items():
        open(p, "w", encoding="utf-8").write(t)
        print("wrote", os.path.relpath(p, ROOT), len(t))
    return 0


if __name__ == "__main__":
    sys.exit(main())
