"""Persist publication attempts conservatively around the external call."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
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
                )
            )
            is not None
        )


def claim_publication(engine, operation_id: UUID) -> PublicationAttempt | None:
    """Commit sending before returning; an interrupted attempt must not be retried."""
    with Session(engine) as session, session.begin():
        operation = session.execute(
            select(PublicationOperation)
            .where(PublicationOperation.id == operation_id)
            .with_for_update()
        ).scalar_one_or_none()
        if operation is None or operation.state != "pending":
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
            or not media.sanitized_sha256
            or media.sanitized_size is None
            or not 1 <= media.sanitized_size <= MAX_PREVIEW_BYTES
        ):
            raise ValueError("Publication is not eligible")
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


async def deliver_publication(
    engine,
    operation_id: UUID,
    send: Callable[[PublicationAttempt], Awaitable[str]],
    *,
    limiter: SharedRateLimiter | None = None,
    recipient: PublicationRecipient | None = None,
) -> str:
    """One external call per claimed operation, including ambiguous failures."""
    if (limiter is None) != (recipient is None):
        raise ValueError("Publication limiter and recipient must be supplied together")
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
        message_id = await send(attempt)
        if (
            not isinstance(message_id, str)
            or not message_id.strip()
            or len(message_id) > 256
        ):
            raise ValueError("Unconfirmed MAX message ID")
    except Exception:
        await asyncio.to_thread(
            finish_publication, engine, operation_id, message_id=None
        )
        return "publication_unknown"
    await asyncio.to_thread(
        finish_publication, engine, operation_id, message_id=message_id
    )
    return "sent"
