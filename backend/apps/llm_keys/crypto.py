"""Encryption for user-supplied (BYOK) OpenAI keys: AES-256-GCM, never plaintext at rest.

Blob layout: ``b"v1" + 12-byte nonce + ciphertext-with-tag``. The owner ("org:<id>" or
"user:<id>") is bound in as associated data, so a row moved to another owner, or changed in
any way, fails to decrypt. The 32-byte key is BYOK_ENCRYPTION_KEY (URL-safe base64): generated
by `make env` in dev, from Secrets Manager / KMS in production (required there, prod.py).
Errors never contain the key or the plaintext.
"""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

_VERSION = b"v1"
_NONCE = 12
_CONTEXT = b"buildfix-llm-key:"


class KeyDecryptError(Exception):
    """The stored key can't be decrypted (wrong owner, changed, or another encryption key)."""


def encryption_key() -> bytes:
    raw = str(getattr(settings, "BYOK_ENCRYPTION_KEY", "") or "")
    try:
        key = base64.urlsafe_b64decode(raw.encode()) if raw else b""
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != 32:
        raise ImproperlyConfigured(
            "BYOK_ENCRYPTION_KEY must be 32 random bytes, URL-safe base64 (run `make env`)"
        )
    return key


def encrypt(plaintext: str, owner: str) -> bytes:
    nonce = os.urandom(_NONCE)
    sealed = AESGCM(encryption_key()).encrypt(nonce, plaintext.encode(), _CONTEXT + owner.encode())
    return _VERSION + nonce + sealed


def decrypt(blob: bytes | memoryview, owner: str) -> str:
    key = encryption_key()
    data = bytes(blob)
    if len(data) < len(_VERSION) + _NONCE + 16 or not data.startswith(_VERSION):
        raise KeyDecryptError("stored key is malformed")
    nonce = data[len(_VERSION) : len(_VERSION) + _NONCE]
    sealed = data[len(_VERSION) + _NONCE :]
    try:
        return AESGCM(key).decrypt(nonce, sealed, _CONTEXT + owner.encode()).decode()
    except (InvalidTag, UnicodeDecodeError):
        raise KeyDecryptError("stored key can't be decrypted") from None
