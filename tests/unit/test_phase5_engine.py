"""Phase 5: rule engine and policy decisions are deterministic, explainable and neutral for new customers."""

from __future__ import annotations

import pytest

from app.modules.configuration.schemas import CxRiskSettings
from app.modules.cx_risk.engine import History, assess, decide


def test_new_customer_is_neutral() -> None:
    a = assess(History())
    assert a.level == "INSUFFICIENT_DATA" and a.score is None and a.reasons[0]["code"] == "NEW_CUSTOMER"
    assert assess(History(total=1, delivered=1)).reasons[0]["code"] == "LIMITED_HISTORY"


def test_address_quality_never_creates_risk_or_data() -> None:
    assert assess(History(), address_quality="INCOMPLETE").level == "INSUFFICIENT_DATA"
    clean = assess(History(total=3, delivered=3), address_quality="INCOMPLETE")
    assert clean.level == "LOW" and not any(r["code"] == "ADDRESS_QUALITY_LOW" for r in clean.reasons)


@pytest.mark.parametrize(
    ("history", "level"),
    [
        (History(total=4, delivered=4), "LOW"),
        (History(total=4, delivered=3, rto=1), "MEDIUM"),  # 25 % RTO
        (History(total=4, delivered=2, rto=2), "HIGH"),  # 50 % RTO
        (History(total=4, delivered=2, cancelled=2), "LOW"),  # 15 + 25 would be needed for MEDIUM; 25 alone stays LOW
    ],
)
def test_levels(history: History, level: str) -> None:
    assert assess(history).level == level


def test_reasons_explain_the_score_and_are_deterministic() -> None:
    h = History(total=6, delivered=2, rto=3, cancelled=1, cod=5, cod_rto=3)
    a, b = assess(h, payment_method="COD", address_quality="NEEDS_ATTENTION"), assess(h, payment_method="COD", address_quality="NEEDS_ATTENTION")
    assert a == b and a.level == "HIGH"
    assert a.score == sum(r["points"] for r in a.reasons) or a.score == 100
    assert {"RTO_RATE_HIGH", "REPEATED_RTO", "COD_RTO_HISTORY", "ADDRESS_QUALITY_LOW"} <= {r["code"] for r in a.reasons}


def test_policy_is_advisory_by_default_and_never_restricts_prepaid() -> None:
    advisory = decide("HIGH", CxRiskSettings())
    assert advisory["mode"] == "advisory" and advisory["cod_allowed"] is True and advisory["prepaid_allowed"] is True
    on = CxRiskSettings(risk_based_cod_controls=True, prepaid_incentive_on_high_risk=True)
    d = decide("HIGH", on)
    assert d["cod_allowed"] is False and d["cod_restricted_reason"] == "risk_high" and d["prepaid_allowed"] is True and d["prepaid_incentive"]
    for neutral in ("LOW", "INSUFFICIENT_DATA", "MEDIUM"):
        assert decide(neutral, on)["cod_allowed"] is True  # default restricts HIGH only
    assert decide("MEDIUM", CxRiskSettings(risk_based_cod_controls=True, restrict_cod_on=["MEDIUM", "HIGH"]))["cod_allowed"] is False


def test_cross_merchant_history_cannot_be_enabled() -> None:
    with pytest.raises(ValueError):
        CxRiskSettings(network_order_history=True)  # type: ignore[arg-type]
