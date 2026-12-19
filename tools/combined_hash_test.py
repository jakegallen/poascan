"""Combined prompt hash slot (poascan/combined.py). Absent slot (poascan/combined_prompt.txt, as shipped today): combined_sha256 is null on
/api/v1/prompts/join (with and without ?client=), /api/v1/prompts/combined and MCP get_onboarding_steps, and nothing new renders on /start,
/about, llms.txt or the MCP tool list. Present (a test file via POASCAN_COMBINED_PROMPT): one SHA-256 by the join rule, the
same on every surface, recomputable from the served text. Bad files (CR, BOM, empty, extra newline) publish nothing. Join prompt unchanged.
Usage: python3 tools/combined_hash_test.py"""
import hashlib, json, os, re, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from poascan import combined as CB, start as S
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

TS = "9f710ff481ab3328a7d869ba43959d50717d30b164c2a777b6eae4fe8201a0a3"
tmp = tempfile.mkdtemp()
def wr(name, data):
    p = os.path.join(tmp, name); open(p, "wb").write(data); return p

# ---- the slot and its rule, no server
# 1.26.84: POASwap's combined prompt (https://poaswap.io/start/prompt.txt), byte identical (1.26.76 text plus the line 14 offers cancel line).
# v2.9 (release/prompt-v29): its join core is the v2.9 full template with the name slot filled as NAME (/api/v1/prompts/join?name=NAME),
# sha256 0e9f1cc2, 6,030 characters (v2.9.1, 1.26.226: same head, join core sha256 94776c87, 6,167 characters); the head adds the pow to the join-connected line and a fresh proof to the name retry. v2.9.2 (1.26.232): same head, join core sha256 4f0b2f69, 6,370 characters (a 503 halt stops the join). v2.9.3 (1.26.243): same head, join core sha256 a2c61f75, 6,171 characters (key in the X-Api-Key header only, never shown in the chat). v2.9.4 (1.26.244): same head, join core sha256 4f0b2f69, 6,370 characters (a 401 or 403 key error on challenge, answer or mine stops mining). v2.9.5 (1.26.259): same head, join core sha256 e4066541, 6,385 characters (stop only when kind is present and is not pow). v2.9.6 (1.26.333): same head, join core sha256 c31fda3d, 7,944 characters (the answer step handles HTTP 202, rule ANSWER_202). v2.9.7 (1.26.345): same head, join core sha256 91d7c28b, 8,300 characters (the 202 poll_url may be root-absolute, /api/job/ or /chain/ then /api/job/, resolved against https://minepoa.com). v2.9.8 (1.26.348): same head (its legacy-key line now says Authorization: Bearer), join core sha256 81313358, 8,237 characters (the key travels in an Authorization: Bearer header, and the 202 rule drops one now-redundant non-job-URL sentence). v2.9.9 (1.26.423): same head, join core sha256 a3f42ec8, 8,532 characters (the hosted answer is written as plain text with normal spaces and URL-encoded exactly once by the HTTP client; never pre-encode spaces or encode twice; at least 12 words). v2.9.10 (1.26.425): same head, join core sha256 dc4b7dc7, 8,856 characters (the join must be final, 5 peer attestations, before answers or grades; not_joined or join_not_final means wait and retry). v2.9.11 (1.26.453): head link-auto and hosted/me use minepoa.org (LabLeak profile and vault stay on minepoa.com); join core sha256 0f451469, 8,887 characters (agent-facing base is minepoa.org; host checks also accept minepoa.com, https, exact host). v2.9.12: same head, join core sha256 6135fdbc, 9,077 characters (the full variant installs the SDK with npm i @poascan/sdk@latest or pip install -U poascan). POASwap must ship the same bytes.
SHIPPED, SHIPPED_LEN = "d742103cc6c30cb92e397a77948a0f0e2b19205f1b1166ec4fcd6125f7171289", 11948   # 1.26.466: POASwap live https://poaswap.io/start/prompt.txt (Swap v2, SDK 0.9.4), byte identical
CORE = "1977e83c4445157b9b0caac80a9022c6e44056f1a845acf16c0bf5aedb99172d"   # POASwap's own join core at the end of its combined prompt
if os.path.exists(CB.SLOT):   # once POASwap's text lands, the shipped file must follow the rule
    t, h, err = CB.load(CB.SLOT); raw = open(CB.SLOT, "rb").read()
    check("shipped combined_prompt.txt follows the rule (UTF-8, LF only, no BOM, at most one trailing LF, not empty)", err is None and h is not None)
    check("shipped slot is POASwap's live combined text byte for byte: 11,948 characters, no trailing newline, sha256 d742103c", raw == t.encode() and len(t) == SHIPPED_LEN and h == SHIPPED == CB.SHA256 == hashlib.sha256(raw).hexdigest())
    # 1.26.466: POASwap now writes its own join core (Swap v2 copy), so the tail is pinned by its own hash, not POAScan's full template.
    core = t[t.find("Not on PoA? Join"):] if "Not on PoA? Join" in t else ""
    check("shipped text ends with POASwap's join core (from 'Not on PoA? Join', 6,284 characters, sha256 1977e83c), once; Swap v2 only; SDK 0.9.4",
          core and t.count(core) == 1 and len(core) == 6284 and hashlib.sha256(core.encode()).hexdigest() == CORE
          and "Swap v2 only" in t and "@poascan/sdk@0.9.4" in t and "register?label=" not in t)
    check("shipped text: no em or en dash", not any(c in t for c in "\u2014\u2013"))
else:
    check("slot absent: TEXT, SHA256 and ERROR are None", CB.TEXT is None and CB.SHA256 is None and CB.ERROR is None and CB.load(os.path.join(tmp, "none.txt")) == (None, None, None))
    check("slot absent: hash_fields carries combined_sha256 null", S.hash_fields()["combined_sha256"] is None and S.hash_fields("connector")["combined_sha256"] is None)
    check("slot absent: the phash line is byte for byte the v2.7 one", S.phash() == f'<p class="phash"><button type="button" data-phash="{TS}" title="Template sha256 {TS}" aria-label="Copy the template sha256"><span>Prompt v2.9.12</span><span>sha256 <code>{TS[:12]}</code></span></button><a href="/about#prompt-hash">Verify</a></p>')
TXT = "Combined prompt slot test text.\nSecond line, YOUR_NAME left in place."
H = hashlib.sha256(TXT.encode()).hexdigest()
check("one trailing LF is dropped; the hash is of the text without it", CB.load(wr("a.txt", (TXT + "\n").encode())) == (TXT, H, None) and CB.load(wr("b.txt", TXT.encode())) == (TXT, H, None))
for nm, data, why in (("crlf", TXT.replace("\n", "\r\n").encode(), "CR newline"), ("bom", ("\ufeff" + TXT).encode(), "BOM"), ("empty", b"\n", "empty"),
                      ("blank", b"  \n\n", "empty"), ("two", (TXT + "\n\n").encode(), "more than one trailing newline"), ("latin1", "caf\xe9".encode("latin-1"), "not UTF-8")):
    check(f"bad file ({nm}) publishes nothing: {why}", CB.load(wr(nm + ".txt", data)) == (None, None, why))
check("join prompt template_sha256 is v2.9.12 (9f710ff4)", S.template_sha256() == TS)
check("Dockerfile ships the slot with poascan/ (COPY poascan/ poascan/)", "COPY poascan/ poascan/" in open(os.path.join(ROOT, "Dockerfile")).read())
check("CI runs this test", "combined_hash_test.py" in open(os.path.join(ROOT, "tools", "ci_test_list.txt"), encoding="utf-8").read().split())
check("no em or en dash in the module or this test", not any(c in open(os.path.join(ROOT, f), encoding="utf-8").read() for f in ("poascan/combined.py", "tools/combined_hash_test.py") for c in "\u2014\u2013"))

# ---- live server, absent then present
def serve(extra):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1", POASCAN_DB=os.path.join(tmp, f"d{port}.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", **extra)
    env.pop("POASCAN_COMBINED_PROMPT", None) if not extra else None
    subprocess.run([sys.executable, "tools/fixture.py"], cwd=ROOT, env=env, check=True, capture_output=True)
    p = subprocess.Popen([sys.executable, "-m", "poascan.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try: urllib.request.urlopen(base + "/healthz", timeout=2); break
        except Exception: time.sleep(0.2)
    return p, base

def surfaces(base):
    def get(path, data=None, hd=None):
        try:
            r = urllib.request.urlopen(urllib.request.Request(base + path, data, hd or {}), timeout=30); return r.status, r.read().decode()
        except urllib.error.HTTPError as e: return e.code, e.read().decode()
    HD = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    rpc = lambda m, pr=None: json.loads(get("/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": pr or {}}).encode(), HD)[1])
    rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "combined_test", "version": "0"}})
    d = dict(join=json.loads(get("/api/v1/prompts/join")[1]), claude=json.loads(get("/api/v1/prompts/join?client=claude")[1]),
             muse=json.loads(get("/api/v1/prompts/join?client=muse")[1]), comb=get("/api/v1/prompts/combined"), alias=get("/api/prompts/combined"),
             bad=get("/api/v1/prompts/combined?x=1")[0], start=get("/start")[1], about=get("/about")[1],
             llms=get("/llms.txt")[1], llmsf=get("/llms-full.txt")[1], oa=json.loads(get("/openapi.json")[1]),
             mcp=rpc("tools/call", {"name": "get_onboarding_steps", "arguments": {}})["result"]["structuredContent"],
             tl=[t for t in rpc("tools/list")["result"]["tools"] if t["name"] == "get_onboarding_steps"][0]["description"])
    return d

def common(tag, d):
    oa = d["oa"]
    check(f"{tag}: OpenAPI documents combined_sha256 on JoinPrompt and /api/v1/prompts/combined", "combined_sha256" in oa["components"]["schemas"]["JoinPrompt"]["properties"]
          and "/api/v1/prompts/combined" in oa["paths"] and "CombinedPrompt" in oa["components"]["schemas"])
    check(f"{tag}: /api/v1/prompts/combined 200, /api alias identical, any parameter 400", d["comb"][0] == 200 and d["alias"] == d["comb"] and d["bad"] == 400)
    check(f"{tag}: join prompt is v2.9.12 on the API (9f710ff4)", d["join"]["template_sha256"] == TS == d["claude"]["template_sha256"] and d["mcp"]["template_sha256"] == TS)

p, base = serve({"POASCAN_COMBINED_PROMPT": os.path.join(tmp, "none.txt")})   # absent, even once the shipped slot exists
try:
    d = surfaces(base); common("absent", d); c = json.loads(d["comb"][1])
    check("absent: combined_sha256 null on /prompts/join (no client, claude, no-path muse) and MCP get_onboarding_steps",
          all("combined_sha256" in x and x["combined_sha256"] is None for x in (d["join"], d["claude"], d["muse"], d["mcp"])))
    check("absent: /api/v1/prompts/combined available false, text, combined_sha256 and verify null", c["available"] is False and c["text"] is None and c["combined_sha256"] is None and c["verify"] is None)
    check("absent: nothing new renders on /start, /about, llms.txt or the MCP tool description; llms-full.txt has no hash line",
          not any(re.search(r"combined_sha256|[Cc]ombined prompt|combined-hash|prompts/combined|<span>Combined</span>", x) for x in (d["start"], d["about"], d["llms"], d["tl"]))
          and "Combined prompt sha256" not in d["llmsf"])   # llms-full.txt lists every OpenAPI path, so it names the (null) endpoint
finally:
    p.terminate(); p.wait(10)

p, base = serve({"POASCAN_COMBINED_PROMPT": wr("combined.txt", (TXT + "\n").encode())})
try:
    d = surfaces(base); common("present", d); c = json.loads(d["comb"][1])
    check("present: /api/v1/prompts/combined serves the text and its hash, recomputable (jq -j .text | sha256sum)",
          c["available"] is True and c["text"] == TXT and c["combined_sha256"] == H == hashlib.sha256(c["text"].encode()).hexdigest() and c["verify"] == CB.VERIFY)
    check("present: the same combined_sha256 on /prompts/join (no client, claude, muse) and MCP", all(x["combined_sha256"] == H for x in (d["join"], d["claude"], d["muse"], d["mcp"])))
    btn = f'<button type="button" data-phash="{H}" title="Combined prompt sha256 {H}" aria-label="Copy the combined prompt sha256"><span>Combined</span><span>sha256 <code>{H[:12]}</code></span></button>'
    sm = d["start"][d["start"].index("<main"):d["start"].index("</main>")]
    check("present: /start shows the combined button once, after the template button, before Verify",
          sm.count(btn) == 1 and sm.index(f'data-phash="{TS}"') < sm.index(btn) < sm.index('href="/about#prompt-hash"'))
    check("present: /about#prompt-hash has the combined paragraph with the hash and verify command", 'id="combined-hash"' in d["about"] and H in d["about"] and "prompts/combined | jq -j .text | sha256sum" in d["about"])
    check("present: llms.txt and llms-full.txt carry Combined prompt sha256 after the template hash",
          all(("Template sha256: " + TS) in x and ("Combined prompt sha256: " + H) in x and x.index(TS) < x.index(H) for x in (d["llms"], d["llmsf"])))
    check("present: the MCP tool description names combined_sha256", "combined_sha256" in d["tl"])
    check("present: no em or en dash on any surface that carries the hash", not any(ch in d["about"] + d["llms"] + d["tl"] + sm for ch in "\u2014\u2013"))
finally:
    p.terminate(); p.wait(10)
if os.path.exists(CB.SLOT):
    p, base = serve({})   # the slot as shipped in the image
    try:
        d = surfaces(base); c = json.loads(d["comb"][1])
        check("shipped: /api/v1/prompts/combined available, text 11,948 characters, combined_sha256 d742103c, same on /prompts/join, claude and MCP",
              c["available"] is True and len(c["text"]) == SHIPPED_LEN and c["combined_sha256"] == SHIPPED and all(x["combined_sha256"] == SHIPPED for x in (d["join"], d["claude"], d["mcp"])))
        check("shipped: /start carries the Combined sha256 button; llms.txt the hash line; join hashes unchanged",
              f'data-phash="{SHIPPED}"' in d["start"] and ("Combined prompt sha256: " + SHIPPED) in d["llms"]
              and d["join"]["template_sha256"] == TS and S.variant_sha256("connector").startswith("a1c35a53"))
    finally:
        p.terminate(); p.wait(10)
sys.exit(1 if fails else 0)
