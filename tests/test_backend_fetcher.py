import hashlib
import io
import socket
from unittest.mock import patch

import pytest
from backend.fetcher import FetchError, PublicResolver, checked_url, download_attachment

HOSTS = frozenset({"media.example.org"})


@pytest.mark.parametrize(
    "url",
    [
        "http://media.example.org/file",
        "https://media.example.org.evil.test/file",
        "https://media.example.org@evil.test/file",
        "https://media.example.org:444/file",
        "https://media.example.org/file#fragment",
        "https://127.0.0.1/file",
    ],
)
def test_rejects_unsafe_urls(url):
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        checked_url(url, HOSTS)


@pytest.mark.anyio
@pytest.mark.parametrize("forbidden_ip", ["127.0.0.1", "224.0.0.1", "169.254.169.254"])
async def test_resolver_rejects_private_result_among_public_answers(forbidden_ip):
    records = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (forbidden_ip, 443)),
    ]
    with patch("asyncio.get_running_loop") as get_loop:

        async def resolve(*args, **kwargs):
            return records

        get_loop.return_value.getaddrinfo = resolve
        with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
            await PublicResolver().resolve("media.example.org", 443)


class Response:
    def __init__(self, chunks, *, status=200, headers=None, length=None):
        self.chunks, self.status = chunks, status
        self.headers = headers or {}
        self.content_length = length
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append(url)
        return next(self.responses)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_streams_and_hashes_with_limit(monkeypatch):
    session = Session([Response([b"abc", b"def"])])
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    output = io.BytesIO()
    result = await download_attachment(
        "https://media.example.org/file", output, allowed_hosts=HOSTS, max_bytes=6
    )
    assert output.getvalue() == b"abcdef"
    assert result.sha256 == hashlib.sha256(b"abcdef").hexdigest()
    assert result.size_bytes == 6


@pytest.mark.anyio
async def test_stream_stops_at_limit_without_content_length(monkeypatch):
    session = Session([Response([b"1234", b"5678"])])
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    output = io.BytesIO()
    with pytest.raises(FetchError, match="FILE_TOO_LARGE"):
        await download_attachment(
            "https://media.example.org/file", output, allowed_hosts=HOSTS, max_bytes=6
        )
    assert output.getvalue() == b"1234"


@pytest.mark.anyio
async def test_redirect_is_checked_before_connecting(monkeypatch):
    session = Session(
        [Response([], status=302, headers={"Location": "https://127.0.0.1/"})]
    )
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await download_attachment(
            "https://media.example.org/file", io.BytesIO(), allowed_hosts=HOSTS
        )
    assert len(session.calls) == 1


@pytest.mark.anyio
async def test_allowed_redirect_and_declared_length_limit(monkeypatch):
    session = Session(
        [
            Response([], status=302, headers={"Location": "/next"}),
            Response([b"123456"], length=6),
        ]
    )
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    output = io.BytesIO()
    with pytest.raises(FetchError, match="FILE_TOO_LARGE"):
        await download_attachment(
            "https://media.example.org/file", output, allowed_hosts=HOSTS, max_bytes=5
        )
    assert session.calls[-1] == "https://media.example.org/next"
    assert output.getvalue() == b""


@pytest.mark.anyio
async def test_rejects_encoded_transfer(monkeypatch):
    session = Session([Response([b"data"], headers={"Content-Encoding": "gzip"})])
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    with pytest.raises(FetchError, match="ATTACHMENT_UNAVAILABLE"):
        await download_attachment(
            "https://media.example.org/file", io.BytesIO(), allowed_hosts=HOSTS
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,code,permanent",
    [
        (400, "ATTACHMENT_INVALID", True),
        (404, "ATTACHMENT_NOT_FOUND", True),
        (410, "ATTACHMENT_NOT_FOUND", True),
        (413, "FILE_TOO_LARGE", True),
        (415, "ATTACHMENT_INVALID", True),
        (429, "ATTACHMENT_UNAVAILABLE", False),
        (503, "ATTACHMENT_UNAVAILABLE", False),
    ],
)
async def test_http_failure_classification_preserves_actual_reason(
    monkeypatch, status, code, permanent
):
    session = Session([Response([], status=status)])
    monkeypatch.setattr("backend.fetcher.aiohttp.ClientSession", lambda **kw: session)
    with pytest.raises(FetchError) as error:
        await download_attachment(
            "https://media.example.org/file", io.BytesIO(), allowed_hosts=HOSTS
        )
    assert error.value.code == code
    assert error.value.permanent is permanent
    assert len(session.calls) == 1
