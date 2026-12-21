from __future__ import annotations

import hashlib
import io
import re
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.exceptions import Conflict, Forbidden, Gone, NotFound
from app.core.security import generate_token, hash_secret
from app.modules.plugin_management.artifacts import ArtifactStore
from app.modules.plugin_management.models import PluginDownload, PluginInstallation, PluginRelease
from app.modules.plugin_management.signing import load_private_key, release_message, sign
from app.modules.plugin_management.state import Event, next_state
from app.shared import semver
from app.shared.url_safety import SiteUrl

PLUGIN_SLUG = "zipsip"  # "bigship-checkout" up to connector 0.4.x
PLUGIN_NAME = "ZipSip"
PLATFORM = "woocommerce"
API_CONTRACT_VERSION = "v1"


class InstallationSiteMismatch(Conflict):
    code = "installation_site_mismatch"
    message = "This installation is bound to a different site. Generate a new installation ID and reconnect."


# ------------------------------------------------------------------------------------------------------------
# Releases
# ------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseSpec:
    version: str
    min_wp: str
    min_php: str
    min_wc: str
    min_supported_connector_version: str
    channel: str = "dev"
    tested_wp: str | None = None
    tested_wc: str | None = None
    release_notes: str | None = None


def validate_plugin_zip(data: bytes, version: str) -> None:
    """A release must be a real WordPress plugin ZIP with the expected header and version."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("artifact is not a ZIP file") from exc
    names = zf.namelist()
    main = f"{PLUGIN_SLUG}/{PLUGIN_SLUG}.php"
    if main not in names:
        raise ValueError(f"ZIP must contain {main}")
    if any(n.startswith("/") or ".." in n.split("/") for n in names):
        raise ValueError("ZIP contains unsafe paths")
    forbidden = [n for n in names if n.endswith((".env", ".pem", ".key", ".sql")) or "/tests/" in n or "/.git/" in n]
    if forbidden:
        raise ValueError("ZIP contains files that must not ship")
    header = zf.read(main)[:8192].decode("utf-8", "replace")  # WordPress reads headers from the first 8 KiB
    m = re.search(r"^[ \t/*#@]*Version:\s*(\S+)", header, re.MULTILINE | re.IGNORECASE)
    if not m or m.group(1) != version:
        raise ValueError("plugin header version does not match the release version")


class ReleaseService:
    def __init__(self, session: AsyncSession, store: ArtifactStore) -> None:
        self._session = session
        self._store = store

    async def publish(self, spec: ReleaseSpec, data: bytes, *, signing_key_pem: str, signing_key_id: str) -> PluginRelease:
        for v in (spec.version, spec.min_supported_connector_version):
            if not semver.is_valid(v):
                raise ValueError("versions must be semantic versions")
        validate_plugin_zip(data, spec.version)
        digest = hashlib.sha256(data).hexdigest()
        key = f"{PLUGIN_SLUG}/{PLUGIN_SLUG}-v{spec.version}.zip"
        self._store.put(key, data)
        if self._store.sha256(key) != digest:
            raise ValueError("artifact checksum mismatch after storage")
        signature = sign(load_private_key(signing_key_pem), release_message(PLUGIN_SLUG, PLATFORM, spec.version, digest))
        release = PluginRelease(
            plugin_slug=PLUGIN_SLUG,
            plugin_name=PLUGIN_NAME,
            platform=PLATFORM,
            version=spec.version,
            api_contract_version=API_CONTRACT_VERSION,
            channel=spec.channel,
            min_wp=spec.min_wp,
            min_php=spec.min_php,
            min_wc=spec.min_wc,
            tested_wp=spec.tested_wp,
            tested_wc=spec.tested_wc,
            min_supported_connector_version=spec.min_supported_connector_version,
            artifact_key=key,
            size_bytes=len(data),
            sha256=digest,
            signature=signature,
            signing_key_id=signing_key_id,
            status="published",
            production_ready=False,  # never set automatically; a human release decision (not in Phase 2)
            release_notes=spec.release_notes,
            published_at=datetime.now(UTC),
        )
        self._session.add(release)
        await self._session.flush()
        return release

    async def published(self) -> Sequence[PluginRelease]:
        rows = (await self._session.scalars(select(PluginRelease).where(PluginRelease.status == "published"))).all()
        return sorted(rows, key=lambda r: semver.Version(r.version), reverse=True)

    async def latest(self, *, channels: tuple[str, ...] = ("stable", "beta", "dev"), installation: PluginInstallation | None = None) -> PluginRelease | None:
        for r in await self.published():
            if r.channel not in channels:
                continue
            if installation is not None:
                # Releases are per platform: a WordPress ZIP is never offered to a Bagisto installation.
                if r.platform != installation.platform:
                    continue
                if not semver.loose_ge(installation.php_version, r.min_php):
                    continue
                if installation.platform == "woocommerce" and not (
                    semver.loose_ge(installation.wp_version, r.min_wp) and semver.loose_ge(installation.wc_version, r.min_wc)
                ):
                    continue
            return r
        return None

    async def by_version(self, version: str) -> PluginRelease:
        r = await self._session.scalar(
            select(PluginRelease).where(
                PluginRelease.plugin_slug == PLUGIN_SLUG, PluginRelease.version == version, PluginRelease.status == "published"
            )
        )
        if r is None:
            raise NotFound()
        return r


# ------------------------------------------------------------------------------------------------------------
# Downloads
# ------------------------------------------------------------------------------------------------------------


class DownloadService:
    def __init__(self, session: AsyncSession, *, pepper: bytes, ttl_s: int) -> None:
        self._session = session
        self._pepper = pepper
        self._ttl = ttl_s

    async def issue(
        self, *, merchant_id: uuid.UUID, release: PluginRelease, purpose: str, ip_hash: str | None,
        installation_id: uuid.UUID | None = None,
    ) -> tuple[str, datetime]:
        token = generate_token("bscd_")
        now = datetime.now(UTC)
        expires = now + timedelta(seconds=self._ttl)
        self._session.add(
            PluginDownload(
                merchant_id=merchant_id,
                release_id=release.id,
                installation_id=installation_id,
                purpose=purpose,
                token_hash=hash_secret(token, pepper=self._pepper, purpose="download"),
                issued_at=now,
                expires_at=expires,
                ip_hash=ip_hash,
            )
        )
        await self._session.flush()
        return token, expires

    async def redeem(self, token: str) -> PluginRelease:
        """Atomic single use. Expired or already-used tokens return 410; unknown tokens return 404."""
        h = hash_secret(token, pepper=self._pepper, purpose="download")
        async with system_context(self._session, reason="download token redemption (no principal; token is the credential)"):
            row = await self._session.execute(
                update(PluginDownload)
                .where(
                    PluginDownload.token_hash == h,
                    PluginDownload.consumed_at.is_(None),
                    PluginDownload.expires_at > datetime.now(UTC),
                )
                .values(consumed_at=datetime.now(UTC))
                .returning(PluginDownload.release_id)
            )
            release_id = row.scalar_one_or_none()
            if release_id is None:
                exists = await self._session.scalar(select(PluginDownload.id).where(PluginDownload.token_hash == h))
                if exists:
                    raise Gone(code="download_token_expired_or_used", message="This download link has expired or was already used.")
                raise NotFound(code="download_token_invalid", message="This download link is not valid.")
            release = await self._session.get(PluginRelease, release_id)
        if release is None or release.status != "published":
            raise Gone(code="release_unavailable", message="This release is no longer available.")
        return release

    async def merchant_has_downloaded(self, merchant_id: uuid.UUID) -> bool:
        return bool(
            await self._session.scalar(
                select(PluginDownload.id).where(
                    PluginDownload.merchant_id == merchant_id, PluginDownload.consumed_at.is_not(None)
                ).limit(1)
            )
        )


# ------------------------------------------------------------------------------------------------------------
# Installations
# ------------------------------------------------------------------------------------------------------------

HEALTH_STATES = ("healthy", "degraded", "stale", "unreachable", "deactivated", "disconnected", "suspended",
                 "update_required", "not_connected", "awaiting_first_heartbeat")


def installation_health(
    inst: PluginInstallation, *, now: datetime, stale_after: timedelta, min_supported: str | None
) -> str:
    """Operational health. A missed heartbeat never proves uninstallation: it only means stale or unreachable."""
    if inst.status == "DISCONNECTED":
        return "disconnected"
    if inst.status == "SUSPENDED":
        return "suspended"
    if inst.status == "INACTIVE":
        return "deactivated"
    if inst.status in ("REGISTERED", "PENDING_AUTHORIZATION"):
        return "not_connected"
    if min_supported and semver.is_valid(inst.plugin_version) and semver.lt(inst.plugin_version, min_supported):
        return "update_required"
    if inst.last_heartbeat_at is None:
        return "awaiting_first_heartbeat" if inst.authorized_at and now - inst.authorized_at < stale_after else "unreachable"
    age = now - inst.last_heartbeat_at
    if age > stale_after * 3:
        return "unreachable"
    if age > stale_after:
        return "stale"
    return "degraded" if inst.operational_status in ("degraded", "error") else "healthy"


class InstallationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(self, *, uid: uuid.UUID, site: SiteUrl, environment: str, info: dict[str, Any]) -> PluginInstallation:
        """Unauthenticated and rate-limited. Records a claim only: grants nothing and reveals no merchant data."""
        async with system_context(self._session, reason="unauthenticated installation registration"):
            inst = await self._session.scalar(
                select(PluginInstallation).where(PluginInstallation.installation_uid == uid).with_for_update()
            )
            if inst is None:
                inst = PluginInstallation(
                    installation_uid=uid, site_url=site.canonical, site_host=site.host, environment=environment,
                    status="REGISTERED", **info,
                )
                self._session.add(inst)
            else:
                bound = inst.merchant_id is not None and inst.status != "DISCONNECTED"
                if bound and inst.platform != info.get("platform", inst.platform):
                    raise Conflict(code="platform_mismatch", message="Disconnect before switching store platform.")
                if inst.site_url != site.canonical and bound:
                    # Staging clone / copied database: never let the copy take over the original's identity.
                    raise InstallationSiteMismatch()
                if not bound:
                    inst.site_url, inst.site_host, inst.environment = site.canonical, site.host, environment
                elif inst.environment != environment:
                    raise Conflict(code="environment_mismatch", message="Disconnect before switching environment.")
                for k, v in info.items():
                    setattr(inst, k, v)
            await self._session.flush()
        return inst

    async def get_for_store(self, installation_id: uuid.UUID, store_id: uuid.UUID) -> PluginInstallation:
        inst = await self._session.get(PluginInstallation, installation_id, with_for_update=True)
        if inst is None or inst.store_id != store_id:
            raise NotFound()
        if inst.status in ("DISCONNECTED", "SUSPENDED"):
            raise Forbidden(code=f"installation_{inst.status.lower()}", message="This installation is not connected.", fallback=True)
        return inst

    @staticmethod
    def apply(inst: PluginInstallation, event: Event) -> str:
        now = datetime.now(UTC)
        new = next_state(inst.status, event, previous=inst.previous_status)
        if event is Event.DEACTIVATED:
            inst.previous_status = inst.status
            inst.deactivated_at = now
        if event is Event.REACTIVATED:
            inst.previous_status = None
        if new == "ACTIVE" and inst.status != "ACTIVE":
            inst.activated_at = now
        if new == "AUTHORIZED" and event is Event.CODE_EXCHANGED:
            inst.authorized_at = now
        if new == "SUSPENDED":
            inst.suspended_at = now
        if new == "DISCONNECTED":
            inst.disconnected_at = now
        inst.status = new
        return new

    async def record_heartbeat(self, inst: PluginInstallation, payload: dict[str, Any]) -> None:
        """Keeps the latest PII-free health report on the installation (no per-heartbeat history is stored)."""
        now = datetime.now(UTC)
        if inst.status == "INACTIVE":
            self.apply(inst, Event.REACTIVATED)  # an authenticated heartbeat proves the plugin is running again
        caps = payload["capabilities"]
        inst.plugin_version = payload["plugin_version"]
        inst.platform_version = payload.get("platform_version") or inst.platform_version
        inst.wp_version = payload.get("wp_version") or inst.wp_version
        inst.wc_version = payload.get("wc_version") or inst.wc_version
        inst.php_version = payload.get("php_version") or inst.php_version
        inst.supports_classic = caps["classic_checkout"]
        inst.supports_blocks = caps["checkout_blocks"]
        inst.hpos_enabled = caps["hpos"]
        inst.operational_status = payload["operational_status"]
        inst.config_revision = payload.get("config_revision")
        inst.last_sync_at = payload.get("last_sync_at")
        inst.last_error_code = payload.get("error_code")
        inst.last_heartbeat_at = now
        await self._session.flush()

    async def list_for_merchant(self, merchant_id: uuid.UUID) -> Sequence[PluginInstallation]:
        stmt = select(PluginInstallation).where(PluginInstallation.merchant_id == merchant_id).order_by(
            PluginInstallation.created_at.desc()
        )
        return (await self._session.scalars(stmt)).all()
