"""Bagisto as a second connector platform: redirect callbacks, installation payloads and activation checks."""

import uuid

import pytest
from pydantic import ValidationError

from app.core.exceptions import BadRequest
from app.modules.authentication.service import validate_redirect_uri
from app.modules.plugin_management.schemas import REQUIRED_ACTIVATION_CHECKS, ActivationIn, InstallationIn
from app.shared.url_safety import normalise_site_url

CAPS = {"classic_checkout": True, "checkout_blocks": False, "hpos": False}


def _installation(**kw):  # type: ignore[no-untyped-def]
    body = {"installation_uid": str(uuid.uuid4()), "site_url": "https://shop.example.in", "plugin_version": "1.0.0",
            "php_version": "8.3.4", "capabilities": CAPS, **kw}
    return InstallationIn.model_validate(body)


def test_bagisto_callback_accepted_on_same_site() -> None:
    site = normalise_site_url("https://shop.example.in")
    validate_redirect_uri("https://shop.example.in/admin/zipsip/callback", site)
    validate_redirect_uri("https://shop.example.in/admin/zipsip/callback", site, "bagisto")
    validate_redirect_uri("https://shop.example.in/backoffice_2/zipsip/callback", site, "bagisto")  # custom admin prefix
    sub = normalise_site_url("https://shop.example.in/store")
    validate_redirect_uri("https://shop.example.in/store/admin/zipsip/callback", sub, "bagisto")


@pytest.mark.parametrize("bad", [
    "https://evil.example.com/admin/zipsip/callback",
    "https://shop.example.in/admin/zipsip/callback?next=https://evil.example.com",
    "https://shop.example.in/admin/zipsip/callback#frag",
    "https://shop.example.in/a/b/zipsip/callback",
    "https://shop.example.in/../zipsip/callback",
    "https://shop.example.in/admin/zipsip/other",
    "https://user:pw@shop.example.in/admin/zipsip/callback",
    "http://shop.example.in/admin/zipsip/callback",
])
def test_bagisto_callback_rejections(bad: str) -> None:
    site = normalise_site_url("https://shop.example.in")
    with pytest.raises(BadRequest):
        validate_redirect_uri(bad, site, "bagisto")


def test_callback_must_match_the_installation_platform() -> None:
    site = normalise_site_url("https://shop.example.in")
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/wp-admin/admin.php?page=zipsip", site, "bagisto")
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/admin/zipsip/callback", site, "woocommerce")
    validate_redirect_uri("https://shop.example.in/wp-admin/admin.php?page=zipsip", site, "woocommerce")


def test_installation_payload_per_platform() -> None:
    assert _installation(wp_version="6.7.1").platform == "woocommerce"  # existing WordPress connectors are unchanged
    assert _installation(platform="bagisto", platform_version="2.4.1").platform_version == "2.4.1"
    with pytest.raises(ValidationError, match="wp_version_required"):
        _installation()
    with pytest.raises(ValidationError, match="platform_version_required"):
        _installation(platform="bagisto")
    with pytest.raises(ValidationError):
        _installation(platform="magento", platform_version="2.4.7")


def test_activation_checks_per_platform() -> None:
    assert "wordpress_compatible" in REQUIRED_ACTIVATION_CHECKS["woocommerce"]
    assert "bagisto_compatible" in REQUIRED_ACTIVATION_CHECKS["bagisto"]
    assert not {"wordpress_compatible", "woocommerce_active"} & set(REQUIRED_ACTIVATION_CHECKS["bagisto"])
    body = ActivationIn.model_validate({"checks": dict.fromkeys(REQUIRED_ACTIVATION_CHECKS["bagisto"], True)})
    assert all(body.checks.values())
