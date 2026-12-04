"""Single merchant login (existing BigShip client and signup-form account share one endpoint). Mock BigShip login only."""

from __future__ import annotations

import uuid

import pytest

from app.core.config import Settings
from app.integrations.bigship_vaas.login import AccountNotVerified, MockLoginProvider, parse_login_response
from app.modules.merchant.interfaces import IdentityUnavailable, InvalidMerchantCredentials
from tests.integration.phase2 import V1, Harness

PW = "Mock@1234"


def ident() -> str:
    return f"lg{uuid.uuid4().hex[:8]}@example.com"


async def test_login_then_token_works_everywhere_and_first_login_flag(harness: Harness) -> None:
    email = ident()
    r = await harness.c.post(f"{V1}/auth/login", json={"identifier": email, "password": PW})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    b = r.json()
    assert b["status"] == "authenticated" and b["token_type"] == "Bearer" and b["first_login_to_checkout"] is True
    again = (await harness.c.post(f"{V1}/auth/login", json={"identifier": email, "password": PW})).json()
    assert again["first_login_to_checkout"] is False and again["merchant"]["id"] == b["merchant"]["id"]
    st = await harness.c.get(f"{V1}/onboarding/status", headers={"Authorization": f"Bearer {b['access_token']}"})
    assert st.status_code == 200 and st.json()["next"] == "plan"


async def test_bad_credentials_and_unverified_signup(harness: Harness) -> None:
    bad = await harness.c.post(f"{V1}/auth/login", json={"identifier": ident(), "password": "wrong"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_credentials"
    unv = await harness.c.post(f"{V1}/auth/login", json={"identifier": "unverified@example.com", "password": PW})
    assert unv.status_code == 403 and unv.json()["error"]["code"] == "account_unverified"
    assert (await harness.c.post(f"{V1}/auth/login", json={"identifier": "ab", "password": PW, "x": 1})).status_code == 422


async def test_mfa_flow(harness: Harness) -> None:
    email = f"mfa{uuid.uuid4().hex[:6]}@example.com"
    r = (await harness.c.post(f"{V1}/auth/login", json={"identifier": email, "password": PW})).json()
    assert r["status"] == "mfa_required" and r["mfa"]["channel_selection_required"] and "access_token" not in r
    tok = r["mfa"]["mfa_token"]
    sent = (await harness.c.post(f"{V1}/auth/login/mfa/send", json={"mfa_token": tok, "channel": "email"})).json()
    assert sent["mfa"]["channel"] == "email" and sent["mfa"]["masked_to"]
    wrong = await harness.c.post(f"{V1}/auth/login/mfa/verify", json={"mfa_token": tok, "otp": "000000"})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "invalid_otp"
    ok = (await harness.c.post(f"{V1}/auth/login/mfa/verify", json={"mfa_token": tok, "otp": "123456"})).json()
    assert ok["status"] == "authenticated" and ok["access_token"]


def test_parse_bigship_login_response() -> None:
    ok = parse_login_response(200, {"status": "Success", "data": {"token": "t" * 20, "tokenExpiringAt": "2030-01-01", "userid": 7, "is_sub_user": 1}})
    assert ok.session and ok.session.user_id == "7" and ok.session.is_sub_user
    mfa = parse_login_response(200, {"status": "Success", "data": {"mfa_token": "m" * 10, "status": "MFA_CHANNEL_SELECTION_REQUIRED", "channels": ["EMAIL", "sms", "x"]}})
    assert mfa.mfa and mfa.mfa.selection_required and mfa.mfa.channels == ("email", "sms") and mfa.session is None
    with pytest.raises(AccountNotVerified):
        parse_login_response(401, {"status": "Failed", "data": {"isMobNumVerified": 0}})
    with pytest.raises(InvalidMerchantCredentials):
        parse_login_response(401, {"status": "Failed", "message": "bad"})
    with pytest.raises(InvalidMerchantCredentials):
        parse_login_response(200, {"status": "Failed"})
    for bad in ((200, "<html>"), (502, {}), (200, {"status": "Success", "data": {}})):
        with pytest.raises(IdentityUnavailable):
            parse_login_response(*bad)


def test_mock_login_refused_in_production() -> None:
    with pytest.raises(RuntimeError):
        MockLoginProvider(Settings.model_construct(environment="production"))
