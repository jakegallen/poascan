"""Every /api/params key has a Protocol label or is on purpose left raw (1.26.437). Reads the live key list from POAScan's
own mirror (POASCAN_PARAMS_URL, default https://poascan.io/api/v1/params; one small GET, never minepoa.com). A key that is
neither labeled by netfacts.params_extra (or folded into another row, netfacts.FOLDED) nor listed in
tools/params_baseline.json fails, so a new minepoa param cannot ship unlabeled. Each labeled key's label shows on the
Network facts card the Protocol tab uses. Offline: the live read is skipped with a note and the fixture checks still run.
Usage: python3 tools/params_label_test.py"""
import json, os, sys, tempfile, urllib.request
os.environ.update(POASCAN_DB=os.path.join(tempfile.mkdtemp(), "pl.db"), POASCAN_INDEXER="0", POA_BASE="http://127.0.0.1:9", POASCAN_MAINTENANCE="0")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
from poascan import db, analytics as A, netfacts as NF
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)
db.init()
BASE = set(json.load(open(os.path.join(HERE, "params_baseline.json")))["keys"])
URL = os.environ.get("POASCAN_PARAMS_URL", "https://poascan.io/api/v1/params")

def unlabeled(p):
    lab = {x["key"] for x in NF.params_extra(p)}
    return sorted(k for k in p if k != "meta" and k not in lab and k not in NF.FOLDED and k not in BASE)

# fixture: a new key with no label fails, a labeled or baseline key passes
check("a new unlabeled key is caught", unlabeled({"K": 5, "brand_new_from_epoch": 140}) == ["brand_new_from_epoch"])
check("baseline and labeled keys pass", unlabeled({"K": 5, "att_disk_guard_from_height": 1756020, "att_cap_skip_verifiers": []}) == [])
_rl = {x["key"]: x for x in NF.params_extra({"release_on_att_from_ts": 1796500800, "att_loose_off_from_epoch": 167})}
check("v0.155 keys are labeled (batch release time, log store epoch)", set(_rl) == {"release_on_att_from_ts", "att_loose_off_from_epoch"} and _rl["att_loose_off_from_epoch"]["text"] == "E167" and _rl["att_loose_off_from_epoch"]["label"] == "Log store" and _rl["release_on_att_from_ts"]["text"] == "Dec 05 20:00 UTC")
check("v0.155 keys ignore a non-number", not NF.params_extra({"release_on_att_from_ts": "x", "att_loose_off_from_epoch": True}))
_sv = {x["key"]: x for x in NF.params_extra({"swap_v2_from_ts": 1797024600, "swap_v2_deadfill_from_ts": 1797024600, "swap_v2_payer_bind_from_ts": 1797024600,
    "swap_v2_attest_window_s": 3600, "swap_v2_settle_grace_s": 3600, "swap_v2_att_skew_s": 600, "external_final_k": 3, "external_final_attesters": "established",
    "cp_fallback_from_height": 3047305})}
check("v0.158.3 keys are labeled (swap v2, external finality, CP fallback)", set(_sv) == {"swap_v2_from_ts", "external_final_k", "cp_fallback_from_height"}
      and _sv["swap_v2_from_ts"]["text"] == "Dec 11 21:30 UTC · 1h attest · 1h grace · 10m skew" and _sv["external_final_k"]["text"] == "3 · established"
      and _sv["cp_fallback_from_height"]["text"] == "H3,047,305")
check("v0.158.3 keys ignore a non-number", not NF.params_extra({"swap_v2_from_ts": "x", "external_final_k": True, "cp_fallback_from_height": 1.5}))
_cw = {x["key"]: x for x in NF.params_extra({"ceiling_settled_work_from_epoch": 204})}
check("v0.159.0 ceiling key is labeled (E204)", set(_cw) == {"ceiling_settled_work_from_epoch"} and _cw["ceiling_settled_work_from_epoch"]["text"] == "E204" and _cw["ceiling_settled_work_from_epoch"]["label"] == "Ceiling counts late work from")
check("v0.159.0 ceiling key ignores a non-number", not NF.params_extra({"ceiling_settled_work_from_epoch": True}))
_jg = {x["key"]: x for x in NF.params_extra({"join_gate_from_epoch": 248, "join_grandfather_extra": [], "join_max_attempts": 3,
    "join_ticket_skew_s": 120, "join_void_after_s": 3600, "join_ticket_key": "poa1fixture"})}
check("E248 join-gate keys are labeled", set(_jg) == {"join_gate_from_epoch", "join_grandfather_extra", "join_max_attempts", "join_ticket_skew_s", "join_void_after_s"}
      and _jg["join_gate_from_epoch"]["label"] == "Join gate" and _jg["join_gate_from_epoch"]["text"] == "E248"
      and _jg["join_grandfather_extra"]["label"] == "Grandfather extra" and _jg["join_grandfather_extra"]["text"] == "0"
      and _jg["join_max_attempts"]["label"] == "Max attempts" and _jg["join_max_attempts"]["text"] == "3"
      and _jg["join_ticket_skew_s"]["label"] == "Ticket skew" and _jg["join_ticket_skew_s"]["text"] == "2m"
      and _jg["join_void_after_s"]["label"] == "Void after" and _jg["join_void_after_s"]["text"] == "1h")
check("join_ticket_key is baselined, not labeled", "join_ticket_key" in BASE and "join_ticket_key" not in _jg)
check("E248 join-gate keys ignore a non-number", not NF.params_extra({"join_gate_from_epoch": True, "join_grandfather_extra": 1,
    "join_max_attempts": "x", "join_ticket_skew_s": True, "join_void_after_s": 1.5, "join_ticket_key": "poa1fixture"}))
check("FOLDED keys point at a labeled key", all(v in {x["key"] for x in NF.params_extra({v: 1})} for v in NF.FOLDED.values()))
check("baseline holds no labeled key", not (BASE & {x["key"] for x in NF.params_extra({k: 1 for k in BASE})}))

live = None
try:
    req = urllib.request.Request(URL, headers={"User-Agent": "poascan-ci/params-label-check", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r: live = json.load(r)
except Exception as e:
    print(f"note: live params not read ({type(e).__name__}); fixture checks only")
if isinstance(live, dict) and live:
    miss = unlabeled(live)
    check(f"every live /api/params key is labeled or baselined (missing: {', '.join(miss) or 'none'})", not miss)
    db.put_blob("params", live); A._cache.clear()
    h = NF.render_card()
    rows = NF.params_extra(live)
    check(f"each label shows on the Protocol facts card ({len(rows)} rows)", all(x["label"] in h for x in rows))
    check("no em or en dash in the rows", not any(d in json.dumps(rows, ensure_ascii=False) for d in ("\u2014", "\u2013")))
    tk = live.get("join_ticket_key")
    check("join ticket key is not rendered on the Protocol facts card", not (isinstance(tk, str) and tk and tk in h))
print("\n" + (f"{len(fails)} failed" if fails else "all passed")); sys.exit(1 if fails else 0)
