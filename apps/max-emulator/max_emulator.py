"""Application entry point for the local MAX emulator."""

import os
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Any
from urllib.parse import urlsplit

from emulator_management import management_router
from emulator_max_api import bot_router, file_router
from emulator_models import MaxError
from emulator_state import State
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles

LOCAL_TOKEN = "local-emulator-token"
LEGACY_ERRORS = {"marker.invalid", "message.recipient", "chat.not.found"}


def _authorization(
    expected: str, scheme: str, header: str
) -> Callable[..., Coroutine[Any, Any, None]]:
    key_header = APIKeyHeader(name=header, scheme_name=scheme, auto_error=False)
    expected_bytes = expected.encode()

    async def authorize(value: Annotated[str | None, Depends(key_header)]):
        if value is None or not compare_digest(value.encode(), expected_bytes):
            raise HTTPException(401, "Invalid emulator token")

    return authorize


def _validate_origin(value: str | None, setting: str) -> str | None:
    if not value:
        return None
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or any(char.isspace() or char in "\\?#" for char in value)
        or parsed.port == 0
    ):
        raise ValueError(f"{setting} must be an HTTP(S) origin")
    return f"{parsed.scheme}://{parsed.netloc}"


def create_app(
    token: str | None = None,
    *,
    management_token: str | None = None,
    public_origin: str | None = None,
    witness_origin: str | None = None,
) -> FastAPI:
    expected_token = token or os.environ.get("MAX_EMULATOR_TOKEN") or LOCAL_TOKEN
    control_token = management_token or os.environ.get("MAX_EMULATOR_MANAGEMENT_TOKEN")
    origin = _validate_origin(
        public_origin or os.environ.get("MAX_EMULATOR_PUBLIC_ORIGIN"),
        "MAX_EMULATOR_PUBLIC_ORIGIN",
    )
    witness = _validate_origin(
        witness_origin or os.environ.get("MAX_EMULATOR_WITNESS_ORIGIN"),
        "MAX_EMULATOR_WITNESS_ORIGIN",
    )
    if control_token and control_token == expected_token:
        raise ValueError("MAX Bot API and management credentials must differ")
    if control_token and origin is None:
        raise ValueError(
            "Set MAX_EMULATOR_PUBLIC_ORIGIN when enabling extended management"
        )
    state = State(extended=bool(control_token), witness_origin=witness)
    bot_auth = _authorization(expected_token, "EmulatorToken", "Authorization")
    management_auth = (
        _authorization(control_token, "EmulatorManagementToken", "X-Emulator-Token")
        if control_token
        else bot_auth
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            state.fixtures.close()

    app = FastAPI(title="MAX emulator", lifespan=lifespan)

    @app.exception_handler(MaxError)
    async def max_error_handler(request: Request, error: MaxError):
        if not control_token and error.code in LEGACY_ERRORS:
            return JSONResponse({"detail": str(error)}, status_code=error.status)
        return JSONResponse(
            {"code": error.code, "message": str(error)}, status_code=error.status
        )

    app.include_router(bot_router(state, bot_auth, origin))
    app.include_router(file_router(state, origin))
    app.include_router(
        management_router(state, management_auth, origin, extended=bool(control_token))
    )
    app.mount(
        "/media",
        StaticFiles(directory=Path(__file__).parent / "assets"),
        name="media",
    )
    return app
