"""
tests/unit/test_crypto.py
Unit tests for encryption/decryption.
"""
import os
import pytest

os.environ["VM_ENCRYPTION_KEY"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
# ^ 43-char base64 key (invalid Fernet key — will generate one for tests)
from cryptography.fernet import Fernet
_test_key = Fernet.generate_key().decode()
os.environ["VM_ENCRYPTION_KEY"] = _test_key

# Re-import after setting env
import importlib, sys
if "app.core.security.crypto" in sys.modules:
    del sys.modules["app.core.security.crypto"]
from app.core.security.crypto import encrypt_bytes, decrypt_bytes, encrypt_str, decrypt_str


def test_encrypt_decrypt_bytes():
    data = b"hello voice embedding"
    ct = encrypt_bytes(data)
    assert ct != data
    assert decrypt_bytes(ct) == data


def test_encrypt_decrypt_str():
    s = "my totp secret"
    assert decrypt_str(encrypt_str(s)) == s


def test_tamper_raises():
    ct = encrypt_bytes(b"real data")
    tampered = ct[:-5] + b"XXXXX"
    with pytest.raises(ValueError):
        decrypt_bytes(tampered)
