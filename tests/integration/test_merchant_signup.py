"""Own signup (accounts stored in PostgreSQL) and the single login that serves both these accounts and BigShip ones."""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.modules.accounts.passwords import hash_password, password_problems, verify_password
from app.modules.accounts.service import normalise_mobile
from tests.integration.phase2 import V1, Harness

PW = "Str0ng!Pass"


def body(**over: object) -> dict[str, object]:
    n = uuid.uuid4().int
    b: dict[str, object] = {
        "business_name": "Asha Fashions", "name": "Asha Rao", "email": f"Su{n % 10**9}@Example.com",
        "mobile": "9" + str(n % 10**9).zfill(9), "password": PW, "website": "ashafashions.in",
    }
    b.update(over)
    return b


async def test_signup_stores_account_and_session_works(harness: Harness, owner_engine: AsyncEngine) -> None:
    b = body()
    r = await harness.c.post(f"{V1}/auth/signup", json=b)
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    j = r.json()
    assert j["status"] == "authenticated" and j["first_login_to_checkout"] is True
    assert j["merchant"]["identity_provider"] == "local" and j["profile"]["business_name"] == "Asha Fashions"
    hdr = {"Authorization": f"Bearer {j['access_token']}"}
    st = (await harness.c.get(f"{V1}/onboarding/status", headers=hdr)).json()
    assert st["next"] == "plan" and st["merchant"]["name"] == "Asha Fashions"
    assert (await harness.c.get(f"{V1}/merchants/me", headers=hdr)).json()["id"] == j["merchant"]["id"]

    async with owner_engine.connect() as c:  # owner role: sees the real row
        row = (await c.execute(text("SELECT email, mobile, password_hash, website FROM merchant_accounts WHERE email = :e"), {"e": str(b["email"]).lower()})).one()
    assert row.email == str(b["email"]).lower() and row.mobile == b["mobile"] and row.website == "https://ashafashions.in"
    assert row.password_hash.startswith("scrypt$") and PW not in row.password_hash


async def test_login_for_own_account_by_email_or_mobile(harness: Harness) -> None:
    b = body()
    await harness.c.post(f"{V1}/auth/signup", json=b)
    for ident in (str(b["email"]).upper(), f"+91 {str(b['mobile'])[:5]}-{str(b['mobile'])[5:]}"):
        r = await harness.c.post(f"{V1}/auth/login", json={"identifier": ident, "password": PW})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "authenticated" and r.json()["first_login_to_checkout"] is False
    bad = await harness.c.post(f"{V1}/auth/login", json={"identifier": b["email"], "password": PW + "x"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_credentials"
    # a BigShip account (mock here) still logs in through the same endpoint
    other = await harness.c.post(f"{V1}/auth/login", json={"identifier": f"bs{uuid.uuid4().hex[:6]}@example.com", "password": "Mock@1234"})
    assert other.status_code == 200 and other.json()["merchant"]["identity_provider"] == "mock"


async def test_duplicates_and_validation(harness: Harness) -> None:
    b = body()
    assert (await harness.c.post(f"{V1}/auth/signup", json=b)).status_code == 201
    same_email = await harness.c.post(f"{V1}/auth/signup", json=body(email=str(b["email"]).upper()))
    assert same_email.status_code == 409 and same_email.json()["error"]["code"] == "account_exists"
    same_mobile = await harness.c.post(f"{V1}/auth/signup", json=body(mobile="+91 " + str(b["mobile"])))
    assert same_mobile.status_code == 409
    weak = await harness.c.post(f"{V1}/auth/signup", json=body(password="password"))
    assert weak.status_code == 422 and any(d["field"] == "password" for d in weak.json()["error"]["details"])
    junk = await harness.c.post(f"{V1}/auth/signup", json=body(email="nope@x", mobile="1234567890", name="1234"))
    assert {d["field"] for d in junk.json()["error"]["details"]} >= {"email", "mobile", "name"}
    assert (await harness.c.post(f"{V1}/auth/signup", json={**body(), "role": "admin"})).status_code == 422


async def test_tampered_or_foreign_jwt_is_rejected(harness: Harness) -> None:
    j = (await harness.c.post(f"{V1}/auth/signup", json=body())).json()
    tok = j["access_token"]
    for bad in (tok[:-3] + ("AAA" if not tok.endswith("AAA") else "BBB"), "eyJhbGciOiJub25lIn0.e30."):
        r = await harness.c.get(f"{V1}/merchants/me", headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code == 401


async def test_accounts_are_isolated_between_merchants(harness: Harness) -> None:
    a = (await harness.c.post(f"{V1}/auth/signup", json=body())).json()
    b = (await harness.c.post(f"{V1}/auth/signup", json=body(business_name="Other Co"))).json()
    ha = {"Authorization": f"Bearer {a['access_token']}"}
    assert (await harness.c.get(f"{V1}/merchants/me", headers=ha)).json()["id"] == a["merchant"]["id"] != b["merchant"]["id"]


def test_password_helpers() -> None:
    h = hash_password(PW)
    assert verify_password(PW, h) and not verify_password(PW + "x", h) and not verify_password(PW, "garbage")
    assert hash_password(PW) != h  # salted
    assert password_problems(PW) == [] and len(password_problems("abc")) == 4
    assert normalise_mobile("+91 98765-43210") == "9876543210" and normalise_mobile("09876543210") == "9876543210"
    assert normalise_mobile("1234567890") is None and normalise_mobile("98765") is None


async def test_signup_account_buys_plan_on_its_own_merchant(harness: Harness, owner_engine: AsyncEngine) -> None:
    """Regression: the mock purchase used to subscribe a phantom 'mock' merchant instead of the local account."""
    j = (await harness.c.post(f"{V1}/auth/signup", json=body())).json()
    hdr = {"Authorization": f"Bearer {j['access_token']}"}
    assert (await harness.c.post(f"{V1}/plans/growth/purchase", json={}, headers=hdr)).status_code == 200
    st = (await harness.c.get(f"{V1}/onboarding/status", headers=hdr)).json()
    assert st["steps"]["plan"] is True and st["next"] == "store"
    async with owner_engine.connect() as c:
        phantom = (await c.execute(text("SELECT count(*) FROM merchants WHERE identity_provider='mock' AND bigship_merchant_ref=:r"),
                                   {"r": j["merchant"]["bigship_merchant_ref"]})).scalar()
    assert phantom == 0


async def test_profile_api_for_own_account_and_bigship_account(harness: Harness) -> None:
    b = body()
    j = (await harness.c.post(f"{V1}/auth/signup", json=b)).json()
    r = await harness.c.get(f"{V1}/merchants/me/profile", headers={"Authorization": f"Bearer {j['access_token']}"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    p = r.json()
    assert p["account_type"] == "local" and p["full_name"] == "Asha Rao" and p["business_name"] == "Asha Fashions"
    assert p["email"] == str(b["email"]).lower() and p["mobile"] == b["mobile"] and p["website"] == "https://ashafashions.in"
    assert p["user_id"] == j["merchant"]["bigship_merchant_ref"]

    # BigShip-type account (mock identity provider here): profile comes from the provider, not from the database.
    ref = f"PF{uuid.uuid4().hex[:6].upper()}"
    r = await harness.c.get(f"{V1}/merchants/me/profile", headers={"Authorization": f"Bearer mock-merchant:{ref}"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["account_type"] == "mock" and p["user_id"] == ref and p["full_name"] == f"Mock User {ref}"
    assert p["email"] == f"{ref.lower()}@example.test" and p["business_name"] == f"Mock Merchant {ref}"

    assert (await harness.c.get(f"{V1}/merchants/me/profile")).status_code == 401
