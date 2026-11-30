"""Authenticated principals. Tenant identity always comes from these, never from request bodies or headers."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class MerchantPrincipal:
    merchant_id: uuid.UUID
    bigship_merchant_ref: str
    user_ref: str
    identity_provider: str
    roles: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class StorePrincipal:
    store_id: uuid.UUID
    merchant_id: uuid.UUID
    installation_id: uuid.UUID
    family_id: uuid.UUID
    environment: str
    scopes: frozenset[str]
    jti: str
