import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import TypedDict
from unittest.mock import Mock
from uuid import uuid4

import pytest
from backend.rate_limit import SharedRateLimiter, configured_outbound_limiter
from redis import Redis


class Identity(TypedDict):
    direction: str
    source_id: str
    bot_id: int
    subject_id: int


def test_invalid_configuration():
    with pytest.raises(ValueError):
        SharedRateLimiter(Redis(), limit=0, window_ms=1000)
    with pytest.raises(ValueError):
        SharedRateLimiter(Redis(), limit=2, window_ms=0)


def test_outbound_configuration_is_opt_in_and_cannot_weaken_limit(monkeypatch):
    monkeypatch.delenv("BACKEND_RATE_LIMIT_MODE", raising=False)
    assert configured_outbound_limiter() is None
    monkeypatch.setenv("BACKEND_RATE_LIMIT_MODE", "enforce")
    monkeypatch.setenv("BACKEND_REDIS_URL", "redis://127.0.0.1:6379/0")
    limiter = configured_outbound_limiter()
    assert limiter is not None and limiter.limit == 2
    monkeypatch.setenv("BACKEND_OUTBOUND_LIMIT", "3")
    with pytest.raises(ValueError):
        configured_outbound_limiter()
    monkeypatch.setenv("BACKEND_OUTBOUND_LIMIT", "2")
    monkeypatch.setenv("BACKEND_OUTBOUND_WINDOW_MS", "999")
    with pytest.raises(ValueError):
        configured_outbound_limiter()


def test_redis_failure_never_grants_a_permit():
    client = Mock(spec=Redis)
    client.eval.side_effect = ConnectionError("unavailable")
    limiter = SharedRateLimiter(client, limit=2, window_ms=1000)
    with pytest.raises(ConnectionError):
        limiter.check(direction="outbound", source_id="test", bot_id=1, subject_id=10)


@pytest.fixture
def redis_client():
    url = os.getenv("BACKEND_TEST_REDIS_URL")
    if not url:
        pytest.skip("Нужен изолированный BACKEND_TEST_REDIS_URL")
    client = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    try:
        client.ping()
        yield client
    finally:
        client.close()


def test_outgoing_limit_is_shared_and_isolated(redis_client):
    source = uuid4().hex
    publisher = SharedRateLimiter(redis_client, limit=2, window_ms=1000)
    notifier = SharedRateLimiter(redis_client, limit=2, window_ms=1000)
    key: Identity = {
        "direction": "outbound",
        "source_id": source,
        "bot_id": 1,
        "subject_id": 10,
    }
    assert publisher.check(**key).allowed
    assert notifier.check(**key).allowed
    result = publisher.check(**key)
    assert not result.allowed and 1 <= result.retry_after_ms <= 1000
    assert publisher.check(
        direction="outbound", source_id=source, bot_id=1, subject_id=11
    ).allowed
    assert publisher.check(
        direction="inbound", source_id=source, bot_id=1, subject_id=10
    ).allowed


def test_inbound_event_replay_does_not_spend_twice(redis_client):
    limiter = SharedRateLimiter(redis_client, limit=2, window_ms=60000)
    identity = {
        "direction": "inbound",
        "source_id": uuid4().hex,
        "bot_id": 1,
        "subject_id": 10,
    }
    assert limiter.check(**identity, operation_id="message-one").allowed
    assert limiter.check(**identity, operation_id="message-one").allowed
    assert limiter.check(**identity, operation_id="message-two").allowed
    assert not limiter.check(**identity, operation_id="message-three").allowed


def test_concurrent_checks_do_not_exceed_budget(redis_client):
    source = uuid4().hex
    limiter = SharedRateLimiter(redis_client, limit=2, window_ms=60000)
    barrier = Barrier(8)

    def check(_):
        barrier.wait(timeout=5)
        return limiter.check(
            direction="outbound", source_id=source, bot_id=1, subject_id=10
        ).allowed

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(check, range(8)))
    assert sum(results) == 2


def test_window_expires_without_extending_on_rejection(redis_client):
    limiter = SharedRateLimiter(redis_client, limit=1, window_ms=100)
    key: Identity = {
        "direction": "inbound",
        "source_id": uuid4().hex,
        "bot_id": 1,
        "subject_id": 10,
    }
    assert limiter.check(**key).allowed
    assert not limiter.check(**key).allowed
    time.sleep(0.15)
    assert limiter.check(**key).allowed
