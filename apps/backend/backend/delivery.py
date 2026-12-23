"""Confirmed outbox publication and conservative MAX notification delivery."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

import pika
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import InboxEvent, MediaOutbox, ReplyOutbox, database_engine
from backend.inbox import InboxStore
from backend.polling import create_bot, source_id
from backend.rate_limit import SharedRateLimiter, configured_outbound_limiter


def queue_name(source: str, bot_id: int) -> str:
    suffix = hashlib.sha256(f"{source}:{bot_id}".encode()).hexdigest()[:24]
    return f"notification.tasks.{suffix}"


def connect(queue: str):
    # Pika may include credentials/parameters in its diagnostics. Only our
    # classified process errors are logged; never log AMQP frames or payloads.
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    params = pika.URLParameters(os.environ["BACKEND_AMQP_URL"])
    params.heartbeat = 60
    params.blocked_connection_timeout = 10
    params.socket_timeout = 10
    params.stack_timeout = 15
    connection = pika.BlockingConnection(params)
    channel = connection.channel()
    channel.queue_declare(queue=queue, durable=True)
    channel.basic_qos(prefetch_count=1)
    channel.confirm_delivery()
    return connection, channel


def dispatch_one(engine, channel, store: InboxStore) -> bool:
    """Hold one row lock through confirm; a crash can republish the same ID."""
    with Session(engine) as session, session.begin():
        row = session.execute(
            select(ReplyOutbox)
            .join(InboxEvent, InboxEvent.id == ReplyOutbox.event_id)
            .where(
                ReplyOutbox.published_at.is_(None),
                InboxEvent.source_id == store.source_id,
                InboxEvent.bot_id == store.bot_id,
            )
            .order_by(InboxEvent.received_at, InboxEvent.id)
            .with_for_update(of=ReplyOutbox, skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        channel.basic_publish(
            exchange="",
            routing_key=queue_name(store.source_id, store.bot_id),
            body=json.dumps({"event_id": str(row.event_id)}).encode(),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                message_id=str(row.event_id),
            ),
            mandatory=True,
        )
        row.published_at = datetime.now(UTC)
        return True


def dispatch_media_one(engine, channel) -> bool:
    """Publish the same outbox event on retry; caller enables publisher confirms."""
    with Session(engine) as session, session.begin():
        row = session.execute(
            select(MediaOutbox)
            .where(MediaOutbox.published_at.is_(None))
            .order_by(MediaOutbox.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        channel.basic_publish(
            exchange="vision.tasks",
            routing_key="media.task",
            body=json.dumps(row.event).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                message_id=str(row.event_id),
            ),
            mandatory=True,
        )
        row.published_at = datetime.now(UTC)
        return True


def run_media_dispatcher() -> None:
    engine = database_engine()
    connection = None
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    try:
        params = pika.URLParameters(os.environ["BACKEND_MEDIA_DISPATCH_AMQP_URL"])
        params.heartbeat = 60
        params.socket_timeout = 10
        params.blocked_connection_timeout = 10
        connection = pika.BlockingConnection(params)
        channel = connection.channel()
        # The dispatcher role has no queue-declare permissions in vhost pipeline.
        channel.confirm_delivery()
        while True:
            connection.process_data_events(time_limit=0)
            if not dispatch_media_one(engine, channel):
                connection.process_data_events(time_limit=0.5)
    finally:
        if connection is not None and connection.is_open:
            connection.close()
        engine.dispose()


def parse_notification(body: bytes) -> UUID:
    if len(body) > 128:
        raise ValueError("Invalid notification")
    value = json.loads(body)
    if (
        not isinstance(value, dict)
        or set(value) != {"event_id"}
        or not isinstance(value["event_id"], str)
    ):
        raise ValueError("Invalid notification")
    return UUID(value["event_id"])


async def notify(
    bot, store: InboxStore, event_id: UUID, limiter: SharedRateLimiter | None = None
) -> int:
    if limiter is not None:
        pending = await asyncio.to_thread(store.pending_reply, event_id)
        if pending is None:
            return 0
        result = await asyncio.to_thread(
            limiter.check,
            direction="outbound",
            source_id=store.source_id,
            bot_id=store.bot_id,
            subject_id=pending.chat_id,
        )
        if not result.allowed:
            return result.retry_after_ms
    # pending -> sending commits BEFORE the external request. Redelivery of
    # sending/unknown/sent is acknowledged without repeating the request.
    reply = store.claim_reply(event_id)
    if reply is None:
        return 0
    try:
        result = await bot.send_message(chat_id=reply.chat_id, text=reply.text)
        if result is None:
            raise RuntimeError("SDK did not confirm delivery")
    except Exception as exc:
        store.finish_reply(event_id, "unknown")
        print(f"Notification uncertain: {type(exc).__name__}", flush=True)
        return 0
    store.finish_reply(event_id, "sent")
    return 0


async def run(role: str) -> None:
    limiter = configured_outbound_limiter() if role == "notifier" else None
    engine = database_engine()
    bot = create_bot()
    connection = None
    # Pika connections/channels are confined to ONE thread. The asyncio loop
    # stays running so the MAX client's timers and sockets are serviced.
    with ThreadPoolExecutor(max_workers=1) as worker:

        async def call(fn, *args, **kwargs):
            return await asyncio.get_running_loop().run_in_executor(
                worker, partial(fn, *args, **kwargs)
            )

        try:
            identity = await bot.get_me()
            store = InboxStore(engine, source_id(), identity.user_id)
            queue = queue_name(store.source_id, store.bot_id)
            connection, channel = await call(connect, queue)
            print(f"{role} ready", flush=True)
            deferred = {}
            while True:
                await call(connection.process_data_events)
                if role == "dispatcher":
                    if not await call(dispatch_one, engine, channel, store):
                        await asyncio.sleep(0.5)
                else:
                    ready = next(
                        (
                            tag
                            for tag, (_, when) in deferred.items()
                            if when <= time.monotonic()
                        ),
                        None,
                    )
                    if ready is not None:
                        event_id, _ = deferred.pop(ready)
                        delivery_tag = ready
                    else:
                        if len(deferred) >= 1000:
                            await asyncio.sleep(
                                min(
                                    0.5,
                                    max(
                                        0,
                                        min(when for _, when in deferred.values())
                                        - time.monotonic(),
                                    ),
                                )
                            )
                            continue
                        method, _, body = await call(
                            channel.basic_get, queue, auto_ack=False
                        )
                        if method is None:
                            delay = min(
                                (
                                    max(0, when - time.monotonic())
                                    for _, when in deferred.values()
                                ),
                                default=0.5,
                            )
                            await asyncio.sleep(min(0.5, delay))
                            continue
                        delivery_tag = method.delivery_tag
                        try:
                            event_id = parse_notification(body)
                        except ValueError, TypeError, KeyError:
                            await call(
                                channel.basic_reject, delivery_tag, requeue=False
                            )
                            print("Invalid notification rejected", flush=True)
                            continue
                    delay_ms = await notify(bot, store, event_id, limiter)
                    if delay_ms:
                        deferred[delivery_tag] = (
                            event_id,
                            time.monotonic() + delay_ms / 1000,
                        )
                        continue
                    await call(channel.basic_ack, delivery_tag)
        finally:
            await bot.close_session()
            if connection is not None and connection.is_open:
                await call(connection.close)
            engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["dispatcher", "notifier"])
    args = parser.parse_args()
    try:
        asyncio.run(run(args.role))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Delivery stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None
