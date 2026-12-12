"""Seam-ready cache & sliding-window rate limiter supporting both Redis and in-memory backends."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class CacheBackend(Protocol):
    """Structural Protocol seam allowing transparent swap between Redis and in-memory cache."""

    async def get_json(self, key: str) -> Any | None: ...
    async def get_json_many(self, keys: Sequence[str]) -> dict[str, Any]: ...
    async def set_json(self, key: str, value: Any, ttl_sec: int = 3600) -> None: ...
    async def set_json_many(self, items: Mapping[str, Any], ttl_sec: int = 3600) -> None: ...
    async def delete_prefix(self, prefix: str) -> None: ...
    async def check_rate_limit(self, key: str, max_hits: int, window_sec: int) -> bool: ...
    async def acquire_cooldown(self, key: str, cooldown_sec: int) -> bool: ...
    async def aclose(self) -> None: ...


class MemoryCacheBackend:
    """Fast thread-safe asyncio in-memory cache and rate limiter (zero external dependency fallback/test)."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[float, str]] = {}
        self._hits: dict[str, deque[float]] = {}

    async def get_json(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, raw = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return json.loads(raw)

    async def get_json_many(self, keys: Sequence[str]) -> dict[str, Any]:
        if not keys:
            return {}
        now = time.monotonic()
        out: dict[str, Any] = {}
        for key in dict.fromkeys(keys):
            entry = self._store.get(key)
            if entry is None:
                continue
            expires_at, raw = entry
            if now >= expires_at:
                self._store.pop(key, None)
                continue
            out[key] = json.loads(raw)
        return out

    async def set_json(self, key: str, value: Any, ttl_sec: int = 3600) -> None:
        now = time.monotonic()
        if len(self._store) > 4096:
            self._store = {k: v for k, v in self._store.items() if v[0] > now}
        self._store[key] = (now + ttl_sec, json.dumps(value, ensure_ascii=False))

    async def set_json_many(self, items: Mapping[str, Any], ttl_sec: int = 3600) -> None:
        if not items:
            return
        now = time.monotonic()
        if len(self._store) + len(items) > 4096:
            self._store = {k: v for k, v in self._store.items() if v[0] > now}
        exp = now + ttl_sec
        for key, value in items.items():
            self._store[key] = (exp, json.dumps(value, ensure_ascii=False))

    async def delete_prefix(self, prefix: str) -> None:
        for k in [k for k in self._store if k.startswith(prefix)]:
            self._store.pop(k, None)

    async def check_rate_limit(self, key: str, max_hits: int, window_sec: int) -> bool:
        now = time.monotonic()
        if len(self._hits) > 2048:
            self._hits = {k: dq for k, dq in self._hits.items() if dq and dq[-1] > now - window_sec}
        bucket = self._hits.setdefault(key, deque())
        cutoff = now - window_sec
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_hits:
            return False
        bucket.append(now)
        return True

    async def acquire_cooldown(self, key: str, cooldown_sec: int) -> bool:
        existing = await self.get_json(f"cd:{key}")
        if existing is not None:
            return False
        await self.set_json(f"cd:{key}", True, ttl_sec=cooldown_sec)
        return True

    async def aclose(self) -> None:
        self._store.clear()
        self._hits.clear()


class RedisCacheBackend:
    """Production Redis 7 backend with graceful fallback if Redis experiences transient network faults."""

    def __init__(self, redis_client: Any) -> None:
        self._redis = redis_client
        self._fallback = MemoryCacheBackend()

    async def get_json(self, key: str) -> Any | None:
        try:
            raw = await self._redis.get(f"qp:cache:{key}")
            return json.loads(raw) if raw is not None else None
        except Exception as exc:
            logger.warning("Redis get_json degraded (%s), returning cache miss", exc)
            return None

    async def get_json_many(self, keys: Sequence[str]) -> dict[str, Any]:
        if not keys:
            return {}
        unique_keys = list(dict.fromkeys(keys))
        try:
            raw_list = await self._redis.mget([f"qp:cache:{k}" for k in unique_keys])
            return {
                k: json.loads(raw)
                for k, raw in zip(unique_keys, raw_list, strict=False)
                if raw is not None
            }
        except Exception as exc:
            logger.warning("Redis get_json_many degraded (%s), returning cache miss", exc)
            return {}

    async def set_json(self, key: str, value: Any, ttl_sec: int = 3600) -> None:
        try:
            await self._redis.set(f"qp:cache:{key}", json.dumps(value, ensure_ascii=False), ex=ttl_sec)
        except Exception as exc:
            logger.warning("Redis set_json degraded (%s)", exc)

    async def set_json_many(self, items: Mapping[str, Any], ttl_sec: int = 3600) -> None:
        if not items:
            return
        try:
            pipe = self._redis.pipeline()
            for key, value in items.items():
                pipe.set(f"qp:cache:{key}", json.dumps(value, ensure_ascii=False), ex=ttl_sec)
            await pipe.execute()
        except Exception as exc:
            logger.warning("Redis set_json_many degraded (%s)", exc)

    async def delete_prefix(self, prefix: str) -> None:
        try:
            cursor = 0
            pattern = f"qp:cache:{prefix}*"
            while True:
                cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=200)
                if keys:
                    await self._redis.delete(*keys)
                if cursor == 0:
                    break
        except Exception as exc:
            logger.warning("Redis delete_prefix degraded (%s)", exc)

    async def check_rate_limit(self, key: str, max_hits: int, window_sec: int) -> bool:
        try:
            now_ms = int(time.time() * 1000)
            window_ms = window_sec * 1000
            rk = f"qp:rl:{key}"
            pipe = self._redis.pipeline()
            pipe.zremrangebyscore(rk, 0, now_ms - window_ms)
            pipe.zcard(rk)
            _, current_count = await pipe.execute()
            if int(current_count) >= max_hits:
                return False
            write_pipe = self._redis.pipeline()
            write_pipe.zadd(rk, {f"{now_ms}-{time.monotonic_ns()}": now_ms})
            write_pipe.expire(rk, window_sec + 5)
            await write_pipe.execute()
            return True
        except Exception as exc:
            logger.warning("Redis check_rate_limit degraded (%s), using local limiter", exc)
            return await self._fallback.check_rate_limit(key, max_hits, window_sec)

    async def acquire_cooldown(self, key: str, cooldown_sec: int) -> bool:
        try:
            acquired = await self._redis.set(f"qp:cd:{key}", "1", ex=cooldown_sec, nx=True)
            return bool(acquired)
        except Exception as exc:
            logger.warning("Redis acquire_cooldown degraded (%s), using local cooldown", exc)
            return await self._fallback.acquire_cooldown(key, cooldown_sec)

    async def aclose(self) -> None:
        await self._fallback.aclose()
        try:
            await self._redis.aclose()
        except Exception:
            pass
