import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from backend import delivery
from backend.database import InboxEvent, ReplyOutbox
from backend.delivery import dispatch_one, notify, parse_notification, queue_name
from backend.inbox import InboxStore
from backend.rate_limit import LimitResult, SharedRateLimiter
from emulator_support import BOT_TOKEN, MANAGEMENT_HEADERS, add_user, send_events
from maxapi import Bot
from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_bot import emulator_url as emulator_url
from test_backend_inbox import db_engine as db_engine
from test_backend_inbox import message


@pytest.fixture
def anyio_backend():
    return "asyncio"


def intake(engine):
    store = InboxStore(engine, "delivery-test", 1001)
    store.marker()
    store.save_batch(0, 1, [message()])
    with Session(engine) as session:
        return store, session.scalars(select(ReplyOutbox.event_id)).one()


def test_outbox_dedup_and_confirm_rollback(db_engine):
    store, event_id = intake(db_engine)
    store.save_batch(1, 2, [message()])

    class Publisher:
        def __init__(self):
            self.sent = []
            self.fail = True

        def basic_publish(self, **kwargs):
            self.sent.append(kwargs)
            if self.fail:
                raise RuntimeError("unconfirmed")

    publisher = Publisher()
    with pytest.raises(RuntimeError):
        dispatch_one(db_engine, publisher, store)
    with Session(db_engine) as session:
        row = session.get(ReplyOutbox, event_id)
        assert row is not None and row.published_at is None
    publisher.fail = False
    assert dispatch_one(db_engine, publisher, store)
    assert not dispatch_one(db_engine, publisher, store)
    assert [json.loads(x["body"])["event_id"] for x in publisher.sent] == [
        str(event_id)
    ] * 2
    assert all(
        x["mandatory"] and x["properties"].delivery_mode == 2 for x in publisher.sent
    )


@pytest.mark.anyio
async def test_notifier_redelivery_and_source_isolation(db_engine):
    store, event_id = intake(db_engine)
    bot = AsyncMock()
    await notify(bot, InboxStore(db_engine, "another", 1001), event_id)
    bot.send_message.assert_not_called()
    await notify(bot, store, event_id)
    await notify(bot, store, event_id)
    bot.send_message.assert_awaited_once()
    with Session(db_engine) as session:
        row = session.get(InboxEvent, event_id)
        assert row is not None and row.state == "sent"


@pytest.mark.anyio
async def test_uncertain_or_interrupted_send_is_never_repeated(db_engine):
    store, event_id = intake(db_engine)
    bot = AsyncMock()
    bot.send_message.side_effect = TimeoutError()
    await notify(bot, store, event_id)
    await notify(bot, store, event_id)
    assert bot.send_message.await_count == 1
    with Session(db_engine) as session:
        row = session.get(InboxEvent, event_id)
        assert row is not None and row.state == "unknown"
    store.save_batch(1, 2, [message("two")])
    pending = store.claim_reply()
    assert pending is not None
    await notify(bot, store, pending.event_id)
    assert bot.send_message.await_count == 1


@pytest.mark.parametrize(
    "body", [b"[]", b"{}", b'{"event_id":"bad"}', b"x" * 129, b"null"]
)
def test_rejects_invalid_notification(body):
    with pytest.raises((ValueError, TypeError)):
        parse_notification(body)


@pytest.mark.parametrize("value", [1, None, True, [], {}])
def test_rejects_non_string_event_id(value):
    with pytest.raises(ValueError):
        parse_notification(json.dumps({"event_id": value}).encode())


@pytest.mark.anyio
async def test_notifier_rejects_numeric_id_without_requeue(monkeypatch):
    class StopConsumer(Exception):
        pass

    engine = Mock()
    bot = AsyncMock()
    bot.get_me.return_value = SimpleNamespace(user_id=1001)
    channel = Mock()
    channel.basic_get.side_effect = [
        (SimpleNamespace(delivery_tag=7), None, b'{"event_id":1}'),
        StopConsumer(),
    ]
    connection = SimpleNamespace(is_open=False, process_data_events=lambda: None)
    monkeypatch.setattr(delivery, "database_engine", lambda: engine)
    monkeypatch.setattr(delivery, "create_bot", lambda: bot)
    monkeypatch.setattr(delivery, "InboxStore", lambda *args: Mock())
    monkeypatch.setattr(delivery, "connect", lambda queue: (connection, channel))

    with pytest.raises(StopConsumer):
        await asyncio.wait_for(delivery.run("notifier"), timeout=3)

    channel.basic_reject.assert_called_once_with(7, requeue=False)
    channel.basic_ack.assert_not_called()
    bot.send_message.assert_not_awaited()
    assert channel.basic_get.call_count == 2


@pytest.mark.anyio
async def test_notifier_delivers_other_recipient_while_first_is_rate_limited(
    monkeypatch,
):
    class StopConsumer(Exception):
        pass

    engine, bot, channel = Mock(), AsyncMock(), Mock()
    bot.get_me.return_value = SimpleNamespace(user_id=1001)
    first, second = uuid4(), uuid4()
    channel.basic_get.side_effect = [
        (
            SimpleNamespace(delivery_tag=7),
            None,
            json.dumps({"event_id": str(first)}).encode(),
        ),
        (
            SimpleNamespace(delivery_tag=8),
            None,
            json.dumps({"event_id": str(second)}).encode(),
        ),
        StopConsumer(),
    ]
    connection = SimpleNamespace(is_open=False, process_data_events=lambda: None)
    monkeypatch.setattr(delivery, "database_engine", lambda: engine)
    monkeypatch.setattr(delivery, "create_bot", lambda: bot)
    monkeypatch.setattr(delivery, "InboxStore", lambda *args: Mock())
    monkeypatch.setattr(delivery, "connect", lambda queue: (connection, channel))
    send = AsyncMock(side_effect=[60_000, 0])
    monkeypatch.setattr(delivery, "notify", send)
    with pytest.raises(StopConsumer):
        await asyncio.wait_for(delivery.run("notifier"), timeout=3)
    assert [call.args[2] for call in send.await_args_list] == [first, second]
    channel.basic_ack.assert_called_once_with(8)
    channel.basic_nack.assert_not_called()


@pytest.mark.anyio
async def test_rate_limit_defers_without_claim_or_send():
    bot, store, limiter = AsyncMock(), Mock(), Mock()
    store.source_id, store.bot_id = "source", 1
    store.pending_reply.return_value = SimpleNamespace(chat_id=42)
    limiter.check.return_value = LimitResult(False, 123)
    assert await notify(bot, store, uuid4(), limiter) == 123
    store.claim_reply.assert_not_called()
    bot.send_message.assert_not_awaited()


@pytest.mark.anyio
async def test_rate_limit_failure_does_not_claim_or_send():
    bot, store, limiter = AsyncMock(), Mock(), Mock()
    store.source_id, store.bot_id = "source", 1
    store.pending_reply.return_value = SimpleNamespace(chat_id=42)
    limiter.check.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        await notify(bot, store, uuid4(), limiter)
    store.claim_reply.assert_not_called()
    bot.send_message.assert_not_awaited()


@pytest.mark.anyio
async def test_redelivery_does_not_consume_rate_limit():
    bot, store, limiter = AsyncMock(), Mock(), Mock()
    store.pending_reply.return_value = None
    assert await notify(bot, store, uuid4(), limiter) == 0
    limiter.check.assert_not_called()
    bot.send_message.assert_not_awaited()


@pytest.mark.anyio
async def test_rate_limit_preserves_pending_until_retry(db_engine):
    store, event_id = intake(db_engine)
    bot, limiter = AsyncMock(), Mock()
    limiter.check.side_effect = [LimitResult(False, 10), LimitResult(True, 0)]
    assert await notify(bot, store, event_id, limiter) == 10
    with Session(db_engine) as session:
        event = session.get(InboxEvent, event_id)
        assert event is not None and event.state == "pending"
    assert await notify(bot, store, event_id, limiter) == 0
    assert await notify(bot, store, event_id, limiter) == 0
    assert limiter.check.call_count == 2
    bot.send_message.assert_awaited_once()
    with Session(db_engine) as session:
        event = session.get(InboxEvent, event_id)
        assert event is not None and event.state == "sent"


@pytest.mark.anyio
async def test_notifier_with_shared_redis_and_postgres(db_engine):
    url = os.getenv("BACKEND_TEST_REDIS_URL")
    if not url:
        pytest.skip("Нужен изолированный BACKEND_TEST_REDIS_URL")
    store, event_id = intake(db_engine)
    store.source_id = "delivery-test"
    client = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    limiter = SharedRateLimiter(client, limit=1, window_ms=1000)
    bot = AsyncMock()
    try:
        assert limiter.check(
            direction="outbound",
            source_id=store.source_id,
            bot_id=1001,
            subject_id=2001,
        ).allowed
        assert await notify(bot, store, event_id, limiter) > 0
        with Session(db_engine) as session:
            event = session.get(InboxEvent, event_id)
            assert event is not None and event.state == "pending"
        bot.send_message.assert_not_awaited()
        await asyncio.sleep(1.05)
        assert await notify(bot, store, event_id, limiter) == 0
        bot.send_message.assert_awaited_once()
    finally:
        client.close()


def test_queue_is_stable_and_scoped():
    assert queue_name("a", 1) == queue_name("a", 1)
    assert queue_name("a", 1) != queue_name("a", 2)
    assert (
        parse_notification(json.dumps({"event_id": str(value := uuid4())}).encode())
        == value
    )


@pytest.mark.anyio
async def test_notifier_with_real_sdk_and_emulator(db_engine, emulator_url):
    store, event_id = intake(db_engine)
    bot = Bot(token=BOT_TOKEN, auto_requests=False)
    bot.set_api_url(emulator_url)
    try:
        async with httpx.AsyncClient(
            base_url=emulator_url, headers=MANAGEMENT_HEADERS
        ) as client:
            await add_user(client)
            await send_events(
                client, {"type": "message_created", "user_id": 2001, "text": "/start"}
            )
            await bot.get_me()
            await notify(bot, store, event_id)
            await notify(bot, store, event_id)
            assert len((await client.get("/__test__/outgoing")).json()["messages"]) == 1
    finally:
        await bot.close_session()


def test_media_dispatcher_waits_only_when_outbox_is_empty(monkeypatch):
    class StopDispatcher(Exception):
        pass

    connection, channel, engine = Mock(), Mock(), Mock()
    connection.channel.return_value = channel
    monkeypatch.setattr(delivery, "database_engine", lambda: engine)
    monkeypatch.setattr(delivery.pika, "BlockingConnection", lambda params: connection)
    monkeypatch.setattr(delivery.pika, "URLParameters", lambda value: Mock())
    monkeypatch.setenv("BACKEND_MEDIA_DISPATCH_AMQP_URL", "unused-local-test-setting")
    monkeypatch.setattr(
        delivery,
        "dispatch_media_one",
        Mock(side_effect=[True, False, StopDispatcher()]),
    )
    with pytest.raises(StopDispatcher):
        delivery.run_media_dispatcher()
    assert [
        call.kwargs["time_limit"]
        for call in connection.process_data_events.call_args_list
    ] == [0, 0, 0.5, 0]
    channel.confirm_delivery.assert_called_once()
    connection.close.assert_called_once()
