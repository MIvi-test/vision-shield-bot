"""Transactional moderator decisions; HTTP and publication delivery are separate."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import (
    AuditEvent,
    DecisionNotification,
    MediaOperation,
    PanelAccount,
    PublicationOperation,
    Submission,
)

REJECTION_REASONS = frozenset(
    {
        "MODERATOR_REJECTED_OFF_TOPIC",
        "MODERATOR_REJECTED_PROHIBITED",
        "MODERATOR_REJECTED_LOW_QUALITY",
        "MODERATOR_REJECTED_OTHER",
    }
)


class DecisionConflict(Exception):
    def __init__(self, message: str, code: str = "invalid_state"):
        super().__init__(message)
        self.code = code


def decide_submission(
    engine,
    *,
    submission_id: UUID,
    moderator_id: UUID,
    version: int,
    decision: str,
    reason: str | None = None,
    internal_comment: str | None = None,
) -> str:
    if internal_comment is not None:
        internal_comment = internal_comment.strip()
        if not 1 <= len(internal_comment) <= 1000:
            raise ValueError("Invalid internal comment")
    if reason == "MODERATOR_REJECTED_OTHER" and not internal_comment:
        raise ValueError("Internal comment required for OTHER")
    if decision == "approve":
        if reason is not None:
            raise ValueError("Approve does not take a rejection reason")
        reason = "MODERATOR_APPROVED"
    elif decision != "reject" or reason not in REJECTION_REASONS:
        raise ValueError("Invalid moderation decision")
    with Session(engine) as session, session.begin():
        moderator = session.execute(
            select(PanelAccount)
            .where(PanelAccount.id == moderator_id)
            .with_for_update(read=True)
        ).scalar_one_or_none()
        if (
            moderator is None
            or not moderator.active
            or moderator.role not in {"moderator", "admin"}
        ):
            raise PermissionError("Moderator role required")
        submission = session.execute(
            select(Submission).where(Submission.id == submission_id).with_for_update()
        ).scalar_one_or_none()
        if submission is None:
            raise LookupError("Submission not found")
        if submission.version != version:
            raise DecisionConflict("Submission version changed", "version_conflict")
        if submission.status != "review_required":
            raise DecisionConflict("Submission is not in review")
        media_rows = session.scalars(
            select(MediaOperation).where(
                MediaOperation.submission_id == submission_id,
                MediaOperation.state == "completed",
                MediaOperation.sanitized_sha256.is_not(None),
            )
        ).all()
        if len(media_rows) != 1:
            raise DecisionConflict("No cleaned image for review")
        if (
            session.execute(
                select(MediaOperation.id)
                .where(
                    MediaOperation.submission_id == submission_id,
                    MediaOperation.state == "pending",
                )
                .limit(1)
            ).scalar_one_or_none()
            is not None
        ):
            raise DecisionConflict("Media processing is still pending")
        media = media_rows[0]
        now = datetime.now(UTC)
        submission.status = "approved" if decision == "approve" else "rejected"
        submission.version += 1
        submission.updated_at = now
        session.add(
            AuditEvent(
                id=uuid4(),
                submission_id=submission.id,
                sequence=submission.version,
                source_inbox_event_id=submission.source_inbox_event_id,
                occurred_at=now,
                from_status="review_required",
                to_status=submission.status,
                reason_code=reason,
                actor="moderator",
                actor_id=moderator_id,
                internal_comment=internal_comment,
            )
        )
        session.add(
            DecisionNotification(
                id=uuid4(),
                submission_id=submission.id,
                state="pending",
                reason_code=reason,
                created_at=now,
            )
        )
        if decision == "approve":
            session.add(
                PublicationOperation(
                    id=uuid4(),
                    submission_id=submission.id,
                    media_operation_id=media.id,
                    state="pending",
                    created_at=now,
                )
            )
        return submission.status
