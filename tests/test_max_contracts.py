"""CT-01..03. Raw MAX HTTP responses versus all S1-04 observations."""

from importlib.metadata import version

import httpx
import pytest
from emulator_fault_models import ROUTES
from emulator_support import BOT_HEADERS, BOT_TOKEN, MANAGEMENT_TOKEN, PHOTO_PATH
from max_contracts.bindings import Bindings
from max_contracts.comparator import compare
from max_contracts.registry import CASES, REGISTRY, SDK
from max_contracts.scenario import (
    CHANNEL,
    KEYBOARD,
    ORIGIN,
    USER,
    callback,
    polling,
    setup,
)
from max_contracts.sources import FIXTURES, EmulatorSource, RecordedSource
from max_emulator import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_registry_covers_recordings():
    assert f"maxapi {version('maxapi')}" == SDK
    assert len(REGISTRY) == len(CASES) == 22
    assert REGISTRY.keys() == {path.stem for path in FIXTURES.glob("*.json")}
    for case in CASES:
        sample = RecordedSource().read(case)
        route = ROUTES[case.operation]
        assert (sample.method, sample.path) == (route.method, route.route)


async def test_all_recordings_over_http():
    app = create_app(BOT_TOKEN, management_token=MANAGEMENT_TOKEN, public_origin=ORIGIN)
    seen = set()
    ids = Bindings()

    def check(name: str, response: httpx.Response, bindings=ids):
        compare(REGISTRY[name], EmulatorSource(response), bindings, ORIGIN)
        seen.add(name)
        return response.json()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            base_url=ORIGIN, headers=BOT_HEADERS, transport=httpx.ASGITransport(app=app)
        ) as client,
    ):
        await setup(client)
        check("get-me", await client.get("/me"))
        check(
            "get-channel-membership", await client.get(f"/chats/{CHANNEL}/members/me")
        )
        marker = 0
        async for name in polling(client):
            batch = check(
                name,
                await client.get("/updates", params={"marker": marker, "timeout": 0}),
            )
            assert batch["marker"] == marker + len(batch["updates"])
            marker = batch["marker"]

        async def send(chat, text, *attachments):
            return await client.post(
                "/messages",
                params={"chat_id": chat},
                json={"text": text, "attachments": attachments},
            )

        await send(CHANNEL, "synthetic-1013")
        check("get-channel", await client.get(f"/chats/{CHANNEL}"))
        check("post-message-text", await send(USER, "synthetic-1007"))

        async def upload():
            link = check("post-uploads-image", await client.post("/uploads?type=image"))
            request = client.build_request(
                "POST",
                link["url"],
                files={"data": (PHOTO_PATH.name, PHOTO_PATH.read_bytes(), "image/png")},
            )
            del request.headers["Authorization"]
            # A single upload recording is replayed for two distinct slots.
            uploaded = check(
                "upload-image-response", await client.send(request), Bindings()
            )
            return {"type": "image", "payload": next(iter(uploaded["photos"].values()))}

        check("post-message-image", await send(USER, "", await upload()))
        posted = check(
            "post-channel-image-keyboard",
            await send(CHANNEL, "synthetic-1010", await upload(), KEYBOARD),
        )
        mid = posted["message"]["body"]["mid"]
        check(
            "get-channel-messages",
            await client.get("/messages", params={"chat_id": CHANNEL}),
        )
        for name in ("get-message-by-id", "get-message-statistics"):
            check(name, await client.get("/messages", params={"message_ids": mid}))
        await callback(client, mid)
        response = await client.get("/updates", params={"marker": marker, "timeout": 0})
        # CT-03: a valid string pointing to another post must fail even when
        # the rest of the callback (including the original seq) is unchanged.
        wrong = response.json()
        wrong["updates"][0]["message"]["body"]["mid"] = "different-post"
        altered = httpx.Response(200, request=response.request, json=wrong)
        with pytest.raises(AssertionError, match="/updates/0/message/body/mid"):
            check("updates-callback", altered)
        events = check("updates-callback", response)
        callback_id = events["updates"][0]["callback"]["callback_id"]
        check(
            "post-callback-answer",
            await client.post("/answers", params={"callback_id": callback_id}, json={}),
        )
        for _ in range(2):
            check(
                "delete-message",
                await client.delete("/messages", params={"message_id": mid}),
            )
        check(
            "get-deleted-message",
            await client.get("/messages", params={"message_ids": mid}),
        )
        assert seen == REGISTRY.keys()


def test_dynamic_fields_are_scoped_and_errors_do_not_leak_values():
    case = REGISTRY["get-me"]
    data = RecordedSource().read(case).body
    data.update(
        first_name="Another bot",
        last_activity_time=1800001111111,
        avatar_url=ORIGIN + "/avatar.png",
        full_avatar_url=ORIGIN + "/avatar.png",
    )
    ids = Bindings()

    def verify(status=200, **changes):
        request = httpx.Request("GET", ORIGIN + "/me")
        response = httpx.Response(status, json=data | changes, request=request)
        compare(case, EmulatorSource(response), ids, ORIGIN)

    verify()
    with pytest.raises(AssertionError, match="HTTP 200, got 400"):
        verify(400)
    for field, value in (
        ("is_bot", 1),
        ("is_bot", False),
        ("first_name", None),
        ("last_activity_time", 42),
        ("avatar_url", "https://example.invalid/private"),
    ):
        with pytest.raises(AssertionError, match="/" + field) as failure:
            verify(**{field: value})
        assert "private" not in str(failure.value)


def test_distinct_messages_cannot_collapse_to_one_id():
    ids = Bindings()
    assert ids.bind("message", "first", "id")
    assert not ids.bind("message", "second", "id")
    assert ids.bind("callback", "second", "id")
    assert ids.bind("message", "second", "another")
