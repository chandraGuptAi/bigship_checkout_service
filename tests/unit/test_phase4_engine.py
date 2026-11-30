"""Phase 4C/4D: deterministic validation and versioned scoring. Pure; synthetic addresses and synthetic reference."""

from __future__ import annotations

import dataclasses

import pytest

from app.modules.address_intelligence.engine import assess, normalize
from app.modules.address_intelligence.rules import RULES, RuleSet, get_rules
from app.shared.address.types import EvidenceStatus, PostOfficeRecord, ReferenceEvidence, StructuredAddress

R = get_rules("1.0.0")


def ref(pin: str, *offices: tuple[str, str, str], kind: str = "official") -> ReferenceEvidence:
    recs = tuple(PostOfficeRecord(pincode=pin, post_office=o, district=d, state_code=s, state_name=s) for o, d, s in offices)
    return ReferenceEvidence(available=True, pincode=pin, found=bool(recs), records=recs, dataset_version="test-v1", dataset_kind=kind)  # type: ignore[arg-type]


MUMBAI = ref("400050", ("Sea View SO", "Mumbai", "MH"), ("Hill Road BO", "Mumbai", "MH"), ("Lotus Nagar SO", "Mumbai", "MH"))
UNAVAILABLE = ReferenceEvidence(available=False, pincode="400050", found=False)


def a(**kw: str | None) -> StructuredAddress:
    base = {"line1": "Flat 12, Lotus Residency", "line2": "Hill Road, Lotus Nagar", "landmark": "Near City Park", "city": "Mumbai",
            "state": "Maharashtra", "pincode": "400050", "country": "IN"}
    base.update(kw)
    return StructuredAddress(**base)  # type: ignore[arg-type]


def codes(res) -> set[str]:  # type: ignore[no-untyped-def]
    return {c.code for c in res.checks}


def test_valid_structured_apartment_address_is_high_quality() -> None:
    r = assess(a(), MUMBAI, R)
    assert r.quality_status == "HIGH_QUALITY" and r.quality_score == 100 and r.evidence_confidence == "HIGH"
    assert r.consistency == "CONSISTENT" and r.address_type == "apartment" and r.recommended_action == "NONE"
    assert {"PIN_FOUND", "CITY_MATCHES_PIN", "LOCALITY_MATCHES_REFERENCE"} <= codes(r) and r.deliverability_guaranteed is False


def test_invalid_pin_format_is_a_critical_finding() -> None:
    r = assess(a(pincode="040005"), MUMBAI, R)
    assert "PIN_FORMAT_INVALID" in codes(r) and r.quality_status != "HIGH_QUALITY" and r.quality_score <= R.critical_score_cap


def test_unknown_pin_is_ambiguous_never_invalid() -> None:
    unknown = ReferenceEvidence(available=True, pincode="999999", found=False, dataset_version="test-v1", dataset_kind="official")
    r = assess(a(pincode="999999"), unknown, R)
    pin = next(c for c in r.checks if c.code == "PIN_NOT_IN_REFERENCE")
    assert pin.status is EvidenceStatus.AMBIGUOUS and not any(c.status is EvidenceStatus.INVALID for c in r.checks if c.dimension == "pin")
    assert r.dimensions["pin"]["outcome"] == "PARTIAL"


def test_missing_reference_dataset_is_excluded_not_failed() -> None:
    r = assess(a(), UNAVAILABLE, R)
    assert r.dimensions["pin"]["applicable"] is False and r.dimensions["city_state"]["applicable"] is False
    assert r.quality_status == "HIGH_QUALITY" and r.evidence_confidence == "LOW" and r.consistency == "UNVERIFIED"
    assert "PIN_REFERENCE_UNAVAILABLE" in codes(r)


def test_multiple_post_offices_any_one_matches() -> None:
    r = assess(a(line2="Sea View"), MUMBAI, R)
    assert "LOCALITY_MATCHES_REFERENCE" in codes(r)


def test_confirmed_state_mismatch_caps_score_and_category() -> None:
    r = assess(a(state="Karnataka"), MUMBAI, R)
    assert "PIN_STATE_MISMATCH" in codes(r) and r.consistency == "INCONSISTENT"
    assert r.quality_status == "NEEDS_ATTENTION" and r.quality_score <= 59  # high score elsewhere cannot override it
    s = next(x for x in r.suggestions if x.field == "state")
    assert s.suggested == "Maharashtra" and s.requires_customer_confirmation is True


def test_city_not_in_pin_area_is_ambiguous_with_spelling_suggestion() -> None:
    r = assess(a(city="Mumbay"), MUMBAI, R)
    assert any(x.field == "city" and x.suggested == "Mumbai" for x in r.suggestions)
    other = assess(a(city="Nagpur"), MUMBAI, R)
    chk = next(c for c in other.checks if c.code == "CITY_NOT_IN_PIN_AREA")
    assert chk.status is EvidenceStatus.AMBIGUOUS and "PIN_STATE_MISMATCH" not in codes(other)


def test_zone_contradiction_without_reference_is_only_ambiguous() -> None:
    r = assess(a(state="Odisha"), UNAVAILABLE, R)
    chk = next(c for c in r.checks if c.code == "PIN_ZONE_STATE_MISMATCH")
    assert chk.status is EvidenceStatus.AMBIGUOUS and r.consistency != "INCONSISTENT"


def test_rural_village_without_house_number_is_not_penalised() -> None:
    gonda = ref("271001", ("Gonda HO", "Gonda", "UP"), ("Rampur BO", "Gonda", "UP"))
    r = assess(StructuredAddress(line1="Vill Rampur, Post Rampur", line2="Tehsil Sadar", landmark="Near Shiv Mandir", city="Gonda",
                                 state="Uttar Pradesh", pincode="271001"), gonda, R)
    assert r.address_type == "rural" and r.dimensions["house"]["outcome"] == "PASS"
    assert "RURAL_ALTERNATIVE_IDENTIFICATION" in codes(r) and r.quality_status == "HIGH_QUALITY"


def test_commercial_address_with_shop_number() -> None:
    fort = ref("400001", ("Fort GPO", "Mumbai", "MH"))
    r = assess(StructuredAddress(line1="Shop 7, Crawford Market", line2="Lokmanya Tilak Marg", city="Mumbai", state="MH", pincode="400001"), fort, R)
    assert r.address_type == "commercial" and r.dimensions["house"]["outcome"] == "PASS"


def test_missing_landmark_is_not_mandatory_when_identification_is_complete() -> None:
    r = assess(a(landmark=None), MUMBAI, R)
    assert r.dimensions["context"]["outcome"] == "NOT_APPLICABLE" and r.quality_score == 100


def test_missing_house_number_is_a_warning_not_a_failure() -> None:
    r = assess(a(line1="Hill Road", line2="Lotus Nagar", landmark=None), MUMBAI, R)
    chk = next(c for c in r.checks if c.code == "HOUSE_IDENTIFIER_MISSING")
    assert chk.severity.value == "WARNING" and r.quality_status == "NEEDS_ATTENTION" and r.recommended_action == "REVIEW"


def test_required_fields_missing_is_incomplete() -> None:
    r = assess(a(pincode=None, city=None), MUMBAI, R)
    assert r.quality_status == "INCOMPLETE" and r.recommended_action == "REQUEST_IMPROVEMENT" and {"PIN_MISSING"} <= codes(r)


def test_placeholder_text_is_incomplete() -> None:
    r = assess(a(line1="asdf", line2=None, landmark=None), MUMBAI, R)
    assert "PLACEHOLDER_TEXT" in codes(r) and r.quality_status == "INCOMPLETE"


def test_unsupported_country() -> None:
    r = assess(a(country="US"), None, R)
    assert r.quality_status == "UNABLE_TO_ASSESS" and r.quality_score is None and codes(r) == {"UNSUPPORTED_COUNTRY"}


def test_synthetic_reference_caps_confidence_at_medium() -> None:
    synthetic = dataclasses.replace(MUMBAI, dataset_kind="synthetic_fixture")
    assert assess(a(), synthetic, R).evidence_confidence == "MEDIUM"


def test_scoring_is_deterministic() -> None:
    results = {repr(assess(a(city="Mumbay", landmark=None), MUMBAI, R)) for _ in range(20)}
    assert len(results) == 1


def test_rule_version_is_recorded_and_weights_are_configurable() -> None:
    r1 = assess(a(line1="Hill Road", line2="Lotus Nagar", landmark=None), MUMBAI, R)
    heavy_house = RuleSet(version="9.9.9-test", weights={**R.weights, "house": 60})
    r2 = assess(a(line1="Hill Road", line2="Lotus Nagar", landmark=None), MUMBAI, heavy_house)
    assert r1.rule_version == "1.0.0" and r2.rule_version == "9.9.9-test" and r2.quality_score < r1.quality_score
    assert "1.0.0" in RULES and sum(R.weights.values()) == 100


def test_normalisation_preserves_original_and_reports_changes() -> None:
    raw = a(line1="  Flat 12,   Lotus Residency ", state="maharashtra", pincode="400 050")
    n = normalize(raw)
    assert n.line1 == "Flat 12, Lotus Residency" and n.state_code == "MH" and n.pincode == "400050"
    assert set(n.changed_fields) == {"line1", "state", "pincode"} and raw.line1 == "  Flat 12,   Lotus Residency "


@pytest.mark.parametrize("field_name", ["line1", "city", "pincode"])
def test_messages_never_echo_customer_text(field_name: str) -> None:
    secret = "Zqxvbn Marg 77"
    r = assess(a(**{field_name: secret}), MUMBAI, R)
    assert all(secret not in c.message for c in r.checks)
