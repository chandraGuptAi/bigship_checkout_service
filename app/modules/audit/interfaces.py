"""Public interface of the audit module. Other modules depend on this file only."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

ActorType = Literal["merchant_user", "store", "customer", "service", "operator", "system"]
Outcome = Literal["success", "denied", "failure"]


@dataclass(frozen=True, slots=True)
class AuditEntry:
    actor_type: ActorType
    action: str  # dotted verb, e.g. "store.disconnect", "connect.code_replay"
    resource_type: str
    outcome: Outcome
    actor_id: str | None = None
    merchant_id: uuid.UUID | None = None
    store_id: uuid.UUID | None = None
    resource_id: str | None = None
    client_ip: str | None = None  # hashed before storage, never stored raw
    metadata: dict[str, Any] = field(default_factory=dict)  # must be PII-free; sensitive keys are redacted anyway


class AuditRecorder(Protocol):
    async def record(self, entry: AuditEntry) -> uuid.UUID: ...
