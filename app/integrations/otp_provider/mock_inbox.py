"""DEVELOPMENT-ONLY dev inbox for the mock OTP provider. Mounted only when the environment is local/test and
``BSC_OTP_PROVIDER=mock``; absent from OpenAPI. Lets local end-to-end tests read the code a real SMS would carry."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.core.dependencies import get_container
from app.modules.customer_identity.phone import InvalidPhone, normalise_phone

router = APIRouter(prefix="/dev/mock-otp", include_in_schema=False)


@router.get("/inbox")
async def inbox(request: Request, phone: str = Query(min_length=8, max_length=32)) -> JSONResponse:
    c = get_container(request)
    try:
        e164 = normalise_phone(phone, allowed_country_codes=c.settings.otp_country_codes())
    except InvalidPhone:
        return JSONResponse({"error": {"code": "validation_failed", "message": "invalid phone"}}, status_code=422)
    record = await c.otp_sender.read_inbox(e164)
    if record is None:
        return JSONResponse({"error": {"code": "not_found", "message": "no code for this phone"}}, status_code=404)
    return JSONResponse({"mock": True, **record}, headers={"Cache-Control": "no-store"})
