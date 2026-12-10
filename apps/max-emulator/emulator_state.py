"""Single-process state and atomic transitions for the supported MAX objects."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from emulator_events import EventLog
from emulator_fixtures import FixtureCatalog
from emulator_models import (
    BOT_ID,
    PERMISSIONS,
    CallbackEvent,
    DeliveryOptions,
    EventBatch,
    ImageAttachment,
    IncomingMessage,
    MaxError,
    MessageEvent,
    OutgoingMessage,
    Permission,
    TestCallback,
    TestChannel,
)
from emulator_uploads import UploadStore

MAX_USERS = 2048
MAX_MESSAGES = 2048
MAX_CHANNELS = 64
MAX_CALLBACKS = 2048


def timestamp_ms() -> int:
    return time.time_ns() // 1_000_000


def user(user_id: int, timestamp: int, *, origin: str | None = None) -> dict:
    is_bot = user_id == BOT_ID
    name = "Emulator bot" if is_bot else f"Test user {user_id}"
    result = {
        "user_id": user_id,
        "first_name": name,
        "name": name,
        "is_bot": is_bot,
        "last_activity_time": timestamp,
    }
    if is_bot:
        result["username"] = "emulator_bot"
        if origin is not None:
            result.update(
                description="Local MAX emulator",
                avatar_url=f"{origin}/media/seedling.png",
                full_avatar_url=f"{origin}/media/seedling.png",
            )
    else:
        result["last_name"] = ""
    return result


@dataclass
class Channel:
    id: int
    title: str
    type: str
    owner_id: int
    created_at: int
    is_admin: bool
    permissions: set[Permission]

    def summary(self) -> dict:
        return {
            "chat_id": self.id,
            "title": self.title,
            "type": self.type,
            "owner_id": self.owner_id,
            "is_admin": self.is_admin,
            "permissions": [
                permission
                for permission in PERMISSIONS
                if permission in self.permissions
            ],
        }


@dataclass
class Message:
    chat_id: int
    data: dict[str, Any]
    incoming: bool = False
    deleted: bool = False


class State:
    """Call transitions under changed. Waiting polls release the lock."""

    def __init__(
        self,
        *,
        extended: bool = False,
        clock: Callable[[], float] = time.monotonic,
        witness_origin: str | None = None,
    ) -> None:
        self.changed = asyncio.Condition()
        self.extended = extended
        self.clock = clock
        self.witness_origin = witness_origin
        self._clear()

    def _clear(self) -> None:
        self.users: dict[int, int] = {}
        self.channels: dict[int, Channel] = {}
        self.messages: dict[str, Message] = {}
        self.events = EventLog(self.changed, self.clock, extended=self.extended)
        self.fixtures = FixtureCatalog(self.clock, self.witness_origin)
        self.callbacks: dict[str, dict] = {}
        self.answers: dict[str, str | None] = {}
        self.uploads = UploadStore()
        self.sequence = 0

    def reset(self) -> None:
        if self.events.active_polls or self.uploads.receiving or self.fixtures.active:
            raise MaxError(
                409,
                "emulator.busy",
                "Stop active polls and file transfers before resetting",
            )
        self.fixtures.close()
        self._clear()

    def summary(self) -> dict:
        self.events.refresh()
        return {
            "users": len(self.users),
            "channels": len(self.channels),
            "messages": sum(not message.deleted for message in self.messages.values()),
            "marker": self.events.marker,
            "callbacks": len(self.callbacks),
            "uploads": len(self.uploads.slots),
            "files": len(self.fixtures.files),
            "events": len(self.events.events),
            "oldest_marker": self.events.floor,
            "pending_deliveries": len(self.events.pending),
        }

    def ensure_user(self, user_id: int, now: int) -> dict:
        if user_id not in self.users and len(self.users) >= MAX_USERS:
            raise MaxError(429, "emulator.capacity", "User capacity exhausted")
        self.users[user_id] = now
        return user(user_id, now)

    def channel(self, chat_id: int) -> Channel:
        channel = self.channels.get(chat_id)
        if channel is None:
            raise MaxError(404, "chat.not.found", "Unknown test chat or channel")
        return channel

    def add_channel(self, body: TestChannel) -> Channel:
        if body.chat_id in self.channels:
            raise MaxError(409, "chat.exists", "Test chat already exists")
        if len(self.channels) >= MAX_CHANNELS:
            raise MaxError(429, "emulator.capacity", "Channel capacity exhausted")
        now = timestamp_ms()
        self.ensure_user(body.owner_id, now)
        channel = Channel(
            body.chat_id,
            body.title,
            body.type,
            body.owner_id,
            now,
            body.is_admin,
            body.permissions,
        )
        self.channels[channel.id] = channel
        return channel

    def require_access(self, chat_id: int, permission: Permission) -> None:
        if chat_id < 0:
            channel = self.channel(chat_id)
            if not channel.is_admin or permission not in channel.permissions:
                raise MaxError(403, "chat.forbidden", f"Bot needs {permission}")
        elif chat_id not in self.users:
            raise MaxError(404, "chat.not.found", "Create a test user message first")

    def _check_message_capacity(self) -> None:
        if len(self.messages) >= MAX_MESSAGES:
            raise MaxError(429, "emulator.capacity", "Message capacity exhausted")

    def _make_message(
        self,
        chat_id: int,
        text: str,
        now: int,
        *,
        incoming: bool,
        sender_id: int | None = None,
    ) -> dict:
        self.sequence += 1
        chat_type = self.channels[chat_id].type if chat_id < 0 else "dialog"
        data = {
            "recipient": {"chat_type": chat_type, "chat_id": chat_id},
            "timestamp": now,
            "body": {
                "mid": f"mock-message-{self.sequence}",
                "seq": self.sequence,
                "text": text,
            },
        }
        if chat_type == "dialog":
            data["recipient"]["user_id"] = BOT_ID if incoming else chat_id
        if chat_type != "channel":
            data["sender"] = user(sender_id if sender_id is not None else BOT_ID, now)
        elif not incoming:
            data["stat"] = {"views": 0}
        self.messages[data["body"]["mid"]] = Message(chat_id, data, incoming)
        return data

    def _append_update(self, update: dict) -> dict:
        event = self.events.add(update)
        delivery = self.events.schedule([(event, DeliveryOptions())])[0]
        return {"update": update, "marker": delivery.marker}

    def inject_message(self, body: IncomingMessage, seedling_url: str) -> dict:
        self._check_message_capacity()
        self.events.check_capacity(1, [])
        now = timestamp_ms()
        self.ensure_user(body.user_id, now)
        message = self._make_message(
            body.user_id, body.text, now, incoming=True, sender_id=body.user_id
        )
        if body.photo:
            seq = message["body"]["seq"]
            message["body"]["attachments"] = [
                {
                    "type": "image",
                    "payload": {
                        "photo_id": seq,
                        "token": f"mock-photo-{seq}",
                        "url": seedling_url,
                    },
                }
            ]
        return self._append_update(
            {
                "update_type": "message_created",
                "timestamp": now,
                "user_locale": "ru",
                "message": message,
            }
        )

    def create_events(self, batch: EventBatch, origin: str) -> dict:
        messages = sum(isinstance(item, MessageEvent) for item in batch.events)
        callbacks = len(batch.events) - messages
        if len(self.messages) + messages > MAX_MESSAGES:
            raise MaxError(429, "emulator.capacity", "Message capacity exhausted")
        if len(self.callbacks) + callbacks > MAX_CALLBACKS:
            raise MaxError(429, "emulator.capacity", "Callback capacity exhausted")
        for item in batch.events:
            if item.user_id not in self.users:
                raise MaxError(404, "user.not.found", "Unknown test user")
            if isinstance(item, CallbackEvent):
                self._callback_message(item)
            else:
                if item.chat_id is not None:
                    self.channel(item.chat_id)
                if item.file_id is not None:
                    self.fixtures.get(item.file_id)
                if item.forward_message_id is not None:
                    self._live_message(item.forward_message_id)
        self.events.check_capacity(
            len(batch.events), [item.delivery for item in batch.events]
        )

        entries = [
            (
                self.events.add(
                    self._make_callback(item, self.messages[item.message_id])
                    if isinstance(item, CallbackEvent)
                    else self._make_message_event(item, origin)
                ),
                item.delivery,
            )
            for item in batch.events
        ]
        order = batch.order if batch.order is not None else range(len(entries))
        markers = {
            entry.event.id: entry.marker
            for entry in self.events.schedule([entries[index] for index in order])
        }
        return {
            "events": [
                {
                    "event_id": event.id,
                    "update": event.update,
                    "marker": markers[event.id],
                }
                for event, _ in entries
            ]
        }

    def _make_message_event(self, item: MessageEvent, origin: str) -> dict:
        now = timestamp_ms()
        self.users[item.user_id] = now
        message = self._make_message(
            item.chat_id if item.chat_id is not None else item.user_id,
            item.text,
            now,
            incoming=True,
            sender_id=item.user_id,
        )
        if item.file_id is not None:
            file = self.fixtures.get(item.file_id)
            message["body"]["attachments"] = [
                file.attachment(origin, item.attachment_type)
            ]
        if item.forward_message_id is not None:
            source = self.messages[item.forward_message_id]
            message["link"] = {
                "type": "forward",
                "message": source.data["body"],
                "chat_id": source.chat_id,
            }
        update = {
            "update_type": "message_created",
            "timestamp": now,
            "message": message,
        }
        if "sender" in message:
            update["user_locale"] = "ru"
        return update

    def replay_event(self, event_id: int, options: DeliveryOptions) -> dict:
        event = self.events.get(event_id)
        self.events.check_capacity(0, [options])
        delivery = self.events.schedule([(event, options)])[0]
        return {"event_id": event.id, "update": event.update, "marker": delivery.marker}

    def send_message(self, chat_id: int, body: OutgoingMessage, origin: str) -> dict:
        self.require_access(chat_id, "write")
        self._check_message_capacity()
        attachments = body.attachments or []
        tokens = [
            item.payload.token
            for item in attachments
            if isinstance(item, ImageAttachment)
        ]
        photos = self.uploads.resolve(tokens, origin)
        resolved = [
            photos[item.payload.token]
            if isinstance(item, ImageAttachment)
            else item.model_dump(exclude_none=True)
            for item in attachments
        ]
        message = self._make_message(
            chat_id, body.text or "", timestamp_ms(), incoming=False
        )
        if resolved:
            message["body"]["attachments"] = resolved
        return {"message": message}

    def history(
        self, chat_id: int, *, start: int | None = None, end: int | None = None
    ) -> list[dict]:
        return [
            message.data
            for message in reversed(self.messages.values())
            if message.chat_id == chat_id
            and not message.deleted
            and (start is None or message.data["timestamp"] >= start)
            and (end is None or message.data["timestamp"] <= end)
        ]

    def by_ids(self, ids: list[str]) -> list[dict]:
        result = []
        for message_id in dict.fromkeys(ids):
            message = self.messages.get(message_id)
            if message is not None and not message.deleted:
                self.require_access(message.chat_id, "read_all_messages")
                result.append(message.data)
        return result

    def delete_message(self, message_id: str) -> dict:
        message = self.messages.get(message_id)
        if message is None:
            raise MaxError(404, "message.not.found", "Unknown message")
        self.require_access(message.chat_id, "delete")
        message.deleted = True
        return {"success": True}

    def outgoing(self) -> list[dict]:
        return [
            message.data
            for message in self.messages.values()
            if not message.incoming and not message.deleted
        ]

    def _live_message(self, message_id: str) -> Message:
        message = self.messages.get(message_id)
        if message is None or message.deleted:
            raise MaxError(404, "message.not.found", "Unknown test message")
        return message

    def _callback_message(self, body: TestCallback) -> Message:
        message = self._live_message(body.message_id)
        if message.chat_id > 0 and body.user_id != message.chat_id:
            raise MaxError(
                400, "callback.invalid", "Callback user does not belong to this dialog"
            )
        callbacks = (
            button["payload"]
            for attachment in message.data["body"].get("attachments", [])
            if attachment["type"] == "inline_keyboard"
            for row in attachment["payload"]["buttons"]
            for button in row
        )
        if body.payload not in callbacks:
            raise MaxError(
                400, "callback.invalid", "No callback button with that payload"
            )
        return message

    def inject_callback(self, body: TestCallback) -> dict:
        message = self._callback_message(body)
        if len(self.callbacks) >= MAX_CALLBACKS:
            raise MaxError(429, "emulator.capacity", "Callback capacity exhausted")
        self.events.check_capacity(1, [])
        return self._append_update(self._make_callback(body, message))

    def _make_callback(self, body: TestCallback, message: Message) -> dict:
        now = timestamp_ms()
        sender = self.ensure_user(body.user_id, now)
        callback_id = f"mock-callback-{len(self.callbacks) + 1}"
        update = {
            "update_type": "message_callback",
            "timestamp": now,
            "user_locale": "ru",
            "callback": {
                "timestamp": now,
                "callback_id": callback_id,
                "user": sender,
                "payload": body.payload,
            },
            "message": {
                key: value for key, value in message.data.items() if key != "stat"
            },
        }
        self.callbacks[callback_id] = update
        return update

    def answer_callback(self, callback_id: str, notification: str | None) -> dict:
        self.callback_status(callback_id)
        self.answers[callback_id] = notification
        return {"success": True}

    def callback_status(self, callback_id: str) -> dict:
        if callback_id not in self.callbacks:
            raise MaxError(404, "callback.not.found", "Unknown callback ID")
        return {"callback_id": callback_id, "answered": callback_id in self.answers}

    async def poll(
        self, marker: int | None, limit: int, timeout: int, types: set[str]
    ) -> dict:
        async with self.changed:
            return await self.events.poll(marker, limit, timeout, types)
