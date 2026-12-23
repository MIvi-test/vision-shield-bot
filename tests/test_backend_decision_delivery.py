import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from backend.database import DecisionNotification
from backend.decision_delivery import deliver_decision, pending_decisions
from backend.moderation import decide_submission
from backend.rate_limit import LimitResult
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_moderation import prepare_review
from test_backend_submissions import campaign_id as campaign_id


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "decision,reason,word",
    [
        ("approve", None, "одобрена"),
        ("reject", "MODERATOR_REJECTED_OTHER", "отклонена"),
    ],
)
async def test_moderation_creates_one_decision_notification(
    db_engine, campaign_id, decision, reason, word
):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission_id,
        moderator_id=moderator_id,
        version=version,
        decision=decision,
        reason=reason,
        internal_comment="Синтетическое пояснение" if reason else None,
    )
    with Session(db_engine) as session:
        notification = session.scalars(select(DecisionNotification)).one()
        notification_id = notification.id
        assert notification.state == "pending"
    assert pending_decisions(db_engine, source_id="domain", bot_id=1001) == [
        notification_id
    ]
    assert pending_decisions(db_engine, source_id="other", bot_id=1001) == []
    bot, limiter = AsyncMock(), Mock()
    limiter.check.side_effect = [LimitResult(False, 100), LimitResult(True, 0)]
    assert (
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
        == "rate_limited"
    )
    bot.send_message.assert_not_awaited()
    assert pending_decisions(db_engine, source_id="domain", bot_id=1001) == []
    with Session(db_engine) as session, session.begin():
        notification = session.execute(
            select(DecisionNotification).where(
                DecisionNotification.id == notification_id
            )
        ).scalar_one()
        notification.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
        == "sent"
    )
    assert (
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
        == "not_claimed"
    )
    bot.send_message.assert_awaited_once()
    assert word in bot.send_message.await_args.kwargs["text"]
    with Session(db_engine) as session:
        notification = session.get(DecisionNotification, notification_id)
        assert notification is not None and notification.state == "sent"


@pytest.mark.anyio
async def test_uncertain_decision_send_is_not_repeated(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission_id,
        moderator_id=moderator_id,
        version=version,
        decision="approve",
    )
    notification_id = pending_decisions(db_engine, source_id="domain", bot_id=1001)[0]
    bot, limiter = AsyncMock(), Mock()
    bot.send_message.side_effect = TimeoutError()
    limiter.check.return_value = LimitResult(True, 0)
    assert (
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
        == "unknown"
    )
    assert (
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
        == "not_claimed"
    )
    bot.send_message.assert_awaited_once()
    with Session(db_engine) as session:
        notification = session.get(DecisionNotification, notification_id)
        assert notification is not None and notification.state == "unknown"


@pytest.mark.anyio
async def test_concurrent_notifiers_send_at_most_once(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission_id,
        moderator_id=moderator_id,
        version=version,
        decision="approve",
    )
    notification_id = pending_decisions(db_engine, source_id="domain", bot_id=1001)[0]
    bot, limiter = AsyncMock(), Mock()
    limiter.check.return_value = LimitResult(True, 0)
    results = await asyncio.gather(
        *(
            deliver_decision(
                bot,
                db_engine,
                limiter,
                notification_id,
                source_id="domain",
                bot_id=1001,
            )
            for _ in range(2)
        )
    )
    assert sorted(results) == ["not_claimed", "sent"]
    bot.send_message.assert_awaited_once()


@pytest.mark.anyio
async def test_failed_redis_does_not_claim_decision(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission_id,
        moderator_id=moderator_id,
        version=version,
        decision="approve",
    )
    notification_id = pending_decisions(db_engine, source_id="domain", bot_id=1001)[0]
    bot, limiter = AsyncMock(), Mock()
    limiter.check.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        await deliver_decision(
            bot, db_engine, limiter, notification_id, source_id="domain", bot_id=1001
        )
    bot.send_message.assert_not_awaited()
    with Session(db_engine) as session:
        notification = session.get(DecisionNotification, notification_id)
        assert notification is not None and notification.state == "pending"
