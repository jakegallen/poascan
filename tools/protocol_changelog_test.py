"""WS16 protocol changelog capture (POASCAN_PROTOCOL_CHANGES, default off): the pure ATX-heading reader and diff, the
changelog_ref resolver (release copy, else a linked active notice), and the doc_check path that stores changed headings
as doc_changes on the newest release row when a new release is recorded. Also the flag-off guarantee: no doc read, no
doc_changes key, /api/protocol byte-identical. Usage: python3 tools/protocol_changelog_test.py (temp database, no network)."""
import os, sys, tempfile, time, hashlib
os.environ.setdefault("POASCAN_DB", os.path.join(tempfile.mkdtemp(), "t.db"))
os.environ.setdefault("POA_BASE", "http://127.0.0.1:9")
os.environ.setdefault("POASCAN_INDEXER", "0")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..")); sys.path.insert(0, HERE)
from poascan import db, protocol as PT

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

GO_V1 = "# PoA\n\nintro\n\n## Mining\nrun it\n\n## Grading\nessays\n\n```\n# not a heading\n```\n\n### Payouts\n"
GO_V2 = "# PoA\n\nintro\n\n## Mining\nrun it\n\n## Grading\nessays\n\n## Swaps\nnew section\n\n### Payouts\n"
SKILL_V1 = "# Skill\n\n## Self custody\nsteps\n"


class Fake:
    """Stands in for minepoa: per path, the bytes served (ETag from their sha); logs every request. GET only; a matching
    If-None-Match answers 304."""
    def __init__(self, files):
        self.files, self.log = dict(files), []
    def _tag(self, body): return '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
    def __call__(self, path, method="GET", headers=None):
        headers = headers or {}; self.log.append((path, method, dict(headers)))
        body = self.files[path]; tag = self._tag(body); hd = {"ETag": tag, "Content-Length": str(len(body))}
        if method == "GET" and headers.get("If-None-Match") == tag: return 304, hd, b""
        return 200, hd, body


def main():
    db.init()

    # ---- pure: ATX heading reader (fenced code skipped, leading spaces up to 3, trailing hashes trimmed) ----
    h = PT.doc_headings(GO_V1)
    check("doc_headings reads ATX levels in order", h == ["# PoA", "## Mining", "## Grading", "### Payouts"])
    check("doc_headings skips a heading inside a fenced code block", "# not a heading" not in h)
    check("doc_headings: indented up to 3 spaces, 4+ is code", PT.doc_headings("   ## Kept\n    ## Dropped\n") == ["## Kept"])
    check("doc_headings trims trailing hashes and collapses spaces", PT.doc_headings("##   Spaced   Title  ##\n") == ["## Spaced Title"])

    # ---- pure: heading delta ----
    d = PT.diff_doc_headings(GO_V1, GO_V2)
    check("diff_doc_headings: added Swaps, removed nothing-else", d == {"added": ["## Swaps"]})
    check("diff on identical text is None", PT.diff_doc_headings(GO_V1, GO_V1) is None)
    check("diff ignores reordering", PT.diff_doc_headings("# A\n## B\n", "## B\n# A\n") is None)
    check("delta caps each side at DOC_SAMPLE", (lambda x: len(x["added"]) == PT.DOC_SAMPLE)(
        PT._heading_delta([], ["## H%d" % i for i in range(PT.DOC_SAMPLE + 10)])))

    # ---- pure: changelog_ref resolver ----
    check("changelog_ref: the release copy wins", PT.changelog_ref_from({"version": "v9", "changelog_ref": "own-ref"}, {"active": [{"url": "x"}]}) == "own-ref")
    check("changelog_ref: a notice that names the version links one",
          PT.changelog_ref_from({"version": "v0.158.2"}, {"active": [{"msg": "release v0.158.2 notes", "url": "https://minepoa.com/cl/158"}]}) == "https://minepoa.com/cl/158")
    check("changelog_ref: a notice not naming the version does not match",
          PT.changelog_ref_from({"version": "v0.158.2"}, {"active": [{"msg": "unrelated", "url": "https://x"}]}) is None)
    check("changelog_ref: none anywhere is None", PT.changelog_ref_from({"version": "v9"}, {}) is None)

    # ---- flag off: no read, no doc_changes, byte-identical rows ----
    PT.DOC_CHANGES = False
    srv = Fake({"/go.md": GO_V1.encode(), "/skill.md": SKILL_V1.encode()})
    check("flag off: doc_check is a no-op returning None", PT.doc_check(int(time.time()), http=srv) is None)
    check("flag off: nothing fetched", srv.log == [])
    check("flag off: no row carries a doc_changes key", all("doc_changes" not in e for e in PT.events()))
    check("flag off: meta has no docs block", not PT.meta().get("docs"))

    # ---- flag on: first call is a baseline (no delta), a later change lands on the release row ----
    PT.DOC_CHANGES = True
    NOW = int(time.time())
    srv = Fake({"/go.md": GO_V1.encode(), "/skill.md": SKILL_V1.encode()})
    check("baseline run returns no delta", PT.doc_check(NOW, http=srv) is None)
    check("baseline run fetched both docs with a GET", sorted(p for p, _, _ in srv.log) == ["/go.md", "/skill.md"])
    check("baseline stored headings for both docs", set((PT.meta().get("docs") or {})) == {"go", "skill"})
    check("baseline added no doc_changes to any row", all("doc_changes" not in e for e in PT.events()))

    srv.files["/go.md"] = GO_V2.encode()   # go.md changes; skill.md stays (served 304)
    srv.log.clear()
    delta = PT.doc_check(NOW + 60, http=srv)
    check("change run returns a delta for go only", delta == {"go": {"added": ["## Swaps"]}})
    check("unchanged skill.md answered 304 via If-None-Match", any(p == "/skill.md" and h.get("If-None-Match") for p, _, h in srv.log))
    rel = [e for e in PT.events("release") if e["release_version"] == "v1.1.2-carveout2"]
    check("doc_changes landed on the current release row", rel and rel[0].get("doc_changes") == {"go": {"added": ["## Swaps"]}})
    check("the release keeps its own changelog_ref", rel and rel[0].get("changelog_ref") == PT.SEED_RELEASE["changelog_ref"])

    # ---- the allowlist still refuses an off-list path ----
    try:
        PT._http("/etc/passwd"); check("allowlist rejects a non-listed path", False)
    except ValueError:
        check("allowlist rejects a non-listed path", True)
    except Exception:
        check("allowlist rejects a non-listed path", False)

    print(("\nFAILURES: " + ", ".join(fails)) if fails else "\nall ok")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
