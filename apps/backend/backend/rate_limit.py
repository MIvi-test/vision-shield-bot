"""Atomic shared sliding-window limits for MAX operations."""

import hashlib
import json
import os
import secrets
from dataclasses import dataclass

from redis import Redis

_SLIDING_WINDOW = """
local now = redis.call('TIME')
local now_ms = now[1] * 1000 + math.floor(now[2] / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms - window)
if redis.call('ZSCORE', KEYS[1], ARGV[3]) then
    return {1, 0}
end
local count = redis.call('ZCARD', KEYS[1])
if count >= limit then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {0, math.max(1, tonumber(oldest[2]) + window - now_ms)}
end
redis.call('ZADD', KEYS[1], now_ms, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return {1, 0}
"""


@dataclass(frozen=True)
class LimitResult:
    allowed: bool
    retry_after_ms: int


class SharedRateLimiter:
    """Use identical source, bot and recipient for publisher and notifier."""

    def __init__(self, client: Redis, *, limit: int, window_ms: int):
        if not 1 <= limit <= 10000 or not 1 <= window_ms <= 86400000:
            raise ValueError("Invalid rate limit")
        self.client = client
        self.limit = limit
        self.window_ms = window_ms

    def check(
        self,
        *,
        direction: str,
        source_id: str,
        bot_id: int,
        subject_id: int,
        operation_id: str | None = None,
    ) -> LimitResult:
        if (
            direction not in {"inbound", "outbound"}
            or not source_id
            or len(source_id) > 128
            or (
                operation_id is not None
                and (direction != "inbound" or not 1 <= len(operation_id) <= 256)
            )
        ):
            raise ValueError("Invalid rate limit identity")
        identity = json.dumps(
            [direction, source_id, bot_id, subject_id], separators=(",", ":")
        )
        key = "vision-shield:rate:v1:" + hashlib.sha256(identity.encode()).hexdigest()
        member = (
            hashlib.sha256(operation_id.encode()).hexdigest()
            if operation_id is not None
            else secrets.token_hex(16)
        )
        result = self.client.eval(
            _SLIDING_WINDOW, 1, key, self.window_ms, self.limit, member
        )
        allowed, retry = result
        return LimitResult(bool(allowed), int(retry))


def configured_outbound_limiter() -> SharedRateLimiter | None:
    """Keep v0 compatible; enforced mode requires a shared Redis service."""
    mode = os.getenv("BACKEND_RATE_LIMIT_MODE", "off")
    if mode == "off":
        return None
    if mode != "enforce":
        raise ValueError("Invalid rate limit mode")
    url = os.environ["BACKEND_REDIS_URL"]
    limit = int(os.getenv("BACKEND_OUTBOUND_LIMIT", "2"))
    window_ms = int(os.getenv("BACKEND_OUTBOUND_WINDOW_MS", "1000"))
    if not 1 <= limit <= 2 or not 1000 <= window_ms <= 86400000:
        raise ValueError("Invalid outbound rate limit")
    return SharedRateLimiter(
        Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5),
        limit=limit,
        window_ms=window_ms,
    )


def configured_inbound_limiter() -> SharedRateLimiter | None:
    mode = os.getenv("BACKEND_RATE_LIMIT_MODE", "off")
    if mode == "off":
        return None
    if mode != "enforce":
        raise ValueError("Invalid rate limit mode")
    limit = int(os.getenv("BACKEND_INBOUND_LIMIT", "10"))
    window_ms = int(os.getenv("BACKEND_INBOUND_WINDOW_MS", "60000"))
    return SharedRateLimiter(
        Redis.from_url(
            os.environ["BACKEND_REDIS_URL"], socket_timeout=5, socket_connect_timeout=5
        ),
        limit=limit,
        window_ms=window_ms,
    )
