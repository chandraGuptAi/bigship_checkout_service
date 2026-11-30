from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from app.core.dependencies import SessionDep
from app.core.exceptions import NotFound
from app.modules.merchant.dependencies import MerchantDep
from app.modules.merchant.service import MerchantService

router = APIRouter(prefix="/merchants", tags=["merchant"])


class MerchantOut(BaseModel):
    id: uuid.UUID
    bigship_merchant_ref: str
    identity_provider: str
    identity_is_mock: bool
    display_name: str | None
    profile_ref: str | None
    kyc_status: str
    status: str
    roles: list[str]
    created_at: datetime


@router.get("/me", response_model=MerchantOut, summary="Authenticated merchant (identity from VaaS/BigShip, mocked locally)")
async def me(principal: MerchantDep, session: SessionDep) -> MerchantOut:
    m = await MerchantService(session).get(principal.merchant_id)
    if m is None:
        raise NotFound()
    return MerchantOut(
        id=m.id,
        bigship_merchant_ref=m.bigship_merchant_ref,
        identity_provider=m.identity_provider,
        identity_is_mock=m.identity_provider == "mock",
        display_name=m.display_name,
        profile_ref=m.profile_ref,
        kyc_status=m.kyc_status,
        status=m.status,
        roles=sorted(principal.roles),
        created_at=m.created_at,
    )
