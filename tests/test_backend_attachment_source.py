import io
from unittest.mock import AsyncMock

import pytest
from backend.database import Submission
from backend.fetcher import (
    FetchError,
    download_submission_attachment,
    resolve_message_attachment,
)
from maxapi.types import Message
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_fetcher import Response
from test_backend_fetcher import Session as FakeHttpSession
from test_backend_inbox import db_engine as db_engine
from test_backend_submissions import attachment_event, receive, store_for
from test_backend_submissions import campaign_id as campaign_id


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["image", "file"])
async def test_resolves_existing_message_after_consent(db_engine, campaign_id, kind):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True, mid="photo-1")
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    raw = attachment_event(kind)["message"]
    raw["body"]["mid"] = "photo-1"
    raw["recipient"]["chat_id"] = 2001
    raw["sender"]["user_id"] = 2001
    bot = AsyncMock()
    bot.get_message.return_value = Message.model_validate(raw)
    url = await resolve_message_attachment(
        bot,
        db_engine,
        submission_id=submission_id,
        source_id="domain",
        bot_id=1001,
        allowed_hosts=frozenset({"example.invalid"}),
    )
    assert url.startswith("https://example.invalid/")
    bot.get_message.assert_awaited_once_with("photo-1")
    for source_id, bot_id in [("other", 1001), ("domain", 999)]:
        with pytest.raises(FetchError, match="SOURCE_NOT_ELIGIBLE"):
            await resolve_message_attachment(
                bot,
                db_engine,
                submission_id=submission_id,
                source_id=source_id,
                bot_id=bot_id,
                allowed_hosts=frozenset({"example.invalid"}),
            )
    bot.get_message.assert_awaited_once()


@pytest.mark.anyio
async def test_consented_submission_streams_attachment(
    db_engine, campaign_id, monkeypatch
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True, mid="photo-1")
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    raw = attachment_event("image")["message"]
    raw["body"]["mid"] = "photo-1"
    raw["recipient"]["chat_id"] = 2001
    raw["sender"]["user_id"] = 2001
    bot = AsyncMock()
    bot.get_message.return_value = Message.model_validate(raw)
    http = FakeHttpSession([Response([b"synthetic", b"-bytes"])])
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: http)
    output = io.BytesIO()
    result = await download_submission_attachment(
        bot,
        db_engine,
        output,
        submission_id=submission_id,
        source_id="domain",
        bot_id=1001,
        allowed_hosts=frozenset({"example.invalid"}),
    )
    assert output.getvalue() == b"synthetic-bytes"
    assert result.size_bytes == len(output.getvalue())
    assert len(result.sha256) == 64


@pytest.mark.anyio
async def test_does_not_fetch_before_consent_or_for_another_bot(db_engine, campaign_id):
    store = store_for(db_engine, campaign_id)
    receive(store, photo=True, mid="photo-1")
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    bot = AsyncMock()
    for source, bot_id in [("domain", 1001), ("other", 1001), ("domain", 999)]:
        with pytest.raises(FetchError, match="SOURCE_NOT_ELIGIBLE"):
            await resolve_message_attachment(
                bot,
                db_engine,
                submission_id=submission_id,
                source_id=source,
                bot_id=bot_id,
                allowed_hosts=frozenset({"example.invalid"}),
            )
    bot.get_message.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["sender", "chat", "message", "extra", "url"])
async def test_rejects_mismatched_message_and_untrusted_url(
    db_engine, campaign_id, change
):
    store = store_for(db_engine, campaign_id)
    receive(store, "/start")
    receive(store, "/agree v1")
    receive(store, photo=True, mid="photo-1")
    with Session(db_engine) as session:
        submission_id = session.scalars(select(Submission.id)).one()
    raw = attachment_event("image")["message"]
    raw["body"]["mid"] = "photo-1"
    raw["recipient"]["chat_id"] = 2001
    raw["sender"]["user_id"] = 2001
    if change == "sender":
        raw["sender"]["user_id"] = 9999
    elif change == "chat":
        raw["recipient"]["chat_id"] = 9999
    elif change == "message":
        raw["body"]["mid"] = "different"
    elif change == "extra":
        raw["body"]["attachments"] *= 2
    else:
        raw["body"]["attachments"][0]["payload"]["url"] = "https://evil.invalid/x"
    bot = AsyncMock()
    bot.get_message.return_value = Message.model_validate(raw)
    with pytest.raises(FetchError):
        await resolve_message_attachment(
            bot,
            db_engine,
            submission_id=submission_id,
            source_id="domain",
            bot_id=1001,
            allowed_hosts=frozenset({"example.invalid"}),
        )
