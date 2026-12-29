import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import AsyncMock, Mock

import pytest
from backend.database import AuditEvent, MediaOperation, PublicationOperation
from backend.moderation import decide_submission
from backend.publication import (
    AttachmentNotReady,
    PublicationRecipient,
    claim_publication,
    deliver_publication,
    finish_publication,
)
from backend.rate_limit import LimitResult, SharedRateLimiter
from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_moderation import prepare_review
from test_backend_submissions import campaign_id as campaign_id


def prepare_publication(db_engine, campaign_id):
    submission, moderator, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission,
        moderator_id=moderator,
        version=version,
        decision="approve",
    )
    with Session(db_engine) as session:
        return session.scalars(select(PublicationOperation.id)).one()


def test_unknown_or_interrupted_publication_never_automatically_retried(
    db_engine, campaign_id
):
    operation_id = prepare_publication(db_engine, campaign_id)
    attempt = claim_publication(db_engine, operation_id)
    assert attempt is not None and attempt.sanitized_key.endswith(".jpg")
    assert claim_publication(db_engine, operation_id) is None
    finish_publication(db_engine, operation_id, message_id=None)
    assert claim_publication(db_engine, operation_id) is None
    with Session(db_engine) as session:
        operation = session.get(PublicationOperation, operation_id)
        assert operation is not None and operation.state == "publication_unknown"
        assert operation.message_id is None
        history = session.scalars(
            select(AuditEvent.reason_code)
            .where(AuditEvent.submission_id == operation.submission_id)
            .order_by(AuditEvent.sequence)
        ).all()
        assert history[-2:] == ["PUBLICATION_STARTED", "PUBLICATION_UNKNOWN"]


def test_confirmed_message_id_is_recorded_once(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    assert claim_publication(db_engine, operation_id) is not None
    with pytest.raises(ValueError):
        finish_publication(db_engine, operation_id, message_id=" ")
    finish_publication(db_engine, operation_id, message_id="message-1")
    with pytest.raises(ValueError):
        finish_publication(db_engine, operation_id, message_id="message-2")
    with Session(db_engine) as session:
        operation = session.get(PublicationOperation, operation_id)
        assert operation is not None and operation.state == "sent"
        assert operation.message_id == "message-1"


@pytest.mark.parametrize("eventual_success", [True, False])
def test_attachment_readiness_reuses_upload_and_counts_each_send(
    db_engine, campaign_id, eventual_success
):
    operation_id = prepare_publication(db_engine, campaign_id)
    prepared = object()
    prepare = AsyncMock(return_value=prepared)
    send = AsyncMock(
        side_effect=[
            AttachmentNotReady(),
            AttachmentNotReady(),
            "message-1" if eventual_success else AttachmentNotReady(),
        ]
    )
    limiter = Mock()
    limiter.check.return_value = LimitResult(True, 0)
    recipient = PublicationRecipient("delivery-test", 1001, 2001)
    kwargs = {"prepare": prepare, "limiter": limiter, "recipient": recipient}
    expected = "sent" if eventual_success else "preparation_failed"
    assert (
        asyncio.run(deliver_publication(db_engine, operation_id, send, **kwargs))
        == expected
    )
    assert (
        asyncio.run(deliver_publication(db_engine, operation_id, send, **kwargs))
        == "not_claimed"
    )
    prepare.assert_awaited_once()
    assert [call.args for call in send.await_args_list] == [(prepared,)] * 3
    assert limiter.check.call_count == 3
    with Session(db_engine) as session:
        assert session.get_one(PublicationOperation, operation_id).state == expected


def test_invalid_metadata_fails_only_the_publication(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    with Session(db_engine) as session, session.begin():
        operation = session.get_one(PublicationOperation, operation_id)
        media = session.get_one(MediaOperation, operation.media_operation_id)
        media.sanitized_sha256 = "bad-digest"
    prepare, send = AsyncMock(), AsyncMock()
    assert (
        asyncio.run(deliver_publication(db_engine, operation_id, send, prepare=prepare))
        == "not_claimed"
    )
    prepare.assert_not_awaited()
    send.assert_not_awaited()
    with Session(db_engine) as session:
        operation = session.get_one(PublicationOperation, operation_id)
        assert operation.state == "preparation_failed"
        assert (
            session.scalar(
                select(AuditEvent.reason_code)
                .where(AuditEvent.submission_id == operation.submission_id)
                .order_by(AuditEvent.sequence.desc())
                .limit(1)
            )
            == "PUBLICATION_PREPARATION_FAILED"
        )


def test_concurrent_claim_has_one_winner(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    barrier = Barrier(2)

    def claim(_):
        barrier.wait(timeout=5)
        return claim_publication(db_engine, operation_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(claim, range(2)))
    assert sum(attempt is not None for attempt in attempts) == 1


@pytest.mark.parametrize("external_effect", [False, True])
def test_timeout_never_causes_second_publication(
    db_engine, campaign_id, external_effect
):
    operation_id = prepare_publication(db_engine, campaign_id)
    attempts, effects = [], []

    async def timeout_after_possible_effect(attempt):
        attempts.append(attempt.operation_id)
        if external_effect:
            effects.append("post")
        raise TimeoutError("synthetic timeout")

    assert (
        asyncio.run(
            deliver_publication(db_engine, operation_id, timeout_after_possible_effect)
        )
        == "publication_unknown"
    )
    assert (
        asyncio.run(
            deliver_publication(db_engine, operation_id, timeout_after_possible_effect)
        )
        == "not_claimed"
    )
    assert attempts == [operation_id]
    assert len(effects) == int(external_effect)


def test_rate_limit_failure_and_denial_leave_publication_pending(
    db_engine, campaign_id
):
    operation_id = prepare_publication(db_engine, campaign_id)
    limiter, send = Mock(), AsyncMock(return_value="message-1")
    recipient = PublicationRecipient("delivery-test", 1001, 2001)
    limiter.check.side_effect = [ConnectionError(), LimitResult(False, 100)]
    with pytest.raises(ConnectionError):
        asyncio.run(
            deliver_publication(
                db_engine, operation_id, send, limiter=limiter, recipient=recipient
            )
        )
    assert (
        asyncio.run(
            deliver_publication(
                db_engine, operation_id, send, limiter=limiter, recipient=recipient
            )
        )
        == "rate_limited"
    )
    send.assert_not_awaited()
    with Session(db_engine) as session:
        operation = session.get(PublicationOperation, operation_id)
        assert operation is not None and operation.state == "pending"


def test_rate_limited_publication_can_be_sent_once_after_retry(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    limiter, send = Mock(), AsyncMock(return_value="message-1")
    recipient = PublicationRecipient("delivery-test", 1001, 2001)
    limiter.check.side_effect = [LimitResult(False, 10), LimitResult(True, 0)]

    def deliver():
        return asyncio.run(
            deliver_publication(
                db_engine, operation_id, send, limiter=limiter, recipient=recipient
            )
        )

    assert deliver() == "rate_limited"
    assert deliver() == "sent"
    assert deliver() == "not_claimed"
    assert limiter.check.call_count == 2
    send.assert_awaited_once()
    with Session(db_engine) as session:
        operation = session.get(PublicationOperation, operation_id)
        assert operation is not None and operation.state == "sent"
        assert operation.message_id == "message-1"


def test_publication_requires_limiter_and_recipient_together(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    send = AsyncMock()
    with pytest.raises(ValueError):
        asyncio.run(deliver_publication(db_engine, operation_id, send, limiter=Mock()))
    with pytest.raises(ValueError):
        asyncio.run(
            deliver_publication(
                db_engine,
                operation_id,
                send,
                recipient=PublicationRecipient("delivery-test", 1001, 2001),
            )
        )
    send.assert_not_awaited()


def test_publisher_and_notifier_share_redis_budget(db_engine, campaign_id):
    url = os.getenv("BACKEND_TEST_REDIS_URL")
    if not url:
        pytest.skip("Нужен изолированный BACKEND_TEST_REDIS_URL")
    operation_id = prepare_publication(db_engine, campaign_id)
    client = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    recipient = PublicationRecipient(str(operation_id), 1001, 2001)
    notifier_limiter = SharedRateLimiter(client, limit=1, window_ms=1000)
    publisher_limiter = SharedRateLimiter(client, limit=1, window_ms=1000)
    send = AsyncMock(return_value="message-1")
    try:
        assert notifier_limiter.check(
            direction="outbound",
            source_id=recipient.source_id,
            bot_id=recipient.bot_id,
            subject_id=recipient.subject_id,
        ).allowed
        assert (
            asyncio.run(
                deliver_publication(
                    db_engine,
                    operation_id,
                    send,
                    limiter=publisher_limiter,
                    recipient=recipient,
                )
            )
            == "rate_limited"
        )
        send.assert_not_awaited()
        with Session(db_engine) as session:
            operation = session.get(PublicationOperation, operation_id)
            assert operation is not None and operation.state == "pending"
    finally:
        client.close()
