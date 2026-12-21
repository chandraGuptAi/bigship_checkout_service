"""OAuth-style store connection (WOOCOMMERCE_INTEGRATION §3) and store credential lifecycle.

Failure paths that must persist a security effect (consuming a code, revoking a family after replay or reuse,
auditing a clone) commit explicitly before raising. Otherwise the request's rollback would undo the effect.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context, tenant_scope
from app.core.dependencies import Container
from app.core.exceptions import AppError, BadRequest, Conflict, Forbidden, Gone, NotFound, Unauthenticated
from app.core.principals import MerchantPrincipal, StorePrincipal
from app.core.security import generate_token, hash_secret, is_valid_code_challenge, verify_pkce
from app.modules.audit.interfaces import AuditEntry
from app.modules.audit.service import AuditService
from app.modules.authentication.dependencies import ACCESS_TOKEN_TYPE, CONNECTOR_AUDIENCE, deny_key
from app.modules.authentication.models import AuthorizationCode, AuthorizationRequest, RefreshTokenFamily, StoreCredential
from app.modules.customer_identity.sessions import SessionService
from app.modules.plugin_management.models import CONNECTOR_PLATFORMS, PluginInstallation
from app.modules.plugin_management.service import InstallationService
from app.modules.plugin_management.state import Event
from app.modules.store.models import Store
from app.modules.store.service import StoreService
from app.shared.url_safety import SiteUrl, UnsafeUrlError, normalise_site_url

logger = logging.getLogger("app.auth")

CONNECTOR_SCOPES = "connector"
CALLBACK_PATH = "/wp-admin/admin.php"
# The connector's admin page. "page=zipsip" since 0.5.0 (ZipSip); "page=bigship-checkout" for connectors up to 0.4.x.
CALLBACK_QUERIES = frozenset({"page=zipsip", "page=bigship-checkout"})
# Bagisto: "<site path>/<admin prefix>/zipsip/callback" with no query. The admin prefix is configurable in Bagisto
# (config('app.admin_url'), "admin" by default), so it is the only variable part: one URL-safe path segment.
BAGISTO_CALLBACK_RE = re.compile(r"^/[A-Za-z0-9_-]{1,64}/zipsip/callback$")
# Laravel (any app, Bigship\ZipsipLaravel): "<site path>[/<up to two route prefix segments>]/zipsip/callback", no query.
LARAVEL_CALLBACK_RE = re.compile(r"^(?:/[A-Za-z0-9_-]{1,64}){0,2}/zipsip/callback$")
# Plain PHP (Bigship\ZipsipSdk): the kit's callback script, "<site path>[/<up to three folders>]/zipsip/callback[.php]".
PHP_CALLBACK_RE = re.compile(r"^(?:/[A-Za-z0-9_-]{1,64}){0,3}/zipsip/callback(?:\.php)?$")
_PATH_CALLBACKS = {"bagisto": BAGISTO_CALLBACK_RE, "laravel": LARAVEL_CALLBACK_RE, "php": PHP_CALLBACK_RE}
_STATE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_AUTHORIZE_ROLES = frozenset({"owner", "admin"})


class InvalidGrant(AppError):
    status_code = 400
    code = "invalid_grant"
    message = "The authorization grant is invalid."


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    store_id: uuid.UUID
    environment: str
    scope: str
    webhook_secret: str | None = None


def _is_platform_callback(path: str, query: str, site: SiteUrl, platform: str) -> bool:
    if not path.startswith(site.path + "/"):
        return False
    rest = path[len(site.path):]
    if platform == "woocommerce":
        return rest == CALLBACK_PATH and query in CALLBACK_QUERIES
    pattern = _PATH_CALLBACKS.get(platform)
    return pattern is not None and bool(pattern.match(rest)) and query == ""


def validate_redirect_uri(redirect_uri: str, site: SiteUrl, platform: str | None = None) -> None:
    """Only the platform's fixed admin callback on the very same site is acceptable (no open redirects).

    ``platform=None`` accepts the callback of any supported platform (used before the installation is loaded).
    """
    parts = urlsplit(redirect_uri)
    try:
        origin_site = normalise_site_url(f"{parts.scheme}://{parts.netloc}", allow_http=site.scheme == "http")
    except UnsafeUrlError as exc:
        raise BadRequest(code="invalid_redirect_uri", message="redirect_uri is not allowed.") from exc
    platforms = (platform,) if platform else CONNECTOR_PLATFORMS
    if (
        origin_site.origin != site.origin
        or not any(_is_platform_callback(parts.path, parts.query, site, p) for p in platforms)
        or parts.fragment
        or parts.username
        or parts.password
    ):
        raise BadRequest(code="invalid_redirect_uri", message="redirect_uri is not allowed.")


def _with_params(uri: str, params: dict[str, str]) -> str:
    return f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}"


class ConnectService:
    def __init__(self, session: AsyncSession, container: Container) -> None:
        self._s = session
        self._c = container
        self._cfg = container.settings
        self._auditor = AuditService(session, pepper=container.pepper)

    def _site(self, url: str) -> SiteUrl:
        try:
            return normalise_site_url(url, allow_http=self._cfg.allow_http_store_urls)
        except UnsafeUrlError as exc:
            raise BadRequest(code="invalid_site_url", message="site_url is not allowed.", details=[{"field": "site_url", "issue": exc.reason}]) from exc

    # ---- 1. initiate (plugin, unauthenticated, rate-limited) -------------------------------------------------
    async def initiate(
        self, *, installation_uid: uuid.UUID, site_url: str, redirect_uri: str, code_challenge: str,
        code_challenge_method: str, state: str, environment: str,
    ) -> AuthorizationRequest:
        site = self._site(site_url)
        validate_redirect_uri(redirect_uri, site)
        if not is_valid_code_challenge(code_challenge, code_challenge_method):
            raise BadRequest(code="invalid_code_challenge", message="PKCE S256 code_challenge is required.")
        if not _STATE_RE.match(state):
            raise BadRequest(code="invalid_state", message="state must be 16-128 URL-safe characters.")
        async with system_context(self._s, reason="connect initiation before merchant authentication"):
            inst = await self._s.scalar(
                select(PluginInstallation).where(PluginInstallation.installation_uid == installation_uid).with_for_update()
            )
            if inst is None:
                raise NotFound(code="installation_not_registered", message="Register the installation first.")
            if inst.site_url != site.canonical:
                raise Conflict(code="installation_site_mismatch", message="site_url does not match the registered installation.")
            if inst.environment != environment:
                raise Conflict(code="environment_mismatch", message="environment does not match the registered installation.")
            validate_redirect_uri(redirect_uri, site, inst.platform)
            InstallationService.apply(inst, Event.INITIATE_CONNECT)
            await self._s.execute(
                update(AuthorizationRequest)
                .where(AuthorizationRequest.installation_id == inst.id, AuthorizationRequest.status == "pending")
                .values(status="expired")
            )
            req = AuthorizationRequest(
                installation_id=inst.id, environment=environment, site_url=site.canonical, redirect_uri=redirect_uri,
                code_challenge=code_challenge, state=state, status="pending",
                expires_at=datetime.now(UTC) + timedelta(seconds=self._cfg.connect_request_ttl_s),
            )
            self._s.add(req)
            await self._s.flush()
        return req

    async def _pending_request(self, request_id: uuid.UUID, *, lock: bool = False) -> tuple[AuthorizationRequest, PluginInstallation]:
        stmt = select(AuthorizationRequest).where(AuthorizationRequest.id == request_id)
        if lock:
            stmt = stmt.with_for_update()
        req = await self._s.scalar(stmt)
        if req is None:
            raise NotFound(code="connect_request_not_found")
        if req.status != "pending" or req.expires_at <= datetime.now(UTC):
            raise Gone(code="connect_request_expired", message="This connection request has expired. Start again from WordPress.")
        inst = await self._s.get(PluginInstallation, req.installation_id, with_for_update=lock)
        assert inst is not None
        return req, inst

    # ---- 2. describe (merchant views the consent screen data) -----------------------------------------------
    async def describe(self, request_id: uuid.UUID) -> tuple[AuthorizationRequest, PluginInstallation]:
        async with system_context(self._s, reason="read connect request before it is bound to a merchant"):
            return await self._pending_request(request_id)

    # ---- 3. decide (merchant approves or denies) --------------------------------------------------------------
    async def decide(
        self, *, request_id: uuid.UUID, approve: bool, principal: MerchantPrincipal, store_name: str | None
    ) -> str:
        if not principal.roles & _AUTHORIZE_ROLES:
            raise Forbidden(code="role_required", message="Only an account owner or admin can connect a store.")
        async with system_context(self._s, reason="bind connect request to the approving merchant"):
            req, inst = await self._pending_request(request_id, lock=True)
            now = datetime.now(UTC)
            if not approve:
                req.status, req.decided_at = "denied", now
                InstallationService.apply(inst, Event.CONNECT_DENIED)
                await self._audit_entry("connect.denied", principal.merchant_id, None, "success", principal.user_ref, str(req.id))
                return _with_params(req.redirect_uri, {"error": "access_denied", "state": req.state})

        await tenant_scope(self._s, principal.merchant_id)
        site = self._site(req.site_url)
        store = await StoreService(self._s, self._c.redis).find_or_create_for_approval(
            merchant_id=principal.merchant_id, environment=req.environment, site=site, platform=inst.platform
        )
        if store_name:
            store.display_name = store_name[:200]
        code = generate_token(nbytes=32)
        self._s.add(
            AuthorizationCode(
                request_id=req.id,
                code_hash=hash_secret(code, pepper=self._c.pepper, purpose="auth-code"),
                merchant_id=principal.merchant_id,
                store_id=store.id,
                installation_id=inst.id,
                expires_at=now + timedelta(seconds=self._cfg.auth_code_ttl_s),
            )
        )
        async with system_context(self._s, reason="mark connect request approved"):
            req.status, req.decided_at, req.merchant_id, req.store_id = "approved", now, principal.merchant_id, store.id
            await self._s.flush()
        await self._audit_entry("connect.approved", principal.merchant_id, store.id, "success", principal.user_ref, str(req.id))
        return _with_params(req.redirect_uri, {"code": code, "state": req.state})

    # ---- 4. token exchange (plugin server) --------------------------------------------------------------------
    async def exchange(self, *, code: str, code_verifier: str, installation_uid: uuid.UUID, redirect_uri: str) -> IssuedTokens:
        code_hash = hash_secret(code, pepper=self._c.pepper, purpose="auth-code")
        now = datetime.now(UTC)
        async with system_context(self._s, reason="authorization code exchange (code is the credential)"):
            consumed = await self._s.execute(
                update(AuthorizationCode)
                .where(AuthorizationCode.code_hash == code_hash, AuthorizationCode.consumed_at.is_(None), AuthorizationCode.expires_at > now)
                .values(consumed_at=now)
                .returning(AuthorizationCode.id)
            )
            code_id = consumed.scalar_one_or_none()
            if code_id is None:
                existing = await self._s.scalar(select(AuthorizationCode).where(AuthorizationCode.code_hash == code_hash))
                if existing is None:
                    raise InvalidGrant()
                if existing.consumed_at is not None:
                    # Replay: revoke everything issued from this code (RFC 6749 §4.1.2 guidance).
                    if existing.family_id:
                        await self._revoke_family(existing.family_id, "code_replay", suspend=True)
                    await self._audit_entry("connect.code_replay", existing.merchant_id, existing.store_id, "denied", None, str(existing.id))
                    await self._s.commit()
                    raise Gone(code="authorization_code_used", message="This authorization code was already used.")
                raise InvalidGrant(code="authorization_code_expired", message="The authorization code has expired.")

            auth_code = await self._s.get(AuthorizationCode, code_id)
            assert auth_code is not None
            req = await self._s.get(AuthorizationRequest, auth_code.request_id, with_for_update=True)
            inst = await self._s.get(PluginInstallation, auth_code.installation_id, with_for_update=True)
            assert req is not None and inst is not None
            problems = []
            if inst.installation_uid != installation_uid:
                problems.append("installation_mismatch")
            if redirect_uri != req.redirect_uri:
                problems.append("redirect_uri_mismatch")
            if not verify_pkce(code_verifier, req.code_challenge):
                problems.append("pkce_verification_failed")
            if problems:
                await self._audit_entry("connect.exchange_rejected", auth_code.merchant_id, auth_code.store_id, "denied", None, ",".join(problems))
                await self._s.commit()  # the code stays consumed: a failed attempt burns it
                raise InvalidGrant(details=[{"field": "grant", "issue": p} for p in problems])

            store = await self._s.get(Store, auth_code.store_id, with_for_update=True)
            assert store is not None
            InstallationService.apply(inst, Event.CODE_EXCHANGED)
            inst.merchant_id, inst.store_id = auth_code.merchant_id, store.id
            # A reconnect supersedes earlier credentials for this store.
            for fam_id in (await self._s.scalars(
                select(RefreshTokenFamily.id).where(RefreshTokenFamily.store_id == store.id, RefreshTokenFamily.status == "active")
            )).all():
                await self._revoke_family(fam_id, "superseded_by_reconnect", suspend=False)
            family = RefreshTokenFamily(
                merchant_id=store.merchant_id, store_id=store.id, installation_id=inst.id,
                environment=store.environment, scopes=CONNECTOR_SCOPES, status="active",
            )
            self._s.add(family)
            await self._s.flush()
            webhook_secret = generate_token(nbytes=32)
            store.webhook_secret_enc = self._c.cipher.encrypt(webhook_secret, context=f"stores.webhook_secret|{store.id}")
            await StoreService(self._s, self._c.redis).mark_connected(
                store, installation_id=inst.id, family_id=family.id,
                capabilities={"classic_checkout": inst.supports_classic, "checkout_blocks": inst.supports_blocks, "hpos": bool(inst.hpos_enabled)},
            )
            req.status = "exchanged"
            auth_code.family_id = family.id
            tokens = await self._issue(store, inst, family, webhook_secret=webhook_secret)
            await self._audit_entry("connect.token_issued", store.merchant_id, store.id, "success", f"installation:{inst.installation_uid}", str(family.id))
        return tokens

    # ---- 5. refresh rotation ----------------------------------------------------------------------------------
    async def refresh(self, *, refresh_token: str, installation_uid: uuid.UUID, site_url: str) -> IssuedTokens:
        h = hash_secret(refresh_token, pepper=self._c.pepper, purpose="refresh")
        now = datetime.now(UTC)
        async with system_context(self._s, reason="refresh token rotation (token is the credential)"):
            cred = await self._s.scalar(select(StoreCredential).where(StoreCredential.refresh_token_hash == h).with_for_update())
            if cred is None:
                raise Unauthenticated(code="invalid_grant", message="The refresh token is invalid.")
            family = await self._s.get(RefreshTokenFamily, cred.family_id, with_for_update=True)
            assert family is not None
            if cred.status != "active" or family.status != "active":
                if family.status == "active":
                    await self._revoke_family(family.id, "refresh_token_reuse", suspend=True)
                await self._audit_entry("connect.refresh_reuse", family.merchant_id, family.store_id, "denied", None, str(family.id))
                await self._s.commit()
                raise Unauthenticated(code="refresh_token_reused", message="Credential reuse detected. Reconnect this store.")
            if cred.expires_at <= now:
                raise Unauthenticated(code="invalid_grant", message="The refresh token has expired. Reconnect this store.")
            inst = await self._s.get(PluginInstallation, family.installation_id)
            store = await self._s.get(Store, family.store_id)
            assert inst is not None and store is not None
            if inst.installation_uid != installation_uid:
                raise Unauthenticated(code="invalid_grant", message="The refresh token is invalid.")
            if self._site(site_url).canonical != store.site_url:
                await self._audit_entry("connect.clone_detected", store.merchant_id, store.id, "denied", None, "refresh")
                await self._s.commit()
                raise Forbidden(code="site_mismatch", message="This credential belongs to a different site. Reconnect this site.",
                                details=[{"field": "site_url", "issue": "reauthorization_required"}])
            cred.status, cred.rotated_at = "rotated", now
            await self._s.flush()  # release the one-active-per-family slot before inserting the successor
            family.last_rotated_at = now
            tokens = await self._issue(store, inst, family)
        return tokens

    # ---- 6. revoke / disconnect ------------------------------------------------------------------------------
    async def disconnect_store(self, store: Store, *, reason: str, actor_type: str, actor_id: str) -> None:
        async with system_context(self._s, reason="store disconnect revokes credentials and installation binding"):
            for fam_id in (await self._s.scalars(
                select(RefreshTokenFamily.id).where(RefreshTokenFamily.store_id == store.id, RefreshTokenFamily.status == "active")
            )).all():
                await self._revoke_family(fam_id, reason, suspend=False)
            if store.current_installation_id:
                inst = await self._s.get(PluginInstallation, store.current_installation_id, with_for_update=True)
                if inst is not None and inst.status != "DISCONNECTED":
                    InstallationService.apply(inst, Event.DISCONNECTED)
            await StoreService(self._s, self._c.redis).mark_disconnected(store)
            # Customer trusted sessions die with the store connection, so a later reconnect never revives them.
            sessions_revoked = await SessionService(self._s, pepper=self._c.pepper).revoke_all_for_store(store.id, reason="store_disconnected")
        await self._audit(AuditEntry(actor_type=actor_type, actor_id=actor_id, merchant_id=store.merchant_id, store_id=store.id,  # type: ignore[arg-type]
                                     action="store.disconnect", resource_type="store", resource_id=str(store.id), outcome="success",
                                     metadata={"reason": reason, "customer_sessions_revoked": sessions_revoked}))

    async def revoke_for_principal(self, principal: StorePrincipal) -> None:
        store = await self._s.get(Store, principal.store_id, with_for_update=True)
        if store is None:
            raise NotFound()
        await self.disconnect_store(store, reason="connector_revoke", actor_type="store", actor_id=f"store:{store.id}")

    # ---- internals ------------------------------------------------------------------------------------------
    async def _issue(self, store: Store, inst: PluginInstallation, family: RefreshTokenFamily, *, webhook_secret: str | None = None) -> IssuedTokens:
        now = datetime.now(UTC)
        refresh = generate_token("bscr_")
        refresh_expires = now + timedelta(days=self._cfg.refresh_token_ttl_days)
        self._s.add(StoreCredential(
            family_id=family.id, merchant_id=store.merchant_id, store_id=store.id,
            refresh_token_hash=hash_secret(refresh, pepper=self._c.pepper, purpose="refresh"),
            status="active", issued_at=now, expires_at=refresh_expires,
        ))
        await self._s.flush()
        access, _, _ = self._c.tokens.issue(
            subject=f"store:{store.id}", audience=CONNECTOR_AUDIENCE, ttl_s=self._cfg.access_token_ttl_s, token_type=ACCESS_TOKEN_TYPE,
            claims={
                "store_id": str(store.id), "merchant_id": str(store.merchant_id), "installation_id": str(inst.id),
                "fam": str(family.id), "env": store.environment, "scope": family.scopes, "site": store.site_url,
            },
        )
        return IssuedTokens(access, self._cfg.access_token_ttl_s, refresh, refresh_expires, store.id, store.environment, family.scopes, webhook_secret)

    async def _revoke_family(self, family_id: uuid.UUID, reason: str, *, suspend: bool) -> None:
        now = datetime.now(UTC)
        family = await self._s.get(RefreshTokenFamily, family_id, with_for_update=True)
        if family is None or family.status == "revoked":
            return
        family.status, family.revoked_at, family.revoked_reason = "revoked", now, reason
        await self._s.execute(
            update(StoreCredential).where(StoreCredential.family_id == family_id, StoreCredential.status != "revoked")
            .values(status="revoked", revoked_at=now)
        )
        if suspend:
            inst = await self._s.get(PluginInstallation, family.installation_id, with_for_update=True)
            if inst is not None and inst.status not in ("SUSPENDED", "DISCONNECTED"):
                try:
                    InstallationService.apply(inst, Event.SUSPENDED)
                except AppError:
                    pass
        await self._s.flush()
        try:
            await self._c.redis.set(deny_key(family_id), "1", ex=self._cfg.access_token_ttl_s + 60)
        except Exception:  # noqa: BLE001  store auth fails closed when Redis is unavailable, so this is still safe
            logger.error("could not write revocation deny-list entry", extra={"ctx": {"family": str(family_id)}})

    async def _audit_entry(self, action: str, merchant_id, store_id, outcome: str, actor_id: str | None, resource_id: str | None) -> None:  # type: ignore[no-untyped-def]
        await self._audit(AuditEntry(actor_type="merchant_user" if actor_id and actor_id.startswith(("mock-user", "bigship-user")) else "store",
                                     actor_id=actor_id, merchant_id=merchant_id, store_id=store_id, action=action,
                                     resource_type="connection", resource_id=resource_id, outcome=outcome))  # type: ignore[arg-type]

    async def _audit(self, entry: AuditEntry) -> None:
        await self._auditor.record(entry)
