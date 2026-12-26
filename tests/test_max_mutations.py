"""CT-04..09. Verify each edit on the wire and separately with the installed maxapi."""

import json

import httpx
import pytest
from emulator_fault_models import Profile
from emulator_fault_store import load_profile, save_profile
from emulator_mutations import Mutation
from emulator_support import (
    BOT_HEADERS,
    BOT_TOKEN,
    MANAGEMENT_HEADERS,
    live_emulator,
    send_events,
)
from max_contracts.bindings import Bindings
from max_contracts.comparator import compare
from max_contracts.registry import REGISTRY
from max_contracts.scenario import CHANNEL, incoming, setup
from max_contracts.sources import EmulatorSource
from maxapi import Bot
from maxapi.exceptions.max import MaxApiError
from maxapi.methods.types.getted_updates import get_update_model
from maxapi.types.updates import MessageCreated
from pydantic import ValidationError

pytestmark = pytest.mark.anyio
RULES = "/__test__/faults"
SENDER = "/updates/0/message/sender"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def rule(operation, **edit):
    return {
        "id": "edit",
        "phase": "after_effect",
        "match": {"operation": operation},
        "action": {"type": "mutate_response", **edit},
    }


@pytest.mark.parametrize(
    ("name", "edit", "violation"),
    [
        pytest.param(
            "get-me",
            {"op": "add", "path": "/future", "value": True},
            "extra field",
            id="extra",
        ),
        pytest.param(
            "updates-text", {"op": "remove", "path": SENDER}, "sender", id="optional"
        ),
        pytest.param(
            "get-me", {"op": "remove", "path": "/user_id"}, "user_id", id="required"
        ),
        pytest.param(
            "get-me",
            {"op": "replace", "path": "/user_id", "value": "1001"},
            "expected int, got str",
            id="coercion",
        ),
        pytest.param(
            "get-channel",
            {"op": "replace", "path": "/type", "value": "future"},
            "/type",
            id="unknown-enum",
        ),
        pytest.param(
            "updates-text",
            {"op": "replace", "path": "/updates", "value": []},
            "expected 1 elements",
            id="empty",
        ),
        pytest.param(
            "updates-text",
            {"op": "replace", "path": "/updates/0/message/body", "value": []},
            "expected dict",
            id="nesting",
        ),
        pytest.param("get-me", {"op": "corrupt_json"}, "malformed body", id="syntax"),
    ],
)
async def test_wire_and_sdk_before_during_and_after_mutation(name, edit, violation):
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await setup(client)
        case = REGISTRY[name]
        endpoint = {
            "get-me": "/me",
            "updates-text": "/updates?marker=0&timeout=0",
            "get-channel": f"/chats/{CHANNEL}",
        }[name]
        if name == "updates-text":
            await send_events(client, incoming(text="synthetic-1007"))
        elif name == "get-channel":
            for text in ("one", "two"):
                (
                    await client.post(
                        "/messages", params={"chat_id": CHANNEL}, json={"text": text}
                    )
                ).raise_for_status()
        (
            await client.post(
                RULES, headers=MANAGEMENT_HEADERS, json=rule(case.operation, **edit)
            )
        ).raise_for_status()
        ids = Bindings()
        bot = Bot(token=BOT_TOKEN, auto_requests=False)
        bot.set_api_url(origin)
        try:
            for enabled in (False, True, False):
                (
                    await client.patch(
                        f"{RULES}/edit",
                        headers=MANAGEMENT_HEADERS,
                        json={"enabled": enabled},
                    )
                ).raise_for_status()
                raw = await client.get(endpoint)
                assert raw.status_code == 200
                if enabled:
                    with pytest.raises(AssertionError, match=violation):
                        compare(case, EmulatorSource(raw), ids, origin)
                    if edit.get("path") == SENDER:
                        compare(
                            case, EmulatorSource(raw), ids, origin, allow_optional=True
                        )
                else:
                    compare(case, EmulatorSource(raw), ids, origin)
                await check_sdk(bot, name, edit if enabled else {})
            counts = (
                await client.get(f"{RULES}/edit", headers=MANAGEMENT_HEADERS)
            ).json()
            assert counts["triggered"] == 2
        finally:
            await bot.close_session()


async def check_sdk(bot, name, edit):
    op = edit.get("op")
    if name == "get-me":
        if op == "corrupt_json":
            with pytest.raises(MaxApiError) as error:
                await bot.get_me()
            assert error.value.code == 200
        elif op == "remove":
            with pytest.raises(ValidationError) as error:
                await bot.get_me()
            assert error.value.errors()[0]["type"] == "missing"
        else:
            me = await bot.get_me()
            assert type(me.user_id) is int and me.user_id == 1001
            assert "future" not in me.model_dump()
    elif name == "get-channel":
        if op:
            with pytest.raises(ValidationError) as error:
                await bot.get_chat_by_id(CHANNEL)
            assert error.value.errors()[0]["type"] == "enum"
        else:
            assert (await bot.get_chat_by_id(CHANNEL)).chat_id == CHANNEL
    else:
        batch = await bot.get_updates(marker=0, timeout=0)
        if edit.get("path") == "/updates":
            assert batch["updates"] == []
            return
        model = await get_update_model(batch["updates"][0], bot)
        if op == "replace":
            assert model is None
        else:
            assert isinstance(model, MessageCreated)
            assert (model.message.sender is None) == (op == "remove")


async def test_after_effect_preserves_post_and_quota_on_missing_path():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await setup(client)
        body = rule(
            "send_message",
            op="replace",
            path="/message/sender/first_name",
            value="changed",
        )
        body.update(enabled=True, max_triggers=1)
        (
            await client.post(RULES, headers=MANAGEMENT_HEADERS, json=body)
        ).raise_for_status()
        # A channel post has no sender, so the first edit must still be available.
        first = await client.post(
            "/messages", params={"chat_id": CHANNEL}, json={"text": "channel"}
        )
        assert "sender" not in first.json()["message"]
        for text in ("edited", "normal"):
            response = await client.post(
                "/messages", params={"user_id": 2001}, json={"text": text}
            )
            message = response.json()["message"]
            assert (message["sender"]["first_name"] == "changed") == (text == "edited")
            stored = await client.get(
                "/messages", params={"message_ids": message["body"]["mid"]}
            )
            assert stored.json()["messages"][0]["sender"]["first_name"] != "changed"
        counts = (await client.get(f"{RULES}/edit", headers=MANAGEMENT_HEADERS)).json()
        assert (counts["matched"], counts["triggered"]) == (2, 1)


@pytest.mark.parametrize(
    "patch",
    [
        {"phase": "before_effect"},
        {"match": {}},
        {"match": {"operation": "download_fixture"}},
        {"action": {"type": "mutate_response", "op": "remove", "path": "/broken~2"}},
        {"action": {"type": "mutate_response", "op": "replace", "path": "/field"}},
        {
            "action": {
                "type": "mutate_response",
                "op": "add",
                "path": "invalid",
                "value": True,
            }
        },
        {"action": {"type": "mutate_response", "op": "corrupt_json", "path": "/field"}},
    ],
)
def test_invalid_mutation(patch):
    with pytest.raises(ValidationError):
        Profile.model_validate(
            {"rules": [rule("get_me", op="remove", path="/field") | patch]}
        )


def test_pointer_escaping_arrays_and_yaml_null(tmp_path):
    profile = Profile.model_validate(
        {"rules": [rule("get_me", op="add", path="/x~1y/~0key/-", value=None)]}
    )
    target = tmp_path / "profile.yaml"
    save_profile(target, profile)
    action = load_profile(target).rules[0].action
    assert isinstance(action, Mutation)
    data = {"x/y": {"~key": [1]}}
    assert json.loads(bytes(action.response(data).body)) == {"x/y": {"~key": [1, None]}}
    assert data == {"x/y": {"~key": [1]}}
    for path in ("/x~1y/~0key/01", "/x~1y/~0key/2", "/x~1y/~0key/-1"):
        change = Mutation(type="mutate_response", op="remove", path=path)
        assert not change.applies(data)


async def test_editing_one_delivery_leaves_replay_and_original_intact():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await setup(client)
        (event,) = await send_events(client, incoming(text="original"))
        (
            await client.post(
                f"/__test__/events/{event['event_id']}/replay",
                headers=MANAGEMENT_HEADERS,
                json={},
            )
        ).raise_for_status()
        edit = rule(
            "get_updates",
            op="replace",
            path="/updates/0/message/body/text",
            value="changed",
        )
        edit.update(enabled=True, max_triggers=1)
        (
            await client.post(RULES, headers=MANAGEMENT_HEADERS, json=edit)
        ).raise_for_status()
        for expected in (["changed", "original"], ["original", "original"]):
            batch = (await client.get("/updates?marker=0&timeout=0")).json()
            assert [
                item["message"]["body"]["text"] for item in batch["updates"]
            ] == expected
