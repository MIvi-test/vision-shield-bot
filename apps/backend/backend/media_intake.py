"""Transactional registration after a successful quarantine object write."""

import json
import re
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database import (
    AuditEvent,
    MediaAsset,
    MediaOperation,
    MediaOutbox,
    Submission,
)
from backend.media_results import CONTRACTS


def quarantine_key(submission_id: UUID, operation_id: UUID) -> str:
    return f"submissions/{submission_id}/{operation_id}/original"


def register_quarantined(
    engine, *, submission_id: UUID, operation_id: UUID, sha256: str, size_bytes: int
) -> str:
    """Record an already-written object and enqueue media; the caller owns storage."""
    if (
        re.fullmatch(r"[0-9a-f]{64}", sha256) is None
        or isinstance(size_bytes, bool)
        or not 1 <= size_bytes <= 10485760
    ):
        raise ValueError("Invalid file metadata")
    profile = json.loads((CONTRACTS / "policies/media-profile-v0.json").read_text())
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        submission = session.execute(
            select(Submission).where(Submission.id == submission_id).with_for_update()
        ).scalar_one()
        existing = session.execute(
            select(MediaAsset).where(MediaAsset.submission_id == submission_id)
        ).scalar_one_or_none()
        if existing is not None:
            operation = session.get(MediaOperation, operation_id)
            if (
                operation is None
                or operation.submission_id != submission_id
                or existing.sha256 != sha256
                or existing.size_bytes != size_bytes
            ):
                raise ValueError("Submission already has a different media operation")
            return "existing"
        if (
            submission.status == "rejected"
            and session.execute(
                select(AuditEvent.id).where(
                    AuditEvent.submission_id == submission_id,
                    AuditEvent.reason_code == "DUPLICATE",
                    AuditEvent.sequence == submission.version,
                )
            ).scalar_one_or_none()
            is not None
        ):
            return "duplicate"
        if submission.status != "validating" or submission.consent_id is None:
            raise ValueError("Submission is not eligible for media processing")
        asset_id = uuid5(operation_id, "media.asset")
        source_key = quarantine_key(submission_id, operation_id)
        inserted = session.execute(
            insert(MediaAsset)
            .values(
                id=asset_id,
                campaign_id=submission.campaign_id,
                submission_id=submission_id,
                sha256=sha256,
                size_bytes=size_bytes,
                quarantine_key=source_key,
            )
            .on_conflict_do_nothing(constraint="uq_media_campaign_sha")
            .returning(MediaAsset.id)
        ).scalar_one_or_none()
        if inserted is None:
            submission.status = "rejected"
            submission.version += 1
            submission.updated_at = now
            session.add(
                AuditEvent(
                    id=uuid4(),
                    submission_id=submission.id,
                    sequence=submission.version,
                    source_inbox_event_id=submission.source_inbox_event_id,
                    occurred_at=now,
                    from_status="validating",
                    to_status="rejected",
                    reason_code="DUPLICATE",
                    actor="system",
                    actor_id=None,
                )
            )
            return "duplicate"
        outbox_id, event_id = uuid4(), uuid4()
        target_key = f"submissions/{submission_id}/{asset_id}/{operation_id}.jpg"
        event = {
            "schema_version": 1,
            "event_id": str(event_id),
            "event_type": "media.requested",
            "correlation_id": str(submission_id),
            "submission_id": str(submission_id),
            "operation_id": str(operation_id),
            "causation_id": str(outbox_id),
            "occurred_at": now.isoformat().replace("+00:00", "Z"),
            "producer": "backend",
            "payload": {
                "asset_id": str(asset_id),
                "source": {
                    "bucket": "quarantine",
                    "key": source_key,
                    "sha256": sha256,
                    "size_bytes": size_bytes,
                },
                "target": {"bucket": "sanitized", "key": target_key},
                "media_profile": profile,
            },
        }
        session.add(
            MediaOperation(
                id=operation_id,
                submission_id=submission_id,
                asset_id=asset_id,
                request_event_id=event_id,
                profile_version=profile["media_profile_version"],
                target_key=target_key,
                state="pending",
            )
        )
        session.flush()
        session.add(
            MediaOutbox(
                id=outbox_id, event_id=event_id, operation_id=operation_id, event=event
            )
        )
    return "registered"
