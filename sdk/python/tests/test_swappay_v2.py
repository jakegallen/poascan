"""S11.5 extension item 12 (poascan #323, section 12): check_v2_payment_shape verifies a signed Solana v2 swap payment: exactly one
System transfer of want.amount to want.to from the taker, plus AT MOST one transfer to the server fee address of at least the fee
minimum, and nothing else. This test builds its own signed-shape bytes (no solana dependency) and exercises every door, and pins
cross-language parity with the JS SDK's reason strings."""
import base64

from poascan import (check_v2_payment_shape, decode_solana_payment, expected_v2_fee_lamports,
                     SYSTEM_PROGRAM_ID, V2_PAYMENT_REASONS)
from poascan.selfcustody import base58_encode, base58_decode

SYSTEM = base58_encode(bytes(32))


def key(seed):
    b = bytearray(32)
    b[0] = seed
    b[31] = seed
    return base58_encode(bytes(b))


def shortvec(n):
    out = []
    v = n
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            b |= 0x80
        out.append(b)
        if not v:
            break
    return out


def transfer_data(lamports):
    return [2, 0, 0, 0] + list(int(lamports).to_bytes(8, "little"))


def build_payment(keys, transfers, num_signatures=1, versioned=False, lookups=0, extra_ix=False, bad_program=False):
    idx = lambda k: keys.index(k)
    out = []
    out += shortvec(num_signatures)
    out += [0] * (num_signatures * 64)
    if versioned:
        out.append(0x80)
    out += [1, 0, 1]  # header
    out += shortvec(len(keys))
    for k in keys:
        out += list(base58_decode(k))
    out += [7] * 32  # recent blockhash
    ixs = [{"prog": idx(SYSTEM), "accts": [idx(t["from"]), idx(t["to"])], "data": transfer_data(t["lamports"])} for t in transfers]
    if extra_ix:
        ixs.append({"prog": idx(SYSTEM), "accts": [idx(keys[0])], "data": [9, 0, 0, 0]})
    if bad_program:
        ixs.append({"prog": idx(keys[1]), "accts": [idx(keys[0]), idx(keys[1])], "data": transfer_data(1)})
    out += shortvec(len(ixs))
    for ix in ixs:
        out += [ix["prog"]] + shortvec(len(ix["accts"])) + ix["accts"] + shortvec(len(ix["data"])) + ix["data"]
    if versioned:
        out += shortvec(lookups)
    return base64.b64encode(bytes(out)).decode()


TAKER, WANT_TO, FEE_TO, OTHER = key(10), key(20), key(30), key(40)
KEYS = [TAKER, WANT_TO, FEE_TO, OTHER, SYSTEM]
WANT = {"chain": "solana", "asset": "SOL", "to": WANT_TO, "lamports": "1000000"}
FEE = {"to": FEE_TO, "lamports": "10000"}


def pay(transfers, **kw):
    return build_payment(KEYS, [{"from": f, "to": t, "lamports": l} for f, t, l in transfers], **kw)


def test_constant_and_fee_formula():
    assert SYSTEM_PROGRAM_ID == SYSTEM
    assert V2_PAYMENT_REASONS == ("payment_mismatch", "chain_unsupported", "hosted_out_of_scope")
    assert expected_v2_fee_lamports("1000000") == "10000"
    assert expected_v2_fee_lamports(1) == "1"
    assert expected_v2_fee_lamports(50) == "1"
    assert expected_v2_fee_lamports(10001) == "101"
    assert expected_v2_fee_lamports(-1) is None
    assert expected_v2_fee_lamports(1.5) is None


def test_passes_no_fee_leg():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")]), want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is True, v["detail"]
    assert v["want"]["lamports"] == "1000000"
    assert v["fee"] is None


def test_passes_fee_at_min_and_above():
    for fee_lamports in ("10000", "15000"):
        # WS30 item 4: a bundled fee needs the explicit same-tx opt-in; the default refuses it (separate_tx).
        v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, FEE_TO, fee_lamports)]),
                                   want=WANT, fee_leg=FEE, taker=TAKER, allow_bundled_fee=True)
        assert v["ok"] is True, "%s: %s" % (fee_lamports, v["detail"])
        assert v["fee"]["lamports"] == fee_lamports
        assert v["fee"]["to"] == FEE_TO


def test_passes_v0_zero_lookups():
    p = pay([(TAKER, WANT_TO, "1000000")], versioned=True, lookups=0)
    d = decode_solana_payment(p)
    assert d["ok"] is True, d.get("error")
    assert d["version"] == 0
    assert check_v2_payment_shape(payment_b64=p, want=WANT, fee_leg=FEE, taker=TAKER)["ok"] is True


def test_fail_fee_below_minimum():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, FEE_TO, "9999")]),
                               want=WANT, fee_leg=FEE, taker=TAKER, allow_bundled_fee=True)
    assert v["ok"] is False
    assert v["reason"] == "payment_mismatch"
    assert "below the minimum" in v["detail"]


def test_fail_fee_wrong_address():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, OTHER, "10000")]),
                               want=WANT, fee_leg=FEE, taker=TAKER, allow_bundled_fee=True)
    assert v["ok"] is False


def test_fail_two_fee_legs():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, FEE_TO, "10000"), (TAKER, FEE_TO, "10000")]),
                               want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert "more than two transfers" in v["detail"]


def test_fail_want_off_by_one():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "999999")]), want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert "not 1000000" in v["detail"]


def test_fail_second_want_transfer():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, WANT_TO, "1000000")]),
                               want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert "more than one transfer pays want.to" in v["detail"]


def test_fail_non_system_instruction():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")], bad_program=True),
                               want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert "extra or non-System instruction" in v["detail"]


def test_fail_extra_system_instruction():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")], extra_ix=True),
                               want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False


def test_fail_from_wrong_signer():
    v = check_v2_payment_shape(payment_b64=pay([(OTHER, WANT_TO, "1000000")]), want=WANT, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert "does not come from the verified taker" in v["detail"]


def test_fail_unexpected_fee_leg():
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000"), (TAKER, FEE_TO, "10000")]),
                               want=WANT, fee_leg=None, taker=TAKER, allow_bundled_fee=True)
    assert v["ok"] is False
    assert "no fee leg was expected" in v["detail"]


def test_ws30_default_refuses_bundled_fee():
    # WS30 item 4: the default refuses a bundled fee (separate_tx); the exact single payment passes.
    bundled = pay([(TAKER, WANT_TO, "1000000"), (TAKER, FEE_TO, "10000")])
    refused = check_v2_payment_shape(payment_b64=bundled, want=WANT, fee_leg=FEE, taker=TAKER)
    assert refused["ok"] is False
    assert "separate transaction" in refused["detail"]
    exact = pay([(TAKER, WANT_TO, "1000000")])
    assert check_v2_payment_shape(payment_b64=exact, want=WANT, fee_leg=FEE, taker=TAKER)["ok"] is True


def test_fail_lookup_tables():
    p = pay([(TAKER, WANT_TO, "1000000")], versioned=True, lookups=1)
    d = decode_solana_payment(p)
    assert d["ok"] is False
    assert "lookup" in d["error"]
    assert check_v2_payment_shape(payment_b64=p, want=WANT, fee_leg=FEE, taker=TAKER)["ok"] is False


def test_fail_evm_out_of_scope():
    w = dict(WANT, chain="base")
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")]), want=w, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert v["reason"] == "chain_unsupported"


def test_fail_hosted_out_of_scope():
    w = dict(WANT, custody="hosted")
    v = check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")]), want=w, fee_leg=FEE, taker=TAKER)
    assert v["ok"] is False
    assert v["reason"] == "hosted_out_of_scope"


def test_fail_closed_garbage_and_float():
    assert check_v2_payment_shape(payment_b64="!!!!", want=WANT, fee_leg=FEE, taker=TAKER)["ok"] is False
    assert decode_solana_payment("")["ok"] is False
    w = dict(WANT, lamports=1.5)
    assert check_v2_payment_shape(payment_b64=pay([(TAKER, WANT_TO, "1000000")]), want=w, fee_leg=FEE, taker=TAKER)["ok"] is False
