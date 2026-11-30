"""Redis client factory. Redis holds caches, rate-limit counters, OTP challenges and short-lived codes only.

It never holds source-of-truth business data (ARCHITECTURE §7).
"""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.config import Settings


def create_redis(settings: Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url.get_secret_value(),
        socket_timeout=settings.redis_socket_timeout_s,
        socket_connect_timeout=settings.redis_socket_timeout_s,
        health_check_interval=30,
        decode_responses=False,
    )


def key(*parts: str) -> str:
    """Namespaced key builder. Callers pass hashed identifiers, never raw phone numbers or tokens."""
    for p in parts:
        if not p or len(p) > 200 or any(c.isspace() for c in p):
            raise ValueError("invalid redis key part")
    return "bsc:" + ":".join(parts)
