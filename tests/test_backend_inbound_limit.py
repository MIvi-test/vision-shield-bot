import os
from unittest.mock import Mock
from uuid import uuid4

import pytest
from backend.database import InboxEvent, Submission
from backend.inbox import InboxStore, ReceivedMessage
from backend.rate_limit import SharedRateLimiter
from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import campaign_id as campaign_id


def message(mid, *, sender=2001, photo=False):
    return ReceivedMessage(mid, 2001, "/start", photo, "reply", sender_id=sender)


def test_redis_failure_rolls_back_inbox_and_cursor(db_engine, campaign_id):
    limiter = Mock()
    limiter.check.side_effect = ConnectionError()
    store = InboxStore(
        db_engine, uuid4().hex, 1001, campaign_id=campaign_id, inbound_limiter=limiter
    )
    store.marker()
    with pytest.raises(ConnectionError):
        store.save_batch(0, 1, [message("one")])
    assert store.marker() == 0
    with Session(db_engine) as session:
        assert session.scalars(select(InboxEvent)).first() is None


def test_replay_after_database_rollback_and_inbound_throttle(db_engine, campaign_id):
    url = os.getenv("BACKEND_TEST_REDIS_URL")
    if not url:
        pytest.skip("Нужен изолированный BACKEND_TEST_REDIS_URL")
    client = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    limiter = SharedRateLimiter(client, limit=2, window_ms=60000)
    store = InboxStore(
        db_engine, uuid4().hex, 1001, campaign_id=campaign_id, inbound_limiter=limiter
    )
    try:
        store.marker()
        with pytest.raises(ValueError):
            store.save_batch(0, 1, [message("one"), message("invalid", sender=None)])
        assert store.marker() == 0
        store.save_batch(
            0, 1, [message("one"), message("two"), message("three", photo=True)]
        )
        with Session(db_engine) as session:
            events = {
                event.message_id: event
                for event in session.scalars(select(InboxEvent)).all()
            }
            assert len(events) == 3
            reply = events["three"].reply_text
            assert reply is not None and "Слишком много" in reply
            assert session.scalars(select(Submission)).first() is None
        store.save_batch(1, 2, [message("one")])
        with Session(db_engine) as session:
            assert len(session.scalars(select(InboxEvent)).all()) == 3
    finally:
        client.close()
