"""BigShip /api/login envelope: the panel's hybrid AES-256-GCM + RSA-OAEP(SHA-256) format, checked by decrypting it back."""

import base64
import json
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.integrations.bigship_vaas.login import encrypt_login_envelope, load_login_public_key


def _keypair() -> tuple[rsa.RSAPrivateKey, str]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private, pem


def test_envelope_decrypts_to_body_with_ts_and_nonce() -> None:
    private, pem = _keypair()
    env = encrypt_login_envelope({"email": "a@b.in", "password": "P@ss-1234", "ip_address": "1.2.3.4"}, load_login_public_key(pem))
    assert set(env) == {"encryptedKey", "iv", "data"}
    aes_key = private.decrypt(
        base64.b64decode(env["encryptedKey"]), padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    iv = base64.b64decode(env["iv"])
    assert len(aes_key) == 32 and len(iv) == 12
    body = json.loads(AESGCM(aes_key).decrypt(iv, base64.b64decode(env["data"]), None))
    assert body["email"] == "a@b.in" and body["password"] == "P@ss-1234" and body["ip_address"] == "1.2.3.4"
    assert abs(body["ts"] - time.time() * 1000) < 5000 and len(body["nonce"]) == 32
    assert "P@ss-1234" not in json.dumps(env)


def test_each_envelope_is_fresh_and_escaped_pem_loads() -> None:
    _, pem = _keypair()
    key = load_login_public_key(pem.replace("\n", "\n"))  # one-line .env form
    a, b = encrypt_login_envelope({"x": 1}, key), encrypt_login_envelope({"x": 1}, key)
    assert a["iv"] != b["iv"] and a["data"] != b["data"] and a["encryptedKey"] != b["encryptedKey"]
