"""Keep the local emulator origin separate from real MAX network policy."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit


def mock_api_url() -> str:
    value = os.getenv("MAX_API_BASE_URL", "http://127.0.0.1:8081")
    address = urlsplit(value)
    if (
        address.scheme != "http"
        or address.hostname not in {"localhost", "127.0.0.1", "::1", "max-emulator"}
        or address.port == 0
        or address.username is not None
        or address.password is not None
        or address.path not in {"", "/"}
        or address.query
        or address.fragment
        or any(ord(char) < 33 or ord(char) == 127 or char == "\\" for char in value)
    ):
        raise ValueError("Укажите локальный HTTP-адрес эмулятора без пути")
    return value.rstrip("/")


def endpoint_origin(value: str) -> tuple[str, str | None, int]:
    address = urlsplit(value)
    return address.scheme, address.hostname, address.port or 80


@dataclass(frozen=True)
class MockOrigin:
    origin: str

    def __post_init__(self) -> None:
        self.require_mock()

    def require_mock(self) -> None:
        if os.getenv("MAX_MODE", "mock") != "mock":
            raise ValueError("Emulator file access requires MAX_MODE=mock")
        if endpoint_origin(self.origin) != endpoint_origin(mock_api_url()):
            raise ValueError("Emulator origin must match MAX_API_BASE_URL")
        address = urlsplit(self.origin)
        if (
            address.path not in {"", "/"}
            or address.port == 0
            or any(
                ord(char) < 33 or ord(char) == 127 or char == "\\"
                for char in self.origin
            )
            or address.username is not None
            or address.password is not None
            or address.query
            or address.fragment
        ):
            raise ValueError("Invalid emulator origin")

    def check(self, value: str) -> str:
        self.require_mock()
        address = urlsplit(value)
        if (
            endpoint_origin(value) != endpoint_origin(self.origin)
            or address.port == 0
            or address.username is not None
            or address.password is not None
            or address.fragment
            or any(ord(char) < 33 or ord(char) == 127 or char == "\\" for char in value)
        ):
            raise ValueError("Attachment must use the configured emulator origin")
        return value


def configured_mock_origin() -> MockOrigin | None:
    mode = os.getenv("MAX_MODE", "mock")
    if mode == "polling":
        return None
    if mode != "mock":
        raise ValueError("MAX_MODE: mock или polling")
    return MockOrigin(mock_api_url())
