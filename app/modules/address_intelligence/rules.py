"""Versioned scoring rule sets. A version is immutable once released; changes need a new version.

The weights are the proposed starting points from the Phase 4 brief. They are **not** a validated production model:
there is no delivery-outcome data yet to calibrate them (that needs verified logistics events, a later phase).
Every assessment records the rule version it used. See docs/ADDRESS_SCORING_RULES.md.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

DIMENSIONS = ("pin", "city_state", "house", "street_locality", "context", "format")


@dataclass(frozen=True)
class RuleSet:
    version: str
    weights: dict[str, int]
    high_quality_min: int = 80          # score >= this (and no critical issue, nothing required missing) => HIGH_QUALITY
    needs_attention_min: int = 50       # score >= this => NEEDS_ATTENTION, below => INCOMPLETE
    min_applicable_weight: int = 50     # less applicable evidence than this => UNABLE_TO_ASSESS
    critical_score_cap: int = 59        # a confirmed critical inconsistency caps the score here
    partial_credit: float = 0.5
    city_fuzzy_match: float = 0.86      # name similarity treated as the same place
    suggestion_fuzzy_match: float = 0.72  # similarity needed to propose a spelling correction
    short_line1_chars: int = 8
    notes: list[str] = field(default_factory=list)

    def definition(self) -> dict[str, Any]:
        return asdict(self)


RULES: dict[str, RuleSet] = {
    "1.0.0": RuleSet(
        version="1.0.0",
        weights={"pin": 20, "city_state": 20, "house": 20, "street_locality": 20, "context": 10, "format": 10},
        notes=[
            "Initial proposed weights (Phase 4 brief); not calibrated against delivery outcomes.",
            "Unavailable reference evidence is excluded from the denominator, never scored as a failure.",
            "Rural addresses may substitute village + landmark/post office for a house number.",
            "Landmarks are not mandatory when house and street/locality identification is complete.",
        ],
    ),
}
DEFAULT_RULE_VERSION = "1.0.0"


def get_rules(version: str | None = None) -> RuleSet:
    return RULES[version or DEFAULT_RULE_VERSION]
