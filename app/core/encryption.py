"""Envelope encryption and blind indexes for sensitive columns.

Token format (ASCII, safe for ``text`` columns)::

    bscenc1.<kek_id>.<b64url wrapped_dek>.<b64url nonce>.<b64url ciphertext+tag>

* Every value gets a fresh 256-bit data-encryption key (DEK). AES-256-GCM encrypts the value with
  ``aad = context``, where context names the column and row, so a ciphertext cannot be moved to another field.
* A key-encryption key (KEK) from a :class:`KeyProvider` wraps the DEK. The KEK id is stored in the token.
* Rotation: add a KEK version, make it active, keep old versions decrypt-only. ``rewrap`` swaps the wrapped DEK
  without touching the data ciphertext. Records never need to be re-encrypted all at once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOKEN_PREFIX = "bscenc1"  # noqa: S105  (format marker, not a secret)
_NONCE_LEN = 12
_DEK_LEN = 32


class EncryptionError(Exception):
    """Raised for any decryption or key problem. Messages never contain plaintext or key material."""


class KeyProvider(Protocol):
    """Wraps and unwraps data keys with versioned key-encryption keys."""

    def active_key_id(self) -> str: ...

    def wrap(self, key_id: str, dek: bytes) -> bytes: ...

    def unwrap(self, key_id: str, wrapped: bytes) -> bytes: ...

    def can_decrypt_with(self, key_id: str) -> bool: ...


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _wrap_aad(key_id: str) -> bytes:
    return b"bsc-dek|" + key_id.encode()


class LocalKeyProvider:
    """KEKs held in process memory from configuration. Local/test only; ``Settings`` refuses it in production."""

    def __init__(self, keks: Mapping[str, bytes], active_key_id: str, retired: frozenset[str] = frozenset()) -> None:
        if active_key_id not in keks:
            raise EncryptionError("active KEK id is not configured")
        if active_key_id in retired:
            raise EncryptionError("the active KEK cannot be retired")
        for kid, key in keks.items():
            if len(key) != 32:
                raise EncryptionError(f"KEK {kid!r} must be 32 bytes")
        self._keks = dict(keks)
        self._active = active_key_id
        self._retired = retired

    def active_key_id(self) -> str:
        return self._active

    def can_decrypt_with(self, key_id: str) -> bool:
        return key_id in self._keks and key_id not in self._retired

    def wrap(self, key_id: str, dek: bytes) -> bytes:
        if key_id != self._active:
            raise EncryptionError("new data keys may only be wrapped with the active KEK")
        nonce = os.urandom(_NONCE_LEN)
        return nonce + AESGCM(self._keks[key_id]).encrypt(nonce, dek, _wrap_aad(key_id))

    def unwrap(self, key_id: str, wrapped: bytes) -> bytes:
        if not self.can_decrypt_with(key_id):
            raise EncryptionError("KEK version is unknown or retired")
        try:
            return AESGCM(self._keks[key_id]).decrypt(wrapped[:_NONCE_LEN], wrapped[_NONCE_LEN:], _wrap_aad(key_id))
        except InvalidTag as exc:
            raise EncryptionError("data key unwrap failed") from exc


class KmsClient(Protocol):
    """Minimal surface of a cloud KMS / Vault Transit client. A production adapter implements this (Q11)."""

    def encrypt(self, key_id: str, plaintext: bytes, context: Mapping[str, str]) -> bytes: ...

    def decrypt(self, key_id: str, ciphertext: bytes, context: Mapping[str, str]) -> bytes: ...


class KmsKeyProvider:
    """Adapter that delegates DEK wrapping to an external KMS.

    ``key_versions`` maps our short KEK ids (stored in tokens) to KMS key ARNs/names, so rotating the KMS key only
    adds an entry. No real KMS client ships in this repository yet. One must be injected.
    """

    def __init__(self, client: KmsClient, key_versions: Mapping[str, str], active_key_id: str) -> None:
        if active_key_id not in key_versions:
            raise EncryptionError("active KEK id is not configured")
        self._client = client
        self._versions = dict(key_versions)
        self._active = active_key_id

    def active_key_id(self) -> str:
        return self._active

    def can_decrypt_with(self, key_id: str) -> bool:
        return key_id in self._versions

    def wrap(self, key_id: str, dek: bytes) -> bytes:
        if key_id != self._active:
            raise EncryptionError("new data keys may only be wrapped with the active KEK")
        return self._client.encrypt(self._versions[key_id], dek, {"purpose": "bsc-dek", "kek": key_id})

    def unwrap(self, key_id: str, wrapped: bytes) -> bytes:
        if key_id not in self._versions:
            raise EncryptionError("KEK version is unknown")
        try:
            return self._client.decrypt(self._versions[key_id], wrapped, {"purpose": "bsc-dek", "kek": key_id})
        except EncryptionError:
            raise
        except Exception as exc:  # provider-specific errors must not leak details
            raise EncryptionError("data key unwrap failed") from exc


@dataclass(frozen=True, slots=True)
class _Parsed:
    key_id: str
    wrapped: bytes
    nonce: bytes
    ciphertext: bytes


class EnvelopeCipher:
    def __init__(self, provider: KeyProvider) -> None:
        self._provider = provider

    @staticmethod
    def _parse(token: str) -> _Parsed:
        parts = token.split(".")
        if len(parts) != 5 or parts[0] != TOKEN_PREFIX:
            raise EncryptionError("not an envelope token")
        try:
            return _Parsed(parts[1], _b64d(parts[2]), _b64d(parts[3]), _b64d(parts[4]))
        except (ValueError, TypeError) as exc:
            raise EncryptionError("malformed envelope token") from exc

    @staticmethod
    def _aad(context: str) -> bytes:
        if not context:
            raise EncryptionError("an encryption context is required")
        return b"bsc-data|" + context.encode()

    def encrypt(self, plaintext: str | bytes, *, context: str) -> str:
        data = plaintext.encode() if isinstance(plaintext, str) else plaintext
        key_id = self._provider.active_key_id()
        dek = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(_NONCE_LEN)
        ciphertext = AESGCM(dek).encrypt(nonce, data, self._aad(context))
        wrapped = self._provider.wrap(key_id, dek)
        return ".".join((TOKEN_PREFIX, key_id, _b64e(wrapped), _b64e(nonce), _b64e(ciphertext)))

    def decrypt_bytes(self, token: str, *, context: str) -> bytes:
        p = self._parse(token)
        dek = self._provider.unwrap(p.key_id, p.wrapped)
        if len(dek) != _DEK_LEN:
            raise EncryptionError("invalid data key")
        try:
            return AESGCM(dek).decrypt(p.nonce, p.ciphertext, self._aad(context))
        except InvalidTag as exc:
            raise EncryptionError("decryption failed (wrong context or tampered data)") from exc

    def decrypt(self, token: str, *, context: str) -> str:
        return self.decrypt_bytes(token, context=context).decode()

    def key_id_of(self, token: str) -> str:
        return self._parse(token).key_id

    def needs_rewrap(self, token: str) -> bool:
        return self._parse(token).key_id != self._provider.active_key_id()

    def rewrap(self, token: str) -> str:
        """Re-wrap the DEK under the active KEK. The data ciphertext and nonce are unchanged."""
        p = self._parse(token)
        active = self._provider.active_key_id()
        if p.key_id == active:
            return token
        dek = self._provider.unwrap(p.key_id, p.wrapped)
        wrapped = self._provider.wrap(active, dek)
        return ".".join((TOKEN_PREFIX, active, _b64e(wrapped), _b64e(p.nonce), _b64e(p.ciphertext)))


class BlindIndexer:
    """Deterministic keyed hashes for equality lookup on encrypted values.

    ``bidx1:<version>:<hex>`` = HMAC-SHA256(key[version], purpose || 0x00 || normalised value). The purpose separates
    domains, so a phone index can never match an email index. ``candidates`` returns one digest per live key
    version, which keeps lookups working while the index key is being rotated.
    """

    def __init__(self, keys: Mapping[str, bytes], active_version: str) -> None:
        if active_version not in keys:
            raise EncryptionError("active blind-index key version is not configured")
        self._keys = dict(keys)
        self._active = active_version

    @staticmethod
    def normalise(value: str) -> str:
        return unicodedata.normalize("NFKC", value).strip().casefold()

    def _digest(self, version: str, purpose: str, value: str) -> str:
        if not purpose or "\x00" in purpose:
            raise EncryptionError("invalid blind-index purpose")
        mac = hmac.new(self._keys[version], purpose.encode() + b"\x00" + self.normalise(value).encode(), hashlib.sha256)
        return f"bidx1:{version}:{mac.hexdigest()}"

    def compute(self, value: str, *, purpose: str) -> str:
        return self._digest(self._active, purpose, value)

    def candidates(self, value: str, *, purpose: str) -> list[str]:
        ordered = [self._active, *(v for v in self._keys if v != self._active)]
        return [self._digest(v, purpose, value) for v in ordered]


def build_key_provider(settings: object) -> KeyProvider:
    """Construct the configured provider. KMS requires an injected client, so it cannot be built from settings alone yet."""
    from app.core.config import Settings

    assert isinstance(settings, Settings)
    if settings.key_provider == "local":
        assert settings.active_kek_id is not None
        return LocalKeyProvider(settings.local_kek_map(), settings.active_kek_id)
    raise EncryptionError(
        "BSC_KEY_PROVIDER=kms is selected but no KMS client adapter is installed yet (see SECURITY_MODEL §4, Q11)"
    )
