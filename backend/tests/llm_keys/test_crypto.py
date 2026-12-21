"""BYOK: user-supplied OpenAI keys are stored only as AES-256-GCM ciphertext.

The ciphertext is bound to its owner ("org:<id>" or "user:<id>") as associated data, so a row
copied to another owner can't be decrypted; any change to it fails; and nothing works without
the right BYOK_ENCRYPTION_KEY.
"""

import base64
import os

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from apps.llm_keys.crypto import KeyDecryptError, decrypt, encrypt

SECRET = "sk-proj-" + "A1b2C3d4" * 6


def other_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def test_round_trip() -> None:
    blob = encrypt(SECRET, "org:1")
    assert decrypt(blob, "org:1") == SECRET


def test_ciphertext_holds_no_plaintext_and_is_fresh_each_time() -> None:
    a, b = encrypt(SECRET, "org:1"), encrypt(SECRET, "org:1")
    assert SECRET.encode() not in a and SECRET[-12:].encode() not in a
    assert a != b  # random nonce per encryption


@pytest.mark.parametrize("aad", ["org:2", "user:1", "org:1 ", ""])
def test_a_row_moved_to_another_owner_cannot_be_decrypted(aad: str) -> None:
    blob = encrypt(SECRET, "org:1")
    with pytest.raises(KeyDecryptError):
        decrypt(blob, aad)


def test_any_change_is_detected() -> None:
    blob = bytearray(encrypt(SECRET, "user:5"))
    for index in (0, 3, 10, len(blob) - 1):
        tampered = bytearray(blob)
        tampered[index] ^= 0x01
        with pytest.raises(KeyDecryptError):
            decrypt(bytes(tampered), "user:5")
    with pytest.raises(KeyDecryptError):
        decrypt(bytes(blob[:20]), "user:5")


def test_another_encryption_key_cannot_decrypt() -> None:
    blob = encrypt(SECRET, "org:1")
    with override_settings(BYOK_ENCRYPTION_KEY=other_key()), pytest.raises(KeyDecryptError):
        decrypt(blob, "org:1")


@pytest.mark.parametrize("bad", ["", "short", base64.urlsafe_b64encode(b"x" * 16).decode()])
def test_a_missing_or_weak_encryption_key_is_refused(bad: str) -> None:
    with override_settings(BYOK_ENCRYPTION_KEY=bad), pytest.raises(ImproperlyConfigured):
        encrypt(SECRET, "org:1")


def test_errors_never_contain_the_key() -> None:
    blob = encrypt(SECRET, "org:1")
    with pytest.raises(KeyDecryptError) as exc:
        decrypt(blob, "org:9")
    assert SECRET not in str(exc.value) and SECRET not in repr(exc.value)
