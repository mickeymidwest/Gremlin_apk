import hmac
import json

import pytest

import jwt_lite
from jwt_lite import InvalidToken, b64url_encode, sign, verify

KEY = b"k3y-for-tests"


def test_roundtrip_and_odd_payload_lengths():
    for n in range(6):          # payload lengths that need 0, 1 and 2 pad chars
        claims = {"sub": "u" * n, "i": n}
        assert verify(sign(claims, KEY), KEY, now=0) == claims


def test_tampered_payload_or_wrong_key_rejected():
    tok = sign({"sub": "ada", "admin": False}, KEY)
    h, p, s = tok.split(".")
    evil = b64url_encode(json.dumps({"sub": "ada", "admin": True}).encode())
    with pytest.raises(InvalidToken):
        verify(f"{h}.{evil}.{s}", KEY, now=0)
    with pytest.raises(InvalidToken):
        verify(tok, b"other", now=0)


def test_alg_none_and_other_algs_rejected():
    hdr = b64url_encode(b'{"alg":"none","typ":"JWT"}')
    body = b64url_encode(b'{"sub":"root"}')
    for tok in (f"{hdr}.{body}.", f"{hdr}.{body}.AAAA"):
        with pytest.raises(InvalidToken):
            verify(tok, KEY, now=0)
    with pytest.raises(InvalidToken):
        verify(sign({"a": 1}, KEY, header={"alg": "HS512"}), KEY, now=0)


def test_signature_uses_constant_time_compare(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(jwt_lite.hmac, "compare_digest", spy)
    verify(sign({"a": 1}, KEY), KEY, now=0)
    assert calls


def test_exp_and_nbf_with_leeway():
    tok = sign({"exp": 100, "nbf": 50}, KEY)
    assert verify(tok, KEY, now=100)                    # exactly at exp is still valid
    with pytest.raises(InvalidToken, match="expired"):
        verify(tok, KEY, now=101)
    assert verify(tok, KEY, now=104, leeway=5)
    with pytest.raises(InvalidToken, match="not yet"):
        verify(tok, KEY, now=49)
    assert verify(tok, KEY, now=47, leeway=3)
