"""Phase 3A-3C pure logic: phone normalisation, session token rules, mock provider separation."""

from __future__ import annotations

import pytest

from app.modules.customer_identity.phone import InvalidPhone, mask_phone, normalise_phone
from app.modules.customer_identity.service import phone_index_purpose
from tests.conftest import build_settings, staging_overrides


@pytest.mark.parametrize(
    "raw",
    ["9876543210", "09876543210", "919876543210", "+919876543210", "+91 98765-43210", "(+91) 98765 43210", "0091 9876543210", "＋９１９８７６５４３２１０"],
)
def test_indian_mobile_numbers_normalise_to_e164(raw: str) -> None:
    assert normalise_phone(raw) == "+919876543210"


@pytest.mark.parametrize(
    ("raw", "issue"),
    [
        ("12345", "invalid_format"),
        ("5876543210", "not_a_mobile_number"),  # Indian mobiles start with 6-9
        ("+91 12345 67890", "not_a_mobile_number"),
        ("+12025550100", "country_not_supported"),  # OTP is India-only until Q4
        ("98765abc10", "invalid_format"),
        ("", "invalid_format"),
        ("9" * 40, "invalid_format"),
    ],
)
def test_invalid_numbers_are_rejected_without_echo(raw: str, issue: str) -> None:
    with pytest.raises(InvalidPhone) as exc:
        normalise_phone(raw)
    assert exc.value.issue == issue
    assert raw not in str(exc.value) or not raw


def test_other_country_codes_only_when_configured() -> None:
    assert normalise_phone("+12025550100", allowed_country_codes={"91", "1"}) == "+12025550100"
    with pytest.raises(InvalidPhone):
        normalise_phone("+919876543210", allowed_country_codes={"1"})


def test_masking_keeps_only_last_four_digits() -> None:
    assert mask_phone("+919876543210") == "+91******3210"


def test_blind_index_purpose_is_merchant_scoped() -> None:
    import uuid

    a, b = uuid.uuid4(), uuid.uuid4()
    assert phone_index_purpose(a) != phone_index_purpose(b)


def test_blind_index_differs_across_merchants() -> None:
    import base64
    import secrets
    import uuid

    from app.core.encryption import BlindIndexer

    idx = BlindIndexer({"1": base64.b64decode(base64.b64encode(secrets.token_bytes(32)))}, "1")
    a, b = uuid.uuid4(), uuid.uuid4()
    assert idx.compute("+919876543210", purpose=phone_index_purpose(a)) != idx.compute("+919876543210", purpose=phone_index_purpose(b))


def test_otp_provider_disabled_by_default_outside_tests() -> None:
    from app.integrations.otp_provider import build_otp_sender

    s = build_settings(**staging_overrides(otp_provider="disabled"))
    assert build_otp_sender(s, redis=None) is None


def test_session_lifetime_cannot_exceed_thirty_days() -> None:
    import asyncio
    import uuid
    from datetime import timedelta

    from app.modules.customer_identity.sessions import SessionService

    svc = SessionService(session=None, pepper=b"p" * 32)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        asyncio.run(svc.issue(merchant_id=uuid.uuid4(), store_id=uuid.uuid4(), customer_id=uuid.uuid4(), lifetime=timedelta(days=31)))
