import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4, uuid5

import pytest
from backend.database import (
    AuditEvent,
    DecisionNotification,
    MediaOperation,
    MediaOutbox,
    PublicationOperation,
    Submission,
)
from backend.decision_delivery import deliver_decision, pending_decisions
from backend.fetcher import FetchError
from backend.media_intake import register_quarantined
from backend.media_recovery import recover_media
from backend.media_results import apply_result
from backend.moderation import decide_submission
from backend.publication import (
    claim_publication,
    deliver_publication,
    recover_publications,
)
from backend.quarantine import eligible_submissions, quarantine_submission
from backend.rate_limit import LimitResult
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_media_results import result_fixture
from test_backend_moderation import prepare_review
from test_backend_publication import prepare_publication
from test_backend_submissions import campaign_id as campaign_id
from test_backend_submissions import receive, store_for


def test_preparation_failure_is_bounded_and_never_marks_send_unknown(
    db_engine, campaign_id
):
    operation_id = prepare_publication(db_engine, campaign_id)
    prepare, send = AsyncMock(side_effect=TimeoutError()), AsyncMock()
    for number in range(1, 4):
        assert (
            asyncio.run(
                deliver_publication(db_engine, operation_id, send, prepare=prepare)
            )
            == "preparation_failed"
        )
        with Session(db_engine) as session, session.begin():
            operation = session.execute(
                select(PublicationOperation).where(
                    PublicationOperation.id == operation_id
                )
            ).scalar_one()
            assert operation.preparation_attempts == number
            assert operation.state == (
                "pending" if number < 3 else "preparation_failed"
            )
            assert operation.message_id is None
            operation.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (
        asyncio.run(deliver_publication(db_engine, operation_id, send, prepare=prepare))
        == "not_claimed"
    )
    send.assert_not_awaited()
    assert prepare.await_count == 3


def test_orphan_sending_becomes_unknown_but_live_sender_is_not_recovered(
    db_engine, campaign_id
):
    operation_id = prepare_publication(db_engine, campaign_id)

    async def send(attempt):
        assert (
            await asyncio.to_thread(
                recover_publications, db_engine, source_id="domain", bot_id=1001
            )
            == 0
        )
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(deliver_publication(db_engine, operation_id, send))
    assert recover_publications(db_engine, source_id="other", bot_id=1001) == 0
    assert recover_publications(db_engine, source_id="domain", bot_id=1001) == 1
    assert claim_publication(db_engine, operation_id) is None
    assert recover_publications(db_engine, source_id="domain", bot_id=1001) == 0


@pytest.mark.parametrize(
    "code,count", [("FILE_TOO_LARGE", 1), ("ATTACHMENT_UNAVAILABLE", 3)]
)
def test_fetch_failure_finishes_once_with_reason_and_notification(
    db_engine, campaign_id, monkeypatch, code, count
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    download = AsyncMock(side_effect=FetchError(code))
    monkeypatch.setattr("backend.quarantine.download_submission_attachment", download)
    for number in range(count):
        with pytest.raises(FetchError):
            asyncio.run(
                quarantine_submission(
                    db_engine,
                    AsyncMock(),
                    Mock(),
                    submission_id=submission_id,
                    source_id="domain",
                    bot_id=1001,
                    allowed_hosts=frozenset(),
                )
            )
        assert eligible_submissions(db_engine, source_id="domain", bot_id=1001) == []
        if number + 1 < count:
            with Session(db_engine) as session, session.begin():
                session.execute(
                    select(Submission).where(Submission.id == submission_id)
                ).scalar_one().next_fetch_at = datetime.now(UTC) - timedelta(seconds=1)
    with Session(db_engine) as session:
        submission = session.execute(
            select(Submission).where(Submission.id == submission_id)
        ).scalar_one()
        assert submission.status == "rejected" and submission.fetch_attempts == count
        notification = session.scalars(select(DecisionNotification)).one()
        assert notification.reason_code == (
            code if count == 1 else "FETCH_RETRIES_EXHAUSTED"
        )
        notification_id = notification.id
    bot, limiter = AsyncMock(), Mock()
    limiter.check.return_value = LimitResult(True, 0)
    assert (
        asyncio.run(
            deliver_decision(
                bot,
                db_engine,
                limiter,
                notification_id,
                source_id="domain",
                bot_id=1001,
            )
        )
        == "sent"
    )
    assert "модератором" not in bot.send_message.await_args.kwargs["text"]
    assert download.await_count == count


def test_media_operator_recovery_uses_new_identity_and_old_result_cannot_apply(
    db_engine, campaign_id
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    operation_id = uuid4()
    register_quarantined(
        db_engine,
        submission_id=submission_id,
        operation_id=operation_id,
        sha256="b" * 64,
        size_bytes=123,
    )
    with Session(db_engine) as session, session.begin():
        submission = session.execute(
            select(Submission).where(Submission.id == submission_id)
        ).scalar_one()
        version = submission.version
        outbox = session.scalars(select(MediaOutbox)).one()
        outbox.published_at = datetime.now(UTC)
        old = json.loads(json.dumps(outbox.event))
    with pytest.raises(ValueError):
        recover_media(
            db_engine, operation_id, version=version + 1, action="mark-exhausted"
        )
    assert (
        recover_media(db_engine, operation_id, version=version, action="mark-exhausted")
        == operation_id
    )
    new_id = recover_media(db_engine, operation_id, version=version + 1, action="retry")
    assert new_id != operation_id
    with Session(db_engine) as session:
        new = session.execute(
            select(MediaOperation).where(MediaOperation.id == new_id)
        ).scalar_one()
        old_operation = session.execute(
            select(MediaOperation).where(MediaOperation.id == operation_id)
        ).scalar_one()
        assert new.target_key != old_operation.target_key
        assert (
            session.execute(select(Submission).where(Submission.id == submission_id))
            .scalar_one()
            .status
            == "validating"
        )
        event = result_fixture()
        event.update(
            operation_id=str(operation_id),
            submission_id=str(submission_id),
            correlation_id=str(submission_id),
            causation_id=old["event_id"],
            event_id=str(uuid5(operation_id, "media-worker.result")),
        )
        event["payload"]["asset_id"] = old["payload"]["asset_id"]
    assert apply_result(db_engine, event) == "stale"
    with pytest.raises(ValueError):
        recover_media(db_engine, operation_id, version=version + 2, action="retry")


def test_other_rejection_requires_private_comment_and_does_not_notify_comment(
    db_engine, campaign_id
):
    submission_id, moderator, version = prepare_review(db_engine, campaign_id)

    def decide(comment):
        return decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator,
            version=version,
            decision="reject",
            reason="MODERATOR_REJECTED_OTHER",
            internal_comment=comment,
        )

    for comment in (None, " ", "x" * 1001):
        with pytest.raises(ValueError):
            decide(comment)
    decide("  Синтетическое внутреннее пояснение  ")
    with Session(db_engine) as session:
        audit = session.scalars(
            select(AuditEvent).where(AuditEvent.actor == "moderator")
        ).one()
        assert audit.internal_comment == "Синтетическое внутреннее пояснение"
        notification = session.scalars(select(DecisionNotification)).one()
        assert notification.reason_code == "MODERATOR_REJECTED_OTHER"


def test_deferred_decision_uses_persisted_retry_after(db_engine, campaign_id):
    submission_id, moderator, version = prepare_review(db_engine, campaign_id)
    decide_submission(
        db_engine,
        submission_id=submission_id,
        moderator_id=moderator,
        version=version,
        decision="approve",
    )
    first = pending_decisions(db_engine, source_id="domain", bot_id=1001)[0]
    bot, limiter = AsyncMock(), Mock()
    limiter.check.return_value = LimitResult(False, 60_000)
    assert (
        asyncio.run(
            deliver_decision(
                bot, db_engine, limiter, first, source_id="domain", bot_id=1001
            )
        )
        == "rate_limited"
    )
    with Session(db_engine) as session:
        row = session.execute(
            select(DecisionNotification).where(DecisionNotification.id == first)
        ).scalar_one()
        assert row.next_attempt_at is not None
        assert row.next_attempt_at > datetime.now(UTC) + timedelta(seconds=55)
    assert pending_decisions(db_engine, source_id="domain", bot_id=1001) == []
    bot.send_message.assert_not_awaited()


def test_bot_disables_transport_and_after_upload_retries(monkeypatch):
    import secrets

    from backend.polling import create_bot

    monkeypatch.setenv("MAX_MODE", "mock")
    monkeypatch.setenv("MAX_EMULATOR_TOKEN", secrets.token_urlsafe(24))
    bot = create_bot()
    assert bot.after_upload_attempts == 1
    assert bot.after_upload_retry_delay == 0
    assert bot.default_connection.max_retries == 0
