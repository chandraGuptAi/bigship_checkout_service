"""Laravel and plain PHP as connector platforms: redirect callbacks, installation payloads and activation checks."""

import uuid

import pytest
from pydantic import ValidationError

from app.core.exceptions import BadRequest
from app.modules.authentication.service import validate_redirect_uri
from app.modules.plugin_management.models import CONNECTOR_PLATFORMS
from app.modules.plugin_management.schemas import REQUIRED_ACTIVATION_CHECKS, ActivationIn, InstallationIn
from app.modules.store.models import PLATFORMS
from app.shared.url_safety import normalise_site_url

CAPS = {"classic_checkout": True, "checkout_blocks": False, "hpos": False}
SITE = "https://shop.example.in"


def _installation(**kw):  # type: ignore[no-untyped-def]
    body = {"installation_uid": str(uuid.uuid4()), "site_url": SITE, "plugin_version": "1.0.0",
            "php_version": "8.3.4", "capabilities": CAPS, **kw}
    return InstallationIn.model_validate(body)


def test_platform_lists_agree() -> None:
    assert set(CONNECTOR_PLATFORMS) == set(PLATFORMS) == {"woocommerce", "bagisto", "laravel", "php"}
    assert set(REQUIRED_ACTIVATION_CHECKS) == set(PLATFORMS)


@pytest.mark.parametrize("uri", [
    "https://shop.example.in/zipsip/callback",
    "https://shop.example.in/admin/zipsip/callback",
    "https://shop.example.in/backoffice/v2/zipsip/callback",
])
def test_laravel_callbacks_accepted(uri: str) -> None:
    validate_redirect_uri(uri, normalise_site_url(SITE), "laravel")


@pytest.mark.parametrize("uri", [
    "https://shop.example.in/zipsip/callback.php",
    "https://shop.example.in/zipsip/callback",
    "https://shop.example.in/admin/zipsip/callback.php",
    "https://shop.example.in/a/b/c/zipsip/callback.php",
])
def test_php_callbacks_accepted(uri: str) -> None:
    validate_redirect_uri(uri, normalise_site_url(SITE), "php")


def test_callbacks_under_a_site_path() -> None:
    sub = normalise_site_url("https://shop.example.in/store")
    validate_redirect_uri("https://shop.example.in/store/zipsip/callback", sub, "laravel")
    validate_redirect_uri("https://shop.example.in/store/zipsip/callback.php", sub, "php")
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/zipsip/callback", sub, "laravel")


@pytest.mark.parametrize("platform", ["laravel", "php"])
@pytest.mark.parametrize("bad", [
    "https://evil.example.com/zipsip/callback",
    "https://shop.example.in/zipsip/callback?next=https://evil.example.com",
    "https://shop.example.in/zipsip/callback#frag",
    "https://shop.example.in/../zipsip/callback",
    "https://shop.example.in/a.b/zipsip/callback",
    "https://shop.example.in/zipsip/other",
    "https://user:pw@shop.example.in/zipsip/callback",
    "http://shop.example.in/zipsip/callback",
    "https://shop.example.in/wp-admin/admin.php?page=zipsip",
])
def test_callback_rejections(platform: str, bad: str) -> None:
    with pytest.raises(BadRequest):
        validate_redirect_uri(bad, normalise_site_url(SITE), platform)


def test_path_depth_limits() -> None:
    site = normalise_site_url(SITE)
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/a/b/c/zipsip/callback", site, "laravel")
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/zipsip/callback.php", site, "laravel")
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/a/b/c/d/zipsip/callback.php", site, "php")


def test_bagisto_rules_unchanged() -> None:
    site = normalise_site_url(SITE)
    with pytest.raises(BadRequest):
        validate_redirect_uri("https://shop.example.in/zipsip/callback", site, "bagisto")  # Bagisto needs its admin prefix
    validate_redirect_uri("https://shop.example.in/admin/zipsip/callback", site, "bagisto")


def test_installation_payloads() -> None:
    assert _installation(platform="laravel", platform_version="12.4.1").platform == "laravel"
    assert _installation(platform="php", platform_version="8.3.4").platform == "php"
    for platform in ("laravel", "php"):
        with pytest.raises(ValidationError, match="platform_version_required"):
            _installation(platform=platform)


def test_activation_checks() -> None:
    assert "laravel_compatible" in REQUIRED_ACTIVATION_CHECKS["laravel"]
    assert REQUIRED_ACTIVATION_CHECKS["php"][0] == "php_compatible"
    for platform in ("laravel", "php"):
        assert not {"wordpress_compatible", "woocommerce_active", "bagisto_compatible"} & set(REQUIRED_ACTIVATION_CHECKS[platform])
        body = ActivationIn.model_validate({"checks": dict.fromkeys(REQUIRED_ACTIVATION_CHECKS[platform], True)})
        assert all(body.checks.values())
