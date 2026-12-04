import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.exceptions import BadRequest, InvalidStateTransition
from app.integrations.bigship_vaas.identity import MockIdentityProvider
from app.modules.authentication.service import validate_redirect_uri
from app.modules.merchant.interfaces import InvalidMerchantCredentials
from app.modules.plugin_management.models import PluginInstallation
from app.modules.plugin_management.service import installation_health, validate_plugin_zip
from app.modules.plugin_management.state import INSTALLATION_STATES, Event, next_state
from app.shared import semver
from app.shared.url_safety import normalise_site_url
from tests.conftest import build_settings, staging_overrides
from tests.integration.phase2 import plugin_zip


def test_happy_path_transitions() -> None:
    s = "REGISTERED"
    for ev, expected in [(Event.INITIATE_CONNECT, "PENDING_AUTHORIZATION"), (Event.CODE_EXCHANGED, "AUTHORIZED"),
                         (Event.CONFIG_FETCHED, "CONFIGURING"), (Event.CHECKS_FAILED, "TESTING"), (Event.CHECKS_PASSED, "ACTIVE"),
                         (Event.DEACTIVATED, "INACTIVE")]:
        s = next_state(s, ev)
        assert s == expected
    assert next_state("INACTIVE", Event.REACTIVATED, previous="ACTIVE") == "ACTIVE"
    assert next_state("ACTIVE", Event.DISCONNECTED) == "DISCONNECTED"
    assert next_state("DISCONNECTED", Event.INITIATE_CONNECT) == "PENDING_AUTHORIZATION"


@pytest.mark.parametrize(
    ("state", "event"),
    [("REGISTERED", Event.CODE_EXCHANGED),  # cannot skip authorisation
     ("REGISTERED", Event.CHECKS_PASSED),  # cannot activate without authorisation
     ("AUTHORIZED", Event.CHECKS_PASSED),  # must fetch configuration first
     ("SUSPENDED", Event.INITIATE_CONNECT),  # suspended needs operator reinstatement
     ("SUSPENDED", Event.CHECKS_PASSED),
     ("ACTIVE", Event.CODE_EXCHANGED),
     ("REGISTERED", Event.DEACTIVATED)],
)
def test_invalid_transitions_rejected(state: str, event: Event) -> None:
    with pytest.raises(InvalidStateTransition):
        next_state(state, event)


def test_every_state_can_be_disconnected() -> None:
    assert all(next_state(s, Event.DISCONNECTED) == "DISCONNECTED" for s in INSTALLATION_STATES)


def test_semver() -> None:
    assert semver.lt("0.1.0", "0.2.0") and semver.lt("0.2.0-beta.1", "0.2.0") and not semver.lt("1.0.0", "0.9.9")
    assert not semver.is_valid("1.0") and not semver.is_valid("01.0.0")
    assert semver.loose_ge("6.7.1", "6.2") and not semver.loose_ge("7.3.0", "7.4") and not semver.loose_ge(None, "7.4")


def _inst(**kw) -> PluginInstallation:  # type: ignore[no-untyped-def]
    base = dict(status="ACTIVE", plugin_version="0.1.0", last_heartbeat_at=datetime.now(UTC), authorized_at=datetime.now(UTC),
                operational_status="ok")
    base.update(kw)
    return PluginInstallation(**base)


@pytest.mark.parametrize(
    ("kw", "expected"),
    [({}, "healthy"), ({"operational_status": "error"}, "degraded"),
     ({"last_heartbeat_at": datetime.now(UTC) - timedelta(hours=50)}, "stale"),
     ({"last_heartbeat_at": datetime.now(UTC) - timedelta(days=10)}, "unreachable"),
     ({"status": "INACTIVE"}, "deactivated"), ({"status": "DISCONNECTED"}, "disconnected"),
     ({"status": "SUSPENDED"}, "suspended"), ({"plugin_version": "0.0.9"}, "update_required"),
     ({"last_heartbeat_at": None}, "awaiting_first_heartbeat"), ({"status": "REGISTERED"}, "not_connected")],
)
def test_installation_health(kw: dict, expected: str) -> None:
    assert installation_health(_inst(**kw), now=datetime.now(UTC), stale_after=timedelta(hours=48), min_supported="0.1.0") == expected


def test_redirect_uri_must_be_fixed_callback_on_same_site() -> None:
    site = normalise_site_url("https://shop.example.in/store")
    validate_redirect_uri("https://shop.example.in/store/wp-admin/admin.php?page=bigship-checkout", site)  # connector <= 0.4.x
    validate_redirect_uri("https://shop.example.in/store/wp-admin/admin.php?page=zipsip", site)  # ZipSip 0.5.0+
    for bad in ("https://shop.example.in/wp-admin/admin.php?page=bigship-checkout",  # wrong subdirectory
                "https://SHOP.example.in.evil.com/store/wp-admin/admin.php?page=bigship-checkout",
                "https://shop.example.in:8443/store/wp-admin/admin.php?page=bigship-checkout"):
        with pytest.raises(BadRequest):
            validate_redirect_uri(bad, site)


def test_plugin_zip_validation() -> None:
    validate_plugin_zip(plugin_zip("0.1.0"), "0.1.0")
    with pytest.raises(ValueError):
        validate_plugin_zip(plugin_zip("0.1.0"), "0.2.0")


async def test_mock_identity_provider() -> None:
    p = MockIdentityProvider(build_settings())
    ident = await p.verify("mock-merchant:ABC_1:admin")
    assert ident.provider == "mock" and ident.bigship_merchant_ref == "ABC_1" and ident.roles == frozenset({"admin"})
    for bad in ("", "Bearer x", "mock-merchant:", "mock-merchant:a", f"mock-merchant:{uuid.uuid4()}'; drop"):
        with pytest.raises(InvalidMerchantCredentials):
            await p.verify(bad)


def test_mock_identity_provider_impossible_in_production_like_envs() -> None:
    s = build_settings(**staging_overrides())
    with pytest.raises(RuntimeError):
        MockIdentityProvider(s)
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="mock identity provider is forbidden"):
        build_settings(**staging_overrides(identity_provider="mock"))
    with pytest.raises(ValidationError, match="ALLOW_HTTP_STORE_URLS"):
        build_settings(**staging_overrides(allow_http_store_urls=True))
