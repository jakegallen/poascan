"""The js-class inline script (SEC-06): default tag and body stay exact so the CSP hash in server.py still matches;
layout(csp_mark=) adds data-csp for a host that uses a per-response nonce. No network.
Run: python tools/js_class_csp_test.py"""
import base64, hashlib, os, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)
from poascan.ui import JS_CLASS_BODY, JS_CLASS_SCRIPT, js_class_script, layout
from poascan.server import CSP
check("the default tag is the exact historical string", JS_CLASS_SCRIPT == '<script>document.documentElement.className="js"</script>')
check("the body is unchanged when a mark is set", JS_CLASS_BODY in js_class_script("secret-mark") and js_class_script("secret-mark").startswith('<script data-csp="secret-mark">'))
check("no mark keeps the default tag", js_class_script() == JS_CLASS_SCRIPT and js_class_script("") == JS_CLASS_SCRIPT)
digest = base64.b64encode(hashlib.sha256(JS_CLASS_BODY.encode()).digest()).decode()
check("server CSP still hashes this body", f"'sha256-{digest}'" in CSP)
LIVE=dict(state="live", label="Live")
h = layout("About", "<p>hi</p>", active="/about", live=LIVE)
check("layout() without a mark keeps the default tag, so the hash still applies", JS_CLASS_SCRIPT in h)
h2 = layout("About", "<p>hi</p>", active="/about", live=LIVE, csp_mark="proc123")
check("layout(csp_mark=) uses the marked tag and does not also emit the unmarked one",
      js_class_script("proc123") in h2 and JS_CLASS_SCRIPT not in h2)
print("\n" + ("all js-class csp checks passed" if not fails else "FAILED " + ", ".join(fails)))
sys.exit(1 if fails else 0)
