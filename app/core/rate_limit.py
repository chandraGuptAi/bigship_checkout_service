"""Atomic fixed-window rate limiter on Redis.

Each key's counter and expiry are set in a single Lua script, so concurrent requests cannot race past the
limit or leave a counter without a TTL.
"""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

from app.core.exceptions import RateLimited
from app.core.redis import key as redis_key

_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
  ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    count: int
    limit: int
    retry_after_s: int


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._script = redis.register_script(_SCRIPT)

    async def hit(self, name: str, subject: str, *, limit: int, window_s: int) -> RateLimitResult:
        """``subject`` must already be non-identifying (a hash or opaque id)."""
        if limit < 1 or window_s < 1:
            raise ValueError("limit and window must be positive")
        count, ttl_ms = await self._script(keys=[redis_key("rl", name, subject)], args=[window_s * 1000])
        count, ttl_ms = int(count), int(ttl_ms)
        return RateLimitResult(count <= limit, count, limit, max(1, -(-ttl_ms // 1000)))

    async def enforce(self, name: str, subject: str, *, limit: int, window_s: int) -> RateLimitResult:
        result = await self.hit(name, subject, limit=limit, window_s=window_s)
        if not result.allowed:
            raise RateLimited(result.retry_after_s)
        return result
