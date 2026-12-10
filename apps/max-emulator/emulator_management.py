"""Test controls kept separate from SDK routes."""

from collections.abc import Callable
from typing import Annotated

from emulator_fixtures import Characteristic, DownloadProfile
from emulator_max_api import public_origin
from emulator_models import (
    ChannelPermissions,
    DeliveryOptions,
    DeliveryRetention,
    EventBatch,
    IncomingMessage,
    ObjectID,
    ShortID,
    StopUpload,
    TestCallback,
    TestChannel,
    TestUser,
    UploadConfiguration,
)
from emulator_state import State, timestamp_ms, user
from fastapi import APIRouter, Depends, Query, Request


def management_router(
    state: State, authorize: Callable, origin: str | None, *, extended: bool
) -> APIRouter:
    router = APIRouter(prefix="/__test__", dependencies=[Depends(authorize)])

    @router.post("/messages")
    async def inject_message(body: IncomingMessage, request: Request):
        seedling_url = f"{public_origin(request, origin)}/media/seedling.png"
        async with state.changed:
            return state.inject_message(body, seedling_url)

    @router.get("/outgoing")
    async def get_outgoing():
        async with state.changed:
            return {"messages": state.outgoing()}

    if not extended:
        return router

    assert origin is not None
    extended_origin: str = origin

    @router.get("/state")
    async def get_state():
        async with state.changed:
            return state.summary()

    @router.delete("/state")
    async def reset_state():
        async with state.changed:
            state.reset()
            return state.summary()

    @router.post("/users", status_code=201)
    async def add_user(body: TestUser):
        async with state.changed:
            return state.ensure_user(body.user_id, timestamp_ms())

    @router.get("/users")
    async def get_users():
        async with state.changed:
            return {
                "users": [user(user_id, seen) for user_id, seen in state.users.items()]
            }

    @router.post("/channels", status_code=201)
    async def add_channel(body: TestChannel):
        async with state.changed:
            return state.add_channel(body).summary()

    @router.get("/channels")
    async def get_channels():
        async with state.changed:
            return {
                "channels": [channel.summary() for channel in state.channels.values()]
            }

    @router.patch("/channels/{chat_id}/permissions")
    async def update_permissions(chat_id: int, body: ChannelPermissions):
        async with state.changed:
            channel = state.channel(chat_id)
            if "is_admin" in body.model_fields_set:
                channel.is_admin = body.is_admin
            if "permissions" in body.model_fields_set:
                channel.permissions = body.permissions
            return channel.summary()

    @router.get("/channels/{chat_id}/messages")
    async def get_channel_history(
        chat_id: int, count: Annotated[int, Query(ge=1, le=100)] = 50
    ):
        async with state.changed:
            state.channel(chat_id)
            return {"messages": state.history(chat_id)[:count]}

    @router.post("/callbacks", status_code=201)
    async def inject_callback(body: TestCallback):
        async with state.changed:
            return state.inject_callback(body)

    @router.get("/callbacks/{callback_id}")
    async def callback_status(callback_id: ShortID):
        async with state.changed:
            return state.callback_status(callback_id)

    @router.get("/configuration")
    async def get_configuration():
        async with state.changed:
            return state.uploads.configuration

    @router.put("/configuration")
    async def set_configuration(body: UploadConfiguration):
        async with state.changed:
            state.uploads.configuration = body
            return body

    @router.get("/uploads")
    async def get_uploads():
        async with state.changed:
            return {
                "uploads": [slot.summary() for slot in state.uploads.slots.values()]
            }

    @router.patch("/uploads/{upload_id}")
    async def stop_upload(upload_id: int, body: StopUpload):
        async with state.changed:
            return state.uploads.stop(upload_id, body.status)

    @router.post("/files", status_code=201)
    async def register_file(
        request: Request,
        name: Annotated[str, Query(min_length=1, max_length=255)],
        characteristic: Annotated[
            list[Characteristic] | None, Query(max_length=16)
        ] = None,
    ):
        file = await state.fixtures.register(request, name, characteristic or [])
        return file.describe(extended_origin)

    @router.get("/files")
    async def get_files():
        return {
            "files": [
                file.describe(extended_origin) for file in state.fixtures.files.values()
            ]
        }

    @router.get("/files/{file_id}")
    async def get_file(file_id: ObjectID):
        return state.fixtures.get(file_id).describe(extended_origin)

    @router.put("/files/{file_id}/profile")
    async def configure_file(file_id: ObjectID, body: DownloadProfile):
        return state.fixtures.configure(file_id, body).describe(extended_origin)

    @router.post("/events", status_code=201)
    async def add_events(body: EventBatch):
        async with state.changed:
            return state.create_events(body, extended_origin)

    @router.put("/events/retention")
    async def set_retention(body: DeliveryRetention):
        async with state.changed:
            state.events.set_retention(body)
            return {"retention": body, "oldest_marker": state.events.floor}

    @router.delete("/events/deliveries")
    async def clear_deliveries():
        async with state.changed:
            state.events.clear_deliveries()
            return {"marker": state.events.marker, "oldest_marker": state.events.floor}

    @router.get("/events/{event_id}")
    async def get_event(event_id: ObjectID):
        async with state.changed:
            return state.events.summary(event_id)

    @router.post("/events/{event_id}/replay", status_code=201)
    async def replay_event(event_id: ObjectID, body: DeliveryOptions | None = None):
        async with state.changed:
            return state.replay_event(event_id, body or DeliveryOptions())

    return router
