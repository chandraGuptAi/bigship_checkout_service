"""Application container and FastAPI dependency providers.

Everything stateful is built once in the lifespan and stored on ``app.state.container``. Tests substitute pieces with
``app.dependency_overrides`` or by building their own :class:`Container`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.database import create_engine, create_session_factory, session_scope
from app.core.encryption import BlindIndexer, EnvelopeCipher, build_key_provider
from app.core.rate_limit import RateLimiter
from app.core.redis import create_redis
from app.core.security import AccessTokenService, build_access_token_service, hash_secret


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    cipher: EnvelopeCipher
    blind_indexer: BlindIndexer
    tokens: AccessTokenService
    identity_provider: Any = None  # merchant.interfaces.IdentityProvider
    login_provider: Any = None  # integrations.bigship_vaas.login.LoginProvider
    artifact_store: Any = None  # plugin_management.artifacts.ArtifactStore
    otp_sender: Any = None  # customer_identity.interfaces.OtpSender, or None when no provider is configured
    address_provider: Any = None  # address_fill.interfaces.AddressProvider
    erp_adapter: Any = None  # integrations.bigship_erp.ErpAdapter (None = disabled)
    rate_limiter: RateLimiter = field(init=False)
    provider_registry: Any = field(init=False)  # address_intelligence.providers.ProviderRegistry

    def __post_init__(self) -> None:
        from app.modules.address_intelligence.providers import build_registry

        self.rate_limiter = RateLimiter(self.redis)
        self.provider_registry = build_registry(self.settings, self.address_provider)

    @property
    def pepper(self) -> bytes:
        return self.settings.token_pepper.get_secret_value().encode()

    @classmethod
    def build(cls, settings: Settings) -> Container:
        from app.integrations.address_provider import build_address_provider
        from app.integrations.bigship_erp import build_erp_adapter
        from app.integrations.bigship_vaas.identity import LocalAwareIdentityProvider, build_identity_provider
        from app.integrations.bigship_vaas.login import build_login_provider
        from app.integrations.otp_provider import build_otp_sender
        from app.modules.plugin_management.artifacts import LocalArtifactStore

        engine = create_engine(settings)
        redis = create_redis(settings)
        return cls(
            settings=settings,
            engine=engine,
            session_factory=create_session_factory(engine),
            redis=redis,
            otp_sender=build_otp_sender(settings, redis),
            address_provider=build_address_provider(settings),
            erp_adapter=build_erp_adapter(settings),
            cipher=EnvelopeCipher(build_key_provider(settings)),
            blind_indexer=BlindIndexer(settings.blind_index_key_map(), settings.active_blind_index_version),
            tokens=build_access_token_service(settings),
            identity_provider=LocalAwareIdentityProvider(build_identity_provider(settings), build_access_token_service(settings)),
            login_provider=build_login_provider(settings),
            artifact_store=LocalArtifactStore(settings.plugin_artifact_dir),
        )

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async for session in session_scope(get_container(request).session_factory):
        yield session


def get_redis(request: Request) -> Redis:
    return get_container(request).redis


def client_ip_hash(request: Request) -> str:
    """Keyed hash of the client IP, used for rate-limit subjects and audit. The raw IP is never stored."""
    ip = request.client.host if request.client else "unknown"
    return hash_secret(ip, pepper=get_container(request).pepper, purpose="client-ip")[:32]


# ``scope="function"``: commit/rollback completes BEFORE the response is sent, so a failed commit can never be
# reported to the connector as success.
SessionDep = Annotated[AsyncSession, Depends(get_session, scope="function")]
ContainerDep = Annotated[Container, Depends(get_container)]
