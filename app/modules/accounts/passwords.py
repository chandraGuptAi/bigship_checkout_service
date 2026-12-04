"""Password hashing (stdlib scrypt, no extra dependency) and the password policy.

Format: ``scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>``. Parameters are stored per hash so they can be raised later.
Hashing is CPU/memory heavy on purpose: call :func:`hash_password` / :func:`verify_password` through ``asyncio.to_thread``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

_N, _R, _P, _DKLEN, _SALT = 2**14, 8, 1, 32, 16
_MAXMEM = 64 * 1024 * 1024

_SPECIAL = re.compile(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>/?~`]")


def password_problems(password: str) -> list[str]:
    """Same rules as the BigShip user panel: 8-128 characters with upper, lower, digit and a special character."""
    out = []
    if not 8 <= len(password) <= 128:
        out.append("must be 8 to 128 characters")
    if not re.search(r"[A-Z]", password):
        out.append("needs an uppercase letter")
    if not re.search(r"[a-z]", password):
        out.append("needs a lowercase letter")
    if not re.search(r"[0-9]", password):
        out.append("needs a digit")
    if not _SPECIAL.search(password):
        out.append("needs a special character")
    return out


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN, maxmem=_MAXMEM)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=_DKLEN, maxmem=_MAXMEM)
        return hmac.compare_digest(dk, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False

