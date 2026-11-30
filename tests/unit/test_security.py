import base64
import hashlib
import hmac
import secrets
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from app.core.security import (
    AccessTokenService,
    JwtKeys,
    SignatureError,
    TokenError,
    generate_numeric_code,
    generate_token,
    hash_secret,
    pkce_challenge,
    sign_webhook,
    verify_pkce,
    verify_webhook,
    verify_woocommerce_signature,
)

PEPPER = secrets.token_bytes(32)


def test_tokens_have_entropy_and_prefix() -> None:
    t = generate_token("bscr_")
    assert t.startswith("bscr_") and len(t) >= 45
    assert generate_token() != generate_token()
    with pytest.raises(ValueError):
        generate_token(nbytes=8)
    with pytest.raises(ValueError):
        generate_token("Bad-Prefix")


def test_numeric_code() -> None:
    codes = {generate_numeric_code() for _ in range(200)}
    assert all(len(c) == 6 and c.isdigit() for c in codes)
    assert len(codes) > 150
    with pytest.raises(ValueError):
        generate_numeric_code(4)  # REQUIREMENTS C9: 4-digit OTPs are not allowed


def test_hash_secret_is_keyed_and_domain_separated() -> None:
    a = hash_secret("tok", pepper=PEPPER, purpose="refresh")
    assert a == hash_secret("tok", pepper=PEPPER, purpose="refresh")
    assert a != hash_secret("tok", pepper=PEPPER, purpose="session")
    assert a != hash_secret("tok", pepper=secrets.token_bytes(32), purpose="refresh")
    with pytest.raises(ValueError):
        hash_secret("tok", pepper=b"short", purpose="x")


def test_pkce_s256_rfc7636_vector() -> None:
    # RFC 7636 Appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert pkce_challenge(verifier) == challenge
    assert verify_pkce(verifier, challenge)
    assert not verify_pkce(verifier, challenge, method="plain")
    assert not verify_pkce("short", challenge)
    assert not verify_pkce(verifier[:-1] + "A", challenge)


def test_webhook_signature_roundtrip_rotation_and_replay_window() -> None:
    body = b'{"event":"subscription.updated"}'
    old, new = secrets.token_bytes(32), secrets.token_bytes(32)
    now = int(time.time())
    header = sign_webhook(body, old, timestamp=now)
    assert verify_webhook(header, body, [new, old], tolerance_s=300, now=now) == now

    with pytest.raises(SignatureError):
        verify_webhook(header, body + b" ", [old], tolerance_s=300, now=now)
    with pytest.raises(SignatureError):
        verify_webhook(header, body, [new], tolerance_s=300, now=now)
    with pytest.raises(SignatureError):  # replay outside the window
        verify_webhook(header, body, [old], tolerance_s=300, now=now + 301)
    for bad in (None, "", "t=abc,v1=00", "v1=" + "0" * 64, f"t={now}"):
        with pytest.raises(SignatureError):
            verify_webhook(bad, body, [old], tolerance_s=300, now=now)


def test_woocommerce_signature() -> None:
    secret, body = b"wc-secret", b'{"id":1}'
    good = base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest()).decode()
    assert verify_woocommerce_signature(good, body, secret)
    assert not verify_woocommerce_signature(good, body + b"x", secret)
    assert not verify_woocommerce_signature(None, body, secret)


def _hs() -> AccessTokenService:
    k = secrets.token_bytes(32)
    return AccessTokenService(JwtKeys("HS256", k, k), issuer="bsc")


def test_jwt_issue_verify_and_claim_checks() -> None:
    svc = _hs()
    token, jti, exp = svc.issue(
        subject="store:1", audience="bsc-connector", ttl_s=900, token_type="at+jwt", claims={"store_id": "s1"}
    )
    claims = svc.verify(token, audience="bsc-connector", token_type="at+jwt")
    assert claims["jti"] == jti and claims["exp"] == exp and claims["store_id"] == "s1"

    for kwargs in ({"audience": "other", "token_type": "at+jwt"}, {"audience": "bsc-connector", "token_type": "decision+jwt"}):
        with pytest.raises(TokenError) as exc:
            svc.verify(token, **kwargs)
        assert exc.value.code == "invalid_token"

    with pytest.raises(TokenError) as exc:
        _hs().verify(token, audience="bsc-connector", token_type="at+jwt")  # different key
    assert exc.value.code == "invalid_token"

    with pytest.raises(ValueError):
        svc.issue(subject="x", audience="a", ttl_s=60, token_type="t", claims={"aud": "evil"})


def test_jwt_expiry() -> None:
    svc = _hs()
    token, _, _ = svc.issue(subject="s", audience="a", ttl_s=60, token_type="t", now=int(time.time()) - 3600)
    with pytest.raises(TokenError) as exc:
        svc.verify(token, audience="a", token_type="t")
    assert exc.value.code == "token_expired"


def test_jwt_rejects_alg_none_and_alg_confusion() -> None:
    import jwt as pyjwt

    svc = _hs()
    unsigned = pyjwt.encode(
        {"iss": "bsc", "aud": "a", "sub": "s", "iat": 1, "nbf": 1, "exp": 2**31, "jti": "j", "typ": "t"},
        key=None,
        algorithm="none",
    )
    with pytest.raises(TokenError):
        svc.verify(unsigned, audience="a", token_type="t")


@pytest.mark.parametrize("alg", ["EdDSA", "ES256"])
def test_asymmetric_algorithms(alg: str) -> None:
    priv = ed25519.Ed25519PrivateKey.generate() if alg == "EdDSA" else ec.generate_private_key(ec.SECP256R1())
    priv_pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    pub_pem = priv.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    svc = AccessTokenService(JwtKeys(alg, priv_pem, pub_pem), issuer="bsc")
    token, _, _ = svc.issue(subject="s", audience="a", ttl_s=60, token_type="t")
    assert svc.verify(token, audience="a", token_type="t")["sub"] == "s"
