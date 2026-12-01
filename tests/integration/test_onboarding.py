"""Onboarding: plan catalogue, mock purchase with a duration, and the next-step status (account -> plan -> store -> verified)."""

from __future__ import annotations

import uuid

from tests.integration.phase2 import V1, Harness, mock_merchant
from tests.integration.phase4 import make_ai_store


def ref() -> str:
    return f"ON{uuid.uuid4().hex[:8].upper()}"


async def test_new_merchant_is_sent_to_plan_then_store(harness: Harness) -> None:
    h = mock_merchant(ref())
    st = (await harness.c.get(f"{V1}/onboarding/status", headers=h)).json()
    assert st["next"] == "plan" and st["steps"] == {"account": True, "plan": False, "store": False, "verified": False}

    catalogue = (await harness.c.get(f"{V1}/plans", headers=h)).json()
    assert [p["id"] for p in catalogue["plans"]] == ["starter", "growth", "scale"] and catalogue["can_purchase_here"] is True

    bought = await harness.c.post(f"{V1}/plans/growth/purchase", json={}, headers=h)
    assert bought.status_code == 200
    codes = {p["code"]: p for p in bought.json()["products"]}
    assert set(codes) == {"ADDRESS_FILL", "ADDRESS_INTELLIGENCE"} and codes["ADDRESS_FILL"]["active"] and 88 <= codes["ADDRESS_FILL"]["days_left"] <= 90
    st = (await harness.c.get(f"{V1}/onboarding/status", headers=h)).json()
    assert st["next"] == "store" and st["steps"]["plan"] is True
    assert (await harness.c.post(f"{V1}/plans/nope/purchase", json={}, headers=h)).status_code == 404


async def test_connected_store_reaches_dashboard_and_isolation(harness: Harness) -> None:
    r = ref()
    s = await make_ai_store(harness, r, products=("ADDRESS_FILL",))
    st = (await harness.c.get(f"{V1}/onboarding/status", headers=s.merchant)).json()
    assert st["steps"]["store"] is True and st["stores"][0]["connection_status"] == "connected"
    assert st["next"] in ("verify", "dashboard")
    other = (await harness.c.get(f"{V1}/onboarding/status", headers=mock_merchant(ref()))).json()
    assert other["stores"] == [] and other["next"] == "plan"
