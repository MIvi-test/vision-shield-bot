import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pika
import pika.exceptions
import pytest
from backend.database import MediaAsset, MediaOperation, MediaOutbox, Submission
from backend.delivery import dispatch_media_one
from backend.media_intake import quarantine_key, register_quarantined
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import campaign_id as campaign_id
from test_backend_submissions import receive, store_for
from test_event_contracts import event_errors


def test_registration_creates_contract_outbox_and_detects_duplicate(
    db_engine, campaign_id
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        first = session.scalars(select(Submission)).one().id
    operation = uuid4()
    sha = "a" * 64
    assert (
        register_quarantined(
            db_engine,
            submission_id=first,
            operation_id=operation,
            sha256=sha,
            size_bytes=123,
        )
        == "registered"
    )
    assert (
        register_quarantined(
            db_engine,
            submission_id=first,
            operation_id=operation,
            sha256=sha,
            size_bytes=123,
        )
        == "existing"
    )
    with Session(db_engine) as session:
        asset = session.scalars(select(MediaAsset)).one()
        job = session.scalars(select(MediaOutbox)).one()
        record = session.get(MediaOperation, operation)
        assert asset.quarantine_key == quarantine_key(first, operation)
        assert record is not None and record.request_event_id == job.event_id
        assert event_errors(job.event) == []
        assert job.event["causation_id"] == str(job.id)
        assert "http" not in json.dumps(job.event)
    receive(store, photo=True)
    with Session(db_engine) as session:
        second = (
            session.scalars(select(Submission).where(Submission.id != first)).one().id
        )
    assert (
        register_quarantined(
            db_engine,
            submission_id=second,
            operation_id=uuid4(),
            sha256=sha,
            size_bytes=123,
        )
        == "duplicate"
    )
    with Session(db_engine) as session:
        submission = session.get(Submission, second)
        assert submission is not None and submission.status == "rejected"
        assert len(session.scalars(select(MediaOutbox)).all()) == 1


def test_registration_before_consent_is_rejected(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission)).one().id
    with pytest.raises(ValueError):
        register_quarantined(
            db_engine,
            submission_id=submission_id,
            operation_id=uuid4(),
            sha256="b" * 64,
            size_bytes=1,
        )
    with Session(db_engine) as session:
        assert session.scalars(select(MediaAsset)).first() is None
        assert session.scalars(select(MediaOutbox)).first() is None


def test_dispatch_rolls_back_until_broker_confirms(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission)).one().id
    register_quarantined(
        db_engine,
        submission_id=submission_id,
        operation_id=uuid4(),
        sha256="c" * 64,
        size_bytes=1,
    )

    class Channel:
        def __init__(self):
            self.fail = True
            self.messages = []

        def basic_publish(self, **kwargs):
            self.messages.append(kwargs)
            if self.fail:
                raise RuntimeError("confirm failed")

    channel = Channel()
    with pytest.raises(RuntimeError):
        dispatch_media_one(db_engine, channel)
    with Session(db_engine) as session:
        assert session.scalars(select(MediaOutbox)).one().published_at is None
    channel.fail = False
    assert dispatch_media_one(db_engine, channel)
    assert not dispatch_media_one(db_engine, channel)
    assert channel.messages[0]["body"] == channel.messages[1]["body"]
    assert channel.messages[0]["mandatory"] is True
    assert channel.messages[0]["exchange"] == "vision.tasks"
    assert channel.messages[0]["routing_key"] == "media.task"
    with Session(db_engine) as session:
        assert session.scalars(select(MediaOutbox)).one().published_at is not None


def test_dispatch_with_real_broker_and_unroutable_message(db_engine, campaign_id):
    amqp_url = os.getenv("BACKEND_TEST_AMQP_URL")
    if not amqp_url:
        pytest.skip("Нужен изолированный BACKEND_TEST_AMQP_URL")
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission)).one().id
    register_quarantined(
        db_engine,
        submission_id=submission_id,
        operation_id=uuid4(),
        sha256="d" * 64,
        size_bytes=1,
    )
    connection = pika.BlockingConnection(pika.URLParameters(amqp_url))
    try:
        channel = connection.channel()
        # This test is exclusively for an isolated broker instance.
        channel.exchange_declare(
            exchange="vision.tasks", exchange_type="direct", durable=True
        )
        channel.confirm_delivery()
        with pytest.raises(pika.exceptions.UnroutableError):
            dispatch_media_one(db_engine, channel)
        with Session(db_engine) as session:
            assert session.scalars(select(MediaOutbox)).one().published_at is None
        channel.queue_declare(queue="media.tasks.1", durable=True)
        channel.queue_bind(
            exchange="vision.tasks", queue="media.tasks.1", routing_key="media.task"
        )
        assert dispatch_media_one(db_engine, channel)
        method, properties, body = channel.basic_get("media.tasks.1", auto_ack=False)
        assert method is not None and method.delivery_tag is not None
        assert properties is not None and properties.delivery_mode == 2
        assert body is not None
        event = json.loads(body)
        with Session(db_engine) as session:
            row = session.scalars(select(MediaOutbox)).one()
            assert row.published_at is not None
            assert event == row.event and properties.message_id == str(row.event_id)
        channel.basic_ack(method.delivery_tag)
        assert not dispatch_media_one(db_engine, channel)
    finally:
        connection.close()


def test_concurrent_duplicate_files_create_one_media_job(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    receive(store, photo=True)
    with Session(db_engine) as session:
        submissions = list(session.scalars(select(Submission.id)).all())
    assert len(submissions) == 2
    barrier = Barrier(2)

    def register(submission_id):
        barrier.wait(timeout=5)
        return register_quarantined(
            db_engine,
            submission_id=submission_id,
            operation_id=uuid4(),
            sha256="e" * 64,
            size_bytes=123,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(register, submissions))
    assert sorted(outcomes) == ["duplicate", "registered"]
    with Session(db_engine) as session:
        assert len(session.scalars(select(MediaAsset)).all()) == 1
        assert len(session.scalars(select(MediaOutbox)).all()) == 1
        assert sorted(session.scalars(select(Submission.status)).all()) == [
            "rejected",
            "validating",
        ]


def test_concurrent_dispatcher_skips_locked_outbox(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission)).one().id
    register_quarantined(
        db_engine,
        submission_id=submission_id,
        operation_id=uuid4(),
        sha256="f" * 64,
        size_bytes=1,
    )
    started, release = Event(), Event()

    class SlowChannel:
        def basic_publish(self, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("dispatch test deadline")

    class SecondChannel:
        def basic_publish(self, **kwargs):
            raise AssertionError("locked job must not be published")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(dispatch_media_one, db_engine, SlowChannel())
        try:
            assert started.wait(5)
            assert not dispatch_media_one(db_engine, SecondChannel())
        finally:
            release.set()
        assert first.result(timeout=5)
