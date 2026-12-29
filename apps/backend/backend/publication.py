"""Persist publication attempts conservatively around the external call."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from backend.database import (
    AuditEvent,
    MediaOperation,
    PublicationOperation,
    Submission,
)
from backend.preview import MAX_PREVIEW_BYTES
from backend.rate_limit import SharedRateLimiter


@dataclass(frozen=True)
class PublicationAttempt:
    operation_id: UUID
    submission_id: UUID
    sanitized_key: str
    sanitized_sha256: str
    sanitized_size: int


@dataclass(frozen=True)
class PublicationRecipient:
    source_id: str
    bot_id: int
    subject_id: int


class AttachmentNotReady(Exception):
    """MAX explicitly rejected the post before creating it."""


def record_publication_event(
    session: Session, submission: Submission, reason: str
) -> None:
    now = datetime.now(UTC)
    submission.version += 1
    submission.updated_at = now
    session.add(
        AuditEvent(
            id=uuid4(),
            submission_id=submission.id,
            sequence=submission.version,
            source_inbox_event_id=submission.source_inbox_event_id,
            occurred_at=now,
            from_status=submission.status,
            to_status=submission.status,
            reason_code=reason,
            actor="system",
            actor_id=None,
        )
    )


def publication_pending(engine, operation_id: UUID) -> bool:
    """Avoid consuming a permit for a known completed or uncertain operation."""
    with Session(engine) as session:
        return (
            session.scalar(
                select(PublicationOperation.id).where(
                    PublicationOperation.id == operation_id,
                    PublicationOperation.state == "pending",
                    or_(
                        PublicationOperation.next_attempt_at.is_(None),
                        PublicationOperation.next_attempt_at <= datetime.now(UTC),
                    ),
                )
            )
            is not None
        )


def claim_publication(
    engine, operation_id: UUID, *, claim: bool = True
) -> PublicationAttempt | None:
    """Commit sending before returning; an interrupted attempt must not be retried."""
    with Session(engine) as session, session.begin():
        operation = session.execute(
            select(PublicationOperation)
            .where(PublicationOperation.id == operation_id)
            .with_for_update()
        ).scalar_one_or_none()
        if (
            operation is None
            or operation.state != "pending"
            or (
                operation.next_attempt_at is not None
                and operation.next_attempt_at > datetime.now(UTC)
            )
        ):
            return None
        submission = session.execute(
            select(Submission)
            .where(Submission.id == operation.submission_id)
            .with_for_update()
        ).scalar_one()
        media = session.get(MediaOperation, operation.media_operation_id)
        if (
            submission.status != "approved"
            or media is None
            or media.submission_id != submission.id
            or media.state != "completed"
            or media.sanitized_sha256 is None
            or re.fullmatch(r"[0-9a-f]{64}", media.sanitized_sha256) is None
            or media.sanitized_size is None
            or not 1 <= media.sanitized_size <= MAX_PREVIEW_BYTES
        ):
            mark_preparation_failed(session, operation, submission)
            return None
        if claim:
            operation.state = "sending"
            record_publication_event(session, submission, "PUBLICATION_STARTED")
        return PublicationAttempt(
            operation.id,
            submission.id,
            media.target_key,
            media.sanitized_sha256,
            media.sanitized_size,
        )


def finish_publication(engine, operation_id: UUID, *, message_id: str | None) -> None:
    """None marks an uncertain outcome; only a nonempty MAX ID confirms success."""
    if message_id is not None and (not message_id.strip() or len(message_id) > 256):
        raise ValueError("Invalid MAX message ID")
    with Session(engine) as session, session.begin():
        operation = session.execute(
            select(PublicationOperation)
            .where(PublicationOperation.id == operation_id)
            .with_for_update()
        ).scalar_one()
        if operation.state != "sending":
            raise ValueError("Publication attempt is not sending")
        submission = session.execute(
            select(Submission)
            .where(Submission.id == operation.submission_id)
            .with_for_update()
        ).scalar_one()
        operation.state = "sent" if message_id is not None else "publication_unknown"
        operation.message_id = message_id
        record_publication_event(
            session,
            submission,
            "PUBLICATION_SENT" if message_id is not None else "PUBLICATION_UNKNOWN",
        )


async def _deliver_publication(
    engine,
    operation_id: UUID,
    send: Callable[[PublicationAttempt], Awaitable[str]],
    *,
    limiter: SharedRateLimiter | None = None,
    recipient: PublicationRecipient | None = None,
    prepare: Callable | None = None,
) -> str:
    """One external call per claimed operation, including ambiguous failures."""
    if (limiter is None) != (recipient is None):
        raise ValueError("Publication limiter and recipient must be supplied together")
    prepared = None
    if prepare is not None:
        attempt = await asyncio.to_thread(
            claim_publication, engine, operation_id, claim=False
        )
        if attempt is None:
            return "not_claimed"
        try:
            prepared = await prepare(attempt)
        except Exception:
            await asyncio.to_thread(defer_preparation, engine, operation_id)
            return "preparation_failed"
    while True:
        result = await _send_publication(
            engine,
            operation_id,
            send,
            prepared,
            limiter,
            recipient,
            has_prepared=prepare is not None,
        )
        if result != "attachment_not_ready":
            return result
        await asyncio.sleep(1)


async def _send_publication(
    engine, operation_id, send, prepared, limiter, recipient, *, has_prepared: bool
) -> str:
    if limiter is not None and recipient is not None:
        if not await asyncio.to_thread(publication_pending, engine, operation_id):
            return "not_claimed"
        permission = await asyncio.to_thread(
            limiter.check,
            direction="outbound",
            source_id=recipient.source_id,
            bot_id=recipient.bot_id,
            subject_id=recipient.subject_id,
        )
        if not permission.allowed:
            return "rate_limited"
    attempt = await asyncio.to_thread(claim_publication, engine, operation_id)
    if attempt is None:
        return "not_claimed"
    try:
        message_id = await send(prepared if has_prepared else attempt)
        if (
            not isinstance(message_id, str)
            or not message_id.strip()
            or len(message_id) > 256
        ):
            raise ValueError("Unconfirmed MAX message ID")
    except AttachmentNotReady:
        return await asyncio.to_thread(
            defer_preparation, engine, operation_id, attachment_not_ready=True
        )
    except Exception:
        await asyncio.to_thread(
            finish_publication, engine, operation_id, message_id=None
        )
        return "publication_unknown"
    await asyncio.to_thread(
        finish_publication, engine, operation_id, message_id=message_id
    )
    return "sent"


def publication_lock_key(operation_id: UUID) -> int:
    return int.from_bytes(operation_id.bytes[:8], "big", signed=True)


async def deliver_publication(engine, operation_id: UUID, send, **kwargs) -> str:
    with engine.connect() as connection:
        key = publication_lock_key(operation_id)
        acquired = connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
        )
        connection.commit()
        if not acquired:
            return "not_claimed"
        try:
            return await _deliver_publication(engine, operation_id, send, **kwargs)
        finally:
            try:
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": key}
                )
                connection.commit()
            except Exception:
                connection.invalidate()
                raise


def recover_publications(engine, *, source_id: str, bot_id: int) -> int:
    """Only a sending operation whose session lock is gone can be interrupted."""
    from backend.database import InboxEvent

    with Session(engine) as session:
        ids = list(
            session.scalars(
                select(PublicationOperation.id)
                .join(Submission, Submission.id == PublicationOperation.submission_id)
                .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
                .where(
                    PublicationOperation.state == "sending",
                    InboxEvent.source_id == source_id,
                    InboxEvent.bot_id == bot_id,
                )
            )
        )
    recovered = 0
    for operation_id in ids:
        with engine.connect() as connection:
            key = publication_lock_key(operation_id)
            acquired = connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
            )
            connection.commit()
            if not acquired:
                continue
            try:
                with Session(engine) as session:
                    state = session.scalar(
                        select(PublicationOperation.state).where(
                            PublicationOperation.id == operation_id
                        )
                    )
                if state == "sending":
                    finish_publication(engine, operation_id, message_id=None)
                    recovered += 1
            finally:
                try:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": key}
                    )
                    connection.commit()
                except Exception:
                    connection.invalidate()
                    raise
    return recovered


def mark_preparation_failed(
    session: Session, operation: PublicationOperation, submission: Submission
) -> None:
    operation.state = "preparation_failed"
    operation.next_attempt_at = None
    record_publication_event(session, submission, "PUBLICATION_PREPARATION_FAILED")


def defer_preparation(
    engine, operation_id: UUID, *, attachment_not_ready: bool = False
) -> str:
    with Session(engine) as session, session.begin():
        row = session.execute(
            select(PublicationOperation)
            .where(PublicationOperation.id == operation_id)
            .with_for_update()
        ).scalar_one()
        expected = "sending" if attachment_not_ready else "pending"
        if row.state != expected:
            return "not_claimed"
        row.preparation_attempts += 1
        if attachment_not_ready or row.preparation_attempts >= 3:
            submission = session.execute(
                select(Submission)
                .where(Submission.id == row.submission_id)
                .with_for_update()
            ).scalar_one()
            if row.preparation_attempts >= 3:
                mark_preparation_failed(session, row, submission)
                return "preparation_failed"
            record_publication_event(
                session, submission, "PUBLICATION_ATTACHMENT_NOT_READY"
            )
        row.state = "pending"
        if attachment_not_ready:
            row.next_attempt_at = None
            return "attachment_not_ready"
        row.next_attempt_at = datetime.now(UTC) + timedelta(
            seconds=30 * row.preparation_attempts
        )
        return "preparation_failed"
