import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from backend.fetcher import FetchError
from backend.max_publisher import MaxPublisher, pending_publications, upload_image
from backend.publication import PublicationAttempt
from maxapi.enums import UploadType
from test_backend_inbox import db_engine as db_engine
from test_backend_publication import prepare_publication
from test_backend_submissions import campaign_id as campaign_id


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_pending_publications_filtered_by_source(db_engine, campaign_id):
    operation_id = prepare_publication(db_engine, campaign_id)
    assert pending_publications(db_engine, source_id="domain", bot_id=1001) == [
        operation_id
    ]
    assert pending_publications(db_engine, source_id="other", bot_id=1001) == []
    assert pending_publications(db_engine, source_id="domain", bot_id=99) == []


@pytest.mark.anyio
async def test_publisher_reads_sanitized_and_sends_only_confirmed_post(monkeypatch):
    image = b"synthetic-image"
    storage, bot = Mock(), AsyncMock()
    storage.get_object.return_value = {
        "Body": io.BytesIO(image),
        "ContentLength": len(image),
    }
    bot.get_upload_url.return_value = SimpleNamespace(
        url="https://upload.example.org/x"
    )
    bot.send_message.return_value = SimpleNamespace(
        message=SimpleNamespace(body=SimpleNamespace(mid="message-1"))
    )
    upload = AsyncMock(return_value="synthetic-upload-result")
    monkeypatch.setattr("backend.max_publisher.upload_image", upload)
    monkeypatch.setattr("backend.max_publisher.asyncio.sleep", AsyncMock())
    attempt = PublicationAttempt(
        uuid4(),
        uuid4(),
        "submissions/test/file.jpg",
        hashlib.sha256(image).hexdigest(),
        len(image),
    )
    publisher = MaxPublisher(
        bot, storage, chat_id=123, upload_hosts=frozenset({"upload.example.org"})
    )
    assert await publisher.send(attempt) == "message-1"
    storage.get_object.assert_called_once_with(
        Bucket="sanitized", Key=attempt.sanitized_key
    )
    bot.get_upload_url.assert_awaited_once_with(UploadType.IMAGE)
    upload.assert_awaited_once_with(
        "https://upload.example.org/x",
        image,
        allowed_hosts=publisher.upload_hosts,
        emulator_origin=None,
    )
    assert bot.send_message.await_args.kwargs["chat_id"] == 123
    assert bot.send_message.await_args.kwargs["attachments"][0].type == UploadType.IMAGE


@pytest.mark.anyio
async def test_corrupt_sanitized_image_never_reaches_max():
    storage, bot = Mock(), AsyncMock()
    storage.get_object.return_value = {"Body": io.BytesIO(b"wrong"), "ContentLength": 5}
    attempt = PublicationAttempt(
        uuid4(),
        uuid4(),
        "submissions/test/file.jpg",
        hashlib.sha256(b"right").hexdigest(),
        5,
    )
    with pytest.raises(ValueError):
        await MaxPublisher(bot, storage, chat_id=123, upload_hosts=frozenset()).send(
            attempt
        )
    bot.get_upload_url.assert_not_awaited()
    bot.send_message.assert_not_awaited()


class UploadResponse:
    def __init__(self, value, status=200):
        self.content = self
        self.value = value
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self, size):
        data, self.value = self.value[:size], self.value[size:]
        return data


class UploadSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


@pytest.mark.anyio
async def test_upload_validates_host_disables_redirects_and_parses_token(monkeypatch):
    value = json.dumps({"photos": {"1": {"token": "synthetic-upload-result"}}}).encode()
    session = UploadSession(UploadResponse(value))
    monkeypatch.setattr(
        "backend.max_publisher.aiohttp.ClientSession", lambda **kwargs: session
    )
    assert (
        await upload_image(
            "https://upload.example.org/x",
            b"image",
            allowed_hosts=frozenset({"upload.example.org"}),
        )
        == "synthetic-upload-result"
    )
    assert session.calls[0][1]["allow_redirects"] is False
    with pytest.raises(FetchError):
        await upload_image(
            "https://evil.invalid/x",
            b"image",
            allowed_hosts=frozenset({"upload.example.org"}),
        )
    assert len(session.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value,status", [(b"{}", 200), (b"x" * 65537, 200), (b"{}", 302)]
)
async def test_upload_rejects_bad_response_without_repeating_request(
    monkeypatch, value, status
):
    session = UploadSession(UploadResponse(value, status=status))
    monkeypatch.setattr(
        "backend.max_publisher.aiohttp.ClientSession", lambda **kwargs: session
    )
    with pytest.raises(ValueError, match="MAX image upload failed"):
        await upload_image(
            "https://upload.example.org/x",
            b"image",
            allowed_hosts=frozenset({"upload.example.org"}),
        )
    assert len(session.calls) == 1
