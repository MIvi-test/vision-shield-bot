import asyncio
import hashlib
import secrets
from pathlib import Path

import httpx
import pytest
from emulator_fixtures import DownloadProfile
from emulator_models import DeliveryOptions, DeliveryRetention, MaxError
from emulator_state import State
from fastapi import Request
from max_emulator import LOCAL_TOKEN, create_app
from maxapi.types import MessageCreated

pytestmark = pytest.mark.anyio
ORIGIN = "http://emulator"
PNG = (Path(__file__).parents[1] / "apps/max-emulator/assets/seedling.png").read_bytes()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def emulator():
    management_token = secrets.token_urlsafe(24)
    app = create_app(
        token=LOCAL_TOKEN,
        management_token=management_token,
        public_origin=ORIGIN,
        witness_origin="http://witness",
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
        ) as client,
    ):
        yield client, {"X-Emulator-Token": management_token}


async def register(
    client, controls, content=PNG, name="seedling.png", mime="image/png"
):
    return await client.post(
        "/__test__/files",
        params={"name": name, "characteristic": "synthetic"},
        headers={**controls, "Content-Type": mime},
        content=content,
    )


async def poll(client, marker, **params):
    return await client.get(
        "/updates",
        params={"marker": marker, "timeout": 0, **params},
        headers={"Authorization": LOCAL_TOKEN},
    )


async def test_catalog_metadata_profiles_and_instance_isolation(emulator):
    client, controls = emulator
    assert (await register(client, {"Authorization": LOCAL_TOKEN})).status_code == 401
    response = await register(
        client, controls, name="../../image.jpg", mime="image/jpeg"
    )
    assert response.status_code == 201
    file = response.json()
    assert file["name"] == "../../image.jpg"
    assert file["size"] == len(PNG)
    assert file["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert file["actual_format"] == "png"
    assert file["declared_mime"] == "image/jpeg"
    assert file["characteristics"] == ["synthetic"]
    assert file["name"] not in file["url"]
    assert (await register(client, controls, b"")).json()["size"] == 0
    metadata = await client.get(f"/__test__/files/{file['file_id']}", headers=controls)
    assert metadata.json() == file
    download = await client.get(file["url"])
    assert download.content == PNG
    assert download.headers["Content-Type"] == "image/jpeg"
    profile_url = f"/__test__/files/{file['file_id']}/profile"

    profile = {
        "mime": "application/octet-stream",
        "chunk_bytes": 32 * 1024,
        "omit_content_length": True,
    }
    assert (
        await client.put(profile_url, json=profile, headers=controls)
    ).status_code == 200
    download = await client.get(file["url"])
    assert download.content == PNG
    assert download.headers["Content-Type"] == "application/octet-stream"
    assert "Content-Length" not in download.headers
    assert (
        await client.put(profile_url, json={"status": 503}, headers=controls)
    ).status_code == 200
    assert (await client.get(file["url"])).status_code == 503
    assert (
        await client.put(profile_url, json={"available": False}, headers=controls)
    ).status_code == 200
    assert (await client.get(file["url"])).status_code == 404

    target = (await register(client, controls, b"target", "target.bin")).json()
    await client.put(
        profile_url, json={"redirect": target["file_id"]}, headers=controls
    )
    assert (await client.get(file["url"], follow_redirects=True)).content == b"target"
    denied = await client.put(
        profile_url, json={"redirect": "http://unconfigured.invalid"}, headers=controls
    )
    assert denied.status_code == 422
    await client.put(profile_url, json={"redirect": "witness"}, headers=controls)
    response = await client.get(file["url"])
    assert response.status_code == 302
    assert response.headers["Location"] == "http://witness/witness"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(
                management_token=controls["X-Emulator-Token"], public_origin=ORIGIN
            )
        ),
    ) as other:
        assert (await other.get(file["url"])).status_code == 404
    assert (await client.delete("/__test__/state", headers=controls)).status_code == 200
    assert (await client.get(file["url"])).status_code == 404


async def test_fixture_content_type_is_preserved_in_attachment(emulator):
    client, controls = emulator
    content = b"<html><p>Fixture</p></html>"
    response = await register(client, controls, content, "fixture.html", "text/html")
    assert response.status_code == 201
    download = await client.get(response.json()["url"])
    assert download.content == content
    assert download.headers["Content-Type"].split(";")[0] == "text/html"
    assert download.headers["Content-Disposition"] == "attachment"
    assert download.headers["X-Content-Type-Options"] == "nosniff"


async def test_catalog_concurrent_quota_and_partial_cleanup(emulator, monkeypatch):
    client, controls = emulator
    monkeypatch.setattr("emulator_fixtures.MAX_FILE_BYTES", 8)
    monkeypatch.setattr("emulator_fixtures.MAX_TOTAL_BYTES", 10)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def upload():
        yield b"123456"
        started.set()
        await finish.wait()
        yield b"789"

    pending = asyncio.create_task(register(client, controls, upload()))
    try:
        async with asyncio.timeout(1):
            await started.wait()
        assert (
            await client.delete("/__test__/state", headers=controls)
        ).status_code == 409
        assert (await register(client, controls, b"12345")).status_code == 507
        assert (await register(client, controls, b"1234")).status_code == 201
    finally:
        finish.set()
        result = await pending
    assert result.status_code == 413
    assert (await register(client, controls, b"567890")).status_code == 201
    files = (await client.get("/__test__/files", headers=controls)).json()["files"]
    assert [file["size"] for file in files] == [4, 6]
    assert (await client.get(files[0]["url"])).content == b"1234"


async def test_atomic_batch_order_forward_and_replay(emulator):
    client, controls = emulator
    file = (await register(client, controls)).json()
    message = {"type": "message_created", "user_id": 2001}
    await client.post("/__test__/users", headers=controls, json={"user_id": 2001})
    await client.post(
        "/__test__/channels", headers=controls, json={"chat_id": -5001, "title": "test"}
    )
    channel_post = {**message, "chat_id": -5001, "text": "source"}
    invalid = await client.post(
        "/__test__/events",
        headers=controls,
        json={"events": [channel_post, {**message, "file_id": file["file_id"] + 1}]},
    )
    assert invalid.status_code == 404
    assert (await poll(client, 0)).json() == {"updates": [], "marker": 0}
    state = (await client.get("/__test__/state", headers=controls)).json()
    assert state["events"] == state["messages"] == 0

    response = await client.post(
        "/__test__/events",
        headers=controls,
        json={
            "events": [
                channel_post,
                {**message, "file_id": file["file_id"], "attachment_type": "file"},
                {**message, "text": "drop", "delivery": {"drop": True}},
            ],
            "order": [1, 0, 2],
        },
    )
    assert response.status_code == 201
    channel, attached, dropped = response.json()["events"]
    assert [item["marker"] for item in (channel, attached, dropped)] == [2, 1, None]
    assert "sender" not in channel["update"]["message"]
    assert MessageCreated.model_validate(channel["update"]).message.sender is None
    attachment = attached["update"]["message"]["body"]["attachments"][0]
    assert attachment["payload"]["fileId"] == file["file_id"]
    assert (await client.get(attachment["payload"]["url"])).content == PNG
    first_page = await poll(client, 0, limit=1)
    assert first_page.json() == {"updates": [attached["update"]], "marker": 1}
    second_page = await poll(client, 1, limit=1)
    assert second_page.json() == {"updates": [channel["update"]], "marker": 2}

    source_id = channel["update"]["message"]["body"]["mid"]
    forwarded = await client.post(
        "/__test__/events",
        headers=controls,
        json={"events": [{**message, "forward_message_id": source_id}]},
    )
    parsed = MessageCreated.model_validate(forwarded.json()["events"][0]["update"])
    assert parsed.message.link is not None
    assert parsed.message.link.message.mid == source_id

    replay = await client.post(
        f"/__test__/events/{attached['event_id']}/replay", headers=controls
    )
    assert replay.json() == {**attached, "marker": 4}
    detail = await client.get(
        f"/__test__/events/{attached['event_id']}", headers=controls
    )
    assert detail.json()["markers"] == [1, 4]
    assert (await poll(client, 3)).json() == {
        "updates": [attached["update"]],
        "marker": 4,
    }


async def test_parallel_batches_and_callback_filter(emulator):
    client, controls = emulator
    await client.post("/__test__/users", headers=controls, json={"user_id": 2001})
    sent = await client.post(
        "/messages?user_id=2001",
        headers={"Authorization": LOCAL_TOKEN},
        json={
            "text": "Choose",
            "attachments": [
                {
                    "type": "inline_keyboard",
                    "payload": {
                        "buttons": [
                            [{"type": "callback", "text": "Yes", "payload": "yes"}]
                        ]
                    },
                }
            ],
        },
    )
    callback = {
        "type": "message_callback",
        "message_id": sent.json()["message"]["body"]["mid"],
        "user_id": 2001,
        "payload": "yes",
    }
    await client.post("/__test__/users", headers=controls, json={"user_id": 2002})
    wrong_user = {**callback, "user_id": 2002}
    single = await client.post(
        "/__test__/callbacks",
        headers=controls,
        json={key: value for key, value in wrong_user.items() if key != "type"},
    )
    rejected = await client.post(
        "/__test__/events",
        headers=controls,
        json={
            "events": [
                {"type": "message_created", "user_id": 2001, "text": "valid"},
                wrong_user,
            ]
        },
    )
    assert single.status_code == rejected.status_code == 400
    assert single.json()["code"] == rejected.json()["code"] == "callback.invalid"
    assert (await poll(client, 0)).json() == {"updates": [], "marker": 0}
    batch = {
        "events": [
            {"type": "message_created", "user_id": 2001, "text": "hello"},
            callback,
        ]
    }
    results = await asyncio.gather(
        *(
            client.post("/__test__/events", headers=controls, json=batch)
            for _ in range(5)
        )
    )
    batches = [response.json()["events"] for response in results]
    assert sorted(item["marker"] for items in batches for item in items) == list(
        range(1, 11)
    )
    assert all(items[1]["marker"] == items[0]["marker"] + 1 for items in batches)
    first_callback = batches[0][1]
    replay = await client.post(
        f"/__test__/events/{first_callback['event_id']}/replay", headers=controls
    )
    assert replay.json() == {**first_callback, "marker": 11}
    updates = (await poll(client, 0, types="message_callback")).json()
    assert updates["marker"] == 11
    assert len(updates["updates"]) == 6
    assert updates["updates"].count(first_callback["update"]) == 2


async def test_delayed_delivery_wakes_poll_and_history_retention(emulator):
    client, controls = emulator
    await client.post("/__test__/users", headers=controls, json={"user_id": 2001})
    message = {"type": "message_created", "user_id": 2001, "text": "later"}
    response = await client.post(
        "/__test__/events",
        headers=controls,
        json={"events": [{**message, "delivery": {"delay_ms": 150}}]},
    )
    event = response.json()["events"][0]
    assert event["marker"] is None
    assert (await poll(client, 0)).json() == {"updates": [], "marker": 0}
    awaited = await poll(client, 0, timeout=1)
    assert awaited.json() == {"updates": [event["update"]], "marker": 1}
    await client.put("/__test__/events/retention", headers=controls, json={"count": 1})
    await client.post("/__test__/events", headers=controls, json={"events": [message]})
    expired = await poll(client, 0)
    assert expired.status_code == 409
    assert expired.json()["code"] == "marker.expired"
    assert (await poll(client, 1)).json()["marker"] == 2
    cleared = await client.delete("/__test__/events/deliveries", headers=controls)
    assert cleared.json() == {"marker": 2, "oldest_marker": 2}
    assert (await poll(client, 2)).json() == {"updates": [], "marker": 2}
    assert (await poll(client, 3)).status_code == 400
    replay = await client.post(
        f"/__test__/events/{event['event_id']}/replay", headers=controls
    )
    assert replay.json() == {**event, "marker": 3}


async def test_clock_drives_retention_and_poll_cancellation():
    now = 100.0
    state = State(extended=True, clock=lambda: now)
    async with state.changed:
        state.events.set_retention(DeliveryRetention(ttl_ms=1000))
        event = state.events.add({"update_type": "message_created"})
        state.events.schedule([(event, DeliveryOptions(delay_ms=500))])
        assert state.summary()["marker"] == 0
        now = 100.5
        assert state.summary()["marker"] == 1
        now = 101.5
        assert state.summary()["oldest_marker"] == 1
    waiting = asyncio.create_task(state.poll(1, 100, 30, set()))
    try:
        async with asyncio.timeout(1):
            while not state.events.active_polls:
                await asyncio.sleep(0)
        async with state.changed:
            state.events.clear_deliveries()
        assert not waiting.done()
    finally:
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert state.events.active_polls == 0
    assert await state.poll(1, 100, 0, set()) == {"updates": [], "marker": 1}


@pytest.mark.parametrize("already_published", [False, True])
async def test_long_poll_excludes_deliveries_after_deadline_on_late_wakeup(
    already_published,
):
    now = 100.0
    state = State(extended=True, clock=lambda: now)
    async with state.changed:
        early = state.events.add({"update_type": "message_created"})
        late = state.events.add({"update_type": "message_callback"})
        state.events.schedule(
            [
                (early, DeliveryOptions(delay_ms=900)),
                (late, DeliveryOptions(delay_ms=1050)),
            ]
        )
    async with asyncio.timeout(2):
        waiting = asyncio.create_task(state.poll(0, 100, 1, {"message_callback"}))
        while not state.events.active_polls:
            await asyncio.sleep(0)
        async with state.changed:
            now = 101.15
            if already_published:
                assert state.summary()["marker"] == 2
            state.changed.notify_all()
        assert await waiting == {"updates": [], "marker": 1}
    assert await state.poll(1, 100, 0, {"message_callback"}) == {
        "updates": [late.update],
        "marker": 2,
    }


async def test_fixture_expiry_is_independent_of_bytes():
    now = 100.0
    state = State(extended=True, clock=lambda: now)

    async def receive():
        return {"type": "http.request", "body": b"fixture", "more_body": False}

    try:
        catalog = state.fixtures
        request = Request({"type": "http", "headers": []}, receive)
        file = await catalog.register(request, "fixture.bin", [])
        catalog.configure(file.id, DownloadProfile(ttl_ms=1000))
        now = 100.99
        assert catalog.download(file.path.name, ORIGIN).status_code == 200
        now = 101.0
        with pytest.raises(MaxError) as expired:
            catalog.download(file.path.name, ORIGIN)
        assert expired.value.status == 410
        assert expired.value.code == "file.expired"
        assert file.path.read_bytes() == b"fixture"
        catalog.configure(file.id, DownloadProfile())
        assert catalog.download(file.path.name, ORIGIN).status_code == 200
    finally:
        state.fixtures.close()
