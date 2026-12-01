"""Explainable, deterministic CX Risk rules (version 1.0.0). No I/O, no ML, no randomness.

History is the customer's past orders at *this merchant only*. A customer with too little history is
INSUFFICIENT_DATA (neutral: never restricted, never penalised). Address quality is an optional extra signal; it can add
points only when real history already exists and is never required. Weights are proposed, not calibrated (docs/CX_RISK.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

RULE_VERSION = "1.0.0"
MIN_HISTORY = 2  # resolved orders (delivered + RTO) plus cancellations needed before any level other than INSUFFICIENT_DATA
MEDIUM_FROM, HIGH_FROM = 30, 60


@dataclass(frozen=True, slots=True)
class History:
    total: int = 0
    delivered: int = 0
    rto: int = 0
    cancelled: int = 0
    cod: int = 0
    prepaid: int = 0
    cod_rto: int = 0

    @property
    def resolved(self) -> int:
        return self.delivered + self.rto


@dataclass(frozen=True, slots=True)
class Assessment:
    level: str
    score: int | None
    reasons: list[dict[str, Any]]
    rule_version: str = RULE_VERSION


def assess(h: History, *, payment_method: str | None = None, address_quality: str | None = None) -> Assessment:
    facts = {"orders": h.total, "delivered": h.delivered, "rto": h.rto, "cancelled": h.cancelled}
    if h.resolved + h.cancelled < MIN_HISTORY:
        code = "NEW_CUSTOMER" if h.total == 0 else "LIMITED_HISTORY"
        return Assessment("INSUFFICIENT_DATA", None, [{"code": code, "points": 0, **facts}])

    reasons: list[dict[str, Any]] = []

    def add(code: str, points: int, **extra: Any) -> None:
        reasons.append({"code": code, "points": points, **extra})

    rto_rate = h.rto / h.resolved if h.resolved else 0.0
    if h.resolved >= 2 and rto_rate >= 0.5:
        add("RTO_RATE_HIGH", 60, rto=h.rto, resolved=h.resolved)
    elif h.resolved >= 2 and rto_rate >= 0.25:
        add("RTO_RATE_ELEVATED", 35, rto=h.rto, resolved=h.resolved)
    if h.rto >= 3:
        add("REPEATED_RTO", 15, rto=h.rto)
    cancel_rate = h.cancelled / h.total if h.total else 0.0
    if h.total >= 2 and cancel_rate >= 0.5:
        add("CANCELLATION_RATE_HIGH", 25, cancelled=h.cancelled, orders=h.total)
    elif h.total >= 2 and cancel_rate >= 0.3:
        add("CANCELLATION_RATE_ELEVATED", 15, cancelled=h.cancelled, orders=h.total)
    if payment_method == "COD" and h.cod_rto >= 2:
        add("COD_RTO_HISTORY", 20, cod_rto=h.cod_rto)
    risky = sum(r["points"] for r in reasons)
    if risky and address_quality in ("INCOMPLETE", "NEEDS_ATTENTION"):  # optional signal; never creates risk on its own
        add("ADDRESS_QUALITY_LOW", 10 if address_quality == "NEEDS_ATTENTION" else 15, address_quality=address_quality)
    if h.delivered >= 3 and h.rto == 0:
        add("RELIABLE_HISTORY", -20, delivered=h.delivered)
    if not reasons:
        add("NO_RISK_SIGNALS", 0, **facts)
    score = max(0, min(100, sum(r["points"] for r in reasons)))
    level = "HIGH" if score >= HIGH_FROM else "MEDIUM" if score >= MEDIUM_FROM else "LOW"
    return Assessment(level, score, reasons)


def decide(level: str, settings: Any) -> dict[str, Any]:
    """Merchant policy on top of the level. Advisory unless COD controls are explicitly enabled; prepaid is never restricted."""
    enforced = bool(settings.risk_based_cod_controls)
    restrict = enforced and level in settings.restrict_cod_on
    incentive = (level == "MEDIUM" and settings.prepaid_incentive_on_medium_risk) or (level == "HIGH" and settings.prepaid_incentive_on_high_risk)
    return {
        "mode": "enforced" if enforced else "advisory",
        "cod_allowed": not restrict,
        "cod_restricted_reason": f"risk_{level.lower()}" if restrict else None,
        "prepaid_allowed": True,
        "prepaid_incentive": settings.prepaid_incentive_text if incentive else None,
    }
