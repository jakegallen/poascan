"""WS36 item 2 ext_ref extractor, behind POASCAN_WS36_R16_FIXES. One extractor for resolve(), the backfill and the read
projection: prefer proof.ref, accept REF_KEYS top-level and under proof, unwrap body and JSON-encoded body/proof, reject
a chain mismatch, require a 64-byte base58 signature for Solana, and never return the POA fill txid, the fee memo or
proof.raw. Pure, no network, no DB (ext_ref_v2 only). Run: python3 tools/r16_extref_test.py"""
import os, sys, tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.environ.update(POASCAN_INDEXER="0", POASCAN_MAINTENANCE="0", POASCAN_DB=os.path.join(tempfile.mkdtemp(), "r16extref.db"))

from poascan.swap import indexer as IX

fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name); ok or fails.append(name)

_ALPH = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
def b58encode(bs):
    n = int.from_bytes(bs, "big"); out = ""
    while n: n, r = divmod(n, 58); out = _ALPH[r] + out
    return "1" * (len(bs) - len(bs.lstrip(b"\x00"))) + out

SIG = b58encode(bytes(range(1, 65)))        # 64 bytes -> valid Solana signature
SHORT = b58encode(bytes(range(1, 33)))      # 32 bytes -> not a signature
TID = "f" * 64

check("b58 helper agrees: SIG is 64 bytes", IX._b58_byte_len(SIG) == 64)
check("b58 helper agrees: SHORT is 32 bytes", IX._b58_byte_len(SHORT) == 32)

# ---------------- proof.ref preferred, Solana valid ----------------
check("solana proof.ref 64-byte sig accepted",
      IX.ext_ref_v2({"proof": {"chain": "solana", "ref": SIG}}, "solana", txid=TID) == SIG)
# top-level ext_ref also accepted
check("solana top-level ext_ref accepted",
      IX.ext_ref_v2({"ext_ref": SIG, "proof": {}}, "solana") == SIG)

# ---------------- Solana: a non-64-byte ref is rejected ----------------
check("solana short ref rejected", IX.ext_ref_v2({"proof": {"ref": SHORT}}, "solana") is None)

# ---------------- chain mismatch rejected ----------------
check("chain mismatch rejected", IX.ext_ref_v2({"proof": {"chain": "ethereum", "ref": SIG}}, "solana") is None)

# ---------------- never the POA fill txid or the fee memo ----------------
check("POA fill txid never used", IX.ext_ref_v2({"ref": TID, "proof": {}}, "solana", txid=TID) is None)
check("fee memo never used", IX.ext_ref_v2({"ref": "poaswap-fee:v2:abc", "proof": {}}, "solana") is None)

# ---------------- unwrap a `body` wrapper and a JSON-encoded body / proof ----------------
import json as _j
check("unwrap body wrapper", IX.ext_ref_v2({"body": {"proof": {"chain": "solana", "ref": SIG}}}, "solana") == SIG)
check("unwrap JSON-encoded body string", IX.ext_ref_v2(_j.dumps({"proof": {"ref": SIG}}), "solana") == SIG)
check("unwrap JSON-encoded proof string", IX.ext_ref_v2({"proof": _j.dumps({"chain": "solana", "ref": SIG})}, "solana") == SIG)

# ---------------- no ref present ----------------
check("no ref -> None", IX.ext_ref_v2({"proof": {}}, "solana") is None)
check("non-dict body -> None", IX.ext_ref_v2(12345, "solana") is None)

# ---------------- proof.raw is never used as a ref ----------------
check("proof.raw never used", IX.ext_ref_v2({"proof": {"raw": SIG, "chain": "solana"}}, "solana") is None)

print(("FAILED " + ", ".join(fails)) if fails else "all r16 ext_ref checks passed")
sys.exit(1 if fails else 0)
