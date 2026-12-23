"""Backend adapter acceptance against S2-12/S2-13; no production media stub."""

import asyncio
import hashlib
import io
import json
import os
import secrets
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4, uuid5

import httpx
import pytest
import uvicorn
from backend.database import (
    DecisionNotification,
    MediaOperation,
    MediaOutbox,
    PanelAccount,
    PublicationOperation,
    Submission,
)
from backend.decision_delivery import deliver_decision
from backend.durable_polling import DurablePollingBot
from backend.fetcher import FetchError, download_attachment
from backend.inbox import InboxStore
from backend.max_endpoints import configured_mock_origin
from backend.max_publisher import MaxPublisher, upload_image
from backend.media_results import apply_result, load_validators, validate_result
from backend.moderation import decide_submission
from backend.passwords import password_hash
from backend.polling import create_bot
from backend.publication import PublicationRecipient, deliver_publication
from backend.quarantine import quarantine_submission
from backend.rate_limit import LimitResult
from backend.submissions import register_campaign
from backend_test_database import db_engine as db_engine
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_publication import prepare_publication
from test_backend_submissions import campaign_id as campaign_id

pytest.importorskip(
    "emulator_fixtures",
    reason="S2 emulator requires PR #37; see docs/results/s2-backend-emulator.md",
)
pytestmark = pytest.mark.anyio
FIXTURES = Path(__file__).parent / "fixtures/backend/s2-adapter"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def live_app(factory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(factory(origin), log_level="critical", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)


@dataclass
class EmulatorContext:
    origin: str
    management: httpx.AsyncClient
    file_auth: list[bool]
    witness_hits: list[bool]

    async def file(self):
        response = await self.management.post(
            "/__test__/files",
            params={"name": "original.png"},
            content=(FIXTURES / "original.png").read_bytes(),
            headers={"Content-Type": "image/png"},
        )
        return response.raise_for_status().json()


@pytest.fixture
async def emulator(monkeypatch):
    monkeypatch.setenv("MAX_MODE", "mock")
    monkeypatch.setenv("MAX_EMULATOR_TOKEN", secrets.token_urlsafe(24))
    monkeypatch.setenv("MAX_EMULATOR_MANAGEMENT_TOKEN", secrets.token_urlsafe(24))
    # A configured real credential must not be sent to the emulator.
    monkeypatch.setenv("MAX_BOT_TOKEN", secrets.token_urlsafe(24))
    file_auth, witness_hits = [], []
    witness = FastAPI()

    @witness.get("/witness")
    async def observe():
        witness_hits.append(True)
        return {}

    async with live_app(lambda origin: witness) as witness_origin:

        def factory(origin):
            app = cast(Any, import_module("max_emulator")).create_app(
                token=os.environ["MAX_EMULATOR_TOKEN"],
                management_token=os.environ["MAX_EMULATOR_MANAGEMENT_TOKEN"],
                public_origin=origin,
                witness_origin=witness_origin,
            )

            @app.middleware("http")
            async def observe_file_headers(request: Request, call_next):
                if request.url.path.startswith(
                    ("/fixture-media/", "/uploaded-media/", "/uploadImage")
                ):
                    file_auth.append(
                        "authorization" in request.headers
                        or "x-emulator-token" in request.headers
                    )
                return await call_next(request)

            return app

        async with live_app(factory) as origin:
            monkeypatch.setenv("MAX_API_BASE_URL", origin)
            async with httpx.AsyncClient(
                base_url=origin,
                headers={
                    "X-Emulator-Token": os.environ["MAX_EMULATOR_MANAGEMENT_TOKEN"]
                },
            ) as management:
                yield EmulatorContext(origin, management, file_auth, witness_hits)


class ObjectBoundary:
    """Only the test supplies a golden media result; quarantine is write-only."""

    def __init__(self):
        self.quarantine = {}
        self.sanitized = {}

    def put_object(self, **kwargs):
        assert kwargs["Bucket"] == "quarantine" and kwargs["IfNoneMatch"] == "*"
        assert kwargs["Key"] not in self.quarantine
        self.quarantine[kwargs["Key"]] = kwargs["Body"].read()

    def get_object(self, **kwargs):
        assert kwargs["Bucket"] == "sanitized"
        value = self.sanitized[kwargs["Key"]]
        return {"Body": io.BytesIO(value), "ContentLength": len(value)}


def apply_golden_media_result(engine, storage):
    """This is a contract fixture, not evidence that S2-04 is implemented."""
    with Session(engine) as session:
        outbox = session.scalars(select(MediaOutbox)).one()
        event = json.loads(
            (
                Path(__file__).parents[1]
                / "packages/contracts/events/examples/media.completed.webp.json"
            ).read_text()
        )
        event.update(
            event_id=str(uuid5(outbox.operation_id, "media-worker.result")),
            operation_id=str(outbox.operation_id),
            causation_id=str(outbox.event_id),
            submission_id=outbox.event["submission_id"],
            correlation_id=outbox.event["submission_id"],
        )
        event["payload"]["asset_id"] = outbox.event["payload"]["asset_id"]
        event["payload"]["original"].update(
            detected_format="png", width=512, height=512
        )
        clean = (FIXTURES / "sanitized.jpg").read_bytes()
        target = outbox.event["payload"]["target"]["key"]
        event["payload"]["sanitized"].update(
            key=target,
            sha256=hashlib.sha256(clean).hexdigest(),
            size_bytes=len(clean),
            width=512,
            height=512,
        )
    storage.sanitized[target] = clean
    assert (
        apply_result(
            engine, validate_result(json.dumps(event).encode(), load_validators())
        )
        == "applied"
    )


async def test_sdk_consent_fetch_publication_and_notification(db_engine, emulator):
    management = emulator.management
    (
        await management.post("/__test__/users", json={"user_id": 2001})
    ).raise_for_status()
    (
        await management.post(
            "/__test__/channels",
            json={"chat_id": -2001, "title": "Synthetic adapter channel"},
        )
    ).raise_for_status()
    file = await emulator.file()
    with Session(db_engine) as session, session.begin():
        campaign = register_campaign(
            session, "adapter-s2", "v1", "Синтетические правила теста"
        )
    bot = create_bot()
    storage = ObjectBoundary()
    source = "adapter-" + uuid4().hex
    identity = await bot.get_me()
    store = InboxStore(db_engine, source, identity.user_id, campaign_id=campaign)
    adapter = DurablePollingBot(bot, store)
    origin = configured_mock_origin()

    async def receive(**kwargs):
        (
            await management.post(
                "/__test__/events",
                json={
                    "events": [{"type": "message_created", "user_id": 2001, **kwargs}]
                },
            )
        ).raise_for_status()
        await adapter.poll_once(timeout=0)

    try:
        await receive(text="/start")
        await receive(file_id=file["file_id"])
        with Session(db_engine) as session:
            submission_id = session.scalars(select(Submission.id)).one()

        async def fetch():
            return await quarantine_submission(
                db_engine,
                bot,
                storage,
                submission_id=submission_id,
                source_id=source,
                bot_id=identity.user_id,
                allowed_hosts=frozenset(),
                emulator_origin=origin,
            )

        assert await fetch() == "not_eligible"
        assert not storage.quarantine and not emulator.file_auth
        await receive(text="/agree v1")
        assert await fetch() == "registered"
        assert await fetch() == "not_eligible"
        assert list(storage.quarantine.values()) == [
            (FIXTURES / "original.png").read_bytes()
        ]
        apply_golden_media_result(db_engine, storage)
        moderator_id = uuid4()
        with Session(db_engine) as session, session.begin():
            session.add(
                PanelAccount(
                    id=moderator_id,
                    username="adapter-moderator",
                    password_hash=password_hash(secrets.token_urlsafe(24)),
                    role="moderator",
                    active=True,
                )
            )
            version = session.execute(
                select(Submission.version).where(Submission.id == submission_id)
            ).scalar_one()
        decide_submission(
            db_engine,
            submission_id=submission_id,
            moderator_id=moderator_id,
            version=version,
            decision="approve",
        )
        with Session(db_engine) as session:
            operation_id = session.scalars(select(PublicationOperation.id)).one()
            notification_id = session.scalars(select(DecisionNotification.id)).one()
        limiter = Mock()
        limiter.check.return_value = LimitResult(True, 0)
        publisher = MaxPublisher(
            bot,
            storage,
            chat_id=-2001,
            upload_hosts=frozenset(),
            emulator_origin=origin,
        )
        recipient = PublicationRecipient(source, identity.user_id, -2001)
        assert (
            await deliver_publication(
                db_engine,
                operation_id,
                publisher.send_prepared,
                prepare=publisher.prepare,
                limiter=limiter,
                recipient=recipient,
            )
            == "sent"
        )
        assert (
            await deliver_publication(
                db_engine,
                operation_id,
                publisher.send_prepared,
                prepare=publisher.prepare,
                limiter=limiter,
                recipient=recipient,
            )
            == "not_claimed"
        )
        history = (
            (await management.get("/__test__/channels/-2001/messages"))
            .raise_for_status()
            .json()["messages"]
        )
        assert len(history) == 1
        photo_url = history[0]["body"]["attachments"][0]["payload"]["url"]
        async with httpx.AsyncClient() as files:
            published = (await files.get(photo_url)).raise_for_status().content
        assert published == (FIXTURES / "sanitized.jpg").read_bytes()
        assert published != (FIXTURES / "original.png").read_bytes()
        for expected in ["sent", "not_claimed"]:
            assert (
                await deliver_decision(
                    bot,
                    db_engine,
                    limiter,
                    notification_id,
                    source_id=source,
                    bot_id=identity.user_id,
                )
                == expected
            )
        outgoing = (
            (await management.get("/__test__/outgoing"))
            .raise_for_status()
            .json()["messages"]
        )
        assert (
            sum(
                str(submission_id) in message["body"]["text"]
                and "одобрена" in message["body"]["text"]
                for message in outgoing
            )
            == 1
        )
        assert len(emulator.file_auth) == 3 and not any(emulator.file_auth)
    finally:
        await bot.close_session()


@pytest.mark.parametrize(
    "phase, action, posts, sends, expected",
    [
        ("before_effect", {"type": "attachment_not_ready"}, 1, 2, "sent"),
        (
            "before_effect",
            {"type": "timeout", "delay_ms": 20},
            0,
            1,
            "publication_unknown",
        ),
        (
            "after_effect",
            {"type": "timeout", "delay_ms": 20},
            1,
            1,
            "publication_unknown",
        ),
        ("before_effect", {"type": "rate_limited"}, 0, 1, "publication_unknown"),
        (
            "after_effect",
            {"type": "rate_limited", "retry_after": 3},
            1,
            1,
            "publication_unknown",
        ),
    ],
)
async def test_publisher_with_s2_fault_profile(
    db_engine, campaign_id, emulator, phase, action, posts, sends, expected
):
    pytest.importorskip("emulator_faults", reason="Fault profiles require PR #41")
    chat_id = -2001
    management = emulator.management
    (
        await management.post(
            "/__test__/channels", json={"chat_id": chat_id, "title": "Synthetic faults"}
        )
    ).raise_for_status()
    (
        await management.put(
            "/__test__/fault-profile",
            json={
                "version": 1,
                "seed": 0,
                "rules": [
                    {
                        "id": "publisher-test",
                        "enabled": True,
                        "phase": phase,
                        "match": {"operation": "send_message", "chat_id": chat_id},
                        "max_triggers": 1,
                        "action": action,
                    }
                ],
            },
        )
    ).raise_for_status()

    operation_id = prepare_publication(db_engine, campaign_id)
    image = (FIXTURES / "sanitized.jpg").read_bytes()
    storage = ObjectBoundary()
    with Session(db_engine) as session, session.begin():
        operation = session.get_one(PublicationOperation, operation_id)
        media = session.get_one(MediaOperation, operation.media_operation_id)
        media.sanitized_sha256 = hashlib.sha256(image).hexdigest()
        media.sanitized_size = len(image)
        storage.sanitized[media.target_key] = image

    limiter = Mock()
    limiter.check.return_value = LimitResult(True, 0)
    bot = create_bot()
    publisher = MaxPublisher(
        bot,
        storage,
        chat_id=chat_id,
        upload_hosts=frozenset(),
        emulator_origin=configured_mock_origin(),
    )
    recipient = PublicationRecipient("fault-test", 1001, chat_id)
    try:
        for result in (expected, "not_claimed"):
            assert (
                await deliver_publication(
                    db_engine,
                    operation_id,
                    publisher.send_prepared,
                    prepare=publisher.prepare,
                    limiter=limiter,
                    recipient=recipient,
                )
                == result
            )
    finally:
        await bot.close_session()
    assert limiter.check.call_count == sends
    assert emulator.file_auth == [False]
    with Session(db_engine) as session:
        assert session.get_one(PublicationOperation, operation_id).state == expected
    history = (
        (await management.get(f"/__test__/channels/{chat_id}/messages"))
        .raise_for_status()
        .json()["messages"]
    )
    assert len(history) == posts


async def test_mock_redirect_and_real_mode_never_contact_witness(emulator, monkeypatch):
    file = await emulator.file()
    (
        await emulator.management.put(
            f"/__test__/files/{file['file_id']}/profile", json={"redirect": "witness"}
        )
    ).raise_for_status()
    origin = configured_mock_origin()
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await download_attachment(
            file["url"], io.BytesIO(), allowed_hosts=frozenset(), emulator_origin=origin
        )
    assert len(emulator.file_auth) == 1 and not emulator.witness_hits
    monkeypatch.setenv("MAX_MODE", "polling")
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await download_attachment(
            file["url"], io.BytesIO(), allowed_hosts=frozenset(), emulator_origin=origin
        )
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await upload_image(
            emulator.origin + "/uploadImage?r=synthetic",
            b"test",
            allowed_hosts=frozenset(),
            emulator_origin=origin,
        )
    assert len(emulator.file_auth) == 1 and not emulator.witness_hits
