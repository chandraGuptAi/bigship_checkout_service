"""BigShip shared SMS OTP adapter: token caching, one renewal on a rejected token, no retry after a failed send."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from app.integrations.otp_provider.bigship_sms import SEND_PATH, TOKEN_PATH, BigShipSmsOtpSender
from app.modules.customer_identity.interfaces import OtpDeliveryError, OtpMessage

BASE = "https://sms.example.test"


def _msg(phone: str = "+919876543210", code: str = "123456") -> OtpMessage:
    return OtpMessage(phone_e164=phone, code=code, ttl_s=300, purpose="login", merchant_id=uuid.uuid4(),
                      store_id=uuid.uuid4(), challenge_id=uuid.uuid4())


def _token_ok(token: str = "tok-1", expires: str = "2099-01-01T00:00:00Z") -> httpx.Response:
    return httpx.Response(200, json={"status": "Success", "status_code": 200, "data": {"token": token, "expires_in": expires}})


SEND_OK = httpx.Response(200, json={"status": "Success", "message": "SMS sent successfully.", "status_code": 200, "data": ""})


class Recorder:
    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def paths(self) -> list[str]:
        return [c.url.path for c in self.calls]


def _sender(rec: Recorder) -> BigShipSmsOtpSender:
    return BigShipSmsOtpSender(BASE, email="svc@example.test", password="pw", first_name="Customer",
                               transport=httpx.MockTransport(rec))


async def test_send_uses_token_and_contract_payload() -> None:
    rec = Recorder(_token_ok(), SEND_OK)
    delivery = await _sender(rec).send(_msg())
    assert delivery.accepted and delivery.provider == "bigship_sms"
    assert rec.paths() == [TOKEN_PATH, SEND_PATH]
    send = rec.calls[1]
    assert send.headers["x-api-key"] == "tok-1"
    assert json.loads(send.content) == {"firstName": "Customer", "mobNumber": "9876543210", "otp": "123456"}


async def test_token_is_cached_between_sends() -> None:
    rec = Recorder(_token_ok(), SEND_OK, SEND_OK)
    sender = _sender(rec)
    await sender.send(_msg())
    await sender.send(_msg())
    assert rec.paths() == [TOKEN_PATH, SEND_PATH, SEND_PATH]


async def test_expired_token_is_renewed() -> None:
    rec = Recorder(_token_ok("old", "2000-01-01T00:00:00Z"), SEND_OK, _token_ok("new"), SEND_OK)
    sender = _sender(rec)
    await sender.send(_msg())
    await sender.send(_msg())
    assert rec.paths() == [TOKEN_PATH, SEND_PATH, TOKEN_PATH, SEND_PATH]
    assert rec.calls[3].headers["x-api-key"] == "new"


async def test_rejected_token_is_renewed_once() -> None:
    rec = Recorder(_token_ok("old"), httpx.Response(401, json={"status": "Failed"}), _token_ok("new"), SEND_OK)
    await _sender(rec).send(_msg())
    assert rec.paths() == [TOKEN_PATH, SEND_PATH, TOKEN_PATH, SEND_PATH]


async def test_rejected_twice_fails_without_more_calls() -> None:
    rec = Recorder(_token_ok(), httpx.Response(401, json={}), _token_ok("new"), httpx.Response(401, json={}))
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg())
    assert len(rec.calls) == 4


async def test_timeout_is_not_retried() -> None:
    rec = Recorder(_token_ok(), httpx.ReadTimeout("slow"))
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg())
    assert rec.paths() == [TOKEN_PATH, SEND_PATH]


async def test_server_error_is_not_retried() -> None:
    rec = Recorder(_token_ok(), httpx.Response(500, text="boom"))
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg())
    assert rec.paths() == [TOKEN_PATH, SEND_PATH]


async def test_failed_status_in_body_is_a_failure() -> None:
    rec = Recorder(_token_ok(), httpx.Response(200, json={"status": "Failed", "status_code": 422, "message": "bad"}))
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg())


async def test_auth_failure_sends_nothing() -> None:
    rec = Recorder(httpx.Response(401, json={"status": "Failed", "status_code": 401}))
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg())
    assert rec.paths() == [TOKEN_PATH]


async def test_non_indian_number_is_refused_before_any_call() -> None:
    rec = Recorder()
    with pytest.raises(OtpDeliveryError):
        await _sender(rec).send(_msg(phone="+14155550123"))
    assert rec.calls == []


async def test_errors_never_contain_secrets() -> None:
    rec = Recorder(_token_ok("secret-token"), httpx.Response(500, text="boom"))
    with pytest.raises(OtpDeliveryError) as exc:
        await _sender(rec).send(_msg(code="654321"))
    text = str(exc.value)
    for secret in ("654321", "9876543210", "secret-token", "pw"):
        assert secret not in text
