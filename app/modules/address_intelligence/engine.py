"""Deterministic address validation and explainable, versioned quality scoring (Phase 4C/4D).

Pure function of (customer address, reference evidence, rule set): no I/O, no randomness, no provider calls, so the
same input always gives the same assessment. Reference evidence is looked up by the caller (PinDirectory).

Evidence discipline:
* Only VALID and INVALID are confirmations. MISSING_INFORMATION, AMBIGUOUS and REFERENCE_UNAVAILABLE are not failures.
* A PIN absent from the reference is AMBIGUOUS, never INVALID: datasets are incomplete.
* Dimensions without usable evidence are excluded from the score's denominator instead of scoring zero.
* A confirmed critical inconsistency caps the score and the category, whatever the other dimensions say.
* Messages never contain the customer's text. The original address is never modified; corrections are suggestions.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Literal

from app.modules.address_intelligence.rules import DIMENSIONS, RuleSet
from app.shared.address.normalize import IN_STATES, PIN_RE, clean_text, normalise_pincode, pincode_state_consistent, place_key, state_code
from app.shared.address.parse import is_placeholder, parse
from app.shared.address.types import (
    CheckResult,
    EvidenceStatus,
    NormalizedAddress,
    QualityAssessment,
    ReferenceEvidence,
    Severity,
    StructuredAddress,
    SuggestedCorrection,
)

Outcome = Literal["PASS", "PARTIAL", "FAIL", "MISSING", "NOT_APPLICABLE", "UNAVAILABLE"]
_CREDIT = {"PASS": 1.0, "FAIL": 0.0, "MISSING": 0.0}
_SUPPORTED_COUNTRIES = {"", "in", "ind", "india", "bharat"}


@dataclass
class _Work:
    checks: list[CheckResult] = field(default_factory=list)
    suggestions: list[SuggestedCorrection] = field(default_factory=list)
    outcomes: dict[str, Outcome] = field(default_factory=dict)
    critical: bool = False
    required_missing: bool = False

    def check(self, code: str, dim: str, status: EvidenceStatus, sev: Severity, msg: str, fld: str | None = None) -> None:
        self.checks.append(CheckResult(code=code, dimension=dim, status=status, severity=sev, message=msg, field=fld))
        if sev is Severity.CRITICAL and status is EvidenceStatus.INVALID:
            self.critical = True


def normalize(addr: StructuredAddress) -> NormalizedAddress:
    changed = []
    out: dict[str, str | None] = {}
    for name in ("line1", "line2", "landmark", "city"):
        raw = getattr(addr, name)
        out[name] = clean_text(raw)
        if raw is not None and out[name] != raw:
            changed.append(name)
    pin = normalise_pincode(addr.pincode)
    if addr.pincode is not None and pin != addr.pincode:
        changed.append("pincode")
    code = state_code(addr.state)
    if addr.state and code and code != addr.state:
        changed.append("state")
    country = (clean_text(addr.country) or "IN").upper()
    return NormalizedAddress(
        line1=out["line1"], line2=out["line2"], landmark=out["landmark"], city=out["city"], state_code=code,
        state_name=IN_STATES.get(code or ""), pincode=pin, country="IN" if country.casefold() in _SUPPORTED_COUNTRIES else country,
        changed_fields=tuple(sorted(set(changed))), components=parse(addr.line1, addr.line2, addr.landmark),
    )


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _best_match(name: str, candidates: set[str]) -> tuple[str | None, float]:
    key = place_key(name)
    best, score = None, 0.0
    for c in candidates:
        s = 1.0 if place_key(c) == key else _similar(key, place_key(c))
        if s > score:
            best, score = c, s
    return best, score


def _text_mentions(text: str, name: str) -> bool:
    k = place_key(name)
    return len(k) >= 4 and re.search(r"\b" + re.escape(k) + r"\b", place_key(text)) is not None


# --------------------------------------------------------------------------------------------- dimensions


def _pin(n: NormalizedAddress, ref: ReferenceEvidence | None, w: _Work) -> None:
    if not n.pincode:
        w.required_missing = True
        w.outcomes["pin"] = "MISSING"
        w.check("PIN_MISSING", "pin", EvidenceStatus.MISSING_INFORMATION, Severity.CRITICAL, "The PIN code is missing.", "pincode")
    elif not PIN_RE.match(n.pincode):
        w.outcomes["pin"] = "FAIL"
        w.check("PIN_FORMAT_INVALID", "pin", EvidenceStatus.INVALID, Severity.CRITICAL, "The PIN code must be 6 digits and cannot start with 0.", "pincode")
    elif ref is None or not ref.available:
        w.outcomes["pin"] = "UNAVAILABLE"
        w.check("PIN_REFERENCE_UNAVAILABLE", "pin", EvidenceStatus.REFERENCE_UNAVAILABLE, Severity.INFO,
                "The PIN format is valid; no PIN reference data is available to confirm it.", "pincode")
    elif ref.found:
        w.outcomes["pin"] = "PASS"
        w.check("PIN_FOUND", "pin", EvidenceStatus.VALID, Severity.INFO, "The PIN code exists in the postal reference.", "pincode")
    else:
        w.outcomes["pin"] = "PARTIAL"
        w.check("PIN_NOT_IN_REFERENCE", "pin", EvidenceStatus.AMBIGUOUS, Severity.WARNING,
                "The PIN code was not found in the postal reference. It may be new or the reference may be incomplete.", "pincode")


def _city_state(addr: StructuredAddress, n: NormalizedAddress, ref: ReferenceEvidence | None, rules: RuleSet, w: _Work) -> None:
    dim = "city_state"
    if not n.city:
        w.required_missing = True
    if addr.state and n.state_code is None:
        w.check("STATE_UNKNOWN", dim, EvidenceStatus.INVALID, Severity.WARNING, "The state is not a recognised Indian state or union territory.", "state")
    if not n.city and not n.state_code:
        w.outcomes[dim] = "MISSING"
        w.check("CITY_STATE_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.CRITICAL, "The city and state are missing.", "city")
        return
    if ref is not None and ref.available and ref.found:
        ref_states = ref.states
        if n.state_code and ref_states and n.state_code not in ref_states:
            w.outcomes[dim] = "FAIL"
            w.check("PIN_STATE_MISMATCH", dim, EvidenceStatus.INVALID, Severity.CRITICAL, "The state does not match the PIN code.", "state")
            if len(ref_states) == 1:
                code = next(iter(ref_states))
                w.suggestions.append(SuggestedCorrection("state", addr.state, IN_STATES.get(code, code), "The PIN code belongs to this state.",
                                                         "postal_reference", "HIGH"))
            return
        places = ref.districts | ref.places
        state_ok = bool(n.state_code)
        if not n.state_code and len(ref_states) == 1:
            code = next(iter(ref_states))
            w.suggestions.append(SuggestedCorrection("state", addr.state, IN_STATES.get(code, code), "The PIN code belongs to this state.",
                                                     "postal_reference", "HIGH"))
        if not n.city:
            w.outcomes[dim] = "PARTIAL"
            w.check("CITY_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.CRITICAL, "The city is missing.", "city")
            if len(ref.districts) == 1:
                w.suggestions.append(SuggestedCorrection("city", None, next(iter(ref.districts)), "The PIN code belongs to this district.",
                                                         "postal_reference", "MEDIUM"))
            return
        match, score = _best_match(n.city, places)
        if match is not None and score >= rules.city_fuzzy_match:
            w.outcomes[dim] = "PASS" if state_ok else "PARTIAL"
            w.check("CITY_MATCHES_PIN", dim, EvidenceStatus.VALID, Severity.INFO, "The city matches the PIN code's area.", "city")
            if not state_ok:
                w.check("STATE_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING, "The state is missing.", "state")
            if score < 1.0 and place_key(n.city) != place_key(match):
                w.suggestions.append(SuggestedCorrection("city", addr.city, match, "Likely spelling of the city for this PIN code.",
                                                         "postal_reference", "MEDIUM"))
            return
        w.outcomes[dim] = "PARTIAL"
        w.check("CITY_NOT_IN_PIN_AREA", dim, EvidenceStatus.AMBIGUOUS, Severity.WARNING,
                "The city does not match the districts or post offices recorded for this PIN code.", "city")
        if match is not None and score >= rules.suggestion_fuzzy_match:
            w.suggestions.append(SuggestedCorrection("city", addr.city, match, "Closest place recorded for this PIN code.", "postal_reference", "LOW"))
        return
    # No usable reference for this PIN: only the public PIN-zone layout can contradict the state.
    if n.pincode and PIN_RE.match(n.pincode) and n.state_code and pincode_state_consistent(n.pincode, n.state_code) is False:
        w.outcomes[dim] = "PARTIAL"
        w.check("PIN_ZONE_STATE_MISMATCH", dim, EvidenceStatus.AMBIGUOUS, Severity.WARNING,
                "The state looks inconsistent with the PIN code's postal zone. Please check both.", "state")
        return
    if not n.state_code or not n.city:
        w.outcomes[dim] = "PARTIAL"
        w.check("STATE_MISSING" if not n.state_code else "CITY_MISSING", dim, EvidenceStatus.MISSING_INFORMATION,
                Severity.CRITICAL if not n.city else Severity.WARNING, "The state is missing." if not n.state_code else "The city is missing.",
                "state" if not n.state_code else "city")
        return
    w.outcomes[dim] = "UNAVAILABLE"
    w.check("CITY_STATE_UNVERIFIED", dim, EvidenceStatus.REFERENCE_UNAVAILABLE, Severity.INFO,
            "City and state are present but could not be checked against postal reference data.", "city")


def _house(n: NormalizedAddress, w: _Work) -> None:
    c, dim = n.components, "house"
    has_house, has_building = bool(c.house_identifier), bool(c.building)
    if c.address_type == "apartment":
        if has_house and has_building:
            w.outcomes[dim] = "PASS"
        elif has_house or has_building:
            w.outcomes[dim] = "PARTIAL"
            w.check("FLAT_OR_BUILDING_MISSING" if has_building else "BUILDING_NAME_MISSING", dim, EvidenceStatus.MISSING_INFORMATION,
                    Severity.WARNING, "Adding both the flat number and the building name may improve delivery.", "line1")
        else:
            w.outcomes[dim] = "MISSING"
            w.check("HOUSE_IDENTIFIER_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING,
                    "Additional building identification may improve delivery.", "line1")
    elif c.address_type == "rural":
        if has_house or has_building:
            w.outcomes[dim] = "PASS"
        elif c.village and (c.landmark_phrase or c.locality):
            w.outcomes[dim] = "PASS"
            w.check("RURAL_ALTERNATIVE_IDENTIFICATION", dim, EvidenceStatus.VALID, Severity.INFO,
                    "Village with a landmark or locality identifies this rural address without a house number.", "line1")
        else:
            w.outcomes[dim] = "PARTIAL"
            w.check("RURAL_IDENTIFICATION_LIMITED", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING,
                    "A landmark, house name or ward may help locate this village address.", "landmark")
    elif has_house or has_building or (c.address_type == "commercial" and c.commercial_unit and any(ch.isdigit() for ch in c.commercial_unit)):
        w.outcomes[dim] = "PASS"
    else:
        w.outcomes[dim] = "MISSING"
        w.check("HOUSE_IDENTIFIER_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING,
                "Additional building identification may improve delivery.", "line1")


def _street_locality(n: NormalizedAddress, ref: ReferenceEvidence | None, w: _Work) -> None:
    c, dim = n.components, "street_locality"
    text = " ".join(x for x in (n.line1, n.line2, n.landmark) if x)
    ref_match = bool(ref and ref.found and any(_text_mentions(text, p) for p in ref.places))
    if ref_match:
        w.check("LOCALITY_MATCHES_REFERENCE", dim, EvidenceStatus.VALID, Severity.INFO, "A locality recorded for this PIN code is mentioned.", "line2")
    if c.address_type == "rural":
        ok = bool(c.village or c.locality or ref_match)
        w.outcomes[dim] = "PASS" if ok else "MISSING"
        if not ok:
            w.check("VILLAGE_OR_LOCALITY_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING, "The village or locality is missing.", "line2")
        return
    has_street, has_locality = bool(c.street), bool(c.locality or ref_match)
    if has_street and has_locality:
        w.outcomes[dim] = "PASS"
    elif has_street or has_locality:
        w.outcomes[dim] = "PASS" if ref_match else "PARTIAL"
        if not ref_match:
            w.check("LOCALITY_MISSING" if has_street else "STREET_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.INFO,
                    "Adding the area/locality may improve delivery." if has_street else "Adding the street or road may improve delivery.", "line2")
    else:
        w.outcomes[dim] = "MISSING"
        w.check("STREET_LOCALITY_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING,
                "The street and the area/locality could not be identified.", "line1")


def _context(n: NormalizedAddress, w: _Work) -> None:
    if n.components.landmark_phrase:
        w.outcomes["context"] = "PASS"
    elif w.outcomes.get("house") == "PASS" and w.outcomes.get("street_locality") == "PASS":
        w.outcomes["context"] = "NOT_APPLICABLE"  # landmarks are not mandatory when identification is complete
    else:
        w.outcomes["context"] = "MISSING"
        w.check("LANDMARK_MAY_HELP", "context", EvidenceStatus.MISSING_INFORMATION, Severity.INFO, "A nearby landmark may help the courier.", "landmark")


def _format(addr: StructuredAddress, n: NormalizedAddress, rules: RuleSet, w: _Work) -> None:
    dim, issues = "format", 0
    if not n.line1:
        w.required_missing = True
        w.outcomes[dim] = "MISSING"
        w.check("ADDRESS_LINE_MISSING", dim, EvidenceStatus.MISSING_INFORMATION, Severity.CRITICAL, "The address line is missing.", "line1")
        return
    if n.components.placeholder_fields:
        w.outcomes[dim] = "FAIL"
        w.required_missing = True
        for f in n.components.placeholder_fields:
            w.check("PLACEHOLDER_TEXT", dim, EvidenceStatus.INVALID, Severity.CRITICAL, "This field contains placeholder text, not an address.", f)
        return
    if len(n.line1) < rules.short_line1_chars:
        issues += 1
        w.check("ADDRESS_LINE_TOO_SHORT", dim, EvidenceStatus.MISSING_INFORMATION, Severity.WARNING, "The address line is very short.", "line1")
    typed_pins = set(re.findall(r"(?<!\d)[1-9]\d{5}(?!\d)", " ".join(x for x in (n.line1, n.line2) if x)))
    if n.pincode and typed_pins and n.pincode not in typed_pins:
        issues += 1
        w.check("PIN_IN_ADDRESS_CONFLICT", dim, EvidenceStatus.INVALID, Severity.WARNING, "The address line contains a different PIN code.", "line1")
    if n.city and is_placeholder(n.city):
        issues += 1
        w.check("CITY_PLACEHOLDER", dim, EvidenceStatus.INVALID, Severity.WARNING, "The city field contains placeholder text.", "city")
    letters = re.sub(r"[^A-Za-z]", "", n.line1)
    if len(letters) >= 12 and letters.isupper():
        w.check("ALL_CAPS", dim, EvidenceStatus.VALID, Severity.INFO, "The address is written in capitals (acceptable).", "line1")
    if addr.line1 and n.line1 != addr.line1.strip():
        w.check("WHITESPACE_NORMALISED", dim, EvidenceStatus.VALID, Severity.INFO, "Extra spaces or control characters can be removed.", "line1")
    w.outcomes[dim] = "PASS" if issues == 0 else ("PARTIAL" if issues == 1 else "FAIL")


# --------------------------------------------------------------------------------------------- assessment


def assess(addr: StructuredAddress, ref: ReferenceEvidence | None, rules: RuleSet) -> QualityAssessment:
    n = normalize(addr)
    w = _Work()
    if n.country != "IN":
        return QualityAssessment(
            quality_score=None, quality_status="UNABLE_TO_ASSESS", evidence_confidence="LOW", completeness=0.0, consistency="UNVERIFIED",
            address_type=n.components.address_type, rule_version=rules.version, reference_dataset_version=None, recommended_action="MANUAL_CHECK",
            checks=[CheckResult("UNSUPPORTED_COUNTRY", "pin", EvidenceStatus.UNSUPPORTED_COUNTRY, Severity.INFO,
                                "Only Indian addresses can be assessed.", "country")],
        )
    _pin(n, ref, w)
    _city_state(addr, n, ref, rules, w)
    _house(n, w)
    _street_locality(n, ref, w)
    _context(n, w)
    _format(addr, n, rules, w)
    if n.state_code and addr.state and n.state_code != addr.state and not any(s.field == "state" for s in w.suggestions):
        w.suggestions.append(SuggestedCorrection("state", addr.state, IN_STATES[n.state_code], "Standard state name.", "normalisation", "HIGH"))
    if addr.pincode and n.pincode and n.pincode != addr.pincode and PIN_RE.match(n.pincode):
        w.suggestions.append(SuggestedCorrection("pincode", addr.pincode, n.pincode, "Spaces removed from the PIN code.", "normalisation", "HIGH"))

    applicable = {d: rules.weights[d] for d in DIMENSIONS if w.outcomes.get(d) not in ("NOT_APPLICABLE", "UNAVAILABLE")}
    total = sum(applicable.values())
    earned = sum(rules.weights[d] * (rules.partial_credit if w.outcomes[d] == "PARTIAL" else _CREDIT[w.outcomes[d]]) for d in applicable)
    dims = {d: {"outcome": w.outcomes.get(d), "weight": rules.weights[d], "applicable": d in applicable,
                "points": round(rules.weights[d] * (rules.partial_credit if w.outcomes.get(d) == "PARTIAL" else _CREDIT.get(w.outcomes.get(d) or "", 0.0)), 2)
                if d in applicable else None} for d in DIMENSIONS}

    ref_ok = bool(ref and ref.available and ref.found)
    if ref_ok and ref.dataset_kind == "official" and not any(o == "UNAVAILABLE" for o in w.outcomes.values()):  # type: ignore[union-attr]
        confidence: Literal["HIGH", "MEDIUM", "LOW"] = "HIGH"
    elif ref_ok or (ref is not None and ref.available):
        confidence = "MEDIUM"
    else:
        confidence = "LOW"
    city_dim = w.outcomes.get("city_state")
    consistency: Literal["CONSISTENT", "INCONSISTENT", "UNVERIFIED"] = (
        "INCONSISTENT" if w.critical or city_dim == "FAIL" else ("CONSISTENT" if ref_ok and city_dim == "PASS" else "UNVERIFIED"))
    c = n.components
    present = [bool(n.line1), bool(n.pincode and PIN_RE.match(n.pincode)), bool(n.city), bool(n.state_code),
               bool(c.house_identifier or c.building or (c.address_type == "rural" and c.village)),
               bool(c.street or c.locality or c.village)]
    completeness = round(sum(present) / len(present), 2)

    if total < rules.min_applicable_weight:
        score, status = None, "UNABLE_TO_ASSESS"
    else:
        score = round(100 * earned / total)
        if w.critical:
            score = min(score, rules.critical_score_cap)
        if w.required_missing:
            status = "INCOMPLETE"
        elif w.critical:
            status = "NEEDS_ATTENTION"
        elif score >= rules.high_quality_min:
            status = "HIGH_QUALITY"
        elif score >= rules.needs_attention_min:
            status = "NEEDS_ATTENTION"
        else:
            status = "INCOMPLETE"
    action = {"HIGH_QUALITY": "NONE", "NEEDS_ATTENTION": "REVIEW", "INCOMPLETE": "REQUEST_IMPROVEMENT", "UNABLE_TO_ASSESS": "MANUAL_CHECK"}[status]
    return QualityAssessment(
        quality_score=score, quality_status=status, evidence_confidence=confidence, completeness=completeness,  # type: ignore[arg-type]
        consistency=consistency, address_type=c.address_type, rule_version=rules.version,
        reference_dataset_version=ref.dataset_version if ref is not None else None, recommended_action=action,  # type: ignore[arg-type]
        checks=w.checks, suggestions=w.suggestions, dimensions=dims,
    )
