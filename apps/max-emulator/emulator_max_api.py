"""HTTP routes used by the MAX SDK and its upload/download clients."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from emulator_fault_http import guard, lifetime
from emulator_faults import Engine
from emulator_models import BOT_ID, CallbackAnswer, MaxError, OutgoingMessage, ShortID
from emulator_state import State, timestamp_ms, user
from emulator_uploads import read_image
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse

ChatQuery = Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)]


async def wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        continue


def bot_router(  # noqa: C901 - includes nested API handlers
    state: State, authorize: Callable, origin: str, engine: Engine
) -> APIRouter:
    guarded = guard(state, engine)
    router = APIRouter(dependencies=[Depends(authorize), Depends(lifetime)])

    @router.get("/me")
    @guarded
    async def get_me(
        request: Request,
    ):
        return user(BOT_ID, timestamp_ms(), origin=origin)

    @router.get("/subscriptions")
    @guarded
    async def get_subscriptions(
        request: Request,
    ):
        return {"subscriptions": []}

    @router.get("/updates")
    @guarded
    async def get_updates(
        request: Request,
        marker: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        poll_seconds: Annotated[int, Query(alias="timeout", ge=0, le=90)] = 30,
        types: str | None = None,
    ):
        selected_types = set(types.split(",")) if types else set()
        if not poll_seconds:
            return await state.poll(marker, limit, poll_seconds, selected_types)
        polling = asyncio.create_task(
            state.poll(marker, limit, poll_seconds, selected_types)
        )
        disconnect = asyncio.create_task(wait_for_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                (polling, disconnect), return_when=asyncio.FIRST_COMPLETED
            )
            if polling in done:
                return polling.result()
            disconnect.result()
            return Response(status_code=204)
        finally:
            polling.cancel()
            disconnect.cancel()
            await asyncio.gather(polling, disconnect, return_exceptions=True)

    @router.post("/messages")
    @guarded
    async def send_message(
        request: Request,
        body: OutgoingMessage,
        chat_id: ChatQuery = None,
        user_id: Annotated[int | None, Query(gt=BOT_ID, le=2**63 - 1)] = None,
    ):
        if (chat_id is None) == (user_id is None):
            raise MaxError(
                400, "message.recipient", "Provide exactly one of chat_id or user_id"
            )
        recipient = chat_id if chat_id is not None else user_id
        assert recipient is not None  # noqa: S101 - narrowed by recipient check above
        async with state.changed:
            return state.send_message(recipient, body, origin)

    @router.get("/messages")
    @guarded
    async def get_messages(
        request: Request,
        chat_id: ChatQuery = None,
        message_ids: Annotated[
            str | None, Query(min_length=1, max_length=12_900)
        ] = None,
        count: Annotated[int, Query(ge=1, le=100)] = 50,
        start: Annotated[int | None, Query(alias="from", ge=0)] = None,
        end: Annotated[int | None, Query(alias="to", ge=0)] = None,
    ):
        if (chat_id is None) == (message_ids is None):
            raise MaxError(
                400, "message.selector", "Provide exactly one of chat_id or message_ids"
            )
        if start is not None and end is not None and end < start:
            raise MaxError(400, "message.range", "Message time range is inverted")
        async with state.changed:
            if chat_id is not None:
                state.require_access(chat_id, "read_all_messages")
                messages = state.history(chat_id, start=start, end=end)
            else:
                assert message_ids is not None  # noqa: S101 - selector checked above
                ids = message_ids.split(",")
                if len(ids) > 100 or any(not item or len(item) > 128 for item in ids):
                    raise MaxError(400, "message.selector", "Invalid message ID list")
                messages = state.by_ids(ids)
            return {"messages": messages[:count]}

    @router.get("/messages/{message_id}")
    @guarded
    async def get_message(request: Request, message_id: ShortID):
        async with state.changed:
            messages = state.by_ids([message_id])
            if not messages:
                raise MaxError(404, "message.not.found", "Unknown message")
            return messages[0]

    @router.delete("/messages")
    @guarded
    async def delete_message(
        request: Request,
        message_id: Annotated[str, Query(min_length=1, max_length=128)],
    ):
        async with state.changed:
            return state.delete_message(message_id)

    @router.post("/uploads")
    @guarded
    async def create_upload(request: Request, type: Literal["image"]):
        async with state.changed:
            key = state.uploads.create()
        return {"url": f"{origin}/uploadImage?r={key}"}

    @router.get("/chats/{chat_id}")
    @guarded
    async def get_chat(request: Request, chat_id: int):
        async with state.changed:
            channel = state.channel(chat_id)
            messages = state.history(chat_id)
            return {
                "chat_id": channel.id,
                "type": channel.type,
                "status": "active",
                "last_event_time": messages[0]["timestamp"]
                if messages
                else channel.created_at,
                "participants_count": 2,
                "is_public": False,
                "title": channel.title,
                "owner_id": channel.owner_id,
                "participants": {str(BOT_ID): 0},
                "link": f"{origin}/chats/{chat_id}",
                "messages_count": len(messages),
            }

    @router.get("/chats/{chat_id}/members/me")
    @guarded
    async def get_membership(request: Request, chat_id: int):
        async with state.changed:
            channel = state.channel(chat_id)
            return {
                **user(BOT_ID, timestamp_ms(), origin=origin),
                "last_access_time": timestamp_ms(),
                "join_time": channel.created_at,
                "is_owner": False,
                "is_admin": channel.is_admin,
                "permissions": channel.summary()["permissions"],
            }

    @router.post("/answers")
    @guarded
    async def answer_callback(
        request: Request,
        callback_id: Annotated[str, Query(min_length=1, max_length=128)],
        body: CallbackAnswer | None = None,
    ):
        async with state.changed:
            return state.answer_callback(
                callback_id, body.notification if body else None
            )

    return router


def file_router(state: State, origin: str, engine: Engine) -> APIRouter:
    guarded = guard(state, engine)
    # Capability URLs carry their own credentials. The Bot API key is not needed.
    router = APIRouter(include_in_schema=False, dependencies=[Depends(lifetime)])

    @router.post("/uploadImage")
    @guarded
    async def upload_image(
        r: Annotated[str, Query(min_length=1, max_length=128)], request: Request
    ):
        async with state.changed:
            uploads = state.uploads
            uploads.reserve(r)
        try:
            image = await read_image(request)
            async with state.changed:
                return uploads.complete(r, image)
        finally:
            # All accesses run on the same event loop. This also releases the slot on cancellation.
            uploads.receiving.discard(r)

    @router.get("/uploaded-media/{file_key}")
    @guarded
    async def download_image(request: Request, file_key: ShortID):
        async with state.changed:
            file = state.uploads.files.get(file_key)
        if file is None:
            raise MaxError(404, "attachment.not.found", "Unknown image")
        return Response(
            file.content,
            media_type=file.media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @router.get("/fixture-media/{file_key}")
    @guarded
    async def download_fixture(request: Request, file_key: ShortID):
        return state.fixtures.download(file_key, origin)

    @router.get("/avatar.png")
    @guarded
    async def bot_avatar(
        request: Request,
    ):
        return FileResponse(
            Path(__file__).parent / "assets" / "seedling.png", media_type="image/png"
        )

    return router
