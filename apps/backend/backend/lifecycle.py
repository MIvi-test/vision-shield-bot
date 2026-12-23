"""Atomic system transitions and reason-aware user notifications."""

from datetime import UTC, datetime
from uuid import uuid4

from backend.database import AuditEvent, DecisionNotification


def system_transition(session, submission, status: str, reason: str):
    previous = submission.status
    submission.status = status
    submission.version += 1
    submission.updated_at = datetime.now(UTC)
    session.add(
        AuditEvent(
            id=uuid4(),
            submission_id=submission.id,
            sequence=submission.version,
            source_inbox_event_id=submission.source_inbox_event_id,
            occurred_at=submission.updated_at,
            from_status=previous,
            to_status=status,
            reason_code=reason,
            actor="system",
            actor_id=None,
        )
    )
    if status == "rejected":
        session.add(
            DecisionNotification(
                id=uuid4(),
                submission_id=submission.id,
                state="pending",
                reason_code=reason,
                created_at=submission.updated_at,
            )
        )
