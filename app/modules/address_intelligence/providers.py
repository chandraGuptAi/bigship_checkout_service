"""Provider integration for optional external address evidence (Phase 4E).

**No provider is enabled in Phase 4.** The only adapter (``Address_Subscription_api``) stays disabled: it forwards
address text to Gemini/Ola/Photon, needs a seller's BigShip token and has no PIN-lookup endpoint (PHASE_3_REPORT F1,
N7). That service is reused read-only and is not modified.

The registry makes any future provider safe to add. A provider is called only when **every** gate passes:

1. ``BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE=true`` (Address Intelligence's own switch; default off). Address Fill's
   ``BSC_ADDRESS_PROVIDER`` setting alone never sends Address Intelligence traffic anywhere.
2. A provider that sends address text or uses external AI also needs ``BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED``
   (DPA, Q9).
3. Outside local/test the provider's declared capability must say ``approved_for_production``.
4. The provider declares the capability being asked for (``verify``).
5. Its circuit breaker is closed (or half-open for one trial call).

Each call has a hard timeout, the response is validated, failures are classified, and only the provider name, the
outcome, the error class and the latency are logged (never address text, never the provider's message). Calls never
raise into the request path and never fabricate evidence: any failure is "no evidence". Provider evidence is recorded
with provenance but **does not change the deterministic score in rule set 1.0.0**.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from app.core.config import Settings
from app.modules.address_fill.interfaces import ProviderAddress, ProviderResult
from app.shared.address.types import NormalizedAddress, ProviderCapability

logger = logging.getLogger("app.address_intelligence.providers")

ProviderError = Literal["timeout", "transport", "bad_response", "provider_unavailable", "circuit_open"]
GateReason = Literal["not_enabled", "dpa_not_approved", "not_approved_for_production", "capability_missing"]
EvidenceStatus = Literal["verified", "needs_attention", "unable_to_verify", "unavailable", "not_configured", "disabled"]
_RESULT_STATUSES = frozenset({"verified", "needs_attention", "unable_to_verify", "unavailable"})
_SUGGESTION_KEYS = ("city", "state", "pincode", "locality")


@dataclass(frozen=True, slots=True)
class ProviderEvidence:
    """What an external provider said, with provenance. ``status`` is never invented when no call succeeded."""

    provider: str
    status: EvidenceStatus
    error: ProviderError | None = None
    gate: GateReason | None = None
    suggestion: dict[str, str] | None = None
    sources: tuple[str, ...] = ()
    latency_ms: int | None = None
    retrieved_at: str | None = None

    def provenance(self) -> dict[str, Any]:
        """PII-free summary safe to persist and return (no suggestion values)."""
        return {"provider": self.provider, "status": self.status, "error": self.error, "gate": self.gate,
                "sources": list(self.sources), "latency_ms": self.latency_ms, "retrieved_at": self.retrieved_at,
                "affects_score": False}


NOT_CONFIGURED = ProviderEvidence(provider="none", status="not_configured")


class AddressProviderAdapter(Protocol):
    name: str

    async def check(self, address: ProviderAddress, *, idempotency_key: str) -> ProviderResult: ...


@dataclass(frozen=True, slots=True)
class RegisteredProvider:
    capability: ProviderCapability
    adapter: AddressProviderAdapter


@dataclass
class CircuitBreaker:
    threshold: int = 5
    cooldown_s: float = 60.0
    failures: int = 0
    opened_at: float | None = None
    _trial_in_flight: bool = False

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if time.monotonic() - self.opened_at >= self.cooldown_s and not self._trial_in_flight:
            self._trial_in_flight = True  # half-open: exactly one trial call
            return True
        return False

    @property
    def is_open(self) -> bool:
        return self.opened_at is not None and time.monotonic() - self.opened_at < self.cooldown_s

    def record(self, ok: bool) -> None:
        self._trial_in_flight = False
        if ok:
            self.failures, self.opened_at = 0, None
            return
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()


def validate_result(result: object, expected_provider: str) -> ProviderResult | None:
    """Strict response schema check. Anything unexpected is a ``bad_response``, never partially trusted."""
    if not isinstance(result, ProviderResult):
        return None
    if result.status not in _RESULT_STATUSES or result.provider != expected_provider:
        return None
    if result.suggestion is not None and (
        not isinstance(result.suggestion, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in result.suggestion.items())
    ):
        return None
    if not isinstance(result.sources, list) or not all(isinstance(s, str) for s in result.sources):
        return None
    return result


@dataclass
class ProviderRegistry:
    settings: Settings
    providers: list[RegisteredProvider] = field(default_factory=list)
    breakers: dict[str, CircuitBreaker] = field(default_factory=dict)
    timeout_s: float = 1.5

    def register(self, provider: RegisteredProvider) -> None:
        if any(p.capability.name == provider.capability.name for p in self.providers):
            raise ValueError(f"provider {provider.capability.name!r} is already registered")
        self.providers.append(provider)

    def gate(self, p: RegisteredProvider, capability: str = "verify") -> GateReason | None:
        cap = p.capability
        if not self.settings.address_intelligence_external_evidence:
            return "not_enabled"
        if (cap.sends_address_text or cap.external_ai) and not self.settings.address_provider_external_ai_approved:
            return "dpa_not_approved"
        if self.settings.is_production_like and not cap.approved_for_production:
            return "not_approved_for_production"
        if capability not in cap.capabilities:
            return "capability_missing"
        return None

    def describe(self) -> list[dict[str, object]]:
        """Operator/merchant view of the registry (no secrets, no URLs)."""
        out: list[dict[str, object]] = []
        for p in self.providers:
            gate = self.gate(p)
            out.append({"name": p.capability.name, "capabilities": sorted(p.capability.capabilities), "enabled": gate is None,
                        "disabled_reason": gate, "sends_address_text": p.capability.sends_address_text,
                        "external_ai": p.capability.external_ai, "approved_for_production": p.capability.approved_for_production,
                        "circuit_open": self.breakers.get(p.capability.name, CircuitBreaker()).is_open})
        return out

    def _breaker(self, name: str) -> CircuitBreaker:
        return self.breakers.setdefault(name, CircuitBreaker())

    @staticmethod
    def _log(name: str, outcome: str, *, error: str | None = None, latency_ms: int | None = None) -> None:
        # Privacy-safe by construction: only fixed identifiers and numbers, never address text or provider messages.
        logger.info("address provider call", extra={"provider": name, "outcome": outcome, "error_class": error, "latency_ms": latency_ms})

    async def evidence(self, n: NormalizedAddress, *, idempotency_key: str) -> ProviderEvidence:
        if not self.providers:
            return NOT_CONFIGURED
        gated = [(p, self.gate(p)) for p in self.providers]
        usable = [p for p, g in gated if g is None]
        if not usable:
            return ProviderEvidence(provider=gated[0][0].capability.name, status="disabled", gate=gated[0][1])
        p = usable[0]
        name = p.capability.name
        breaker = self._breaker(name)
        if not breaker.allow():
            self._log(name, "skipped", error="circuit_open")
            return ProviderEvidence(provider=name, status="unavailable", error="circuit_open")
        started = time.monotonic()
        address = ProviderAddress(line1=n.line1 or "", line2=n.line2, landmark=n.landmark, city=n.city or "", state=n.state_name or "",
                                  pincode=n.pincode or "")
        error: ProviderError | None = None
        result: ProviderResult | None = None
        try:
            raw = await asyncio.wait_for(p.adapter.check(address, idempotency_key=idempotency_key), timeout=self.timeout_s)
            result = validate_result(raw, name)
            if result is None:
                error = "bad_response"
            elif result.status == "unavailable":
                error = "provider_unavailable"
        except TimeoutError:
            error = "timeout"
        except Exception:  # noqa: BLE001  adapters must never break an assessment
            error = "transport"
        latency = int((time.monotonic() - started) * 1000)
        breaker.record(error is None)
        self._log(name, "ok" if error is None else "failed", error=error, latency_ms=latency)
        if error is not None or result is None:
            return ProviderEvidence(provider=name, status="unavailable", error=error, latency_ms=latency)
        suggestion = {k: v[:200] for k, v in (result.suggestion or {}).items() if k in _SUGGESTION_KEYS}
        return ProviderEvidence(provider=name, status=result.status, suggestion=suggestion or None, sources=tuple(s[:64] for s in result.sources[:10]),
                                latency_ms=latency, retrieved_at=datetime.now(UTC).isoformat())


ADDRESS_SUBSCRIPTION_API_CAPABILITY = ProviderCapability(
    name="address_subscription_api", capabilities=frozenset({"verify"}), sends_address_text=True, external_ai=True,
    approved_for_production=False,  # Q9: no DPA, no service credential (needs a seller token), no PIN-lookup contract
)


def build_registry(settings: Settings, address_provider: object | None) -> ProviderRegistry:
    """Register the adapters that exist. Registration is not enablement: ``gate`` decides per call."""
    registry = ProviderRegistry(settings=settings, timeout_s=settings.address_provider_timeout_s)
    if address_provider is not None and getattr(address_provider, "name", "none") == "address_subscription_api":
        registry.register(RegisteredProvider(capability=ADDRESS_SUBSCRIPTION_API_CAPABILITY, adapter=address_provider))  # type: ignore[arg-type]
    return registry
