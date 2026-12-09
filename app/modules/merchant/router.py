from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import select

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import DependencyUnavailable, NotFound, Unauthenticated
from app.modules.accounts.models import MerchantAccount
from app.modules.merchant.dependencies import MerchantDep, bearer_token
from app.modules.merchant.interfaces import IdentityUnavailable, InvalidMerchantCredentials, MerchantProfile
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


class ProfileOut(BaseModel):
    """The signed-in person. Read live from BigShip (or this service's own account table); nothing is stored."""

    user_id: str
    full_name: str | None
    first_name: str | None
    last_name: str | None
    email: str | None
    mobile: str | None
    business_name: str | None
    website: str | None
    kyc_status: str
    account_type: str  # "bigship" | "local" | "mock"


def _full_name(first: str | None, last: str | None) -> str | None:
    # BigShip sometimes puts the whole name in first_name: do not repeat the last name.
    f, l = (first or "").strip(), (last or "").strip()
    if l and not f.lower().endswith(l.lower()):
        return f"{f} {l}".strip()
    return f or l or None


@router.get("/me/profile", response_model=ProfileOut, summary="Profile of the signed-in user (name, email, mobile, business)")
async def my_profile(principal: MerchantDep, request: Request, response: Response, session: SessionDep, c: ContainerDep) -> ProfileOut:
    response.headers["Cache-Control"] = "no-store"  # personal data
    m = await MerchantService(session).get(principal.merchant_id)
    if m is None:
        raise NotFound()
    if principal.identity_provider == "local":
        account = await session.scalar(select(MerchantAccount).where(MerchantAccount.merchant_id == principal.merchant_id))
        if account is None:
            raise NotFound()
        p = MerchantProfile(first_name=account.full_name, email=account.email, mobile=account.mobile,
                            business_name=account.business_name, website=account.website)
    else:
        try:
            p = await c.identity_provider.profile(bearer_token(request))
        except InvalidMerchantCredentials as exc:
            raise Unauthenticated(code="invalid_token", message="Your session has ended. Log in again.") from exc
        except IdentityUnavailable as exc:
            raise DependencyUnavailable(fallback=False) from exc
    return ProfileOut(
        user_id=m.bigship_merchant_ref,
        full_name=_full_name(p.first_name, p.last_name),
        first_name=p.first_name,
        last_name=p.last_name,
        email=p.email,
        mobile=p.mobile,
        business_name=p.business_name or m.display_name,
        website=p.website,
        kyc_status=m.kyc_status,
        account_type=principal.identity_provider,
    )
