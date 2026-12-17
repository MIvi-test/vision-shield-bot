import json
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4, uuid5

import pytest
from backend.database import AuditEvent, MediaOperation, ProcessedEvent, Submission
from backend.media_results import (
    UnsupportedResult,
    apply_result,
    handle_delivery,
    load_validators,
    validate_result,
)
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import campaign_id as campaign_id
from test_backend_submissions import receive, store_for


def result_fixture(filename="media.completed.webp.json"):
    path = Path(__file__).parents[1] / "packages/contracts/events/examples" / filename
    if filename == "media.failed.storage-unavailable.json" and not path.exists():
        path = path.with_name("media.failed.retries-exhausted.json")
    return json.loads(path.read_text())


def test_validate_contract_and_deterministic_id():
    validators = load_validators()
    event = result_fixture()
    assert validate_result(json.dumps(event).encode(), validators) == event
    event["event_id"] = str(uuid4())
    with pytest.raises(ValueError):
        validate_result(json.dumps(event).encode(), validators)
    with pytest.raises(ValueError):
        validate_result(b'{"event_type": []}', validators)
    with pytest.raises(UnsupportedResult):
        validate_result(b'{"event_type": "cv.completed"}', validators)


def test_delivery_ack_only_after_successful_commit(monkeypatch):
    event = result_fixture()
    channel = Mock()
    calls = []

    def apply(engine, value):
        calls.append("committed")
        assert not channel.basic_ack.called

    monkeypatch.setattr("backend.media_results.apply_result", apply)
    handle_delivery(
        None,
        load_validators(),
        channel,
        42,
        json.dumps(event).encode(),
        "backend.results.1",
    )
    assert calls == ["committed"]
    channel.basic_ack.assert_called_once_with(42)
    channel.basic_nack.assert_not_called()


def test_delivery_preserves_other_worker_result():
    channel = Mock()
    handle_delivery(
        None,
        load_validators(),
        channel,
        42,
        b'{"event_type":"cv.completed"}',
        "backend.results.1",
    )
    channel.basic_nack.assert_called_once_with(42, requeue=True)
    channel.stop_consuming.assert_called_once()
    channel.basic_ack.assert_not_called()


def test_invalid_result_sends_redacted_diagnostic_before_ack():
    channel = Mock()
    body = b'{"message":"sensitive data"}'
    handle_delivery(None, load_validators(), channel, 42, body, "backend.results.1")
    published = channel.basic_publish.call_args.kwargs
    assert published["exchange"] == "vision.dead"
    assert published["routing_key"] == "backend.dead"
    assert b"sensitive" not in published["body"]
    assert published["mandatory"] is True
    channel.basic_ack.assert_called_once_with(42)


def test_invalid_result_not_acked_when_diagnostic_unconfirmed():
    channel = Mock()
    channel.basic_publish.side_effect = RuntimeError("confirm failed")
    with pytest.raises(RuntimeError):
        handle_delivery(
            None, load_validators(), channel, 42, b"{}", "backend.results.1"
        )
    channel.basic_ack.assert_not_called()


def test_delivery_requeues_on_database_failure(monkeypatch):
    channel = Mock()
    event = result_fixture()

    def fail(engine, value):
        raise RuntimeError("database failure")

    monkeypatch.setattr("backend.media_results.apply_result", fail)
    handle_delivery(
        None,
        load_validators(),
        channel,
        42,
        json.dumps(event).encode(),
        "backend.results.1",
    )
    channel.basic_reject.assert_called_once_with(42, requeue=False)
    channel.basic_ack.assert_not_called()


def test_media_result_applied_once_and_stale_blocked(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    event = result_fixture()
    with Session(db_engine) as session, session.begin():
        submission = session.scalars(select(Submission)).one()
        operation_id, asset_id, request_id = uuid4(), uuid4(), uuid4()
        target = f"submissions/{submission.id}/{asset_id}/{operation_id}.jpg"
        session.add(
            MediaOperation(
                id=operation_id,
                submission_id=submission.id,
                asset_id=asset_id,
                request_event_id=request_id,
                profile_version="media-v0",
                target_key=target,
                state="pending",
            )
        )
        event.update(
            operation_id=str(operation_id),
            submission_id=str(submission.id),
            correlation_id=str(submission.id),
            causation_id=str(request_id),
            event_id=str(uuid5(operation_id, "media-worker.result")),
        )
        event["payload"]["asset_id"] = str(asset_id)
        event["payload"]["sanitized"]["key"] = target
        submission_id = submission.id
    event = validate_result(json.dumps(event).encode(), load_validators())
    bad_event = json.loads(json.dumps(event))
    bad_event["payload"]["sanitized"]["key"] = "submissions/wrong.jpg"
    with pytest.raises(ValueError):
        apply_result(db_engine, bad_event)
    assert apply_result(db_engine, event) == "applied"
    assert apply_result(db_engine, event) == "duplicate"
    with Session(db_engine) as session:
        submission = session.get(Submission, submission_id)
        operation = session.get(MediaOperation, operation_id)
        assert submission is not None and submission.status == "review_required"
        assert operation is not None and operation.state == "completed"
        assert (
            len(
                session.scalars(
                    select(AuditEvent).where(AuditEvent.submission_id == submission_id)
                ).all()
            )
            == 2
        )
        assert (
            session.get(ProcessedEvent, ("media-results", UUID(event["event_id"])))
            is not None
        )


@pytest.mark.parametrize(
    ("fixture", "status", "operation_state", "reason"),
    [
        (
            "media.rejected.unsupported-format.json",
            "rejected",
            "rejected",
            "UNSUPPORTED_FORMAT",
        ),
        (
            "media.failed.storage-unavailable.json",
            "processing_failed",
            "failed",
            "MEDIA_PROCESSING_FAILED",
        ),
    ],
)
def test_media_failure_is_audited_without_approval(
    db_engine, campaign_id, fixture, status, operation_state, reason
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    event = result_fixture(fixture)
    with Session(db_engine) as session, session.begin():
        submission = session.scalars(select(Submission)).one()
        operation_id, asset_id, request_id = uuid4(), uuid4(), uuid4()
        session.add(
            MediaOperation(
                id=operation_id,
                submission_id=submission.id,
                asset_id=asset_id,
                request_event_id=request_id,
                profile_version="media-v0",
                target_key=f"submissions/{submission.id}/{asset_id}/{operation_id}.jpg",
                state="pending",
            )
        )
        event.update(
            operation_id=str(operation_id),
            submission_id=str(submission.id),
            correlation_id=str(submission.id),
            causation_id=str(request_id),
            event_id=str(uuid5(operation_id, "media-worker.result")),
        )
        event["payload"]["asset_id"] = str(asset_id)
        submission_id = submission.id
    event = validate_result(json.dumps(event).encode(), load_validators())
    assert apply_result(db_engine, event) == "applied"
    with Session(db_engine) as session:
        submission = session.get(Submission, submission_id)
        operation = session.get(MediaOperation, operation_id)
        assert submission is not None and submission.status == status
        assert operation is not None and operation.state == operation_state
        audit = session.scalars(
            select(AuditEvent)
            .where(AuditEvent.submission_id == submission_id)
            .order_by(AuditEvent.sequence.desc())
        ).first()
        assert audit is not None and audit.reason_code == reason


def test_invalid_result_diagnostic_keeps_only_valid_internal_uuid():
    from backend.media_results import invalid_result_diagnostic

    operation_id = uuid4()
    body = json.dumps(
        {
            "operation_id": str(operation_id),
            "submission_id": "sensitive text",
            "payload": "sensitive text",
        }
    ).encode()
    diagnostic = json.loads(invalid_result_diagnostic(body, "backend.results.3"))
    assert diagnostic["operation_id"] == str(operation_id)
    assert "submission_id" not in diagnostic
    assert "sensitive" not in json.dumps(diagnostic)
