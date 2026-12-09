"""Plan catalogue (code, not a table: plans change rarely and the real prices belong to VaaS).

``price_inr`` is indicative display data only. Charging is owned by VaaS; ``duration_days`` becomes the subscription period.
"""

from __future__ import annotations

from typing import Any

PLANS: tuple[dict[str, Any], ...] = (
    {"id": "starter", "name": "Starter", "tagline": "Returning customers fill their address in one tap.",
     "products": ["ADDRESS_FILL"], "duration_days": 30, "price_inr": 999, "popular": False},
    {"id": "growth", "name": "Growth", "tagline": "Fill addresses and score their quality before you ship.",
     "products": ["ADDRESS_FILL", "ADDRESS_INTELLIGENCE"], "duration_days": 90, "price_inr": 2499, "popular": True},
    {"id": "scale", "name": "Scale", "tagline": "Address Fill and Address Risk for the whole year, at the best price per day.",
     "products": ["ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK"], "duration_days": 365, "price_inr": 7999, "popular": False},
)
PLAN_BY_ID = {p["id"]: p for p in PLANS}
