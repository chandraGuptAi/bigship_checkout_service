import json

import pytest
from pydantic import ValidationError

from tests.conftest import b64key, build_settings, staging_overrides


def test_valid_test_settings() -> None:
    s = build_settings()
    assert s.environment == "test"
    assert s.trusted_session_default_days == 30
    assert not s.is_production_like


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"token_pepper": "short"}, "BSC_TOKEN_PEPPER"),
        ({"jwt_signing_key": "short"}, "BSC_JWT_SIGNING_KEY"),
        ({"active_kek_id": "missing"}, "BSC_ACTIVE_KEK_ID"),
        ({"local_keks": json.dumps({"k": "bm90LTMyLWJ5dGVz"})}, "32 bytes"),
        ({"local_keks": "not json"}, "JSON"),
        ({"active_blind_index_version": "9"}, "BLIND_INDEX"),
        ({"trusted_session_default_days": 40, "trusted_session_max_days": 30}, "DEFAULT_DAYS"),
        ({"trusted_gateway_enabled": True}, "TRUSTED_GATEWAY_SECRET"),
        ({"jwt_algorithm": "EdDSA"}, "VERIFICATION_KEY"),
        ({"api_prefix": "api/v1/"}, "paths must start"),
    ],
)
def test_invalid_settings_rejected(overrides: dict, fragment: str) -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(**overrides)
    assert fragment in str(exc.value)


def test_production_refuses_development_conveniences() -> None:
    with pytest.raises(ValidationError) as exc:
        build_settings(
            environment="production",
            debug=True,
            otp_dev_fixed_code="123456",
            outbound_allow_private_hosts=True,
            public_base_url="http://api.example.com",
        )
    msg = str(exc.value)
    for fragment in ("debug", "OTP_DEV_FIXED_CODE", "PRIVATE_HOSTS", "https", "local key provider", "HS256"):
        assert fragment in msg


def test_staging_allows_local_kek_but_not_debug() -> None:
    s = build_settings(**staging_overrides())
    assert s.is_production_like
    with pytest.raises(ValidationError):
        build_settings(**staging_overrides(debug=True))


def test_secrets_are_not_rendered_in_repr() -> None:
    key = b64key()
    s = build_settings(local_keks=json.dumps({"kek-1": key}))
    assert key not in repr(s)
    assert s.token_pepper.get_secret_value() not in repr(s)
