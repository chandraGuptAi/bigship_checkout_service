"""Phone number normalisation to E.164.

Deliberately small and strict: the OTP channel is India-only until a provider with DLT registration exists (Q4),
so Indian mobile numbers get full validation. Other country codes are accepted only when configured, and then
only as ``+`` followed by 8-15 digits. Nothing here performs I/O, and error messages never echo the input.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_SEPARATORS = re.compile(r"[\s().\-]")
_INDIA_MOBILE = re.compile(r"^[6-9]\d{9}$")
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


class InvalidPhone(ValueError):
    """The value is not a phone number we can send an OTP to. The message never contains the value."""

    def __init__(self, issue: str) -> None:
        super().__init__(issue)
        self.issue = issue


def normalise_phone(raw: str, *, allowed_country_codes: Iterable[str] = ("91",), default_country_code: str = "91") -> str:
    """Return the E.164 form (``+919876543210``) or raise :class:`InvalidPhone`.

    Accepted Indian inputs: ``9876543210``, ``09876543210``, ``919876543210``, ``+91 98765-43210``.
    """
    if not isinstance(raw, str) or len(raw) > 32:
        raise InvalidPhone("invalid_format")
    value = unicodedata.normalize("NFKC", raw).strip()
    value = _SEPARATORS.sub("", value)
    if value.startswith("00"):
        value = "+" + value[2:]
    if not value or not (value.isdigit() or (value[0] == "+" and value[1:].isdigit())):
        raise InvalidPhone("invalid_format")

    allowed = set(allowed_country_codes)
    if value.startswith("+"):
        e164 = value
    elif default_country_code == "91" and len(value) == 10:
        e164 = "+91" + value
    elif default_country_code == "91" and len(value) == 11 and value.startswith("0"):
        e164 = "+91" + value[1:]
    elif default_country_code == "91" and len(value) == 12 and value.startswith("91"):
        e164 = "+" + value
    else:
        raise InvalidPhone("invalid_format")

    if not _E164.match(e164):
        raise InvalidPhone("invalid_format")
    if e164.startswith("+91"):
        if "91" not in allowed:
            raise InvalidPhone("country_not_supported")
        if not _INDIA_MOBILE.match(e164[3:]):
            raise InvalidPhone("not_a_mobile_number")
        return e164
    if not any(e164[1:].startswith(cc) for cc in allowed if cc != "91"):
        raise InvalidPhone("country_not_supported")
    return e164


def mask_phone(e164: str) -> str:
    """Display form that is safe to return to the store: ``+91******3210``."""
    if len(e164) < 7:
        return "*" * len(e164)
    cc = 3 if e164.startswith("+91") else 1
    return e164[:cc] + "*" * (len(e164) - cc - 4) + e164[-4:]
