import os

import pytest

from app.core.encryption import (
    BlindIndexer,
    EncryptionError,
    EnvelopeCipher,
    KmsKeyProvider,
    LocalKeyProvider,
)

K1, K2 = os.urandom(32), os.urandom(32)


def cipher(active: str = "k1", keks: dict | None = None, retired: frozenset[str] = frozenset()) -> EnvelopeCipher:
    return EnvelopeCipher(LocalKeyProvider(keks or {"k1": K1, "k2": K2}, active, retired))


def test_roundtrip_and_fresh_randomness() -> None:
    c = cipher()
    a = c.encrypt("Flat 5B, Sea View", context="customer_addresses.line1|row-1")
    b = c.encrypt("Flat 5B, Sea View", context="customer_addresses.line1|row-1")
    assert a != b  # fresh DEK + nonce per value
    assert "Sea View" not in a
    assert c.decrypt(a, context="customer_addresses.line1|row-1") == "Flat 5B, Sea View"


def test_context_binding_prevents_ciphertext_swapping() -> None:
    c = cipher()
    token = c.encrypt("secret", context="customer_addresses.line1|row-1")
    with pytest.raises(EncryptionError):
        c.decrypt(token, context="customer_addresses.line1|row-2")


@pytest.mark.parametrize("part", [2, 3, 4])
def test_tampering_detected(part: int) -> None:
    c = cipher()
    pieces = c.encrypt("value", context="ctx").split(".")
    raw = list(pieces[part])
    raw[3] = "A" if raw[3] != "A" else "B"
    pieces[part] = "".join(raw)
    with pytest.raises(EncryptionError):
        c.decrypt(".".join(pieces), context="ctx")


def test_malformed_tokens_rejected() -> None:
    c = cipher()
    for bad in ("", "plain text", "bscenc1.k1.a.b", "other.k1.a.b.c"):
        with pytest.raises(EncryptionError):
            c.decrypt(bad, context="ctx")
    with pytest.raises(EncryptionError):
        c.encrypt("x", context="")


def test_key_rotation_without_reencrypting_existing_records() -> None:
    old = cipher(active="k1")
    token_v1 = old.encrypt("+919800000000", context="customer_identities.value|r1")

    rotated = cipher(active="k2")  # k1 kept as decrypt-only
    assert rotated.decrypt(token_v1, context="customer_identities.value|r1") == "+919800000000"
    assert rotated.needs_rewrap(token_v1)
    new_token = rotated.encrypt("x", context="c")
    assert rotated.key_id_of(new_token) == "k2"

    rewrapped = rotated.rewrap(token_v1)
    assert rotated.key_id_of(rewrapped) == "k2"
    assert not rotated.needs_rewrap(rewrapped)
    # Data ciphertext and nonce are unchanged; only the wrapped DEK moved.
    assert rewrapped.split(".")[3:] == token_v1.split(".")[3:]
    assert rotated.decrypt(rewrapped, context="customer_identities.value|r1") == "+919800000000"

    # Once k1 is retired, a re-wrapped record still decrypts and an un-rewrapped one does not.
    retired = cipher(active="k2", retired=frozenset({"k1"}))
    assert retired.decrypt(rewrapped, context="customer_identities.value|r1") == "+919800000000"
    with pytest.raises(EncryptionError):
        retired.decrypt(token_v1, context="customer_identities.value|r1")


def test_provider_guards() -> None:
    with pytest.raises(EncryptionError):
        LocalKeyProvider({"k1": K1}, "missing")
    with pytest.raises(EncryptionError):
        LocalKeyProvider({"k1": b"short"}, "k1")
    with pytest.raises(EncryptionError):
        LocalKeyProvider({"k1": K1}, "k1", retired=frozenset({"k1"}))
    p = LocalKeyProvider({"k1": K1, "k2": K2}, "k1")
    with pytest.raises(EncryptionError):
        p.wrap("k2", os.urandom(32))  # only the active KEK may wrap new keys


class FakeKms:
    """Stands in for a cloud KMS. Uses AES-GCM locally, purely to exercise the adapter contract."""

    def __init__(self) -> None:
        self.inner = LocalKeyProvider({"a": os.urandom(32)}, "a")
        self.calls: list[tuple[str, str]] = []

    def encrypt(self, key_id: str, plaintext: bytes, context: dict) -> bytes:
        self.calls.append(("encrypt", key_id))
        return self.inner.wrap("a", plaintext)

    def decrypt(self, key_id: str, ciphertext: bytes, context: dict) -> bytes:
        self.calls.append(("decrypt", key_id))
        if key_id == "arn:broken":
            raise RuntimeError("provider says: AccessDenied for arn:... (must not leak)")
        return self.inner.unwrap("a", ciphertext)


def test_kms_adapter_contract_and_error_sanitising() -> None:
    kms = FakeKms()
    c = EnvelopeCipher(KmsKeyProvider(kms, {"kms1": "arn:key/1"}, "kms1"))
    token = c.encrypt("hello", context="ctx")
    assert c.decrypt(token, context="ctx") == "hello"
    assert ("encrypt", "arn:key/1") in kms.calls

    broken = EnvelopeCipher(KmsKeyProvider(kms, {"kms1": "arn:broken"}, "kms1"))
    with pytest.raises(EncryptionError) as exc:
        broken.decrypt(token, context="ctx")
    assert "AccessDenied" not in str(exc.value)


def test_blind_index_is_deterministic_normalised_and_domain_separated() -> None:
    idx = BlindIndexer({"1": os.urandom(32), "2": os.urandom(32)}, "2")
    a = idx.compute("  +919800000000 ", purpose="phone")
    assert a == idx.compute("+919800000000", purpose="phone")
    assert a.startswith("bidx1:2:")
    assert "9800000000" not in a
    assert a != idx.compute("+919800000000", purpose="email")
    cands = idx.candidates("+919800000000", purpose="phone")
    assert cands[0] == a and cands[1].startswith("bidx1:1:") and len(cands) == 2


def test_blind_index_differs_per_key() -> None:
    a = BlindIndexer({"1": os.urandom(32)}, "1").compute("x", purpose="phone")
    b = BlindIndexer({"1": os.urandom(32)}, "1").compute("x", purpose="phone")
    assert a != b
