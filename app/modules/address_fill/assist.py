"""Basic address assistance for Address Fill (C4/D3): deterministic, local, no I/O. Not entitlement-gated as
ADDRESS_INTELLIGENCE: it must keep working when Address Intelligence is not purchased.

* Normalisation: whitespace and control characters, PIN digits, state name/alias -> WooCommerce state code.
* Validation: required fields, PIN format, known state, and a **soft** PIN-prefix/state consistency check based on
  the public India Post PIN-zone layout (first two digits). A mismatch is reported as ``needs_attention``; nothing is
  ever corrected silently, and the customer's version always wins (R-AF4).
* Scoring, the PIN directory, reasons analytics and review queues belong to Address Intelligence (Phase 4).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

# Shared, commercial-neutral primitives (Phase 4A). Address Fill keeps only the *basic* checks below; directory-backed
# validation and scoring are Address Intelligence (separate entitlement).
from app.shared.address.normalize import IN_STATES, PIN_RE, clean_text, normalise_pincode, pincode_state_consistent, state_code

_PIN = PIN_RE
__all__ = ["IN_STATES", "Assessment", "assess", "clean_text", "dedupe_material", "mask_text", "normalise_pincode", "state_code"]
REQUIRED = ("first_name", "line1", "city", "state", "pincode")
TEXT_FIELDS = ("first_name", "last_name", "company", "line1", "line2", "landmark", "city")

Status = Literal["ok", "needs_attention", "incomplete"]


@dataclass
class Assessment:
    status: Status
    normalized: dict[str, str | None]
    issues: list[dict[str, str]] = field(default_factory=list)
    changed_fields: list[str] = field(default_factory=list)


def assess(raw: dict[str, str | None]) -> Assessment:
    normalized: dict[str, str | None] = {}
    changed: list[str] = []
    for k in TEXT_FIELDS:
        original = raw.get(k)
        normalized[k] = clean_text(original)
        if original is not None and normalized[k] != original:
            changed.append(k)
    pin = normalise_pincode(raw.get("pincode"))
    normalized["pincode"] = pin
    if raw.get("pincode") is not None and pin != raw.get("pincode"):
        changed.append("pincode")
    code = state_code(raw.get("state"))
    normalized["state"] = code or clean_text(raw.get("state"))
    if raw.get("state") and code and code != raw.get("state"):
        changed.append("state")
    normalized["country"] = "IN"

    issues: list[dict[str, str]] = []
    missing = [f for f in REQUIRED if not normalized.get(f)]
    issues += [{"field": f, "code": "required"} for f in missing]
    if normalized.get("line1") and len(normalized["line1"] or "") < 3:
        issues.append({"field": "line1", "code": "too_short"})
    if pin and not _PIN.match(pin):
        issues.append({"field": "pincode", "code": "invalid_format"})
    if normalized.get("state") and code is None:
        issues.append({"field": "state", "code": "unknown_state"})
    if pin and _PIN.match(pin) and code and pincode_state_consistent(pin, code) is False:
        issues.append({"field": "pincode", "code": "pincode_state_mismatch"})

    hard = {"required", "too_short", "invalid_format", "unknown_state"}
    status: Status = "incomplete" if any(i["code"] in hard for i in issues) else ("needs_attention" if issues else "ok")
    return Assessment(status=status, normalized=normalized, issues=issues, changed_fields=sorted(set(changed)))


def dedupe_material(a: dict[str, str | None]) -> str:
    """Canonical string for the keyed dedupe hash: case-, space- and punctuation-insensitive."""
    parts = [a.get(k) or "" for k in ("first_name", "last_name", "line1", "line2", "landmark", "city", "state", "pincode")]
    return "|".join(re.sub(r"[\W_]+", "", p.casefold()) for p in parts)


def mask_text(value: str | None, keep: int = 3) -> str | None:
    """Preview shown before the customer picks an address (shoulder-surfing protection)."""
    if not value:
        return None
    return value[:keep] + "•" * min(6, max(1, len(value) - keep))
