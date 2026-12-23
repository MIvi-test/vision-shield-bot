"""HTTP routes used by the MAX SDK and its upload/download clients."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from emulator_models import BOT_ID, CallbackAnswer, MaxError, OutgoingMessage, ShortID
from emulator_state import State, timestamp_ms, user
from emulator_uploads import read_image
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse

ChatQuery = Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)]


async def wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        continue


def bot_router(state: State, authorize: Callable, origin: str) -> APIRouter:  # noqa: C901 - Ruff counts all nested FastAPI handlers together.
    router = APIRouter(dependencies=[Depends(authorize)])

    @router.get("/me")
    async def get_me():
        return user(BOT_ID, timestamp_ms(), origin=origin)

    @router.get("/subscriptions")
    async def get_subscriptions():
        return {"subscriptions": []}

    @router.get("/updates")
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
    async def send_message(
        body: OutgoingMessage,
        chat_id: ChatQuery = None,
        user_id: Annotated[int | None, Query(gt=BOT_ID, le=2**63 - 1)] = None,
    ):
        if (chat_id is None) == (user_id is None):
            raise MaxError(
                400, "message.recipient", "Provide exactly one of chat_id or user_id"
            )
        recipient = chat_id if chat_id is not None else user_id
        assert recipient is not None  # noqa: S101 - narrowed by recipient validation above
        async with state.changed:
            return state.send_message(recipient, body, origin)

    @router.get("/messages")
    async def get_messages(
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
                assert message_ids is not None  # noqa: S101 - narrowed by selector validation above
                ids = message_ids.split(",")
                if len(ids) > 100 or any(not item or len(item) > 128 for item in ids):
                    raise MaxError(400, "message.selector", "Invalid message ID list")
                messages = state.by_ids(ids)
            return {"messages": messages[:count]}

    @router.get("/messages/{message_id}")
    async def get_message(message_id: ShortID):
        async with state.changed:
            messages = state.by_ids([message_id])
            if not messages:
                raise MaxError(404, "message.not.found", "Unknown message")
            return messages[0]

    @router.delete("/messages")
    async def delete_message(
        message_id: Annotated[str, Query(min_length=1, max_length=128)],
    ):
        async with state.changed:
            return state.delete_message(message_id)

    @router.post("/uploads")
    async def create_upload(type: Literal["image"]):
        async with state.changed:
            key = state.uploads.create()
        return {"url": f"{origin}/uploadImage?r={key}"}

    @router.get("/chats/{chat_id}")
    async def get_chat(chat_id: int):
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
    async def get_membership(chat_id: int):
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
    async def answer_callback(
        callback_id: Annotated[str, Query(min_length=1, max_length=128)],
        body: CallbackAnswer | None = None,
    ):
        async with state.changed:
            return state.answer_callback(
                callback_id, body.notification if body else None
            )

    return router


def file_router(state: State, origin: str) -> APIRouter:  # noqa: C901 - Ruff counts all nested FastAPI handlers together.
    # Capability URLs carry their own credentials. The Bot API key is not needed.
    router = APIRouter(include_in_schema=False)

    @router.post("/uploadImage")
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
    async def download_image(file_key: ShortID):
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
    async def download_fixture(file_key: ShortID):
        return state.fixtures.download(file_key, origin)

    @router.get("/avatar.png")
    async def bot_avatar():
        return FileResponse(
            Path(__file__).parent / "assets" / "seedling.png", media_type="image/png"
        )

    return router
