"""Ed25519 release signatures.

Signed message: ``bigship-checkout|<platform>|<version>|<sha256>``. The connector verifies it with libsodium
(``sodium_crypto_sign_verify_detached``) against public keys bundled in the plugin, before installing an update.
"""

from __future__ import annotations

import base64

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519


class SignatureInvalid(Exception):
    pass


def release_message(slug: str, platform: str, version: str, sha256: str) -> bytes:
    return f"{slug}|{platform}|{version}|{sha256}".encode()


def load_private_key(pem: str) -> ed25519.Ed25519PrivateKey:
    key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), password=None)
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ValueError("release signing key must be Ed25519")
    return key


def public_key_b64(private_key: ed25519.Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def sign(private_key: ed25519.Ed25519PrivateKey, message: bytes) -> str:
    return base64.b64encode(private_key.sign(message)).decode()


def verify(public_key_b64_value: str, message: bytes, signature_b64: str) -> None:
    try:
        pub = ed25519.Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64_value, validate=True))
        pub.verify(base64.b64decode(signature_b64, validate=True), message)
    except (InvalidSignature, ValueError) as exc:
        raise SignatureInvalid() from exc
