"""``Cache`` over Redis, or in memory when REDIS_URL is unset.

Nothing here may fail a turn: every error is a miss, or a write that did not
happen. Values are JSON text, so a value that would not survive Redis fails
the same way in memory.
"""

import json
import time
from collections.abc import Callable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from petra_agent.log import get_logger
from petra_agent.ports import Cache, JsonValue

log = get_logger(__name__)


class RedisCache(Cache):
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def get(self, key: str) -> JsonValue:
        try:
            raw = await self._redis.get(key)
        except (RedisError, OSError) as error:
            log.warning("cache read failed; treating as a miss", error=type(error).__name__)
            return None
        if raw is None:
            return None
        try:
            value: JsonValue = json.loads(raw)
        except ValueError:
            return None
        return value

    async def set(self, key: str, value: JsonValue, ttl_s: int) -> bool:
        try:
            await self._redis.set(key, json.dumps(value), ex=ttl_s)
        except (RedisError, OSError) as error:
            log.warning("cache write failed", error=type(error).__name__)
            return False
        return True


class MemoryCache(Cache):
    """Per process, lost on restart: what REDIS_URL being unset means (Settings warns)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> JsonValue:
        entry = self._entries.get(key)
        if entry is None or entry[1] <= self._clock():
            self._entries.pop(key, None)
            return None
        value: JsonValue = json.loads(entry[0])
        return value

    async def set(self, key: str, value: JsonValue, ttl_s: int) -> bool:
        self._entries[key] = (json.dumps(value), self._clock() + ttl_s)
        return True
