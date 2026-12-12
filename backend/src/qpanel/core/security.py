"""Argon2id password hashing, versioned AES-GCM secret vault, and opaque token utilities."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from argon2 import PasswordHasher as _Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SecretDecryptionError(ValueError):
    """Raised when ciphertext is malformed, tampered, or lacks a matching key version."""


class PasswordManager:
    """Argon2id password manager with dummy-hash timing mitigation."""

    def __init__(self) -> None:
        self._hasher = _Argon2Hasher(time_cost=2, memory_cost=65536, parallelism=2)
        self._dummy_hash = self._hasher.hash("qpanel-dummy-password-mitigation")

    def hash_password(self, plain: str) -> str:
        if len(plain) < 8 or len(plain) > 128:
            raise ValueError("密码长度须在 8 到 128 个字符之间")
        return self._hasher.hash(plain)

    def verify_password(self, plain: str, password_hash: str | None) -> bool:
        target = password_hash if password_hash else self._dummy_hash
        try:
            matched = self._hasher.verify(target, plain)
            return matched and (password_hash is not None)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


class SecretVault:
    """Versioned AES-GCM application-layer encryption for Webhook URLs and HMAC secrets."""

    def __init__(self, current_version: str, keyring: dict[str, bytes]) -> None:
        if current_version not in keyring:
            raise ValueError(f"Current key version {current_version!r} missing from keyring")
        self._current_version = current_version
        self._ciphers = {ver: AESGCM(key) for ver, key in keyring.items()}

    def encrypt(self, plaintext: str, *, aad: str = "") -> str:
        if not plaintext:
            return ""
        nonce = os.urandom(12)
        cipher = self._ciphers[self._current_version]
        ct = cipher.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8") or None)
        b64_nonce = base64.urlsafe_b64encode(nonce).decode("ascii")
        b64_ct = base64.urlsafe_b64encode(ct).decode("ascii")
        return f"{self._current_version}:{b64_nonce}:{b64_ct}"

    def decrypt(self, envelope: str, *, aad: str = "") -> str:
        if not envelope:
            return ""
        parts = envelope.split(":", 2)
        if len(parts) != 3:
            raise SecretDecryptionError("Malformed secret envelope")
        version, b64_nonce, b64_ct = parts
        cipher = self._ciphers.get(version)
        if cipher is None:
            raise SecretDecryptionError(f"Unknown secret key version: {version}")
        try:
            nonce = base64.urlsafe_b64decode(b64_nonce.encode("ascii"))
            ct = base64.urlsafe_b64decode(b64_ct.encode("ascii"))
            pt = cipher.decrypt(nonce, ct, aad.encode("utf-8") or None)
            return pt.decode("utf-8")
        except (InvalidTag, ValueError) as exc:
            raise SecretDecryptionError("Secret authentication failed or corrupted") from exc


def generate_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
