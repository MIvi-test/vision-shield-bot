import asyncio
import hashlib
import json
import secrets
from pathlib import Path

import httpx
import pytest
from emulator_support import (
    BOT_HEADERS as HEADERS,
)
from emulator_support import (
    BOT_TOKEN,
    MANAGEMENT_HEADERS,
    MANAGEMENT_TOKEN,
    PHOTO_PATH,
    add_user,
    live_emulator,
    send_events,
    upload_fixture,
)
from max_emulator import create_app
from maxapi import Bot, Dispatcher
from maxapi.enums.update import UpdateType
from maxapi.methods.types.getted_updates import process_update_request
from maxapi.types import MessageCreated
from maxapi.types.attachments.attachment import PhotoAttachmentPayload
from maxapi.types.input_media import InputMediaBuffer

FIXTURES = Path(__file__).parents[1] / "packages/contracts/max/fixtures"
PHOTO = PHOTO_PATH
CHANNEL_ID = -5001
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(
                token=BOT_TOKEN,
                management_token=MANAGEMENT_TOKEN,
                public_origin="http://emulator",
            )
        ),
        base_url="http://emulator",
        headers=HEADERS,
    ) as client:
        yield client


async def test_openapi_declares_swagger_authorization(client):
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    schemes = schema["components"]["securitySchemes"]
    assert schemes["EmulatorToken"] == {
        "type": "apiKey",
        "in": "header",
        "name": "Authorization",
    }
    assert schemes["EmulatorManagementToken"] == {
        "type": "apiKey",
        "in": "header",
        "name": "X-Emulator-Token",
    }
    for path, methods in schema["paths"].items():
        scheme = (
            "EmulatorManagementToken"
            if path.startswith("/__test__/")
            else "EmulatorToken"
        )
        for operation in methods.values():
            assert operation["security"] == [{scheme: []}]
            assert not any(
                parameter["name"].lower() == "authorization"
                for parameter in operation.get("parameters", [])
            )
    assert (await client.get("/docs")).status_code == 200


async def test_missing_auth_still_returns_401(client):
    request = client.build_request("GET", "/me")
    del request.headers["Authorization"]
    assert (await client.send(request)).status_code == 401
    assert (await client.get("/me")).status_code == 200


async def test_marker_replay_latest_limit_and_filter(client):
    assert (await client.get("/updates?timeout=0")).json() == {
        "updates": [],
        "marker": 0,
    }
    await add_user(client)
    first, second = await send_events(
        client,
        {"type": "message_created", "user_id": 2001, "text": "/start"},
        {"type": "message_created", "user_id": 2001, "text": "next"},
    )
    outgoing = await client.get("/__test__/outgoing", headers=MANAGEMENT_HEADERS)
    assert outgoing.json() == {"messages": []}
    assert (await client.get("/updates?timeout=0")).json()["updates"] == [
        second["update"]
    ]
    page = (await client.get("/updates?marker=0&limit=1&timeout=0")).json()
    assert page == {"updates": [first["update"]], "marker": 1}
    assert (await client.get("/updates?marker=0&limit=1&timeout=0")).json() == page
    assert (await client.get("/updates?marker=1&timeout=0")).json() == {
        "updates": [second["update"]],
        "marker": 2,
    }
    assert (
        await client.get("/updates?marker=0&types=message_callback&timeout=0")
    ).json() == {
        "updates": [],
        "marker": 2,
    }
    assert (
        len(
            (
                await client.get(
                    "/updates?marker=0&types=message_created,message_callback&timeout=0"
                )
            ).json()["updates"]
        )
        == 2
    )


@pytest.mark.parametrize(
    "path",
    [
        "/me",
        "/subscriptions",
        "/updates?timeout=0",
        "/__test__/outgoing",
        "/__test__/events",
        "/messages?chat_id=2001",
    ],
)
async def test_auth_required(client, path):
    method = "POST" if path == "/__test__/events" else "GET"
    response = await client.request(
        method,
        path,
        headers={"Authorization": "wrong"},
        **({"json": {"events": []}} if method == "POST" else {}),
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "query",
    ["limit=0", "limit=1001", "timeout=-1", "timeout=91", "marker=-1", "marker=abc"],
)
async def test_invalid_poll_parameters(client, query):
    assert (await client.get(f"/updates?timeout=0&{query}")).status_code == 422


async def test_invalid_message_requests(client):
    invalid = await client.post("/__test__/events", headers=MANAGEMENT_HEADERS, json={})
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "request.invalid"
    await add_user(client)
    invalid_photo = await client.post(
        "/__test__/events",
        headers=MANAGEMENT_HEADERS,
        json={"events": [{"type": "message_created", "user_id": 2001, "photo": True}]},
    )
    assert invalid_photo.status_code == 422
    await send_events(
        client, {"type": "message_created", "user_id": 2001, "text": "test"}
    )
    marker = await client.get("/updates?marker=2&timeout=0")
    assert marker.status_code == 400
    assert marker.json() == {"code": "marker.invalid", "message": "Unknown marker"}
    assert (await client.post("/messages", json={"text": "reply"})).status_code == 400
    assert (
        await client.post("/messages?chat_id=2001&user_id=2001", json={"text": "reply"})
    ).status_code == 400
    assert (
        await client.post("/messages?user_id=9999", json={"text": "reply"})
    ).status_code == 404
    assert (
        await client.post("/messages?chat_id=2001", json={"text": ""})
    ).status_code == 422
    assert (
        await client.post(
            "/messages?chat_id=2001",
            json={"text": "reply", "attachments": [{"type": "image"}]},
        )
    ).status_code == 422


async def test_long_poll_wakes_on_message_and_times_out(client):
    await add_user(client)
    waiting = asyncio.create_task(client.get("/updates?marker=0&timeout=2"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await send_events(
        client, {"type": "message_created", "user_id": 2001, "text": "wake up"}
    )
    response = await asyncio.wait_for(waiting, 1)
    assert response.json()["updates"][0]["message"]["body"]["text"] == "wake up"
    started = asyncio.get_running_loop().time()
    empty = await client.get("/updates?marker=1&timeout=1")
    assert asyncio.get_running_loop().time() - started >= 0.9
    assert empty.json() == {"updates": [], "marker": 1}


def assert_shape(actual, recorded):
    """Check recorded required keys and scalar types, ignoring dynamic values."""
    assert type(actual) is type(recorded)
    if isinstance(recorded, dict):
        for key, value in recorded.items():
            assert key in actual
            assert_shape(actual[key], value)
    elif isinstance(recorded, list):
        assert len(actual) == len(recorded)
        for value, reference in zip(actual, recorded, strict=True):
            assert_shape(value, reference)


@pytest.mark.parametrize("fixture", ["updates-text.json", "updates-image.json"])
async def test_incoming_matches_recorded_core_shape(client, fixture):
    await add_user(client)
    content = (
        {"text": "/start"}
        if fixture == "updates-text.json"
        else {"file_id": await upload_fixture(client)}
    )
    await send_events(client, {"type": "message_created", "user_id": 2001, **content})
    recorded = json.loads((FIXTURES / fixture).read_text())["body"]
    assert_shape((await client.get("/updates?marker=0&timeout=0")).json(), recorded)


async def test_maxapi_history_time_range_over_http(monkeypatch):
    management_token = secrets.token_urlsafe(24)
    controls = {"X-Emulator-Token": management_token}
    timestamp = 1_800_000_000_000
    monkeypatch.setattr("emulator_state.timestamp_ms", lambda: timestamp)
    async with (
        live_emulator(management_token) as origin,
        httpx.AsyncClient(base_url=origin, headers=HEADERS) as client,
    ):
        await create_channel(client, controls)
        first = timestamp + 1000
        last = first + 2000
        for message_time, label in (
            (first - 1000, "before"),
            (first, "from"),
            (first + 1000, "inside"),
            (last, "to"),
            (last + 1000, "after"),
        ):
            timestamp = message_time
            sent = await client.post(
                "/messages", params={"chat_id": CHANNEL_ID}, json={"text": label}
            )
            assert sent.status_code == 200
        bot = Bot(token=BOT_TOKEN, auto_requests=False)
        bot.set_api_url(origin)
        try:
            window = await bot.get_messages(
                chat_id=CHANNEL_ID, from_time=first, to_time=last
            )
            since = await bot.get_messages(chat_id=CHANNEL_ID, from_time=first)
            until = await bot.get_messages(chat_id=CHANNEL_ID, to_time=last)
            assert [item.body.text for item in window.messages if item.body] == [
                "to",
                "inside",
                "from",
            ]
            assert [item.body.text for item in since.messages if item.body] == [
                "after",
                "to",
                "inside",
                "from",
            ]
            assert [item.body.text for item in until.messages if item.body] == [
                "to",
                "inside",
                "from",
                "before",
            ]
        finally:
            await bot.close_session()
        inverted = await client.get(
            "/messages", params={"chat_id": CHANNEL_ID, "from": last, "to": first}
        )
        assert inverted.status_code == 400
        assert inverted.json()["code"] == "message.range"


async def test_fixture_abort_and_poll_disconnect_over_http():
    management_token = secrets.token_urlsafe(24)
    controls = {"X-Emulator-Token": management_token}
    async with (
        live_emulator(management_token) as url,
        httpx.AsyncClient(base_url=url, trust_env=False) as client,
    ):
        content = PHOTO.read_bytes()
        registered = await client.post(
            "/__test__/files?name=seedling.png",
            headers={**controls, "Content-Type": "image/png"},
            content=content,
        )
        assert registered.status_code == 201
        file = registered.json()
        user = await client.post(
            "/__test__/users", headers=controls, json={"user_id": 2001}
        )
        assert user.status_code == 201
        response = await client.post(
            "/__test__/events",
            headers=controls,
            json={
                "events": [
                    {
                        "type": "message_created",
                        "user_id": 2001,
                        "file_id": file["file_id"],
                    }
                ],
            },
        )
        assert response.status_code == 201
        event = response.json()["events"][0]
        bot = Bot(token=BOT_TOKEN, auto_requests=False)
        bot.set_api_url(url)
        try:
            updates = await bot.get_updates(
                marker=0, timeout=0, types=[UpdateType.MESSAGE_CREATED]
            )
            parsed = await process_update_request(updates, bot)
            assert len(parsed) == 1
            assert isinstance(parsed[0], MessageCreated)
            body = parsed[0].message.body
            assert body is not None and body.attachments
            payload = body.attachments[0].payload
            assert isinstance(payload, PhotoAttachmentPayload)
            assert payload.url == file["url"]
            assert (await client.get(payload.url)).content == content
            assert updates["marker"] == event["marker"] == 1
        finally:
            await bot.close_session()
        profile_path = f"/__test__/files/{file['file_id']}/profile"
        for omit_length in (False, True):
            profile = await client.put(
                profile_path,
                headers=controls,
                json={
                    "chunk_bytes": 17,
                    "interval_ms": 5,
                    "abort_after_bytes": 50,
                    "omit_content_length": omit_length,
                },
            )
            assert profile.status_code == 200
            received = bytearray()
            async with client.stream("GET", file["url"]) as response:
                assert response.status_code == 200
                assert ("Content-Length" not in response.headers) == omit_length
                with pytest.raises(httpx.RemoteProtocolError):
                    async for piece in response.aiter_raw():
                        received.extend(piece)
            assert received == content[:50]
        assert (
            await client.put(profile_path, headers=controls, json={})
        ).status_code == 200
        assert (await client.get(file["url"])).content == content

        pending = asyncio.create_task(
            client.get("/updates?types=message_callback&timeout=30", headers=HEADERS)
        )
        try:
            async with asyncio.timeout(2):
                while True:
                    response = await client.delete("/__test__/state", headers=controls)
                    if response.status_code == 409:
                        break
                    assert response.status_code == 200
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        async with asyncio.timeout(2):
            while True:
                response = await client.delete("/__test__/state", headers=controls)
                if response.status_code == 200:
                    break
                assert response.status_code == 409
                await asyncio.sleep(0.01)


async def test_fixture_redirect_only_points_to_isolated_witness():
    requests = []

    async def record(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    witness = await asyncio.start_server(record, "127.0.0.1", 0)
    management_token = secrets.token_urlsafe(24)
    controls = {"X-Emulator-Token": management_token}
    async with (
        witness,
        live_emulator(
            management_token, f"http://127.0.0.1:{witness.sockets[0].getsockname()[1]}"
        ) as url,
        httpx.AsyncClient(base_url=url, trust_env=False) as client,
    ):
        file = (
            await client.post(
                "/__test__/files?name=redirect.bin",
                headers=controls,
                content=b"fixture",
            )
        ).json()
        profile = await client.put(
            f"/__test__/files/{file['file_id']}/profile",
            json={"redirect": "witness"},
            headers=controls,
        )
        assert profile.status_code == 200
        response = await client.get(file["url"], follow_redirects=False)
        assert response.status_code == 302
        assert requests == []
        assert (await client.get(file["url"], follow_redirects=True)).text == "ok"
        assert len(requests) == 1
        assert requests[0].startswith(b"GET /witness ")


def test_maxapi_over_http_receives_text_photo_and_stores_reply():
    async def scenario():
        async with live_emulator() as url:
            bot = Bot(token=BOT_TOKEN, auto_requests=False)
            bot.set_api_url(url)
            dp = Dispatcher()
            received = []

            @dp.message_created()
            async def receive(event: MessageCreated):
                received.append(event)
                await event.message.answer("SDK test reply")

            try:
                # Exercise the same startup checks as start_polling.
                dp.polling = True
                await dp.startup(bot)
                assert bot.me is not None
                assert bot.me.user_id == 1001
                async with httpx.AsyncClient(base_url=url, headers=HEADERS) as client:
                    await add_user(client)
                    file_id = await upload_fixture(client)
                    await send_events(
                        client,
                        {"type": "message_created", "user_id": 2001, "text": "/start"},
                        {
                            "type": "message_created",
                            "user_id": 2001,
                            "file_id": file_id,
                        },
                    )
                    updates = await bot.get_updates(
                        marker=0, timeout=0, types=[UpdateType.MESSAGE_CREATED]
                    )
                    for event in await process_update_request(updates, bot):
                        await dp.handle(event)
                    assert len(received) == 2
                    assert received[0].message.body.text == "/start"
                    assert received[1].message.body.attachments[0].type == "image"
                    photo = updates["updates"][1]["message"]["body"]["attachments"][0]
                    # Download the actual URL from polling without bot credentials.
                    async with httpx.AsyncClient() as downloader:
                        downloaded = await downloader.get(photo["payload"]["url"])
                    assert downloaded.status_code == 200
                    assert downloaded.headers["content-type"] == "image/png"
                    assert (
                        hashlib.sha256(downloaded.content).digest()
                        == hashlib.sha256(PHOTO.read_bytes()).digest()
                    )
                    assert downloaded.content.startswith(b"\x89PNG\r\n\x1a\n")
                    sent = await bot.send_message(user_id=2001, text="Direct SDK reply")
                    assert sent is not None
                    assert sent.message.body is not None
                    outgoing = await client.get(
                        "/__test__/outgoing", headers=MANAGEMENT_HEADERS
                    )
                    stored = outgoing.json()["messages"]
                    assert [m["body"]["text"] for m in stored] == [
                        "SDK test reply",
                        "SDK test reply",
                        "Direct SDK reply",
                    ]
                    assert stored[-1]["body"]["mid"] == sent.message.body.mid
                    reference = json.loads(
                        (FIXTURES / "post-message-text.json").read_text()
                    )["body"]
                    assert_shape({"message": stored[-1]}, reference)
                    assert len({m["body"]["mid"] for m in stored}) == 3
                    assert await bot.get_updates(marker=2, timeout=0) == {
                        "updates": [],
                        "marker": 2,
                    }
            finally:
                await dp.shutdown()
                await bot.close_session()

    asyncio.run(scenario())


@pytest.fixture
async def managed_client():
    key = secrets.token_urlsafe(24)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(
                token=BOT_TOKEN,
                management_token=key,
                public_origin="http://emulator",
            )
        ),
        base_url="http://emulator",
        headers=HEADERS,
    ) as client:
        yield client, {"X-Emulator-Token": key}


async def create_channel(client, controls):
    reply = await client.post(
        "/__test__/channels",
        headers=controls,
        json={"chat_id": CHANNEL_ID, "title": "Nature"},
    )
    assert reply.status_code == 201, reply.text


async def upload_photo(client):
    response = await client.post("/uploads", params={"type": "image"})
    assert response.status_code == 200
    assert_shape(response.json(), recorded("post-uploads-image"))
    url = response.json()["url"]
    request = client.build_request(
        "POST", url, files={"data": (PHOTO.name, PHOTO.read_bytes(), "image/png")}
    )
    del request.headers["Authorization"]
    reply = await client.send(request)
    assert reply.status_code == 200, reply.text
    photos = reply.json()["photos"]
    assert len(photos) == 1
    ((photo_id, photo),) = photos.items()
    assert photo_id.isascii() and photo_id.isdecimal()
    assert_shape(
        photo, next(iter(recorded("upload-image-response")["photos"].values()))
    )
    return url, int(photo_id), photo["token"]


def recorded(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())["body"]


def photo_payload(token):
    return {"attachments": [{"type": "image", "payload": {"token": token}}]}


async def test_management_credentials_do_not_cross_planes(managed_client):
    client, controls = managed_client
    outgoing = await client.get("/__test__/outgoing")
    assert outgoing.status_code == 401
    assert outgoing.json()["code"] == "auth.invalid"
    assert (
        await client.post("/__test__/events", json={"events": []})
    ).status_code == 401
    request = client.build_request("GET", "/me", headers=controls)
    del request.headers["Authorization"]
    assert (await client.send(request)).status_code == 401
    await create_channel(client, controls)
    schema = (await client.get("/openapi.json")).json()
    assert schema["paths"]["/me"]["get"]["security"] == [{"EmulatorToken": []}]
    assert schema["paths"]["/__test__/channels"]["post"]["security"] == [
        {"EmulatorManagementToken": []}
    ]
    assert "/__test__/messages" not in schema["paths"]
    assert "/__test__/callbacks" not in schema["paths"]


@pytest.mark.parametrize(
    "setting",
    [
        "MAX_EMULATOR_TOKEN",
        "MAX_EMULATOR_MANAGEMENT_TOKEN",
        "MAX_EMULATOR_PUBLIC_ORIGIN",
    ],
)
def test_missing_emulator_setting_fails_startup(monkeypatch, setting):
    monkeypatch.setenv("MAX_EMULATOR_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("MAX_EMULATOR_MANAGEMENT_TOKEN", MANAGEMENT_TOKEN)
    monkeypatch.setenv("MAX_EMULATOR_PUBLIC_ORIGIN", "http://emulator")
    monkeypatch.delenv(setting)
    with pytest.raises(ValueError, match=setting):
        create_app()


def test_emulator_rejects_shared_token():
    with pytest.raises(ValueError, match="credentials must differ"):
        create_app(
            token=BOT_TOKEN, management_token=BOT_TOKEN, public_origin="http://emulator"
        )


async def test_channel_permissions_and_management_history(managed_client):
    client, controls = managed_client
    await create_channel(client, controls)
    chat_path = f"/chats/{CHANNEL_ID}"
    assert_shape((await client.get(chat_path)).json(), recorded("get-channel"))
    membership = f"{chat_path}/members/me"
    assert_shape(
        (await client.get(membership)).json(), recorded("get-channel-membership")
    )
    selector = {"chat_id": CHANNEL_ID}
    permissions = f"/__test__/channels/{CHANNEL_ID}/permissions"
    for assigned, denied, operation in [
        (["read_all_messages"], 403, "POST"),
        (["write"], 403, "GET"),
    ]:
        result = await client.patch(
            permissions, headers=controls, json={"permissions": assigned}
        )
        assert result.status_code == 200
        assert (await client.get(membership)).json()["permissions"] == assigned
        denied_response = await client.request(
            operation,
            "/messages",
            params=selector,
            **({"json": {"text": "Post"}} if operation == "POST" else {}),
        )
        assert denied_response.status_code == denied
    posted = (
        await client.post("/messages", params=selector, json={"text": "Post"})
    ).json()["message"]
    message_id = posted["body"]["mid"]
    assert (
        await client.get("/messages", params={"message_ids": message_id})
    ).status_code == 403
    assert (
        await client.delete("/messages", params={"message_id": message_id})
    ).status_code == 403
    assert (
        await client.get(f"/__test__/channels/{CHANNEL_ID}/messages", headers=controls)
    ).json() == {"messages": [posted]}
    assert (
        await client.patch(
            permissions,
            headers=controls,
            json={"permissions": ["write", "read_all_messages", "delete"]},
        )
    ).status_code == 200
    for _ in range(2):
        deleted = await client.delete("/messages", params={"message_id": message_id})
        assert deleted.json() == recorded("delete-message")
    found = await client.get("/messages", params={"message_ids": message_id})
    assert found.json() == recorded("get-deleted-message")


async def test_upload_not_ready_and_published_bytes(managed_client):
    client, controls = managed_client
    await create_channel(client, controls)
    assert (
        await client.put(
            "/__test__/configuration",
            headers=controls,
            json={"ready_after_attempts": 2},
        )
    ).status_code == 200
    url, photo_id, token = await upload_photo(client)
    selector = {"chat_id": CHANNEL_ID}
    assert (
        await client.post(
            url, files={"data": ("photo.jpg", b"replacement", "image/jpeg")}
        )
    ).status_code == 409
    for _ in range(2):
        rejected = await client.post(
            "/messages", params=selector, json=photo_payload(token)
        )
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "attachment.not.ready"
        assert (await client.get("/messages", params=selector)).json() == {
            "messages": []
        }
    posted = await client.post("/messages", params=selector, json=photo_payload(token))
    assert posted.status_code == 200, posted.text
    attachment = posted.json()["message"]["body"]["attachments"][0]["payload"]
    assert attachment["photo_id"] == photo_id
    attachment_url = attachment["url"]
    request = client.build_request("GET", attachment_url)
    del request.headers["Authorization"]
    asset = await client.send(request)
    assert asset.headers["content-type"] == "image/png"
    assert asset.content == PHOTO.read_bytes()
    assert (await client.get("/__test__/uploads", headers=controls)).json()["uploads"][
        0
    ]["status"] == "ready"


async def test_upload_rejects_truncated_over_limit_and_expired(
    managed_client, monkeypatch
):
    client, controls = managed_client
    monkeypatch.setattr("emulator_uploads.MAX_FILE_BYTES", 16)
    monkeypatch.setattr("emulator_uploads.MAX_BODY_BYTES", 512)
    monkeypatch.setattr("emulator_uploads.monotonic", lambda: 10.0)
    await create_channel(client, controls)
    url = (await client.post("/uploads?type=image")).json()["url"]
    incomplete = (
        b'--image\r\nContent-Disposition: form-data; name="data"; filename="photo.jpg"\r\n'
        b"Content-Type: image/jpeg\r\n\r\nimage"
    )
    assert (
        await client.post(
            url,
            content=incomplete,
            headers={"Content-Type": "multipart/form-data; boundary=image"},
        )
    ).status_code == 400
    assert (
        await client.post(url, files={"data": ("photo.jpg", b"")})
    ).status_code == 400
    assert (
        await client.post(url, files={"data": ("photo.jpg", b"x" * 17)})
    ).status_code == 413
    assert (
        await client.post(url, files={"data": ("photo.jpg", b"x" * 600)})
    ).status_code == 413
    reply = await client.post(
        url, files={"data": ("photo.jpg", b"image", "image/jpeg")}
    )
    assert reply.status_code == 200, reply.text
    token = next(iter(reply.json()["photos"].values()))["token"]
    monkeypatch.setattr("emulator_uploads.monotonic", lambda: 10.0 + 901)
    assert (
        await client.post(
            "/messages", params={"chat_id": CHANNEL_ID}, json=photo_payload(token)
        )
    ).json()["code"] == "attachment.expired"
    assert (
        await client.post(url, files={"data": ("photo.jpg", b"image")})
    ).status_code == 410
    status = (await client.get("/__test__/state", headers=controls)).json()
    assert status["messages"] == 0


async def test_upload_time_readiness_and_parallel_same_url(managed_client, monkeypatch):
    client, controls = managed_client
    await create_channel(client, controls)
    monkeypatch.setattr("emulator_uploads.monotonic", lambda: 10.0)
    config = await client.put(
        "/__test__/configuration", headers=controls, json={"ready_delay_ms": 500}
    )
    assert config.status_code == 200
    url = (await client.post("/uploads?type=image")).json()["url"]
    results = await asyncio.gather(
        *(
            client.post(url, files={"data": (PHOTO.name, PHOTO.read_bytes())})
            for _ in range(2)
        )
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    reply = next(result for result in results if result.status_code == 200)
    token = next(iter(reply.json()["photos"].values()))["token"]
    payload = photo_payload(token)
    selector = {"chat_id": CHANNEL_ID}
    rejected = await client.post("/messages", params=selector, json=payload)
    assert rejected.json()["code"] == "attachment.not.ready"
    monkeypatch.setattr("emulator_uploads.monotonic", lambda: 10.5)
    results = await asyncio.gather(
        *(client.post("/messages", params=selector, json=payload) for _ in range(6))
    )
    ids = {result.json()["message"]["body"]["mid"] for result in results}
    assert len(ids) == 6
    parallel = await asyncio.gather(
        *(
            client.delete("/messages", params={"message_id": message_id})
            for message_id in ids
        )
    )
    assert all(result.json() == {"success": True} for result in parallel)
    assert (await client.get("/messages", params=selector)).json() == {"messages": []}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(
                token=BOT_TOKEN,
                management_token=MANAGEMENT_TOKEN,
                public_origin="http://emulator",
            )
        ),
        base_url="http://emulator",
        headers=HEADERS,
    ) as independent_client:
        assert (await independent_client.get(f"/chats/{CHANNEL_ID}")).status_code == 404
        assert (
            await independent_client.post(url, files={"data": ("photo.jpg", b"image")})
        ).status_code == 404


async def test_reset_waits_for_upload_to_finish(managed_client):
    client, controls = managed_client
    upload_url = (await client.post("/uploads?type=image")).json()["url"]
    started = asyncio.Event()
    finish = asyncio.Event()

    async def multipart_body():
        yield (
            b'--image\r\nContent-Disposition: form-data; name="data"; filename="photo.jpg"\r\n'
            b"Content-Type: image/jpeg\r\n\r\n"
        )
        started.set()
        await finish.wait()
        yield b"image\r\n--image--\r\n"

    async with asyncio.TaskGroup() as tasks:
        upload = tasks.create_task(
            client.post(
                upload_url,
                content=multipart_body(),
                headers={"Content-Type": "multipart/form-data; boundary=image"},
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        assert (
            await client.delete("/__test__/state", headers=controls)
        ).status_code == 409
        finish.set()

    assert upload.result().status_code == 200
    assert (await client.delete("/__test__/state", headers=controls)).json()[
        "uploads"
    ] == 0
    assert (
        await client.post(upload_url, files={"data": ("photo.jpg", b"image")})
    ).status_code == 404


async def test_maxapi_upload_publish_read_callback_and_delete_over_http():
    control_key = secrets.token_urlsafe(24)
    controls = {"X-Emulator-Token": control_key}
    async with live_emulator(control_key) as origin:
        bot = Bot(
            token=BOT_TOKEN,
            auto_requests=False,
            after_upload_attempts=3,
            after_upload_retry_delay=0,
        )
        bot.set_api_url(origin)
        try:
            async with httpx.AsyncClient(base_url=origin, headers=HEADERS) as client:
                await create_channel(client, controls)
                await client.put(
                    "/__test__/configuration",
                    headers=controls,
                    json={"ready_after_attempts": 2},
                )
                assert (await bot.get_chat_by_id(CHANNEL_ID)).chat_id == CHANNEL_ID
                assert (await bot.get_me_from_chat(CHANNEL_ID)).is_admin
                photo_data = PHOTO.read_bytes()
                attachment = await bot.upload_media(
                    InputMediaBuffer(photo_data, filename=PHOTO.stem, type="image")
                )
                sent = await bot.send_message(
                    chat_id=CHANNEL_ID, text="Nature", attachments=[attachment]
                )
                assert sent is not None
                assert sent.message.body is not None
                mid = sent.message.body.mid
                assert mid is not None
                assert len((await bot.get_messages(chat_id=CHANNEL_ID)).messages) == 1
                item = (
                    await client.get("/messages", params={"message_ids": mid})
                ).json()["messages"][0]
                photo = item["body"]["attachments"][0]
                request = client.build_request("GET", photo["payload"]["url"])
                del request.headers["Authorization"]
                assert (await client.send(request)).content == photo_data

                button = {"type": "callback", "text": "Like", "payload": "like"}
                keyboard = {
                    "type": "inline_keyboard",
                    "payload": {"buttons": [[button]]},
                }
                next_post = await client.post(
                    "/messages",
                    params={"chat_id": CHANNEL_ID},
                    json={
                        "text": "Nature",
                        "attachments": [
                            photo_payload(attachment.payload.token)["attachments"][0],
                            keyboard,
                        ],
                    },
                )
                assert_shape(next_post.json(), recorded("post-channel-image-keyboard"))
                callback_post = next_post.json()["message"]["body"]["mid"]
                await send_events(
                    client,
                    {
                        "type": "message_callback",
                        "message_id": callback_post,
                        "user_id": 2001,
                        "payload": "like",
                    },
                    headers=controls,
                )
                events = await bot.get_updates(
                    marker=0, timeout=0, types=[UpdateType.MESSAGE_CALLBACK]
                )
                assert_shape(events, recorded("updates-callback"))
                event = events["updates"][0]
                callback_id = event["callback"]["callback_id"]
                assert event["message"]["body"]["mid"] == callback_post
                assert (await bot.send_callback(callback_id)).success
                assert (
                    await client.get(
                        f"/__test__/callbacks/{callback_id}", headers=controls
                    )
                ).json()["answered"]
                assert (await bot.delete_message(mid)).success
                assert (await bot.delete_message(mid)).success
                assert not (await bot.get_messages(message_ids=[mid])).messages
        finally:
            await bot.close_session()
