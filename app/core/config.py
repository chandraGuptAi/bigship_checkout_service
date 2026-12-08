"""Environment-based configuration.

Every setting comes from environment variables prefixed ``BSC_`` (or a local ``.env`` file). Secrets have no
defaults. Production-like environments are validated strictly so that development conveniences (local key
provider, fixed OTP, HS256, debug, private outbound hosts) cannot be deployed by accident.
"""

from __future__ import annotations

import base64
import binascii
import json
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]

_MIN_SECRET_BYTES = 32


def _decode_key_map(raw: str, *, setting: str, expected_len: int) -> dict[str, bytes]:
    """Decode a JSON object of ``{key_id: base64(key)}`` and validate key lengths."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{setting} must be a JSON object of key_id -> base64 key") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{setting} must be a non-empty JSON object")
    out: dict[str, bytes] = {}
    for key_id, b64 in data.items():
        if not isinstance(key_id, str) or not key_id.isascii() or not key_id.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"{setting}: key ids must be ASCII alphanumerics, '-' or '_'")
        if "." in key_id or len(key_id) > 32:
            raise ValueError(f"{setting}: key id too long or contains '.'")
        try:
            key = base64.b64decode(b64, validate=True)
        except (binascii.Error, TypeError) as exc:
            raise ValueError(f"{setting}: key {key_id!r} is not valid base64") from exc
        if len(key) != expected_len:
            raise ValueError(f"{setting}: key {key_id!r} must decode to {expected_len} bytes")
        out[key_id] = key
    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BSC_", env_file=".env", extra="ignore", case_sensitive=False)

    # --- service -------------------------------------------------------------------------------------------
    environment: Environment = "local"
    service_name: str = "bigship-checkout-service"
    service_version: str = "0.1.0"
    debug: bool = False
    api_prefix: str = "/api/v1"
    root_path: str = ""
    public_base_url: str = "http://localhost:18100"
    max_request_bytes: int = Field(default=262_144, ge=1_024, le=10_485_760)
    metrics_enabled: bool = True
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # --- datastores ----------------------------------------------------------------------------------------
    database_url: SecretStr
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_timeout_s: float = Field(default=5.0, gt=0)
    db_statement_timeout_ms: int = Field(default=5_000, ge=100)
    redis_url: SecretStr
    redis_socket_timeout_s: float = Field(default=1.0, gt=0)
    readiness_timeout_s: float = Field(default=2.0, gt=0)

    # --- browser access (direct calls, no api-gateway in front) -------------------------------------------
    # Comma-separated exact origins allowed to call the API from a browser, e.g.
    # "https://checkout.bigship.in,http://localhost:4200". Empty: no CORS headers (same-origin or gateway only).
    cors_allowed_origins: str = ""

    # --- gateway -------------------------------------------------------------------------------------------
    trusted_gateway_enabled: bool = False
    trusted_gateway_secret: SecretStr | None = None

    # --- tokens --------------------------------------------------------------------------------------------
    token_pepper: SecretStr
    jwt_issuer: str = "bigship-checkout-service"
    jwt_algorithm: Literal["HS256", "ES256", "EdDSA"] = "HS256"
    jwt_signing_key: SecretStr
    jwt_verification_key: str | None = None  # PEM public key for asymmetric algorithms
    access_token_ttl_s: int = Field(default=900, ge=60, le=3_600)
    merchant_session_ttl_s: int = Field(default=28_800, ge=300, le=86_400)  # console login for accounts created by this service
    webhook_tolerance_s: int = Field(default=300, ge=30, le=900)

    # --- encryption ----------------------------------------------------------------------------------------
    key_provider: Literal["local", "kms"] = "local"
    local_keks: SecretStr | None = None  # JSON {"kek-2026-01": "<base64 32 bytes>"}
    active_kek_id: str | None = None
    blind_index_keys: SecretStr  # JSON {"1": "<base64 32 bytes>"}
    active_blind_index_version: str = "1"

    # --- customer identity (Phase 3) ---------------------------------------------------------------------
    trusted_session_max_days: int = Field(default=30, ge=1, le=30)  # D6: platform maximum is 30 days
    trusted_session_default_days: int = Field(default=30, ge=1, le=30)
    customer_reauth_window_s: int = Field(default=900, ge=60, le=3_600)  # fresh OTP needed for vault edits
    otp_dev_fixed_code: SecretStr | None = None
    # "mock" = development-only provider (codes go to a local dev inbox, never to logs). "bigship_sms" = BigShip
    # shared SMS API (api/get-auth-token + api/shared/send-sms). "disabled" = no provider configured: OTP send
    # answers 503 with fallback, so checkout continues normally.
    otp_provider: Literal["mock", "bigship_sms", "disabled"] = "disabled"
    otp_length: int = Field(default=6, ge=6, le=8)  # D5
    otp_ttl_s: int = Field(default=300, ge=60, le=900)
    otp_max_attempts: int = Field(default=5, ge=1, le=10)
    otp_resend_cooldown_s: int = Field(default=30, ge=10, le=300)
    otp_send_per_phone_hour: int = Field(default=5, ge=1)
    otp_send_per_phone_day: int = Field(default=10, ge=1)
    otp_send_per_store_minute: int = Field(default=300, ge=1)
    otp_send_per_ip_hour: int = Field(default=10, ge=1)
    otp_send_per_checkout_10min: int = Field(default=5, ge=1)
    otp_verify_per_ip_10min: int = Field(default=30, ge=1)
    # SMS cost caps. Each one counts SMS requests, so it limits the bill even when every other limit is passed
    # (many phones, many shoppers). The global cap is a hard daily budget for the whole service: once it is used
    # up, OTP send answers 503 with fallback (checkout continues without OTP) until the window resets.
    otp_send_per_store_day: int = Field(default=1_000, ge=1)
    otp_send_global_day: int = Field(default=10_000, ge=1)
    # BigShip shared SMS API (BSC_OTP_PROVIDER=bigship_sms). Staging: https://intlstagingapi.bigship.in,
    # production: https://appapi.bigship.direct. The account's API token is fetched and cached in memory.
    bigship_sms_base_url: str | None = None
    bigship_sms_email: str | None = None
    bigship_sms_password: SecretStr | None = None
    # The SMS template greets the recipient by name. At OTP time the shopper is not known yet, so this neutral
    # name is sent (2-50 characters: letters, spaces, hyphens, dots, apostrophes).
    bigship_sms_first_name: str = Field(default="Customer", min_length=2, max_length=50, pattern=r"^[A-Za-z .'\-]+$")
    otp_allowed_country_codes: str = "91"  # comma-separated E.164 country codes (DLT registration is India-only, Q4)

    # --- address fill (Phase 3) ---------------------------------------------------------------------------
    address_save_notice_version: str = Field(default="2026-11-v1", pattern=r"^[A-Za-z0-9._-]{1,32}$")
    max_saved_addresses: int = Field(default=10, ge=1, le=50)
    address_retention_days: int = Field(default=365, ge=30)  # unused saved addresses; provisional until Q13
    # Address_Subscription_api adapter. Off by default: that service forwards address text to external AI/map
    # providers (Gemini, Ola, Photon) and needs a seller BigShip token (see docs/ADDRESS_VAULT_SECURITY.md, Q9).
    address_provider: Literal["none", "address_subscription_api"] = "none"
    address_provider_base_url: str | None = None
    address_provider_token: SecretStr | None = None
    address_provider_timeout_s: float = Field(default=1.5, gt=0, le=5)
    erp_adapter: Literal["disabled", "mock"] = "disabled"  # BigShip ERP outcomes (Q7); mock is local/test only
    address_provider_external_ai_approved: bool = False  # must be set deliberately once Q9 (DPA) is resolved

    # --- address intelligence (Phase 4) ----------------------------------------------------------------------
    address_scoring_rule_version: str = "1.0.0"  # must name a released rule set (app/modules/address_intelligence/rules.py)
    address_assessment_snapshot_days: int = Field(default=90, ge=7, le=365)  # encrypted order-address snapshot kept this long; scores stay
    # Address Intelligence's own switch for external evidence providers (default off; see address_intelligence/providers.py).
    address_intelligence_external_evidence: bool = False

    # --- outbound ------------------------------------------------------------------------------------------
    outbound_allow_private_hosts: bool = False
    outbound_timeout_s: float = Field(default=4.0, gt=0, le=30)

    # --- platform: identity, VaaS, connect flow (Phase 2) ------------------------------------------------
    # "mock" = development-only fake VaaS login. "bigship" = Sanctum profile adapter (contract unverified, Q2/Q3).
    identity_provider: Literal["mock", "bigship"] = "mock"
    # Local/test only: allow the mock plan purchase while merchant logins are real (identity_provider=bigship).
    mock_payments: bool = False
    bigship_identity_base_url: str | None = None
    # RSA public key (PEM, SPKI) of BigShip's login endpoint. BigShip /api/login only accepts the body as an encrypted
    # envelope (AES-256-GCM body, key wrapped with RSA-OAEP SHA-256), the same one the BigShip user panel sends.
    # Literal "\n" escapes are accepted so the key fits on one .env line.
    bigship_login_public_key: str | None = None
    identity_cache_ttl_s: int = Field(default=300, ge=0, le=900)
    vaas_connect_url: str = "http://localhost:4200/checkout/connect"  # VaaS consent screen (Q2)
    vaas_webhook_secrets: SecretStr | None = None  # JSON list of secrets; several allowed during rotation
    connect_request_ttl_s: int = Field(default=600, ge=60, le=1_800)
    auth_code_ttl_s: int = Field(default=60, ge=10, le=300)
    refresh_token_ttl_days: int = Field(default=90, ge=1, le=365)
    download_token_ttl_s: int = Field(default=300, ge=30, le=3_600)
    entitlement_cache_ttl_s: int = Field(default=300, ge=0, le=3_600)
    heartbeat_interval_s: int = Field(default=43_200, ge=60, le=86_400)  # what the connector is told to use
    heartbeat_stale_after_h: int = Field(default=48, ge=1)
    allow_http_store_urls: bool = False  # local WordPress testing only
    plugin_artifact_dir: str = "var/plugin-artifacts"
    plugin_signing_key_id: str = "local-dev-1"
    plugin_signing_private_key: SecretStr | None = None  # Ed25519 PEM; publishing only (HSM/KMS later, Q10)

    # ------------------------------------------------------------------------------------------------------
    @field_validator("api_prefix", "root_path")
    @classmethod
    def _normalise_path(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return ""
        if not v.startswith("/") or v.endswith("/") or "//" in v:
            raise ValueError("paths must start with '/' and must not end with '/'")
        return v

    @property
    def is_production_like(self) -> bool:
        return self.environment in ("staging", "production")

    def local_kek_map(self) -> dict[str, bytes]:
        if self.local_keks is None:
            return {}
        return _decode_key_map(self.local_keks.get_secret_value(), setting="BSC_LOCAL_KEKS", expected_len=32)

    def vaas_webhook_secret_list(self) -> list[bytes]:
        if self.vaas_webhook_secrets is None:
            return []
        data = json.loads(self.vaas_webhook_secrets.get_secret_value())
        if not isinstance(data, list) or not all(isinstance(s, str) and len(s.encode()) >= _MIN_SECRET_BYTES for s in data):
            raise ValueError("BSC_VAAS_WEBHOOK_SECRETS must be a JSON list of secrets of at least 32 bytes")
        return [s.encode() for s in data]

    def cors_origins(self) -> list[str]:
        """Exact origins (scheme://host[:port]). A wildcard is refused: the API takes Bearer credentials."""
        origins = [o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()]
        for o in origins:
            if o == "*" or "://" not in o or o.count("/") != 2:
                raise ValueError("BSC_CORS_ALLOWED_ORIGINS must list exact origins like https://app.example.com (no '*', no path)")
        return origins

    def otp_country_codes(self) -> frozenset[str]:
        codes = frozenset(c.strip() for c in self.otp_allowed_country_codes.split(",") if c.strip())
        if not codes or not all(c.isdigit() and 1 <= len(c) <= 3 and c[0] != "0" for c in codes):
            raise ValueError("BSC_OTP_ALLOWED_COUNTRY_CODES must list E.164 country codes, e.g. '91'")
        return codes

    def blind_index_key_map(self) -> dict[str, bytes]:
        return _decode_key_map(
            self.blind_index_keys.get_secret_value(), setting="BSC_BLIND_INDEX_KEYS", expected_len=32
        )

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        problems: list[str] = []

        if len(self.token_pepper.get_secret_value().encode()) < _MIN_SECRET_BYTES:
            problems.append("BSC_TOKEN_PEPPER must be at least 32 bytes")
        if self.trusted_gateway_enabled:
            secret = self.trusted_gateway_secret.get_secret_value() if self.trusted_gateway_secret else ""
            if len(secret.encode()) < _MIN_SECRET_BYTES:
                problems.append("BSC_TRUSTED_GATEWAY_SECRET (>= 32 bytes) is required when the trusted gateway is enabled")
        if self.jwt_algorithm == "HS256":
            if len(self.jwt_signing_key.get_secret_value().encode()) < _MIN_SECRET_BYTES:
                problems.append("BSC_JWT_SIGNING_KEY must be at least 32 bytes for HS256")
        elif not self.jwt_verification_key:
            problems.append("BSC_JWT_VERIFICATION_KEY (PEM public key) is required for asymmetric JWT algorithms")
        if self.trusted_session_default_days > self.trusted_session_max_days:
            problems.append("BSC_TRUSTED_SESSION_DEFAULT_DAYS cannot exceed BSC_TRUSTED_SESSION_MAX_DAYS")

        try:
            bidx = self.blind_index_key_map()
            if self.active_blind_index_version not in bidx:
                problems.append("BSC_ACTIVE_BLIND_INDEX_VERSION is not present in BSC_BLIND_INDEX_KEYS")
        except ValueError as exc:
            problems.append(str(exc))

        if self.key_provider == "local":
            try:
                keks = self.local_kek_map()
                if not keks:
                    problems.append("BSC_LOCAL_KEKS is required when BSC_KEY_PROVIDER=local")
                elif self.active_kek_id not in keks:
                    problems.append("BSC_ACTIVE_KEK_ID must name a key in BSC_LOCAL_KEKS")
            except ValueError as exc:
                problems.append(str(exc))

        try:
            self.vaas_webhook_secret_list()
        except (ValueError, json.JSONDecodeError) as exc:
            problems.append(str(exc) if isinstance(exc, ValueError) and "BSC_" in str(exc) else "BSC_VAAS_WEBHOOK_SECRETS is invalid")

        try:
            self.otp_country_codes()
        except ValueError as exc:
            problems.append(str(exc))
        from app.modules.address_intelligence.rules import RULES

        if self.address_scoring_rule_version not in RULES:
            problems.append("BSC_ADDRESS_SCORING_RULE_VERSION must name a released rule set")
        if self.address_intelligence_external_evidence and self.is_production_like:
            problems.append(
                "BSC_ADDRESS_INTELLIGENCE_EXTERNAL_EVIDENCE is forbidden outside local/test: no address provider is approved for "
                "production (Q9: contract, service credential and DPA pending)"
            )
        if self.mock_payments and self.is_production_like:
            problems.append("BSC_MOCK_PAYMENTS is forbidden outside local/test (real payments are owned by VaaS)")
        if self.erp_adapter == "mock" and self.is_production_like:
            problems.append("BSC_ERP_ADAPTER=mock is forbidden outside local/test (the real ERP contract is pending, Q7)")
        if self.address_provider == "address_subscription_api":
            if not self.address_provider_base_url or not self.address_provider_token:
                problems.append("BSC_ADDRESS_PROVIDER_BASE_URL and BSC_ADDRESS_PROVIDER_TOKEN are required for address_subscription_api")
            if not self.address_provider_external_ai_approved:
                problems.append(
                    "address_subscription_api forwards addresses to external AI/map providers; "
                    "set BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED=true only after legal approval (Q9)"
                )

        if self.otp_provider == "bigship_sms" and not (
            self.bigship_sms_base_url and self.bigship_sms_email and self.bigship_sms_password
        ):
            problems.append(
                "BSC_BIGSHIP_SMS_BASE_URL, BSC_BIGSHIP_SMS_EMAIL and BSC_BIGSHIP_SMS_PASSWORD are required when "
                "BSC_OTP_PROVIDER=bigship_sms"
            )
        if self.identity_provider == "bigship" and not self.bigship_identity_base_url:
            problems.append("BSC_BIGSHIP_IDENTITY_BASE_URL is required when BSC_IDENTITY_PROVIDER=bigship")
        if self.identity_provider == "bigship" and not self.bigship_login_public_key:
            problems.append("BSC_BIGSHIP_LOGIN_PUBLIC_KEY is required when BSC_IDENTITY_PROVIDER=bigship")

        if self.is_production_like:
            if self.identity_provider == "mock":
                problems.append("the mock identity provider is forbidden outside local/test")
            if self.bigship_identity_base_url and not self.bigship_identity_base_url.startswith("https://"):
                problems.append("BSC_BIGSHIP_IDENTITY_BASE_URL must be https outside local/test")
            if self.allow_http_store_urls:
                problems.append("BSC_ALLOW_HTTP_STORE_URLS is forbidden outside local/test")
            if not self.vaas_connect_url.startswith("https://"):
                problems.append("BSC_VAAS_CONNECT_URL must be https outside local/test")
            if self.debug:
                problems.append("debug must be off outside local/test")
            if self.otp_dev_fixed_code is not None:
                problems.append("BSC_OTP_DEV_FIXED_CODE is forbidden outside local/test")
            if self.otp_provider == "mock":
                problems.append("the mock OTP provider is forbidden outside local/test")
            if self.bigship_sms_base_url and not self.bigship_sms_base_url.startswith("https://"):
                problems.append("BSC_BIGSHIP_SMS_BASE_URL must be https outside local/test")
            if self.address_provider_base_url and not self.address_provider_base_url.startswith("https://"):
                problems.append("BSC_ADDRESS_PROVIDER_BASE_URL must be https outside local/test")
            if self.outbound_allow_private_hosts:
                problems.append("BSC_OUTBOUND_ALLOW_PRIVATE_HOSTS is forbidden outside local/test")
            if not self.public_base_url.startswith("https://"):
                problems.append("BSC_PUBLIC_BASE_URL must be https outside local/test")
        if self.environment == "production":
            if self.key_provider == "local":
                problems.append("the local key provider is forbidden in production; configure a KMS provider")
            if self.jwt_algorithm == "HS256":
                problems.append("HS256 is forbidden in production; use EdDSA or ES256")

        if problems:
            raise ValueError("invalid configuration: " + "; ".join(problems))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
