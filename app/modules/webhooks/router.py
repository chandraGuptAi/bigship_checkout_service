"""Internal (service-to-service) webhooks. Authenticated by HMAC signature, never by bearer tokens."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core.dependencies import ContainerDep, SessionDep
from app.modules.webhooks.service import WebhookService

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class WebhookAck(BaseModel):
    status: str


@router.post("/vaas", response_model=WebhookAck, summary="VaaS subscription events (X-BSC-Signature: t=…,v1=…)")
async def vaas(request: Request, session: SessionDep, c: ContainerDep) -> WebhookAck:
    body = await request.body()
    svc = WebhookService(session, c)
    signed_at = svc.verify(request.headers.get("x-bsc-signature"), body)
    return WebhookAck(status=await svc.handle_vaas(body, signed_at))
