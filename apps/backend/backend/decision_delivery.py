"""Durable, conservative delivery of moderation decisions to MAX users."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.database import DecisionNotification, InboxEvent, Submission
from backend.rate_limit import SharedRateLimiter


@dataclass(frozen=True)
class DecisionRecipient:
    chat_id: int
    submission_id: UUID
    status: str
    reason_code: str | None = None


def pending_decisions(engine, *, source_id: str, bot_id: int, limit: int = 100):
    with Session(engine) as session:
        return list(
            session.scalars(
                select(DecisionNotification.id)
                .join(Submission, Submission.id == DecisionNotification.submission_id)
                .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
                .where(
                    DecisionNotification.state == "pending",
                    or_(
                        DecisionNotification.next_attempt_at.is_(None),
                        DecisionNotification.next_attempt_at <= datetime.now(UTC),
                    ),
                    InboxEvent.source_id == source_id,
                    InboxEvent.bot_id == bot_id,
                )
                .order_by(DecisionNotification.created_at, DecisionNotification.id)
                .limit(limit)
            )
        )


def decision_recipient(
    engine, notification_id: UUID, *, source_id: str, bot_id: int, claim: bool = False
) -> DecisionRecipient | None:
    with Session(engine) as session, session.begin():
        query = (
            select(DecisionNotification, Submission, InboxEvent)
            .join(Submission, Submission.id == DecisionNotification.submission_id)
            .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
            .where(
                DecisionNotification.id == notification_id,
                DecisionNotification.state == "pending",
                or_(
                    DecisionNotification.next_attempt_at.is_(None),
                    DecisionNotification.next_attempt_at <= datetime.now(UTC),
                ),
                InboxEvent.source_id == source_id,
                InboxEvent.bot_id == bot_id,
            )
        )
        if claim:
            query = query.with_for_update(of=DecisionNotification, skip_locked=True)
        row = session.execute(query).one_or_none()
        if row is None:
            return None
        notification, submission, event = row
        if event.chat_id is None or submission.status not in {"approved", "rejected"}:
            raise ValueError("Invalid decision recipient")
        if claim:
            notification.state = "sending"
        return DecisionRecipient(
            event.chat_id, submission.id, submission.status, notification.reason_code
        )


def finish_decision(engine, notification_id: UUID, state: str) -> None:
    if state not in {"sent", "unknown"}:
        raise ValueError("Invalid notification state")
    with Session(engine) as session, session.begin():
        notification = session.execute(
            select(DecisionNotification)
            .where(DecisionNotification.id == notification_id)
            .with_for_update()
        ).scalar_one()
        if notification.state != "sending":
            raise ValueError("Notification was not claimed")
        notification.state = state


async def deliver_decision(
    bot,
    engine,
    limiter: SharedRateLimiter,
    notification_id: UUID,
    *,
    source_id: str,
    bot_id: int,
) -> str:
    recipient = await asyncio.to_thread(
        decision_recipient, engine, notification_id, source_id=source_id, bot_id=bot_id
    )
    if recipient is None:
        return "not_claimed"
    permitted = await asyncio.to_thread(
        limiter.check,
        direction="outbound",
        source_id=source_id,
        bot_id=bot_id,
        subject_id=recipient.chat_id,
    )
    if not permitted.allowed:
        await asyncio.to_thread(
            defer_decision, engine, notification_id, permitted.retry_after_ms
        )
        return "rate_limited"
    recipient = await asyncio.to_thread(
        decision_recipient,
        engine,
        notification_id,
        source_id=source_id,
        bot_id=bot_id,
        claim=True,
    )
    if recipient is None:
        return "not_claimed"
    decision = "одобрена" if recipient.status == "approved" else "отклонена"
    if recipient.reason_code and not recipient.reason_code.startswith("MODERATOR_"):
        text = f"Заявка {recipient.submission_id} отклонена при проверке файла. Код причины: {recipient.reason_code}."
    else:
        text = f"Заявка {recipient.submission_id} {decision} модератором."
    try:
        result = await bot.send_message(
            chat_id=recipient.chat_id,
            text=text,
        )
        if result is None:
            raise ValueError("MAX did not confirm delivery")
    except Exception:
        await asyncio.to_thread(finish_decision, engine, notification_id, "unknown")
        return "unknown"
    await asyncio.to_thread(finish_decision, engine, notification_id, "sent")
    return "sent"


def defer_decision(engine, notification_id: UUID, retry_after_ms: int):
    with Session(engine) as session, session.begin():
        row = session.execute(
            select(DecisionNotification)
            .where(DecisionNotification.id == notification_id)
            .with_for_update()
        ).scalar_one()
        if row.state == "pending":
            row.next_attempt_at = datetime.now(UTC) + timedelta(
                milliseconds=max(1, retry_after_ms)
            )
