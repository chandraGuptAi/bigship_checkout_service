"""OTP delivery adapters for the ``customer_identity.interfaces.OtpSender`` port.

* ``mock``: development only, codes go to a local dev inbox.
* ``bigship_sms``: BigShip shared SMS API (``bigship_sms.py``).
* ``disabled``: no provider. OTP send answers 503 with ``fallback: true`` and checkout continues normally.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings


def build_otp_sender(settings: Settings, redis: Any) -> Any:
    if settings.otp_provider == "mock":
        if settings.is_production_like:  # also refused by Settings validation
            raise RuntimeError("the mock OTP provider is forbidden outside local/test")
        from app.integrations.otp_provider.mock import MockOtpSender

        return MockOtpSender(redis, pepper=settings.token_pepper.get_secret_value().encode())
    if settings.otp_provider == "bigship_sms":
        from app.integrations.otp_provider.bigship_sms import BigShipSmsOtpSender

        if not (settings.bigship_sms_base_url and settings.bigship_sms_email and settings.bigship_sms_password):
            raise RuntimeError("BSC_OTP_PROVIDER=bigship_sms needs BSC_BIGSHIP_SMS_BASE_URL, _EMAIL and _PASSWORD")
        return BigShipSmsOtpSender(
            settings.bigship_sms_base_url, email=settings.bigship_sms_email,
            password=settings.bigship_sms_password.get_secret_value(), first_name=settings.bigship_sms_first_name,
            timeout_s=max(settings.outbound_timeout_s, 5.0),
        )
    return None
