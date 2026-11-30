from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_VER = r"^[0-9]{1,4}(\.[0-9]{1,4}){0,3}([-+][0-9A-Za-z.-]{1,32})?$"
_SEMVER = r"^(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})(-[0-9A-Za-z.-]{1,32})?$"


class Capabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")
    classic_checkout: bool
    checkout_blocks: bool
    hpos: bool


class InstallationIn(BaseModel):
    """Only technical facts about the plugin runtime. No customer, order or unrelated site data."""

    model_config = ConfigDict(extra="forbid")
    installation_uid: uuid.UUID
    site_url: str = Field(max_length=2048)
    environment: Literal["sandbox", "production"] = "sandbox"
    plugin_version: str = Field(pattern=_SEMVER)
    wp_version: str = Field(pattern=_VER)
    wc_version: str | None = Field(default=None, pattern=_VER)
    php_version: str = Field(pattern=_VER)
    capabilities: Capabilities


class InstallationOut(BaseModel):
    installation_uid: uuid.UUID
    status: str
    registered_at: datetime
    min_supported_version: str | None


class InstallationSummary(BaseModel):
    installation_uid: uuid.UUID
    store_id: uuid.UUID | None
    site_url: str
    environment: str
    status: str
    health: str
    plugin_version: str
    wp_version: str | None
    wc_version: str | None
    php_version: str | None
    capabilities: Capabilities
    last_heartbeat_at: datetime | None
    activated_at: datetime | None


class InstallationListOut(BaseModel):
    items: list[InstallationSummary]
    summary: dict[str, dict[str, int]]


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plugin_version: str = Field(pattern=_SEMVER)
    wp_version: str | None = Field(default=None, pattern=_VER)
    wc_version: str | None = Field(default=None, pattern=_VER)
    php_version: str | None = Field(default=None, pattern=_VER)
    config_revision: int | None = Field(default=None, ge=0)
    capabilities: Capabilities
    operational_status: Literal["ok", "degraded", "error"]
    last_sync_at: datetime | None = None
    # Sanitised error *code* only (no free text, which could carry PII or secrets).
    error_code: str | None = Field(default=None, pattern=r"^[a-z0-9_.-]{1,64}$")


class UpdateInfo(BaseModel):
    update_available: bool
    latest_version: str | None
    min_supported_version: str | None
    upgrade_required: bool


class HeartbeatOut(BaseModel):
    received_at: datetime
    installation_status: str
    health: str
    config_revision: int
    config_stale: bool
    entitlements_etag: str
    next_heartbeat_s: int
    update: UpdateInfo


class ActivationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checks: dict[
        Literal[
            "php_compatible", "wordpress_compatible", "woocommerce_active", "credentials_valid",
            "entitlements_synced", "configuration_synced", "heartbeat_sent", "checkout_unaffected",
        ],
        bool,
    ]


class ActivationOut(BaseModel):
    installation_status: str
    activated: bool
    failed_checks: list[str]
    server_checks: dict[str, bool]


class ReleaseOut(BaseModel):
    version: str
    plugin_name: str
    plugin_slug: str
    platform: str
    api_contract_version: str
    channel: str
    min_wp: str
    min_php: str
    min_wc: str
    tested_wp: str | None
    tested_wc: str | None
    min_supported_connector_version: str
    sha256: str
    signature: str
    signing_key_id: str
    size_bytes: int
    production_ready: bool
    release_notes: str | None
    published_at: datetime | None


class DownloadTokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str | None = Field(default=None, pattern=_SEMVER)


class DownloadTokenOut(BaseModel):
    download_url: str
    expires_at: datetime
    version: str
    file_name: str
    sha256: str
    signature: str
    signing_key_id: str
    size_bytes: int


class UpdateCheckOut(UpdateInfo):
    current_version: str
    package_url: str | None = None
    package_expires_at: datetime | None = None
    sha256: str | None = None
    signature: str | None = None
    signing_key_id: str | None = None
    requires_wp: str | None = None
    requires_php: str | None = None
    tested_wp: str | None = None
