"""Basic address assistance for Address Fill (C4/D3): deterministic, local, no I/O.

* Normalisation: whitespace and control characters, PIN digits, state name/alias -> WooCommerce state code.
* Validation: required fields, PIN format, known state, and a **soft** PIN-prefix/state consistency check based on
  the public India Post PIN-zone layout (first two digits). A mismatch is reported as ``needs_attention``; nothing is
  ever corrected silently, and the customer's version always wins (R-AF4).
* Scoring, reasons analytics and review queues belong to Address Intelligence (Phase 4) and are not done here.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal

# WooCommerce 11.x state codes for India (i18n/states.php), with display names.
IN_STATES: dict[str, str] = {
    "AN": "Andaman and Nicobar Islands", "AP": "Andhra Pradesh", "AR": "Arunachal Pradesh", "AS": "Assam", "BR": "Bihar",
    "CH": "Chandigarh", "CT": "Chhattisgarh", "DD": "Daman and Diu", "DH": "Dadra and Nagar Haveli and Daman and Diu",
    "DL": "Delhi", "DN": "Dadra and Nagar Haveli", "GA": "Goa", "GJ": "Gujarat", "HP": "Himachal Pradesh", "HR": "Haryana",
    "JH": "Jharkhand", "JK": "Jammu and Kashmir", "KA": "Karnataka", "KL": "Kerala", "LA": "Ladakh", "LD": "Lakshadweep",
    "MH": "Maharashtra", "ML": "Meghalaya", "MN": "Manipur", "MP": "Madhya Pradesh", "MZ": "Mizoram", "NL": "Nagaland",
    "OD": "Odisha", "PB": "Punjab", "PY": "Puducherry", "RJ": "Rajasthan", "SK": "Sikkim", "TS": "Telangana",
    "TN": "Tamil Nadu", "TR": "Tripura", "UP": "Uttar Pradesh", "UK": "Uttarakhand", "WB": "West Bengal",
}

_ALIASES: dict[str, str] = {
    "orissa": "OD", "or": "OD", "pondicherry": "PY", "pondicherry (puducherry)": "PY", "uttaranchal": "UK", "ut": "UK",
    "chattisgarh": "CT", "chhatisgarh": "CT", "cg": "CT", "new delhi": "DL", "nct of delhi": "DL", "delhi ncr": "DL",
    "j&k": "JK", "jammu & kashmir": "JK", "andaman & nicobar islands": "AN", "andaman and nicobar": "AN", "tg": "TS",
    "telengana": "TS", "dadra & nagar haveli and daman & diu": "DH", "dādra and nagar haveli and damān and diu": "DH",
    "bombay": "MH",
}
_BY_NAME = {name.casefold(): code for code, name in IN_STATES.items()}

# First two PIN digits -> states/UTs that can legitimately use them (India Post zones; deliberately generous so the
# check produces "needs attention" only for clear contradictions). Unlisted prefixes are not checked.
_PIN_PREFIX_STATES: dict[str, frozenset[str]] = {}
for _prefixes, _codes in (
    (("11",), {"DL"}), (("12", "13"), {"HR"}), (("14", "15"), {"PB"}), (("16",), {"PB", "CH", "HR"}), (("17",), {"HP"}),
    (("18",), {"JK"}), (("19",), {"JK", "LA"}), (tuple(str(n) for n in range(20, 29)), {"UP", "UK"}),
    (tuple(str(n) for n in range(30, 35)), {"RJ"}), (("36", "37", "38", "39"), {"GJ", "DD", "DH", "DN"}),
    (("40",), {"MH", "GA"}), (("41", "42", "43", "44"), {"MH"}), (("45", "46", "47", "48"), {"MP"}), (("49",), {"CT"}),
    (("50",), {"TS", "AP"}), (("51", "52"), {"AP", "TS"}), (("53",), {"AP", "TS", "PY"}), (("56", "57", "58", "59"), {"KA"}),
    (("60", "61", "62", "63", "64"), {"TN", "PY"}), (("67", "68", "69"), {"KL", "LD", "PY"}),
    (("70", "71", "72", "73", "74"), {"WB", "SK", "AN"}), (("75", "76", "77"), {"OD"}), (("78",), {"AS"}),
    (("79",), {"AR", "ML", "MN", "MZ", "NL", "TR", "AS"}), (tuple(str(n) for n in range(80, 86)), {"BR", "JH"}),
):
    for _p in _prefixes:
        _PIN_PREFIX_STATES[_p] = frozenset(_codes)

_WS = re.compile(r"\s+")
_PIN = re.compile(r"^[1-9]\d{5}$")
REQUIRED = ("first_name", "line1", "city", "state", "pincode")
TEXT_FIELDS = ("first_name", "last_name", "company", "line1", "line2", "landmark", "city")

Status = Literal["ok", "needs_attention", "incomplete"]


@dataclass
class Assessment:
    status: Status
    normalized: dict[str, str | None]
    issues: list[dict[str, str]] = field(default_factory=list)
    changed_fields: list[str] = field(default_factory=list)


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    v = unicodedata.normalize("NFKC", value)
    v = "".join(ch for ch in v if unicodedata.category(ch)[0] != "C" or ch in "\t\n")
    v = _WS.sub(" ", v).strip(" ,")
    return v or None


def normalise_pincode(value: str | None) -> str | None:
    if value is None:
        return None
    digits = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", value))
    return digits or None


def state_code(value: str | None) -> str | None:
    """WooCommerce state code for a code, a name or a common alias; None when unknown."""
    if not value:
        return None
    v = clean_text(value) or ""
    if v.upper() in IN_STATES:
        return v.upper()
    key = v.casefold()
    return _BY_NAME.get(key) or _ALIASES.get(key)


def pincode_state_consistent(pincode: str, code: str) -> bool | None:
    """True/False when the prefix is known, None when the prefix is not covered (no claim either way)."""
    allowed = _PIN_PREFIX_STATES.get(pincode[:2])
    return None if allowed is None else code in allowed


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
