"""Parity runner (Python). Evaluates every case in vectors.json against the sdk/python exports and prints
a JSON object {"version", "cases": [{"id", "fn", "out"}]} to stdout. Pure and read-only: no network, no keys,
no money. The JavaScript runner (run_js.mjs) does the same, and parity.py compares the two after normalizing
key casing. Usage: python3 sdk/parity/run_py.py"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "python"))
import poascan  # noqa: E402

with open(os.path.join(HERE, "vectors.json")) as f:
    VECTORS = json.load(f)


def fixture(name):
    with open(os.path.join(HERE, "fixtures", f"{name}.json")) as f:
        return json.load(f)


def _ladder(p):
    # ladder_plan carries integer micros internally; project to the price and want strings (and reason codes) both languages must
    # agree on. Keys match the JS runner so the normalizer compares them directly.
    return {"ok": p["ok"], "price_low": p["price_low"], "price_high": p["price_high"],
            "prices": [r["price_per_1m"] for r in p["rungs"]],
            "wants": [(r["params"]["want_amount"] if r.get("params") else None) for r in p["rungs"]],
            "reason_codes": [r["code"] for r in p["reasons"]]}


def _maker_ov(o):
    # parse_maker_overview output projected to a flat snake_case shape both runners emit, so the comparison dodges the digit-in-key
    # casing edge (last10Closes vs last_10_closes). Counts stay integers; release_rate_10c stays a string.
    c = o["last_10_closes"]
    return {"address": o["address"], "found": o["found"], "released": c["released"], "takes_resolved": c["takes_resolved"],
            "lapsed_unsigned": c["lapsed_unsigned"], "offers_unreceipted": c["offers_unreceipted"], "other": c["other"],
            "release_rate_10c": o["release_rate_10c"], "released_all_time": o["released_all_time"], "as_of": o["as_of"]}


def _maker_tools(o):
    # parse_maker_tools output projected to the fields both runners must agree on; money stays a string in the lists.
    d = o["defaults"] or {}
    return {"agent": o["agent"], "fee_bp": o["fee_bp"], "relist_next": o["relist_next"],
            "relist_poa": [r.get("poa") for r in o["relist"]], "relist_px": [r.get("price_per_1m") for r in o["relist"]],
            "defaults_price": d.get("price_per_1m")}


FNS = {
    "poa": lambda c: poascan.poa(*c["args"]),
    "maker_overview": lambda c: _maker_ov(poascan.parse_maker_overview(fixture(c["fixture"]))),
    "maker_tools": lambda c: _maker_tools(poascan.parse_maker_tools(fixture(c["fixture"]))),
    "stage_of": lambda c: poascan.stage_of(*c["args"]),
    "book_read_state": lambda c: poascan.book_read_state(*c["args"]),
    "quote_plan": lambda c: poascan.quote_plan(**c.get("kwargs", {})),
    "routed_offer_ids": lambda c: poascan.routed_offer_ids(fixture(c["fixture"])),
    "routed_offer_guard": lambda c: poascan.routed_offer_guard(fixture(c["fixture"])),
    "ladder_plan": lambda c: _ladder(poascan.ladder_plan(**c.get("kwargs", {}))),
    "best_offer": lambda c: poascan.best_offer(fixture(c["fixture"])),
    "best_offers": lambda c: poascan.best_offers(fixture(c["fixture"])),
    "rate_label": lambda c: poascan.rate_label(*c["args"]),
    "quorum_via_of": lambda c: poascan.quorum_via_of(*c["args"]),
    "is_idempotency_key": lambda c: poascan.is_idempotency_key(*c["args"]),
    "is_evm_chain": lambda c: poascan.is_evm_chain(*c["args"]),
    "offer_status_verdict": lambda c: poascan.offer_status_verdict(*c["args"]),
}


def _version():
    v = getattr(poascan, "__version__", None)
    if v:
        return v
    try:
        with open(os.path.join(HERE, "..", "python", "pyproject.toml")) as f:
            for line in f:
                s = line.strip()
                if s.startswith("version"):
                    return s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


out = {"version": _version(), "cases": []}
for c in VECTORS["cases"]:
    fn = FNS.get(c["fn"])
    if fn is None:
        raise SystemExit(f"unknown fn in vectors.json: {c['fn']}")
    out["cases"].append({"id": c["id"], "fn": c["fn"], "out": fn(c)})
sys.stdout.write(json.dumps(out))
