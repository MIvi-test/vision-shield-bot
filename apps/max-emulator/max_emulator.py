"""Application entry point for the local MAX emulator."""

import os
from collections.abc import Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Any
from urllib.parse import urlsplit

from emulator_fault_api import ProfileBodyLimit, fault_router
from emulator_fault_store import encode_profile, load_profile
from emulator_faults import Engine
from emulator_management import management_router
from emulator_max_api import bot_router, file_router
from emulator_models import ErrorResponse, MaxError
from emulator_state import State
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from starlette.exceptions import HTTPException


def _authorization(
    expected: str, scheme: str, header: str
) -> Callable[..., Coroutine[Any, Any, None]]:
    key_header = APIKeyHeader(name=header, scheme_name=scheme, auto_error=False)
    expected_bytes = expected.encode()

    async def authorize(value: Annotated[str | None, Depends(key_header)]):
        if value is None or not compare_digest(value.encode(), expected_bytes):
            raise MaxError(401, "auth.invalid", "Invalid emulator token")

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
    environment: Mapping[str, str] = os.environ,
) -> FastAPI:
    expected_token = token or environment.get("MAX_EMULATOR_TOKEN")
    control_token = management_token or environment.get("MAX_EMULATOR_MANAGEMENT_TOKEN")
    if not expected_token:
        raise ValueError("Set MAX_EMULATOR_TOKEN")
    if not control_token:
        raise ValueError("Set MAX_EMULATOR_MANAGEMENT_TOKEN")
    if control_token == expected_token:
        raise ValueError("MAX Bot API and management credentials must differ")
    origin = _validate_origin(
        public_origin or environment.get("MAX_EMULATOR_PUBLIC_ORIGIN"),
        "MAX_EMULATOR_PUBLIC_ORIGIN",
    )
    witness = _validate_origin(
        witness_origin or environment.get("MAX_EMULATOR_WITNESS_ORIGIN"),
        "MAX_EMULATOR_WITNESS_ORIGIN",
    )
    if origin is None:
        raise ValueError("Set MAX_EMULATOR_PUBLIC_ORIGIN")
    engine = Engine()
    filename = environment.get("MAX_EMULATOR_PROFILE")
    path = Path(filename) if filename else None
    if environment.get("MAX_EMULATOR_LOAD_PROFILE") == "1":
        if path is None:
            raise ValueError("Set MAX_EMULATOR_PROFILE")
        initial = load_profile(path)
        encode_profile(initial)
        engine.install(initial)
    state = State(witness_origin=witness)
    bot_auth = _authorization(expected_token, "EmulatorToken", "Authorization")
    management_auth = _authorization(
        control_token, "EmulatorManagementToken", "X-Emulator-Token"
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            state.fixtures.close()

    app = FastAPI(
        title="MAX emulator",
        lifespan=lifespan,
        responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
    )

    app.add_middleware(ProfileBodyLimit)

    @app.exception_handler(MaxError)
    async def max_error_handler(request: Request, error: MaxError):
        return JSONResponse(
            {"code": error.code, "message": str(error)}, status_code=error.status
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, error: HTTPException):
        return JSONResponse(
            {"code": "http.error", "message": str(error.detail)},
            status_code=error.status_code,
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, error: RequestValidationError):
        return JSONResponse(
            {
                "code": "request.invalid",
                "message": "Invalid request parameters or body",
            },
            status_code=422,
        )

    app.include_router(bot_router(state, bot_auth, origin, engine))
    app.include_router(file_router(state, origin, engine))
    management = management_router(state, management_auth, origin)
    management.include_router(fault_router(engine, path))
    app.include_router(management)
    return app
