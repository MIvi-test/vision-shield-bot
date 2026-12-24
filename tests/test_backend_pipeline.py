"""Real S2 storage/broker boundaries; media output remains a golden fixture."""

import hashlib
import json
import logging
import os
import secrets
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4, uuid5

import pika
import psycopg
import pytest
from backend.database import (
    AuditEvent,
    DecisionNotification,
    MediaAsset,
    MediaOperation,
    MediaOutbox,
    PanelAccount,
    ProcessedEvent,
    PublicationOperation,
    Submission,
)
from backend.delivery import dispatch_media_one
from backend.inbox import InboxStore, ReceivedMessage
from backend.max_endpoints import configured_mock_origin
from backend.media_intake import quarantine_key
from backend.media_results import handle_delivery, load_validators, validate_result
from backend.moderation import DecisionConflict, decide_submission
from backend.preview import read_preview
from backend.quarantine import object_client, quarantine_lock_id, quarantine_submission
from backend.quarantine_gc import collect
from backend.submissions import register_campaign
from backend_test_database import db_engine as db_engine
from botocore.exceptions import ClientError
from maxapi.enums import ChatType
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

FIXTURES = Path(__file__).parent / "fixtures/backend/s2-adapter"
EXAMPLES = Path(__file__).parents[1] / "packages/contracts/events/examples"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def services():
    if os.getenv("BACKEND_TEST_PIPELINE") != "1":
        pytest.skip("Run uv run python infra/scripts/check_backend_pipeline.py")
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    endpoint = os.environ["BACKEND_TEST_S3_URL"]
    clients = {
        role: object_client(
            endpoint,
            "pipeline-" + role,
            os.environ[
                "MINIO_ROOT_PASSWORD"
                if role == "admin"
                else f"MINIO_{role.upper()}_PASSWORD"
            ],
        )
        for role in ("admin", "fetch", "media", "publisher", "api", "gc")
    }
    connections = []
    channels = {}
    for role, setting in (
        ("admin", "RABBITMQ_PASSWORD"),
        ("dispatcher", "RABBITMQ_PIPELINE_DISPATCHER_PASSWORD"),
        ("media", "RABBITMQ_PIPELINE_MEDIA_PASSWORD"),
        ("backend-results", "RABBITMQ_PIPELINE_RESULTS_PASSWORD"),
    ):
        host, port = os.environ["BACKEND_TEST_PIPELINE_BROKER"].rsplit(":", 1)
        params = pika.ConnectionParameters(
            host=host,
            port=int(port),
            virtual_host="pipeline",
            credentials=pika.PlainCredentials(
                os.environ["RABBITMQ_USER"] if role == "admin" else "pipeline-" + role,
                os.environ[setting],
            ),
            socket_timeout=5,
            stack_timeout=10,
            blocked_connection_timeout=5,
        )
        connection = pika.BlockingConnection(params)
        connections.append(connection)
        channel = connection.channel()
        channel.confirm_delivery()
        channels[role] = channel
    queues = [
        q["name"]
        for q in json.loads(
            (Path(__file__).parents[1] / "infra/rabbitmq/definitions.json").read_text()
        )["queues"]
    ]
    try:
        for queue in queues:
            channels["admin"].queue_purge(queue)
        yield clients, channels
    finally:
        for connection in reversed(connections):
            if connection.is_open:
                connection.close()
        # Only the disposable project is allowed: these buckets contain test objects.
        for bucket in ("quarantine", "sanitized"):
            for page in (
                clients["admin"]
                .get_paginator("list_objects_v2")
                .paginate(Bucket=bucket)
            ):
                for item in page.get("Contents", []):
                    clients["admin"].delete_object(Bucket=bucket, Key=item["Key"])
        for client in clients.values():
            client.close()


@pytest.fixture
def source(monkeypatch):
    requests = []
    data = (FIXTURES / "original.png").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("MAX_MODE", "mock")
    monkeypatch.setenv("MAX_API_BASE_URL", origin)
    try:
        yield origin, requests
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


@pytest.fixture
async def intake(db_engine, services, source):
    return await start_intake(db_engine, services, source)


async def start_intake(db_engine, services, source):
    clients, channels = services
    origin, requests = source
    with Session(db_engine) as session, session.begin():
        campaign = register_campaign(session, "pipeline", "v1", "Синтетические правила")
    store = InboxStore(db_engine, "pipeline", 1001, campaign_id=campaign)
    store.marker()

    def receive(text="", photo=False):
        marker = store.marker()
        store.save_batch(
            marker,
            (marker or 0) + 1,
            [
                ReceivedMessage(
                    uuid4().hex,
                    2001,
                    text,
                    photo,
                    "placeholder",
                    sender_id=2001,
                )
            ],
        )
        # Consent is accepted only after the rules reply has been delivered.
        while reply := store.claim_reply():
            store.finish_reply(reply.event_id, "sent")

    receive("/start")
    receive("/agree v1")
    bot = SimpleNamespace(
        get_message=AsyncMock(
            side_effect=lambda mid: SimpleNamespace(
                body=SimpleNamespace(
                    mid=mid,
                    attachments=[
                        SimpleNamespace(
                            type="image",
                            payload=SimpleNamespace(url=origin + "/original.png"),
                        )
                    ],
                ),
                sender=SimpleNamespace(is_bot=False, user_id=2001),
                recipient=SimpleNamespace(chat_type=ChatType.DIALOG, chat_id=2001),
            )
        )
    )

    async def photo():
        receive(photo=True)
        with Session(db_engine) as session:
            submission_id = session.scalars(
                select(Submission.id).order_by(Submission.created_at.desc())
            ).first()
        assert submission_id is not None
        outcome = await quarantine_submission(
            db_engine,
            bot,
            clients["fetch"],
            submission_id=submission_id,
            source_id="pipeline",
            bot_id=1001,
            allowed_hosts=frozenset(),
            emulator_origin=configured_mock_origin(),
        )
        return submission_id, outcome

    submission_id, outcome = await photo()
    assert outcome == "registered" and len(requests) == 1
    return submission_id, photo


def get_message(channel, queue):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        method, properties, body = channel.basic_get(queue, auto_ack=False)
        if method is not None:
            return method, properties, body
        channel.connection.process_data_events(time_limit=0.1)
    pytest.fail(f"No delivery from {queue} within deadline")


def result_event(engine, kind="completed"):
    suffix = {
        "completed": "webp",
        "rejected": "unsupported-format",
        "failed": "retries-exhausted",
    }[kind]
    event = json.loads((EXAMPLES / f"media.{kind}.{suffix}.json").read_text())
    with Session(engine) as session:
        row = session.scalars(select(MediaOutbox)).one()
        event.update(
            event_id=str(uuid5(row.operation_id, "media-worker.result")),
            operation_id=str(row.operation_id),
            causation_id=str(row.event_id),
            submission_id=row.event["submission_id"],
            correlation_id=row.event["submission_id"],
        )
        event["payload"]["asset_id"] = row.event["payload"]["asset_id"]
        if kind == "completed":
            data = (FIXTURES / "sanitized.jpg").read_bytes()
            event["payload"]["original"].update(
                detected_format="png", width=512, height=512
            )
            event["payload"]["sanitized"].update(
                key=row.event["payload"]["target"]["key"],
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
                width=512,
                height=512,
            )
    validate_result(json.dumps(event).encode(), load_validators())
    return event


def publish_result(channel, event):
    channel.basic_publish(
        exchange="vision.results",
        routing_key=event["event_type"],
        body=json.dumps(event).encode(),
        properties=pika.BasicProperties(delivery_mode=2, message_id=event["event_id"]),
        mandatory=True,
    )


def snapshot(engine):
    with Session(engine) as session:
        submission = session.scalars(select(Submission)).one()
        operation = session.scalars(select(MediaOperation)).one()
        return (
            submission.status,
            submission.version,
            operation.state,
            *(
                session.scalar(select(func.count()).select_from(model))
                for model in (
                    ProcessedEvent,
                    AuditEvent,
                    DecisionNotification,
                    PublicationOperation,
                )
            ),
        )


async def test_real_quarantine_write_once_acl_and_duplicate(
    db_engine, services, intake
):
    clients, _ = services
    submission_id, photo = intake
    with Session(db_engine) as session:
        asset = session.scalars(select(MediaAsset)).one()
        key = asset.quarantine_key
        expected_sha = asset.sha256
    original = clients["media"].get_object(Bucket="quarantine", Key=key)["Body"]
    try:
        assert hashlib.sha256(original.read()).hexdigest() == expected_sha
    finally:
        original.close()
    with pytest.raises(ClientError) as overwrite:
        clients["fetch"].put_object(
            Bucket="quarantine", Key=key, Body=b"replacement", IfNoneMatch="*"
        )
    assert overwrite.value.response["ResponseMetadata"]["HTTPStatusCode"] == 412
    for role, method, kwargs in (
        ("fetch", "get_object", {"Bucket": "quarantine", "Key": key}),
        ("fetch", "delete_object", {"Bucket": "quarantine", "Key": key}),
        ("publisher", "get_object", {"Bucket": "quarantine", "Key": key}),
        (
            "publisher",
            "put_object",
            {"Bucket": "sanitized", "Key": key, "Body": b"test"},
        ),
    ):
        with pytest.raises(ClientError) as denied:
            getattr(clients[role], method)(**kwargs)
        assert denied.value.response["Error"]["Code"] == "AccessDenied"
    duplicate_id, outcome = await photo()
    assert outcome == "duplicate" and duplicate_id != submission_id
    with Session(db_engine) as session:
        duplicate = session.get(Submission, duplicate_id)
        assert duplicate is not None and duplicate.status == "rejected"
        assert session.scalar(select(func.count()).select_from(MediaOutbox)) == 1
        assert session.scalar(select(func.count()).select_from(MediaAsset)) == 1


async def test_confirm_then_crash_republishes_same_job(db_engine, services, intake):
    _, channels = services
    dispatcher = channels["dispatcher"]

    class CrashAfterConfirm:
        def basic_publish(self, **kwargs):
            dispatcher.basic_publish(**kwargs)
            raise RuntimeError("crash after broker confirm before outbox commit")

    with pytest.raises(RuntimeError, match="crash after broker confirm"):
        dispatch_media_one(db_engine, CrashAfterConfirm())
    with Session(db_engine) as session:
        assert session.scalars(select(MediaOutbox)).one().published_at is None
    assert dispatch_media_one(db_engine, dispatcher)
    assert not dispatch_media_one(db_engine, dispatcher)
    deliveries = [get_message(channels["media"], "media.tasks.1") for _ in range(2)]
    assert deliveries[0][2] == deliveries[1][2]
    assert deliveries[0][1].message_id == deliveries[1][1].message_id
    assert deliveries[0][1].delivery_mode == 2
    for method, _, _ in deliveries:
        channels["media"].basic_ack(method.delivery_tag)


async def test_result_commit_before_lost_ack_and_preview_integrity(
    db_engine, services, intake
):
    clients, channels = services
    assert dispatch_media_one(db_engine, channels["dispatcher"])
    task_method, task_properties, task_body = get_message(
        channels["media"], "media.tasks.1"
    )
    task = json.loads(task_body)
    with Session(db_engine) as session:
        row = session.scalars(select(MediaOutbox)).one()
        assert task == row.event and task_properties.message_id == str(row.event_id)
    source = task["payload"]["source"]
    original = clients["media"].get_object(Bucket=source["bucket"], Key=source["key"])[
        "Body"
    ]
    try:
        data = original.read()
        assert hashlib.sha256(data).hexdigest() == source["sha256"]
        assert len(data) == source["size_bytes"]
    finally:
        original.close()
    event = result_event(db_engine)
    clean = (FIXTURES / "sanitized.jpg").read_bytes()
    metadata = event["payload"]["sanitized"]
    clients["media"].put_object(Bucket="sanitized", Key=metadata["key"], Body=clean)
    publish_result(channels["media"], event)
    # The golden media boundary confirms its result before ACKing the task.
    channels["media"].basic_ack(task_method.delivery_tag)
    receiver = channels["backend-results"]
    method, _, body = get_message(receiver, "backend.results.1")

    class LostAck:
        def basic_ack(self, delivery_tag):
            assert snapshot(db_engine)[0] == "review_required"
            raise ConnectionError("connection lost after database commit")

    with pytest.raises(ConnectionError):
        handle_delivery(
            db_engine,
            load_validators(),
            LostAck(),
            method.delivery_tag,
            body,
            "backend.results.1",
        )
    committed = snapshot(db_engine)
    assert committed[0] == "review_required" and committed[3] == 1
    receiver.close()  # RabbitMQ requeues the actual unacknowledged message.
    receiver = receiver.connection.channel()
    receiver.confirm_delivery()
    method, _, body = get_message(receiver, "backend.results.1")
    assert method.redelivered
    handle_delivery(
        db_engine,
        load_validators(),
        receiver,
        method.delivery_tag,
        body,
        "backend.results.1",
    )
    assert snapshot(db_engine) == committed
    for role in ("api", "publisher"):
        assert (
            read_preview(
                clients[role],
                key=metadata["key"],
                expected_sha256=metadata["sha256"],
                expected_size=metadata["size_bytes"],
            )
            == clean
        )
    clients["media"].put_object(
        Bucket="sanitized", Key=metadata["key"], Body=bytes([clean[0] ^ 1]) + clean[1:]
    )
    with pytest.raises(ValueError, match="integrity mismatch"):
        read_preview(
            clients["api"],
            key=metadata["key"],
            expected_sha256=metadata["sha256"],
            expected_size=metadata["size_bytes"],
        )


async def test_transaction_rollback_reaches_real_retry_queue(
    db_engine, services, intake, monkeypatch
):
    from backend import media_results

    _, channels = services
    event = result_event(db_engine, "rejected")
    before = snapshot(db_engine)
    original = media_results.system_transition

    def fail_inside_transaction(*args):
        original(*args)
        raise RuntimeError("storage failure before database commit")

    publish_result(channels["media"], event)
    receiver = channels["backend-results"]
    method, _, body = get_message(receiver, "backend.results.1")
    with monkeypatch.context() as patch:
        patch.setattr(media_results, "system_transition", fail_inside_transaction)
        handle_delivery(
            db_engine,
            load_validators(),
            receiver,
            method.delivery_tag,
            body,
            "backend.results.1",
        )
    assert snapshot(db_engine) == before
    method, properties, body = get_message(receiver, "backend.results.2")
    assert properties.headers["x-death"][0]["reason"] == "expired"
    handle_delivery(
        db_engine,
        load_validators(),
        receiver,
        method.delivery_tag,
        body,
        "backend.results.2",
    )
    assert snapshot(db_engine)[0] == "rejected"
    assert snapshot(db_engine)[3] == 1  # processed_events only after successful commit


@pytest.mark.parametrize(
    "kind,status", [("rejected", "rejected"), ("failed", "processing_failed")]
)
async def test_terminal_result_once_and_approval_forbidden(
    db_engine, services, intake, kind, status
):
    _, channels = services
    event = result_event(db_engine, kind)
    receiver = channels["backend-results"]
    for _ in range(2):
        publish_result(channels["media"], event)
        method, _, body = get_message(receiver, "backend.results.1")
        handle_delivery(
            db_engine,
            load_validators(),
            receiver,
            method.delivery_tag,
            body,
            "backend.results.1",
        )
    state = snapshot(db_engine)
    assert state[0] == status and state[3] == 1 and state[6] == 0
    assert state[5] == (1 if kind == "rejected" else 0)
    moderator = uuid4()
    with Session(db_engine) as session, session.begin():
        session.add(
            PanelAccount(
                id=moderator,
                username="pipeline-moderator",
                password_hash=secrets.token_hex(32),
                active=True,
                role="moderator",
            )
        )
    with pytest.raises(DecisionConflict):
        decide_submission(
            db_engine,
            submission_id=intake[0],
            moderator_id=moderator,
            version=state[1],
            decision="approve",
        )
    assert snapshot(db_engine) == state


async def test_invalid_result_deadletters_digest_without_raw_body(
    db_engine, services, monkeypatch
):
    _, channels = services
    monkeypatch.setenv("BACKEND_TEST_DIAGNOSTIC_SECRET", secrets.token_urlsafe(24))
    body = json.dumps(
        {
            "event_type": "media.completed",
            "untrusted": os.environ["BACKEND_TEST_DIAGNOSTIC_SECRET"],
        }
    ).encode()
    channels["media"].basic_publish(
        exchange="vision.results",
        routing_key="media.completed",
        body=body,
        mandatory=True,
    )
    receiver = channels["backend-results"]
    method, _, delivered = get_message(receiver, "backend.results.1")
    handle_delivery(
        db_engine,
        load_validators(),
        receiver,
        method.delivery_tag,
        delivered,
        "backend.results.1",
    )
    method, _, diagnostic = get_message(channels["admin"], "backend.dlq")
    assert json.loads(diagnostic) == {
        "reason": "INVALID_RESULT",
        "queue": "backend.results.1",
        "body_sha256": hashlib.sha256(body).hexdigest(),
    }
    assert os.environ["BACKEND_TEST_DIAGNOSTIC_SECRET"].encode() not in diagnostic
    channels["admin"].basic_ack(method.delivery_tag)
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(ProcessedEvent)) == 0
    assert (
        channels["admin"]
        .queue_declare("backend.results.1", passive=True)
        .method.message_count
        == 0
    )


async def test_quarantine_gc_on_disposable_stack(services, source):
    clients, _ = services
    storage = clients["gc"]
    # Only the disposable project has the migrated public schema and GC grants.
    engine = create_engine(
        os.environ["BACKEND_TEST_DATABASE_URL"], hide_parameters=True
    )
    try:
        registered, photo = await start_intake(engine, services, source)
        duplicate, outcome = await photo()
        assert outcome == "duplicate"
        with psycopg.connect(
            host=engine.url.host,
            port=engine.url.port,
            dbname=engine.url.database,
            user="pipeline_gc",
            password=os.environ["POSTGRES_GC_PASSWORD"],
            autocommit=True,
        ) as db:
            assert db.execute("SHOW transaction_read_only").fetchone() == ("on",)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute("SELECT event FROM media_outbox")
            assert db.execute(
                "SELECT has_table_privilege('submissions', 'UPDATE')"
            ).fetchone() == (False,)
            bucket = "quarantine"
            key = storage.list_objects_v2(
                Bucket=bucket, Prefix=f"submissions/{duplicate}/"
            )["Contents"][0]["Key"]
            for method, kwargs in (
                ("get_object", {"Bucket": bucket, "Key": key}),
                ("put_object", {"Bucket": bucket, "Key": key, "Body": b"test"}),
                ("list_objects_v2", {"Bucket": "sanitized"}),
                ("delete_object", {"Bucket": "sanitized", "Key": key}),
                ("delete_object", {"Bucket": bucket, "Key": "unrelated"}),
            ):
                with pytest.raises(ClientError) as denied:
                    getattr(storage, method)(**kwargs)
                assert denied.value.response["Error"]["Code"] == "AccessDenied"
            for owner in (registered, uuid4()):
                clients["fetch"].put_object(
                    Bucket=bucket, Key=quarantine_key(owner, uuid4()), Body=b"test"
                )
            now = datetime.now(UTC)
            later = now + timedelta(hours=49)
            assert collect(db, storage, now=now, apply=True).candidates == 0
            preview = collect(db, storage, now=later)
            assert preview.scanned == 4 and preview.candidates == 1
            assert preview.attempted == preview.deleted == 0
            with engine.begin() as writer:
                writer.execute(
                    text("SELECT pg_advisory_xact_lock(:id)"),
                    {"id": quarantine_lock_id(duplicate)},
                )
                assert collect(db, storage, now=later, apply=True).attempted == 0
                writer.execute(text("SELECT pg_advisory_xact_lock(218, 1)"))
                assert collect(db, storage, now=later, apply=True).busy
            # Check each guard in isolation, restoring the real records between runs.
            with Session(engine, expire_on_commit=False) as session:
                asset = session.scalars(select(MediaAsset)).one()
                outbox = session.scalars(select(MediaOutbox)).one()
                operation = session.scalars(select(MediaOperation)).one()
                submission = session.get(Submission, duplicate)
                assert submission is not None
                for row, field, value in (
                    (asset, "quarantine_key", key),
                    (outbox, "event", {"payload": {"source": {"key": key}}}),
                    (operation, "submission_id", duplicate),
                    (submission, "status", "validating"),
                ):
                    original = getattr(row, field)
                    setattr(row, field, value)
                    session.commit()
                    assert collect(db, storage, now=later, apply=True).attempted == 0
                    setattr(row, field, original)
                    session.commit()
            report = collect(db, storage, now=later, apply=True)
            assert report.attempted == report.deleted == 1
            assert collect(db, storage, now=later, apply=True).attempted == 0
            remaining = storage.list_objects_v2(Bucket=bucket, Prefix="submissions/")
            assert len(remaining["Contents"]) == 3
            assert key not in {item["Key"] for item in remaining["Contents"]}
    finally:
        engine.dispose()
