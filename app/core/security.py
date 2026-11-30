"""Security primitives: opaque tokens, keyed hashing, PKCE, webhook signatures, and access JWTs.

These are building blocks. The flows that use them (store connect, refresh rotation, customer sessions) live in
their modules.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import jwt

# ---------------------------------------------------------------------------------------------------------------
# Opaque tokens and keyed hashes
# ---------------------------------------------------------------------------------------------------------------

_TOKEN_PREFIX_RE = re.compile(r"^[a-z]{2,8}_$")


def generate_token(prefix: str = "", nbytes: int = 32) -> str:
    """URL-safe random token with ``nbytes`` of entropy (≥ 256 bits by default) and an optional scanner-friendly prefix."""
    if nbytes < 16:
        raise ValueError("tokens need at least 128 bits of entropy")
    if prefix and not _TOKEN_PREFIX_RE.match(prefix):
        raise ValueError("prefix must be 2-8 lowercase letters followed by '_'")
    return prefix + secrets.token_urlsafe(nbytes)


def generate_numeric_code(digits: int = 6) -> str:
    if not 6 <= digits <= 10:
        raise ValueError("numeric codes must be 6-10 digits")
    return f"{secrets.randbelow(10**digits):0{digits}d}"


def hash_secret(value: str, *, pepper: bytes, purpose: str) -> str:
    """Keyed hash for storing tokens/OTPs. ``purpose`` separates domains, so a refresh token never matches a session token."""
    if len(pepper) < 32:
        raise ValueError("pepper must be at least 32 bytes")
    mac = hmac.new(pepper, purpose.encode() + b"\x00" + value.encode(), hashlib.sha256)
    return mac.hexdigest()


def constant_time_equals(a: str | bytes, b: str | bytes) -> bool:
    a_b = a.encode() if isinstance(a, str) else a
    b_b = b.encode() if isinstance(b, str) else b
    return hmac.compare_digest(a_b, b_b)


# ---------------------------------------------------------------------------------------------------------------
# PKCE (RFC 7636): S256 only; "plain" is refused
# ---------------------------------------------------------------------------------------------------------------

_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_valid_code_challenge(challenge: str, method: str) -> bool:
    return method == "S256" and bool(_CHALLENGE_RE.match(challenge))


def verify_pkce(verifier: str, challenge: str, method: str = "S256") -> bool:
    if method != "S256" or not _VERIFIER_RE.match(verifier) or not _CHALLENGE_RE.match(challenge):
        return False
    return hmac.compare_digest(pkce_challenge(verifier), challenge)


# ---------------------------------------------------------------------------------------------------------------
# Webhook signatures:  X-BSC-Signature: t=<unix>,v1=<hex>[,v1=<hex>...]
# ---------------------------------------------------------------------------------------------------------------


class SignatureError(Exception):
    """Signature missing, malformed, stale or wrong. The reason is internal only and is not returned to callers."""


def sign_webhook(body: bytes, secret: bytes, *, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    mac = hmac.new(secret, f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify_webhook(
    header: str | None,
    body: bytes,
    secrets_: Iterable[bytes],
    *,
    tolerance_s: int,
    now: int | None = None,
) -> int:
    """Verify against any of the active secrets (rotation). Returns the signed timestamp on success."""
    if not header:
        raise SignatureError("missing signature")
    timestamp: int | None = None
    candidates: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t" and value.isdigit():
            timestamp = int(value)
        elif key == "v1" and re.fullmatch(r"[0-9a-f]{64}", value):
            candidates.append(value)
    if timestamp is None or not candidates:
        raise SignatureError("malformed signature header")
    current = int(time.time()) if now is None else now
    if abs(current - timestamp) > tolerance_s:
        raise SignatureError("timestamp outside tolerance")
    signed = f"{timestamp}.".encode() + body
    for secret in secrets_:
        expected = hmac.new(secret, signed, hashlib.sha256).hexdigest()
        if any(hmac.compare_digest(expected, c) for c in candidates):
            return timestamp
    raise SignatureError("signature mismatch")


def verify_woocommerce_signature(header: str | None, body: bytes, secret: bytes) -> bool:
    """WooCommerce native webhooks: base64(HMAC-SHA256(secret, raw body)). There is no timestamp; dedupe by delivery id."""
    if not header:
        return False
    expected = base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, header.strip())


# ---------------------------------------------------------------------------------------------------------------
# Access tokens (JWT)
# ---------------------------------------------------------------------------------------------------------------


class TokenError(Exception):
    def __init__(self, code: str) -> None:  # "token_expired" | "invalid_token"
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class JwtKeys:
    algorithm: str
    signing_key: Any
    verification_key: Any


class AccessTokenService:
    """Issues and verifies short-lived JWTs. Only the configured algorithm is accepted (no ``alg`` confusion)."""

    _RESERVED = frozenset({"iss", "aud", "sub", "iat", "nbf", "exp", "jti", "typ"})

    def __init__(self, keys: JwtKeys, *, issuer: str, leeway_s: int = 30) -> None:
        if keys.algorithm not in ("HS256", "ES256", "EdDSA"):
            raise ValueError("unsupported JWT algorithm")
        self._keys = keys
        self._issuer = issuer
        self._leeway = leeway_s

    def issue(
        self,
        *,
        subject: str,
        audience: str,
        ttl_s: int,
        token_type: str,
        claims: Mapping[str, Any] | None = None,
        now: int | None = None,
    ) -> tuple[str, str, int]:
        """Returns ``(token, jti, expires_at)``."""
        extra = dict(claims or {})
        if clash := self._RESERVED.intersection(extra):
            raise ValueError(f"reserved claims cannot be overridden: {sorted(clash)}")
        iat = int(time.time()) if now is None else now
        jti = uuid.uuid4().hex
        payload = {
            "iss": self._issuer,
            "aud": audience,
            "sub": subject,
            "iat": iat,
            "nbf": iat,
            "exp": iat + ttl_s,
            "jti": jti,
            "typ": token_type,
            **extra,
        }
        token = jwt.encode(payload, self._keys.signing_key, algorithm=self._keys.algorithm)
        return token, jti, iat + ttl_s

    def verify(self, token: str, *, audience: str, token_type: str) -> dict[str, Any]:
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                self._keys.verification_key,
                algorithms=[self._keys.algorithm],
                audience=audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["iss", "aud", "sub", "iat", "nbf", "exp", "jti", "typ"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenError("token_expired") from exc
        except jwt.PyJWTError as exc:
            raise TokenError("invalid_token") from exc
        if claims.get("typ") != token_type:
            raise TokenError("invalid_token")
        return claims


def build_access_token_service(settings: object) -> AccessTokenService:
    from app.core.config import Settings

    assert isinstance(settings, Settings)
    signing = settings.jwt_signing_key.get_secret_value()
    if settings.jwt_algorithm == "HS256":
        keys = JwtKeys("HS256", signing.encode(), signing.encode())
    else:
        keys = JwtKeys(settings.jwt_algorithm, signing, settings.jwt_verification_key)
    return AccessTokenService(keys, issuer=settings.jwt_issuer)
