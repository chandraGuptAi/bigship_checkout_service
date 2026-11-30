"""Remote configuration. GET: merchant or the store's own connector (ETag / If-None-Match). PATCH: merchant only (If-Match)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Header, Response

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import Forbidden
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.authentication.dependencies import ActorDep
from app.modules.configuration.schemas import ConfigPatch, StoreConfigOut
from app.modules.configuration.service import ConfigurationService
from app.modules.plugin_management.service import InstallationService
from app.modules.plugin_management.state import Event
from app.modules.store.service import StoreService

router = APIRouter(prefix="/stores", tags=["connector", "merchant"])


@router.get("/{store_id}/config", response_model=StoreConfigOut, responses={304: {"description": "Not modified"}})
async def get_config(
    store_id: uuid.UUID, actor: ActorDep, session: SessionDep, c: ContainerDep, response: Response,
    if_none_match: Annotated[str | None, Header()] = None,
) -> StoreConfigOut | Response:
    actor.check_store(store_id)
    store = await StoreService(session, c.redis).get(store_id, merchant_id=actor.merchant_id)
    if actor.store:
        # First configuration fetch after authorisation moves the installation to CONFIGURING.
        inst = await InstallationService(session).get_for_store(actor.store.installation_id, store.id)
        inst.last_sync_at = datetime.now(UTC)
        if inst.status == "AUTHORIZED":
            InstallationService.apply(inst, Event.CONFIG_FETCHED)
            await StoreService(session, c.redis).bump(store)
    # The ETag is the config revision, so a conditional request is answered before building the document.
    etag = f'W/"cv-{store.config_version}"'
    if if_none_match and if_none_match.strip() == etag:
        return Response(status_code=304, headers={"ETag": etag})
    doc = await ConfigurationService(session, c.redis, c.settings).document(store)
    response.headers["ETag"] = doc.etag
    return doc


@router.patch("/{store_id}/config", response_model=StoreConfigOut, tags=["merchant"])
async def patch_config(
    store_id: uuid.UUID, body: ConfigPatch, actor: ActorDep, session: SessionDep, c: ContainerDep, response: Response,
    if_match: Annotated[str | None, Header()] = None,
) -> StoreConfigOut:
    if actor.merchant is None:
        # Local WordPress settings can never change server-side configuration.
        raise Forbidden(code="merchant_required", message="Only the merchant can change store configuration.")
    store = await StoreService(session, c.redis).get(store_id, merchant_id=actor.merchant_id)
    doc = await ConfigurationService(session, c.redis, c.settings).patch(store, body, if_match=if_match, actor=actor.label)
    await AuditService(session, pepper=c.pepper).record(AuditEntry(
        actor_type="merchant_user", actor_id=actor.label, merchant_id=store.merchant_id, store_id=store.id,
        action="store.config_updated", resource_type="store_config", resource_id=str(doc.revision), outcome="success",
        metadata={"modules": sorted((body.modules or {}).keys())},
    ))
    response.headers["ETag"] = doc.etag
    return doc
