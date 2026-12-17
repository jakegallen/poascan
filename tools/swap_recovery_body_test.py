"""Swap body recovery (poascan/swap/indexer.py + poascan/server.py archived_tx, flag POASCAN_SWAP_RECOVERY): a swap
offer or fill POAScan has listed but whose node body it cannot serve on /api/v1/tx still has the body POAScan stored
while indexing it (swap_events.json). The archive fallback fills a thin (epoch-only) body from that stored copy and
says where it came from. Flag off, archived_tx is byte-identical to today (this test checks the pure helpers; the flag
gate lives in archived_tx and is skipped entirely when off). Pure and keyless: _parse_stored_body, is_thin_archive and
recover_archive_body take their input directly, and recovered_body is driven through a stubbed host read, no database
and no network. Usage: python3 tools/swap_recovery_body_test.py"""
import os, sys, json, tempfile

os.environ["POASCAN_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")   # any read we did not expect would need this; we stub the one we do
os.environ.setdefault("POA_BASE", "http://127.0.0.1:9")              # minepoa.com unreachable: an unexpected read fails loudly
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from poascan.swap import indexer as I

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

# ---- _parse_stored_body ----
check("parse: a dict body parses", I._parse_stored_body(json.dumps({"type": "swap-offer", "want": {"amount": 5}})) == {"type": "swap-offer", "want": {"amount": 5}})
check("parse: already a dict passes through", I._parse_stored_body({"a": 1}) == {"a": 1})
check("parse: None is None", I._parse_stored_body(None) is None)
check("parse: empty string is None", I._parse_stored_body("") is None)
check("parse: empty dict is None", I._parse_stored_body("{}") is None)
check("parse: truncated JSON (20000-char cap) is None", I._parse_stored_body('{"want": {"amount": 5') is None)
check("parse: a JSON list is None", I._parse_stored_body("[1,2,3]") is None)
check("parse: a JSON number is None", I._parse_stored_body("42") is None)

# ---- is_thin_archive ----
check("thin: epoch only is thin", I.is_thin_archive({"epoch": 7}) is True)
check("thin: epoch and answer is thin", I.is_thin_archive({"epoch": 7, "answer": "x"}) is True)
check("thin: empty dict is thin", I.is_thin_archive({}) is True)
check("thin: non-dict is thin", I.is_thin_archive(None) is True)
check("thin: a want field is not thin", I.is_thin_archive({"epoch": 7, "want": {}}) is False)
check("thin: parents is not thin", I.is_thin_archive({"epoch": None, "parents": []}) is False)

# ---- recover_archive_body (pure merge) ----
stored = {"type": "swap-offer", "want": {"amount": 5, "to": "addr"}, "parents": ["p1"]}
body, rec = I.recover_archive_body({"epoch": 9}, stored)
check("recover: thin + stored recovers", rec is True)
check("recover: stored fields come through", body.get("want") == {"amount": 5, "to": "addr"} and body.get("parents") == ["p1"])
check("recover: archived epoch is kept", body.get("epoch") == 9)
check("recover: epoch None is kept, not dropped", I.recover_archive_body({"epoch": None}, stored)[0]["epoch"] is None and "epoch" in I.recover_archive_body({"epoch": None}, stored)[0])
check("recover: sampled answer carried when stored has none", I.recover_archive_body({"epoch": 9, "answer": "txt"}, stored)[0].get("answer") == "txt")
check("recover: stored answer wins over the sampled one", I.recover_archive_body({"epoch": 9, "answer": "sampled"}, dict(stored, answer="real"))[0].get("answer") == "real")
nb, nr = I.recover_archive_body({"epoch": 9, "want": {}}, stored)
check("recover: a body that is not thin is left unchanged", nr is False and nb == {"epoch": 9, "want": {}})
check("recover: no stored body leaves the thin body unchanged", I.recover_archive_body({"epoch": 9}, None) == ({"epoch": 9}, False))
check("recover: an empty stored body does not recover", I.recover_archive_body({"epoch": 9}, {}) == ({"epoch": 9}, False))
check("recover: the thin body is not mutated", (lambda t: (I.recover_archive_body(t, stored), t == {"epoch": 9})[1])({"epoch": 9}) is True)

# ---- recovered_body (host read stubbed; no database) ----
calls = []
def stub(sql, args=None):
    calls.append((sql, args))
    tid = (args or (None,))[0]
    return {"json": json.dumps(stored)} if tid == "known" else ({"json": ""} if tid == "empty" else None)
I.H.q1 = stub
check("recovered_body: a known txid returns the stored body", I.recovered_body("known") == stored)
check("recovered_body: an unknown txid is None", I.recovered_body("missing") is None)
check("recovered_body: a stored empty json is None", I.recovered_body("empty") is None)
check("recovered_body: a blank txid reads nothing and is None", I.recovered_body("") is None and len(calls) == 3)
def boom(*a, **k): raise RuntimeError("db down")
I.H.q1 = boom
check("recovered_body: a read error is swallowed to None", I.recovered_body("known") is None)

print(("\nFAILED: " + ", ".join(fails)) if fails else "\nall swap body recovery checks passed")
sys.exit(1 if fails else 0)
