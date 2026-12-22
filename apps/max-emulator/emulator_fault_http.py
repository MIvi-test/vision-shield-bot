"""Apply faults at validated endpoint boundaries, before ASGI response start."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from typing import Any

from emulator_fault_models import Abort, Action, Delay, Error, Throttle, Timeout
from emulator_faults import Engine
from emulator_fixtures import FixtureDownload
from emulator_models import BOT_ID, MaxError
from emulator_mutations import Mutation
from emulator_rate_limits import Recipient
from emulator_state import State
from emulator_transport import disconnect
from fastapi import Request, Response
from fastapi.responses import JSONResponse

FAILURES = {
    "unavailable": (503, "service.unavailable", "Service temporarily unavailable"),
    "access_denied": (403, "chat.forbidden", "Access denied"),
    "not_found": (404, "resource.not.found", "Resource missing"),
    "attachment_not_ready": (400, "attachment.not.ready", "Image is still processing"),
}


def throttled(seconds: int | None) -> Response:
    return JSONResponse(
        {"code": "rate.limit.exceeded", "message": "Too many requests"},
        429,
        headers={"Retry-After": str(seconds)} if seconds else None,
    )


async def apply_action(
    action: Action | None,
    request: Request,
    result: object = None,
) -> Response | None:
    if action is None:
        return None
    if isinstance(action, (Delay, Timeout)):
        await asyncio.sleep(action.delay_ms / 1000)
        if isinstance(action, Timeout):
            raise MaxError(504, "request.timeout", "Configured timeout")
    elif isinstance(action, Mutation):
        return action.response(result)
    elif isinstance(action, Throttle):
        return throttled(action.retry_after)
    elif isinstance(action, Error):
        raise MaxError(action.status, "request.failed", "Configured HTTP failure")
    elif isinstance(action, Abort):
        if (
            not isinstance(result, FixtureDownload)
            or action.after_bytes >= result.file.size
        ):
            raise MaxError(
                422, "file.profile", "Abort must precede the end of the fixture"
            )
        result.profile = result.profile.model_copy(
            update={"abort_after_bytes": action.after_bytes}
        )
    elif action.type == "disconnect":
        return disconnect(request)
    else:
        raise MaxError(*FAILURES[action.type])
    return None


async def lifetime(request: Request) -> AsyncIterator[None]:
    try:
        yield
    finally:
        if held := getattr(request.state, "fault_snapshot", None):
            state, engine, keys = held
            state.active_faults -= 1
            engine.hold(keys, -1)


@dataclass(frozen=True, slots=True)
class RequestContext:
    operation: str
    fields: dict[str, int | str]
    recipient: Recipient | None


def context(
    state: State, request: Request, kwargs: dict[str, Any]
) -> RequestContext | None:
    operation = request.scope["route"].name
    fields = {
        key: kwargs[key]
        for key in ("chat_id", "user_id", "message_id", "callback_id")
        if kwargs.get(key) is not None
    }
    recipient = None
    if operation == "send_message":
        if len(fields) != 1:
            return None
        target = next(iter(fields.values()))
        channel = state.channels.get(target)
        recipient = (channel.type if channel else "dialog", target)
    elif operation == "upload_image":
        slot = state.uploads.slots.get(kwargs["r"])
        if slot is None:
            return None
        fields["upload_id"] = slot.id
    elif operation == "download_fixture":
        file = state.fixtures.by_key.get(kwargs["file_key"])
        if file is None:
            return None
        fields["file_id"] = file.id
    elif (
        operation == "download_image" and kwargs["file_key"] not in state.uploads.files
    ):
        return None
    return RequestContext(operation, fields, recipient)


type Endpoint = Callable[..., Awaitable[object]]


def guard(state: State, engine: Engine) -> Callable[[Endpoint], Endpoint]:
    def decorate(endpoint: Endpoint) -> Endpoint:
        @wraps(endpoint)
        async def execute(**kwargs: Any) -> object:
            request: Request = kwargs["request"]
            profile = engine.profile
            if not engine.index and not profile.limits:
                return await endpoint(**kwargs)
            ctx = context(state, request, kwargs)
            if ctx is None:
                return await endpoint(**kwargs)
            allowed, retry = engine.limiter.admit(
                profile.limits, BOT_ID, ctx.operation, ctx.recipient, engine.clock()
            )
            if not allowed:
                return throttled(retry)
            rules = engine.matching(
                ctx.operation, ctx.fields, dict(request.query_params)
            )
            keys = [rule.id for rule in rules]
            if any(budget.applies(ctx.operation) for budget in profile.limits):
                keys.append("/limits")
            if keys:
                engine.hold(keys, 1)
                state.active_faults += 1
                request.state.fault_snapshot = (state, engine, keys)
            before = engine.choose(profile.seed, "before_effect", rules)
            failure = await apply_action(before, request)
            if failure is not None:
                return failure
            result = await endpoint(**kwargs)
            size = result.file.size if isinstance(result, FixtureDownload) else 0
            after = engine.choose(
                profile.seed, "after_effect", rules, size, result=result
            )
            failure = await apply_action(after, request, result)
            return result if failure is None else failure

        return execute

    return decorate
