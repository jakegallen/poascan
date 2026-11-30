"""Interactive API reference (/api/reference) and the agent-steering robots rules.
Checks: the reference page renders and loads the static same-origin renderer (no external
script, so it stays inside the strict CSP); the /api index links to it; the static renderer
is served as JavaScript; and robots.txt steers AI crawlers to the API and off /address/ /tx/.
Usage: python3 tools/apiref_test.py"""
import os, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
FAILS = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or FAILS.append(name)

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def req(url):
    r = urllib.request.urlopen(url, timeout=20)
    return r.status, r.read().decode("utf-8", "replace"), r.headers.get("Content-Type", "")

def main():
    # Pure-unit checks first (no server needed): robots string and the rendered strings via the server below.
    port = free_port(); base = f"http://127.0.0.1:{port}"; tmp = tempfile.mkdtemp()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, "t.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9")
    p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env)
    try:
        for _ in range(50):
            try: req(base + "/api/health"); break
            except Exception: time.sleep(0.2)

        c, b, _ = req(base + "/api/reference")
        check("/api/reference renders (200) with an h1", c == 200 and "<h1>API reference</h1>" in b)
        check("reference page mounts the apiref container and loads the static same-origin renderer",
              'id="apiref"' in b and 'src="/static/apiref.js"' in b)
        check("reference page loads no external script (stays within the strict CSP)",
              '<script src="http' not in b and "unpkg" not in b and "cdn.jsdelivr" not in b)
        check("reference page degrades without JavaScript (noscript points at /api and openapi.json)",
              "<noscript>" in b and "/openapi.json" in b)

        c, jb, ct = req(base + "/static/apiref.js")
        check("static renderer is served as JavaScript", c == 200 and "javascript" in ct and "openapi.json" in jb)

        c, ap, _ = req(base + "/api")
        check("the /api Spec tab links to the interactive reference", c == 200 and "/api/reference" in req(base + "/api?tab=spec")[1])

        _, rob, _ = req(base + "/robots.txt")
        ai = rob.split("User-agent: GPTBot", 1)[-1]
        check("robots: AI crawlers are pointed at the API and kept off /address/ and /tx/",
              "Allow: /api" in ai and "Disallow: /address/" in ai and "Disallow: /tx/" in ai)
        default = rob.split("User-agent: *", 1)[1].split("User-agent: GPTBot", 1)[0]   # 1.26.441: the * group (Googlebot has its own above it)
        check("robots: the default (all-crawler) group is also kept off /address/ and /tx/ (crawl-storm guard) and allows /mcp + /api",
              "Disallow: /address/" in default and "Disallow: /tx/" in default and "Allow: /mcp" in default and "Allow: /api" in default)
    finally:
        p.terminate()
        try: p.wait(timeout=5)
        except Exception: p.kill()

    os.environ["POASCAN_DB"] = env["POASCAN_DB"]   # the in-process checks read the same test DB the server made
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    from poascan import agentapi as _AG
    n = [0]
    def _r(): n[0] += 1; return "<p>x</p>"
    _AG._DOC.pop("t", None); h1 = _AG.doc_page("t", _r); h2 = _AG.doc_page("t", _r)
    check("1.26.303: the API page is rendered once and then served from memory (slot free when ready)", h1 == h2 == "<p>x</p>" and n[0] == 1 and _AG.doc_ready("t") and not _AG.doc_ready("nope"))
    import threading as _th
    from poascan import server as _SV
    _AG._DOC.clear(); _st = _th.Event(); _st.set()
    try: _SV._doc_warm(stop=_st, every=0, first=0)
    except Exception as e: print("doc warm raised", type(e).__name__)
    check("1.26.306: /api and /api/reference are rendered off the request (docwarm), so the first copy after a deploy needs no slot",
          _AG.doc_ready("api") and _AG.doc_ready("reference") and 'id="tracker"' in _AG._DOC["api?tab=&group=&sel=&offset=&run="][1])   # 1.26.395: the page is keyed on the explorer state
    print(("all passed" if not FAILS else f"{len(FAILS)} failure(s)"))
    sys.exit(1 if FAILS else 0)

if __name__ == "__main__":
    main()

