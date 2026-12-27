"""WS37 Round 17 item 7 (spec jakegallen/poascan#323): the unsigned bundled Solana serializer and the explicit payer
option. Hermetic, deterministic, no network, no keys, no money.

Proves:
  - serialize_v2_bundled_tx builds the exact bundled layout check_v2_bundled_fee_shape accepts (seller payment, fee vault
    transfer, SPL Memo poaswap-fee:v2:<offer>, in order), with exact integer lamports including the 9-decimal 0.001200001;
  - the bytes are byte-identical to a pinned golden (the same bytes the JS SDK emits, re-verified below when node is on PATH);
  - the plan input path and the reply input path serialize to the same bytes;
  - payer present (from the reply funds), explicit, conflicting (rejected) and missing (rejected) are all covered;
  - plan_v2_take_payment accepts an explicit payer, rejects a conflict, and surfaces payer_hint when no payer exists;
  - invalid inputs (bad blockhash, bad pubkey, non-Solana chain, altered instruction, unsupported reply) are rejected;
  - the serializer stays keyless: it never accepts, reads or returns a private key.
Usage: PYTHONPATH=sdk/python python3 tools/ws37_sdk_serialize_test.py (node on PATH adds the cross-language byte check)."""
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python"))
import poascan  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ((" :: " + str(detail)[:400]) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def raises(name, fn):
    try:
        fn()
        check(name, False, "expected a TypeError, none raised")
    except TypeError as e:
        check(name, True)
    except Exception as e:  # noqa: BLE001
        check(name, False, f"raised {type(e).__name__}, not TypeError: {e}")


WANT = "2M59vuWgsiuHAqQVB6KvuXuaBCJR8138gMAm4uCuR6EF"
FEE = "327EPrmXp5rRFkcEG8zProMrmHx8BW4CX2Fe6rJrd8qs"
PAYER = "gCr8XkSUeFUxTpZE8HrZMGC98XdGGVyakeocBNTDibJ"
OTHER = "6QXY9cM9sX3LioL5m38AvdHbEFFiQiZNhKJjgnWPX3An"
BH = "EWo1KkENqJgXTfLz6tGRqfu8XJVsELwmkHHUgPtHB1sc"
OFFER = "a" * 64

# Pinned golden: the exact base64 wire bytes and message bytes both SDKs must emit (captured from the JS and Python
# serializers, which already agree in sdk/parity). want 0.012 SOL -> 12000000 lamports, fee 120000.
GOLD_012_TX = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAIFCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkUAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFB4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAeAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFSlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjcjJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebnAwMCAAEMAgAAAAAbtwAAAAAAAwIAAgwCAAAAwNQBAAAAAAAEAE9wb2Fzd2FwLWZlZTp2MjphYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
# want 0.001200001 SOL -> exactly 1200001 lamports (the 9-decimal exact case), fee 12001.
GOLD_SMALL_TX = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAIFCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkUAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFB4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAeAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAFSlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjcjJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebnAwMCAAEMAgAAAIFPEgAAAAAAAwIAAgwCAAAA4S4AAAAAAAAEAE9wb2Fzd2FwLWZlZTp2MjphYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"


def reply(amount, want_lam, fee_lam, with_payer=True, chain="solana"):
    r = {"chain": chain,
         "offer": {"offer_id": OFFER, "want": {"to": WANT, "amount": amount, "chain": "solana", "asset": "SOL"}},
         "fee": {"to": FEE, "lamports": fee_lam},
         "bundled_fee": {"supported": True, "chain": "solana", "tx_version": "legacy", "signer": "payer",
                         "fee_check": {"route": "POST /api/wallet/v2/fee-check"},
                         "instructions": [
                             {"program": "system", "type": "transfer", "to": WANT, "lamports": want_lam},
                             {"program": "system", "type": "transfer", "to": FEE, "lamports": fee_lam},
                             {"program": "spl-memo", "program_id": "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr", "memo": "poaswap-fee:v2:" + OFFER}]}}
    if with_payer:
        r["funds"] = {"payer": PAYER}
    return r


# ---- golden bytes and roundtrip ----
o012 = poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000), recent_blockhash=BH)
check("0.012 transaction matches the pinned golden", o012["transaction"] == GOLD_012_TX, o012["transaction"])
check("0.012 result is ok with want and fee lamports", o012["ok"] and o012["want"]["lamports"] == "12000000" and o012["fee"]["lamports"] == "120000")
check("0.012 chain solana, one signature, memo names the offer", o012["chain"] == "solana" and o012["num_signatures"] == 1 and o012["memo"] == "poaswap-fee:v2:" + OFFER)

osm = poascan.serialize_v2_bundled_tx(reply("0.001200001", 1200001, 12001), recent_blockhash=BH)
check("0.001200001 SOL serializes to 1200001 lamports, byte-identical golden", osm["transaction"] == GOLD_SMALL_TX and osm["want"]["lamports"] == "1200001", osm["transaction"])

# The bytes we built pass the independent shape check (round trip through check_v2_bundled_fee_shape).
v = poascan.check_v2_bundled_fee_shape(payment_b64=o012["transaction"], want={"to": WANT, "lamports": "12000000"},
                                       fee_leg={"to": FEE, "lamports": "120000"}, taker=PAYER, offer=OFFER)
check("serialized 0.012 tx passes check_v2_bundled_fee_shape", v["ok"], v["detail"])

# ---- the plan input path equals the reply input path ----
plan = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=False), bundled_fee=True, payer=PAYER)
op = poascan.serialize_v2_bundled_tx(plan, recent_blockhash=BH, payer=PAYER)
check("serializing the bundled plan matches serializing the reply", op["transaction"] == o012["transaction"])

# ---- payer resolution ----
check("payer resolved from the reply funds", o012["payer"] == PAYER)
oe = poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=False), recent_blockhash=BH, payer=PAYER)
check("explicit payer (reply has no funds) builds identical bytes", oe["transaction"] == o012["transaction"] and oe["payer"] == PAYER)
ob = poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=True), recent_blockhash=BH, payer=PAYER)
check("explicit payer equal to the reply payer is accepted", ob["transaction"] == o012["transaction"])
raises("serialize rejects a payer that conflicts with the reply funds",
       lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=True), recent_blockhash=BH, payer=OTHER))
raises("serialize rejects a missing payer (no funds, no option)",
       lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=False), recent_blockhash=BH))

# ---- invalid inputs are rejected ----
raises("serialize rejects a bad blockhash", lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000), recent_blockhash="not-a-blockhash", payer=PAYER))
raises("serialize rejects a missing blockhash", lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000), payer=PAYER))
raises("serialize rejects a non-Solana chain", lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, chain="ethereum"), recent_blockhash=BH, payer=PAYER))
raises("serialize rejects an altered instruction (want lamports tampered)",
       lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 99999999, 120000), recent_blockhash=BH, payer=PAYER))
raises("serialize rejects an unsupported reply (no bundled_fee, no plan)",
       lambda: poascan.serialize_v2_bundled_tx({"offer": {"offer_id": OFFER}}, recent_blockhash=BH, payer=PAYER))

# a payer that is not a 32-byte pubkey is rejected (the input has no reply funds to fall back on).
raises("serialize rejects a payer that is not a Solana pubkey",
       lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=False), recent_blockhash=BH, payer="poa1notapubkey"))

# ---- plan_v2_take_payment payer option ----
p_expl = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=False), bundled_fee=True, payer=PAYER)
check("plan: explicit payer sets fee_check.payer", p_expl["fee_check"]["payer"] == PAYER and "payer_hint" not in p_expl)
p_reply = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=True), bundled_fee=True)
check("plan: payer resolved from the reply funds", p_reply["fee_check"]["payer"] == PAYER)
p_missing = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=False), bundled_fee=True)
check("plan: no payer anywhere gives null plus a payer_hint", p_missing["fee_check"]["payer"] is None and isinstance(p_missing.get("payer_hint"), str))
raises("plan rejects a payer that conflicts with the reply funds",
       lambda: poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=True), bundled_fee=True, payer=OTHER))
# the separate-fee default path is unchanged by the new payer option (byte-identical plan with or without it).
sep_a = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000), bundled_fee=False)
sep_b = poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000), bundled_fee=False, payer=PAYER)
check("separate_fee plan is unaffected by the payer option", sep_a == sep_b and sep_a["mode"] == "separate_fee")

# ---- WS37 R17 round 2 (spec jakegallen/poascan#323): an altered bundled PLAN is validated and rejected ----
# The plan input path used to only check the memo and hardcode the chain to Solana, so a tampered plan still serialized.
# raises() invokes the lambda synchronously, so reassigning p on the next line after each raises is safe.
def base_plan():
    return poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=False), bundled_fee=True, payer=PAYER)


check("the untampered bundled plan still serializes to the golden",
      poascan.serialize_v2_bundled_tx(base_plan(), recent_blockhash=BH, payer=PAYER)["transaction"] == GOLD_012_TX)

p = base_plan(); p["fee_check"]["chain"] = "ethereum"
raises("plan path rejects a non-Solana fee_check.chain", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["tx_version"] = "v0"
raises("plan path rejects a v0 tx_version", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["signer"] = "node"
raises("plan path rejects a non-payer signer", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][1]["lamports"] = 999999999
raises("plan path rejects an inflated fee", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][0]["lamports"] = 0
raises("plan path rejects a zero-lamport payment", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][1]["lamports"] = 0
raises("plan path rejects a zero-lamport fee", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][0], p["instructions"][1] = p["instructions"][1], p["instructions"][0]
raises("plan path rejects swapped seller and fee instructions", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][2]["program_id"] = "11111111111111111111111111111111"
raises("plan path rejects a changed memo program id", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][0]["program"] = "token"
raises("plan path rejects a non-system payment instruction", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))
p = base_plan(); p["instructions"][2]["memo"] = "poaswap-fee:v2:" + ("b" * 64)
raises("plan path rejects a memo that names a different offer", lambda: poascan.serialize_v2_bundled_tx(p, recent_blockhash=BH, payer=PAYER))

# a supplied but invalid explicit payer is rejected, not silently replaced by the reply payer.
raises("plan rejects an empty explicit payer",
       lambda: poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=True), bundled_fee=True, payer=""))
raises("plan rejects a non-string explicit payer",
       lambda: poascan.plan_v2_take_payment(reply("0.012", 12000000, 120000, with_payer=True), bundled_fee=True, payer=123))
raises("serialize rejects a whitespace-only explicit payer",
       lambda: poascan.serialize_v2_bundled_tx(reply("0.012", 12000000, 120000, with_payer=True), recent_blockhash=BH, payer="   "))

# ---- keyless: the serializer carries no private key, in or out ----
check("serializer output carries no key-shaped field", not any(k for k in o012 if k in ("key", "secret", "seed", "private", "privkey", "keypair")))

# ---- cross-language byte check (node on PATH) ----
node = shutil.which("node")
if node:
    js = r"""
import { serializeV2BundledTx } from "./src/index.js";
const WANT="%s",FEE="%s",PAYER="%s",BH="%s",OFFER="a".repeat(64);
const mk=(amount,wl,fl)=>({chain:"solana",offer:{offer_id:OFFER,want:{to:WANT,amount,chain:"solana",asset:"SOL"}},
  fee:{to:FEE,lamports:fl},funds:{payer:PAYER},
  bundled_fee:{supported:true,chain:"solana",tx_version:"legacy",signer:"payer",fee_check:{route:"POST /api/wallet/v2/fee-check"},
    instructions:[{program:"system",type:"transfer",to:WANT,lamports:wl},{program:"system",type:"transfer",to:FEE,lamports:fl},
      {program:"spl-memo",program_id:"MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",memo:"poaswap-fee:v2:"+OFFER}]}});
const a=serializeV2BundledTx(mk("0.012",12000000,120000),{recentBlockhash:BH});
const b=serializeV2BundledTx(mk("0.001200001",1200001,12001),{recentBlockhash:BH});
process.stdout.write(JSON.stringify({a:a.transaction,am:a.message,b:b.transaction}));
""" % (WANT, FEE, PAYER, BH)
    r = subprocess.run([node, "--input-type=module", "-e", js], cwd=os.path.join(ROOT, "sdk", "js"), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        check("node serializer ran", False, r.stderr[:400])
    else:
        jsout = json.loads(r.stdout)
        check("JS and Python emit byte-identical 0.012 transaction", jsout["a"] == o012["transaction"])
        check("JS and Python emit byte-identical 0.012 message", jsout["am"] == o012["message"])
        check("JS and Python emit byte-identical 0.001200001 transaction", jsout["b"] == osm["transaction"])
else:
    print("note: node not on PATH, skipping the cross-language byte check (CI runs it via sdk_parity_test)")

print(f"\n{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failing")
sys.exit(1 if FAILS else 0)
