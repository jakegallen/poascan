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


def _maker_plan(p):
    # maker_offer_plan(v2=...) projected to the v2 fields and the flattened request both runners must agree on. Money stays a string.
    req = p.get("request") or {}
    q = req.get("query") or req.get("body") or {}
    return {"ok": p["ok"], "version": p.get("version"), "release": p.get("release"), "custody_mode": p.get("custody_mode"),
            "req_custody": req.get("custody"), "req_path": req.get("path"), "req_amount": q.get("amount"), "req_asset": q.get("asset"),
            "req_chain": q.get("chain"), "req_want": q.get("want_amount"), "req_ttl": q.get("ttl"), "req_expires": q.get("expires_ts"),
            "req_v": q.get("v"), "req_release": q.get("release"), "req_has_idem_slot": "headers" in req,
            "min_give_amount": (p.get("min_give") or {}).get("amount"), "min_want_amount": (p.get("min_want") or {}).get("amount"),
            "reason_codes": [r["code"] for r in p["reasons"]], "warning_codes": [r["code"] for r in p["warnings"]]}


def _maker_ov(o):
    # parse_maker_overview output projected to a flat shape both runners emit. Every field is a string, integer, boolean or None
    # (no raw float), so the two languages serialize the same bytes.
    c = o["counts"]
    return {"address": o["address"], "found": o["found"], "offers": c["offers"], "open": c["open"],
            "filled": c["filled"], "closed": c["closed"], "fill_rate": o["fill_rate"], "median_fill_s": o["median_fill_s"],
            "thin": o["thin"], "basis": o["basis"], "first_ts": o["first_ts"], "last_ts": o["last_ts"], "thin_below": o["thin_below"]}


def _maker_tools(o):
    # parse_maker_tools output projected to the fields both runners must agree on; money and prices stay strings in the lists.
    return {"agent": o["agent"], "fee_bp": o["fee_bp"], "relist_next": o["relist_next"],
            "relist_poa": [r.get("poa") for r in o["relist"]], "relist_want": [r.get("want_amount") for r in o["relist"]],
            "relist_suggested": [r.get("suggested_price") for r in o["relist"]], "stats_fill_rate": [s.get("fill_rate") for s in o["stats"]],
            "stats_median_px": [s.get("median_fill_px") for s in o["stats"]], "composer_pairs": [c.get("pair") for c in o["composer"]]}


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
    "maker_plan": lambda c: _maker_plan(poascan.maker_offer_plan(**c.get("kwargs", {}))),
    # S1 (SDK 0.9.0) read-only market normalizers over the pinned POASwap 1.1.25 bodies. Pure: no socket, no key, no money.
    "fx_rate": lambda c: poascan.fx_rate(fixture(c["fixture"]) if c.get("fixture") else c["args"][0]),
    "recent_trades": lambda c: poascan.recent_trades(fixture(c["fixture"])),
    "best_quote": lambda c: poascan.best_quote(fixture(c["fixture"])),
    "book_cost": lambda c: poascan.book_cost(fixture(c["fixture"]), (c.get("kwargs") or {}).get("pair")),
    "best_offer": lambda c: poascan.best_offer(fixture(c["fixture"])),
    "best_offers": lambda c: poascan.best_offers(fixture(c["fixture"])),
    "fresh_health": lambda c: poascan.fresh_health(fixture(c["fixture"])),
    "fast_index": lambda c: poascan.fast_index(fixture(c["fixture"])),
    "price_fields": lambda c: poascan.price_fields(fixture(c["fixture"])),
    "book_deltas": lambda c: poascan.book_deltas(fixture(c["fixture"])),
    "delta_stream_event": lambda c: poascan.delta_stream_event(c["args"][0]),
    "pending_swaps": lambda c: poascan.pending_swaps(fixture(c["fixture"])),
    "rate_label": lambda c: poascan.rate_label(*c["args"]),
    "quorum_via_of": lambda c: poascan.quorum_via_of(*c["args"]),
    "is_idempotency_key": lambda c: poascan.is_idempotency_key(*c["args"]),
    "is_evm_chain": lambda c: poascan.is_evm_chain(*c["args"]),
    "offer_status_verdict": lambda c: poascan.offer_status_verdict(*c["args"]),
    # S9 part 1 swap guards. units is projected to a string so int (Python) and BigInt (JS) compare equal.
    "swap_ask": lambda c: _swap_ask(c.get("kwargs", {})),
    "swap_ttl": lambda c: _swap_ttl(poascan.validate_swap_ttl(c["args"][0])),
    "swap_offer": lambda c: _swap_offer(c.get("kwargs", {})),
    "is_swap_v2": lambda c: poascan.is_swap_v2_offer(c["args"][0]),
    # WS33 item 1: the spendable precedence projected to the fields both runners agree on (numbers compare with tolerance).
    "spendable_pick": lambda c: _spendable_pick(c.get("kwargs", {})),
    # S11.5 item 5 v2 want minimum and cancel grace.
    "swap_v2_min_want": lambda c: _swap_v2_min_want(c.get("kwargs", {})),
    "swap_v2_min_give": lambda c: _swap_v2_min_give(c.get("kwargs", {})),
    "swap_v2_cancel_grace": lambda c: _swap_v2_cancel_grace(c.get("kwargs", {})),
    "v2_error_of": lambda c: poascan.v2_error_of(c["args"][0]),
    # S11.5 item 6 R1: the single-use ref pre-sign check.
    "v2_ref_spent_guard": lambda c: _ref_spent(c.get("kwargs", {})),
    "v2_pre_sign_guard": lambda c: _pre_sign(c.get("kwargs", {})),
    # S11.5 item 3 + extension item 8: the hosted v2 take split and the swap-take builder/reader.
    "hosted_v2_decision": lambda c: _hosted_decision(c.get("kwargs", {})),
    "classify_hosted_v2_reply": lambda c: _classify_hosted(c.get("kwargs", {})),
    "build_hosted_v2_swap_take": lambda c: _build_hosted_take(c.get("kwargs", {})),
    "read_hosted_v2_swap_take": lambda c: _read_hosted_take(c.get("kwargs", {})),
    # S11.5 extension item 10: dead-fill outcome reader.
    "v2_outcome": lambda c: _v2_outcome(c.get("kwargs", {})),
    # WS30 (SDK Swap v2 Round 11): the new pure helpers, projected to the stable fields both runners agree on.
    "payment_landed_mark": lambda c: poascan.payment_landed_mark(*c["args"]),
    "v2_status_gate": lambda c: _ws30_gate(c.get("kwargs", {})),
    "parse_start_agent": lambda c: _ws30_agent(c.get("kwargs", {})),
    "v2_fee_unlock": lambda c: _ws30_unlock(c.get("kwargs", {})),
    "read_v2_fee": lambda c: _ws30_read_fee(c.get("kwargs", {})),
    "read_v2_take": lambda c: _ws30_read_take(c.get("kwargs", {})),
    "v2_swap_row_fields": lambda c: _ws30_row(c.get("kwargs", {})),
    "read_swap_tx": lambda c: _ws30_read_tx(c.get("kwargs", {})),
    "v2_hung_take_recovery": lambda c: _ws30_hung(c.get("kwargs", {})),
    # WS32 (SDK alignment to minepoa v0.167.0-wal): the pure v1 pay gate, swap refusal table and self-custody intent reply reader.
    "receipt_pay_gate": lambda c: _ws32_gate(c.get("kwargs", {})),
    "read_swap_refusal": lambda c: _ws32_refusal(c.get("kwargs", {})),
    "read_self_custody_intent_reply": lambda c: _ws32_intent(c.get("kwargs", {})),
    # WS31 item 3b: the poascan-sdk/<version> User-Agent rule (pure, identical across languages for a caller-supplied UA).
    "sdk_user_agent": lambda c: poascan.sdk_user_agent(*c["args"]),
    # WS33 item 6: build_self_custody_fill refuses any v other than 2 with v2_unknown_version, in lockstep with JS.
    "self_custody_fill_guard": lambda c: _self_custody_fill_guard(c.get("kwargs", {})),
    # WS34 item 12: canonical number/undefined parity (the number comes from vectors.json, so both runners format one value).
    "poa_canonical": lambda c: poascan.poa_canonical(c["args"][0]),
    # WS34 item 11: the pure v2 fill offer-row safety classifier. now is seconds in the vector (Python uses seconds directly).
    "v2_fill_offer_row_reason": lambda c: poascan.v2_fill_offer_row_reason((c.get("kwargs") or {}).get("offer_row"), proof_chain=(c.get("kwargs") or {}).get("proof_chain"), now=(c.get("kwargs") or {}).get("now")),
    # WS35 item 3 + Addendum 2: the bundled-fee and quote helpers, projected to the stable fields both runners agree on.
    "r15_prepare_take_build": lambda c: _r15_prepare_build(c.get("kwargs") or {}),
    "r15_prepare_take_read": lambda c: _r15_prepare_read(c.get("kwargs") or {}),
    "r15_bundled_fee": lambda c: _r15_bundled_fee((c.get("kwargs") or {}).get("reply")),
    "r15_plan": lambda c: _r15_plan(c.get("kwargs") or {}),
    "r15_bundled_shape": lambda c: _r15_bundled_shape(c.get("kwargs") or {}),
    "r15_fee_next_step": lambda c: {"next": poascan.v2_fee_next_step(plan=(c.get("kwargs") or {}).get("plan"), fee_check=(c.get("kwargs") or {}).get("fee_check"), payment_landed=(c.get("kwargs") or {}).get("payment_landed"))["next"]},
    "r15_swaps_quote": lambda c: _r15_swaps_quote(c.get("kwargs") or {}),
    # WS37 Round 17 item 7: the unsigned bundled Solana serializer and the explicit payer option, projected to the fields both runners agree on.
    "r17_serialize_bundled": lambda c: _r17_serialize(c.get("kwargs") or {}),
    "r17_plan_payer": lambda c: _r17_plan_payer(c.get("kwargs") or {}),
    # WS39 Round 19 item 1 to 3: the self-custody signed fill, projected to the stable fields both runners agree on. The signing text is
    # the canonical JSON of the unsigned envelope, so a byte-identical signing_text proves JS and Python build the same envelope.
    "ws39_validate_signed_fill": lambda c: _ws39_validate_signed_fill(c.get("kwargs") or {}),
    "ws39_fill_envelope": lambda c: _ws39_fill_envelope(c.get("kwargs") or {}),
    "ws39_self_custody_take": lambda c: _ws39_self_custody_take(c.get("kwargs") or {}),
    "ws39_take": lambda c: _ws39_take(c.get("kwargs") or {}),
    "ws39_plan": lambda c: _ws39_plan(c.get("kwargs") or {}),
}


def _ws39_validate_signed_fill(k):
    r = poascan.validate_v2_signed_fill(k.get("fill"))
    return {"ok": r["ok"], "codes": [i["code"] for i in r["issues"]]}


def _ws39_fill_envelope(k):
    b = poascan.build_v2_fill_envelope(None, offer=k.get("offer"), from_=k.get("from"), proof=k.get("proof"),
                                       nonce=k.get("nonce"), cid=k.get("cid"), ts=k.get("ts"))
    return {"ok": b.get("ok"), "submit_path": b.get("submit", {}).get("path") if isinstance(b.get("submit"), dict) else None,
            "signing_text": b.get("signing_text"), "nonce": b.get("nonce"), "cid": b.get("cid")}


def _ws39_self_custody_take(k):
    try:
        b = poascan.build_v2_self_custody_take(fill=k.get("fill"), idempotency_key=k.get("idempotency_key"),
                                               allow_unsigned_envelope=k.get("allow_unsigned_envelope", False))
        f = b["body"]["fill"]
        off = f.get("offer") if isinstance(f, dict) else None
        return {"ok": True, "path": b["path"], "fallback_path": b["fallback"]["path"], "body_offer": off}
    except Exception:
        return {"ok": False, "path": None, "fallback_path": None, "body_offer": None}


def _ws39_take(k):
    try:
        b = poascan.build_v2_take(offer=k.get("offer"), signed_tx=k.get("signed_tx"), fill=k.get("fill"), payer=k.get("payer"),
                                  chain=k.get("chain"), idempotency_key=k.get("idempotency_key"),
                                  allow_unsigned_envelope=k.get("allow_unsigned_envelope", False))
        return {"ok": True, "path": b["path"], "body_keys": sorted(b["body"].keys()),
                "has_fill": "fill" in b["body"], "has_signed_tx": "signed_tx" in b["body"]}
    except Exception:
        return {"ok": False, "path": None, "body_keys": [], "has_fill": False, "has_signed_tx": False}


def _ws39_plan(k):
    p = poascan.plan_v2_self_custody_take(offer=k.get("offer"), fill=k.get("fill"), signed_tx=k.get("signed_tx"),
                                          payer=k.get("payer"), chain=k.get("chain"), idempotency_key=k.get("idempotency_key"),
                                          maker=k.get("maker"), verified_payer=k.get("verified_payer"),
                                          node_time=k.get("node_time"), route=k.get("route", "self-custody"))
    return {"ok": p["ok"], "route": p["route"], "has_request": p["request"] is not None,
            "poll_intent": p["poll_paths"]["intent"], "poll_offer": p["poll_paths"]["offer"],
            "maker_ok": p["checks"]["maker_distinct"]["ok"], "payer_ok": p["checks"]["payer_verified"]["ok"],
            "ts_ok": p["checks"]["ts_fresh"]["ok"], "fee_next": p["fee"]["next"]}


def _r17_serialize(k):
    # via_plan routes the reply through plan_v2_take_payment first, so the plan input path is covered too.
    input_ = poascan.plan_v2_take_payment(k.get("reply"), bundled_fee=True, payer=k.get("payer")) if k.get("via_plan") else k.get("reply")
    o = poascan.serialize_v2_bundled_tx(input_, recent_blockhash=k.get("recent_blockhash"), payer=k.get("payer"))
    return {"ok": o["ok"], "transaction": o["transaction"], "message": o["message"], "want_lamports": o["want"]["lamports"],
            "fee_lamports": o["fee"]["lamports"], "offer": o["offer"], "payer": o["payer"]}


def _r17_plan_payer(k):
    # payer_hint names the per-language function, so compare a boolean (identical across languages), not the free text.
    p = poascan.plan_v2_take_payment(k.get("reply"), bundled_fee=True, payer=k.get("payer"))
    return {"payer": p.get("fee_check", {}).get("payer"), "has_payer_hint": isinstance(p.get("payer_hint"), str)}


def _r15_prepare_build(k):
    b = poascan.build_v2_prepare_take(offer=k.get("offer"), taker=k.get("taker"), payer=k.get("payer"))
    return {"method": b["method"], "path": b["path"], "body": b["body"]}


def _r15_prepare_read(k):
    r = poascan.read_v2_prepare_take(k.get("reply"), status=k.get("status"))
    return {"ok": r["ok"], "gated": r["gated"], "bundled_fee_supported": r["bundled_fee_supported"], "method": r["method"], "chain": r["chain"], "code": r["code"]}


def _r15_bundled_fee(reply):
    d = poascan.read_v2_bundled_fee(reply)
    return {"supported": d["supported"], "want_to": d["want_to"], "want_lamports": d["want_lamports"], "fee_vault": d["fee_vault"], "fee_lamports": d["fee_lamports"], "memo": d["memo"], "reason": d["reason"]}


def _r15_plan(k):
    p = poascan.plan_v2_take_payment(k.get("reply"), bundled_fee=k.get("bundled_fee", False))
    return {"mode": p["mode"], "fee_step": p["fee_step"], "bundled_fee_supported": p.get("bundled_fee_supported"), "reason": p.get("reason")}


def _r15_bundled_shape(k):
    v = poascan.check_v2_bundled_fee_shape(payment_b64=k.get("payment"), want=k.get("want"), fee_leg=k.get("fee_leg"), taker=k.get("taker"), offer=k.get("offer"))
    return {"ok": v["ok"], "reason": v["reason"], "want_lamports": v["want"]["lamports"] if v["want"] else None, "fee_lamports": v["fee"]["lamports"] if v["fee"] else None}


def _r15_swaps_quote(k):
    b = poascan.build_swaps_quote(maker=k.get("maker"), addr=k.get("addr"), limit=k.get("limit"), asset=k.get("asset"))
    return {"method": b["method"], "path": b["path"], "query": b["query"]}


def _self_custody_fill_guard(k):
    # The builder is refused before any network read (minepoa None), so this stays offline; project to {refused, reason}.
    try:
        poascan.build_self_custody_fill(None, from_="poa1" + "1" * 30, offer="a" * 64, nonce=1, cid="poa-mainnet-1",
                                        v=k.get("v"), chain=k.get("chain"), ref=k.get("ref"),
                                        recv_sig=k.get("recv_sig"), raw=k.get("raw"))
        return {"refused": False, "reason": None}
    except Exception as e:
        return {"refused": True, "reason": getattr(e, "reason", None)}


def _ws32_gate(k):
    r = poascan.receipt_pay_gate(k.get("reply"), expires_ts=k.get("expires_ts"), now_ts=k.get("now_ts"), offer_version=k.get("offer_version"))
    return {"pay_ok": r["pay_ok"], "do_not_pay": r["do_not_pay"], "reason": r["reason"], "receipt_ready": r["receipt_ready"],
            "hold_until": r["hold_until"], "cutoff_ts": r["cutoff_ts"], "remaining_s": r["remaining_s"], "already_paid_hint": r["already_paid_hint"]}


def _ws32_refusal(k):
    r = poascan.read_swap_refusal(k.get("reply"), status=k.get("status"))
    return {"known": r["known"], "reason": r["reason"], "status": r["status"]}


def _ws32_intent(k):
    r = poascan.read_self_custody_intent_reply(k.get("reply"), status=k.get("status"))
    return {"registered": r["registered"], "pay_ok": r["pay_ok"], "reason": r["reason"], "do_not_pay": r["do_not_pay"], "status": r["status"]}


def _ws30_gate(k):
    r = poascan.v2_status_gate(k.get("status"), k.get("health"))
    return {"list_ok": r["list_ok"], "take_ok": r["take_ok"], "basis": r["basis"]}


def _ws30_agent(k):
    r = poascan.parse_start_agent(k.get("json"))
    return {"supported": r["supported"], "lot_min_poa": r["lot_min_poa"], "fee_memo": r["fee"]["memo_prefix"],
            "separate_tx": r["fee"]["separate_tx"], "fee_endpoint": r["endpoints"]["fee"], "link_auto": r["endpoints"]["link_auto"]}


def _ws30_unlock(k):
    r = poascan.v2_fee_unlock(k.get("evidence"))
    return {"unlock": r["unlock"], "basis": r["basis"]}


def _ws30_read_fee(k):
    r = poascan.read_v2_fee(k.get("reply"), status=k.get("status"))
    return {"fee_due": r["fee_due"], "paid": r["paid"], "recovered": r["recovered"], "gated": r["gated"], "warming": r["warming"],
            "chain": r["chain"], "lamports": None if r["lamports"] is None else str(r["lamports"]), "vault": r["vault"]}


def _ws30_read_take(k):
    r = poascan.read_v2_take(k.get("reply"), status=k.get("status"))
    return {"ok": r["ok"], "state": r["state"], "paid": r["paid"], "idempotent_replay": r["idempotent_replay"], "gated": r["gated"],
            "sent": r["sent"], "self_custody_required": r["self_custody_required"], "retry_after": r["retry_after"]}


def _ws30_row(k):
    r = poascan.v2_swap_row_fields(k.get("row"))
    return {"fee_bp_basis": r["fee_bp_basis"], "fee_bp_basis_known": r["fee_bp_basis_known"], "state_label": r["state_label"], "cancelled": r["cancelled"], "expired": r["expired"]}


def _ws30_read_tx(k):
    r = poascan.read_swap_tx(k.get("body"))
    return {"kind": r["kind"], "state": r["state"], "offer": r["offer"], "placeholder": r["placeholder"], "final": r["final"]}


def _ws30_hung(k):
    r = poascan.v2_hung_take_recovery(intent_list=k.get("intent_list"), stored=k.get("stored"), taker=k.get("taker"))
    return {"adopt": r["adopt"], "resign": r["resign"], "by_you": r["by_you"], "state": r["state"]}


def _hosted_decision(k):
    r = poascan.hosted_v2_decision(k.get("offer"), account=k.get("account"))
    return {"ok": r["ok"], "route": r["route"], "path": r["path"], "reason_code": r["reason_code"], "needs_signed_tx": r["needs_signed_tx"]}


def _classify_hosted(k):
    r = poascan.classify_hosted_v2_reply(k.get("reply"))
    return {"idempotent_replay": r["idempotent_replay"], "code": r["code"], "stage": r["stage"], "nothing_paid": r["nothing_paid"], "dead": r["dead"], "resign": r["resign"]}


def _build_hosted_take(k):
    r = poascan.build_hosted_v2_swap_take(k.get("offer"), account=k.get("account"))
    return {"ok": r["ok"], "path": r["path"], "offer": r["body"]["offer"] if r.get("body") else None, "auth": r["auth"], "reason_code": r.get("reason_code")}


def _read_hosted_take(k):
    r = poascan.read_hosted_v2_swap_take(k.get("reply"), status=k.get("status"))
    return {"ok": r["ok"], "version": r["version"], "stage": r["stage"], "state": r["state"], "paid": r["paid"], "idempotent_replay": r["idempotent_replay"],
            "refusal_code": r["refusal"]["code"] if r["refusal"] else None, "refusal_kind": r["refusal"]["kind"] if r["refusal"] else None,
            "why": r["why"], "guidance": r["guidance"]}


def _swap_v2_min_want(k):
    r = poascan.check_swap_v2_min_want(asset=k.get("asset"), chain=k.get("chain"), want=k.get("want"), min_want=k.get("min_want"))
    return {"ok": r["ok"], "issue_codes": [i["code"] for i in r["issues"]], "min_want": r["min_want"]}


def _swap_v2_min_give(k):
    r = poascan.check_swap_v2_min_give(give=k.get("give"), min_give=k.get("min_give"), existing=k.get("existing"))
    return {"ok": r["ok"], "issue_codes": [i["code"] for i in r["issues"]], "min_give": r["min_give"]}


def _swap_v2_cancel_grace(k):
    r = poascan.check_swap_v2_cancel_grace(expires_ts=k.get("expires_ts"), settle_grace_s=k.get("settle_grace_s"), now=k.get("now"))
    return {"ok": r["ok"], "issue_codes": [i["code"] for i in r["issues"]], "cancel_after_ts": r["cancel_after_ts"]}


def _swap_ask(k):
    r = poascan.validate_swap_ask(chain=k.get("chain"), asset=k.get("asset"), amount=k.get("amount"), max_ask=k.get("max_ask"))
    return {"ok": r["ok"], "canonical": r["canonical"], "units": None if r["units"] is None else str(r["units"]), "decimals": r["decimals"], "issue_codes": [i["code"] for i in r["issues"]]}


def _swap_ttl(r):
    return {"ok": r["ok"], "seconds": r["seconds"], "issue_codes": [i["code"] for i in r["issues"]]}


def _swap_offer(k):
    r = poascan.validate_swap_offer(amount=k.get("amount"), want=k.get("want"), expires_ts=k.get("expires_ts"), ts=k.get("ts"))
    return {"ok": r["ok"], "issue_codes": [i["code"] for i in r["issues"]], "ask_ok": r["ask"]["ok"]}


def _ref_spent(k):
    r = poascan.v2_ref_spent_guard(k.get("list"), ref=k.get("ref"))
    return {"ok": r["ok"], "code": r["code"], "spent": r["spent"], "new_ref": r["new_ref"], "match_count": r["match_count"]}


def _pre_sign(k):
    r = poascan.v2_pre_sign_guard(k.get("list"), taker=k.get("taker"), ref=k.get("ref"))
    return {"ok": r["ok"], "code": r["code"], "spoken_for": r["spoken_for"], "by_you": r["by_you"],
            "active_count": r["active_count"], "held_refs": r["held_refs"]}


def _v2_outcome(k):
    r = poascan.v2_outcome(offer=k.get("offer"), intent=k.get("intent"), refunds=k.get("refunds"),
                           balances=k.get("balances"), params=k.get("params"), now_ts=k.get("now_ts"))
    return {"outcome": r["outcome"], "released": r["released"], "refunded": r["refunded"], "settling": r["settling"],
            "deadline_ts": r["deadline_ts"], "source": r["source"]}


def _spendable_pick(k):
    # WS33 item 1: spendable_from_row is pure (no scan), so the runner stays offline. Project to the stable fields.
    r = poascan.spendable_from_row("poa1" + "1" * 30, k.get("row"))
    return {"spendable": r["spendable"], "poa": r["poa"], "spendable_source": r["spendable_source"], "stale": r["stale"]}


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
