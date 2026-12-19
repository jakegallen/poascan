"""XSS hardening regression (defence in depth, 1.26.xxx / SDK 0.7.9). Payloads: <img src=x onerror=alert(1)>, "><script>,
javascript:alert(1) and </script>. Checks: inline JSON (/start data-sv-json, JSON-LD) writes < > & as \\u003c \\u003e \\u0026 and
still parses to the same value; the Upgrade page "Official post" link is attribute escaped and http(s) only; app.js escapes the
header text it puts in the priority-column detail row. Offline, no network.
Usage: python3 tools/xss_harden_test.py"""
import json, os, re, sys, tempfile
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "xh.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, ".."); sys.path.insert(0, ROOT)
from poascan import db, ui
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
db.init()
PAY = ['<img src=x onerror=alert(1)>', '"><script>alert(1)</script>', 'javascript:alert(1)', '</script><script>alert(1)</script>', 'a&b <!-- ]]>']

# 1) json_embed: no raw < > & in the output, same value after parse
for p in PAY:
    out = ui.json_embed({"k": p, "n": [p]})
    check(f"json_embed has no raw < > & for {p[:22]!r}", not re.search(r"[<>&]", out))
    check(f"json_embed round-trips {p[:22]!r}", json.loads(out) == {"k": p, "n": [p]})
check("json_embed writes the \\u003c \\u003e \\u0026 forms", ui.json_embed("<>&") == '"\\u003c\\u003e\\u0026"')

# 2) JSON-LD: a hook graph carrying the payloads cannot close the script or open a tag
old = ui.JSONLD_HOOK
try:
    ui.JSONLD_HOOK = lambda p: [{"@type": "Thing", "name": x} for x in PAY]
    ui.REQ.path = "/x-harden-test"
    h = ui.jsonld()
finally:
    ui.JSONLD_HOOK = old
inner = h[len('<script type="application/ld+json">'):-len("</script>")] if h else ""
check("JSON-LD rendered", bool(h) and h.startswith('<script type="application/ld+json">') and h.endswith("</script>"))
check("JSON-LD body has no raw < > &", not re.search(r"[<>&]", inner))
check("JSON-LD parses back with the payloads", [g.get("name") for g in json.loads(inner)["@graph"]] == PAY)

# 3) /start inline JSON (data-sv-json): no raw < > & inside the script, parses
from poascan import startv2
html = startv2.body()
m = re.search(r'<script type="application/json" data-sv-json>(.*?)</script>', html, re.S)
check("/start data-sv-json present", bool(m))
check("/start data-sv-json has no raw < > &", bool(m) and not re.search(r"[<>&]", m.group(1)))
check("/start data-sv-json parses", bool(m) and isinstance(json.loads(m.group(1)), dict))
check("/start data-sv-json uses \\u003c-style escapes", bool(m) and "\\u003c" in m.group(1) or bool(m) and "\\u0026" in m.group(1) or bool(m) and "\\u003e" in m.group(1))

# 4) Upgrade page official post link: attribute escaped, http(s) only
from poascan import maint as M, views2
real = M.state
def fake(url):
    def st():
        s = dict(real()); s["post_url"] = url; return s
    return st
try:
    for url in ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', ' javascript:alert(1)', 'data:text/html,<script>alert(1)</script>', '//evil.example/x']:
        M.state = fake(url)
        out = views2.upgrade_details()
        check(f"post_url {url[:24]!r} is not linked", "Official post" not in out and "javascript:" not in out.lower().split("upl")[1][:400])
    for url in ['https://x.test/p?a=1&b="><script>alert(1)</script>', 'http://x.test/<img src=x onerror=alert(1)>']:
        M.state = fake(url)
        out = views2.upgrade_details()
        a = re.search(r'<a href="([^"]*)" target="_blank" rel="noopener noreferrer">Official post', out)
        check(f"post_url {url[:28]!r} is linked inside an escaped attribute", bool(a) and not re.search(r"[<>\"]", a.group(1)) and "<script>" not in out.split("Official post")[0][-400:])
    M.state = fake('https://minepoa.org/p/1')
    check("a normal https post_url still links", 'href="https://minepoa.org/p/1"' in views2.upgrade_details())
finally:
    M.state = real

# 5) app.js: the header text in the priority-column row goes through escH
js = open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8").read()
check("app.js escapes th.textContent in the detail row", 'escH(h.textContent.replace(' in js and '"<div><dt>"+h.textContent' not in js)
check("app.js escH is the string escaper (& < > \")", re.search(r'function escH\(s\)\{return String\(s==null\?"":s\)\.replace\(/\[&<>"\]/g', js) is not None)

print(f"\n{len(fails)} failed" if fails else "\nall ok"); sys.exit(1 if fails else 0)
