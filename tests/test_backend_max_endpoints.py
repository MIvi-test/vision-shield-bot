import io
from unittest.mock import Mock

import pytest
from backend.fetcher import (
    FetchError,
    checked_attachment_url,
    configured_attachment_access,
    download_attachment,
)
from backend.max_endpoints import MockOrigin, configured_mock_origin, mock_api_url
from backend.max_publisher import upload_image


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def origin(monkeypatch):
    monkeypatch.setenv("MAX_MODE", "mock")
    monkeypatch.setenv("MAX_API_BASE_URL", "http://127.0.0.1:19081")
    return configured_mock_origin()


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:19081",
        "http://example.org",
        "http://169.254.169.254",
        "http://127.0.0.1:0",
        "http://127.0.0.1:bad",
        "http://localhost/path",
        "http://localhost/?query=1",
        "http://localhost/#fragment",
        "http://localhost/\n",
        "http://localhost\\",
        "http://user@localhost",
        "http://localhost:65536",
    ],
)
def test_invalid_mock_base_is_rejected(monkeypatch, value):
    monkeypatch.setenv("MAX_API_BASE_URL", value)
    with pytest.raises(ValueError):
        mock_api_url()


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1:19082/file",
        "http://localhost:19081/file",
        "https://127.0.0.1:19081/file",
        "http://127.0.0.1:19081.evil.example/file",
        "http://max-emulator:8080/file",
        "http://127.0.0.2:19081/file",
        "http://169.254.169.254/latest/meta-data",
        "https://public.example/file",
        "http://user@127.0.0.1:19081/file",
        "http://127.0.0.1:19081/file#fragment",
        "http://127.0.0.1:19081/file\n",
        "http://127.0.0.1:19081/a\\b",
    ],
)
def test_mock_access_is_one_exact_origin(origin, value):
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        checked_attachment_url(value, frozenset({"public.example"}), origin)


def test_mock_settings_ignore_real_hosts_and_allow_only_configured_origin(
    monkeypatch, origin
):
    monkeypatch.setenv("BACKEND_ATTACHMENT_HOSTS", "media.example.org")
    hosts, configured = configured_attachment_access("BACKEND_ATTACHMENT_HOSTS")
    assert hosts == frozenset() and configured == origin
    url = "http://127.0.0.1:19081/fixture-media/test?key=synthetic"
    assert checked_attachment_url(url, hosts, configured) == url
    with pytest.raises(ValueError):
        MockOrigin("http://127.0.0.1:19082")


def test_real_mode_ignores_emulator_settings(monkeypatch):
    monkeypatch.setenv("MAX_MODE", "polling")
    monkeypatch.setenv("MAX_API_BASE_URL", "http://127.0.0.1:19081")
    monkeypatch.setenv("BACKEND_ATTACHMENT_HOSTS", "media.example.org")
    hosts, configured = configured_attachment_access("BACKEND_ATTACHMENT_HOSTS")
    assert hosts == frozenset({"media.example.org"}) and configured is None
    with pytest.raises(FetchError):
        checked_attachment_url("http://127.0.0.1:19081/file", hosts, configured)
    with pytest.raises(ValueError):
        MockOrigin("http://127.0.0.1:19081")
    monkeypatch.delenv("BACKEND_ATTACHMENT_HOSTS")
    with pytest.raises(ValueError, match="BACKEND_ATTACHMENT_HOSTS"):
        configured_attachment_access("BACKEND_ATTACHMENT_HOSTS")


@pytest.mark.anyio
async def test_real_mode_rejects_stale_mock_object_before_network(monkeypatch, origin):
    monkeypatch.setenv("MAX_MODE", "polling")
    connector = Mock(side_effect=AssertionError("Network must not start"))
    monkeypatch.setattr("backend.fetcher.aiohttp.TCPConnector", connector)
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await download_attachment(
            "http://127.0.0.1:19081/file",
            io.BytesIO(),
            allowed_hosts=frozenset(),
            emulator_origin=origin,
        )
    with pytest.raises(FetchError, match="SOURCE_NOT_ALLOWED"):
        await upload_image(
            "http://127.0.0.1:19081/uploadImage?r=test",
            b"test",
            allowed_hosts=frozenset(),
            emulator_origin=origin,
        )
    connector.assert_not_called()


def test_unknown_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("MAX_MODE", "webhook")
    with pytest.raises(ValueError, match="MAX_MODE"):
        configured_mock_origin()
