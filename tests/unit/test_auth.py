"""
tests/unit/test_auth.py
Unit tests for auth utilities — no DB required.
Run: pytest tests/unit/test_auth.py -v
"""
import pytest
from app.core.security.auth import (
    hash_password, verify_password, validate_password_policy,
    create_access_token, decode_access_token, hash_token,
    generate_totp_secret, verify_totp,
)


# ── Password ──────────────────────────────────────────────────────────────────

def test_hash_and_verify_password():
    pw = "Secret@123"
    hashed = hash_password(pw)
    assert verify_password(pw, hashed)
    assert not verify_password("WrongPw@1", hashed)


def test_password_policy_pass():
    assert validate_password_policy("Admin@1234!") == []


def test_password_policy_too_short():
    errors = validate_password_policy("Ab1!")
    assert any("8" in e for e in errors)


def test_password_policy_no_upper():
    errors = validate_password_policy("admin@1234!")
    assert any("uppercase" in e.lower() for e in errors)


def test_password_policy_no_digit():
    errors = validate_password_policy("Admin@Pass!")
    assert any("digit" in e.lower() for e in errors)


def test_password_policy_no_special():
    errors = validate_password_policy("Admin12345")
    assert any("special" in e.lower() for e in errors)


# ── JWT ───────────────────────────────────────────────────────────────────────

def test_create_and_decode_token():
    token = create_access_token("user-123", "employee", device_id="dev-abc")
    payload = decode_access_token(token)
    assert payload["sub"] == "user-123"
    assert payload["role"] == "employee"
    assert payload["device_id"] == "dev-abc"
    assert payload["type"] == "access"


def test_invalid_token_raises():
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        decode_access_token("not.a.valid.token")


# ── Token hashing ─────────────────────────────────────────────────────────────

def test_hash_token_deterministic():
    t = "my_refresh_token_string"
    assert hash_token(t) == hash_token(t)
    assert hash_token(t) != hash_token(t + "x")


# ── TOTP ──────────────────────────────────────────────────────────────────────

def test_totp_valid_code():
    secret = generate_totp_secret()
    import pyotp
    code = pyotp.TOTP(secret).now()
    assert verify_totp(secret, code)


def test_totp_wrong_code():
    secret = generate_totp_secret()
    assert not verify_totp(secret, "000000")


def test_liveness_digit_and_homophone_normalization():
    from app.core.security.liveness import _normalize_tokens

    assert _normalize_tokens("059") == ["zero", "five", "nine"]
    assert _normalize_tokens("0-5-9") == ["zero", "five", "nine"]
    assert _normalize_tokens("for ate tu oh") == ["four", "eight", "two", "zero"]
    assert _normalize_tokens("ek do teen paanch") == ["one", "two", "three", "five"]

