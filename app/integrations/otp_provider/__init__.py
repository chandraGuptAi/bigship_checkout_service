"""OTP delivery adapters for the ``customer_identity.interfaces.OtpSender`` port.

Only a development mock exists. A real SMS provider (DLT templates, sender id, cost owner) is open question Q4.
``disabled`` means no provider: OTP send answers 503 with ``fallback: true`` and checkout continues normally.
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
    return None
