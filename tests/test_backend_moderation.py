from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from backend.database import (
    AuditEvent,
    MediaOperation,
    PanelAccount,
    PublicationOperation,
    Submission,
)
from backend.media_intake import register_quarantined
from backend.moderation import DecisionConflict, decide_submission
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import campaign_id as campaign_id
from test_backend_submissions import receive, store_for


def prepare_review(db_engine, campaign_id):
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
        sha256="a" * 64,
        size_bytes=123,
    )
    moderator_id = uuid4()
    with Session(db_engine) as session, session.begin():
        submission = session.get(Submission, submission_id)
        operation = session.get(MediaOperation, operation_id)
        assert submission is not None and operation is not None
        submission.status = "review_required"
        operation.state = "completed"
        operation.sanitized_sha256 = "b" * 64
        operation.sanitized_size = 123
        session.add(
            PanelAccount(
                id=moderator_id,
                username="moderator",
                password_hash="unused",  # noqa: S106 - fixture never authenticates
                role="moderator",
                active=True,
            )
        )
        version = submission.version
    return submission_id, moderator_id, version


def test_approval_is_atomic_and_stale_version_rejected(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    assert (
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
        == "approved"
    )
    with pytest.raises(DecisionConflict):
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
    with Session(db_engine) as session:
        submission = session.get(Submission, submission_id)
        publication = session.scalars(select(PublicationOperation)).one()
        audit = session.scalars(
            select(AuditEvent)
            .where(AuditEvent.submission_id == submission_id)
            .order_by(AuditEvent.sequence.desc())
        ).first()
        assert submission is not None and submission.version == version + 1
        assert (
            publication.state == "pending"
            and publication.submission_id == submission_id
        )
        assert (
            audit is not None
            and audit.actor_id == moderator_id
            and audit.reason_code == "MODERATOR_APPROVED"
        )


def test_concurrent_moderator_decisions_only_one_wins(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    barrier = Barrier(2)

    def attempt(_):
        barrier.wait(timeout=5)
        try:
            return decide_submission(
                db_engine,
                submission_id=submission_id,
                moderator_id=moderator_id,
                version=version,
                decision="approve",
            )
        except DecisionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["approved", "conflict"]
    with Session(db_engine) as session:
        assert len(session.scalars(select(PublicationOperation)).all()) == 1


def test_rejected_or_non_moderator_cannot_approve(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    with Session(db_engine) as session, session.begin():
        moderator = session.get(PanelAccount, moderator_id)
        assert moderator is not None
        moderator.role = "organizer"
    with pytest.raises(PermissionError):
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
    with Session(db_engine) as session, session.begin():
        moderator = session.get(PanelAccount, moderator_id)
        submission = session.get(Submission, submission_id)
        assert moderator is not None and submission is not None
        moderator.role = "moderator"
        submission.status = "rejected"
    with pytest.raises(DecisionConflict):
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
    with Session(db_engine) as session:
        assert session.scalars(select(PublicationOperation)).first() is None


def test_rejection_records_reason_without_publication(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    assert (
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="reject",
            reason="MODERATOR_REJECTED_OFF_TOPIC",
        )
        == "rejected"
    )
    with Session(db_engine) as session:
        assert session.scalars(select(PublicationOperation)).first() is None
        audit = session.scalars(
            select(AuditEvent)
            .where(AuditEvent.submission_id == submission_id)
            .order_by(AuditEvent.sequence.desc())
        ).first()
        assert audit is not None and audit.reason_code == "MODERATOR_REJECTED_OFF_TOPIC"


def test_no_approval_without_cleaned_object(db_engine, campaign_id):
    submission_id, moderator_id, version = prepare_review(db_engine, campaign_id)
    with Session(db_engine) as session, session.begin():
        operation = session.scalars(select(MediaOperation)).one()
        operation.sanitized_sha256 = None
    with pytest.raises(DecisionConflict):
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
    with Session(db_engine) as session:
        assert session.scalars(select(PublicationOperation)).first() is None
