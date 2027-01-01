"""S2-14 acceptance against the public HTTP boundary and deterministic clocks."""

import asyncio
import os
import subprocess
import sys
import threading

import httpx
import pytest
from emulator_fault_models import ROUTES, Bucket, Delay, Profile, Window
from emulator_fault_store import load_profile, save_profile
from emulator_faults import Engine
from emulator_max_api import bot_router, file_router
from emulator_models import MaxError
from emulator_rate_limits import Limiter
from emulator_state import State
from emulator_support import (
    BOT_HEADERS,
    BOT_TOKEN,
    MANAGEMENT_TOKEN,
    PHOTO_PATH,
    add_user,
    live_emulator,
    upload_fixture,
)
from emulator_support import MANAGEMENT_HEADERS as CONTROL
from fastapi.routing import APIRoute
from max_emulator import create_app
from maxapi import Bot
from maxapi.types.input_media import InputMediaBuffer

pytestmark = pytest.mark.anyio
RULES = "/__test__/faults"
PROFILE = "/__test__/fault-profile"
LIMITS = "/__test__/rate-limits"
CHANNEL = -5001
SEND = "/messages?chat_id=-5001"
HISTORY = "/__test__/channels/-5001/messages"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def local():
    app = create_app(
        BOT_TOKEN, management_token=MANAGEMENT_TOKEN, public_origin="http://emulator"
    )
    return httpx.AsyncClient(
        base_url="http://emulator",
        headers=BOT_HEADERS,
        transport=httpx.ASGITransport(app=app),
    )


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_EMULATOR_PROFILE", str(tmp_path / "profile.yaml"))
    monkeypatch.delenv("MAX_EMULATOR_LOAD_PROFILE", raising=False)
    async with local() as client:
        yield client


def rule(kind="unavailable", **options):
    return {
        "id": "r",
        "enabled": True,
        "phase": "before_effect",
        "action": {"type": kind},
        **options,
    }


async def install(client, **options):
    result = await client.post(RULES, headers=CONTROL, json=rule(**options))
    assert result.status_code == 201, result.text


async def stats(client, key="r"):
    return (
        (await client.get(f"{RULES}/{key}", headers=CONTROL)).raise_for_status().json()
    )


async def wait_for_trigger(client, key="r"):
    while not (await stats(client, key))["triggered"]:  # noqa: ASYNC110 - HTTP polling
        await asyncio.sleep(0.001)


async def messages(client):
    return (
        (await client.get(HISTORY, headers=CONTROL))
        .raise_for_status()
        .json()["messages"]
    )


async def channel(client):
    (
        await client.post(
            "/__test__/channels",
            headers=CONTROL,
            json={"chat_id": CHANNEL, "title": "Test"},
        )
    ).raise_for_status()


async def test_fault_01_05_06_auth_filters_occurrence(client):
    assert (await client.get(RULES)).status_code == 401
    assert (
        await client.get(RULES, headers={"X-Emulator-Token": BOT_TOKEN})
    ).status_code == 401
    await install(
        client,
        enabled=False,
        occurrence=2,
        max_triggers=1,
        match={
            "operation": "get_updates",
            "method": "GET",
            "route": "/updates",
            "query": {"timeout": "0"},
        },
    )
    url = "/updates?timeout=0"
    assert (await client.get(url)).is_success
    assert (
        await client.patch(RULES + "/r", headers=CONTROL, json={"enabled": True})
    ).is_success
    assert (await client.get("/me")).is_success
    assert (await client.get("/updates?timeout=00")).is_success
    assert [(await client.get(url)).status_code for _ in range(3)] == [200, 503, 200]
    assert (await stats(client))["matched"] == 3


@pytest.mark.parametrize("phase,expected", [("before_effect", 0), ("after_effect", 1)])
async def test_fault_02_03_04_real_timeout(phase, expected):
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await channel(client)
        url = (await client.post("/uploads?type=image")).json()["url"]
        photos = (
            await client.post(
                url, files={"data": ("photo.png", PHOTO_PATH.read_bytes(), "image/png")}
            )
        ).json()["photos"]
        ((photo_id, photo),) = photos.items()
        body = {
            "attachments": [{"type": "image", "payload": {"token": photo["token"]}}]
        }
        await install(
            client,
            phase=phase,
            match={"operation": "send_message", "chat_id": CHANNEL},
            max_triggers=1,
            action={"type": "timeout", "delay_ms": 240},
        )
        with pytest.raises(httpx.ReadTimeout):
            await client.post(SEND, json=body, timeout=0.1)
        assert len(await messages(client)) == expected
        await asyncio.sleep(0.26)
        rows = await messages(client)
        assert len(rows) == expected
        assert (await stats(client))["matched"] == 1
        assert (await stats(client))["triggered"] == 1
        if expected:
            assert rows[0]["body"]["attachments"][0]["payload"]["photo_id"] == int(
                photo_id
            )
            (await client.post(SEND, json=body)).raise_for_status()
            assert len({item["body"]["mid"] for item in await messages(client)}) == 2


async def test_fault_07_08_priority_and_last_quota(client):
    await install(client, id="b", kind="not_found")
    await install(client, id="a", kind="access_denied")
    await install(
        client,
        id="z",
        priority=1,
        max_triggers=1,
        action={"type": "delay", "delay_ms": 50},
    )
    responses = await asyncio.gather(*(client.get("/me") for _ in range(48)))
    assert sum(r.status_code == 200 for r in responses) == 1
    assert sum(r.status_code == 403 for r in responses) == 47
    for key in ("a", "b", "z"):
        assert (await stats(client, key))["matched"] == 48
    assert (await stats(client, "b"))["triggered"] == 0


async def test_fault_09_snapshot_and_delete(client):
    await install(client, id="pause", action={"type": "delay", "delay_ms": 180})
    await install(client, phase="after_effect", max_triggers=1)
    task = asyncio.create_task(client.get("/me"))
    async with asyncio.timeout(1):
        await wait_for_trigger(client, "pause")
    assert (await client.post(PROFILE + "/reset", headers=CONTROL)).status_code == 409
    assert (
        await client.patch(RULES + "/pause", headers=CONTROL, json={"enabled": False})
    ).is_success
    assert (await client.delete(RULES + "/r", headers=CONTROL)).is_success
    await install(client, kind="not_found", phase="after_effect", max_triggers=1)
    assert (await task).status_code == 503
    assert (await client.get("/me")).is_success
    assert (await stats(client))["triggered"] == 1
    assert (
        await client.put(RULES + "/r", headers=CONTROL, json=rule())
    ).status_code == 409
    assert (
        await client.put(RULES + "/r?reset=true", headers=CONTROL, json=rule())
    ).is_success


async def test_fault_10_11_seed_and_ttl():
    now = 1.0

    def run():
        engine = Engine(lambda: now)
        profile = Profile.model_validate(
            {
                "seed": 87,
                "rules": [
                    rule(
                        probability=0.5,
                        ttl_ms=500,
                        action={"type": "delay", "delay_ms": 1, "jitter_ms": 100},
                    )
                ],
            }
        )
        engine.install(profile)
        return engine

    first, second = run(), run()

    def sequence(engine):
        return [
            engine.choose(engine.profile.seed, "before_effect", engine.profile.rules)
            for _ in range(60)
        ]

    actions = sequence(first)
    assert actions == sequence(second)
    assert (
        None in actions
        and len({a.delay_ms for a in actions if isinstance(a, Delay)}) > 5
    )
    now = 1.5
    assert not any(sequence(first))


@pytest.mark.parametrize(
    "patch",
    [
        {"phase": "other"},
        {"priority": True},
        {"unknown": 1},
        {"ttl_ms": 0},
        {"max_triggers": 0},
        {"probability": 2},
        {"match": {"operation": "send_message", "route": "/me"}},
        {"action": {"type": "delay", "delay_ms": -1}},
        {"action": {"type": "stream_abort", "after_bytes": 1}},
    ],
)
async def test_fault_12_atomic_validation(client, patch):
    await install(client)
    assert (
        await client.put(RULES + "/r", headers=CONTROL, json=rule(**patch))
    ).status_code == 422
    assert (await client.get("/me")).status_code == 503


async def test_fault_13_16_atomic_limits(client):
    await add_user(client)
    await add_user(client, 2002)
    limits = [
        {
            "id": "global",
            "enabled": True,
            "scope": "bot",
            "limit": 3,
            "window_ms": 10000,
        },
        {
            "id": "chat",
            "enabled": True,
            "scope": "recipient",
            "operation": "send_message",
            "limit": 2,
            "window_ms": 5000,
            "retry_after": True,
        },
    ]
    (await client.put(LIMITS, headers=CONTROL, json=limits)).raise_for_status()
    await install(client, max_triggers=1, kind="rate_limited")

    async def send(target):
        return await client.post("/messages?" + target, json={"text": "test"})

    forced = await send("user_id=2001")
    assert forced.status_code == 429 and "Retry-After" not in forced.headers
    assert (await send("chat_id=2001")).is_success
    refused = await send("user_id=2001")
    assert refused.status_code == 429 and refused.headers["Retry-After"] == "5"
    assert refused.json() == forced.json()
    assert (await send("user_id=2002")).is_success
    assert (await send("user_id=2001")).headers["Retry-After"] == "10"
    assert (await stats(client))["matched"] == 3
    assert (await client.get("/updates?timeout=0")).status_code == 429


async def test_fault_14_15_boundary_and_capacity(monkeypatch):
    limiter = Limiter()
    window = Window(id="g", scope="bot", limit=1, window_ms=1000, enabled=True)
    bucket = Bucket(
        algorithm="token_bucket",
        id="b",
        scope="bot",
        operation="get_me",
        capacity=1,
        refill_per_second=2,
        enabled=True,
        retry_after=True,
    )
    assert limiter.admit([bucket], 1, "get_me", None, 0)[0]
    assert limiter.admit([bucket], 1, "get_me", None, 0.499) == (False, 1)
    assert limiter.admit([bucket], 1, "get_me", None, 0.5)[0]
    assert limiter.admit([bucket], 1, "get_updates", None, 0.5)[0]
    assert limiter.admit([window], 1, "get_me", None, 0.5)[0]
    assert limiter.admit([window], 2, "get_me", None, 0.5)[0]
    assert not limiter.admit([window], 1, "get_me", None, 1.499)[0]
    assert limiter.admit([window], 1, "get_me", None, 1.5)[0]
    monkeypatch.setattr("emulator_rate_limits.MAX_KEYS", 1)
    with pytest.raises(MaxError):
        limiter.admit([window], 2, "get_me", None, 1.5)
    assert not limiter.admit([window], 1, "get_me", None, 1.6)[0]
    assert limiter.admit([window], 2, "get_me", None, 2.5)[0]


@pytest.mark.parametrize("kind,status", [("access_denied", 403), ("not_found", 404)])
async def test_fault_17_restore(client, kind, status):
    await channel(client)
    await install(client, kind=kind, match={"chat_id": CHANNEL})
    assert (await client.post(SEND, json={"text": "a"})).status_code == status
    assert not await messages(client)
    (
        await client.patch(RULES + "/r", headers=CONTROL, json={"enabled": False})
    ).raise_for_status()
    assert (await client.post(SEND, json={"text": "b"})).is_success


async def test_fault_18_socket():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        file_id = await upload_fixture(client)
        url = (await client.get(f"/__test__/files/{file_id}", headers=CONTROL)).json()[
            "url"
        ]
        await install(
            client,
            match={"file_id": file_id},
            phase="after_effect",
            action={"type": "stream_abort", "after_bytes": 5},
            max_triggers=1,
        )
        with pytest.raises(httpx.RemoteProtocolError):
            await client.get(url)
        assert (await client.get(url)).content == PHOTO_PATH.read_bytes()
        await install(
            client, id="connection", kind="disconnect", match={"operation": "get_me"}
        )
        with pytest.raises(httpx.RemoteProtocolError):
            await client.get("/me")
        assert (await client.get("/subscriptions")).is_success


async def test_sdk_internal_attempts():
    async with (
        live_emulator() as origin,
        httpx.AsyncClient(base_url=origin, headers=BOT_HEADERS) as client,
    ):
        await channel(client)
        await install(
            client,
            kind="attachment_not_ready",
            match={"operation": "send_message"},
            max_triggers=2,
        )
        bot = Bot(
            token=BOT_TOKEN,
            auto_requests=False,
            after_upload_attempts=3,
            after_upload_retry_delay=0,
        )
        bot.set_api_url(origin)
        try:
            photo = await bot.upload_media(
                InputMediaBuffer(
                    PHOTO_PATH.read_bytes(), filename="photo", type="image"
                )
            )
            await bot.send_message(chat_id=CHANNEL, text="Photo", attachments=[photo])
            assert (await stats(client))["matched"] == 3
            assert len(await messages(client)) == 1
        finally:
            await bot.close_session()


async def test_yaml_lifecycle(client, monkeypatch, tmp_path):
    path = tmp_path / "profile.yaml"
    await install(client, max_triggers=1)
    assert not path.exists()
    assert (await client.post(PROFILE + "/save", headers=CONTROL)).is_success
    raw = path.read_text()
    assert all(
        s not in raw for s in (BOT_TOKEN, MANAGEMENT_TOKEN, "matched", "triggered")
    )
    assert (await client.get("/me")).status_code == 503
    assert (await client.post(PROFILE + "/reload", headers=CONTROL)).is_success
    assert (await client.get("/me")).is_success
    monkeypatch.setenv("MAX_EMULATOR_LOAD_PROFILE", "1")
    async with local() as restarted:
        assert (await restarted.get("/me")).status_code == 503
    for invalid in (
        "seed: 1\nseed: 2",
        "rules: &a [*a]",
        "[" * 20 + "]" * 20,
        "version: 8",
        "seed: " + BOT_TOKEN,
        "x" * 262145,
    ):
        path.write_text(invalid)
        response = await client.post(PROFILE + "/reload", headers=CONTROL)
        assert response.status_code == 422 and BOT_TOKEN not in response.text
        assert (await stats(client))["triggered"] == 1
    path.write_text(raw)

    def fail(*args):
        raise OSError

    monkeypatch.setattr("emulator_fault_store.os.replace", fail)
    assert (await client.post(PROFILE + "/save", headers=CONTROL)).status_code == 503
    assert path.read_text() == raw


async def test_cancel_keeps_quota_and_active_configuration(client):
    await install(
        client,
        match={"operation": "get_me"},
        action={"type": "delay", "delay_ms": 5000},
        max_triggers=1,
    )
    pending = asyncio.create_task(client.get("/me"))
    async with asyncio.timeout(1):
        await wait_for_trigger(client)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert (await client.get("/me")).is_success
    assert (await stats(client))["triggered"] == 1
    assert (await client.post(RULES + "/r/reset", headers=CONTROL)).is_success
    assert (await stats(client))["matched"] == 0


async def test_budget_reload_and_recreation(client):
    budget = {
        "id": "g",
        "scope": "bot",
        "window_ms": 60000,
        "enabled": True,
        "limit": 1,
    }
    (await client.put(LIMITS, headers=CONTROL, json=[budget])).raise_for_status()
    (await client.post(PROFILE + "/save", headers=CONTROL)).raise_for_status()
    assert (await client.get("/me")).is_success
    (await client.put(LIMITS, headers=CONTROL, json=[])).raise_for_status()
    (await client.post(PROFILE + "/reload", headers=CONTROL)).raise_for_status()
    assert (await client.get("/me")).status_code == 429
    budget["limit"] = 2
    assert (await client.put(LIMITS, headers=CONTROL, json=[budget])).status_code == 409
    (
        await client.put(LIMITS + "?reset=true", headers=CONTROL, json=[budget])
    ).raise_for_status()
    responses = await asyncio.gather(*(client.get("/me") for _ in range(10)))
    assert sum(r.is_success for r in responses) == 2


@pytest.mark.parametrize("phase,expected", [("before_effect", 0), ("after_effect", 1)])
async def test_retry_after_does_not_identify_publication_phase(client, phase, expected):
    await channel(client)
    await install(
        client,
        phase=phase,
        match={"operation": "send_message", "chat_id": CHANNEL},
        action={"type": "rate_limited", "retry_after": 3},
    )
    response = await client.post(SEND, json={"text": "test"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "3"
    assert len(await messages(client)) == expected


async def test_observe_ttl_and_forced_429(client):
    await install(
        client,
        action={"type": "rate_limited", "retry_after": 3},
        match={"operation": "get_me"},
    )
    assert (await client.get("/me")).headers["Retry-After"] == "3"
    assert (
        await client.get("/me", headers={"Authorization": MANAGEMENT_TOKEN})
    ).status_code == 401
    assert (await stats(client))["matched"] == 1
    await install(client, id="temporary", ttl_ms=150)
    assert (await client.get("/subscriptions")).status_code == 503
    await asyncio.sleep(0.16)
    assert (await client.get("/subscriptions")).is_success


@pytest.mark.parametrize("file_request", [False, True])
async def test_state_reset_waits_for_fault(client, file_request):
    await channel(client)
    if file_request:
        file_id = await upload_fixture(client)
        url = (await client.get(f"/__test__/files/{file_id}", headers=CONTROL)).json()[
            "url"
        ]
        operation = "download_fixture"
        call = client.get(url)
    else:
        operation = "send_message"
        call = client.post(SEND, json={"text": "old"})
    await install(
        client,
        match={"operation": operation},
        phase="after_effect" if file_request else "before_effect",
        action={"type": "delay", "delay_ms": 150},
    )
    pending = asyncio.create_task(call)
    async with asyncio.timeout(2):
        await wait_for_trigger(client)
    assert (await client.delete("/__test__/state", headers=CONTROL)).status_code == 409
    assert (await pending).is_success
    assert (await client.delete("/__test__/state", headers=CONTROL)).is_success
    await channel(client)
    assert await messages(client) == []


async def test_cancelled_save_cannot_overwrite_new_revision(
    client, tmp_path, monkeypatch
):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_save(path, profile):
        if profile.seed == 0:
            started.set()
            assert release.wait(5)
        save_profile(path, profile)
        if profile.seed == 0:
            finished.set()

    monkeypatch.setattr("emulator_fault_api.save_profile", blocked_save)
    first = asyncio.create_task(client.post(PROFILE + "/save", headers=CONTROL))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        (
            await client.put(PROFILE, headers=CONTROL, json={"seed": 1})
        ).raise_for_status()
        second = asyncio.create_task(client.post(PROFILE + "/save", headers=CONTROL))
        await asyncio.sleep(0.02)
        assert not second.done()
    finally:
        release.set()
    (await second).raise_for_status()
    assert finished.is_set()
    assert load_profile(tmp_path / "profile.yaml").seed == 1


@pytest.mark.parametrize("rate,period", [(1, 1), (0.1, 10), (2.5, 0.4)])
async def test_fractional_bucket_after_rejections(rate, period):
    limiter = Limiter()
    budget = Bucket(
        id="b",
        scope="bot",
        algorithm="token_bucket",
        operation="get_me",
        capacity=1,
        refill_per_second=rate,
        enabled=True,
        retry_after=True,
    )

    def admit(now):
        return limiter.admit([budget], 1, "get_me", None, now)

    assert admit(0)[0]
    for step in range(1, 10):
        assert not admit(step * period / 10)[0]
    assert admit(period - 1e-9) == (False, 1)
    assert admit(period) == (True, None)


@pytest.mark.parametrize(
    "match",
    [
        {"chat_id": -5001, "query": {"chat_id": "-5002"}},
        {"chat_id": -5001, "query": {"user_id": "2001"}},
        {"query": {"chat_id": "-5001", "user_id": "2001"}},
        {"message_id": "one", "query": {"message_id": "two"}},
        {"query": {"timeout": "91"}},
        {"query": {"type": "invalid"}},
    ],
)
async def test_impossible_filters(client, match):
    assert (
        await client.put(PROFILE, headers=CONTROL, json={"rules": [rule(match=match)]})
    ).status_code == 422


async def test_query_is_scoped_to_operation(client):
    await install(client, match={"query": {"type": "image"}})
    assert (await client.get("/me?type=image")).is_success
    assert (await client.post("/uploads?type=image")).status_code == 503
    assert (await stats(client))["matched"] == 1


async def test_incompatible_abort_skips_quota(client):
    first = await upload_fixture(client)
    second = await upload_fixture(client)
    base = f"/__test__/files/{first}"
    url = (await client.get(base, headers=CONTROL)).json()["url"]
    (
        await client.put(base + "/profile", headers=CONTROL, json={"redirect": second})
    ).raise_for_status()
    await install(
        client,
        phase="after_effect",
        match={"file_id": first},
        action={"type": "stream_abort", "after_bytes": 1},
        max_triggers=1,
    )
    assert (await client.get(url)).status_code == 302
    (await client.put(base + "/profile", headers=CONTROL, json={})).raise_for_status()
    (
        await client.put(
            RULES + "/r",
            headers=CONTROL,
            json=rule(
                phase="after_effect",
                match={"file_id": first},
                action={"type": "stream_abort", "after_bytes": 12 * 1024**2},
                max_triggers=1,
            ),
        )
    ).raise_for_status()
    assert (await client.get(url)).is_success
    assert (await stats(client))["triggered"] == 0


async def test_timestamp_capacity_is_atomic(monkeypatch):
    monkeypatch.setattr("emulator_rate_limits.MAX_TIMESTAMPS", 2)
    limiter = Limiter()
    budget = Window(id="g", scope="bot", enabled=True, limit=5, window_ms=1000)
    other = budget.model_copy(update={"id": "extra"})
    assert limiter.admit([budget], 1, "get_me", None, 0)[0]
    with pytest.raises(MaxError) as err:
        limiter.admit([budget, other], 1, "get_me", None, 0.1)
    assert err.value.status == 503
    assert limiter.timestamps == 1
    assert limiter.admit([budget, other], 1, "get_me", None, 1)[0]
    limiter.collect(2_000_000_000)
    assert not limiter.keys and limiter.timestamps == 0


async def test_bounded_profile_and_origins(client):
    await install(client, kind="rate_limited")

    async def stream():
        yield b" " * 150000
        yield b" " * 150000

    result = await client.put(
        PROFILE,
        content=stream(),
        headers={**CONTROL, "Content-Type": "application/json"},
    )
    assert result.status_code == 413
    oversized = [
        rule(id=str(i), match={"query": {"types": "😀" * 240, "marker": "1"}})
        for i in range(128)
    ]
    result = await client.put(PROFILE, json={"rules": oversized}, headers=CONTROL)
    assert result.status_code == 422
    origin = (await client.get(PROFILE + "/origins", headers=CONTROL)).json()["rules"][
        "r"
    ]
    assert origin["status"] == "documented" and origin["body"] == "synthetic"


async def test_registry_matches_routers():
    state = State()
    engine = Engine()
    try:
        found = set()
        for files, router in [
            (False, bot_router(state, lambda: None, "http://local", engine)),
            (True, file_router(state, "http://local", engine)),
        ]:
            for route in router.routes:
                assert isinstance(route, APIRoute)
                definition = ROUTES[route.name]
                assert definition.file == files
                assert definition.route == route.path
                assert route.methods == {definition.method}
                assert {field.alias for field in route.dependant.query_params} - {
                    "r"
                } == set(definition.params)
                found.add(route.name)
        assert found == set(ROUTES)
    finally:
        state.fixtures.close()


async def test_seed_across_processes():
    def samples(seed):
        return subprocess.check_output(
            [
                sys.executable,
                "-c",
                "from emulator_faults import sample; print([sample(7,'a',i,'jitter') for i in range(10)])",
            ],
            cwd=PHOTO_PATH.parents[1],
            env={"PYTHONHASHSEED": str(seed), "PATH": os.environ["PATH"]},
        )

    assert await asyncio.to_thread(samples, 1) == await asyncio.to_thread(samples, 2)
