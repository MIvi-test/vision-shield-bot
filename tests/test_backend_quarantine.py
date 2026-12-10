import hashlib
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from backend.database import MediaAsset, MediaOutbox, Submission
from backend.fetcher import DownloadedFile
from backend.quarantine import eligible_submissions, quarantine_submission
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import campaign_id as campaign_id
from test_backend_submissions import receive, store_for


@pytest.fixture
def anyio_backend():
    return "asyncio"


def submission(engine):
    with Session(engine) as session:
        return session.scalars(select(Submission.id)).one()


@pytest.mark.anyio
async def test_quarantine_upload_registration_and_repeat(
    db_engine, campaign_id, monkeypatch
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    submission_id = submission(db_engine)
    payload = b"synthetic-image"

    async def download(bot, engine, destination, **kwargs):
        destination.write(payload)
        return DownloadedFile(len(payload), hashlib.sha256(payload).hexdigest())

    monkeypatch.setattr("backend.quarantine.download_submission_attachment", download)
    client, bot = Mock(), AsyncMock()
    uploaded = []

    def put(**kwargs):
        uploaded.append((kwargs["Key"], kwargs["Body"].read(), kwargs["IfNoneMatch"]))

    client.put_object.side_effect = put

    async def process():
        return await quarantine_submission(
            db_engine,
            bot,
            client,
            submission_id=submission_id,
            source_id="domain",
            bot_id=1001,
            allowed_hosts=frozenset({"example.invalid"}),
        )

    assert await process() == "registered"
    assert await process() == "not_eligible"
    assert len(uploaded) == 1 and uploaded[0][1:] == (payload, "*")
    with Session(db_engine) as session:
        asset = session.scalars(select(MediaAsset)).one()
        outbox = session.scalars(select(MediaOutbox)).one()
        assert uploaded[0][0] == asset.quarantine_key
        assert outbox.event["payload"]["source"]["key"] == asset.quarantine_key
    assert eligible_submissions(db_engine, source_id="domain", bot_id=1001) == []


@pytest.mark.anyio
async def test_upload_failure_does_not_create_media_task(
    db_engine, campaign_id, monkeypatch
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True)
    submission_id = submission(db_engine)

    async def download(bot, engine, destination, **kwargs):
        destination.write(b"x")
        return DownloadedFile(1, hashlib.sha256(b"x").hexdigest())

    monkeypatch.setattr("backend.quarantine.download_submission_attachment", download)
    client = Mock()
    client.put_object.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await quarantine_submission(
            db_engine,
            AsyncMock(),
            client,
            submission_id=submission_id,
            source_id="domain",
            bot_id=1001,
            allowed_hosts=frozenset(),
        )
    with Session(db_engine) as session:
        assert session.scalars(select(MediaOutbox)).first() is None
        assert session.scalars(select(MediaAsset)).first() is None


@pytest.mark.anyio
async def test_requires_consent_and_correct_source(db_engine, campaign_id, monkeypatch):
    store = store_for(db_engine, campaign_id)
    receive(store, photo=True)
    submission_id = submission(db_engine)
    downloader = AsyncMock()
    monkeypatch.setattr("backend.quarantine.download_submission_attachment", downloader)
    client = Mock()
    for source, bot_id in [("domain", 1001), ("other", 1001), ("domain", 999)]:
        assert (
            await quarantine_submission(
                db_engine,
                AsyncMock(),
                client,
                submission_id=submission_id,
                source_id=source,
                bot_id=bot_id,
                allowed_hosts=frozenset(),
            )
            == "not_eligible"
        )
    downloader.assert_not_awaited()
    client.put_object.assert_not_called()


@pytest.mark.anyio
async def test_advisory_lock_blocks_parallel_attempt(db_engine):
    operation = uuid4()
    from sqlalchemy import text

    key = int.from_bytes(operation.bytes[:8], "big", signed=True)
    with db_engine.connect() as connection:
        assert connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
        )
        connection.commit()
        try:
            assert (
                await quarantine_submission(
                    db_engine,
                    AsyncMock(),
                    Mock(),
                    submission_id=operation,
                    source_id="domain",
                    bot_id=1001,
                    allowed_hosts=frozenset(),
                )
                == "busy"
            )
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            connection.commit()
