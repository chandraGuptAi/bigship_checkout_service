"""Redis cache keys for computed store access.

Keys include the store's ``config_version``. Every change that can alter access (subscription event, assignment,
configuration, lifecycle transition) bumps that version in the same database transaction. A reader therefore
never sees a cached value from before a committed change, and there is no invalidate-before-commit race. Old keys
expire through their TTL, and :func:`invalidate` is only a best-effort cleanup.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.redis import key as rkey

logger = logging.getLogger("app.entitlement.cache")


def access_key(store_id: uuid.UUID, config_version: int) -> str:
    return rkey("access", str(store_id), str(config_version))


async def invalidate(redis: Redis, store_ids: Iterable[uuid.UUID]) -> None:
    ids = list(store_ids)
    if not ids:
        return
    try:
        for sid in ids:
            async for k in redis.scan_iter(match=rkey("access", str(sid), "*"), count=50):
                await redis.delete(k)
    except RedisError:
        logger.warning("entitlement cache cleanup failed", extra={"ctx": {"stores": len(ids)}})
