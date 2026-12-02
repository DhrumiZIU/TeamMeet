"""
app/core/security/crypto.py
Fernet symmetric encryption for embedding blobs, TOTP secrets and integration
secrets (Teams webhook URLs).

v2 (MultiFernet key rotation):
  • VM_ENCRYPTION_KEY          — current key (encrypts everything new)
  • VM_ENCRYPTION_KEYS_OLD     — optional comma-separated previous keys (decrypt only)
  • or the macOS Keychain / OS keyring (service "VoiceManager", names
    "encryption_key" and "encryption_keys_old") when the env vars are absent.
scripts/rotate_key.py re-encrypts stored data with the current key.
Keys are never read from code or from config.json.
"""
import os
from typing import List, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

_ENV_VAR = "VM_ENCRYPTION_KEY"
_ENV_OLD = "VM_ENCRYPTION_KEYS_OLD"
_KEYRING_SERVICE = "VoiceManager"
_fernet: Optional[MultiFernet] = None
_cached_keys: Optional[tuple] = None
ENC_PREFIX = "enc:v1:"


def _keyring_get(name: str) -> Optional[str]:
    try:
        import keyring
        return keyring.get_password(_KEYRING_SERVICE, name)
    except Exception:
        return None


def _load_keys() -> List[str]:
    key = os.environ.get(_ENV_VAR) or _keyring_get("encryption_key")
    if not key:
        raise RuntimeError(
            f"Encryption key not found. Set environment variable {_ENV_VAR} "
            "or store it in the OS keyring under service='VoiceManager', "
            "username='encryption_key'. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    old = os.environ.get(_ENV_OLD) or _keyring_get("encryption_keys_old") or ""
    return [key] + [k.strip() for k in old.split(",") if k.strip() and k.strip() != key]


def _get_fernet() -> MultiFernet:
    global _fernet, _cached_keys
    keys = tuple(_load_keys())
    if _fernet is None or _cached_keys != keys:
        _cached_keys = keys
        _fernet = MultiFernet([Fernet(k.encode() if isinstance(k, str) else k) for k in keys])
    return _fernet


def encrypt_bytes(data: bytes) -> bytes:
    """Encrypt raw bytes using Fernet (AES-128-CBC + HMAC-SHA256) with the current key."""
    return _get_fernet().encrypt(data)


def decrypt_bytes(token: bytes) -> bytes:
    """Decrypt with the current or any previous key; raises ValueError on tampering."""
    try:
        return _get_fernet().decrypt(token)
    except InvalidToken as e:
        raise ValueError("Decryption failed — data may be tampered.") from e


def rotate_token(token: bytes) -> bytes:
    """Re-encrypt a token under the current key (used by scripts/rotate_key.py)."""
    return _get_fernet().rotate(token)


def encrypt_str(text: str) -> str:
    """Encrypt a UTF-8 string; returns base64-safe ciphertext string."""
    return encrypt_bytes(text.encode()).decode()


def decrypt_str(token: str) -> str:
    return decrypt_bytes(token.encode()).decode()


def seal_secret(value: Optional[str]) -> Optional[str]:
    """Encrypt-at-rest helper for secrets stored in settings (idempotent)."""
    if not value or value.startswith(ENC_PREFIX):
        return value
    return ENC_PREFIX + encrypt_str(value)


def open_secret(value: Optional[str]) -> Optional[str]:
    """Inverse of seal_secret; plain legacy values are returned unchanged."""
    if not value:
        return value
    if value.startswith(ENC_PREFIX):
        return decrypt_str(value[len(ENC_PREFIX):])
    return value


def generate_key() -> str:
    """Utility: generate a new Fernet key (call once, store securely)."""
    return Fernet.generate_key().decode()
