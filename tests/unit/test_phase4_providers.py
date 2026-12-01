"""Phase 4E: provider registry gates, response validation, failure classification, circuit breaker, privacy-safe logs.

No network: adapters are in-process fakes. The real ``Address_Subscription_api`` adapter is only registered, never
called (it stays disabled in every configuration tested here).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

import pytest

from app.core.config import Settings
from app.integrations.address_provider import build_address_provider
from app.modules.address_fill.interfaces import ProviderAddress, ProviderResult
from app.modules.address_intelligence.engine import normalize
from app.modules.address_intelligence.providers import (
    ADDRESS_SUBSCRIPTION_API_CAPABILITY,
    CircuitBreaker,
    ProviderRegistry,
    RegisteredProvider,
    build_registry,
    validate_result,
)
from app.modules.address_intelligence.reviews import ACTIONS, OVERRIDE_ROLES, TERMINAL, TRANSITIONS
from app.shared.address.types import ProviderCapability, StructuredAddress
from tests.conftest import build_settings, staging_overrides

SECRET_LINE = "Flat 7 Secret Garden Residency"
ADDR = normalize(StructuredAddress(line1=SECRET_LINE, line2="Khar West", city="Mumbai", state="MH", pincode="400050"))
LOCAL_CAP = ProviderCapability(name="fake", capabilities=frozenset({"verify"}), sends_address_text=False, external_ai=False,
                               approved_for_production=False)
AI_CAP = ProviderCapability(name="fake", capabilities=frozenset({"verify"}), sends_address_text=True, external_ai=True,
                            approved_for_production=False)


@dataclass
class FakeAdapter:
    name: str = "fake"
    result: object = None
    delay_s: float = 0.0
    raises: Exception | None = None
    calls: list[ProviderAddress] = field(default_factory=list)

    async def check(self, address: ProviderAddress, *, idempotency_key: str) -> ProviderResult:
        self.calls.append(address)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.raises:
            raise self.raises
        return self.result  # type: ignore[return-value]


def registry(cap: ProviderCapability = LOCAL_CAP, adapter: FakeAdapter | None = None, settings: Settings | None = None, timeout_s: float = 0.2):
    s = settings or build_settings(address_intelligence_external_evidence=True)
    r = ProviderRegistry(settings=s, timeout_s=timeout_s)
    a = adapter or FakeAdapter(result=ProviderResult(status="verified", provider="fake", sources=["fixture"]))
    r.register(RegisteredProvider(capability=cap, adapter=a))
    return r, a


async def test_no_provider_means_not_configured() -> None:
    r = ProviderRegistry(settings=build_settings())
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "not_configured" and ev.provider == "none" and ev.suggestion is None


async def test_registered_provider_is_disabled_by_default() -> None:
    r, a = registry(settings=build_settings())  # BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE defaults to false
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "disabled" and ev.gate == "not_enabled" and a.calls == []


async def test_external_ai_provider_needs_dpa_approval() -> None:
    r, a = registry(cap=AI_CAP)
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "disabled" and ev.gate == "dpa_not_approved" and a.calls == []
    r2, a2 = registry(cap=AI_CAP, settings=build_settings(address_intelligence_external_evidence=True, address_provider_external_ai_approved=True))
    assert (await r2.evidence(ADDR, idempotency_key="k" * 16)).status == "verified" and len(a2.calls) == 1


async def test_production_like_requires_production_approval() -> None:
    s = build_settings(address_intelligence_external_evidence=True)
    object.__setattr__(s, "environment", "staging")  # bypass startup validation to exercise the per-call gate itself
    r, a = registry(settings=s)
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.gate == "not_approved_for_production" and a.calls == []


async def test_capability_must_be_declared() -> None:
    cap = ProviderCapability(name="fake", capabilities=frozenset({"geocode"}), sends_address_text=False, external_ai=False,
                             approved_for_production=False)
    r, a = registry(cap=cap)
    assert (await r.evidence(ADDR, idempotency_key="k" * 16)).gate == "capability_missing" and a.calls == []


async def test_valid_response_keeps_provenance_and_only_known_suggestion_keys() -> None:
    res = ProviderResult(status="needs_attention", provider="fake", suggestion={"city": "Mumbai", "phone": "x", "pincode": "400050"},
                         sources=["fixture-map"])
    r, _ = registry(adapter=FakeAdapter(result=res))
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "needs_attention" and ev.suggestion == {"city": "Mumbai", "pincode": "400050"}
    assert ev.sources == ("fixture-map",) and ev.retrieved_at and ev.latency_ms is not None
    prov = ev.provenance()
    assert prov["affects_score"] is False and "suggestion" not in prov


@pytest.mark.parametrize("bad", [
    None, {"status": "verified"}, ProviderResult(status="weird", provider="fake"),  # type: ignore[arg-type]
    ProviderResult(status="verified", provider="other"), ProviderResult(status="verified", provider="fake", suggestion={"city": 5}),  # type: ignore[dict-item]
    ProviderResult(status="verified", provider="fake", sources="abc"),  # type: ignore[arg-type]
])
async def test_invalid_responses_are_rejected_not_trusted(bad: object) -> None:
    assert validate_result(bad, "fake") is None
    r, _ = registry(adapter=FakeAdapter(result=bad))
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "unavailable" and ev.error == "bad_response" and ev.suggestion is None


async def test_timeout_and_transport_errors_are_classified() -> None:
    r, _ = registry(adapter=FakeAdapter(delay_s=1.0), timeout_s=0.05)
    assert (await r.evidence(ADDR, idempotency_key="k" * 16)).error == "timeout"
    r2, _ = registry(adapter=FakeAdapter(raises=RuntimeError("connection reset by " + SECRET_LINE)))
    ev = await r2.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.status == "unavailable" and ev.error == "transport"
    r3, _ = registry(adapter=FakeAdapter(result=ProviderResult(status="unavailable", provider="fake")))
    assert (await r3.evidence(ADDR, idempotency_key="k" * 16)).error == "provider_unavailable"


async def test_circuit_breaker_opens_and_allows_one_trial() -> None:
    a = FakeAdapter(raises=RuntimeError("down"))
    r, _ = registry(adapter=a)
    r.breakers["fake"] = CircuitBreaker(threshold=2, cooldown_s=0.05)
    for _ in range(2):
        await r.evidence(ADDR, idempotency_key="k" * 16)
    ev = await r.evidence(ADDR, idempotency_key="k" * 16)
    assert ev.error == "circuit_open" and len(a.calls) == 2
    assert r.describe()[0]["circuit_open"] is True
    await asyncio.sleep(0.06)
    b = r.breakers["fake"]
    assert b.allow() is True and b.allow() is False  # half-open: exactly one trial
    b.record(True)
    assert b.allow() is True and b.failures == 0


async def test_logs_never_contain_address_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app.address_intelligence.providers")
    r, _ = registry(adapter=FakeAdapter(raises=RuntimeError("upstream said " + SECRET_LINE)))
    await r.evidence(ADDR, idempotency_key="k" * 16)
    r2, _ = registry()
    await r2.evidence(ADDR, idempotency_key="k" * 16)
    assert caplog.records
    for rec in caplog.records:
        blob = rec.getMessage() + repr(rec.__dict__)
        assert SECRET_LINE not in blob and "Khar" not in blob and "400050" not in blob


def test_duplicate_registration_is_rejected() -> None:
    r, _ = registry()
    with pytest.raises(ValueError, match="already registered"):
        r.register(RegisteredProvider(capability=LOCAL_CAP, adapter=FakeAdapter()))


def test_address_subscription_api_is_registered_but_never_enabled() -> None:
    assert ADDRESS_SUBSCRIPTION_API_CAPABILITY.external_ai and not ADDRESS_SUBSCRIPTION_API_CAPABILITY.approved_for_production
    s = build_settings(address_provider="address_subscription_api", address_provider_base_url="http://127.0.0.1:1",
                       address_provider_token="t" * 20, address_provider_external_ai_approved=True)
    reg = build_registry(s, build_address_provider(s))
    view = reg.describe()
    assert [v["name"] for v in view] == ["address_subscription_api"]
    assert view[0]["enabled"] is False and view[0]["disabled_reason"] == "not_enabled"
    assert build_registry(build_settings(), build_address_provider(build_settings())).providers == []


def test_external_evidence_switch_is_forbidden_outside_local_and_test() -> None:
    with pytest.raises(ValueError, match="BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE"):
        build_settings(**staging_overrides(address_intelligence_external_evidence=True))
    assert build_settings(**staging_overrides()).address_intelligence_external_evidence is False


def test_review_transition_table_is_consistent() -> None:
    assert set(TRANSITIONS) | TERMINAL == {"PENDING_REVIEW", "CONFIRMED", "IMPROVEMENT_REQUESTED", "CORRECTED", "RESOLVED", "CANCELLED"}
    for state, moves in TRANSITIONS.items():
        assert moves["cancel"] == "CANCELLED" and moves["override"] == "RESOLVED" and moves["reassess"] == state
        assert all(target in set(TRANSITIONS) | TERMINAL for target in moves.values())
    assert "resolve" not in TRANSITIONS["PENDING_REVIEW"]  # resolving needs a decision first
    assert "open" not in ACTIONS and OVERRIDE_ROLES == {"owner", "admin"}
