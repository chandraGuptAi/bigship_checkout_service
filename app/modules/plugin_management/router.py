"""Connector releases, protected downloads, installation lifecycle, heartbeat and update checks.

Auth boundaries:
* merchant: releases list, download-token, installations list (analytics)
* merchant or store: releases/latest
* public (rate-limited): installation registration (records a claim, grants nothing)
* download token in path (single use, 5 min): download
* store: heartbeat, activation, deactivation, update-check
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse

from app.core.dependencies import ContainerDep, SessionDep, client_ip_hash
from app.core.exceptions import EntitlementRequired, NotFound
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.authentication.dependencies import ActorDep, StoreDep
from app.modules.entitlement.service import EntitlementService, min_supported_connector_version
from app.modules.merchant.dependencies import MerchantDep
from app.modules.plugin_management.artifacts import ArtifactNotFound
from app.modules.plugin_management.models import PluginRelease
from app.modules.plugin_management.schemas import (
    REQUIRED_ACTIVATION_CHECKS,
    ActivationIn,
    ActivationOut,
    Capabilities,
    DownloadTokenIn,
    DownloadTokenOut,
    HeartbeatIn,
    HeartbeatOut,
    InstallationIn,
    InstallationListOut,
    InstallationOut,
    InstallationSummary,
    ReleaseOut,
    UpdateCheckOut,
    UpdateInfo,
)
from app.modules.plugin_management.service import (
    DownloadService,
    InstallationService,
    ReleaseService,
    installation_health,
)
from app.modules.plugin_management.state import Event
from app.modules.store.models import Store
from app.modules.store.service import StoreService
from app.modules.subscription.service import SubscriptionService
from app.shared import semver
from app.shared.url_safety import UnsafeUrlError, normalise_site_url

router = APIRouter(prefix="/plugins", tags=["connector"])


def _release_out(r: PluginRelease) -> ReleaseOut:
    return ReleaseOut.model_validate(r, from_attributes=True)


def _download_url(c, token: str) -> str:  # type: ignore[no-untyped-def]
    return f"{c.settings.public_base_url}{c.settings.root_path}{c.settings.api_prefix}/plugins/download/{token}"


def _caps(inst) -> Capabilities:  # type: ignore[no-untyped-def]
    return Capabilities(classic_checkout=inst.supports_classic, checkout_blocks=inst.supports_blocks, hpos=bool(inst.hpos_enabled))


async def _audit(session, c, **kw) -> None:  # type: ignore[no-untyped-def]
    await AuditService(session, pepper=c.pepper).record(AuditEntry(**kw))


# ---- releases --------------------------------------------------------------------------------------------------


@router.get("/releases", response_model=list[ReleaseOut], tags=["merchant"])
async def releases(principal: MerchantDep, session: SessionDep, c: ContainerDep) -> list[ReleaseOut]:
    return [_release_out(r) for r in await ReleaseService(session, c.artifact_store).published()]


@router.get("/releases/latest", response_model=ReleaseOut)
async def latest_release(actor: ActorDep, session: SessionDep, c: ContainerDep) -> ReleaseOut:
    r = await ReleaseService(session, c.artifact_store).latest()
    if r is None:
        raise NotFound(code="no_release", message="No published release.")
    return _release_out(r)


@router.post("/download-token", response_model=DownloadTokenOut, tags=["merchant"],
             summary="Single-use, short-lived download link (requires a valid subscription)")
async def download_token(body: DownloadTokenIn, request: Request, principal: MerchantDep, session: SessionDep, c: ContainerDep) -> DownloadTokenOut:
    if not await SubscriptionService(session).has_valid(principal.merchant_id):
        raise EntitlementRequired(message="An active BigShip Checkout subscription is required to download the connector.", fallback=False)
    rs = ReleaseService(session, c.artifact_store)
    release = await rs.by_version(body.version) if body.version else await rs.latest()
    if release is None:
        raise NotFound(code="no_release", message="No published release.")
    token, expires = await DownloadService(session, pepper=c.pepper, ttl_s=c.settings.download_token_ttl_s).issue(
        merchant_id=principal.merchant_id, release=release, purpose="merchant_download", ip_hash=client_ip_hash(request)
    )
    await _audit(session, c, actor_type="merchant_user", actor_id=principal.user_ref, merchant_id=principal.merchant_id,
                 action="plugin.download_token_issued", resource_type="plugin_release", resource_id=release.version, outcome="success")
    return DownloadTokenOut(
        download_url=_download_url(c, token), expires_at=expires, version=release.version,
        file_name=f"{release.plugin_slug}-v{release.version}.zip", sha256=release.sha256, signature=release.signature,
        signing_key_id=release.signing_key_id, size_bytes=release.size_bytes,
    )


@router.get("/download/{token}", response_class=FileResponse, summary="Redeem a download token (single use)")
async def download(token: str, request: Request, session: SessionDep, c: ContainerDep) -> FileResponse:
    if len(token) > 100 or not token.startswith("bscd_"):
        raise NotFound(code="download_token_invalid", message="This download link is not valid.")
    await c.rate_limiter.enforce("plugin_download", client_ip_hash(request), limit=30, window_s=60)
    release = await DownloadService(session, pepper=c.pepper, ttl_s=c.settings.download_token_ttl_s).redeem(token)
    try:
        path = c.artifact_store.path_for(release.artifact_key)
    except ArtifactNotFound as exc:
        raise NotFound(code="artifact_missing", message="The release artifact is unavailable.") from exc
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"{release.plugin_slug}-v{release.version}.zip",
        headers={"X-Checksum-SHA256": release.sha256, "X-BigShip-Signature": release.signature,
                 "X-BigShip-Signing-Key-Id": release.signing_key_id},
    )


# ---- installations -----------------------------------------------------------------------------------------------


@router.post("/installations", response_model=InstallationOut, status_code=201,
             summary="Register an installation (unauthenticated, rate-limited, grants nothing)")
async def register_installation(body: InstallationIn, request: Request, session: SessionDep, c: ContainerDep) -> InstallationOut:
    await c.rate_limiter.enforce("plugin_register", client_ip_hash(request), limit=20, window_s=60)
    try:
        site = normalise_site_url(body.site_url, allow_http=c.settings.allow_http_store_urls)
    except UnsafeUrlError as exc:
        from app.core.exceptions import BadRequest

        raise BadRequest(code="invalid_site_url", message="site_url is not allowed.", details=[{"field": "site_url", "issue": exc.reason}]) from exc
    inst = await InstallationService(session).register(
        uid=body.installation_uid, site=site, environment=body.environment,
        info={
            "platform": body.platform, "platform_version": body.platform_version,
            "plugin_version": body.plugin_version, "wp_version": body.wp_version, "wc_version": body.wc_version,
            "php_version": body.php_version, "supports_classic": body.capabilities.classic_checkout,
            "supports_blocks": body.capabilities.checkout_blocks, "hpos_enabled": body.capabilities.hpos,
        },
    )
    return InstallationOut(
        installation_uid=inst.installation_uid, status=inst.status, registered_at=inst.registered_at,
        min_supported_version=await min_supported_connector_version(session, inst.platform),
    )


@router.get("/installations", response_model=InstallationListOut, tags=["merchant"], summary="Installation health (analytics)")
async def list_installations(principal: MerchantDep, session: SessionDep, c: ContainerDep) -> InstallationListOut:
    now = datetime.now(UTC)
    stale = timedelta(hours=c.settings.heartbeat_stale_after_h)
    min_versions: dict[str, str | None] = {}
    items = []
    for inst in await InstallationService(session).list_for_merchant(principal.merchant_id):
        if inst.platform not in min_versions:
            min_versions[inst.platform] = await min_supported_connector_version(session, inst.platform)
        items.append(InstallationSummary(
            installation_uid=inst.installation_uid, store_id=inst.store_id, site_url=inst.site_url, environment=inst.environment,
            status=inst.status, health=installation_health(inst, now=now, stale_after=stale, min_supported=min_versions[inst.platform]),
            platform=inst.platform, platform_version=inst.platform_version,
            plugin_version=inst.plugin_version, wp_version=inst.wp_version, wc_version=inst.wc_version, php_version=inst.php_version,
            capabilities=_caps(inst), last_heartbeat_at=inst.last_heartbeat_at, activated_at=inst.activated_at,
        ))
    return InstallationListOut(
        items=items,
        summary={
            "by_status": dict(Counter(i.status for i in items)),
            "by_health": dict(Counter(i.health for i in items)),
            "by_plugin_version": dict(Counter(i.plugin_version for i in items)),
        },
    )


@router.post("/heartbeat", response_model=HeartbeatOut, summary="Authenticated connector heartbeat (PII-free)")
async def heartbeat(body: HeartbeatIn, principal: StoreDep, session: SessionDep, c: ContainerDep) -> HeartbeatOut:
    await c.rate_limiter.enforce("plugin_heartbeat", str(principal.installation_id), limit=60, window_s=3600)
    svc = InstallationService(session)
    inst = await svc.get_for_store(principal.installation_id, principal.store_id)
    store = await StoreService(session, c.redis).get(principal.store_id, merchant_id=principal.merchant_id)
    before = (inst.status, inst.plugin_version, inst.supports_classic, inst.supports_blocks, inst.hpos_enabled)
    await svc.record_heartbeat(inst, body.model_dump())
    store.last_heartbeat_at = inst.last_heartbeat_at
    store.capabilities = body.capabilities.model_dump()
    if before != (inst.status, inst.plugin_version, inst.supports_classic, inst.supports_blocks, inst.hpos_enabled):
        await StoreService(session, c.redis).bump(store)  # status/version changes alter effective access
    min_v = await min_supported_connector_version(session, inst.platform)
    latest = await ReleaseService(session, c.artifact_store).latest(installation=inst)
    upgrade_required = bool(min_v and semver.lt(inst.plugin_version, min_v))
    return HeartbeatOut(
        received_at=inst.last_heartbeat_at,  # type: ignore[arg-type]
        installation_status=inst.status,
        health=installation_health(inst, now=datetime.now(UTC), stale_after=timedelta(hours=c.settings.heartbeat_stale_after_h), min_supported=min_v),
        config_revision=store.config_version,
        config_stale=body.config_revision != store.config_version,
        entitlements_etag=f'W/"cv-{store.config_version}"',
        next_heartbeat_s=c.settings.heartbeat_interval_s,
        update=UpdateInfo(
            update_available=bool(latest and semver.lt(inst.plugin_version, latest.version)),
            latest_version=latest.version if latest else None, min_supported_version=min_v, upgrade_required=upgrade_required,
        ),
    )


@router.post("/activation", response_model=ActivationOut,
             summary="Connector reports its integration checklist; ACTIVE only if server checks also pass")
async def activation(body: ActivationIn, principal: StoreDep, session: SessionDep, c: ContainerDep) -> ActivationOut:
    svc = InstallationService(session)
    inst = await svc.get_for_store(principal.installation_id, principal.store_id)
    store = await StoreService(session, c.redis).get(principal.store_id, merchant_id=principal.merchant_id)
    access = await EntitlementService(session, c.redis, cache_ttl_s=c.settings.entitlement_cache_ttl_s).access(store)
    server = {
        "store_authorized": store.connection_status == "connected" and inst.status in ("AUTHORIZED", "CONFIGURING", "TESTING", "ACTIVE"),
        "valid_entitlement": any(p.licensed for p in access.products.values()),
        "configuration_fetched": inst.status in ("CONFIGURING", "TESTING", "ACTIVE"),
        "connector_supported": not access.upgrade_required,
    }
    required = REQUIRED_ACTIVATION_CHECKS[inst.platform]
    failed = [k for k in required if not body.checks.get(k, False)] + [f"server:{k}" for k, v in server.items() if not v]
    InstallationService.apply(inst, Event.CHECKS_FAILED if failed else Event.CHECKS_PASSED)
    inst.last_checklist = {"client": body.checks, "server": server, "at": datetime.now(UTC).isoformat()}
    await StoreService(session, c.redis).bump(store)
    await _audit(session, c, actor_type="store", actor_id=f"store:{store.id}", merchant_id=store.merchant_id, store_id=store.id,
                 action="plugin.activation", resource_type="installation", resource_id=str(inst.installation_uid),
                 outcome="success" if not failed else "failure", metadata={"failed": failed})
    return ActivationOut(installation_status=inst.status, activated=not failed, failed_checks=failed, server_checks=server)


@router.post("/deactivation", status_code=200, summary="Connector deactivated (e.g. WordPress deactivate hook): INACTIVE, credentials retained")
async def deactivation(principal: StoreDep, session: SessionDep, c: ContainerDep) -> dict[str, str]:
    inst = await InstallationService(session).get_for_store(principal.installation_id, principal.store_id)
    InstallationService.apply(inst, Event.DEACTIVATED)
    store = await session.get(Store, principal.store_id)
    if store:
        await StoreService(session, c.redis).bump(store)
    await _audit(session, c, actor_type="store", actor_id=f"store:{principal.store_id}", merchant_id=principal.merchant_id,
                 store_id=principal.store_id, action="plugin.deactivated", resource_type="installation",
                 resource_id=str(inst.installation_uid), outcome="success")
    return {"installation_status": inst.status}


@router.get("/update-check", response_model=UpdateCheckOut, summary="Signed update metadata; package URL is single-use")
async def update_check(
    request: Request, principal: StoreDep, session: SessionDep, c: ContainerDep,
    current_version: Annotated[str, Query(pattern=r"^(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})(-[0-9A-Za-z.-]{1,32})?$")],
) -> UpdateCheckOut:
    inst = await InstallationService(session).get_for_store(principal.installation_id, principal.store_id)
    min_v = await min_supported_connector_version(session, inst.platform)
    latest = await ReleaseService(session, c.artifact_store).latest(installation=inst)
    available = bool(latest and semver.lt(current_version, latest.version))
    out = UpdateCheckOut(
        current_version=current_version, update_available=available, latest_version=latest.version if latest else None,
        min_supported_version=min_v, upgrade_required=bool(min_v and semver.lt(current_version, min_v)),
    )
    if available and latest:
        token, expires = await DownloadService(session, pepper=c.pepper, ttl_s=c.settings.download_token_ttl_s).issue(
            merchant_id=principal.merchant_id, release=latest, purpose="update", ip_hash=client_ip_hash(request), installation_id=inst.id
        )
        out.package_url, out.package_expires_at = _download_url(c, token), expires
        out.sha256, out.signature, out.signing_key_id = latest.sha256, latest.signature, latest.signing_key_id
        out.requires_wp, out.requires_php, out.tested_wp = latest.min_wp, latest.min_php, latest.tested_wp
    return out

