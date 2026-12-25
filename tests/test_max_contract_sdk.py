"""CT-01. Run the pinned SDK over loopback, including actual update conversion."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from emulator_support import (
    BOT_HEADERS,
    BOT_TOKEN,
    MANAGEMENT_HEADERS,
    PHOTO_PATH,
    live_emulator,
)
from max_contracts.registry import REGISTRY
from max_contracts.scenario import CHANNEL, KEYBOARD, USER, callback, polling, setup
from max_contracts.sources import RecordedSource
from maxapi import Bot
from maxapi.methods.types.getted_updates import process_update_request
from maxapi.methods.types.getted_upload_url import GettedUploadUrl
from maxapi.types.attachments.buttons.attachment_button import AttachmentButton
from maxapi.types.input_media import InputMediaBuffer
from maxapi.types.updates import MessageCallback, MessageCreated

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def recorded(name):
    return RecordedSource().read(REGISTRY[name]).body


def check_model(name, model):
    # Compare what the SDK actually exposes. Its models can ignore wire fields.
    expected = type(model).model_validate(recorded(name))
    # maxapi binds a local bot reference to some deserialized models.
    assert model.model_fields_set - {"bot"} == expected.model_fields_set
    return expected


async def test_sdk_consumes_recorded_upload_without_contacting_max(monkeypatch):
    bot = Bot(token=BOT_TOKEN, auto_requests=False)
    slot = GettedUploadUrl.model_validate(recorded("post-uploads-image"))
    body = recorded("upload-image-response")
    send = AsyncMock(return_value=json.dumps(body))
    monkeypatch.setattr(bot, "get_upload_url", AsyncMock(return_value=slot))
    monkeypatch.setattr(bot, "upload_file_buffer", send)
    image = await bot.upload_media(
        InputMediaBuffer(PHOTO_PATH.read_bytes(), filename="photo", type="image")
    )
    assert send.await_args is not None and send.await_args.kwargs["url"] == slot.url
    assert image.payload.token == next(iter(body["photos"].values()))["token"]


async def test_sdk_accepts_recorded_and_live_responses():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await setup(client)
        bot = Bot(token=BOT_TOKEN, auto_requests=False)
        bot.set_api_url(origin)
        try:
            me = await bot.get_me()
            assert me.is_bot == check_model("get-me", me).is_bot
            member = await bot.get_me_from_chat(CHANNEL)
            assert member.user_id == me.user_id
            assert (
                member.permissions
                == check_model("get-channel-membership", member).permissions
            )
            marker = 0
            async for name in polling(client):
                batch = await bot.get_updates(marker=marker, timeout=0)
                marker = batch["marker"]
                events = await process_update_request(batch, bot)
                reference = recorded(name)
                expected = await process_update_request(reference, bot)
                assert len(events) == len(expected) == len(reference["updates"])
                for event, baseline in zip(events, expected, strict=True):
                    assert isinstance(event, MessageCreated)
                    assert isinstance(baseline, MessageCreated)
                    body, original = event.message.body, baseline.message.body
                    assert body is not None and original is not None
                    assert body.text == original.text
                    assert [a.type for a in body.attachments or []] == [
                        a.type for a in original.attachments or []
                    ]
                    assert (event.message.sender is None) == (
                        baseline.message.sender is None
                    )
            await bot.send_message(chat_id=CHANNEL, text="synthetic-1013")
            chat = await bot.get_chat_by_id(CHANNEL)
            assert chat.type == check_model("get-channel", chat).type
            sent = await bot.send_message(chat_id=USER, text="synthetic-1007")
            assert sent is not None
            check_model("post-message-text", sent)
            assert sent.message.sender and sent.message.sender.user_id == me.user_id
            # upload_media performs both POST /uploads and multipart POST /uploadImage.
            image = await bot.upload_media(
                InputMediaBuffer(
                    PHOTO_PATH.read_bytes(), filename="photo", type="image"
                )
            )
            assert image.payload.token
            dialog = await bot.send_message(chat_id=USER, attachments=[image])
            assert dialog is not None
            check_model("post-message-image", dialog)
            assert dialog.message.body and dialog.message.body.attachments
            keyboard = AttachmentButton.model_validate(KEYBOARD)
            post = await bot.send_message(
                chat_id=CHANNEL, text="synthetic-1010", attachments=[image, keyboard]
            )
            assert post is not None
            check_model("post-channel-image-keyboard", post)
            assert post.message.body and post.message.body.mid
            mid = post.message.body.mid
            history = await bot.get_messages(chat_id=CHANNEL)
            expected_history = check_model("get-channel-messages", history)
            assert len(history.messages) == len(expected_history.messages)
            for name in ("get-message-by-id", "get-message-statistics"):
                result = await bot.get_messages(message_ids=[mid])
                check_model(name, result)
                (message,) = result.messages
                assert message.body and message.body.mid == mid and message.stat
            await callback(client, mid)
            batch = await bot.get_updates(marker=marker, timeout=0)
            (event,) = await process_update_request(batch, bot)
            (expected_event,) = await process_update_request(
                recorded("updates-callback"), bot
            )
            assert isinstance(event, MessageCallback) and isinstance(
                expected_event, MessageCallback
            )
            assert event.callback.payload == expected_event.callback.payload
            assert (
                event.message and event.message.body and event.message.body.mid == mid
            )
            answer = await bot.send_callback(event.callback.callback_id)
            assert answer.success == check_model("post-callback-answer", answer).success
            for _ in range(2):
                deleted = await bot.delete_message(mid)
                assert deleted.success == check_model("delete-message", deleted).success
            gone = await bot.get_messages(message_ids=[mid])
            assert (
                gone.messages == check_model("get-deleted-message", gone).messages == []
            )
        finally:
            await bot.close_session()


async def test_attachment_readiness_http_attempt_and_sdk_retries():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await setup(client)
        bot = Bot(
            token=BOT_TOKEN,
            auto_requests=False,
            after_upload_attempts=3,
            after_upload_retry_delay=0,
        )
        bot.set_api_url(origin)
        try:
            image = await bot.upload_media(
                InputMediaBuffer(
                    PHOTO_PATH.read_bytes(), filename="photo", type="image"
                )
            )
            rule = {
                "id": "ready",
                "phase": "before_effect",
                "enabled": True,
                "max_triggers": 3,
                "match": {"operation": "send_message"},
                "action": {"type": "attachment_not_ready"},
            }
            (
                await client.post(
                    "/__test__/faults", headers=MANAGEMENT_HEADERS, json=rule
                )
            ).raise_for_status()
            raw = await client.post(
                "/messages",
                params={"chat_id": CHANNEL},
                json={"attachments": [image.model_dump(mode="json")]},
            )
            assert (
                raw.status_code == 400 and raw.json()["code"] == "attachment.not.ready"
            )
            assert not (await bot.get_messages(chat_id=CHANNEL)).messages
            assert await bot.send_message(chat_id=CHANNEL, attachments=[image])
            stats = (
                await client.get("/__test__/faults/ready", headers=MANAGEMENT_HEADERS)
            ).json()
            assert (stats["matched"], stats["triggered"]) == (4, 3)
            assert len((await bot.get_messages(chat_id=CHANNEL)).messages) == 1
        finally:
            await bot.close_session()
